"""The worker process of a job: its inputs, cancellation, ownership and cleanup."""

import asyncio
import hashlib
import json
import logging
import socket
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
import uvicorn
from pydantic import SecretStr
from support.jobs import AUTH, FERNET_KEY, swap_runtime_settings

from fleet_rlm import api, db, opt_runner, optimize
from fleet_rlm.storage import StorageError


async def test_credentials_file_allowlisted_env_scrubbing_and_stale_reap_before_409(
    opt_app, monkeypatch, tmp_path
) -> None:
    client = opt_app.client
    mem_store = opt_app.store

    # Put sensitive host vars in os.environ to prove subprocess env allowlist NEVER leaks them!
    monkeypatch.setenv("FLEET_API_BEARER_TOKEN", "host-bearer-super-secret")
    monkeypatch.setenv("FLEET_NEON_API_KEY", "napi_host_neon_super_secret")
    monkeypatch.setenv("FLEET_S3_ACCESS_KEY_ID", "host-s3-key-secret")
    monkeypatch.setenv("FLEET_S3_SECRET_ACCESS_KEY", "host-s3-secret-value")
    monkeypatch.setenv("FLEET_CREDENTIALS_ENCRYPTION_KEY", FERNET_KEY)
    monkeypatch.setenv("DAYTONA_V2_API_URL", "https://legacy-v2.daytona.invalid")
    monkeypatch.setenv("DAYTONA_API_KEY", "dtn_ambient_secret_key")

    runtime = api.app.state.runtime
    monkeypatch.setattr(
        api.app.state,
        "runtime",
        replace(
            runtime,
            settings=runtime.settings.model_copy(
                update={"artifact_scan_max_entries": 123, "artifact_scan_max_bytes": 456}
            ),
        ),
    )
    # Configure workspace tuning overrides to verify propagation into subprocess env
    await client.patch(
        "/api/settings",
        json={"rlm_max_iters": 11, "history_max_turns": 4, "daytona_exec_timeout_seconds": 77},
    )

    # Create a custom LLM provider for reflection_lm
    prov_resp = await client.post(
        "/api/optimizations/providers",
        json={
            "name": "Reflection OpenAI",
            "dialect": "openai_compatible",
            "base_url": "https://reflect.example.com/v1",
            "api_key": "sk-proj-reflectkey9876543210",
            "default_model": "gpt-4.1",
        },
    )
    assert prov_resp.status_code == 201
    prov_id = prov_resp.json()["id"]
    workspace_models = await client.patch(
        "/api/settings",
        json={
            "llm_model": f"provider/{prov_id}/gpt-4.1-mini",
            "sub_llm_model": f"provider/{prov_id}/gpt-4.1-nano",
        },
    )
    assert workspace_models.status_code == 200

    # Seed a STALE active RLM job (heartbeat 20m ago) -> must be reaped before 409!
    stale_id = uuid4()
    old_ts = datetime.now(UTC) - timedelta(minutes=20)
    mem_store.jobs[stale_id] = db.OptimizationJob(
        id=stale_id,
        target="rlm",
        status="running",
        stage="gepa",
        dataset_source="builtin",
        dataset_name="rlm.jsonl",
        created_at=old_ts,
        started_at=old_ts,
        heartbeat_at=old_ts,
    )

    captured: dict[str, object] = {}

    async def fake_exec(*cmd, **kwargs):
        assert cmd[3] == "--job-file" and len(cmd) == 5
        job_file = Path(cmd[4])
        assert job_file.stat().st_mode & 0o777 == 0o600
        assert "test-provider-key" not in job_file.read_text()
        worker = optimize.cli._parse_optimization_args(cmd[3:])
        assert worker.database_url is None and worker.database_url_file is None
        assert not (Path(kwargs["cwd"]) / "database.url").exists()
        cred_file, incumbent_path = worker.credentials_file, worker.incumbent_file
        out_path, prog_path, rep_path = worker.output, worker.progress_file, worker.report_file

        captured["cred_file"] = cred_file
        captured["cred_file_mode"] = cred_file.stat().st_mode & 0o777
        captured["incumbent_file_mode"] = incumbent_path.stat().st_mode & 0o777
        incumbent = json.loads(incumbent_path.read_text(encoding="utf-8"))
        captured["incumbent_identity"] = incumbent["identity"]
        captured["cred_file_json"] = json.loads(cred_file.read_text(encoding="utf-8"))
        captured["env"] = dict(kwargs["env"])

        prog_path.write_text(
            json.dumps(
                {
                    "stage": "gepa",
                    "label": "Running with sk-proj-reflectkey9876543210",
                    "completed": 1,
                    "total": 4,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        out_path.write_text('{"stub": true}', encoding="utf-8")
        rep_path.write_text(
            json.dumps(
                {
                    "target": "rlm",
                    "saved": True,
                    "baseline_score": 60.0,
                    "optimized_score": 82.5,
                    "train_size": 10,
                    "val_size": 5,
                    "holdout_size": 5,
                    "mlflow_run_id": "run-rlm-1",
                    "report": {
                        "eligible": True,
                        "saved": True,
                        "rlm_incumbent": incumbent["identity"],
                        "candidate_sha256": hashlib.sha256(out_path.read_bytes()).hexdigest(),
                        "holdout_evidence": {"complete": True},
                        "debug_note": "leaked sk-proj-reflectkey9876543210 and primarysecret",
                    },
                }
            ),
            encoding="utf-8",
        )

        class FakeProc:
            returncode = None

            def __init__(self):
                self.stdout = asyncio.StreamReader(limit=1024)
                self.stdout.feed_data(b"x" * 5000 + b"sk-proj-reflectkey9876543210\n")
                self.stdout.feed_data(
                    b"connecting postgresql://optuser:optsecret@opt-branch-host/neondb\n"
                )
                self.stdout.feed_data(b"provider key sk-proj-reflectkey9876543210\n")
                self.stdout.feed_eof()

            async def wait(self):
                await asyncio.sleep(0.6)
                self.returncode = 0
                return 0

            def terminate(self):
                self.returncode = 130

            def kill(self):
                self.returncode = -9

        return FakeProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    started = await client.post(
        "/api/optimizations/jobs",
        json={
            "target": "rlm",
            "dataset_id": "builtin:rlm",
            "branch_mode": "configured_branch",
            "reflection_lm_config": {"provider_id": prov_id, "model": "gpt-4.1"},
        },
    )
    assert started.status_code == 201, started.text
    job_id = started.json()["id"]

    # Stale job was reaped automatically!
    assert mem_store.jobs[stale_id].status == "failed"

    # Non-secret provenance in config_json (no api_key!)
    cfg = started.json()["config_json"]
    expected_roles = {
        "root_lm": "gpt-4.1-mini",
        "sub_lm": "gpt-4.1-nano",
        "reflection_lm": "gpt-4.1",
        "judge_lm": "gpt-4.1-mini",
    }
    assert {role: entry["model"] for role, entry in cfg["models"].items()} == expected_roles
    assert all(entry["provider_id"] == prov_id for entry in cfg["models"].values())
    assert "api_key" not in json.dumps(cfg)
    assert "reflectkey" not in json.dumps(cfg)

    # Consume SSE until completion
    sse = await client.get(f"/api/optimizations/jobs/{job_id}/events")
    assert sse.status_code == 200
    events = [
        line.removeprefix("event: ") for line in sse.text.splitlines() if line.startswith("event: ")
    ]
    assert events[0] == "snapshot" and events[-1] == "done"
    assert set(events[1:-1]) <= {"update"}
    assert "[DONE]" not in sse.text

    # Verify 0600 private files & deletion in finally:
    assert captured["cred_file_mode"] == 0o600
    assert captured["incumbent_file_mode"] == 0o600
    assert captured["incumbent_identity"] == cfg["rlm_incumbent"]
    assert cfg["rlm_incumbent"]["source"] == "default"
    creds = captured["cred_file_json"]
    assert isinstance(creds, dict)
    assert {role: entry["model"] for role, entry in creds.items()} == expected_roles
    assert all(entry["api_key"] == "sk-proj-reflectkey9876543210" for entry in creds.values())
    assert all(entry["base_url"] == "https://reflect.example.com/v1" for entry in creds.values())
    assert creds["reflection_lm"]["api_key"] == "sk-proj-reflectkey9876543210"
    assert creds["reflection_lm"]["base_url"] == "https://reflect.example.com/v1"
    assert creds["reflection_lm"]["dialect"] == "openai_compatible"
    assert creds["reflection_lm"]["api_mode"] == "chat"
    assert not Path(captured["cred_file"]).exists()  # type: ignore[arg-type]

    # Verify allowlisted subprocess env
    env = captured["env"]
    assert isinstance(env, dict)
    for forbidden in (
        "FLEET_API_BEARER_TOKEN",
        "FLEET_NEON_API_KEY",
        "FLEET_S3_ACCESS_KEY_ID",
        "FLEET_S3_SECRET_ACCESS_KEY",
        "FLEET_CREDENTIALS_ENCRYPTION_KEY",
        "DAYTONA_API_SERVICE_KEY",
        "DAYTONA_V2_API_URL",
        "DAYTONA_API_KEY",
    ):
        assert forbidden not in env
    assert "FLEET_DATABASE_URL" not in env
    assert "FLEET_DATABASE_DIRECT_URL" not in env
    # RLM non-local run receives real FLEET_DAYTONA_API_KEY + workspace tuning overrides
    assert env["FLEET_DAYTONA_API_KEY"] == "dtn_host_secret_key_1234"
    assert env["FLEET_RLM_MAX_ITERS"] == "11"
    assert env["FLEET_HISTORY_MAX_TURNS"] == "4"
    assert env["FLEET_DAYTONA_EXEC_TIMEOUT_SECONDS"] == "77"
    assert env["FLEET_ARTIFACT_MAX_FILES"] == str(runtime.settings.artifact_max_files)
    assert env["FLEET_ARTIFACT_SCAN_MAX_ENTRIES"] == "123"
    assert env["FLEET_ARTIFACT_SCAN_MAX_BYTES"] == "456"

    # Verify recursive scrubbing of progress_json, report_json, and log_tail
    detail = (await client.get(f"/api/optimizations/jobs/{job_id}")).json()
    dumped = json.dumps(detail)
    assert "reflectkey" not in dumped
    assert "optsecret" not in dumped
    assert "primarysecret" not in dumped
    assert "[Oversized log line omitted]" in detail["log_tail"]
    assert "[REDACTED]" in detail["log_tail"]
    assert "[REDACTED]" in detail["report_json"]["debug_note"]


async def test_single_sigterm_cancel_and_pre_spawn_cancel(opt_app, monkeypatch) -> None:
    client = opt_app.client
    mem_store = opt_app.store

    # 1. Running job: cancel endpoint sets flag+event; ONLY monitor_loop sends SIGTERM once!
    terminate_calls = 0
    proc_started = asyncio.Event()
    term_sent = asyncio.Event()
    heartbeat_after_term = asyncio.Event()
    wait_for_graceful_exit = True

    async def heartbeat(sessionmaker, job_id, **kwargs):
        cancelled = await mem_store.update_progress(sessionmaker, job_id, **kwargs)
        if cancelled is not None and wait_for_graceful_exit and term_sent.is_set():
            heartbeat_after_term.set()
        return cancelled

    monkeypatch.setattr(db, "update_optimization_job_progress", heartbeat)

    async def fake_long_exec(*_cmd, **_kwargs):
        class SlowProc:
            def __init__(self):
                self.returncode: int | None = None
                self.stdout = self
                self._done = asyncio.Event()

            async def readuntil(self, separator):
                await self._done.wait()
                raise asyncio.IncompleteReadError(b"", None)

            async def wait(self):
                await self._done.wait()
                return self.returncode

            def terminate(self):
                nonlocal terminate_calls
                terminate_calls += 1
                term_sent.set()
                if not wait_for_graceful_exit:
                    self.exit(130)

            def exit(self, returncode):
                self.returncode = returncode
                self._done.set()

            def kill(self):
                self.exit(-9)

        proc_started.set()
        return SlowProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_long_exec)

    launched = await client.post(
        "/api/optimizations/jobs",
        json={"target": "skills", "branch_mode": "configured_branch"},
    )
    assert launched.status_code == 201
    job_id = launched.json()["id"]
    await asyncio.wait_for(proc_started.wait(), timeout=2.0)

    # Call cancel twice rapidly -> still single SIGTERM!
    cancel1 = await client.post(f"/api/optimizations/jobs/{job_id}/cancel")
    cancel2 = await client.post(f"/api/optimizations/jobs/{job_id}/cancel")
    assert cancel1.status_code == 200
    assert cancel2.status_code == 200
    assert cancel1.json()["cancel_requested"] is True

    runtime = api.app.state.runtime
    await asyncio.wait_for(heartbeat_after_term.wait(), timeout=2.0)
    runtime.optimization_procs[UUID(job_id)].exit(130)
    wait_for_graceful_exit = False
    task = runtime.optimization_tasks.get(UUID(job_id))
    if task is not None:
        await asyncio.wait_for(task, timeout=2.0)

    assert terminate_calls == 1
    assert mem_store.jobs[UUID(job_id)].status == "cancelled"

    proc_started.clear()
    reaped = await client.post(
        "/api/optimizations/jobs",
        json={"target": "skills", "branch_mode": "configured_branch"},
    )
    reaped.raise_for_status()
    await asyncio.wait_for(proc_started.wait(), timeout=2.0)
    reaped_id = UUID(reaped.json()["id"])
    runtime = api.app.state.runtime
    reaped_task = runtime.optimization_tasks[reaped_id]
    reaped_job = mem_store.jobs[reaped_id]
    reaped_job.heartbeat_at = datetime.now(UTC) - timedelta(hours=1)
    assert await mem_store.reap_stale(runtime.sessionmaker, 300) == 1
    await asyncio.wait_for(reaped_task, timeout=2.0)
    assert terminate_calls == 2
    assert reaped_job.status == "failed"
    assert reaped_job.error == "Optimization job timed out or worker restarted"

    proc_started.clear()
    shutdown_job = await client.post(
        "/api/optimizations/jobs",
        json={"target": "skills", "branch_mode": "configured_branch"},
    )
    shutdown_job.raise_for_status()
    shutdown_id = UUID(shutdown_job.json()["id"])
    await asyncio.wait_for(proc_started.wait(), timeout=2.0)
    runtime = api.app.state.runtime

    async def serve_app(scope, receive, send):
        if scope["type"] != "lifespan":
            await api.app(scope, receive, send)
            return
        # The fixture owns startup. Exercise the production cleanup from Uvicorn's shutdown phase.
        assert (await receive())["type"] == "lifespan.startup"
        await send({"type": "lifespan.startup.complete"})
        assert (await receive())["type"] == "lifespan.shutdown"
        await opt_runner.shutdown_optimization_runtime(runtime)
        await send({"type": "lifespan.shutdown.complete"})

    server = uvicorn.Server(
        uvicorn.Config(
            serve_app, lifespan="on", timeout_graceful_shutdown=1, log_config=None, access_log=False
        )
    )
    monkeypatch.setattr(server, "capture_signals", nullcontext)
    with socket.create_server(("127.0.0.1", 0)) as listener:
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(4):
                while not server.started:
                    await asyncio.sleep(0.01)
                async with (
                    httpx.AsyncClient(base_url=origin, trust_env=False, headers=AUTH) as network,
                    network.stream(
                        "GET", f"/api/optimizations/jobs/{shutdown_id}/events"
                    ) as stream,
                ):
                    stream.raise_for_status()
                    async for line in stream.aiter_lines():
                        if line == "event: snapshot":
                            break
                    assert not runtime.shutdown_event.is_set()
                    server.should_exit = True
                    await asyncio.shield(serving)
        finally:
            server.should_exit = True
            await asyncio.wait_for(serving, timeout=4)
    assert runtime.shutdown_event.is_set()
    assert mem_store.jobs[shutdown_id].status == "cancelled"
    assert terminate_calls == 3
    assert not runtime.optimization_tasks and not runtime.optimization_procs
    assert not runtime.optimization_cancel_events

    # 2. Pre-spawn cancellation: cancel requested BEFORE supervisor starts -> no branch/subprocess!
    branch_spy = AsyncMock(return_value=("br-should-not-run", "postgresql://u:p@h/db"))
    exec_spy = AsyncMock()
    monkeypatch.setattr(opt_runner.supervisor, "create_ephemeral_neon_branch", branch_spy)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", exec_spy)

    pre_job_id = uuid4()
    mem_store.jobs[pre_job_id] = db.OptimizationJob(
        id=pre_job_id,
        target="memory",
        status="queued",
        stage="cancelling",
        dataset_source="builtin",
        dataset_name="memory.jsonl",
        cancel_requested=True,
        created_at=datetime.now(UTC),
    )
    await opt_runner.supervise_optimization_job(
        api.app.state.runtime,
        pre_job_id,
        spec=opt_runner.JobRunSpec(target="memory"),
        branch_mode="auto_neon",
        effective=opt_app.settings,
        builtin_dataset_path=opt_app.settings.eval_datasets_dir / "memory.jsonl",
        custom_dataset=None,
        db_url=opt_app.settings.database_direct_url,
    )
    branch_spy.assert_not_awaited()
    exec_spy.assert_not_awaited()
    assert mem_store.jobs[pre_job_id].status == "cancelled"


@pytest.mark.parametrize("reap_at", ["provision", "spawn", "upload", "commit", "already_committed"])
async def test_optimization_ownership_checks_around_artifact_publication(
    opt_app, monkeypatch, reap_at
) -> None:
    mem_store = opt_app.store
    storage = opt_app.storage
    runtime = api.app.state.runtime
    branch = AsyncMock()
    monkeypatch.setattr(opt_runner.supervisor, "create_ephemeral_neon_branch", branch)

    async def reap(job):
        job.heartbeat_at = datetime.now(UTC) - timedelta(hours=1)
        assert await mem_store.reap_stale(runtime.sessionmaker, 300) == 1

    async def update_progress(sessionmaker, job_id, **progress):
        job = mem_store.jobs[job_id]
        if (reap_at == "provision" and progress.get("stage") == "provisioning_branch") or (
            reap_at == "spawn" and progress.get("stage") is None and job.stage == "starting"
        ):
            await reap(job)
        return await mem_store.update_progress(sessionmaker, job_id, **progress)

    class FinishedProc:
        stdout = None
        returncode = 0

        async def wait(self):
            return self.returncode

    async def spawn(*cmd, **_kwargs):
        output = optimize.cli._parse_optimization_args(cmd[3:]).output
        output.write_bytes(b'{"saved": true}')
        if reap_at == "upload":
            await reap(next(iter(mem_store.jobs.values())))
        return FinishedProc()

    store_object = storage.put_object

    async def put_object(key, path):
        digest, size = await store_object(key, path)
        job = next(iter(mem_store.jobs.values()))
        if reap_at == "already_committed":
            await mem_store.finish_job(
                runtime.sessionmaker, job.id, status="completed", artifact_object_key=key
            )
        else:
            assert reap_at == "commit"
            await reap(job)
        return digest, size

    monkeypatch.setattr(db, "update_optimization_job_progress", update_progress)
    spawn_spy = AsyncMock(side_effect=spawn)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn_spy)
    monkeypatch.setattr(storage, "put_object", put_object)

    if reap_at == "provision":
        job = await mem_store.create_job(
            runtime.sessionmaker,
            target="memory",
            dataset_source="builtin",
            dataset_name="memory.jsonl",
            dataset_id=None,
            config_json={},
            mlflow_experiment="fixture",
        )
        await opt_runner.supervise_optimization_job(
            runtime,
            job.id,
            spec=opt_runner.JobRunSpec(target="memory"),
            branch_mode="auto_neon",
            effective=opt_app.settings,
            builtin_dataset_path=opt_app.settings.eval_datasets_dir / "memory.jsonl",
            custom_dataset=None,
            db_url=opt_app.settings.database_direct_url,
        )
    else:
        launched = await opt_app.client.post(
            "/api/optimizations/jobs",
            json={"target": "memory", "branch_mode": "configured_branch"},
        )
        launched.raise_for_status()
        job_id = UUID(launched.json()["id"])
        job = mem_store.jobs[job_id]
        if task := runtime.optimization_tasks.get(job_id):
            await asyncio.wait_for(task, timeout=2.0)

    branch.assert_not_awaited()
    assert spawn_spy.await_count == int(reap_at not in {"provision", "spawn"})
    assert storage.put_calls == int(reap_at in {"commit", "already_committed"})
    assert storage.delete_calls == int(reap_at == "commit")
    if reap_at == "already_committed":
        assert job.status == "completed"
        assert list(storage.objects) == [job.artifact_object_key]
    else:
        assert job.status == "failed"
        assert job.error == "Optimization job timed out or worker restarted"
        assert job.artifact_object_key is None
        assert not storage.objects


async def test_neon_branch_cleanup_progress_partial_lines_mlflow_url_and_s3_fallback(
    opt_app, monkeypatch, tmp_path, caplog
) -> None:
    # 1. read_latest_progress does not advance past incomplete trailing line
    prog = tmp_path / "progress.jsonl"
    prog.write_bytes(b'{"stage": "s1"}\n{"stage": "s2"')
    offset, latest = opt_runner.read_latest_progress(prog, 0)
    assert latest == {"stage": "s1"}
    assert offset == len(b'{"stage": "s1"}\n')
    with prog.open("ab") as fh:
        fh.write(b', "completed": 3}\n')
    offset2, latest2 = opt_runner.read_latest_progress(prog, offset)
    assert latest2 == {"stage": "s2", "completed": 3}
    assert offset2 == prog.stat().st_size

    # 2. mlflow_run_url returns None instead of broken experiment '0' when experiment ID unknown
    runtime = api.app.state.runtime
    historical = opt_runner.mlflow_run_url(runtime, "fleet-rlm", "run-1")
    assert "#/experiments/7/runs/run-1" in historical
    separated = replace(runtime, mlflow_optimization_experiment_id="8")
    new = opt_runner.mlflow_run_url(separated, "fleet-rlm-optimization", "run-2")
    assert "#/experiments/8/runs/run-2" in new
    assert opt_runner.mlflow_run_url(runtime, "other-exp", "run-1") is None
    swap_runtime_settings(opt_app.settings, mlflow_experiment_id=None)
    assert opt_runner.mlflow_run_url(api.app.state.runtime, "fleet-rlm", "run-1") is None
    swap_runtime_settings(opt_app.settings, mlflow_experiment_id="7")

    # 3. Neon branch reads custom db/role from database_url, deletes branch on URI fetch failure,
    #    and logs loudly if DELETE returns HTTP 500
    neon_settings = opt_app.settings.model_copy(
        update={
            "database_url": "postgresql://custom_role:pw@ep-main.neon.tech/custom_db",
            "neon_api_key": SecretStr("napi_test_secret_1234"),
            "neon_project_id": "proj-xyz",
        }
    )
    requests_seen: list[tuple[str, str, dict[str, str]]] = []
    bodies: list[bytes] = []

    def neon_handler(request: httpx.Request) -> httpx.Response:
        bodies.append(request.content)
        requests_seen.append((request.method, request.url.path, dict(request.url.params)))
        if request.method == "POST":
            return httpx.Response(201, json={"branch": {"id": "br-leaked-1"}})
        if request.method == "GET":
            return httpx.Response(503, text="uri timeout")
        if request.method == "DELETE":
            return httpx.Response(500, text="delete failed")
        return httpx.Response(404)

    client_class = httpx.AsyncClient
    transport = httpx.MockTransport(neon_handler)
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: client_class(transport=transport, **kw),
    )
    with (
        caplog.at_level(logging.ERROR, logger="fleet_rlm.opt_runner"),
        pytest.raises(httpx.HTTPStatusError),
    ):
        await opt_runner.create_ephemeral_neon_branch(neon_settings, "skills", uuid4())

    assert requests_seen[0][0] == "POST"
    created = json.loads(bodies[0])
    expires_at = datetime.fromisoformat(created["branch"]["expires_at"])
    assert timedelta(hours=47) < expires_at - datetime.now(UTC) < timedelta(hours=49)
    assert requests_seen[1][0] == "GET"
    assert requests_seen[1][2]["database_name"] == "custom_db"
    assert requests_seen[1][2]["role_name"] == "custom_role"
    assert requests_seen[2][0] == "DELETE"
    assert requests_seen[2][1].endswith("/branches/br-leaked-1")
    assert any("HTTP 500" in rec.message for rec in caplog.records)

    # 4. Resilient S3 fallback in resolve_active_artifacts (logs warning, does not crash turns)
    opt_app.store.promotions.append(
        db.OptimizationPromotion(
            id=uuid4(),
            target="memory",
            job_id=uuid4(),
            decision_provider_id=uuid4(),
            resolved_decision_model="jev-1.14.0",
            artifact_object_key="optimizations/artifacts/missing/memory.json",
            artifact_sha256="f" * 64,
            artifact_size_bytes=99,
            active=True,
            promoted_at=datetime.now(UTC),
        )
    )
    monkeypatch.setattr(
        opt_runner.artifacts, "_resolve_promotion_decision_lm", AsyncMock(return_value=object())
    )
    download = AsyncMock(side_effect=StorageError("S3 down"))
    monkeypatch.setattr(opt_app.storage, "download", download)
    with caplog.at_level(logging.WARNING, logger="fleet_rlm.opt_runner"):
        active = await opt_runner.resolve_active_artifacts(api.app.state.runtime, opt_app.settings)
    download.assert_awaited_once()
    assert active.settings.memory_gate_path is None
    assert any("falling back to defaults" in rec.message for rec in caplog.records)


async def test_auto_neon_job_redacts_model_and_branch_keys(opt_app, monkeypatch):
    root_key = "root-key-sentinel"
    sub_key = "sub-key-sentinel"
    branch_key = "branch-password-sentinel"
    diagnostic = f"Worker diagnostic: {root_key} {sub_key} {branch_key}"
    job = db.OptimizationJob(id=uuid4(), target="rlm", status="queued", cancel_requested=False)
    opt_app.store.jobs[job.id] = job
    provision = AsyncMock(
        return_value=("br-history", f"postgresql://role:{branch_key}@branch.invalid/db")
    )
    monkeypatch.setattr(opt_runner.supervisor, "create_ephemeral_neon_branch", provision)
    delete_branch = AsyncMock()
    monkeypatch.setattr(opt_runner.supervisor, "delete_ephemeral_neon_branch", delete_branch)

    class FinishedProc:
        returncode = 0

        def __init__(self):
            self.stdout = asyncio.StreamReader()
            self.stdout.feed_data((diagnostic + "\n").encode())
            self.stdout.feed_eof()

        async def wait(self):
            return self.returncode

    async def spawn(*cmd, **_kwargs):
        worker = optimize.cli._parse_optimization_args(cmd[3:])
        assert branch_key in worker.database_url_file.read_text()
        progress = json.dumps({"stage": "baseline_eval", "detail": diagnostic})
        worker.progress_file.write_text(progress + "\n")
        worker.report_file.write_text(json.dumps({"report": {"detail": diagnostic}}))
        return FinishedProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    runtime = api.app.state.runtime
    await opt_runner.supervise_optimization_job(
        runtime,
        job.id,
        spec=opt_runner.JobRunSpec(
            target="rlm",
            role_credentials={
                role: opt_runner.ResolvedRoleCredential(model="openai/fixture", api_key=key)
                for role, key in {"root_lm": root_key, "sub_lm": sub_key}.items()
            },
        ),
        branch_mode="auto_neon",
        effective=opt_app.settings,
        builtin_dataset_path=None,
        custom_dataset=None,
        db_url=opt_app.settings.database_direct_url,
    )

    stored = opt_app.store.jobs[job.id]
    assert stored.status == "completed"
    for field in (stored.log_tail, stored.progress_json["detail"], stored.report_json["detail"]):
        assert "Worker diagnostic" in field
        assert all(key not in field for key in (root_key, sub_key, branch_key))
    delete_branch.assert_awaited_once_with(runtime.settings, "br-history")


async def test_skill_revision_timeout_allows_sandbox_cleanup(opt_app, monkeypatch):
    job = db.OptimizationJob(
        id=uuid4(), target="skill_revision", status="queued", cancel_requested=False
    )
    opt_app.store.jobs[job.id] = job
    proc = SimpleNamespace(stdout=None, wait=asyncio.Event().wait)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=proc))
    monkeypatch.setattr(opt_runner.supervisor, "_SKILL_REVISION_TIMEOUT_SECONDS", 0)
    reap = AsyncMock()
    monkeypatch.setattr(opt_runner.supervisor, "_terminate_and_reap_proc", reap)

    await opt_runner.supervise_optimization_job(
        api.app.state.runtime,
        job.id,
        spec=opt_runner.JobRunSpec(target="skill_revision"),
        branch_mode=None,
        effective=opt_app.settings,
        builtin_dataset_path=None,
        custom_dataset=None,
        db_url=None,
    )

    reap.assert_awaited_once()
    assert reap.call_args.args == (proc,)
    assert reap.call_args.kwargs["grace_seconds"] == opt_runner.CANCEL_SIGKILL_GRACE_SECONDS
    assert opt_app.store.jobs[job.id].status == "failed"
    assert opt_app.store.jobs[job.id].error == "Evaluation timed out"
