"""A chat turn from its first frame to its saved answer and files."""

import asyncio
import base64
import hashlib
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import dspy
import mlflow
import pytest
from dspy.lm15 import BillingError
from sqlalchemy.exc import DataError, OperationalError
from support.api import PAYLOAD

from fleet_rlm import (
    agent,
    api,
    db,
    workspace_files,
)
from fleet_rlm import tools as tool_api
from fleet_rlm.http import chat as chat_routes
from fleet_rlm.http.turn import execution as turns
from fleet_rlm.http.turn import routing as turn_routing
from fleet_rlm.http.turn import workspace as turn_workspace
from fleet_rlm.interpreter import DaytonaError, SandboxCleanupError


async def test_chat_recovers_inline_documents_with_empty_recent_history(offline, monkeypatch):
    original_id = uuid4()
    prompt = "ledger\n" + "x" * 20_000 + "\nlast row"
    monkeypatch.setattr(
        db, "list_unpublished_inline_documents", AsyncMock(return_value=[original_id])
    )
    monkeypatch.setattr(db, "get_session_prior_prompt", AsyncMock(return_value=prompt))
    monkeypatch.setattr(
        db, "list_saved_results", AsyncMock(return_value=[{"run_id": str(original_id)}])
    )
    monkeypatch.setattr(db, "get_saved_result", AsyncMock(return_value="Previous saved total"))

    async def publish(_db, session_id, _run_id, files):
        return [offline.store.upsert_file_values(session_id, **file) for file in files]

    def run_result(value):
        return SimpleNamespace(exit_code=0, stdout=value)

    offline.sandbox.process = SimpleNamespace(run=AsyncMock(return_value=run_result("")))
    files = offline.sandbox.fs
    files.write_many = AsyncMock(return_value=SimpleNamespace(errors=()))
    files.remove = AsyncMock()
    monkeypatch.setattr(db, "publish_root_inputs", publish)

    async def run_workspace_task(workspace):
        path = db.inline_document_path(original_id)
        assert workspace.inputs.prior_turns == []
        assert any(entry["path"] == path for entry in workspace.inputs.files_manifest)
        restored = [call.args[1] for call in files.upload_file.await_args_list]
        assert f"/workspace/{path}" in restored
        tools = {tool.name: tool.func for tool in workspace.session_tools}
        (saved,) = await tools["list_saved_results"]()
        assert saved["run_id"] == str(original_id)
        assert (await tools["open_saved_result"](saved["run_id"])).startswith("/tmp/fleet-history-")
        return dspy.Prediction(answer="Verified", history=dspy.History(messages=[]))

    monkeypatch.setattr(agent, "run_workspace_task", AsyncMock(side_effect=run_workspace_task))
    response = await offline.client.post(f"{offline.base}/chat", json=PAYLOAD)
    assert response.status_code == 200 and "Verified" in response.text
    stored = offline.store.files[(offline.store.session_id, db.inline_document_path(original_id))]
    assert stored.sha256 == hashlib.sha256(prompt.encode()).hexdigest()
    offline.sandbox.fs.remove.assert_awaited_once()


@pytest.mark.parametrize("cleanup_fails", [False, True])
async def test_chat_stages_full_prior_user_message_on_demand(offline, monkeypatch, cleanup_fails):
    prior_id = uuid4()
    prompt = "ledger\n" + "界" * 800_000 + "\nlast row"
    prior = [{"user_run_id": str(prior_id), "user_excerpt": "ledger", "assistant": ""}]
    monkeypatch.setattr(db, "get_session_prior_turns", AsyncMock(return_value=prior))
    lookup = AsyncMock(return_value=prompt)
    monkeypatch.setattr(db, "get_session_prior_prompt", lookup)

    async def write(files, *, atomic):
        assert atomic and list(files.values()) == [prompt.encode()]
        return SimpleNamespace(errors=())

    sandbox = offline.daytona.v2.get.return_value
    sandbox.process = SimpleNamespace(run=AsyncMock(return_value=SimpleNamespace(exit_code=0)))
    sandbox.fs = SimpleNamespace(
        write_many=AsyncMock(side_effect=write),
        remove=AsyncMock(side_effect=DaytonaError("remove failed") if cleanup_fails else None),
    )

    async def run_workspace_task(workspace):
        read = next(
            tool.func for tool in workspace.session_tools if tool.name == "open_prior_user_message"
        )
        lookup.assert_not_awaited()
        with pytest.raises(ValueError, match="user_run_id"):
            await read(str(uuid4()))
        path = await read(str(prior_id))
        assert path.startswith("/tmp/fleet-history-")
        assert await read(str(prior_id)) == path
        sandbox.fs.remove.assert_not_awaited()
        return dspy.Prediction(answer="Verified", history=dspy.History(messages=[]))

    monkeypatch.setattr(agent, "run_workspace_task", AsyncMock(side_effect=run_workspace_task))
    response = await offline.client.post(f"{offline.base}/chat", json=PAYLOAD)

    assert response.status_code == 200
    if cleanup_fails:
        assert offline.finish.await_args.kwargs["status"] == "failed"
        offline.daytona.v2.delete.assert_awaited_once()
    else:
        assert offline.finish.await_args.kwargs["status"] == "completed"
        assert "Verified" in response.text
    lookup.assert_awaited_once_with(offline.store, offline.store.session_id, prior_id)
    sandbox.fs.write_many.assert_awaited_once()
    (staged,) = sandbox.fs.write_many.await_args.args[0]
    sandbox.fs.remove.assert_awaited_once_with(staged, recursive=True)


@pytest.mark.parametrize(
    ("role", "cause"),
    [("primary", None), ("primary", BillingError("private")), ("decision", None)],
)
async def test_chat_billing_error_matches_failing_model(offline, monkeypatch, role, cause):
    runtime = api.app.state.runtime
    failure = dspy.LMBillingError("private provider billing details")
    failure.__cause__ = cause
    if role == "decision":
        decision_model = SimpleNamespace(model="typesafe:jev-test")
        monkeypatch.setattr(
            turn_routing, "request_decision_lm", AsyncMock(return_value=decision_model)
        )
        monkeypatch.setattr(turn_routing, "select_skills", Mock(side_effect=failure))
        run = AsyncMock(
            return_value=dspy.Prediction(answer="Hello", history=dspy.History(messages=[]))
        )
    else:
        run = AsyncMock(side_effect=failure)
        expected = (
            f"Billing failed while using workspace provider · {runtime.settings.llm_model}. "
            "Choose another model and retry."
        )
    monkeypatch.setattr(agent, "run_workspace_task", run)
    response = await offline.client.post(
        f"{offline.base}/chat",
        json={
            "messages": [{"role": "user", "parts": [{"type": "text", "text": "Hello"}]}],
            "pinned_skills": ["table"] if role == "primary" else [],
        },
    )
    assert response.status_code == 200
    frames = [
        json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: {")
    ]
    errors = [frame["errorText"] for frame in frames if frame["type"] == "error"]
    if role == "decision":
        assert not errors
        run.assert_awaited_once()
        assert not run.await_args.args[0].selection.active_skills
        assert any(
            frame["type"] == "data-run-activity" and frame["data"].get("routing_unavailable")
            for frame in frames
        )
    else:
        assert errors == [expected]
        run.assert_awaited_once()


async def test_post_sse_frames_and_persistence(offline, monkeypatch):
    child_id, nested_id = uuid4(), uuid4()
    offline.create_child.side_effect = [SimpleNamespace(id=child_id), SimpleNamespace(id=nested_id)]
    run_turn = chat_routes._run_turn
    sse_queue = None

    async def capture_queue(request, runtime, turn, queue, background):
        nonlocal sse_queue
        sse_queue = queue
        return await run_turn(request, runtime, turn, queue, background)

    monkeypatch.setattr(chat_routes, "_run_turn", capture_queue)

    async def complete(workspace):
        inputs = workspace.inputs
        run_id = workspace.run_id
        selection = workspace.selection
        emit = workspace.emit
        callbacks = workspace.callbacks
        task = inputs.task
        assert offline.store.checkouts == 0
        assert task == "Analyze @table" and selection.active_skills[0].name == "table"
        await emit(run_id, tool_api.RunStartedEvent("workspace"))
        await emit(run_id, tool_api.ReasoningEvent("Inspect the data"))
        await emit(run_id, tool_api.PythonExecStartedEvent(1, "```python\nprint(x)\n```"))
        assert sse_queue.full()
        await emit(run_id, tool_api.PythonExecProgressEvent(1, "skipped preview\n"))
        async with asyncio.timeout(2):
            while sse_queue.full():
                await asyncio.sleep(0)
        await emit(run_id, tool_api.PythonExecProgressEvent(1, "working\n"))
        await emit(run_id, tool_api.PythonExecFailedEvent(1, "NameError: x"))

        child = tool_api.ChildRun(str(child_id), run_id, 1, "subagent", "Read the table")
        assert await callbacks.on_child_start(child) == child_id
        await emit(run_id, tool_api.SubagentStartedEvent(child))
        await emit(child.id, tool_api.RunStartedEvent("workspace"))

        nested = tool_api.ChildRun(str(nested_id), child.id, 2, "llm_query", "Check the totals")
        assert await callbacks.on_child_start(nested) == nested_id
        await emit(child.id, tool_api.SubagentStartedEvent(nested))
        await emit(nested.id, tool_api.RunStartedEvent("llm_query"))
        await emit(nested.id, tool_api.RunResultEvent("Totals checked"))
        offline.finish.assert_not_awaited()
        assert offline.store.statements == []
        await callbacks.on_child_finish(nested, "completed", "Totals checked", None)
        await emit(child.id, tool_api.SubagentCompletedEvent(nested.id))

        await emit(child.id, tool_api.RunResultEvent("Table read"))
        assert offline.finish.await_count == 1
        assert offline.store.statements == []
        await callbacks.on_child_finish(child, "completed", "Table read", None)
        await emit(run_id, tool_api.SubagentCompletedEvent(child.id))
        await emit(run_id, tool_api.RunResultEvent("Verified"))
        return dspy.Prediction(answer="Verified", history=dspy.History(messages=[{"task": task}]))

    monkeypatch.setattr(agent, "run_workspace_task", complete)
    response = await offline.client.post(f"{offline.base}/chat", json=PAYLOAD)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["x-vercel-ai-ui-message-stream"] == "v1"
    assert response.headers["x-accel-buffering"] == "no"
    assert response.text.endswith("data: [DONE]\n\n")
    chunks = response.text.strip().split("\n\n")
    frames = [
        json.loads(next(line[6:] for line in chunk.splitlines() if line.startswith("data: ")))
        for chunk in chunks[:-1]
    ]
    activity = {frame["id"]: frame for frame in frames if frame["type"] == "data-run-activity"}
    assert frames[0]["type"] == "start"
    frames = [frame for frame in frames if frame["type"] != "data-run-activity"]
    assert [frame["type"] for frame in frames] == [
        "start",
        "data-skills",
        "data-file-tree",
        "reasoning-start",
        "reasoning-delta",
        "reasoning-end",
        "tool-input-start",
        "tool-input-delta",
        "tool-output-available",
        "tool-output-error",
        "tool-input-available",
        *["tool-output-available"] * 15,
        "data-file-tree",
        "data-turn-details",
        "text-start",
        "text-delta",
        "text-end",
        "finish",
    ]
    root_id = frames[0]["messageId"]
    for index, chunk in enumerate(chunks[:-1]):
        assert f"id: {root_id}:{index}" in chunk.splitlines()
    assert frames[1] == {
        "type": "data-skills",
        "id": f"{root_id}:skills",
        "data": {"skills": [{"name": "table", "score": 1.0, "source": "pinned"}]},
    }
    assert frames[2]["id"] == frames[-6]["id"] == f"{root_id}:file-tree"
    assert frames[-6]["data"]["files"][0]["path"] == "artifacts/report.txt"
    assert [frame["id"] for frame in frames[3:6]] == [f"{root_id}:1"] * 3
    assert frames[6]["toolCallId"] == frames[9]["toolCallId"] == f"{root_id}:2"
    assert frames[6]["inputEncoding"] == "text"
    assert frames[7]["inputTextDelta"] == "print(x)"
    assert frames[8] == {
        "type": "tool-output-available",
        "toolCallId": f"{root_id}:2",
        "output": "working\n",
        "preliminary": True,
    }
    assert frames[9]["errorText"] == "NameError: x"
    assert frames[10]["toolCallId"] == f"{root_id}:3"
    progress = frames[11:-6]
    assert all(frame["preliminary"] is True for frame in progress[:-1])
    assert progress[0]["output"] == {"id": str(child_id), "role": "assistant", "parts": []}

    nested_finish, child_finish, root_finish = offline.finish.await_args_list
    root_parts = [
        part for part in root_finish.kwargs["ui_parts"] if part["type"] != "data-run-activity"
    ]
    persisted_activity = {
        part["id"]: part
        for part in root_finish.kwargs["ui_parts"]
        if part["type"] == "data-run-activity"
    }
    assert activity == persisted_activity
    assert len(persisted_activity) == 4
    outcomes = {part["data"]["kind"]: part["data"] for part in persisted_activity.values()}
    assert outcomes["sandbox"]["reused"] is True
    assert outcomes["skill_route"]["pinned"] is True and outcomes["skill_route"]["skills"] == [
        "table"
    ]
    assert outcomes["memory"]["memories"] == 0 and outcomes["memory"]["procedures"] == 0
    assert outcomes["publish"]["status"] == "completed" and outcomes["publish"]["artifacts"] == 1
    child_parts = child_finish.kwargs["ui_parts"]
    assert progress[-1] == {
        "type": "tool-output-available",
        "toolCallId": f"{root_id}:3",
        "output": {"id": str(child_id), "role": "assistant", "parts": child_parts},
        "preliminary": False,
    }
    assert child_parts[2]["output"] == {
        "id": str(nested_id),
        "role": "assistant",
        "parts": nested_finish.kwargs["ui_parts"],
    }
    assert child_parts[2]["preliminary"] is False
    assert root_parts[-3]["output"] == progress[-1]["output"]
    assert root_parts[1] == frames[-6]
    assert "output" not in root_parts[3]
    assert [item["path"] for item in root_finish.kwargs["files"]] == ["artifacts/report.txt"]
    assert offline.store.files[(offline.store.session_id, "artifacts/report.txt")].size_bytes == 6
    assert offline.create_child.await_count == 2
    assert [call.kwargs["status"] for call in offline.finish.await_args_list] == [
        "completed",
        "completed",
        "completed",
    ]
    assert offline.store.statements == []
    assert offline.finish.await_args.kwargs["answer"] == "Verified"
    assert offline.finish.await_args.kwargs["ui_parts"][-1]["text"] == "Verified"
    assert offline.store.session.history_json == {"messages": []}
    assert not offline.store.active and offline.store.checkouts == 0
    offline.memory.assert_awaited_once()


@pytest.mark.parametrize(
    ("limit", "expected"),
    [
        ("artifact_max_files", "exceed the count limit (1)"),
        (None, "exceed the count limit (32)"),
        ("artifact_max_file_bytes", "exceeds the per-file limit (1 bytes)"),
        ("artifact_max_total_bytes", "exceed the per-turn size limit (1 bytes)"),
    ],
)
async def test_publication_limits_reject_entire_batch_before_transfer(
    offline, monkeypatch, limit, expected
):
    runtime = api.app.state.runtime
    if limit is not None:
        api.app.state.runtime = replace(
            runtime, settings=runtime.settings.model_copy(update={limit: 1})
        )
    monkeypatch.setattr(
        agent,
        "run_workspace_task",
        AsyncMock(
            return_value=dspy.Prediction(answer="Generated", history=dspy.History(messages=[]))
        ),
    )
    monkeypatch.setattr(
        turn_workspace,
        "list_new_artifacts",
        AsyncMock(
            return_value=[
                {"path": "/workspace/artifacts/first.txt", "sha256": "a" * 64, "size_bytes": 1},
                {"path": "/workspace/artifacts/second.txt", "sha256": "b" * 64, "size_bytes": 2},
            ]
        ),
    )

    if limit is None:
        turn_workspace.list_new_artifacts.return_value = [
            {"path": f"/workspace/artifacts/{i}.txt", "sha256": "a" * 64, "size_bytes": 1}
            for i in range(33)
        ]

    response = await offline.client.post(f"{offline.base}/chat", json=PAYLOAD)

    assert response.status_code == 200
    assert response.text.endswith("data: [DONE]\n\n")
    assert expected in response.text
    assert offline.finish.await_args.kwargs["status"] == "failed"
    offline.pull.assert_not_awaited()
    offline.storage.put.assert_not_awaited()


async def test_artifact_scan_limit_prevents_publication_but_keeps_committed_bytes(
    offline, monkeypatch
):
    runtime = api.app.state.runtime
    api.app.state.runtime = replace(
        runtime, settings=runtime.settings.model_copy(update={"artifact_scan_max_entries": 2})
    )
    path = "artifacts/committed.txt"
    original = b"previously published"
    offline.storage.seed(offline.store, path, original)
    monkeypatch.setattr(
        agent,
        "run_workspace_task",
        AsyncMock(
            return_value=dspy.Prediction(answer="Generated", history=dspy.History(messages=[]))
        ),
    )
    scan = AsyncMock(
        side_effect=workspace_files.ArtifactScanLimit("Artifact scan exceeded its limit")
    )
    monkeypatch.setattr(turn_workspace, "list_new_artifacts", scan)

    response = await offline.client.post(f"{offline.base}/chat", json=PAYLOAD)

    assert response.status_code == 200 and "Artifact scan exceeded its limit" in response.text
    assert response.text.endswith("data: [DONE]\n\n")
    assert scan.await_args.kwargs["settings"].artifact_scan_max_entries == 2
    assert offline.finish.await_args.kwargs["status"] == "failed"
    offline.pull.assert_not_awaited()
    offline.storage.put.assert_not_awaited()
    download = await offline.client.get(f"{offline.base}/files/{path}")
    assert download.status_code == 200 and download.content == original


async def test_artifact_size_change_does_not_reach_object_storage(offline, monkeypatch):
    monkeypatch.setattr(
        agent,
        "run_workspace_task",
        AsyncMock(
            return_value=dspy.Prediction(answer="Generated", history=dspy.History(messages=[]))
        ),
    )
    offline.remote_files["artifacts/report.txt"] = b"more bytes than the scan reported"

    response = await offline.client.post(f"{offline.base}/chat", json=PAYLOAD)

    assert response.status_code == 200
    assert "An artifact changed size during publication" in response.text
    assert offline.finish.await_args.kwargs["status"] == "failed"
    offline.pull.assert_awaited_once()
    offline.storage.put.assert_not_awaited()


@pytest.mark.parametrize("commit_before_error", [False, True], ids=["rejected", "lost_ack"])
async def test_artifact_activity_follows_the_commit_outcome(
    offline, monkeypatch, commit_before_error
):
    offline.store.session.daytona_sandbox_id = None
    monkeypatch.setattr(
        turn_workspace, "allocate_session_sandbox", AsyncMock(return_value=offline.sandbox)
    )
    monkeypatch.setattr(turn_workspace, "prepare_sandbox", AsyncMock())
    run = AsyncMock(
        return_value=dspy.Prediction(answer="Verified", history=dspy.History(messages=[]))
    )
    monkeypatch.setattr(agent, "run_workspace_task", run)

    async def fail_commit(*args, **kwargs):
        assert kwargs["files"][0]["path"] == "artifacts/report.txt"
        if commit_before_error:
            assert await offline.store.finish(*args, **kwargs)
            offline.finish.side_effect = None
            offline.finish.return_value = False
        else:
            offline.finish.side_effect = offline.store.finish
        raise OSError("private commit diagnostics")

    offline.finish.side_effect = fail_commit
    response = await offline.client.post(f"{offline.base}/chat", json=PAYLOAD)
    assert response.text.endswith("data: [DONE]\n\n")
    assert "private commit diagnostics" not in response.text
    assert "Verified" not in response.text and "artifacts/report.txt" not in response.text
    assert offline.finish.await_count == 2
    if commit_before_error:
        frames = [
            json.loads(line[6:])
            for line in response.text.splitlines()
            if line.startswith("data: {")
        ]
        assert frames[-1] == {"type": "error", "errorText": "Could not confirm the turn outcome."}
        assert not any(frame["type"] == "data-turn-details" for frame in frames)
        assert all(
            frame["data"]["status"] == "running"
            for frame in frames
            if frame["type"] == "data-run-activity" and frame["data"]["kind"] == "publish"
        )
        files = await offline.client.get(f"{offline.base}/files")
        assert files.status_code == 200
        assert [file["path"] for file in files.json()] == ["artifacts/report.txt"]
        return

    final = offline.finish.await_args.kwargs
    assert final["status"] == "failed"
    rows = {
        part["data"]["kind"]: part["data"]
        for part in final["ui_parts"]
        if part["type"] == "data-run-activity"
    }
    assert rows["sandbox"]["reused"] is False
    assert rows["publish"]["status"] == "failed"
    assert "artifacts" not in rows["publish"]


async def test_failed_cleanup_after_publication_saves_no_answer(offline, monkeypatch):
    def session_tools(_sessionmaker, _session_id, _sandbox, _prior_turns, staged, _timeout):
        staged.push_async_callback(AsyncMock(side_effect=SandboxCleanupError("private path")))
        return []

    monkeypatch.setattr(turns, "session_tools", session_tools)
    monkeypatch.setattr(
        agent,
        "run_workspace_task",
        AsyncMock(
            return_value=dspy.Prediction(answer="Verified", history=dspy.History(messages=[]))
        ),
    )

    response = await offline.client.post(f"{offline.base}/chat", json=PAYLOAD)

    assert response.text.endswith("data: [DONE]\n\n")
    assert "Verified" not in response.text and "private path" not in response.text
    offline.storage.put.assert_awaited_once()
    offline.finish.assert_awaited_once()
    final = offline.finish.await_args.kwargs
    assert final["status"] == "failed" and final["retire_sandbox_id"] == "test-sandbox"
    assert not {"answer", "files"} & final.keys()
    # The answer and its files were never stored, so the transcript shows neither.
    assert not {"text", "data-file-tree"} & {part["type"] for part in final["ui_parts"]}


async def test_rejected_transcript_releases_run_and_retires_vm(offline, monkeypatch):
    async def reject_once(*args, **kwargs):
        offline.finish.side_effect = offline.store.finish
        raise DataError(None, None, ValueError("Rejected transcript"))

    async def interrupt(workspace):
        run_id = workspace.run_id
        callbacks = workspace.callbacks
        await callbacks.on_child_start(
            tool_api.ChildRun("placeholder", run_id, 1, "subagent", "Read")
        )
        raise RuntimeError("interrupted")

    monkeypatch.setattr(agent, "run_workspace_task", interrupt)
    offline.finish.side_effect = reject_once
    response = await offline.client.post(f"{offline.base}/chat", json=PAYLOAD)
    assert response.text.endswith("data: [DONE]\n\n")
    terminal = offline.finish.await_args.kwargs
    assert terminal["status"] == "failed"
    assert [part["type"] for part in terminal["ui_parts"]] == ["data-turn-details"]
    assert offline.finish.await_args_list[0].kwargs["child_snapshots"] == {
        offline.create_child.return_value.id: []
    }
    assert terminal["child_snapshots"] == {}
    assert terminal["retire_sandbox_id"] == "test-sandbox"
    assert not offline.store.active
    offline.daytona.v2.delete.assert_awaited_once_with("test-sandbox", timeout=30)


@pytest.mark.parametrize(
    ("status", "retry"), [("failed", False), ("failed", True), ("cancelled", False)]
)
async def test_incomplete_child_snapshot_survives_root_teardown(
    offline, monkeypatch, status, retry
):
    async def interrupt(workspace):
        run_id = workspace.run_id
        emit = workspace.emit
        callbacks = workspace.callbacks
        await emit(run_id, tool_api.RunStartedEvent("workspace"))
        child_id = await callbacks.on_child_start(
            tool_api.ChildRun("placeholder", run_id, 1, "subagent", "Read the table")
        )
        child = tool_api.ChildRun(str(child_id), run_id, 1, "subagent", "Read the table")
        await emit(run_id, tool_api.SubagentStartedEvent(child))
        await emit(child.id, tool_api.RunStartedEvent("workspace"))
        await emit(child.id, tool_api.PythonExecStartedEvent(1, "print('working')"))
        await emit(child.id, tool_api.WebCallEvent("request-1", "web_open", "https://example.org"))
        assert offline.store.statements == []
        offline.finish.assert_not_awaited()
        if status == "cancelled":
            raise asyncio.CancelledError
        raise RuntimeError("Turn interrupted before the child was finalized")

    monkeypatch.setattr(agent, "run_workspace_task", interrupt)
    if retry:

        async def fail_first_write(*_args, **_kwargs):
            offline.finish.side_effect = offline.store.finish
            raise OperationalError(
                None, None, OSError("Connection lost"), connection_invalidated=True
            )

        offline.finish.side_effect = fail_first_write
    response = await offline.client.post(f"{offline.base}/chat", json=PAYLOAD)
    assert response.status_code == 200
    assert ("data: [DONE]" in response.text) is (status == "failed")
    assert offline.finish.await_count == (2 if retry else 1)
    assert offline.finish.await_args.kwargs["status"] == status
    root_parts = [
        part
        for part in offline.finish.await_args.kwargs["ui_parts"]
        if part["type"] != "data-run-activity"
    ]
    child_part, web_part, details = root_parts[-3:]
    assert web_part["data"]["outcome"] == "interrupted"
    assert details["data"]["completion"] == status
    if status == "failed":
        events = [
            json.loads(line[6:])
            for line in response.text.splitlines()
            if line.startswith("data: {")
        ]
        assert web_part in events and details in events
    assert child_part["preliminary"] is True
    parts = child_part["output"]["parts"]
    assert parts[-1]["state"] == "input-streaming"
    assert parts[-1]["input"] == "print('working')"

    for attempt in offline.finish.await_args_list:
        assert attempt.kwargs["child_snapshots"] == {offline.create_child.return_value.id: parts}
    assert offline.store.statements == []


@pytest.mark.parametrize("asgi_version", ["2.3", "2.4"])
async def test_disconnect_aborts_context_and_cancels_run(
    offline,
    asgi_version,
    trace_uri,
):
    uri = trace_uri
    # Initialize the SQLite tracking store before timing worker startup.
    tracking = mlflow.MlflowClient(tracking_uri=uri)
    runtime = api.app.state.runtime
    api.app.state.runtime = replace(
        runtime,
        settings=runtime.settings.model_copy(update={"mlflow_tracking_uri": uri}),
    )
    executing = asyncio.Event()
    disconnected = asyncio.Event()
    frames = asyncio.Queue()
    cursor = 0

    async def write_stdin(message):
        request = json.loads(message)
        if "Verified" in request.get("code", ""):
            executing.set()
        else:
            frame = f"\x1e{request['token']} " + json.dumps({"kind": "done"}) + "\n"
            frames.put_nowait(base64.b64encode(frame.encode()))

    async def logs(**_options):
        nonlocal cursor
        while True:
            data = await frames.get()
            cursor += 1
            yield SimpleNamespace(
                type="log", cursor=str(cursor), frame=SimpleNamespace(channel="stdout", data=data)
            )

    sandbox = offline.sandbox
    worker = SimpleNamespace(
        id="worker-1", write_stdin=write_stdin, stream_logs=logs, delete=AsyncMock()
    )
    sandbox.process = SimpleNamespace(start=AsyncMock(return_value=worker), kill_all=AsyncMock())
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

    sent = []

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": asgi_version},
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
        await asyncio.wait_for(executing.wait(), timeout=3)
        root_id = offline.store.active
        assert root_id and offline.store.checkouts == 0
        assert sent[0]["status"] == 200
        version_response = await offline.client.post(f"{offline.base}/chat", json=PAYLOAD)
        assert version_response.status_code == 409
    finally:
        disconnected.set()
        await asyncio.wait_for(request, timeout=2)

    worker.delete.assert_awaited_once()
    sandbox.process.kill_all.assert_awaited_once_with(
        tag=sandbox.process.start.await_args.kwargs["tag"], timeout=10
    )
    assert offline.finish.await_args.args == (offline.store, root_id)
    assert offline.finish.await_args.kwargs["status"] == "cancelled"
    final_parts = offline.finish.await_args.kwargs["ui_parts"]
    part = next(part for part in final_parts if part.get("state") == "input-streaming")
    details = next(part for part in final_parts if part["type"] == "data-turn-details")
    activity_rows = [
        part["data"]
        for part in offline.finish.await_args.kwargs["ui_parts"]
        if part["type"] == "data-run-activity"
    ]
    assert [row["status"] for row in activity_rows if row["kind"] == "worker"] == ["completed"]
    assert all(row["status"] != "running" for row in activity_rows)
    assert details["data"]["runtime"] == "dspy.RLM"
    assert details["data"]["root_actions"] == 1
    assert details["data"]["completion"] == "cancelled"
    assert part["state"] == "input-streaming"
    assert part["input"] == "SUBMIT('Verified', [])"
    assert offline.store.active is None and offline.store.checkouts == 0
    assert not any(b"[DONE]" in message.get("body", b"") for message in sent)
    offline.memory.assert_not_awaited()
    mlflow.flush_trace_async_logging()
    traces = tracking.search_traces(
        locations=["0"],
        filter_string=f"tag.`fleet.run_id` = '{root_id}'",
    )
    assert len(traces) == 1
    assert traces[0].info.tags["fleet.outcome"] == "cancelled"
    assert traces[0].info.response_preview == "cancelled during rlm"
