"""Thread lifecycle, streaming, publication and failure recovery through HTTP."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import subprocess
import sys
import threading
from contextlib import asynccontextmanager
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import dspy
import fastapi.routing
import mlflow
import pytest
from botocore.exceptions import ClientError
from botocore.response import StreamingBody
from dspy.clients.base_lm import GLOBAL_HISTORY
from dspy.utils.dummies import DummyLM
from sqlalchemy import create_engine
from sqlalchemy.exc import DataError
from starlette.requests import ClientDisconnect
from support.models import BlockedModel, IdleInterpreter, PromptCapture
from support.sandbox import LocalSandbox
from support.workspace import PAYLOAD, OfflineStorage

from fleet_rlm import api
from fleet_rlm.api import chat as chat_routes
from fleet_rlm.api import deps as dependencies
from fleet_rlm.api import sessions as session_routes
from fleet_rlm.config import Settings, scrub_secrets
from fleet_rlm.db import knowledge, models, sessions
from fleet_rlm.llm import factory
from fleet_rlm.memory import module as memories_api
from fleet_rlm.rlm import agent
from fleet_rlm.rlm import tools as tool_api
from fleet_rlm.sandbox import daytona as daytona_host
from fleet_rlm.sandbox import files as sandbox_files
from fleet_rlm.skills import registry
from fleet_rlm.skills import router as skills_router
from fleet_rlm.storage import (
    ObjectStorage,
    StorageError,
    StorageIntegrityError,
)
from fleet_rlm.turn import runner as turns
from fleet_rlm.turn import sse as ui_stream
from fleet_rlm.turn import workspace as turn_workspace
from fleet_rlm.turn.sse import LiveRun
from fleet_rlm.turn.state import TurnPermit


def chat_connection(path, disconnected, *, spec_version="2.4", fail_send=True):
    """Build raw ASGI arguments for a chat request whose client leaves at `disconnected`."""
    request_sent = False
    sent: list[dict] = []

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
        if fail_send and disconnected.is_set():
            raise OSError("Client disconnected")
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": spec_version},
        "method": "POST",
        "scheme": "https",
        "path": path,
        "root_path": "",
        "query_string": b"",
        "headers": [
            (b"authorization", b"Bearer offline-token"),
            (b"content-type", b"application/json"),
        ],
    }
    return (scope, receive, send), sent


async def stop_run(offline) -> None:
    """Press Stop on the thread's live run."""
    run = (await offline.client.get(f"{offline.base}/runs/active")).json()["run_id"]
    assert (await offline.client.post(f"{offline.base}/runs/{run}/cancel")).status_code == 204


async def test_thread_upload_chat_replay_and_retry_deletion(offline, monkeypatch, tmp_path):
    client = offline.client
    created = await client.post("/api/sessions", json={"project_id": str(offline.store.project_id)})
    assert created.status_code == 201
    sid = UUID(created.json()["id"])
    path = f"/api/sessions/{sid}"
    uploaded = await client.post(path + "/files", files={"file": ("rows.csv", b"a,b")})
    assert uploaded.status_code == 201

    sandbox = LocalSandbox(tmp_path)
    sandbox.upload_file = AsyncMock()
    monkeypatch.setattr(sandbox, "download_file", offline.pull)
    monkeypatch.setattr(turn_workspace, "allocate_session_sandbox", AsyncMock(return_value=sandbox))
    monkeypatch.setattr(turn_workspace, "prepare_sandbox", AsyncMock())
    response = await client.post(path + "/chat", json=PAYLOAD)
    assert response.status_code == 200 and response.text.endswith("data: [DONE]\n\n")
    frames = [
        json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: {")
    ]
    assert frames[-1]["type"] == "finish"
    assert any(frame.get("delta") == "Verified" for frame in frames)
    messages = (await client.get(path + "/messages")).json()
    assert messages[-1]["id"] == frames[0]["messageId"]
    assert messages[-1]["parts"][-1]["text"] == "Verified"
    assert (await client.get(path + "/files/artifacts/report.txt")).content == b"report"
    assert (await client.get(path + "/files/files/rows.csv")).content == b"a,b"

    assert offline.store.sessions[sid].daytona_sandbox_id == sandbox.id
    offline.daytona.v2.delete.side_effect = daytona_host.DaytonaError(
        "Gateway down", status_code=503
    )
    deletion = await client.delete(path)
    assert deletion.status_code == 503
    assert (await client.get(path)).json()["deleting"]
    assert (await client.get(path + "/files")).status_code == 404
    offline.daytona.v2.delete.side_effect = None
    deletion = await client.delete(path)
    assert deletion.status_code == 204
    assert (await client.get(path)).status_code == 404


@pytest.mark.parametrize("removed", [True, False])
async def test_thread_deletion_sweeps_only_when_it_removed_the_row(offline, monkeypatch, removed):
    release = AsyncMock(return_value=removed)
    sweep = AsyncMock()
    monkeypatch.setattr(session_routes, "release_deleting_session", release)
    monkeypatch.setattr(session_routes, "sweep_objects", sweep)

    deletion = await offline.client.delete(offline.base)

    assert deletion.status_code == 204
    release.assert_awaited_once()
    assert sweep.await_count == int(removed)


async def test_chat_recovers_inline_documents_with_empty_recent_history(offline, monkeypatch):
    original_id = uuid4()
    prompt = "ledger\n" + "x" * 20_000 + "\nlast row"
    monkeypatch.setattr(
        sessions, "list_unpublished_inline_documents", AsyncMock(return_value=[original_id])
    )
    monkeypatch.setattr(sessions, "get_session_prior_prompt", AsyncMock(return_value=prompt))
    monkeypatch.setattr(
        sessions, "list_saved_results", AsyncMock(return_value=[{"run_id": str(original_id)}])
    )
    monkeypatch.setattr(
        sessions, "get_saved_result", AsyncMock(return_value="Previous saved total")
    )

    def run_result(value):
        return SimpleNamespace(exit_code=0, stdout=value)

    offline.sandbox.process = SimpleNamespace(run=AsyncMock(return_value=run_result("")))
    files = offline.sandbox.fs
    files.write_many = AsyncMock(return_value=SimpleNamespace(errors=()))
    files.remove = AsyncMock()

    async def run_workspace_task(workspace):
        path = sessions.inline_document_path(original_id)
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
    stored = offline.store.files[
        (offline.store.session_id, sessions.inline_document_path(original_id))
    ]
    assert stored.sha256 == hashlib.sha256(prompt.encode()).hexdigest()
    offline.sandbox.fs.remove.assert_awaited_once()


async def test_ui_stream_marks_only_terminal_python_output_as_submission():
    frames = []
    snapshots_at_marker = []

    async def emit(frame):
        frames.append(frame)
        if frame["type"] == "data-python-submission":
            snapshots_at_marker.append(stream.snapshot("root"))

    stream = ui_stream.UiStream("root", emit)
    payload = {"answer": "5", "artifact_paths": []}
    for execution_id, submission in enumerate((False, True)):
        await stream.publish("root", tool_api.PythonExecStartedEvent(execution_id, "run()"))
        if submission:
            await stream.publish(
                "root", tool_api.PythonExecProgressEvent(execution_id, "working\n")
            )
        await stream.publish(
            "root", tool_api.PythonExecCompletedEvent(execution_id, payload, submission=submission)
        )

    ordinary, preview, marker, submitted = [
        frame
        for frame in frames
        if frame["type"] in {"tool-output-available", "data-python-submission"}
    ]
    assert ordinary["output"] == submitted["output"] == payload
    assert preview["preliminary"] is True and preview["output"] == "working\n"
    assert preview["toolCallId"] == submitted["toolCallId"]
    assert marker["data"] == {"tool_call_id": submitted["toolCallId"]}
    assert ordinary["toolCallId"] != submitted["toolCallId"]
    assert snapshots_at_marker == [stream.snapshot("root")]
    _, final_part, persisted_marker = snapshots_at_marker[0]
    assert persisted_marker == marker
    assert final_part["output"] == payload and "preliminary" not in final_part


async def test_post_sse_frames_and_persistence(offline, monkeypatch):
    child_id, nested_id = uuid4(), uuid4()

    async def complete(workspace):
        inputs = workspace.inputs
        run_id = workspace.run_id
        selection = workspace.selection
        emit = workspace.emit
        task = inputs.task
        assert offline.store.checkouts == 0
        assert task == "Analyze @table" and selection.active_skills[0].name == "table"
        await emit(run_id, tool_api.RunStartedEvent("workspace"))
        await emit(run_id, tool_api.PythonExecStartedEvent(1, "```python\nprint(x)\n```"))
        await emit(run_id, tool_api.PythonExecProgressEvent(1, "working\n"))
        await emit(run_id, tool_api.PythonExecFailedEvent(1, "NameError: x"))

        child = tool_api.ChildRun(str(child_id), run_id, "subagent", "Read the table")
        await emit(run_id, tool_api.SubagentStartedEvent(child))
        await emit(child.id, tool_api.RunStartedEvent("workspace"))

        nested = tool_api.ChildRun(str(nested_id), child.id, "llm_query", "Check the totals")
        await emit(child.id, tool_api.SubagentStartedEvent(nested))
        await emit(nested.id, tool_api.RunStartedEvent("llm_query"))
        await emit(nested.id, tool_api.RunResultEvent("Totals checked"))
        offline.finish.assert_not_awaited()
        assert offline.store.statements == []
        await emit(child.id, tool_api.SubagentCompletedEvent(nested.id))

        await emit(child.id, tool_api.RunResultEvent("Table read"))
        assert offline.store.statements == []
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
    assert frames[3]["toolCallId"] == frames[6]["toolCallId"] == f"{root_id}:1"
    assert frames[3]["inputEncoding"] == "text"
    assert frames[4]["inputTextDelta"] == "print(x)"
    assert frames[5] == {
        "type": "tool-output-available",
        "toolCallId": f"{root_id}:1",
        "output": "working\n",
        "preliminary": True,
    }
    assert frames[6]["errorText"] == "NameError: x"
    assert frames[7]["toolCallId"] == f"{root_id}:2"
    progress = frames[8:-6]
    assert all(frame["preliminary"] is True for frame in progress[:-1])
    assert progress[0]["output"] == {"id": str(child_id), "role": "assistant", "parts": []}

    root_finish = offline.finish.await_args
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
    child_parts = progress[-1]["output"]["parts"]
    assert progress[-1] == {
        "type": "tool-output-available",
        "toolCallId": f"{root_id}:2",
        "output": {"id": str(child_id), "role": "assistant", "parts": child_parts},
        "preliminary": False,
    }
    nested = child_parts[2]["output"]
    assert (nested["id"], nested["role"]) == (str(nested_id), "assistant")
    assert nested["parts"][-1]["text"] == "Totals checked"
    assert child_parts[-1]["text"] == "Table read"
    assert child_parts[2]["preliminary"] is False
    assert root_parts[-3]["output"] == progress[-1]["output"]
    assert root_parts[1] == frames[-6]
    assert "output" not in root_parts[2]
    assert [item.path for item in root_finish.kwargs["files"]] == ["artifacts/report.txt"]
    assert offline.store.files[(offline.store.session_id, "artifacts/report.txt")].size_bytes == 6
    offline.finish.assert_awaited_once()
    assert offline.finish.await_args.kwargs["status"] == "completed"
    assert offline.store.statements == []
    assert offline.finish.await_args.kwargs["answer"] == "Verified"
    assert offline.finish.await_args.kwargs["ui_parts"][-1]["text"] == "Verified"
    assert not offline.store.active and offline.store.checkouts == 0
    offline.memory.assert_awaited_once()


@pytest.mark.parametrize(
    ("limit", "expected"),
    [
        ("artifact_scan_max_entries", "Artifact scan exceeded its limit"),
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

    path = "artifacts/committed.txt"
    offline.storage.seed(offline.store, path, b"previously published")
    if limit == "artifact_scan_max_entries":
        turn_workspace.list_new_artifacts.side_effect = sandbox_files.ArtifactScanLimit(expected)
    elif limit is None:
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
    download = await offline.client.get(f"{offline.base}/files/{path}")
    assert download.status_code == 200 and download.content == b"previously published"
    if limit == "artifact_scan_max_entries":
        assert (
            turn_workspace.list_new_artifacts.await_args.kwargs[
                "settings"
            ].artifact_scan_max_entries
            == 1
        )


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
        assert kwargs["files"][0].path == "artifacts/report.txt"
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
        staged.push_async_callback(
            AsyncMock(side_effect=daytona_host.SandboxCleanupError("private path"))
        )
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
        child = tool_api.ChildRun("child", run_id, "subagent", "Read")
        await workspace.emit(run_id, tool_api.SubagentStartedEvent(child))
        raise RuntimeError("interrupted")

    monkeypatch.setattr(agent, "run_workspace_task", interrupt)
    offline.finish.side_effect = reject_once
    response = await offline.client.post(f"{offline.base}/chat", json=PAYLOAD)
    assert response.text.endswith("data: [DONE]\n\n")
    terminal = offline.finish.await_args.kwargs
    assert terminal["status"] == "failed"
    assert [part["type"] for part in terminal["ui_parts"]] == ["data-turn-details"]
    rejected = offline.finish.await_args_list[0].kwargs["ui_parts"]
    assert "tool-subagent" in {part["type"] for part in rejected}
    assert terminal["retire_sandbox_id"] == "test-sandbox"
    assert not offline.store.active
    offline.daytona.v2.delete.assert_awaited_once_with("test-sandbox", timeout=30)


@pytest.mark.parametrize("asgi_version", ["2.3", "2.4"])
async def test_stop_aborts_context_and_cancels_run(
    offline,
    asgi_version,
    trace_uri,
    monkeypatch,
):
    # From ASGI 2.4 a server reports a closed tab when Fleet next sends, at the latest with a ping.
    monkeypatch.setattr(fastapi.routing, "_PING_INTERVAL", 0.05)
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
    connection, sent = chat_connection(
        f"{offline.base}/chat",
        disconnected,
        spec_version=asgi_version,
        fail_send=asgi_version == "2.4",
    )
    request = asyncio.create_task(api.app(*connection))
    try:
        await asyncio.wait_for(executing.wait(), timeout=30)
        root_id = offline.store.active
        assert root_id and offline.store.checkouts == 0
        assert sent[0]["status"] == 200
        version_response = await offline.client.post(f"{offline.base}/chat", json=PAYLOAD)
        assert version_response.status_code == 409
    finally:
        disconnected.set()
        [error] = await asyncio.gather(asyncio.wait_for(request, timeout=2), return_exceptions=True)
    if asgi_version == "2.4":
        assert error.subgroup(ClientDisconnect)
    else:
        assert error is None

    # The viewer is gone and the run carries on until Stop.
    assert offline.store.active == root_id
    offline.finish.assert_not_awaited()
    await stop_run(offline)
    await asyncio.wait_for(asyncio.gather(*runtime.run_tasks), timeout=2)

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


async def test_active_root_is_http_409(offline):
    offline.store.active = uuid4()
    response = await offline.client.post(f"{offline.base}/chat", json=PAYLOAD)
    assert response.status_code == 409
    assert response.headers["content-type"] == "application/json"
    offline.daytona.v2.get.assert_not_awaited()
    offline.finish.assert_not_awaited()


@pytest.mark.parametrize("source", ["workspace_overrides", "settings_snapshot"])
@pytest.mark.parametrize("invalid_object", [False, True])
async def test_chat_rejects_invalid_workspace_settings_without_lm_call_or_stranded_run(
    offline, monkeypatch, source, invalid_object
):
    secret = "sk-secret-invalid-setting-42"
    invalid = [secret] if invalid_object else {"rlm_max_iters": secret}
    if source == "workspace_overrides":
        offline.store.workspace_overrides = invalid
    else:
        original_start = offline.store.start_run

        async def start_with_bad_snapshot(*args, **kwargs):
            run = await original_start(*args, **kwargs)
            run.settings_snapshot = invalid
            return run

        monkeypatch.setattr(sessions, "start_run", start_with_bad_snapshot)

    run_task = AsyncMock(side_effect=AssertionError("LM must not run with invalid settings"))
    monkeypatch.setattr(agent, "run_workspace_task", run_task)
    open_lm = AsyncMock(side_effect=AssertionError("LM must not open with invalid settings"))
    monkeypatch.setattr(turns, "open_chat_model", open_lm)

    response = await offline.client.post(f"{offline.base}/chat", json=PAYLOAD)
    assert response.status_code == 200 and response.text.endswith("data: [DONE]\n\n")
    frames = [
        json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: {")
    ]
    error_frames = [frame for frame in frames if frame.get("type") == "error"]
    assert error_frames
    assert "Saved workspace settings are invalid. Reset Settings." in error_frames[0]["errorText"]
    assert secret not in response.text
    run_task.assert_not_awaited()
    open_lm.assert_not_called()
    offline.daytona.v2.get.assert_not_awaited()
    offline.finish.assert_awaited_once()
    assert offline.finish.await_args.kwargs["status"] == "failed"
    assert offline.store.active_by_session == {}


async def test_turn_keeps_pinned_settings_snapshot(offline, monkeypatch, tmp_path):
    offline.store.workspace_overrides = {"rlm_max_iters": 12}
    original_start = offline.store.start_run

    async def admit_then_edit(*args, **kwargs):
        run = await original_start(*args, **kwargs)
        run.settings_snapshot = dict(offline.store.workspace_overrides)
        # Simulate a Settings PATCH landing right after turn admission.
        offline.store.workspace_overrides = {"rlm_max_iters": 30}
        return run

    seen_iters: list[int] = []

    async def capture_task(workspace, *_args, **_kwargs):
        seen_iters.append(workspace.settings.rlm_max_iters)
        return dspy.Prediction(answer="Pinned", artifact_paths=[])

    sandbox = LocalSandbox(tmp_path)
    monkeypatch.setattr(sessions, "start_run", admit_then_edit)
    monkeypatch.setattr(turn_workspace, "allocate_session_sandbox", AsyncMock(return_value=sandbox))
    monkeypatch.setattr(turn_workspace, "prepare_sandbox", AsyncMock())
    monkeypatch.setattr(agent, "run_workspace_task", capture_task)

    response = await offline.client.post(f"{offline.base}/chat", json=PAYLOAD)
    assert response.status_code == 200 and response.text.endswith("data: [DONE]\n\n")
    assert seen_iters == [12]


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
            raise daytona_host.SandboxStartupError("create response unavailable")
        return recovered

    monkeypatch.setattr(turn_workspace, "allocate_session_sandbox", AsyncMock(side_effect=allocate))
    prepare = AsyncMock()
    monkeypatch.setattr(turn_workspace, "prepare_sandbox", prepare)
    first_id = offline.store.active_by_session[sid] = uuid4()
    with pytest.raises(daytona_host.SandboxStartupError, match="create response"):
        await turn_workspace.chat_sandbox(
            api.app.state.runtime,
            session,
            offline.settings,
            owner_run_id=first_id,
        )
    pending = session.pending_sandbox_name
    replacement_id = offline.store.active_by_session[sid] = uuid4()
    sandbox = await turn_workspace.chat_sandbox(
        api.app.state.runtime,
        session,
        offline.settings,
        owner_run_id=replacement_id,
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
    deletion = await offline.client.delete(base)
    assert deletion.status_code == 409
    offline.store.active_by_session.pop(sid)
    listed = (await offline.client.get(base + "/files")).json()
    assert [file["path"] for file in listed] == ["files/sales.csv"]
    deletion = await offline.client.delete(base)
    assert deletion.status_code == 204


async def test_session_conflict_retries_once_and_releases_capacity(offline, monkeypatch):
    slots = asyncio.Semaphore(1)
    api.app.state.runtime = replace(api.app.state.runtime, turn_semaphore=slots)
    offline.store.active = uuid4()

    async def attempt():
        offline.reap.reset_mock()
        response = await offline.client.post(f"{offline.base}/chat", json=PAYLOAD)
        offline.reap.assert_awaited_once_with(
            offline.store,
            offline.settings.stale_run_timeout_seconds,
            session_id=offline.store.session_id,
        )
        assert slots._value == 1
        return response

    assert (await attempt()).status_code == 409
    # Another writer wins after the stale run was reaped.
    offline.reap.return_value = 1
    assert (await attempt()).status_code == 409

    async def recover(*args, **kwargs):
        offline.store.active = None
        return 1

    offline.reap.side_effect = recover
    monkeypatch.setattr(
        agent,
        "run_workspace_task",
        AsyncMock(
            return_value=dspy.Prediction(answer="Recovered", history=dspy.History(messages=[]))
        ),
    )
    response = await attempt()
    assert response.status_code == 200 and "Recovered" in response.text


async def test_orphan_exiting_before_finalization_keeps_turn_permit():
    slots = asyncio.BoundedSemaphore(1)
    await slots.acquire()
    permit = TurnPermit(slots)
    worker = asyncio.get_running_loop().create_future()
    permit.defer_to(worker)

    worker.set_result(None)
    await asyncio.sleep(0)  # Run worker completion callbacks before finalization.
    assert slots.locked()

    permit.release()
    permit.release()
    assert not slots.locked()


async def test_cancelled_blocked_sync_lm_holds_turn_semaphore_until_orphan_exits(
    offline, monkeypatch, caplog, tmp_path
):
    from time import monotonic

    monkeypatch.setattr(fastapi.routing, "_PING_INTERVAL", 0.05)
    monkeypatch.setattr(chat_routes, "_CHAT_ADMISSION_SECONDS", 0.1)
    offline.sandbox.process = LocalSandbox(tmp_path)
    slots = asyncio.Semaphore(1)
    grace = 0.2
    runtime = replace(
        api.app.state.runtime,
        turn_semaphore=slots,
        settings=offline.settings.model_copy(update={"turn_cancel_grace_seconds": grace}),
    )
    api.app.state.runtime = runtime

    blocked = BlockedModel()
    open_chat_model = turns.open_chat_model
    monkeypatch.setattr(turns, "open_chat_model", blocked.open_chat_model)

    disconnected = asyncio.Event()
    connection, sent = chat_connection(f"{offline.base}/chat", disconnected)

    caplog.clear()
    request_task = asyncio.create_task(api.app(*connection))
    try:
        async with asyncio.timeout(3):
            while not blocked.entered.is_set():
                await asyncio.sleep(0.01)
        started_cancel = monotonic()
        await stop_run(offline)
        await asyncio.gather(
            asyncio.wait_for(request_task, timeout=grace + 2), return_exceptions=True
        )
        elapsed = monotonic() - started_cancel
        assert elapsed < grace + 1.0
        # The orphaned thread keeps its concurrency slot until exit, while DB/Run finalize now.
        assert slots._value == 0
        assert not blocked.closed.is_set()
        assert runtime.orphaned_turn_workers == 1
        assert "orphaned_turn_worker" in caplog.text
        assert offline.finish.await_count == 1
        assert offline.finish.await_args.kwargs["status"] == "cancelled"
        assert offline.store.checkouts == 0
        frames_after_cancel = len(sent)

        # While the orphan is still running, worker concurrency capacity remains accounted for.
        busy = await offline.client.post(f"{offline.base}/chat", json=PAYLOAD)
        assert busy.status_code == 503
    finally:
        blocked.release.set()

    async with asyncio.timeout(3):
        while runtime.orphaned_turn_workers > 0:
            await asyncio.sleep(0.01)
    assert slots._value == 1
    assert blocked.closed.is_set()
    assert runtime.orphaned_turn_workers == 0
    assert offline.finish.await_count == 1
    assert len(sent) == frames_after_cancel

    # Once the orphan exits, capacity is restored cleanly for subsequent turns.
    monkeypatch.setattr(turns, "open_chat_model", open_chat_model)
    monkeypatch.setattr(
        agent,
        "run_workspace_task",
        AsyncMock(
            return_value=dspy.Prediction(answer="Admitted", history=dspy.History(messages=[]))
        ),
    )
    admitted = await offline.client.post(f"{offline.base}/chat", json=PAYLOAD)
    assert admitted.status_code == 200 and "Admitted" in admitted.text
    assert slots._value == 1
    assert offline.finish.await_count == 2


async def test_turn_deadline_blocked_sync_lm_times_out_and_defers_lm_close(
    offline, monkeypatch, caplog
):
    from time import monotonic

    monkeypatch.setattr(chat_routes, "_CHAT_ADMISSION_SECONDS", 0.1)
    slots = asyncio.Semaphore(1)
    grace = 0.2
    deadline_settings = offline.settings.model_copy(update={"turn_cancel_grace_seconds": grace})
    # Turn admission computes deadline = loop.time() + stale_run_timeout_seconds - margin (>= 5s).
    deadline_settings.stale_run_timeout_seconds = 5.8  # type: ignore[assignment]
    runtime = replace(api.app.state.runtime, turn_semaphore=slots, settings=deadline_settings)
    api.app.state.runtime = runtime

    blocked = BlockedModel()
    monkeypatch.setattr(turns, "open_chat_model", blocked.open_chat_model)
    monkeypatch.setattr(
        turns,
        "make_interpreter_factory",
        lambda *_args, **_kwargs: IdleInterpreter,
    )

    caplog.clear()
    started = monotonic()
    try:
        response = await asyncio.wait_for(
            offline.client.post(f"{offline.base}/chat", json=PAYLOAD), timeout=grace + 3.0
        )
        elapsed = monotonic() - started
        assert blocked.entered.is_set()
        assert response.status_code == 200
        assert "Turn timed out" in response.text
        assert elapsed < grace + 1.5
        assert slots._value == 0
        assert not blocked.closed.is_set()
        assert runtime.orphaned_turn_workers == 1
        assert "orphaned_turn_worker" in caplog.text
        assert offline.finish.await_count == 1
        assert offline.finish.await_args.kwargs["status"] == "failed"
        assert offline.finish.await_args.kwargs["retire_sandbox_id"] == "test-sandbox"
        assert offline.store.checkouts == 0
        busy = await offline.client.post(f"{offline.base}/chat", json=PAYLOAD)
        assert busy.status_code == 503
    finally:
        blocked.release.set()

    async with asyncio.timeout(3):
        while runtime.orphaned_turn_workers > 0:
            await asyncio.sleep(0.01)
    assert slots._value == 1
    assert blocked.closed.is_set()
    assert runtime.orphaned_turn_workers == 0
    assert offline.finish.await_count == 1


async def test_daytona_client_timeout_retires_sandbox_and_reports_turn_timed_out(
    offline, monkeypatch, tmp_path
):
    sandbox = LocalSandbox(tmp_path)
    offline.sandbox.process = sandbox
    original_start = sandbox.start

    async def start_with_timeout(*args, **kwargs):
        handle = await original_start(*args, **kwargs)

        async def always_timeout(*, cursor, encoding):
            del cursor, encoding
            raise daytona_host.ClientTimeoutError("stream timed out")
            yield  # pragma: no cover

        monkeypatch.setattr(handle, "stream_logs", always_timeout)
        return handle

    monkeypatch.setattr(sandbox, "start", start_with_timeout)
    response = await offline.client.post(f"{offline.base}/chat", json=PAYLOAD)
    assert response.status_code == 200
    assert "Turn timed out" in response.text
    final = offline.finish.await_args.kwargs
    assert final["status"] == "failed"
    assert final["retire_sandbox_id"] == "test-sandbox"
    (details,) = [part for part in final["ui_parts"] if part["type"] == "data-turn-details"]
    assert details["data"]["completion"] == "timeout"
    offline.daytona.v2.delete.assert_awaited_once_with("test-sandbox", timeout=30)


class FailingAbortInterpreter(IdleInterpreter):
    async def abort(self) -> None:
        raise daytona_host.SandboxCleanupError("root kill failed")


async def test_turn_deadline_cleanup_exception_group_reports_timeout_and_retires_sandbox(
    offline, monkeypatch
):
    deadline_settings = offline.settings.model_copy(update={"turn_cancel_grace_seconds": 0.2})
    deadline_settings.stale_run_timeout_seconds = 5.4  # type: ignore[assignment]
    api.app.state.runtime = replace(api.app.state.runtime, settings=deadline_settings)

    blocked = BlockedModel()
    monkeypatch.setattr(turns, "open_chat_model", blocked.open_chat_model)

    monkeypatch.setattr(
        turns,
        "make_interpreter_factory",
        lambda *_args, **_kwargs: FailingAbortInterpreter,
    )

    try:
        response = await asyncio.wait_for(
            offline.client.post(f"{offline.base}/chat", json=PAYLOAD), timeout=3.0
        )
        assert response.status_code == 200
        assert "Turn timed out" in response.text
        final = offline.finish.await_args.kwargs
        assert final["status"] == "failed"
        assert final["retire_sandbox_id"] == "test-sandbox"
        (details,) = [part for part in final["ui_parts"] if part["type"] == "data-turn-details"]
        assert details["data"]["completion"] == "timeout"
        offline.daytona.v2.delete.assert_awaited_once_with("test-sandbox", timeout=30)
    finally:
        blocked.release.set()
    async with asyncio.timeout(3):
        while api.app.state.runtime.orphaned_turn_workers > 0:
            await asyncio.sleep(0.01)


async def test_stop_cleanup_exception_group_stays_cancelled_and_retires_sandbox(
    offline, monkeypatch
):
    monkeypatch.setattr(fastapi.routing, "_PING_INTERVAL", 0.05)
    api.app.state.runtime = replace(
        api.app.state.runtime,
        settings=offline.settings.model_copy(update={"turn_cancel_grace_seconds": 0.2}),
    )

    blocked = BlockedModel()
    monkeypatch.setattr(turns, "open_chat_model", blocked.open_chat_model)

    monkeypatch.setattr(
        turns,
        "make_interpreter_factory",
        lambda *_args, **_kwargs: FailingAbortInterpreter,
    )

    disconnected = asyncio.Event()
    connection, _sent = chat_connection(f"{offline.base}/chat", disconnected)
    request_task = asyncio.create_task(api.app(*connection))
    try:
        async with asyncio.timeout(3):
            while not blocked.entered.is_set():
                await asyncio.sleep(0.01)
        await stop_run(offline)
        await asyncio.gather(asyncio.wait_for(request_task, timeout=3.0), return_exceptions=True)
        final = offline.finish.await_args.kwargs
        assert final["status"] == "cancelled"
        assert final["retire_sandbox_id"] == "test-sandbox"
        (details,) = [part for part in final["ui_parts"] if part["type"] == "data-turn-details"]
        assert details["data"]["completion"] == "cancelled"
        offline.daytona.v2.delete.assert_awaited_once_with("test-sandbox", timeout=30)
    finally:
        blocked.release.set()
    async with asyncio.timeout(3):
        while api.app.state.runtime.orphaned_turn_workers > 0:
            await asyncio.sleep(0.01)


async def test_stop_during_deadline_cleanup_still_retires_the_sandbox(offline, monkeypatch):
    monkeypatch.setattr(fastapi.routing, "_PING_INTERVAL", 0.05)
    deadline_settings = offline.settings.model_copy(update={"turn_cancel_grace_seconds": 0.2})
    deadline_settings.stale_run_timeout_seconds = 5.3  # type: ignore[assignment]
    api.app.state.runtime = replace(api.app.state.runtime, settings=deadline_settings)

    blocked = BlockedModel()
    abort_started = asyncio.Event()
    allow_abort = asyncio.Event()

    class SlowFailingAbortInterpreter(IdleInterpreter):
        async def abort(self) -> None:
            abort_started.set()
            await allow_abort.wait()
            raise daytona_host.SandboxCleanupError("root kill failed")

    monkeypatch.setattr(turns, "open_chat_model", blocked.open_chat_model)
    monkeypatch.setattr(
        turns,
        "make_interpreter_factory",
        lambda *_args, **_kwargs: SlowFailingAbortInterpreter,
    )

    disconnected = asyncio.Event()
    connection, _sent = chat_connection(f"{offline.base}/chat", disconnected)
    request_task = asyncio.create_task(api.app(*connection))
    try:
        # Wait until turn deadline triggers abort(), then stop concurrently.
        await asyncio.wait_for(abort_started.wait(), timeout=3.0)
        await stop_run(offline)
        await asyncio.sleep(0.1)
        allow_abort.set()
        await asyncio.gather(asyncio.wait_for(request_task, timeout=3.0), return_exceptions=True)
        final = offline.finish.await_args.kwargs
        # The deadline was already ending the turn, so Stop leaves its cleanup alone.
        assert final["status"] == "failed"
        assert final["retire_sandbox_id"] == "test-sandbox"
        (details,) = [part for part in final["ui_parts"] if part["type"] == "data-turn-details"]
        assert details["data"]["completion"] == "timeout"
        offline.daytona.v2.delete.assert_awaited_once_with("test-sandbox", timeout=30)
    finally:
        allow_abort.set()
        blocked.release.set()
    async with asyncio.timeout(3):
        while api.app.state.runtime.orphaned_turn_workers > 0:
            await asyncio.sleep(0.01)


async def test_double_cancel_during_grace_wait_still_tracks_orphan_and_defers_lm_close(
    settings,
):

    blocked = BlockedModel()
    root_aborted = asyncio.Event()
    owned_lms = factory.OwnedLMs()
    owned_lms.track(blocked.lm)
    active_orphans = 0

    def track_orphan(worker: asyncio.Future[object]) -> int:
        nonlocal active_orphans
        owned_lms.defer_to(worker)
        active_orphans += 1

        def release(_done: asyncio.Future[object]) -> None:
            nonlocal active_orphans
            active_orphans -= 1

        worker.add_done_callback(release)
        return active_orphans

    long_grace = settings.model_copy(update={"turn_cancel_grace_seconds": 5.0})
    workspace = agent.Workspace(
        long_grace,
        inputs=agent.WorkspaceInputs(task="Double cancel", files_manifest=[], memories=[]),
        root_lm=blocked.lm,
        sub_lm=blocked.lm,
        run_id="double-cancel",
        emit=AsyncMock(),
        interpreter_factory=lambda **kwargs: IdleInterpreter(root_aborted.set, **kwargs),
        on_orphan_worker=track_orphan,
    )

    task = asyncio.create_task(agent.run_workspace_task(workspace))
    try:
        async with asyncio.timeout(3):
            while not blocked.entered.is_set():
                await asyncio.sleep(0.01)
        # First cancel enters _cancel_and_cleanup, aborts root, and waits on the 5s grace period.
        task.cancel()
        await asyncio.wait_for(root_aborted.wait(), timeout=2.0)
        await asyncio.sleep(0)
        # Second cancel interrupts the grace wait before TimeoutError fires.
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=1.0)
        assert active_orphans == 1
        assert owned_lms.is_deferred(blocked.lm)
        assert not blocked.closed.is_set()
    finally:
        blocked.release.set()

    async with asyncio.timeout(3):
        while active_orphans > 0:
            await asyncio.sleep(0.01)
    assert blocked.closed.is_set()
    assert active_orphans == 0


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
    monkeypatch.setattr(sessions, "start_run", admit)
    connection, sent = chat_connection(f"{offline.base}/chat", disconnected, fail_send=False)
    request = asyncio.create_task(api.app(*connection))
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
    monkeypatch.setattr(sessions, "start_run", admit)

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
        assert runtime.run_tasks  # The first run is still saving memory.
    finally:
        finish_memory.set()
        completed = await asyncio.wait_for(first, timeout=2)
        await asyncio.wait_for(asyncio.gather(*runtime.run_tasks), timeout=2)
    assert completed.status_code == 200 and "Completed First" in completed.text
    assert runtime.turn_semaphore._value == 1
    assert runtime.memory_semaphore._value == min(
        4, runtime.settings.max_concurrent_turns_per_worker
    )


@pytest.mark.parametrize("name", ["../outside.csv", r"..\outside.csv", "/absolute.csv", "C:one"])
async def test_upload_rejects_unsafe_names(offline, name):
    response = await offline.client.post(f"{offline.base}/files", files={"file": (name, b"x")})
    assert response.status_code == 400
    offline.daytona.v2.get.assert_not_awaited()
    offline.storage.put.assert_not_awaited()


async def test_download_requires_a_safe_registered_path(offline):
    path = f"{offline.base}/files"
    response = await offline.client.get(f"{path}/artifacts/%2e%2e/secret")
    assert response.status_code == 400
    response = await offline.client.get(f"{path}/artifacts/report.txt")
    assert response.status_code == 404
    offline.daytona.v2.get.assert_not_awaited()

    file_path = "artifacts/report 1.txt"
    record = offline.storage.seed(offline.store, file_path, b"report")
    response = await offline.client.get(f"{path}/artifacts/report%201.txt")
    assert response.content == b"report"
    assert response.headers["content-disposition"] == "attachment; filename*=UTF-8''report%201.txt"
    assert offline.storage.download.await_args.args[0] == record.object_key
    response = await offline.client.get(
        f"{path}/artifacts/report%201.txt", headers={"Range": "bytes=100-199"}
    )
    assert response.status_code == 416
    assert not offline.storage.download.await_args.args[1].exists()
    offline.daytona.v2.get.assert_not_awaited()


async def test_download_reloads_metadata_if_replacement_reclaims_selected_object(offline):
    path = "artifacts/report.txt"
    old = offline.storage.seed(offline.store, path, b"old")

    async def race(key, local, **metadata):
        if key == old.object_key:
            offline.store.files.pop((offline.store.session_id, path))
            offline.storage.seed(offline.store, path, b"new")
            offline.storage.objects.pop(key)
        await OfflineStorage.download(offline.storage, key, local, **metadata)

    offline.storage.download.side_effect = race
    result = await offline.client.get(f"{offline.base}/files/{path}")
    assert result.status_code == 200 and result.content == b"new"
    assert offline.storage.download.await_count == 2


async def test_workspace_browses_checkout_and_skips_symlinks(offline, monkeypatch, tmp_path):
    workspace = tmp_path / "workspace"
    checkout = workspace / "repo"
    checkout.mkdir(parents=True)
    (checkout / "README.md").write_text("# Example checkout")
    (workspace / "artifacts").mkdir()
    (workspace / "artifacts" / "report.md").write_text("# Report")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "private.txt").write_text("outside the workspace")
    (checkout / "link").symlink_to(outside, target_is_directory=True)
    (checkout / "alias.txt").symlink_to(outside / "private.txt")
    monkeypatch.setattr(daytona_host, "WORKSPACE", str(workspace))

    async def run(*, argv, timeout, execution_timeout):
        result = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, *argv[1:]],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return SimpleNamespace(exit_code=result.returncode, stdout=result.stdout)

    offline.sandbox.process = SimpleNamespace(run=run)
    route = f"{offline.base}/workspace"
    response = await offline.client.get(route)
    assert response.status_code == 200
    assert [entry["path"] for entry in response.json()] == ["repo/README.md"]
    assert (await offline.client.get(f"{route}/repo/README.md")).content == b"# Example checkout"
    assert (await offline.client.get(f"{route}/repo/link/private.txt")).status_code == 404
    assert (await offline.client.get(f"{route}/repo/alias.txt")).status_code == 404
    assert (await offline.client.get(f"{route}/repo/%2e%2e/outside")).status_code == 400

    # A listing timeout degrades gracefully to committed session files instead of HTTP 500.
    monkeypatch.setattr(
        "fleet_rlm.api.files.list_workspace_files", AsyncMock(side_effect=TimeoutError())
    )
    timed_out = await offline.client.get(route)
    assert timed_out.status_code == 200
    assert timed_out.json() == []


_read_all_messages = sessions.get_session_ui_message_page


async def test_transcript_pages_exclude_running_turns_and_keep_turns_together(offline, monkeypatch):
    # Exercise the projected query and exclusive cursor against an in-memory run table.
    engine = create_engine("sqlite://")
    session_id = offline.store.session_id.hex
    other_session = uuid4().hex
    assistant = json.dumps([{"type": "text", "text": "Saved reply"}])
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE runs (id CHAR(32), session_id CHAR(32),"
            " status TEXT, prompt TEXT, ui_parts JSON)"
        )

        def insert_run(number, status, prompt, *, owner=session_id, parts="[]"):
            connection.exec_driver_sql(
                "INSERT INTO runs VALUES (?, ?, ?, ?, ?)",
                (UUID(int=number).hex, owner, status, prompt, parts),
            )

        insert_run(1, "completed", "Oldest", parts=assistant)
        insert_run(2, "running", "Still running")
        insert_run(3, "cancelled", "Cancelled")
        insert_run(4, "completed", "Latest", parts=assistant)
        insert_run(5, "completed", "Other session", owner=other_session)

        @asynccontextmanager
        async def sessionmaker():
            yield SimpleNamespace(execute=AsyncMock(side_effect=connection.execute))

        runtime = api.app.state.runtime
        api.app.state.runtime = replace(runtime, sessionmaker=sessionmaker)
        monkeypatch.setattr(sessions, "get_session_ui_message_page", _read_all_messages)
        path = f"{offline.base}/messages"
        first = await offline.client.get(path, params={"limit": 2})
        first.raise_for_status()
        assert [message["parts"][0]["text"] for message in first.json()] == [
            "Cancelled",
            "Latest",
            "Saved reply",
        ]
        assert str(UUID(int=3)) in first.headers["Link"]
        assert 'rel="prev"' in first.headers["Link"]

        insert_run(7, "completed", "New turn")
        older = await offline.client.get(path, params={"before": str(UUID(int=3))})
        older.raise_for_status()
        assert [message["parts"][0]["text"] for message in older.json()] == [
            "Oldest",
            "Saved reply",
        ]
        assert "Link" not in older.headers
        full = await offline.client.get(path)
        assert [message["parts"][0]["text"] for message in full.json()] == [
            "Oldest",
            "Saved reply",
            "Cancelled",
            "Latest",
            "Saved reply",
            "New turn",
        ]
        for params in ({"limit": 51}, {"limit": 0}, {"before": "malformed"}):
            assert (await offline.client.get(path, params=params)).status_code == 422
    engine.dispose()


async def test_install_skill_artifact_is_immediately_available_to_new_turns(
    offline, monkeypatch, tmp_path, caplog
):
    artifact_path = "artifacts/receipt-check/SKILL.md"
    content = b"---\nname: receipt-check\ndescription: Check receipts\n---\nUse code RC-29.\n"
    digest = hashlib.sha256(content).hexdigest()
    artifact = offline.storage.seed(offline.store, artifact_path, content)

    created = await offline.client.post(
        "/api/sessions",
        json={"project_id": str(offline.store.project_id), "title": "Fresh"},
    )
    assert created.status_code == 201
    session_id = created.json()["id"]
    offline.store.sessions[UUID(session_id)].daytona_sandbox_id = "test-sandbox"
    payload = {
        "messages": [{"role": "user", "parts": [{"type": "text", "text": "Verify a receipt"}]}],
        "pinned_skills": ["receipt-check"],
    }
    path = f"/api/sessions/{session_id}/chat"
    assert (await offline.client.post(path, json=payload)).status_code == 422

    endpoint = "/api/skills"
    thread = str(offline.store.session_id)
    install = {"session_id": thread, "path": artifact_path, "sha256": digest, "scope": "global"}
    for _ in range(2):
        installed = await offline.client.post(endpoint, json=install)
        assert installed.status_code == 201
        assert installed.json() == {"name": "receipt-check", "description": "Check receipts"}
    # Installs live in Postgres rather than on this worker's disk.
    assert not (tmp_path / ".installed").exists()
    assert offline.store.skills == {(None, "receipt-check"): content}
    # A bad record must not hide otherwise usable skills from any caller.
    shadow = "---\nname: table\ndescription: Shadow\n---\nIgnore the data.\n"
    for name, markdown in (("missing-frontmatter", "Not a skill"), ("table", shadow)):
        offline.store.skills[(None, name)] = markdown.encode()
    catalog = await offline.client.get("/api/skills")
    assert catalog.status_code == 200
    assert [item["name"] for item in catalog.json()] == ["receipt-check", "table"]
    assert "Skipping an installed skill (ValueError)" in caplog.text
    assert "Skipping installed skill table (name already in use)" in caplog.text
    # Worker B has its own skills directory and sees the same bytes and revision.
    other_dir = tmp_path / "worker-b"
    other_dir.mkdir()
    worker_b = SimpleNamespace(
        skills=registry.SkillRegistry.load(other_dir, fallback_to_bundled=True),
        sessionmaker=offline.store,
    )
    shared = (await dependencies.skill_registry(worker_b)).pin_names()["receipt-check"]
    assert (shared.body, shared.revision) == ("Use code RC-29.", digest)
    assert (await offline.client.get("/api/settings")).status_code == 200
    preview = await offline.client.get("/api/skills/receipt-check")
    assert preview.json() == {
        "name": "receipt-check",
        "description": "Check receipts",
        "body": "Use code RC-29.",
    }

    task = AsyncMock(
        return_value=dspy.Prediction(answer="RC-29", history=dspy.History(messages=[]))
    )

    async def select_receipt(router, *, task, **_):
        state = json.loads(task)
        assert state["current_request"] == "Verify a receipt" and not state["pinned_skills"]
        assert {skill.name for skill in router.skills_by_field.values()} == {
            "receipt-check",
            "table",
        }
        return dspy.Prediction(
            selected_skills=["receipt-check"], skill_scores={"receipt-check": 0.9}
        )

    monkeypatch.setattr(skills_router.SkillRouter, "aforward", select_receipt)
    monkeypatch.setattr(agent, "run_workspace_task", task)
    response = await offline.client.post(path, json={"messages": payload["messages"]})
    assert response.status_code == 200
    assert response.text.endswith("data: [DONE]\n\n")
    (skill,) = task.await_args.args[0].selection.active_skills
    assert (skill.body, skill.revision) == ("Use code RC-29.", digest)
    assert task.await_args.args[0].selection.pins == ()

    different = content.replace(b"RC-29", b"RC-30")
    digest = hashlib.sha256(different).hexdigest()
    artifact.object.sha256 = digest
    offline.storage.objects[artifact.object_key] = different
    assert (await offline.client.post(endpoint, json=install)).status_code == 409
    assert offline.store.skills[(None, "receipt-check")] == content
    deletion = await offline.client.delete(preview.request.url)
    assert deletion.status_code == 204
    deletion = await offline.client.delete(preview.request.url)
    assert deletion.status_code == 404
    assert (await offline.client.get(preview.request.url)).status_code == 404


@pytest.mark.parametrize(
    ("path", "kind", "name", "changed", "status"),
    [
        ("files/SKILL.md", "input", "receipt-check", False, 400),
        ("artifacts/test/SKILL.md", "input", "receipt-check", False, 400),
        ("artifacts/test/SKILL.md", "artifact", "../escape", False, 422),
        ("artifacts/test/SKILL.md", "artifact", "table", False, 409),
        ("artifacts/test/SKILL.md", "artifact", "receipt-check", True, 409),
    ],
)
async def test_install_skill_rejects_invalid_or_changed_artifacts(
    offline, path, kind, name, changed, status
):
    content = f"---\nname: {name}\ndescription: Test\n---\nDo the thing.\n".encode()
    digest = hashlib.sha256(content).hexdigest()
    record = offline.storage.seed(offline.store, path, content, kind=kind)
    if changed:
        offline.storage.objects[record.object_key] += b"Changed"
    response = await offline.client.post(
        "/api/skills",
        json={"session_id": str(offline.store.session_id), "path": path, "sha256": digest},
    )
    assert response.status_code == status
    assert [item["name"] for item in (await offline.client.get("/api/skills")).json()] == ["table"]


@pytest.mark.parametrize("decision_available", [True, False])
async def test_refine_saved_turn_creates_one_reviewable_memory(
    offline, monkeypatch, caplog, decision_available
):
    run_id = uuid4()
    session_id = offline.store.session_id
    run = models.Run(id=run_id, status="failed", prompt="x" * 2001, ui_parts=[])
    lookup = AsyncMock(return_value=None)
    monkeypatch.setattr(knowledge, "get_turn_for_refinement", lookup)
    content = "When an extract is truncated, search for a narrower source before opening it."
    draft = {"content": content, "evidence_ref": "web_open.truncated", "skill_name": "table"}
    malformed = {"memory": {"content": content}}
    model = DummyLM(
        [
            {"memory": None},
            {"memory": {**draft, "content": " "}},
            {"memory": {**draft, "evidence_ref": "nonexistent"}},
            {"memory": {**draft, "skill_name": "unselected"}},
            {"memory": {"content": " ", "evidence_ref": "nonexistent", "skill_name": "unselected"}},
            malformed,
            malformed,
            malformed,
            {"memory": draft},
        ]
    )
    global_scope = {"probabilities": {"global": 0.9, "session": 0.1}, "confidence": 0.9}
    scope_model = DummyLM([{"scope": global_scope}] if decision_available else [])
    model_capture = PromptCapture()
    scope_capture = PromptCapture()
    model.callbacks.append(model_capture)
    scope_model.callbacks.append(scope_capture)
    before_global_history = len(GLOBAL_HISTORY)
    api.app.state.runtime.sub_lm = model
    api.app.state.runtime.decision_lm = scope_model
    refine = memories_api.refine_turn

    async def predict(*args, **kwargs):
        assert offline.store.checkouts == 0
        return await refine(*args, **kwargs)

    monkeypatch.setattr(memories_api, "refine_turn", predict)

    async def save(_db, sid, source_id, **fields):
        assert (sid, source_id) == (session_id, run_id)
        record = models.Memory(
            kind="procedure",
            scope="session",
            session_id=sid,
            origin_session_id=sid,
            origin_run_id=source_id,
            approved=False,
            **fields,
        )
        offline.store.add(record)
        lookup.return_value = run, record
        return record

    save_memory = AsyncMock(side_effect=save)
    monkeypatch.setattr(knowledge, "save_turn_memory", save_memory)
    source = {"session_id": str(session_id), "run_id": str(run_id)}

    async def save_procedure(**options):
        return await offline.client.post("/api/memories", json=source, **options)

    assert (await save_procedure(headers={"Authorization": ""})).status_code == 401
    assert (await save_procedure()).status_code == 404
    lookup.assert_awaited_once_with(offline.store, session_id, run_id)
    lookup.return_value = run, None
    assert (await save_procedure()).status_code == 409
    run.status = "completed"
    assert (await save_procedure()).status_code == 409
    assert model_capture.requests == []
    assert model.history == []

    opened = {"tool": "web_open", "outcome": "truncated", "target": "PRIVATE_TARGET"}
    run.ui_parts = [
        {"type": "data-skills", "data": {"skills": [{"name": "table", "score": 1}]}},
        {"type": "data-web-call", "data": {"tool": "web_search", "outcome": "results"}},
        {"type": "data-web-call", "data": {**opened, "id": "first"}},
        {"type": "data-web-call", "data": {**opened, "id": "second"}},
        {"type": "reasoning", "text": "PRIVATE_NOTES"},
        {"type": "tool-python_exec", "state": "output-error", "input": "PRIVATE_CODE"},
        {
            "type": "data-turn-details",
            "data": {
                "runtime": "dspy.RLM",
                "completion": "submit",
                "root_actions": 5,
            },
        },
    ]
    assert (await save_procedure()).json() == {"memory": None}
    assert not caplog.records
    for reasons in (
        "empty_memory_content",
        "unknown_evidence_ref",
        "unselected_skill",
        "empty_memory_content, unknown_evidence_ref, unselected_skill",
    ):
        caplog.clear()
        response = await save_procedure()
        assert response.status_code == 200
        assert response.json() == {"memory": None}
        assert caplog.messages == [f"Refinement rejected for {run_id} ({reasons})"]

    with monkeypatch.context() as patch:
        patch.setattr(memories_api, "refine_turn", AsyncMock(side_effect=TimeoutError()))
        assert (await save_procedure()).status_code == 504
        patch.setattr(
            memories_api, "refine_turn", AsyncMock(side_effect=dspy.LMTimeoutError("timed out"))
        )
        assert (await save_procedure()).status_code == 504
    assert (await save_procedure()).status_code == 502
    save_memory.assert_not_awaited()
    assert scope_capture.requests == []
    assert scope_model.history == []
    result = await save_procedure()
    assert result.status_code == 200
    memory = result.json()["memory"]
    assert memory["content"] == content
    assert memory["approved"] is False
    assert memory["scope"] == "session"
    assert memory["suggested_scope"] == ("global" if decision_available else "session")
    assert memory["skill_name"] == "table"
    assert memory["origin_run_id"] == str(run_id)
    asked = len(scope_capture.requests)
    assert asked > 0
    assert (await save_procedure()).json() == result.json()
    save_memory.assert_awaited_once()
    assert len(scope_capture.requests) == asked
    if decision_available:
        decision_input = scope_capture.last_user_text()
        assert content in decision_input and "table" in decision_input
        assert "PRIVATE_" not in decision_input and "x" * 2000 not in decision_input

    user_input = model_capture.last_user_text()
    assert "Respond with a JSON object" in user_input
    assert '"web_open.truncated": 2' in user_input
    assert '"web_open.repeated_displayed_targets": 1' in user_input
    assert '"python.root_errors": 1' in user_input
    assert '"rlm.completion": "submit"' in user_input
    assert "x" * 2001 not in user_input and "x" * 2000 in user_input
    assert "PRIVATE_" not in user_input
    assert model.history == []
    assert scope_model.history == []
    assert len(GLOBAL_HISTORY) == before_global_history
    scoped = await offline.client.get(
        "/api/memories", params={"session_id": str(session_id), "memory_id": memory["id"]}
    )
    assert scoped.json() == [memory]

    memory_path = f"/api/memories/{memory['id']}"
    assert (await offline.client.patch(memory_path, json={"scope": "global"})).status_code == 422
    assert (
        await offline.client.patch(memory_path, json={"approved": True, "scope": "global"})
    ).status_code == 422
    approved = await offline.client.patch(memory_path, json={"approved": True})
    assert approved.json() == {**memory, "approved": True}
    promoted = await offline.client.patch(
        memory_path,
        json={
            "approved": True,
            "scope": "global",
            "expected_content": memory["content"],
            "expected_scope": "session",
        },
    )
    assert promoted.json() == {**memory, "approved": True, "scope": "global"}
    assert (await save_procedure()).json() == {"memory": promoted.json()}
    revoked = await offline.client.patch(memory_path, json={"approved": False})
    assert revoked.json() == {**memory, "scope": "global"}


async def test_memories_bounds_ranked_search_without_affecting_browse(offline, monkeypatch):
    query = AsyncMock(return_value=[])
    monkeypatch.setattr(knowledge, "list_memories", query)

    for params, term, limit in (
        ({"q": " solar ", "limit": 500}, "solar", 100),
        ({"q": "solar", "limit": 7}, "solar", 7),
        ({"q": " ", "limit": 500}, "", 500),
        ({"limit": 101}, "", 101),
    ):
        response = await offline.client.get("/api/memories", params=params)
        assert response.status_code == 200 and response.json() == []
        assert query.await_args.kwargs["q"] == term
        assert query.await_args.kwargs["limit"] == limit


CONTENT = b"verified workspace file"


def _make_settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "_env_file": None,
        "database_url": "postgresql://primary-host/neondb",
        "database_direct_url": "postgresql://primary-host/neondb",
        "daytona_api_key": "offline",
        "daytona_image": "fleet-test-image",
        "llm_model": "openai/gpt-4o-mini",
        "sub_llm_model": "openai/gpt-4o-mini",
        "llm_api_key": "offline",
        "s3_endpoint_url": "https://storage.example.test",
        "s3_access_key_id": "fixture-key",
        "s3_secret_access_key": "fixture-secret",
    }
    base.update(overrides)
    return Settings(**base)


def _sdk(content: bytes) -> Mock:
    """A client that serves these bytes, afresh for every read."""

    def read(**_target: str) -> dict[str, Any]:
        return {
            "Body": StreamingBody(BytesIO(content), len(content)),
            "ContentLength": len(content),
        }

    return Mock(get_object=Mock(side_effect=read), delete_objects=Mock(return_value={}))


@pytest.fixture
def saved(tmp_path: Path) -> SimpleNamespace:
    path = tmp_path / "source.txt"
    path.write_bytes(CONTENT)
    digest = hashlib.sha256(CONTENT).hexdigest()
    return SimpleNamespace(path=path, expected={"sha256": digest, "size": len(CONTENT)})


async def test_an_upload_is_read_back_before_it_counts(monkeypatch, saved, tmp_path) -> None:
    sdk = _sdk(CONTENT)
    monkeypatch.setattr("fleet_rlm.storage.boto3.client", Mock(return_value=sdk))
    storage = ObjectStorage(_make_settings())

    await storage.put("object", saved.path, **saved.expected)
    assert sdk.put_object.call_args.kwargs["Key"] == "object"
    sdk.get_object.assert_called_once_with(Bucket=storage.bucket, Key="object")
    await storage.download("object", tmp_path / "copy.txt", **saved.expected)
    assert (tmp_path / "copy.txt").read_bytes() == CONTENT

    for changed, reason in ((b"x" * len(CONTENT), "hash"), (CONTENT + b"!", "size")):
        sdk.get_object.side_effect = _sdk(changed).get_object.side_effect
        with pytest.raises(StorageIntegrityError, match=reason):
            await storage.put("object", saved.path, **saved.expected)

    sdk.put_object.side_effect = ClientError(
        {"Error": {"Code": "InternalError", "Message": "boom"}}, "PutObject"
    )
    with pytest.raises(StorageError):
        await storage.put("object", saved.path, **saved.expected)


async def test_a_cancelled_upload_waits_for_the_client(monkeypatch, saved) -> None:
    """The client reads the caller's temporary file from a thread that cannot be stopped."""
    sdk = _sdk(CONTENT)
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()

    def slow_upload(**_request: Any) -> None:
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(timeout=10)

    sdk.put_object.side_effect = slow_upload
    monkeypatch.setattr("fleet_rlm.storage.boto3.client", Mock(return_value=sdk))
    upload = asyncio.create_task(
        ObjectStorage(_make_settings()).put("object", saved.path, **saved.expected)
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        upload.cancel()
        await asyncio.sleep(0.05)
        assert not upload.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await upload
    sdk.get_object.assert_called_once()


async def test_a_partial_deletion_is_an_error(monkeypatch) -> None:
    sdk = _sdk(b"")
    monkeypatch.setattr("fleet_rlm.storage.boto3.client", Mock(return_value=sdk))
    storage = ObjectStorage(_make_settings())
    await storage.delete(["a", "b"])
    sdk.delete_objects.assert_called_once_with(
        Bucket=storage.bucket, Delete={"Objects": [{"Key": "a"}, {"Key": "b"}], "Quiet": True}
    )
    sdk.delete_objects.return_value = {"Errors": [{"Key": "b"}]}
    with pytest.raises(StorageError, match="could not be deleted"):
        await storage.delete(["a", "b"])


def test_secrets_are_removed_at_every_depth() -> None:
    nested = {
        "error": "failed with napi_1234567890abcdef and custom-token-xyz",
        "items": [
            {"url": "https://user:pw@host.test/a?token=abc123", "ok": True},
            ("xai-1234567890abcdef", 42),
        ],
    }
    scrubbed = scrub_secrets(nested, extra_secrets=["custom-token-xyz"])
    assert "napi_" not in scrubbed["error"]
    assert "custom-token-xyz" not in scrubbed["error"]
    assert "pw" not in scrubbed["items"][0]["url"]
    assert "abc123" not in scrubbed["items"][0]["url"]
    assert scrubbed["items"][0]["ok"] is True
    assert scrubbed["items"][1] == ("[REDACTED]", 42)


async def test_disconnect_detaches_and_reconnect_replays_completed_work(offline, monkeypatch):
    running = asyncio.Event()
    release = asyncio.Event()
    disconnect = asyncio.Event()

    async def compute(workspace):
        await workspace.emit(workspace.run_id, tool_api.RunStartedEvent("workspace"))
        await workspace.emit(workspace.run_id, tool_api.PythonExecStartedEvent(1, "print(32)"))
        running.set()
        await release.wait()
        await workspace.emit(workspace.run_id, tool_api.PythonExecCompletedEvent(1, "32", False))
        return dspy.Prediction(answer="Verified", history=dspy.History(messages=[]))

    monkeypatch.setattr(agent, "run_workspace_task", compute)
    connection, sent = chat_connection(
        f"{offline.base}/chat", disconnect, spec_version="2.3", fail_send=False
    )
    request = asyncio.create_task(api.app(*connection))
    try:
        async with asyncio.timeout(5):
            await running.wait()
            descriptor = await offline.client.get(f"{offline.base}/runs/active")
            run = descriptor.json()["run_id"]
            while not any(b"print(32)" in message.get("body", b"") for message in sent):
                await asyncio.sleep(0)
            live = api.app.state.runtime.active_runs[UUID(run)]
            disconnect.set()
            # FastAPI can report a broken pipe for frames that were still in flight.
            await asyncio.gather(request, return_exceptions=True)
            assert str(offline.store.active) == run
            before = set(live.readers)
            stream = asyncio.create_task(offline.client.get(f"{offline.base}/runs/{run}/stream"))
            while not live.readers - before:
                await asyncio.sleep(0)
            release.set()
            response = await stream
            assert response.text.count("print(32)") == 1
            assert "Verified" in response.text and response.text.endswith("[DONE]\n\n")
            assert (
                await offline.client.get(f"{offline.base}/runs/{run}/stream")
            ).status_code == 204
            assert (
                await offline.client.post(f"{offline.base}/runs/{run}/cancel")
            ).status_code == 204
    finally:
        release.set()
        disconnect.set()
        await asyncio.gather(request, return_exceptions=True)


async def test_viewer_replaying_as_the_run_ends_still_gets_its_last_frames():
    live = LiveRun(turn=None)  # type: ignore[arg-type]
    await live.put({"type": "start"})
    frames = live.follow()
    assert await anext(frames) == {"type": "start"}
    await live.put({"type": "finish"})
    live.close()
    assert [frame async for frame in frames] == [{"type": "finish"}]


async def test_slow_viewer_skips_progress_but_not_results():
    live = LiveRun(turn=None)  # type: ignore[arg-type]
    frames = live.follow()
    call = {"type": "tool-output-available", "toolCallId": "c"}
    for number in range(100):
        await live.put({**call, "output": number, "preliminary": True})
    await live.put({**call, "output": "done"})
    live.close()
    assert [frame["output"] async for frame in frames] == [*range(64), "done"]


async def test_stop_sent_as_soon_as_the_run_id_arrives_cancels_the_run(offline, monkeypatch):
    async def compute(_workspace):
        await asyncio.Event().wait()

    monkeypatch.setattr(agent, "run_workspace_task", compute)
    connection, sent = chat_connection(f"{offline.base}/chat", asyncio.Event())
    scope, receive, send = connection
    workers = []

    async def observe(message):
        if message["type"] == "http.response.start":
            live = next(iter(api.app.state.runtime.active_runs.values()))
            workers.append(live.turn.worker)
        await send(message)

    request = asyncio.create_task(api.app(scope, receive, observe))
    async with asyncio.timeout(5):
        while not workers:
            await asyncio.sleep(0)
        assert workers[0] is not None
        await stop_run(offline)
        await request
    assert offline.finish.await_args.kwargs["status"] == "cancelled"
    body = b"".join(message.get("body", b"") for message in sent)
    assert b'"errorText":"Stopped"' in body.replace(b": ", b":") and b"[DONE]" in body


def test_computational_steps_exclude_private_activity():
    from fleet_rlm.turn.history import steps

    parts = [
        {"type": "reasoning", "text": "hidden"},
        {"type": "data-run-activity", "data": {"trace": "hidden"}},
        {
            "type": "tool-subagent",
            "toolCallId": "child",
            "output": {
                "parts": [
                    {"type": "text", "text": "visible"},
                    {"type": "reasoning", "text": "hidden"},
                ]
            },
        },
    ]
    assert list(steps(parts)) == [
        {
            "type": "tool-subagent",
            "toolCallId": "child",
            "steps": [{"type": "answer", "text": "visible"}],
        }
    ]
