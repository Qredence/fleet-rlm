"""What a chat turn needs before it runs: a free slot, the session and a workspace."""

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import dspy
import mlflow
import pytest
from support.api import PAYLOAD

from fleet_rlm import (
    agent,
    api,
    db,
    interpreter,
)
from fleet_rlm import memory as memories_api
from fleet_rlm import tools as tool_api
from fleet_rlm.accounts import SERVER_ACCOUNT
from fleet_rlm.http import chat as chat_routes
from fleet_rlm.http import dependencies
from fleet_rlm.http.turn import execution as turns
from fleet_rlm.http.turn import workspace as turn_workspace
from fleet_rlm.interpreter import DaytonaError


async def test_active_root_is_http_409(offline):
    offline.store.active = uuid4()
    response = await offline.client.post(f"{offline.base}/chat", json=PAYLOAD)
    assert response.status_code == 409
    assert response.headers["content-type"] == "application/json"
    offline.daytona.v2.get.assert_not_awaited()
    offline.finish.assert_not_awaited()


async def test_workspace_startup_failure_returns_actionable_stream_error(
    offline, monkeypatch, caplog, trace_uri
):
    tracking_uri = trace_uri
    runtime = api.app.state.runtime
    api.app.state.runtime = replace(
        runtime, settings=offline.settings.model_copy(update={"mlflow_tracking_uri": tracking_uri})
    )
    caplog.set_level("INFO", logger="fleet_rlm.http")
    monkeypatch.setattr(
        turns,
        "chat_sandbox",
        AsyncMock(side_effect=interpreter.SandboxStartupError("private provider diagnostics")),
    )
    with mlflow.start_span("incoming HTTP request") as http_span:
        response = await offline.client.post(
            f"{offline.base}/chat",
            json={"messages": [{"role": "user", "parts": [{"type": "text", "text": "Hello"}]}]},
        )
    assert response.status_code == 200
    frames = [
        json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: {")
    ]
    assert frames[0]["type"] == "start"
    assert [frame["type"] for frame in frames[-2:]] == ["data-turn-details", "error"]
    assert frames[-2]["data"]["runtime"] is None
    assert frames[-2]["data"]["completion"] == "failed"
    assert frames[-2]["data"]["trace_url"] is None
    activity = {
        frame["data"]["kind"]: frame["data"]
        for frame in frames
        if frame["type"] == "data-run-activity"
    }
    assert activity["sandbox"]["status"] == "failed"
    assert activity["memory"]["status"] == "skipped"
    assert "Fleet could not start the workspace. Try again." in response.text
    assert "private provider diagnostics" not in response.text
    assert response.text.endswith("data: [DONE]\n\n")
    trace_id = next(
        record.args[1] for record in caplog.records if record.msg == "Turn %s MLflow trace %s"
    )
    mlflow.flush_trace_async_logging()
    trace = mlflow.get_trace(trace_id)
    assert trace is not None
    assert trace_id != http_span.trace_id
    root, acquisition, finalize, cleanup = trace.data.spans
    assert root.parent_id is None
    assert (root.name, root.attributes["fleet.turn.status"]) == ("fleet.turn", "failed")
    assert root.status.status_code.name == "ERROR"
    assert trace.info.tags["fleet.run_id"] == str(offline.finish.await_args.args[1])
    assert trace.info.tags["fleet.trace.kind"] == "turn"
    assert trace.info.tags["fleet.outcome"] == "failed"
    assert trace.info.tags["fleet.error.stage"] == "sandbox.acquire"
    assert trace.info.request_preview == "Hello"
    assert trace.info.response_preview == "failed during sandbox.acquire"
    assert [span.name for span in (acquisition, finalize, cleanup)] == [
        "daytona.sandbox.acquire",
        "fleet.turn.finalize",
        "fleet.workspace.cleanup",
    ]
    assert all(span.parent_id == root.span_id for span in (acquisition, finalize, cleanup))
    assert acquisition.attributes["error.type"] == "SandboxStartupError"
    assert "private provider diagnostics" not in trace.to_json()


@pytest.mark.parametrize("stale", [False, True])
async def test_chat_retries_workspace_preparation_before_binding(offline, monkeypatch, stale):
    session = offline.store.session
    session.daytona_sandbox_id = None
    offline.storage.seed(offline.store, "files/sales.csv", b"a,b\n1,2\n")
    name = None

    async def allocate(_daytona, _settings, requested, *, recovering):
        nonlocal name
        assert offline.store.checkouts == 0
        if name is None:
            assert not recovering
            name = requested
        else:
            assert recovering and requested == name
        return offline.sandbox

    async def prepare(sandbox):
        assert sandbox is offline.sandbox and offline.store.checkouts == 0
        assert session.daytona_sandbox_id is None
        assert session.pending_sandbox_name == name
        if probe.await_count == 1:
            if stale:
                raise interpreter.StaleImageError("Wrong DSPy version")
            raise interpreter.SandboxStartupError("Workspace probe failed")

    probe = AsyncMock(side_effect=prepare)
    monkeypatch.setattr(turn_workspace, "allocate_session_sandbox", allocate)
    monkeypatch.setattr(turn_workspace, "prepare_sandbox", probe)
    run = AsyncMock(
        return_value=dspy.Prediction(answer="Verified", history=dspy.History(messages=[]))
    )
    monkeypatch.setattr(agent, "run_workspace_task", run)

    first = await offline.client.post(f"{offline.base}/chat", json=PAYLOAD)
    assert first.status_code == 200 and first.text.endswith("data: [DONE]\n\n")
    assert offline.finish.await_args.kwargs["status"] == "failed"
    assert name and session.pending_sandbox_name == name
    if stale:
        offline.daytona.v2.delete.assert_awaited_once_with(offline.sandbox.id, timeout=30)
    else:
        offline.daytona.v2.delete.assert_not_awaited()
    assert session.daytona_sandbox_id is None
    assert not offline.store.active_by_session
    offline.bind_sandbox.assert_not_awaited()
    run.assert_not_awaited()
    offline.storage.download.assert_not_awaited()

    retry = await offline.client.post(f"{offline.base}/chat", json=PAYLOAD)
    assert retry.status_code == 200 and "Verified" in retry.text
    assert probe.await_count == 2 and session.pending_sandbox_name is None
    assert session.daytona_sandbox_id == offline.sandbox.id
    offline.bind_sandbox.assert_awaited_once()
    run.assert_awaited_once()
    restored = await offline.client.get(f"{offline.base}/files/files/sales.csv")
    assert restored.content == b"a,b\n1,2\n"
    assert not offline.store.active_by_session and offline.store.checkouts == 0


async def test_stale_image_delete_error_preserves_workspace_startup_help(offline, monkeypatch):
    session = offline.store.session
    session.daytona_sandbox_id = None
    monkeypatch.setattr(
        turn_workspace, "allocate_session_sandbox", AsyncMock(return_value=offline.sandbox)
    )
    monkeypatch.setattr(
        turn_workspace,
        "prepare_sandbox",
        AsyncMock(side_effect=interpreter.StaleImageError("Wrong DSPy version")),
    )
    offline.daytona.v2.delete.side_effect = DaytonaError("transient delete error")

    response = await offline.client.post(f"{offline.base}/chat", json=PAYLOAD)
    assert response.status_code == 200 and response.text.endswith("data: [DONE]\n\n")
    assert offline.finish.await_args.kwargs["status"] == "failed"
    assert dependencies.WORKSPACE_STARTUP_HELP in response.text
    assert offline.daytona.v2.delete.await_count == 1


async def test_cancelled_workspace_probe_keeps_pending_reservation(offline, monkeypatch):
    session = offline.store.session
    session.daytona_sandbox_id = None
    run_id = offline.store.active_by_session[session.id] = uuid4()
    probe = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr(turn_workspace, "prepare_sandbox", probe)
    monkeypatch.setattr(
        turn_workspace, "allocate_session_sandbox", AsyncMock(return_value=offline.sandbox)
    )
    with pytest.raises(asyncio.CancelledError):
        await turn_workspace.chat_sandbox(
            api.app.state.runtime,
            session,
            offline.settings,
            owner_run_id=run_id,
            account=SERVER_ACCOUNT,
            daytona=offline.daytona,
        )
    assert session.pending_sandbox_name == f"fleet-{run_id.hex}"
    assert session.daytona_sandbox_id is None
    offline.bind_sandbox.assert_not_awaited()


async def test_zero_db_checkouts_across_storage_and_sandbox_bind_races(offline, monkeypatch):
    session = (
        await offline.client.post(
            "/api/sessions",
            json={"project_id": str(offline.store.project_id), "title": "Race"},
        )
    ).json()
    sid = UUID(session["id"])
    base = f"/api/sessions/{sid}"
    response = await offline.client.post(
        base + "/files", files={"file": ("sales.csv", b"a,b\n1,2\n")}
    )
    assert response.status_code == 201
    lean_download = await offline.client.get(base + "/files/files/sales.csv")
    assert lean_download.content == b"a,b\n1,2\n"
    assert offline.store.sessions[sid].daytona_sandbox_id is None
    offline.daytona.v2.get.assert_not_awaited()
    offline.storage.put.assert_awaited_once()
    offline.storage.download.assert_awaited_once()

    # A later owner uses the same create identity after an uncertain reply.
    recovered = SimpleNamespace(id="recovered-sandbox", state="started")
    session = offline.store.sessions[sid]

    async def allocate(_daytona, _settings, name, *, recovering):
        assert offline.store.checkouts == 0
        assert name == session.pending_sandbox_name
        if not recovering:
            raise interpreter.SandboxStartupError("create response unavailable")
        return recovered

    monkeypatch.setattr(turn_workspace, "allocate_session_sandbox", AsyncMock(side_effect=allocate))
    prepare = AsyncMock()
    monkeypatch.setattr(turn_workspace, "prepare_sandbox", prepare)
    first_id = offline.store.active_by_session[sid] = uuid4()
    with pytest.raises(interpreter.SandboxStartupError, match="create response"):
        await turn_workspace.chat_sandbox(
            api.app.state.runtime,
            session,
            offline.settings,
            owner_run_id=first_id,
            account=SERVER_ACCOUNT,
            daytona=offline.daytona,
        )
    pending = session.pending_sandbox_name
    replacement_id = offline.store.active_by_session[sid] = uuid4()
    sandbox = await turn_workspace.chat_sandbox(
        api.app.state.runtime,
        session,
        offline.settings,
        owner_run_id=replacement_id,
        account=SERVER_ACCOUNT,
        daytona=offline.daytona,
    )
    assert sandbox is recovered and pending == f"fleet-{first_id.hex}"
    assert session.pending_sandbox_name is None and session.daytona_sandbox_id == recovered.id
    prepare.assert_awaited_once_with(recovered)
    offline.store.active_by_session.pop(sid)
    assert offline.store.checkouts == 0

    # A turn that starts during an upload wins, and the thread keeps its files.
    putting = asyncio.Event()
    proceed = asyncio.Event()
    put = offline.storage.put

    async def hold_put(key, local, **expected):
        putting.set()
        await proceed.wait()
        await put(key, local, **expected)

    monkeypatch.setattr(offline.storage, "put", hold_put)
    uploading = asyncio.create_task(
        offline.client.post(base + "/files", files={"file": ("next.csv", b"b\n2\n")})
    )
    try:
        await asyncio.wait_for(putting.wait(), 2)
        offline.store.active_by_session[sid] = uuid4()
        assert offline.store.checkouts == 0
    finally:
        proceed.set()
    assert (await uploading).status_code == 409
    assert (await offline.client.delete(base)).status_code == 409
    offline.store.active_by_session.pop(sid)
    listed = (await offline.client.get(base + "/files")).json()
    assert [file["path"] for file in listed] == ["files/sales.csv"]
    assert (await offline.client.delete(base)).status_code == 204


async def test_lazy_stale_run_reaping_on_turn_conflict(offline, monkeypatch):
    # Case A: active non-stale turn -> reap returns 0 -> HTTP 409.
    offline.store.active = uuid4()
    offline.reap.reset_mock()
    offline.reap.return_value = 0
    offline.reap.side_effect = None
    blocked = await offline.client.post(f"{offline.base}/chat", json=PAYLOAD)
    assert blocked.status_code == 409
    offline.reap.assert_awaited_once_with(
        offline.store,
        offline.settings.stale_run_timeout_seconds,
        session_id=offline.store.session_id,
    )

    # Case B: stale turn -> reap clears it and returns 1 -> retry admits turn (HTTP 200).
    async def reap_stale(_sessionmaker, _timeout, *, session_id=None):
        assert session_id == offline.store.session_id
        offline.store.active = None
        return 1

    async def quick_turn(workspace):
        run_id = workspace.run_id
        emit = workspace.emit
        await emit(run_id, tool_api.RunStartedEvent("workspace"))
        await emit(run_id, tool_api.RunResultEvent("Recovered"))
        return dspy.Prediction(answer="Recovered", history=dspy.History(messages=[]))

    offline.reap.reset_mock()
    offline.reap.side_effect = reap_stale
    monkeypatch.setattr(agent, "run_workspace_task", quick_turn)

    admitted = await offline.client.post(f"{offline.base}/chat", json=PAYLOAD)
    assert admitted.status_code == 200
    assert "Recovered" in admitted.text
    offline.reap.assert_awaited_once_with(
        offline.store,
        offline.settings.stale_run_timeout_seconds,
        session_id=offline.store.session_id,
    )

    # Case C: reap reports > 0, but another concurrent turn grabs the lock before retry -> 409.
    offline.store.active = uuid4()
    offline.reap.reset_mock()
    offline.reap.side_effect = None
    offline.reap.return_value = 1
    still_blocked = await offline.client.post(f"{offline.base}/chat", json=PAYLOAD)
    assert still_blocked.status_code == 409


async def test_quota_exceeded_triggers_user_scoped_stale_reap_once(offline, monkeypatch):
    from fleet_rlm.config import WORKSPACE_USER_ID

    offline.settings.max_concurrent_turns_per_user = 1
    other_session = db.Session(
        id=uuid4(),
        project_id=offline.store.project_id,
        title="Stale sibling",
        daytona_sandbox_id="test-sandbox",
        deleting=False,
    )
    offline.store.add(other_session)
    offline.store.active_by_session[other_session.id] = uuid4()

    # Case A: reap returns 0 -> 429 with Retry-After: 5.
    offline.reap.reset_mock()
    offline.reap.side_effect = None
    offline.reap.return_value = 0
    blocked = await offline.client.post(f"{offline.base}/chat", json=PAYLOAD)
    assert blocked.status_code == 429
    assert blocked.headers["Retry-After"] == "5"
    offline.reap.assert_awaited_once_with(
        offline.store,
        offline.settings.stale_run_timeout_seconds,
        user_id=WORKSPACE_USER_ID,
    )

    # Case B: reap clears user's stale sibling run -> retry succeeds (200).
    async def reap_user(_sessionmaker, _timeout, *, user_id=None):
        assert user_id == WORKSPACE_USER_ID
        offline.store.active_by_session.pop(other_session.id, None)
        return 1

    async def quick_turn(workspace):
        await workspace.emit(workspace.run_id, tool_api.RunStartedEvent("workspace"))
        await workspace.emit(workspace.run_id, tool_api.RunResultEvent("Quota recovered"))
        return dspy.Prediction(answer="Quota recovered", history=dspy.History(messages=[]))

    offline.reap.reset_mock()
    offline.reap.side_effect = reap_user
    monkeypatch.setattr(agent, "run_workspace_task", quick_turn)
    admitted = await offline.client.post(f"{offline.base}/chat", json=PAYLOAD)
    assert admitted.status_code == 200
    assert "Quota recovered" in admitted.text
    offline.reap.assert_awaited_once_with(
        offline.store,
        offline.settings.stale_run_timeout_seconds,
        user_id=WORKSPACE_USER_ID,
    )


async def test_max_concurrent_turns_per_worker_enforced_by_turn_semaphore(offline, monkeypatch):
    # Verify lifespan sizes turn_semaphore to settings.max_concurrent_turns_per_worker.
    runtime = api.app.state.runtime
    assert runtime.turn_semaphore._value == offline.settings.max_concurrent_turns_per_worker

    # Constrain concurrency to 1 and run two turns on different sessions concurrently.
    api.app.state.runtime = replace(runtime, turn_semaphore=asyncio.Semaphore(1))
    other = (
        await offline.client.post(
            "/api/sessions",
            json={"project_id": str(offline.store.project_id), "title": "Session B"},
        )
    ).json()
    other_id = other["id"]
    offline.store.sessions[UUID(other_id)].daytona_sandbox_id = "test-sandbox"

    turn1_entered = asyncio.Event()
    release_turn1 = asyncio.Event()
    turn2_entered = asyncio.Event()
    events_order: list[str] = []

    async def controlled_turn(workspace):
        inputs = workspace.inputs
        run_id = workspace.run_id
        emit = workspace.emit
        task = inputs.task
        await emit(run_id, tool_api.RunStartedEvent("workspace"))
        if "First" in task:
            events_order.append("turn1:start")
            turn1_entered.set()
            await release_turn1.wait()
            events_order.append("turn1:end")
            answer = "First done"
        else:
            events_order.append("turn2:start")
            turn2_entered.set()
            answer = "Second done"
        await emit(run_id, tool_api.RunResultEvent(answer))
        return dspy.Prediction(answer=answer, history=dspy.History(messages=[]))

    monkeypatch.setattr(agent, "run_workspace_task", controlled_turn)

    payload1 = {"messages": [{"role": "user", "parts": [{"type": "text", "text": "First @table"}]}]}
    payload2 = {
        "messages": [{"role": "user", "parts": [{"type": "text", "text": "Second @table"}]}]
    }

    task1 = asyncio.create_task(offline.client.post(f"{offline.base}/chat", json=payload1))
    await asyncio.wait_for(turn1_entered.wait(), timeout=10)

    task2 = asyncio.create_task(
        offline.client.post(f"/api/sessions/{other_id}/chat", json=payload2)
    )
    await asyncio.sleep(0.05)
    assert not turn2_entered.is_set()
    assert events_order == ["turn1:start"]

    release_turn1.set()
    resp1, resp2 = await asyncio.wait_for(asyncio.gather(task1, task2), timeout=10)
    assert resp1.status_code == 200 and "First done" in resp1.text
    assert resp2.status_code == 200 and "Second done" in resp2.text
    assert events_order == ["turn1:start", "turn1:end", "turn2:start"]


async def test_prepare_turn_releases_semaphore_on_404_and_422(offline, monkeypatch):
    semaphore = asyncio.Semaphore(1)
    api.app.state.runtime = replace(api.app.state.runtime, turn_semaphore=semaphore)

    missing = await offline.client.post(f"/api/sessions/{uuid4()}/chat", json=PAYLOAD)
    assert missing.status_code == 404
    assert semaphore._value == 1

    unknown_skill = await offline.client.post(
        f"{offline.base}/chat",
        json={
            "pinned_skills": ["nonexistent-skill"],
            "messages": [{"role": "user", "parts": [{"type": "text", "text": "Hello"}]}],
        },
    )
    assert unknown_skill.status_code == 422
    assert semaphore._value == 1

    monkeypatch.setattr(
        agent,
        "run_workspace_task",
        AsyncMock(return_value=dspy.Prediction(answer="Ready", history=dspy.History(messages=[]))),
    )
    ok = await offline.client.post(f"{offline.base}/chat", json=PAYLOAD)
    assert ok.status_code == 200 and "Ready" in ok.text
    assert semaphore._value == 1


@pytest.mark.parametrize("slot_available_at_disconnect", [False, True])
async def test_queued_client_disconnect_never_admits_root(
    offline, monkeypatch, slot_available_at_disconnect
):
    disconnected = asyncio.Event()
    queued = asyncio.Event()

    class QueueProbe(asyncio.Semaphore):
        async def acquire(self):
            queued.set()
            return await super().acquire()

    semaphore = QueueProbe(0)
    api.app.state.runtime = replace(api.app.state.runtime, turn_semaphore=semaphore)
    admit = AsyncMock()
    monkeypatch.setattr(db, "start_run", admit)
    sent = []
    request_sent = False

    async def receive():
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {
                "type": "http.request",
                "body": json.dumps(PAYLOAD).encode(),
                "more_body": False,
            }
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "method": "POST",
        "scheme": "https",
        "path": f"{offline.base}/chat",
        "root_path": "",
        "query_string": b"",
        "headers": [
            (b"authorization", b"Bearer offline-token"),
            (b"content-type", b"application/json"),
        ],
    }
    request = asyncio.create_task(api.app(scope, receive, send))
    try:
        await asyncio.wait_for(queued.wait(), timeout=2)
        if slot_available_at_disconnect:
            semaphore.release()
    finally:
        disconnected.set()
        await asyncio.wait_for(request, timeout=2)
    assert sent[0]["status"] == 499
    assert semaphore._value == int(slot_available_at_disconnect)
    admit.assert_not_awaited()
    offline.finish.assert_not_awaited()


async def test_chat_admission_timeout_leaves_root_uncreated(offline, monkeypatch):
    semaphore = asyncio.Semaphore(0)
    api.app.state.runtime = replace(api.app.state.runtime, turn_semaphore=semaphore)
    monkeypatch.setattr(chat_routes, "_CHAT_ADMISSION_SECONDS", 0.02)
    admit = AsyncMock()
    monkeypatch.setattr(db, "start_run", admit)

    response = await offline.client.post(f"{offline.base}/chat", json=PAYLOAD)
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "1"
    assert semaphore._value == 0
    admit.assert_not_awaited()
    offline.finish.assert_not_awaited()


async def test_chat_capacity_is_free_while_memory_is_still_running(offline, monkeypatch):
    runtime = replace(api.app.state.runtime, turn_semaphore=asyncio.Semaphore(1))
    api.app.state.runtime = runtime
    consolidating = asyncio.Event()
    finish_memory = asyncio.Event()

    async def controlled_turn(workspace):
        inputs = workspace.inputs
        run_id = workspace.run_id
        emit = workspace.emit
        task = inputs.task
        await emit(run_id, tool_api.RunStartedEvent("workspace"))
        return dspy.Prediction(answer=f"Completed {task}", history=dspy.History(messages=[]))

    async def controlled_memory(_settings, prompt, *_args, **_kwargs):
        if prompt.startswith("First"):
            consolidating.set()
            await finish_memory.wait()

    def payload(prompt):
        return {
            "messages": [{"role": "user", "parts": [{"type": "text", "text": prompt}]}],
            "pinned_skills": ["table"],
        }

    monkeypatch.setattr(agent, "run_workspace_task", controlled_turn)
    monkeypatch.setattr(memories_api, "consolidate_memory", controlled_memory)
    first = asyncio.create_task(offline.client.post(f"{offline.base}/chat", json=payload("First")))
    try:
        await asyncio.wait_for(consolidating.wait(), timeout=2)
        assert offline.store.active is None
        second = await asyncio.wait_for(
            offline.client.post(f"{offline.base}/chat", json=payload("Second")), timeout=2
        )
        assert second.status_code == 200 and "Completed Second" in second.text
        assert not first.done()
    finally:
        finish_memory.set()
        completed = await asyncio.wait_for(first, timeout=2)
    assert completed.status_code == 200 and "Completed First" in completed.text
    assert runtime.turn_semaphore._value == 1
    assert runtime.memory_semaphore._value == min(
        4, runtime.settings.max_concurrent_turns_per_worker
    )


async def test_workspace_hydration_overlaps_four_independent_files(monkeypatch):
    active = set()
    restored = set()
    four_started = asyncio.Event()

    async def download(key, path, **kwargs):
        assert path not in active
        active.add(path)
        assert len(active) <= 4
        if len(active) == 4:
            four_started.set()
        await asyncio.wait_for(four_started.wait(), timeout=2)
        path.write_text(key)

    async def upload(path, destination, *, atomic):
        assert atomic and f"/workspace/{path.read_text()}" == destination
        active.remove(path)
        restored.add(destination)

    async def verify(_sandbox, expected, *, timeout):
        # One check covers the whole batch, after its last upload.
        assert restored == set(expected)
        checks.append(expected)

    checks = []
    monkeypatch.setattr(turn_workspace, "reset_managed_workspace", AsyncMock())
    monkeypatch.setattr(turn_workspace, "verify_staged_files", verify)
    files = [
        SimpleNamespace(path=f"artifacts/{index}.csv", sha256=f"digest-{index}", size_bytes=index)
        for index in range(6)
    ]
    for file in files:
        file.object_key = file.path
    await turn_workspace.hydrate_workspace(
        SimpleNamespace(storage=SimpleNamespace(download=download)),
        SimpleNamespace(fs=SimpleNamespace(upload_file=upload)),
        files,
        5,
    )
    assert checks == [{f"/workspace/{file.path}": (file.sha256, file.size_bytes) for file in files}]
