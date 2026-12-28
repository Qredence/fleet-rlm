"""Projects over HTTP, with a real database and in-memory storage."""

import asyncio
import hashlib
from contextlib import AsyncExitStack
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import dspy
import pytest
from fastapi import BackgroundTasks, HTTPException
from sqlalchemy import delete, func, select, text, update
from support.db import call, stage, stored_object
from support.sandbox import MemorySandbox

from fleet_rlm import agent, db, memory, tools
from fleet_rlm.accounts import SERVER_ACCOUNT
from fleet_rlm.activity import RunActivity
from fleet_rlm.db import projects
from fleet_rlm.db.models import Project, ProjectFile
from fleet_rlm.http import chat
from fleet_rlm.http.publication import result_path
from fleet_rlm.http.turn import execution as turn
from fleet_rlm.http.turn import memories as turn_memories
from fleet_rlm.http.turn import project_files
from fleet_rlm.http.turn import state as turn_state
from fleet_rlm.http.turn import workspace as turn_workspace
from fleet_rlm.session_cleanup import sweep_objects
from fleet_rlm.skills import SkillRegistry, bundled_skills_dir
from fleet_rlm.storage import StorageError


def request(file, path="sources/rows.csv", base=None):
    return dict(
        path=path,
        expected_file_id=base,
        source=dict(
            kind="file",
            session_id=file["session_id"],
            file_id=file["id"],
            sha256=file["sha256"],
        ),
    )


@pytest.fixture
async def project(workspace_api):
    client, runtime = workspace_api
    storage = runtime.storage
    assert (await client.get("/api/projects")).status_code == 200
    assert (await client.get("/api/projects", headers={"Authorization": ""})).status_code == 401
    ids = []
    for name in ("Test P", "Test Q"):
        result = await client.post("/api/projects", json={"name": name})
        assert result.status_code == 201
        ids.append(result.json()["id"])
    p, q = ids
    member = await client.post("/api/sessions", json={"project_id": p})
    assert member.status_code == 201
    a = member.json()["id"]
    session = f"/api/sessions/{a}"

    async def upload():
        response = await client.post(session + "/files", files={"file": ("rows.csv", b"10,20")})
        assert response.status_code == 201
        return response.json()

    try:
        yield SimpleNamespace(
            client=client,
            runtime=runtime,
            db=runtime.sessionmaker,
            storage=storage,
            p=p,
            q=q,
            session=session,
            a=UUID(a),
            files=f"/api/projects/{p}/files",
            upload=upload,
            file=await upload(),
        )
    finally:
        async with runtime.sessionmaker.begin() as conn:
            keys = [UUID(i) for i in ids]
            await conn.execute(delete(db.Session).where(db.Session.project_id.in_(keys)))
            await conn.execute(delete(ProjectFile).where(ProjectFile.project_id.in_(keys)))
            await conn.execute(delete(Project).where(Project.id.in_(keys)))


async def test_membership_and_archive_race(project):
    t = project
    c = t.client
    url = f"/api/projects/{t.p}"
    other = await db.create_session(t.db, project_id=UUID(t.q), user_id="fleet:workspace")
    assert other.project_id == UUID(t.q)
    assert (await c.get(f"/api/sessions?project_id={t.p}&limit=1")).json()[0]["id"] == str(t.a)
    assert (await c.post("/api/sessions", json={})).status_code == 422
    assert (await c.patch(t.session, json={"project_id": t.q})).status_code == 422
    message = {"messages": [{"role": "user", "parts": [{"type": "text", "text": "hello"}]}]}
    chosen = {**message, "selected_project_file_ids": [str(uuid4())]}
    missing = await c.post(t.session + "/chat", json=chosen)
    assert missing.status_code == 404
    many = {**message, "selected_project_file_ids": [str(uuid4()) for _ in range(17)]}
    assert (await c.post(t.session + "/chat", json=many)).status_code == 422
    foreign = await db.create_session(t.db, project_id=UUID(t.q), user_id="fleet:workspace")
    upload = await c.post(f"/api/sessions/{foreign.id}/files", files={"file": ("q.csv", b"1")})
    saved = await c.post(f"/api/projects/{t.q}/files", json=request(upload.json()))
    across = {**message, "selected_project_file_ids": [saved.json()["id"]]}
    assert (await c.post(t.session + "/chat", json=across)).status_code == 404
    peer = await db.create_session(t.db, project_id=UUID(t.p), user_id="fleet:workspace")
    roots = await asyncio.gather(
        *(db.start_run(t.db, sid, "parallel", user_id="fleet:workspace") for sid in (t.a, peer.id))
    )
    assert (await c.patch(url, json={"expected_revision": 0, "archive": True})).status_code == 409
    await asyncio.gather(*(db.finish_run(t.db, r.id, status="cancelled") for r in roots))
    rename = await c.patch(url, json={"expected_revision": 0, "name": "Renamed"})
    assert rename.json()["revision"] == 1
    assert (await c.patch(url, json={"expected_revision": 0, "archive": True})).status_code == 409
    payload = {"expected_revision": 1, "archive": True}
    root, archive = await asyncio.gather(
        db.start_run(t.db, t.a, "compute", user_id="fleet:workspace"),
        c.patch(url, json=payload),
        return_exceptions=True,
    )
    if isinstance(root, db.Run):
        assert archive.status_code == 409
        await db.finish_run(t.db, root.id, status="cancelled")
        archive = await c.patch(url, json=payload)
    else:
        assert isinstance(root, projects.ProjectError)
    assert archive.status_code == 200
    assert (await c.post("/api/sessions", json={"project_id": t.p})).status_code == 409
    assert (await c.post(t.session + "/files", files={"file": ("b.csv", b"x")})).status_code == 409
    assert (await c.post(t.files, json=request(t.file))).status_code == 409
    with pytest.raises(projects.ProjectError, match="archived"):
        await db.start_run(t.db, t.a, "blocked", user_id="fleet:workspace")


async def sweep(t):
    """Delete unused objects as if every object were old."""
    async with t.db.begin() as conn:
        await conn.execute(
            update(db.StoredObject).values(created_at=func.now() - timedelta(hours=2))
        )
    await sweep_objects(t.runtime)


async def test_saved_files_share_one_object_and_outlive_their_thread(project):
    t = project
    c = t.client
    stored = dict(t.storage.objects)
    payload = request(t.file)
    source = (await c.post(t.files, json=payload)).json()
    assert t.storage.objects == stored  # Saving to a project copies nothing.
    root = await db.start_run(t.db, t.a, "sum", user_id="fleet:workspace")
    digest = hashlib.sha256(b"30").hexdigest()
    note = dict(
        path="notes/answer.txt",
        expected_file_id=None,
        source=dict(kind="answer", session_id=str(t.a), run_id=str(root.id), sha256=digest),
    )
    assert (await c.post(t.files, json=note)).status_code == 409
    total = await stage(t.db, "artifacts/total.txt", b"30", storage=t.storage)
    assert await db.finish_run(t.db, root.id, status="completed", answer="30", files=[total])
    changed = {**note, "source": {**note["source"], "sha256": "0" * 64}}
    assert (await c.post(t.files, json=changed)).status_code == 409
    artifact = (await c.get(t.session + "/files")).json()[0]
    assert artifact["kind"] == "artifact"
    result = request(artifact, "results/total.txt")
    saved = {}
    for body, content in [(payload, b"10,20"), (note, b"30"), (result, b"30")]:
        response = await c.post(t.files, json=body)
        assert response.status_code == 201 and "object" not in response.text
        saved[response.json()["id"]] = content
        # A client that lost the reply sends the same save again.
        assert (await c.post(t.files, json=body)).json() == response.json()
    assert source["id"] in saved and (await c.get(t.files)).json()["revision"] == 3

    assert (await c.delete(t.session)).status_code == 204
    await sweep(t)
    assert len(t.storage.objects) == 3
    for file_id, content in saved.items():
        assert (await c.get(f"{t.files}/{file_id}")).content == content
        assert (await c.get(f"/api/projects/{t.q}/files/{file_id}")).status_code == 404
    assert (await c.post(t.files, json=payload)).status_code == 404
    for key in t.storage.objects:
        t.storage.objects[key] = b"99"
    assert (await c.get(f"{t.files}/{file_id}")).status_code == 503


async def test_session_lists_report_the_latest_turn(project):
    t = project
    other = (await t.client.post("/api/sessions", json={"project_id": t.p})).json()["id"]

    async def statuses():
        listed = await t.client.get("/api/sessions", params={"project_id": t.p})
        return {item["id"]: item["last_run_status"] for item in listed.json()}

    assert await statuses() == {str(t.a): None, other: None}
    first = await db.start_run(t.db, t.a, "first", user_id="fleet:workspace")
    assert (await statuses())[str(t.a)] == "running"
    await db.finish_run(t.db, first.id, status="completed")
    second = await db.start_run(t.db, t.a, "second", user_id="fleet:workspace")
    await db.finish_run(t.db, second.id, status="failed", error="boom")
    assert await statuses() == {str(t.a): "failed", other: None}
    assert (await t.client.get(t.session)).json()["last_run_status"] == "failed"


async def test_racing_writers_and_pinned_pages(project):
    t = project
    c = t.client
    first = (await c.post(t.files, json=request(t.file))).json()
    other = (await c.post(t.session + "/files", files={"file": ("b.csv", b"1")})).json()
    third = (await c.post(t.session + "/files", files={"file": ("c.csv", b"2")})).json()

    async def race(*bodies):
        responses = await asyncio.gather(*(c.post(t.files, json=b) for b in bodies))
        return sorted(responses, key=lambda response: response.status_code)

    won, lost = await race(request(other, base=first["id"]), request(third, base=first["id"]))
    assert (won.status_code, lost.status_code) == (201, 412)
    same = request(t.file, "sources/same.csv")
    assert len({response.json()["id"] for response in await race(same, same)}) == 1
    both = await race(request(t.file, "sources/a"), request(t.file, "sources/z"))
    assert [response.status_code for response in both] == [201, 201]
    page = (await c.get(t.files + "?limit=1&offset=1")).json()
    assert page["revision"] == 5 and page["files"][0]["revision"] == 2
    assert (await c.get(t.files + "?revision=1")).json()["files"] == [first]
    history = (await c.get(t.files, params={"path": first["path"]})).json()
    assert [row["revision"] for row in history["files"]] == [2, 1]
    assert (await c.get(t.session + "/files/files/rows.csv")).content == b"10,20"


async def test_a_save_needs_the_file_that_was_reviewed(project):
    t = project
    c = t.client
    payload = request(t.file)
    assert (await c.post(f"/api/projects/{t.q}/files", json=payload)).status_code == 404
    for path in ["bad", "results/../x", "sources/inline-message-a", "sources/%2e", "notes/a/b"]:
        assert (await c.post(t.files, json=request(t.file, path))).status_code == 422
    guessed = {key: value for key, value in payload.items() if key != "expected_file_id"}
    assert (await c.post(t.files, json=guessed)).status_code == 422
    spoofed = {**payload, "source": {**payload["source"], "object_key": "spoof"}}
    assert (await c.post(t.files, json=spoofed)).status_code == 422
    missing = {**payload, "source": {**payload["source"], "file_id": str(uuid4())}}
    assert (await c.post(t.files, json=missing)).status_code == 404

    replaced = await c.post(t.session + "/files", files={"file": ("rows.csv", b"changed")})
    assert replaced.json()["id"] == t.file["id"]
    assert (await c.post(t.files, json=payload)).status_code == 409
    async with t.db.begin() as conn:
        file = await conn.get(db.File, UUID(t.file["id"]))
        file.path = db.inline_document_path(uuid4())
    assert (await c.post(t.files, json=request(replaced.json()))).status_code == 422
    assert (await c.get(t.files)).json() == {"revision": 0, "files": []}


async def test_paths_are_normalized(project):
    t = project
    payload = request(t.file, "sources/e\u0301.csv")
    saved = await t.client.post(t.files, json=payload)
    assert saved.status_code == 201
    assert saved.json()["path"] == "sources/é.csv"
    payload["path"] = "sources/é.csv"
    assert (await t.client.post(t.files, json=payload)).json() == saved.json()


async def test_an_upload_cannot_reach_a_project_archived_meanwhile(project):
    t = project
    c = t.client
    put = t.storage.put
    url = f"/api/projects/{t.p}"

    async def archive_first(*args, **kwargs):
        await put(*args, **kwargs)
        archived = await c.patch(url, json={"expected_revision": 0, "archive": True})
        assert archived.status_code == 200

    t.storage.put = archive_first
    response = await c.post(t.session + "/files", files={"file": ("rows.csv", b"changed")})
    assert response.status_code == 409
    assert (await c.get(t.session + "/files")).json() == [t.file]
    assert (await c.get(url)).json()["archived_at"]
    archived = (await c.get("/api/projects?archived=true&limit=100")).json()
    assert t.p in [row["id"] for row in archived]
    assert t.p not in [row["id"] for row in (await c.get("/api/projects?limit=100")).json()]
    assert (await c.get(f"/api/projects/{uuid4()}")).status_code == 404


async def test_lineage_marks_stale_and_unknown_results(project):
    t = project
    c = t.client
    source = (await c.post(t.files, json=request(t.file))).json()
    assert source["freshness"] == "source" and source["dependency_ids"] == []
    root = await db.start_run(t.db, t.a, "sum the source", user_id="fleet:workspace")
    digest = hashlib.sha256(b"30").hexdigest()
    staged = [await stage(t.db, "artifacts/total.txt", b"30", storage=t.storage)]
    async with t.db.begin() as conn:
        await conn.execute(
            update(db.Run)
            .where(db.Run.id == root.id)
            .values(project_inputs=[{"id": source["id"], "path": source["path"], "revision": 1}])
        )
    assert await db.finish_run(t.db, root.id, status="completed", answer="30", files=staged)
    unknown = [await stage(t.db, "artifacts/legacy.txt", b"30", storage=t.storage)]
    await call(t.db, db.publish_files, t.a, unknown)
    listed = {row["path"]: row for row in (await c.get(t.session + "/files")).json()}
    total = (
        await c.post(t.files, json=request(listed["artifacts/total.txt"], "results/total.txt"))
    ).json()
    assert total["dependency_ids"] == [source["id"]] and total["freshness"] == "current"
    note = dict(
        path="notes/total.txt",
        expected_file_id=None,
        source=dict(kind="answer", session_id=str(t.a), run_id=str(root.id), sha256=digest),
    )
    assert (await c.post(t.files, json=note)).json()["freshness"] == "current"
    legacy = request(listed["artifacts/legacy.txt"], "results/legacy.txt")
    assert (await c.post(t.files, json=legacy)).json()["freshness"] == "unknown"
    changed = await c.post(t.session + "/files", files={"file": ("rows.csv", b"10,25")})
    assert (
        await c.post(t.files, json=request(changed.json(), base=source["id"]))
    ).status_code == 201
    heads = {row["path"]: row for row in (await c.get(t.files)).json()["files"]}
    assert heads["results/total.txt"]["freshness"] == "stale"
    assert heads["notes/total.txt"]["freshness"] == "stale"
    assert heads["results/legacy.txt"]["freshness"] == "unknown"
    pinned = {row["path"]: row for row in (await c.get(t.files + "?revision=4")).json()["files"]}
    assert pinned["results/total.txt"]["freshness"] == "current"


def _view(t, root, selected=(), session_id=None, threads=()):
    turn = SimpleNamespace(
        project_id=UUID(t.p),
        session_id=session_id or t.a,
        project_revision=root.project_revision,
        selected_project_files=selected,
        selected_project_threads=threads,
    )
    sandbox = MemorySandbox()
    return sandbox, lambda stack, activity=None: project_files.ProjectFiles(
        t.runtime, turn, sandbox, stack, 5, activity
    )


async def test_manifest_keeps_sources_beside_local_and_selected_files(monkeypatch):
    source = dict(project_path="sources/a.csv", file_id="current", revision=3, freshness="source")
    monkeypatch.setattr(
        project_files.ProjectFiles, "catalog_preview", AsyncMock(return_value=[source])
    )
    turn = SimpleNamespace(selected_project_threads=[])
    async with AsyncExitStack() as stack:
        files = project_files.ProjectFiles(None, turn, MemorySandbox(), stack, 5)
        local = {"path": "artifacts/old.csv"}
        old = dict(source, file_id="old", revision=1, historical=True, path="/tmp/old")
        assert await files.manifest([local, old]) == [local, old, source]
        staged = dict(source, path="/tmp/current")
        assert await files.manifest([staged]) == [staged]
        assert not files.inputs() and not files.sandbox.files


async def test_tool_uuid_and_guidance_errors_translate_invalid_inputs(monkeypatch):
    valid = uuid4()
    assert turn_state.parse_tool_uuid(str(valid), "bad") == valid
    for invalid in (None, 123, "not-a-uuid"):
        with pytest.raises(turn_state.ToolGuidanceError, match="Use a valid id") as raised:
            turn_state.parse_tool_uuid(invalid, "Use a valid id")
        assert isinstance(raised.value, ValueError)
        assert isinstance(raised.value, dspy.CodeExecutionError)

    turn_stub = SimpleNamespace(
        project_id=uuid4(),
        session_id=uuid4(),
        project_revision=1,
        selected_project_files=(),
        selected_project_threads=(),
    )
    async with AsyncExitStack() as stack:
        files = project_files.ProjectFiles(None, turn_stub, MemorySandbox(), stack, 5)
        project_tools = {tool.name: tool.func for tool in files.tools()}
        for invalid in (None, 123, "not-a-uuid"):
            with pytest.raises(
                turn_state.ToolGuidanceError, match="Use a file_id from list_project_files"
            ) as open_err:
                await project_tools["open_project_file"](invalid)
            assert isinstance(open_err.value, ValueError)
            assert isinstance(open_err.value, dspy.CodeExecutionError)

            with pytest.raises(
                turn_state.ToolGuidanceError, match="Use the id from an exchange search hit"
            ) as excerpt_err:
                await project_tools["open_project_excerpt"](invalid)
            assert isinstance(excerpt_err.value, ValueError)
            assert isinstance(excerpt_err.value, dspy.CodeExecutionError)

        # Workspace session tools share ToolGuidanceError, parse_tool_uuid, and guided.
        monkeypatch.setattr(
            db, "get_saved_result", AsyncMock(side_effect=ValueError("Saved result missing"))
        )
        monkeypatch.setattr(
            db,
            "get_session_prior_prompt",
            AsyncMock(side_effect=ValueError("Prior prompt missing")),
        )
        prior_id = str(uuid4())
        ws_tools = {
            tool.name: tool.func
            for tool in turn_workspace.session_tools(
                None,
                turn_stub.session_id,
                MemorySandbox(),
                [{"user_run_id": prior_id}],
                stack,
                5,
            )
        }
        for invalid in (123, "not-a-uuid"):
            with pytest.raises(
                turn_state.ToolGuidanceError,
                match="Use a run_id from list_saved_results or omit before",
            ) as list_err:
                await ws_tools["list_saved_results"](invalid)
            assert isinstance(list_err.value, ValueError)
            assert isinstance(list_err.value, dspy.CodeExecutionError)
        for invalid in (None, 123, "not-a-uuid"):
            with pytest.raises(
                turn_state.ToolGuidanceError, match="Use a run_id from list_saved_results"
            ) as saved_err:
                await ws_tools["open_saved_result"](invalid)
            assert isinstance(saved_err.value, ValueError)
            assert isinstance(saved_err.value, dspy.CodeExecutionError)
        with pytest.raises(turn_state.ToolGuidanceError, match="Saved result missing"):
            await ws_tools["open_saved_result"](str(valid))
        with pytest.raises(
            turn_state.ToolGuidanceError, match="Use a user_run_id from prior_turns"
        ):
            await ws_tools["open_prior_user_message"]("wrong")
        with pytest.raises(turn_state.ToolGuidanceError, match="Prior prompt missing"):
            await ws_tools["open_prior_user_message"](prior_id)


async def test_turn_reads_its_pinned_project_view(project, monkeypatch):
    t = project
    c = t.client
    v1 = (await c.post(t.files, json=request(t.file))).json()
    peer = await db.create_session(t.db, project_id=UUID(t.p), user_id="fleet:workspace")
    await db.update_workspace_settings_overrides(t.db, {"history_max_turns": 3})
    try:
        root = await db.start_run(t.db, peer.id, "read the rows", user_id="fleet:workspace")
    finally:
        await db.reset_workspace_settings_overrides(t.db)
    assert root.project_revision == 1 and root.settings_snapshot == {"history_max_turns": 3}
    changed = await c.post(t.session + "/files", files={"file": ("rows.csv", b"10,25")})
    v2 = (await c.post(t.files, json=request(changed.json(), base=v1["id"]))).json()
    sandbox, view = _view(t, root)
    async with AsyncExitStack() as stack:
        _, empty_view = _view(t, SimpleNamespace(project_revision=0))
        activity = RunActivity()
        assert await empty_view(stack, activity).catalog_preview() == []
        assert not activity.rows()
        files = view(stack, RunActivity())
        tools = {tool.name: tool.func for tool in files.tools()}
        assert await files.catalog_preview() == [
            dict(project_path="sources/rows.csv", file_id=v1["id"], revision=1, freshness="source")
        ]
        assert not sandbox.files and not files.inputs()
        listed = await tools["list_project_files"]()
        assert [row["file_id"] for row in listed["items"]] == [v1["id"]]
        assert listed["revision"] == 1 and listed["items"][0]["freshness"] == "source"
        with pytest.raises(ValueError, match="list_project_files"):
            await tools["open_project_file"](v2["id"])
        with pytest.raises(ValueError, match="list_project_files"):
            await tools["open_project_file"]("not-an-id")
        opened = await tools["open_project_file"](v1["id"])
        assert opened["path"].startswith("/tmp/fleet-project-") and opened["path"].endswith(".csv")
        assert sandbox.files[opened["path"]] == b"10,20"
        assert await tools["open_project_file"](v1["id"]) == opened
        assert len(sandbox.files) == 1 and not sandbox.removed
        row, reused = [row for row in files.activity.rows() if row["kind"] == "project_file"]
        assert reused["reused"]
        assert opened["freshness"] == "source"
        assert await tools["list_project_files"]() == listed
        assert files.activity.rows()[-1]["reused"]
        hits = await tools["search_project_context"]("rows")
        assert hits["revision"] == 1 and hits["items"][0]["kind"] == "file"
        assert not (await tools["search_project_context"]("absent"))["items"]
        with pytest.raises(ValueError, match="next_cursor"):
            await tools["search_project_context"]("rows", "bad")
        assert row["path"] == "sources/rows.csv" and row["status"] == "completed"
        inputs = files.inputs()
        sandbox.files[opened["path"]] = b"changed"
        with pytest.raises(turn_workspace.SandboxStartupError, match="integrity"):
            await files.open(UUID(v1["id"]))
        failed = files.activity.rows()[-1]
        assert failed["kind"] == "project_file" and failed["status"] == "failed"
        assert failed["reused"] is True
        assert failed["path"] == "sources/rows.csv"
        assert failed["file_id"] == v1["id"]
        assert failed["revision"] == 1
        assert failed["freshness"] == "source"
    assert sandbox.removed == [opened["path"].rsplit("/", 1)[0]]
    assert inputs == [
        {
            "id": v1["id"],
            "path": "sources/rows.csv",
            "revision": 1,
            "sha256": v1["sha256"],
            "selected": False,
            "historical": False,
        }
    ]
    assert await db.finish_run(
        t.db, root.id, status="completed", answer="30", project_inputs=inputs
    )
    async with t.db() as conn:
        assert (await conn.get(db.Run, root.id)).project_inputs == inputs

    later = await db.start_run(t.db, peer.id, "read again", user_id="fleet:workspace")
    assert later.project_revision == 2 and later.settings_snapshot == {}
    _, view = _view(t, later)
    async with AsyncExitStack() as stack:
        files = view(stack)
        listed = await files.tools()[0].func()
        assert [row["file_id"] for row in listed["items"]] == [v2["id"]]
        with pytest.raises(ValueError, match="older version"):
            await files.open(UUID(v1["id"]))
    _, view = _view(t, later, (UUID(v1["id"]),))
    async with AsyncExitStack() as stack:
        (selected,) = await view(stack).stage_selected()
        assert selected["historical"] and selected["revision"] == 1
    await db.finish_run(t.db, later.id, status="cancelled")


async def test_project_reads_are_bounded(project, monkeypatch):
    t = project
    c = t.client
    saved = []
    for name in ("sources/a.csv", "sources/b.csv", "notes/c.txt"):
        saved.append((await c.post(t.files, json=request(t.file, name))).json())
    root = await db.start_run(t.db, t.a, "bounded", user_id="fleet:workspace")
    _, view = _view(t, root)
    monkeypatch.setattr(project_files, "PROJECT_PAGE_SIZE", 2)
    async with AsyncExitStack() as stack:
        files = view(stack)
        listing = files.tools()[0].func
        first = await listing()
        assert [row["path"] for row in first["items"]] == ["notes/c.txt", "sources/a.csv"]
        second = await listing(cursor=first["next_cursor"])
        assert [row["path"] for row in second["items"]] == ["sources/b.csv"]
        assert not second["next_cursor"]
        assert [row["path"] for row in (await listing("SOURCES B"))["items"]] == ["sources/b.csv"]
        assert not (await listing("100%"))["items"]
        monkeypatch.setattr(project_files, "PROJECT_OPENS_PER_TURN", 1)
        await files.open(UUID(saved[0]["id"]))
        with pytest.raises(ValueError, match="already opened"):
            await files.open(UUID(saved[1]["id"]))
    async with AsyncExitStack() as stack:
        files = view(stack)
        monkeypatch.setattr(project_files, "PROJECT_BYTES_PER_TURN", 4)
        with pytest.raises(ValueError, match="256 MiB"):
            await files.open(UUID(saved[0]["id"]))
    await db.finish_run(t.db, root.id, status="cancelled")


async def test_project_memory_stays_in_its_project(project, monkeypatch, settings):
    t = project
    pid = UUID(t.p)
    qid = UUID(t.q)
    marker = f"projectfact{uuid4().hex}"
    global_fact = db.Memory(kind="fact", scope="global", content=marker, approved=True)
    async with t.db.begin() as conn:
        conn.add(global_fact)
    local = await call(
        t.db,
        db.save_or_update_memory,
        project_id=pid,
        session_id=t.a,
        content=marker + " local",
        approved=True,
    )
    turn = SimpleNamespace(
        session_id=t.a,
        project_id=pid,
        prompt=marker,
        run_id=uuid4(),
        settings_snapshot=None,
        account=SERVER_ACCOUNT,
    )
    try:
        assert [
            m.id
            for m in await call(
                t.db, db.search_memories, marker, project_id=pid, include_global=False
            )
        ] == [local.id]
        # Tiered recall returns project facts before global facts.
        records, _, supplied = await turn_memories.retrieve_turn_memories(
            SimpleNamespace(sessionmaker=t.db),
            SimpleNamespace(**vars(turn), pinned_skills=[], skills=SkillRegistry(())),
            [],
        )
        assert [m.id for m in records] == [local.id, global_fact.id] == [m.id for m in supplied]
        assert [
            m.id
            for m in await call(
                t.db, db.search_memories, marker, project_id=qid, include_global=True
            )
        ] == [global_fact.id]

        async def gate(_settings, _prompt, _answer, merged, *, on_save, **_options):
            assert {item["scope"] for item in merged} == {"project", "global"}
            await on_save(
                memory.MemoryCandidate("update", True, 0.95, True, "rewritten", str(global_fact.id))
            )
            await on_save(memory.MemoryCandidate("insert", True, 0.95, True, "kept"))

        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def noop_lm(*_args, **_kwargs):
            yield None

        monkeypatch.setattr(turn_memories, "effective_settings", AsyncMock(return_value=settings))
        monkeypatch.setattr(turn_memories, "open_sub_lm", noop_lm)
        monkeypatch.setattr(turn_memories, "open_decision_lm", noop_lm)
        monkeypatch.setattr(turn_memories.memory, "consolidate_memory", gate)
        global_item = {
            "id": str(global_fact.id),
            "content": marker,
            "scope": "global",
            "approved": True,
        }
        await turn_memories._consolidate_memory(
            SimpleNamespace(sessionmaker=t.db, settings=settings), turn, "answer", [global_item]
        )
        async with t.db() as conn:
            assert (await conn.get(db.Memory, global_fact.id)).content == marker
        kept = await call(t.db, db.search_memories, "kept", project_id=pid)
        assert [(m.content, m.scope, m.origin_session_id) for m in kept] == [
            ("kept", "project", t.a)
        ]
    finally:
        async with t.db.begin() as conn:
            await conn.execute(delete(db.Memory).where(db.Memory.id == global_fact.id))


async def test_project_policy_gates_skills(project):
    t = project
    c = t.client
    t.runtime.skills = registry = SkillRegistry.load(bundled_skills_dir())
    url = f"/api/projects/{t.p}/policy"
    fresh = (await c.get(f"/api/projects/{t.p}")).json()
    assert [fresh[k] for k in ("instructions", "skill_allowlist", "default_pins")] == ["", None, []]
    policy = {
        "expected_version": 0,
        "instructions": "Answer in euros.",
        "skill_allowlist": ["xlsx", "report-writing"],
        "default_pins": ["report-writing"],
    }
    for bad, status in (
        ({**policy, "skill_allowlist": ["missing"]}, 422),
        ({**policy, "skill_allowlist": ["spreadsheet-audit"]}, 422),
        ({**policy, "default_pins": ["pdf"]}, 422),
        ({**policy, "instructions": "é" * 1025}, 422),
        ({**policy, "expected_version": 3}, 409),
    ):
        assert (await c.put(url, json=bad)).status_code == status
    # A default that cannot run would refuse every turn in the project, so saving it fails.
    no_search = t.runtime.settings.model_copy(update={"tavily_api_key": None})
    t.runtime.settings, configured = no_search, t.runtime.settings
    unavailable = {**policy, "skill_allowlist": None, "default_pins": ["web-research"]}
    refused = await c.put(url, json=unavailable)
    assert refused.status_code == 422 and "web-research is unavailable" in refused.text
    t.runtime.settings = configured
    saved = (await c.put(url, json=policy)).json()
    assert saved["skill_allowlist"] == ["xlsx", "report-writing"] and saved["policy_version"] == 1
    assert (await c.put(url, json=policy)).status_code == 409

    message = {"messages": [{"role": "user", "parts": [{"type": "text", "text": "Sum it"}]}]}
    refused = await c.post(t.session + "/chat", json={**message, "pinned_skills": ["pdf"]})
    assert refused.status_code == 422 and "does not allow" in refused.text
    async with t.db() as conn:
        runs = select(func.count()).where(db.Run.session_id == t.a)
        assert await conn.scalar(runs) == 0
    seen = []
    root = await db.start_run(t.db, t.a, "Sum it", seen.append, user_id="fleet:workspace")
    await db.finish_run(t.db, root.id, status="cancelled")
    frozen = {"version": 1, **{k: saved[k] for k in policy if k != "expected_version"}}
    assert seen == [root.project_policy] == [frozen]

    settings = t.runtime.settings.model_copy(update={"tavily_api_key": None})
    allowed, pins = chat._project_skills(registry, ["xlsx"], frozen, settings)
    assert [skill.name for skill in allowed.skills] == ["report-writing", "xlsx"]
    assert pins == ["xlsx", "report-writing"]
    disabled = {**frozen, "skill_allowlist": [], "default_pins": []}
    off, _ = chat._project_skills(registry, [], disabled, settings)
    assert off.skills == () and registry.only(None) is registry
    # Missing default_pins (e.g. deleted global Skills) are silently filtered out at admission.
    _, filtered_pins = chat._project_skills(registry.only(["xlsx"]), [], frozen, settings)
    assert filtered_pins == []
    # Present but unavailable default_pins still fail with 409.
    with pytest.raises(HTTPException) as stale:
        chat._project_skills(
            registry,
            [],
            {**frozen, "skill_allowlist": None, "default_pins": ["web-research"]},
            settings,
        )
    assert stale.value.status_code == 409
    assert "Edit the project's Skills" in str(stale.value.detail)


async def test_project_procedures_are_shared_by_review(project):
    t = project
    c = t.client
    peer = await db.create_session(t.db, project_id=UUID(t.p), user_id="fleet:workspace")
    outsider = await db.create_session(t.db, project_id=UUID(t.q), user_id="fleet:workspace")
    query = f"Reconcile currency columns {uuid4().hex}"
    procedures = {}
    for sid in (t.a, outsider.id):
        run = await db.start_run(t.db, sid, query, user_id="fleet:workspace")
        await db.finish_run(t.db, run.id, status="completed", answer="ok")
        procedures[sid] = await call(
            t.db,
            db.save_turn_memory,
            sid,
            run.id,
            user_id="fleet:workspace",
            content=f"{query} first.",
            skill_name=None,
        )
    source, other_project = procedures[t.a], procedures[outsider.id]
    listed = (await c.get("/api/memories", params={"memory_id": str(source.id)})).json()
    assert listed[0]["project_id"] == t.p
    share = {"approved": True, "scope": "project"}
    assert await call(t.db, db.recall_procedures, peer.id, query, [], UUID(t.p)) == []
    shared = (await c.patch(f"/api/memories/{source.id}", json=share)).json()
    assert shared["scope"] == "project" and shared["approved"]
    recalled = await call(t.db, db.recall_procedures, peer.id, query, [], UUID(t.p))
    assert [m.id for m in recalled] == [source.id]
    assert await call(t.db, db.recall_procedures, outsider.id, query, [], UUID(t.q)) == []
    revoked = (await c.patch(f"/api/memories/{source.id}", json={"approved": False})).json()
    assert revoked["scope"] == "project" and not revoked["approved"]
    assert await call(t.db, db.recall_procedures, peer.id, query, [], UUID(t.p)) == []
    # A procedure promoted to global keeps origin_project_id even after its origin thread is
    # deleted, so it can return to project scope while session scope is rejected with 422.
    promoted = await c.patch(
        f"/api/memories/{other_project.id}",
        json={
            "approved": True,
            "scope": "global",
            "expected_content": other_project.content,
            "expected_scope": "session",
        },
    )
    assert promoted.status_code == 200
    async with t.db.begin() as conn:
        await conn.execute(delete(db.Session).where(db.Session.id == outsider.id))
    try:
        assert (
            await c.patch(
                f"/api/memories/{other_project.id}", json={"approved": True, "scope": "session"}
            )
        ).status_code == 422
        returned = await c.patch(
            f"/api/memories/{other_project.id}",
            json={**share, "expected_content": other_project.content, "expected_scope": "global"},
        )
        assert returned.status_code == 200
        assert returned.json()["scope"] == "project"
        assert returned.json()["project_id"] == t.q
    finally:
        async with t.db.begin() as conn:
            await conn.execute(delete(db.Memory).where(db.Memory.id == other_project.id))


async def test_session_tools_run_on_the_caller_loop():
    """Sandboxed code reaches project tools through a synchronous dispatcher.

    The tools share the caller's database pool and Daytona client, so they must not run on a
    temporary loop that closes connections those clients reuse, and nested RLMs cannot invoke them.
    """
    loops = []

    async def open_project_file(file_id: str) -> str:
        loops.append(asyncio.get_running_loop())
        return f"/tmp/fleet-project/{file_id}.csv"

    workspace = SimpleNamespace(
        run_id="run",
        emit=AsyncMock(),
        interpreter_factory=None,
        session_tools=[dspy.Tool(open_project_file)],
        tools_for_run=[],
    )
    run = agent._Run(workspace, asyncio.get_running_loop())
    [wrapped] = run._wrapped_tools()

    assert await asyncio.to_thread(wrapped, file_id="a") == "/tmp/fleet-project/a.csv"
    assert loops == [asyncio.get_running_loop()]

    def call_at_depth_one() -> str:
        token = tools.RUN_DEPTH.set(1)
        try:
            return wrapped(file_id="a")
        finally:
            tools.RUN_DEPTH.reset(token)

    with pytest.raises(dspy.CodeExecutionError, match="only available in the root workspace"):
        await asyncio.to_thread(call_at_depth_one)


async def test_sibling_context_and_retention(project):
    t = project
    pid = UUID(t.p)
    peer = await db.create_session(t.db, project_id=pid, user_id="fleet:workspace")
    run = await db.start_run(t.db, t.a, "What is the total?", user_id="fleet:workspace")
    await db.finish_run(t.db, run.id, status="completed", answer="Neptune total 30")
    fact = await call(
        t.db,
        db.save_or_update_memory,
        session_id=t.a,
        project_id=pid,
        content="Neptune sales",
        approved=True,
    )
    procedure = await call(
        t.db,
        db.save_turn_memory,
        t.a,
        run.id,
        user_id="fleet:workspace",
        content="Neptune total by sum",
        skill_name=None,
    )
    response = await t.client.patch(
        f"/api/memories/{procedure.id}", json={"approved": True, "scope": "project"}
    )
    assert response.status_code == 200
    await t.client.post(t.files, json=request(t.file))
    results = await call(t.db, projects.search_context, pid, 1, peer.id, "Neptune OR rows")
    assert all(
        "StopSel" not in item["snippet"] and "</b>" not in item["snippet"] for item in results
    )
    assert {item["kind"] for item in results} == {"file", "memory", "exchange"}
    assert await call(t.db, projects.search_context, UUID(t.q), 1, peer.id, "Neptune") == []
    page = await call(t.db, projects.exchange_excerpt, pid, peer.id, run.id, 0)
    assert "30" in page["excerpt"]
    with pytest.raises(ValueError, match="Exchange unavailable"):
        await call(t.db, projects.exchange_excerpt, UUID(t.q), peer.id, run.id, 0)
    _, view = _view(t, SimpleNamespace(project_revision=1), session_id=peer.id)
    async with AsyncExitStack() as stack:
        activity = RunActivity()
        tools = {tool.name: tool.func for tool in view(stack, activity).tools()}
        excerpt = tools["open_project_excerpt"]
        page = await excerpt(str(run.id))
        assert page["link"] == f"#/sessions/{t.a}?run={run.id}"
        assert page["next_offset"] is None and await excerpt(str(run.id)) == page
        assert activity.rows()[-1]["reused"]
        assert "Neptune" not in str(activity.rows())
        async with t.db.begin() as conn:
            await conn.execute(delete(db.Session).where(db.Session.id == t.a))
        with pytest.raises(ValueError, match="Exchange unavailable"):
            await excerpt(str(run.id))
        assert activity.rows()[-1]["status"] == "failed"
    with pytest.raises(ValueError, match="Exchange unavailable"):
        await call(t.db, projects.exchange_excerpt, pid, peer.id, run.id, 0)
    assert not await call(t.db, db.search_memories, "Neptune", project_id=UUID(t.q))
    retained = await call(t.db, db.search_memories, "Neptune", project_id=pid)
    assert [m.id for m in retained] == [fact.id]
    with activity.step("memory") as (row_id, _):
        turn_memories.record_memory_evidence(activity, row_id, retained, [], retained)
    source = activity.rows()[-1]["evidence"]["outputs"]["Supplied sources"][0]
    assert source["scope"] == "project" and source["memory_id"] == str(fact.id)
    assert [m.id for m in await call(t.db, db.recall_procedures, peer.id, "Neptune", [], pid)] == [
        procedure.id
    ]
    url = f"/api/memories/{procedure.id}"
    revoked = (await t.client.patch(url, json={"approved": False})).json()
    assert not revoked["approved"] and revoked["scope"] == "project"
    assert not await call(t.db, db.recall_procedures, peer.id, "Neptune", [], pid)
    assert not await call(t.db, projects.search_context, pid, 1, peer.id, "sum")
    denied = await t.client.patch(url, json={"approved": True, "scope": "session"})
    assert denied.status_code == 422
    restored = await t.client.patch(url, json={"approved": True, "scope": "project"})
    assert restored.json()["origin_run_id"] is None and restored.json()["kind"] == "procedure"
    assert [m.id for m in await call(t.db, db.recall_procedures, peer.id, "Neptune", [], pid)] == [
        procedure.id
    ]
    assert not await call(t.db, projects.search_context, UUID(t.q), 1, peer.id, "sum")
    records = (await t.client.get(f"/api/memories?project_id={pid}")).json()
    assert {r["kind"] for r in records} == {"fact", "procedure"}
    assert all(r["origin_session_id"] is None and r["project_id"] == t.p for r in records)


async def test_chosen_threads_belong_to_the_project(project, monkeypatch):
    t = project
    peer = await db.create_session(t.db, project_id=UUID(t.p), user_id="fleet:workspace")
    foreign = await db.create_session(t.db, project_id=UUID(t.q), user_id="fleet:workspace")
    message = {"messages": [{"role": "user", "parts": [{"type": "text", "text": "compare"}]}]}
    seen = []

    async def run_turn(runtime, current, queue, background):
        seen.append(current.selected_project_threads)
        return []

    monkeypatch.setattr(chat, "_run_turn", run_turn)

    async def post(*ids, session=t.a):
        chosen = {**message, "selected_project_thread_ids": [str(item) for item in ids]}
        return (await t.client.post(f"/api/sessions/{session}/chat", json=chosen)).status_code

    assert await post(peer.id, peer.id) == 200
    for refused in (t.a, foreign.id, uuid4()):
        assert await post(peer.id, refused) == 404
    assert await post(*(uuid4() for _ in range(9))) == 422
    assert seen == [(peer.id,)]


async def test_chosen_threads_are_listed_for_the_agent(project):
    t = project
    peer = await db.create_session(t.db, project_id=UUID(t.p), user_id="fleet:workspace")
    runs = []
    for prompt, status in (
        ("What is the total?", "completed"),
        ("And the mean?", "failed"),
        ("Round it " + "x" * 300, "completed"),
    ):
        run = await db.start_run(t.db, peer.id, prompt, user_id="fleet:workspace")
        await db.finish_run(t.db, run.id, status=status, answer="30")
        runs.append(run)
    empty = await db.create_session(
        t.db, project_id=UUID(t.p), user_id="fleet:workspace", title="Empty"
    )
    _, view = _view(t, SimpleNamespace(project_revision=0), threads=(peer.id, empty.id))
    async with AsyncExitStack() as stack:
        files = view(stack)
        upload, first, second = await files.manifest([{"path": "files/a.csv"}])
        assert upload == {"path": "files/a.csv"}
        assert first["kind"] == "thread" and first["title"] == "What is the total?"
        assert "open_project_excerpt" in first["note"]
        assert [item["exchange_id"] for item in first["exchanges"]] == [
            str(runs[2].id),
            str(runs[0].id),
        ]
        assert first["exchanges"][0]["asked"] == ("Round it " + "x" * 300)[:200]
        assert second["title"] == "Empty" and second["exchanges"] == []
        assert "no finished answer" in second["note"]
        excerpt = {tool.name: tool.func for tool in files.tools()}["open_project_excerpt"]
        assert "30" in (await excerpt(first["exchanges"][1]["exchange_id"]))["excerpt"]


async def test_project_skill_survives_source_thread(project):
    t = project
    name = "cedar-check"
    content = (
        b"---\nname: cedar-check\ndescription: Check Cedar totals\n---\nUse the latest source.\n"
    )
    await call(t.db, db.install_skill, name, content, UUID(t.p))
    await call(t.db, db.install_skill, name, content, UUID(t.p))
    with pytest.raises(db.SkillConflictError):
        await call(t.db, db.install_skill, name, content + b"Other.\n", UUID(t.p))
    # A different global Skill does not turn an identical project retry into a conflict.
    try:
        await call(t.db, db.install_skill, name, content + b"Global.\n")
        await call(t.db, db.install_skill, name, content, UUID(t.p))
        with pytest.raises(db.SkillConflictError):
            await call(t.db, db.install_skill, name, content, UUID(t.q))
    finally:
        await call(t.db, db.delete_global_skill, name)
    async with t.db.begin() as conn:
        await conn.execute(delete(db.Session).where(db.Session.id == t.a))
    path = f"/api/projects/{t.p}/skills"
    assert (await t.client.get(path)).json() == [name]
    for suffix, status in (("", 404), (f"?project_id={t.q}", 404), (f"?project_id={t.p}", 200)):
        assert (await t.client.get("/api/skills/" + name + suffix)).status_code == status
    deleted = await t.client.delete(path + "/" + name)
    assert deleted.status_code == 204
    assert (await t.client.get(path)).json() == []


async def test_project_catalog_large_pages(project):
    """Metadata fixture only. Never allocate one thousand real objects."""
    t = project
    pid = UUID(t.p)
    async with t.db.begin() as conn:
        await conn.execute(
            text("""
            INSERT INTO sessions(project_id,title)
            SELECT :pid, 'Thread '||n FROM generate_series(1,205) n
        """),
            dict(pid=pid),
        )
        await conn.execute(
            text("""
            WITH stored AS (
                INSERT INTO objects(key,sha256,size_bytes,search_text)
                SELECT 'pages/'||n||'/'||:sid,repeat('b',64),1048576,
                    CASE WHEN n=1000 THEN 'orchid' ELSE 'other' END
                FROM generate_series(1,1000) n
                RETURNING key
            )
            INSERT INTO project_files(project_id,path,object_key,source_session_id,
                source_kind,revision,dependency_ids)
            SELECT :pid,CASE WHEN n<=30 THEN 'results/' ELSE 'sources/' END
                ||lpad(n::text,4,'0')||'.csv',
                key,CAST(:sid AS uuid),CASE WHEN n<=30 THEN 'artifact' ELSE 'input' END,n,'[]'
            FROM (SELECT key,split_part(key,'/',2)::int AS n FROM stored) s
        """),
            dict(pid=pid, sid=str(t.a)),
        )
        await conn.execute(update(Project).where(Project.id == pid).values(revision=1000))
    sandbox, view = _view(t, SimpleNamespace(project_revision=999))
    async with AsyncExitStack() as stack:
        files = view(stack)
        local = {"path": "artifacts/old.csv"}
        manifest = await files.manifest([local])
        assert manifest[0] == local
        assert [item["revision"] for item in manifest[1:]] == [999, 998, 997, 996, 995]
        assert not files.inputs() and not sandbox.files
        catalog = await files.tools()[0].func()
        assert len(catalog["items"]) == 20
        assert catalog["next_cursor"] == "results/0020.csv"
    last = await t.client.get(f"/api/sessions?project_id={pid}&offset=200")
    assert len(last.json()) == 6
    page = (await t.client.get(t.files + "?offset=900&limit=100&revision=1000")).json()
    assert len(page["files"]) == 100 and page["files"][-1]["path"] == "sources/1000.csv"
    assert not await call(t.db, projects.search_context, pid, 999, t.a, "orchid")
    [hit] = await call(t.db, projects.search_context, pid, 1000, t.a, "orchid")
    assert hit["title"] == "sources/1000.csv"
    assert len(await call(t.db, projects.search_context, pid, 1000, t.a, "other")) == 20


async def test_project_memory_locks_the_project_before_its_thread(project):
    """Saving a file locks the project, then the thread. Memories must use the same order."""
    t = project
    pid = UUID(t.p)
    async with t.db.begin() as saving:
        await saving.get(Project, pid, with_for_update=True)
        remembering = asyncio.create_task(
            call(
                t.db,
                db.save_or_update_memory,
                session_id=t.a,
                project_id=pid,
                content="Ordered lock",
                approved=True,
            )
        )
        await asyncio.sleep(0.3)
        assert not remembering.done()
        # The waiting memory must not already hold the thread the file save needs next.
        async with t.db.begin() as other:
            await other.execute(
                select(db.Session.id).where(db.Session.id == t.a).with_for_update(nowait=True)
            )
    memory = await asyncio.wait_for(remembering, 5)
    assert memory.project_id == pid


async def _finish_artifact(t, path, content, *, session_id=None, share=True, inputs=None):
    """End a turn with one file, shared with the project as a turn shares its results."""
    sid = session_id or t.a
    root = await db.start_run(t.db, sid, "generate", user_id="fleet:workspace")
    assert await db.finish_run(
        t.db,
        root.id,
        status="completed",
        answer="done",
        files=[await stage(t.db, path, content, storage=t.storage)],
        results={path: result_path(sid, path)} if share else {},
        project_inputs=inputs,
    )
    return root


async def _heads(t):
    return {row["path"]: row for row in (await t.client.get(t.files)).json()["files"]}


async def test_a_finished_turn_shares_its_results(project):
    t = project
    source = (await t.client.post(t.files, json=request(t.file))).json()
    path = "artifacts/report.csv"
    shared = result_path(t.a, path)
    inputs = [{"id": source["id"], "path": source["path"], "revision": 1}]
    first = await _finish_artifact(t, path, b"first", inputs=inputs)
    head = (await _heads(t))[shared]
    assert (head["revision"], head["source_run_id"]) == (2, str(first.id))
    assert head["dependency_ids"] == [source["id"]] and head["freshness"] == "current"

    # A draft stays in the thread. The next result becomes a new version of the same path.
    await _finish_artifact(t, path, b"draft", share=False)
    assert (await _heads(t))[shared]["id"] == head["id"]
    second = await _finish_artifact(t, path, b"second")
    assert (await _heads(t))[shared]["source_run_id"] == str(second.id)
    history = (await t.client.get(t.files, params={"path": shared})).json()["files"]
    assert [row["revision"] for row in history] == [3, 2]
    await sweep(t)
    assert (await t.client.get(f"{t.files}/{head['id']}")).content == b"first"
    assert b"draft" not in t.storage.objects.values()

    # Another thread's work, or a person's edit, keeps its path.
    head = (await _heads(t))[shared]
    edited = await t.client.post(
        f"{t.files}/{head['id']}/versions", files={"file": ("report.csv", b"corrected")}
    )
    assert edited.status_code == 201
    await _finish_artifact(t, path, b"third")
    assert (await _heads(t))[shared]["id"] == edited.json()["id"]
    assert (await t.client.get(f"{t.session}/files/{path}")).content == b"third"
    peer = await db.create_session(t.db, project_id=UUID(t.p), user_id="fleet:workspace")
    taken = result_path(t.a, "artifacts/taken.csv")
    upload = await t.client.post(
        f"/api/sessions/{peer.id}/files", files={"file": ("c.csv", b"peer")}
    )
    assert (await t.client.post(t.files, json=request(upload.json(), taken))).status_code == 201
    await _finish_artifact(t, "artifacts/taken.csv", b"mine")
    assert (await _heads(t))[taken]["source_session_id"] == str(peer.id)


def test_result_paths_are_safe_and_distinct():
    session = uuid4()
    path = result_path(session, "artifacts/report.csv")
    assert path.startswith("results/report-") and path.endswith(".csv")
    assert path == result_path(session, "artifacts/report.csv")
    others = [
        result_path(uuid4(), "artifacts/report.csv"),
        result_path(session, "artifacts/a/report.csv"),
        result_path(session, "artifacts/b/report.csv"),
    ]
    assert len({path, *others}) == 4
    # These characters grow when they are normalized, past the longest filename allowed.
    long = result_path(session, "artifacts/" + "\u0958" * 46 + ".txt")
    assert long.startswith("results/result-") and len(long.encode()) <= 255
    reserved = result_path(session, "artifacts/inline-message-result.txt")
    assert reserved.startswith("results/result-inline-message-result-")


def finish_phases(execution, project_files, artifacts, answer, declared):
    """Stand in for the phases that need a sandbox and a model."""
    execution.project = project_files
    execution.prepare = AsyncMock(return_value=SimpleNamespace(files=[]))
    execution.route = AsyncMock(return_value=SimpleNamespace(memories=[]))
    execution.invoke = AsyncMock(
        return_value=SimpleNamespace(answer=answer, artifact_paths=declared)
    )
    execution.publish = AsyncMock(return_value=artifacts)


async def test_turn_execution_shares_only_declared_results(project, monkeypatch):
    t = project
    source = (await t.client.post(t.files, json=request(t.file))).json()
    monkeypatch.setattr(turn, "consolidate_turn", AsyncMock())
    root = await db.start_run(t.db, t.a, "total", user_id="fleet:workspace")
    permit = turn_state.TurnPermit(asyncio.Semaphore(1))
    await permit.semaphore.acquire()
    current_turn = turn_state.Turn(
        run_id=root.id,
        session_id=t.a,
        prompt="total",
        pinned_skills=[],
        skills=SkillRegistry(()),
        deadline=asyncio.get_running_loop().time() + 30,
        permit=permit,
        project_id=UUID(t.p),
        project_revision=1,
        project_policy={
            "version": 0,
            "instructions": "",
            "skill_allowlist": None,
            "default_pins": [],
        },
    )
    background = BackgroundTasks()
    execution = turn.TurnExecution(t.runtime, current_turn, asyncio.Queue(), background, trace=None)
    opened = SimpleNamespace(
        inputs=lambda: [{"id": source["id"], "path": source["path"], "revision": 1}]
    )
    files = [
        await stage(t.db, path, b"30", storage=t.storage)
        for path in ("artifacts/total.csv", "artifacts/draft.csv")
    ]
    # Models name a result with or without its folder in the sandbox, or twice.
    declared = ["/workspace/artifacts/total.csv", "artifacts/total.csv", "artifacts/missing.csv"]
    finish_phases(execution, opened, files, "30", declared)

    await execution.execute()
    await background()

    heads = await _heads(t)
    assert set(heads) == {"sources/rows.csv", result_path(t.a, "artifacts/total.csv")}
    shared = heads[result_path(t.a, "artifacts/total.csv")]
    assert shared["dependency_ids"] == [source["id"]]
    assert shared["freshness"] == "current"


async def test_session_file_edit_preserves_kind_guards_conflicts_and_protects_skill(project):
    t = project
    # Input file edit (files/notes.md) preserves kind="input" and clears origin_run_id.
    uploaded = await t.client.post(f"{t.session}/files", files={"file": ("notes.md", b"# v1\n")})
    assert uploaded.status_code == 201
    notes = uploaded.json()

    edited = await t.client.put(
        f"{t.session}/files/files/notes.md",
        data={"expected_sha256": notes["sha256"]},
        files={"file": ("notes.md", b"# v2\n")},
    )
    assert edited.status_code == 200
    notes_v2 = edited.json()
    assert notes_v2["kind"] == "input"
    assert notes_v2["origin_run_id"] is None
    assert notes_v2["sha256"] == hashlib.sha256(b"# v2\n").hexdigest()

    # Stale expected_sha256 returns 409 Conflict (not 404).
    stale = await t.client.put(
        f"{t.session}/files/files/notes.md",
        data={"expected_sha256": notes["sha256"]},
        files={"file": ("notes.md", b"# v3\n")},
    )
    assert stale.status_code == 409

    # Missing path returns 404.
    missing = await t.client.put(
        f"{t.session}/files/files/missing.md",
        data={"expected_sha256": "0" * 64},
        files={"file": ("missing.md", b"hi")},
    )
    assert missing.status_code == 404

    # SKILL.md artifacts and inline messages are rejected with 422.
    skill_reject = await t.client.put(
        f"{t.session}/files/artifacts/demo/SKILL.md",
        data={"expected_sha256": "0" * 64},
        files={"file": ("SKILL.md", b"---\nname: demo\n---\n")},
    )
    assert skill_reject.status_code == 422
    inline_reject = await t.client.put(
        f"{t.session}/files/files/inline-message-abc.txt",
        data={"expected_sha256": "0" * 64},
        files={"file": ("inline-message-abc.txt", b"x")},
    )
    assert inline_reject.status_code == 422

    # Artifact edit preserves kind="artifact" and clears origin_run_id.
    root = await _finish_artifact(t, "artifacts/report.md", b"old report")
    async with t.db() as conn:
        art = await conn.scalar(
            select(db.File).where(db.File.session_id == t.a, db.File.path == "artifacts/report.md")
        )
    assert art is not None and art.origin_run_id == root.id
    art_edit = await t.client.put(
        f"{t.session}/files/artifacts/report.md",
        data={"expected_sha256": art.sha256},
        files={"file": ("report.md", b"new report")},
    )
    assert art_edit.status_code == 200
    assert art_edit.json()["kind"] == "artifact"
    assert art_edit.json()["origin_run_id"] is None


async def test_project_file_direct_edit_versions_freshness_and_markdown_search(project):
    t = project
    # Upload sources/spec.markdown and derive results/summary.md from it.
    md_upload = await t.client.post(
        f"{t.session}/files", files={"file": ("spec.markdown", b"# AlphaSpec\nuniquealpha\n")}
    )
    assert md_upload.status_code == 201
    source_saved = await t.client.post(
        t.files, json=request(md_upload.json(), path="sources/spec.markdown")
    )
    assert source_saved.status_code == 201
    source_v1 = source_saved.json()

    # Create a dependent result referencing source_v1.
    async with t.db.begin() as conn:
        conn.add(
            ProjectFile(
                project_id=UUID(t.p),
                path="results/summary.md",
                object=stored_object(b"summary"),
                source_kind="artifact",
                dependency_ids=[source_v1["id"]],
                revision=source_v1["revision"] + 1,
            )
        )
        await conn.execute(
            update(Project)
            .where(Project.id == UUID(t.p))
            .values(revision=source_v1["revision"] + 1)
        )

    # Save a direct edit version (no session required, source_session_id=None, source_kind="edit").
    edit_bytes = b"# AlphaSpec\nupdatedunique\n"
    edit_resp = await t.client.post(
        f"{t.files}/{source_v1['id']}/versions",
        files={"file": ("spec.markdown", edit_bytes)},
    )
    assert edit_resp.status_code == 201
    source_v2 = edit_resp.json()
    assert source_v2["source_session_id"] is None
    assert source_v2["source_kind"] == "edit"
    assert source_v2["freshness"] == "source"
    assert source_v2["revision"] > source_v1["revision"]

    # A client that lost the reply sends the same edit again, and gets the same version.
    replay = await t.client.post(
        f"{t.files}/{source_v1['id']}/versions",
        files={"file": ("spec.markdown", edit_bytes)},
    )
    assert replay.status_code == 201
    assert replay.json()["id"] == source_v2["id"]

    # Editing the superseded source_v1 returns 412 Precondition Failed.
    stale_head = await t.client.post(
        f"{t.files}/{source_v1['id']}/versions",
        files={"file": ("spec.markdown", b"stale")},
    )
    assert stale_head.status_code == 412

    # Downstream results/summary.md is now stale.
    listed = (await t.client.get(t.files)).json()["files"]
    summary = next(row for row in listed if row["path"] == "results/summary.md")
    assert summary["freshness"] == "stale"

    # .markdown edits are indexed in project search.
    hits = (await t.client.get(f"/api/projects/{t.p}/search", params={"q": "updatedunique"})).json()
    assert any(hit["title"] == "sources/spec.markdown" for hit in hits)


async def test_project_file_edits_keep_the_first_of_two_writers(project):
    t = project
    c = t.client
    source = (await c.post(t.files, json=request(t.file, "sources/spec.md"))).json()

    def edit(file_id, content, project_id=None):
        return c.post(
            f"/api/projects/{project_id or t.p}/files/{file_id}/versions",
            files={"file": ("spec.md", content)},
        )

    assert (await edit(uuid4(), b"x")).status_code == 404
    assert (await edit(source["id"], b"x", t.q)).status_code == 404

    # An edit of a result no longer says which files it came from.
    await _finish_artifact(t, "artifacts/doc.csv", b"r1")
    result = (await _heads(t))[result_path(t.a, "artifacts/doc.csv")]
    edited = (await edit(result["id"], b"r1-edited")).json()
    assert (edited["source_kind"], edited["source_file_id"]) == ("edit", result["id"])
    assert edited["dependency_ids"] is None and edited["freshness"] == "unknown"

    # Another edit lands while this one uploads.
    put = t.storage.put
    uploads: list[Path] = []

    async def lose_the_race(key, path, **expected):
        uploads.append(path)
        t.storage.put = put
        assert (await edit(source["id"], b"# winner")).status_code == 201
        await put(key, path, **expected)

    t.storage.put = lose_the_race
    assert (await edit(source["id"], b"# loser")).status_code == 412
    assert len(uploads) == 1 and not uploads[0].exists()
    head = (await _heads(t))["sources/spec.md"]
    assert (await c.get(f"{t.files}/{head['id']}")).content == b"# winner"
    await sweep(t)
    assert b"# loser" not in t.storage.objects.values()

    async def fail(*_args, **_kwargs):
        raise StorageError("down")

    t.storage.put = fail
    assert (await edit(head["id"], b"# lost")).status_code == 503
    t.storage.put = put
    assert (await _heads(t))["sources/spec.md"]["id"] == head["id"]

    revision = (await c.get(f"/api/projects/{t.p}")).json()["revision"]
    archived = await c.patch(
        f"/api/projects/{t.p}", json={"expected_revision": revision, "archive": True}
    )
    assert archived.status_code == 200
    assert (await edit(head["id"], b"# blocked")).status_code == 409


async def test_session_file_edit_edge_cases(project):
    t = project
    c = t.client
    uploaded = await c.post(f"{t.session}/files", files={"file": ("notes.md", b"# v1\n")})
    assert uploaded.status_code == 201
    notes = uploaded.json()

    # Path traversal, disallowed root, and invalid expected_sha256 are rejected.
    assert (
        await c.put(
            f"{t.session}/files/files/%2e%2e/secret.txt",
            data={"expected_sha256": notes["sha256"]},
            files={"file": ("secret.txt", b"x")},
        )
    ).status_code == 400
    assert (
        await c.put(
            f"{t.session}/files/other/notes.md",
            data={"expected_sha256": notes["sha256"]},
            files={"file": ("notes.md", b"x")},
        )
    ).status_code == 400
    assert (
        await c.put(
            f"{t.session}/files/files/notes.md",
            data={"expected_sha256": "not-a-hex-digest"},
            files={"file": ("notes.md", b"x")},
        )
    ).status_code == 422

    # Running turn blocks session file edit with 409.
    root = await db.start_run(t.db, t.a, "running turn", user_id="fleet:workspace")
    try:
        assert (
            await c.put(
                f"{t.session}/files/files/notes.md",
                data={"expected_sha256": notes["sha256"]},
                files={"file": ("notes.md", b"# blocked\n")},
            )
        ).status_code == 409
    finally:
        await db.finish_run(t.db, root.id, status="cancelled")

    # Another edit lands while this one uploads.
    put = t.storage.put

    def edit(content):
        return c.put(
            f"{t.session}/files/files/notes.md",
            data={"expected_sha256": notes["sha256"]},
            files={"file": ("notes.md", content)},
        )

    async def lose_the_race(*args, **expected):
        t.storage.put = put
        assert (await edit(b"# winner\n")).status_code == 200
        await put(*args, **expected)

    t.storage.put = lose_the_race
    assert (await edit(b"# loser\n")).status_code == 409
    assert (await c.get(f"{t.session}/files/files/notes.md")).content == b"# winner\n"


async def test_a_turn_that_starts_during_an_upload_wins(project):
    t = project
    put = t.storage.put
    started = []

    async def start_a_turn(*args, **expected):
        started.append(
            await db.start_run(t.db, t.a, "during the upload", user_id="fleet:workspace")
        )
        await put(*args, **expected)

    t.storage.put = start_a_turn
    response = await t.client.post(t.session + "/files", files={"file": ("rows.csv", b"new")})
    assert response.status_code == 409
    await db.finish_run(t.db, started[0].id, status="cancelled")
    assert (await t.client.get(t.session + "/files")).json() == [t.file]


async def test_failed_and_cancelled_writes_leave_nothing_behind(project):
    t = project
    put, objects = t.storage.put, dict(t.storage.objects)
    writing = asyncio.Event()

    async def fail(*args, **kwargs):
        await put(*args, **kwargs)
        raise StorageError("down")

    async def hang(*args, **kwargs):
        await put(*args, **kwargs)
        writing.set()
        await asyncio.Event().wait()

    def upload():
        return t.client.post(f"{t.session}/files", files={"file": ("rows.csv", b"new")})

    def edit():
        return t.client.put(
            f"{t.session}/files/files/rows.csv",
            data={"expected_sha256": t.file["sha256"]},
            files={"file": ("rows.csv", b"new")},
        )

    for write in (upload, edit):
        t.storage.put = fail
        assert (await write()).status_code == 503
        t.storage.put = hang
        writing.clear()
        stuck = asyncio.create_task(write())
        await asyncio.wait_for(writing.wait(), 5)
        stuck.cancel()
        with pytest.raises(asyncio.CancelledError):
            await stuck
    assert (await t.client.get(t.session + "/files")).json() == [t.file]
    assert len(t.storage.objects) == len(objects) + 4
    await sweep(t)
    assert t.storage.objects == objects
    t.storage.put = put
    assert (await edit()).status_code == 200
    assert (await upload()).status_code == 201


async def test_edit_routes_multipart_body_limits(project):
    t = project
    c = t.client
    exact_limit = projects.MAX_EDIT_BYTES
    exact_bytes = b"a" * exact_limit
    over_bytes = exact_bytes + b"!"

    uploaded = await c.post(f"{t.session}/files", files={"file": ("big.bin", b"seed")})
    assert uploaded.status_code == 201
    seed_file = uploaded.json()
    project_file = (await c.post(t.files, json=request(seed_file, path="sources/big.bin"))).json()

    # Exact 20 MiB multipart uploads succeed on both routes (proving > 1 MiB override and headroom).
    session_ok = await c.put(
        f"{t.session}/files/files/big.bin",
        data={"expected_sha256": seed_file["sha256"]},
        files={"file": ("big.bin", exact_bytes)},
    )
    assert session_ok.status_code == 200
    assert session_ok.json()["size_bytes"] == exact_limit

    project_ok = await c.post(
        f"{t.files}/{project_file['id']}/versions",
        files={"file": ("big.bin", exact_bytes)},
    )
    assert project_ok.status_code == 201
    assert project_ok.json()["size_bytes"] == exact_limit

    # 20 MiB + 1 byte returns 413 JSON from the payload check on both routes.
    session_over = await c.put(
        f"{t.session}/files/files/big.bin",
        data={"expected_sha256": session_ok.json()["sha256"]},
        files={"file": ("big.bin", over_bytes)},
    )
    assert session_over.status_code == 413
    assert session_over.json()["detail"] == "File exceeds 20 MiB"

    project_over = await c.post(
        f"{t.files}/{project_ok.json()['id']}/versions",
        files={"file": ("big.bin", over_bytes)},
    )
    assert project_over.status_code == 413
    assert project_over.json()["detail"] == "File exceeds 20 MiB"
