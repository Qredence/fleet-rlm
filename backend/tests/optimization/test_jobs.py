"""Launching optimization jobs and following their progress."""

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from fleet_rlm import api, datasets, db, opt_runner, optimize
from fleet_rlm.resources import BACKEND_ROOT
from fleet_rlm.storage import StorageError


@pytest.mark.parametrize(
    ("role", "status", "message"),
    [
        ({"model": "provider/invalid/model"}, 422, "Select a valid provider and model"),
        ({"model": "gpt-4.1", "reasoning_effort": "high"}, 422, "OpenAI provider and RLM role"),
        ({"provider": "missing"}, 404, "not found"),
        ({"provider": "openai", "model": " "}, 422, "model on provider 'openai' for sub_lm"),
        ({"provider": "broken", "model": "gpt-4.1"}, 400, "FLEET_CREDENTIALS_ENCRYPTION_KEY"),
        (
            {"provider": "gateway", "model": "gpt-4.1", "reasoning_effort": "high"},
            422,
            "requires an OpenAI provider",
        ),
    ],
)
async def test_job_refuses_an_unusable_role_model(opt_app, role, status, message) -> None:
    ids = {"missing": uuid4()}
    for name, dialect, ciphertext in (
        ("openai", "openai", None),
        ("broken", "openai", "not-a-token"),
        ("gateway", "openai_compatible", None),
    ):
        provider = await opt_app.store.create_provider(
            None, name=name, dialect=dialect, api_key_ciphertext=ciphertext
        )
        ids[name] = provider.id
    selection = {key: value for key, value in role.items() if key != "provider"}
    if "provider" in role:
        selection["provider_id"] = str(ids[role["provider"]])

    refused = await opt_app.client.post(
        "/api/optimizations/jobs",
        json={"target": "rlm", "dataset_id": "builtin:rlm", "sub_lm": selection},
    )

    assert refused.status_code == status, refused.text
    assert refused.json()["detail"].endswith(message)
    assert not opt_app.store.jobs


@pytest.mark.parametrize(
    ("target", "dataset_id", "mode", "missing_builtin", "status", "source"),
    [
        ("rlm", None, None, False, 201, "builtin"),
        ("rlm", None, None, True, 201, "db"),
        ("rlm", "builtin:rlm", None, True, 404, None),
        ("skills", None, None, True, 422, None),
        ("rlm", "db", "direct_readonly", False, 422, None),
        ("skills", "", None, False, 404, None),
    ],
)
async def test_job_admission_selects_dataset_before_scheduling(
    opt_app, monkeypatch, target, dataset_id, mode, missing_builtin, status, source
) -> None:
    runtime = api.app.state.runtime
    builtin = opt_runner.builtin_dataset_path(runtime.settings, f"builtin:{target}")
    assert builtin is not None
    _, path = builtin
    if missing_builtin:
        path.unlink()
    supervise = AsyncMock()
    monkeypatch.setattr(opt_runner.admission, "supervise_optimization_job", supervise)

    result = await opt_app.client.post(
        "/api/optimizations/jobs",
        json={
            "target": target,
            "dataset_id": dataset_id,
            "branch_mode": mode,
            "allow_direct_opt_in": True,
            "max_metric_calls": 13,
        },
    )
    assert result.status_code == status, result.text
    if status != 201:
        assert not opt_app.store.jobs
        assert not runtime.optimization_tasks
        assert not runtime.optimization_cancel_events
        supervise.assert_not_called()
        return

    body = result.json()
    job_id = UUID(body["id"])
    await runtime.optimization_tasks[job_id]
    assert body["dataset_source"] == source
    assert body["config_json"]["max_metric_calls"] == 13
    assert body["config_json"]["branch_mode"] == ("configured_branch" if source == "db" else None)
    assert job_id in runtime.optimization_cancel_events
    assert supervise.call_args.args == (runtime, job_id)
    launch = supervise.call_args.kwargs
    assert launch["builtin_dataset_path"] == (path if source == "builtin" else None)
    assert launch["spec"].max_metric_calls == body["config_json"]["max_metric_calls"]
    assert launch["branch_mode"] == body["config_json"]["branch_mode"]


@pytest.mark.parametrize(
    ("phase", "selector"),
    [
        ("baseline", "default"),
        ("search", "default"),
        ("search", "action"),
    ],
)
async def test_challenge_development_jobs_preserve_holdout(
    opt_app, monkeypatch, tmp_path, phase, selector
) -> None:
    runtime = api.app.state.runtime
    dataset_id = "builtin:rlm:challenge-v1"
    builtin = opt_runner.builtin_dataset_path(runtime.settings, dataset_id)
    assert builtin is not None
    _, path = builtin
    path.parent.mkdir(parents=True, exist_ok=True)
    fixture = BACKEND_ROOT / "eval_datasets/challenge-v1/cases.jsonl"
    path.write_bytes(fixture.read_bytes())
    supervise = AsyncMock()
    monkeypatch.setattr(opt_runner.admission, "supervise_optimization_job", supervise)

    preview = await opt_app.client.get(f"/api/optimizations/datasets/{dataset_id}/preview")
    assert preview.status_code == 200
    assert preview.json()["dataset"]["row_count"] == 18
    assert len(preview.json()["rows"]) == 12
    assert {row["split"] for row in preview.json()["rows"]} == {"train", "val"}

    payload = {
        "target": "rlm",
        "dataset_id": dataset_id,
        "rlm_experiment": phase,
        "gepa_component_selector": selector,
        "num_threads": 8,
    }
    if phase == "search":
        payload["max_metric_calls"] = 6
    result = await opt_app.client.post("/api/optimizations/jobs", json=payload)
    assert result.status_code == 201, result.text
    job = result.json()
    await runtime.optimization_tasks[UUID(job["id"])]
    assert job["dataset_name"] == "Fleet Challenge v1"
    assert job["config_json"]["rlm_experiment"] == phase
    assert job["config_json"]["num_threads"] == 8
    assert (
        job["config_json"]["daytona_exec_timeout_seconds"]
        == runtime.settings.daytona_exec_timeout_seconds
    )
    launch = supervise.call_args.kwargs
    cmd = opt_runner.supervisor._worker_command(
        launch["spec"], tmp_path, launch["builtin_dataset_path"]
    )
    worker = optimize.cli._parse_optimization_args(cmd[3:])
    assert worker.rlm_experiment == phase
    assert worker.candidate is None
    assert worker.gepa_component_selector == selector
    assert worker.max_metric_calls == payload.get("max_metric_calls")
    assert worker.num_threads == 8


async def test_challenge_search_rejects_metric_budget_below_validation_size(
    opt_app, monkeypatch
) -> None:
    runtime = api.app.state.runtime
    supervise = AsyncMock()
    monkeypatch.setattr(opt_runner.admission, "supervise_optimization_job", supervise)

    response = await opt_app.client.post(
        "/api/optimizations/jobs",
        json={
            "target": "rlm",
            "dataset_id": datasets.CHALLENGE_DATASET_ID,
            "rlm_experiment": "search",
            "max_metric_calls": 5,
        },
    )

    assert response.status_code == 422
    assert "at least 6 metric calls" in response.json()["detail"]
    assert not opt_app.store.jobs
    assert not runtime.optimization_tasks
    supervise.assert_not_called()


async def test_comparison_worker_can_read_candidate_from_relative_cache(
    opt_app, monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    runtime = api.app.state.runtime
    runtime.artifact_cache_dir = Path("cache")
    digest = hashlib.sha256(b"{}").hexdigest()
    candidate = runtime.artifact_cache_dir / f"{digest}.json"
    candidate.parent.mkdir()
    candidate.write_text("{}", encoding="utf-8")
    incumbent = await opt_runner.artifacts.resolve_rlm_incumbent(runtime)
    config = opt_runner.admission._job_config_snapshot(
        opt_runner.JobRunSpec(target="rlm", rlm_experiment="search"),
        runtime.settings,
        "configured_branch",
    )
    search = SimpleNamespace(
        target="rlm",
        status="completed",
        dataset_name=datasets.CHALLENGE_DATASET_NAME,
        artifact_object_key="candidate.json",
        artifact_sha256=digest,
        artifact_size_bytes=2,
        config_json=config,
        report_json={
            "rlm_incumbent": incumbent.identity.model_dump(mode="json"),
            "evaluation_mode": "search",
            "provenance": {"search_binding": "a" * 64},
            "candidate_sha256": digest,
        },
    )
    monkeypatch.setattr(db, "get_optimization_job", AsyncMock(return_value=search))
    comparison_candidate, report = await opt_runner.admission._comparison_candidate(
        runtime,
        uuid4(),
        incumbent,
        config=config,
        dataset_name=search.dataset_name,
    )
    work_dir = tmp_path / "worker"
    work_dir.mkdir()
    cmd = opt_runner.supervisor._worker_command(
        opt_runner.JobRunSpec(
            target="rlm",
            rlm_experiment="compare",
            comparison_candidate=comparison_candidate,
            search_report=report,
        ),
        work_dir,
        dataset_arg=tmp_path / "cases.jsonl",
    )

    worker = optimize.cli._parse_optimization_args(cmd[3:])
    assert worker.rlm_experiment == "compare"
    worker_candidate = work_dir / worker.candidate
    assert worker_candidate.read_text(encoding="utf-8") == "{}"
    monkeypatch.setattr(
        opt_runner.admission, "materialize_artifact", AsyncMock(side_effect=StorageError)
    )
    with pytest.raises(opt_runner.JobAdmissionError, match="could not be retrieved or verified"):
        await opt_runner.admission._comparison_candidate(
            runtime,
            uuid4(),
            incumbent,
            config=config,
            dataset_name=search.dataset_name,
        )
    for field, changed in (
        ("daytona_exec_timeout_seconds", 999),
        ("disable_cache", False),
        ("models", {}),
        ("holdout_repeats", 99),
    ):
        with pytest.raises(opt_runner.JobAdmissionError, match=field):
            await opt_runner.admission._comparison_candidate(
                runtime,
                uuid4(),
                incumbent,
                config={**config, field: changed},
                dataset_name=search.dataset_name,
            )
    assert json.loads(worker.search_report.read_text()) == report


async def test_launch_security_guards_local_interpreter_primary_db_port_and_ssrf(opt_app) -> None:
    client = opt_app.client

    # local_interpreter=True rejected with 403 by default
    local_blocked = await client.post(
        "/api/optimizations/jobs",
        json={
            "target": "rlm",
            "branch_mode": "configured_branch",
            "local_interpreter": True,
        },
    )
    assert local_blocked.status_code == 403

    # Custom URL matching primary with explicit :5432 and trailing DNS dot is blocked!
    for primary_variant in (
        "postgresql://primary-host/neondb",
        "postgresql://primary-host:5432/neondb",
        "postgresql://PRIMARY-HOST.:5432/neondb/",
    ):
        resp = await client.post(
            "/api/optimizations/jobs",
            json={
                "target": "skills",
                "branch_mode": "custom_branch",
                "custom_database_url": primary_variant,
            },
        )
        assert resp.status_code == 422, primary_variant

    # Custom DB URL SSRF (cloud metadata / loopback when allow_private=False) rejected with 422
    for ssrf_db in (
        "postgresql://user:pass@169.254.169.254/neondb",
        "postgresql://user:pass@127.0.0.1:5432/neondb",
    ):
        resp = await client.post(
            "/api/optimizations/jobs",
            json={
                "target": "skills",
                "branch_mode": "custom_branch",
                "custom_database_url": ssrf_db,
            },
        )
        assert resp.status_code == 422, ssrf_db

    # Direct mode without opt-in fails
    resp2 = await client.post(
        "/api/optimizations/jobs",
        json={"target": "skills", "branch_mode": "direct_readonly", "allow_direct_opt_in": False},
    )
    assert resp2.status_code == 422


async def test_job_stream_sends_updates_and_a_terminal_event(opt_app, monkeypatch):
    job = await opt_app.store.create_job(
        None,
        target="memory",
        dataset_source="builtin",
        dataset_name="memory.jsonl",
        dataset_id=None,
        config_json={},
        mlflow_experiment="offline",
    )
    ticks = 0

    async def tick():
        nonlocal ticks
        ticks += 1
        if ticks == 2:  # The first check finds nothing new and sends nothing.
            job.stage = "evaluating"
        elif ticks == 3:
            job.status = "completed"

    monkeypatch.setattr(api.app.state.runtime.shutdown_event, "wait", tick)
    response = await opt_app.client.get(f"/api/optimizations/jobs/{job.id}/events")
    response.raise_for_status()
    lines = response.text.splitlines()
    assert [line for line in lines if line.startswith("event: ")] == [
        "event: snapshot",
        "event: update",
        "event: done",
    ]
    assert [line for line in lines if line.startswith("id: ")] == [
        f"id: {job.id}:{index}" for index in range(3)
    ]
    frames = [json.loads(line[6:]) for line in lines if line.startswith("data: ")]
    assert ["Wait for the run" in frame["promotion_blocked_reason"] for frame in frames] == [
        True,
        True,
        False,
    ]
    assert "No artifact was saved" in frames[-1]["promotion_blocked_reason"]


async def test_skill_revision_is_report_only_and_runs_without_a_branch(
    opt_app, monkeypatch, tmp_path
) -> None:
    route = "/api/optimizations/jobs"
    client = opt_app.client
    provider = await client.post(
        "/api/optimizations/providers",
        json={"name": "Eval provider", "dialect": "openai", "api_key": "test-provider-key"},
    )
    assert provider.status_code == 201
    root = {"provider_id": provider.json()["id"], "model": "gpt-6-luna"}
    payload = {"target": "skill_revision", "root_lm": root}
    supervise = AsyncMock()
    monkeypatch.setattr(opt_runner.admission, "supervise_optimization_job", supervise)
    monkeypatch.setattr(
        opt_runner.admission, "_resolve_job_branch", AsyncMock(side_effect=AssertionError)
    )

    assert (await client.post(route, json={"target": "skill_revision"})).status_code == 422
    assert (await client.post(route, json={**payload, "force": True})).status_code == 422
    response = await client.post(route, json=payload)
    assert response.status_code == 201, response.text
    job = response.json()
    job_id = UUID(job["id"])
    await api.app.state.runtime.optimization_tasks[job_id]
    assert job["dataset_name"] == "route-skill-revision"
    assert job["config_json"]["models"]["root_lm"] == job["config_json"]["models"]["sub_lm"]
    assert job["config_json"]["models"]["root_lm"]["model"] == "gpt-6-luna"
    assert "test-provider-key" not in response.text
    launch = supervise.call_args.kwargs
    assert launch["db_url"] is None and launch["branch_mode"] is None
    cmd = opt_runner.supervisor._worker_command(launch["spec"], tmp_path, None)
    assert "fleet_rlm.skill_revision_eval" in cmd
    assert "test-provider-key" not in " ".join(cmd)
    assert not (tmp_path / "database.url").exists()
    assert (tmp_path / "credentials.json").stat().st_mode & 0o777 == 0o600

    history = await client.get(route, params={"target": "skill_revision"})
    assert [entry["id"] for entry in history.json()] == [job["id"]]
    result = await client.post(f"{route}/{job_id}/promote", json={})
    assert result.status_code == 400
    assert "cannot be promoted" in result.json()["detail"]
