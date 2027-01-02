"""Project membership, sharing, file versions and retention on disposable Postgres."""

from __future__ import annotations

import asyncio
import hashlib
from contextlib import AsyncExitStack
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import BackgroundTasks
from sqlalchemy import delete, event, func, select, update
from support.sandbox import MemorySandbox
from support.workspace import (
    OfflineStorage,
    call,
    stage,
    stored_object,
)

from fleet_rlm.api import chat
from fleet_rlm.db import knowledge, models, projects, sessions
from fleet_rlm.db.models import Project, ProjectFile
from fleet_rlm.memory import module as memory
from fleet_rlm.memory import service as turn_memories
from fleet_rlm.sandbox.files import result_path
from fleet_rlm.skills.registry import SkillRegistry, bundled_skills_dir
from fleet_rlm.storage import StorageError
from fleet_rlm.turn import cleanup as session_cleanup
from fleet_rlm.turn import history
from fleet_rlm.turn import project_tools as project_files
from fleet_rlm.turn import runner as turn
from fleet_rlm.turn import state as turn_state
from fleet_rlm.turn import workspace as turn_workspace
from fleet_rlm.turn.callbacks import RunActivity
from fleet_rlm.turn.cleanup import sweep_objects


def request(file, path="sources/rows.csv", base=None):
    return {
        "path": path,
        "expected_file_id": base,
        "source": {
            "kind": "file",
            "session_id": file["session_id"],
            "file_id": file["id"],
            "sha256": file["sha256"],
        },
    }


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
            await conn.execute(delete(models.Session).where(models.Session.project_id.in_(keys)))
            await conn.execute(delete(ProjectFile).where(ProjectFile.project_id.in_(keys)))
            await conn.execute(delete(Project).where(Project.id.in_(keys)))


async def test_membership_and_archive_race(project):
    t = project
    c = t.client
    url = f"/api/projects/{t.p}"
    other = await sessions.create_session(t.db, project_id=UUID(t.q))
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
    foreign = await sessions.create_session(t.db, project_id=UUID(t.q))
    upload = await c.post(f"/api/sessions/{foreign.id}/files", files={"file": ("q.csv", b"1")})
    saved = await c.post(f"/api/projects/{t.q}/files", json=request(upload.json()))
    across = {**message, "selected_project_file_ids": [saved.json()["id"]]}
    assert (await c.post(t.session + "/chat", json=across)).status_code == 404
    peer = await sessions.create_session(t.db, project_id=UUID(t.p))
    roots = await asyncio.gather(
        *(sessions.start_run(t.db, sid, "parallel") for sid in (t.a, peer.id))
    )
    assert (await c.patch(url, json={"expected_revision": 0, "archive": True})).status_code == 409
    await asyncio.gather(*(sessions.finish_run(t.db, r.id, status="cancelled") for r in roots))
    rename = await c.patch(url, json={"expected_revision": 0, "name": "Renamed"})
    assert rename.json()["revision"] == 1
    assert (await c.patch(url, json={"expected_revision": 0, "archive": True})).status_code == 409
    payload = {"expected_revision": 1, "archive": True}
    root, archive = await asyncio.gather(
        sessions.start_run(t.db, t.a, "compute"),
        c.patch(url, json=payload),
        return_exceptions=True,
    )
    if isinstance(root, models.Run):
        assert archive.status_code == 409
        await sessions.finish_run(t.db, root.id, status="cancelled")
        archive = await c.patch(url, json=payload)
    else:
        assert isinstance(root, projects.ProjectError)
    assert archive.status_code == 200
    assert (await c.post("/api/sessions", json={"project_id": t.p})).status_code == 409
    assert (await c.post(t.session + "/files", files={"file": ("b.csv", b"x")})).status_code == 409
    assert (await c.post(t.files, json=request(t.file))).status_code == 409
    with pytest.raises(projects.ProjectError, match="archived"):
        await sessions.start_run(t.db, t.a, "blocked")


async def sweep(t):
    """Delete unused objects as if every object were old."""
    async with t.db.begin() as conn:
        await conn.execute(
            update(models.StoredObject).values(created_at=func.now() - timedelta(hours=2))
        )
    await sweep_objects(t.runtime)


async def test_saved_files_share_one_object_and_outlive_their_thread(project):
    t = project
    c = t.client
    stored = dict(t.storage.objects)
    payload = request(t.file)
    source = (await c.post(t.files, json=payload)).json()
    assert t.storage.objects == stored  # Saving to a project copies nothing.
    root = await sessions.start_run(t.db, t.a, "sum")
    digest = hashlib.sha256(b"30").hexdigest()
    note = {
        "path": "notes/answer.txt",
        "expected_file_id": None,
        "source": {
            "kind": "answer",
            "session_id": str(t.a),
            "run_id": str(root.id),
            "sha256": digest,
        },
    }
    assert (await c.post(t.files, json=note)).status_code == 409
    total = await stage(t.db, "artifacts/total.txt", b"30", storage=t.storage)
    assert await sessions.finish_run(t.db, root.id, status="completed", answer="30", files=[total])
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

    deletion = await c.delete(t.session)
    assert deletion.status_code == 204
    await sweep(t)
    assert len(t.storage.objects) == 3
    for file_id, content in saved.items():
        assert (await c.get(f"{t.files}/{file_id}")).content == content
        assert (await c.get(f"/api/projects/{t.q}/files/{file_id}")).status_code == 404
    assert (await c.post(t.files, json=payload)).status_code == 404
    for key in t.storage.objects:
        t.storage.objects[key] = b"99"
    assert (await c.get(f"{t.files}/{file_id}")).status_code == 503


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
        file = await conn.get(models.File, UUID(t.file["id"]))
        file.path = sessions.inline_document_path(uuid4())
    assert (await c.post(t.files, json=request(replaced.json()))).status_code == 422
    assert (await c.get(t.files)).json() == {"revision": 0, "files": []}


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
    root = await sessions.start_run(t.db, t.a, "sum the source")
    digest = hashlib.sha256(b"30").hexdigest()
    staged = [await stage(t.db, "artifacts/total.txt", b"30", storage=t.storage)]
    async with t.db.begin() as conn:
        await conn.execute(
            update(models.Run)
            .where(models.Run.id == root.id)
            .values(project_inputs=[{"id": source["id"], "path": source["path"], "revision": 1}])
        )
    assert await sessions.finish_run(t.db, root.id, status="completed", answer="30", files=staged)
    unknown = [await stage(t.db, "artifacts/legacy.txt", b"30", storage=t.storage)]
    await call(t.db, sessions.publish_files, t.a, unknown)
    listed = {row["path"]: row for row in (await c.get(t.session + "/files")).json()}
    total = (
        await c.post(t.files, json=request(listed["artifacts/total.txt"], "results/total.txt"))
    ).json()
    assert total["dependency_ids"] == [source["id"]] and total["freshness"] == "current"
    note = {
        "path": "notes/total.txt",
        "expected_file_id": None,
        "source": {
            "kind": "answer",
            "session_id": str(t.a),
            "run_id": str(root.id),
            "sha256": digest,
        },
    }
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


async def test_latest_turn_status_in_list_and_detail(project):
    t = project
    other = (await t.client.post("/api/sessions", json={"project_id": t.p})).json()["id"]

    async def check(expected):
        listing = await t.client.get("/api/sessions", params={"project_id": t.p})
        assert {item["id"]: item["last_run_status"] for item in listing.json()} == {
            str(t.a): expected,
            other: None,
        }
        assert (await t.client.get(t.session)).json()["last_run_status"] == expected

    await check(None)
    first = await sessions.start_run(t.db, t.a, "first")
    await check("running")
    await sessions.finish_run(t.db, first.id, status="completed")
    await check("completed")
    second = await sessions.start_run(t.db, t.a, "second")
    await check("running")
    await sessions.finish_run(t.db, second.id, status="failed", error="boom")
    await check("failed")


async def test_pinned_file_integrity_and_lineage(project):
    t = project
    v1 = (await t.client.post(t.files, json=request(t.file))).json()
    peer = await sessions.create_session(t.db, project_id=UUID(t.p))
    root = await sessions.start_run(t.db, peer.id, "read the rows")
    changed = await t.client.post(t.session + "/files", files={"file": ("rows.csv", b"10,25")})
    v2 = (await t.client.post(t.files, json=request(changed.json(), base=v1["id"]))).json()
    assert root.project_revision == 1 and v2["revision"] == 2
    sandbox, view = _view(t, root, session_id=peer.id)
    async with AsyncExitStack() as stack:
        files = view(stack, RunActivity())
        tools = {tool.name: tool.func for tool in files.tools()}
        listed = await tools["list_project_files"]()
        assert [row["file_id"] for row in listed["items"]] == [v1["id"]]
        assert not files.inputs()
        with pytest.raises(ValueError, match="list_project_files"):
            await tools["open_project_file"](v2["id"])
        opened = await tools["open_project_file"](v1["id"])
        assert sandbox.files[opened["path"]] == b"10,20"
        assert await tools["open_project_file"](v1["id"]) == opened
        sandbox.files[opened["path"]] = b"changed"
        with pytest.raises(turn_workspace.SandboxStartupError, match="integrity"):
            await files.open(UUID(v1["id"]))
        assert files.activity.rows()[-1]["status"] == "failed"
        inputs = files.inputs()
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
    assert await sessions.finish_run(
        t.db, root.id, status="completed", answer="30", project_inputs=inputs
    )
    async with t.db() as conn:
        assert (await conn.get(models.Run, root.id)).project_inputs == inputs


async def test_project_policy_gates_skills(project):
    t = project
    c = t.client
    t.runtime.skills = SkillRegistry.load(bundled_skills_dir())
    url = f"/api/projects/{t.p}/policy"
    fresh = (await c.get(f"/api/projects/{t.p}")).json()
    assert [fresh[k] for k in ("instructions", "skill_allowlist", "default_pins")] == ["", None, []]
    policy = {
        "expected_version": 0,
        "instructions": "Answer in euros.",
        "skill_allowlist": ["xlsx", "report-writing"],
        "default_pins": ["report-writing"],
    }

    saved = (await c.put(url, json=policy)).json()
    assert saved["skill_allowlist"] == ["xlsx", "report-writing"] and saved["policy_version"] == 1
    assert (await c.put(url, json=policy)).status_code == 409

    message = {"messages": [{"role": "user", "parts": [{"type": "text", "text": "Sum it"}]}]}
    refused = await c.post(t.session + "/chat", json={**message, "pinned_skills": ["pdf"]})
    assert refused.status_code == 422 and "does not allow" in refused.text
    async with t.db() as conn:
        runs = select(func.count()).where(models.Run.session_id == t.a)
        assert await conn.scalar(runs) == 0
    seen = []
    root = await sessions.start_run(t.db, t.a, "Sum it", seen.append)
    await sessions.finish_run(t.db, root.id, status="cancelled")
    frozen = {"version": 1, **{k: saved[k] for k in policy if k != "expected_version"}}
    assert seen == [root.project_policy] == [frozen]


async def test_project_reads_are_bounded(project, monkeypatch):
    t = project
    c = t.client
    saved = []
    for name in ("sources/a.csv", "sources/b.csv", "notes/c.txt"):
        saved.append((await c.post(t.files, json=request(t.file, name))).json())
    root = await sessions.start_run(t.db, t.a, "bounded")
    _, view = _view(t, root)
    monkeypatch.setattr(project_files, "PROJECT_PAGE_SIZE", 2)
    async with AsyncExitStack() as stack:
        files = view(stack)
        listing = next(tool.func for tool in files.tools() if tool.name == "list_project_files")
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
    await sessions.finish_run(t.db, root.id, status="cancelled")


async def test_project_memory_stays_in_its_project(project, monkeypatch, settings):
    t = project
    pid = UUID(t.p)
    qid = UUID(t.q)
    marker = f"projectfact{uuid4().hex}"
    global_fact = models.Memory(kind="fact", scope="global", content=marker, approved=True)
    async with t.db.begin() as conn:
        conn.add(global_fact)
    local = await call(
        t.db,
        knowledge.save_or_update_memory,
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
    )
    try:
        assert [
            m.id
            for m in await call(
                t.db, knowledge.search_memories, marker, project_id=pid, include_global=False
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
                t.db, knowledge.search_memories, marker, project_id=qid, include_global=True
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
            assert (await conn.get(models.Memory, global_fact.id)).content == marker
        kept = await call(t.db, knowledge.search_memories, "kept", project_id=pid)
        assert [(m.content, m.scope, m.origin_session_id) for m in kept] == [
            ("kept", "project", t.a)
        ]
    finally:
        async with t.db.begin() as conn:
            await conn.execute(delete(models.Memory).where(models.Memory.id == global_fact.id))


async def test_project_procedures_are_shared_by_review(project):
    t = project
    c = t.client
    peer = await sessions.create_session(t.db, project_id=UUID(t.p))
    outsider = await sessions.create_session(t.db, project_id=UUID(t.q))
    query = f"Reconcile currency columns {uuid4().hex}"
    procedures = {}
    for sid in (t.a, outsider.id):
        run = await sessions.start_run(t.db, sid, query)
        await sessions.finish_run(t.db, run.id, status="completed", answer="ok")
        procedures[sid] = await call(
            t.db,
            knowledge.save_turn_memory,
            sid,
            run.id,
            content=f"{query} first.",
            skill_name=None,
        )
    source, other_project = procedures[t.a], procedures[outsider.id]
    listed = (await c.get("/api/memories", params={"memory_id": str(source.id)})).json()
    assert listed[0]["project_id"] == t.p
    share = {"approved": True, "scope": "project"}
    assert await call(t.db, knowledge.recall_procedures, peer.id, query, [], UUID(t.p)) == []
    shared = (await c.patch(f"/api/memories/{source.id}", json=share)).json()
    assert shared["scope"] == "project" and shared["approved"]
    recalled = await call(t.db, knowledge.recall_procedures, peer.id, query, [], UUID(t.p))
    assert [m.id for m in recalled] == [source.id]
    assert await call(t.db, knowledge.recall_procedures, outsider.id, query, [], UUID(t.q)) == []
    revoked = (await c.patch(f"/api/memories/{source.id}", json={"approved": False})).json()
    assert revoked["scope"] == "project" and not revoked["approved"]
    assert await call(t.db, knowledge.recall_procedures, peer.id, query, [], UUID(t.p)) == []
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
        await conn.execute(delete(models.Session).where(models.Session.id == outsider.id))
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
            await conn.execute(delete(models.Memory).where(models.Memory.id == other_project.id))


async def test_sibling_context_and_retention(project):
    t = project
    pid = UUID(t.p)
    peer = await sessions.create_session(t.db, project_id=pid)
    run = await sessions.start_run(t.db, t.a, "What is the total?")
    await sessions.finish_run(t.db, run.id, status="completed", answer="Neptune total 30")
    fact = await call(
        t.db,
        knowledge.save_or_update_memory,
        session_id=t.a,
        project_id=pid,
        content="Neptune sales",
        approved=True,
    )
    procedure = await call(
        t.db,
        knowledge.save_turn_memory,
        t.a,
        run.id,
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
            await conn.execute(delete(models.Session).where(models.Session.id == t.a))
        with pytest.raises(ValueError, match="Exchange unavailable"):
            await excerpt(str(run.id))
        assert activity.rows()[-1]["status"] == "failed"
    with pytest.raises(ValueError, match="Exchange unavailable"):
        await call(t.db, projects.exchange_excerpt, pid, peer.id, run.id, 0)
    assert not await call(t.db, knowledge.search_memories, "Neptune", project_id=UUID(t.q))
    retained = await call(t.db, knowledge.search_memories, "Neptune", project_id=pid)
    assert [m.id for m in retained] == [fact.id]
    with activity.step("memory") as (row_id, _):
        turn_memories.record_memory_evidence(activity, row_id, retained, [], retained)
    source = activity.rows()[-1]["evidence"]["outputs"]["Supplied sources"][0]
    assert source["scope"] == "project" and source["memory_id"] == str(fact.id)
    assert [
        m.id for m in await call(t.db, knowledge.recall_procedures, peer.id, "Neptune", [], pid)
    ] == [procedure.id]
    url = f"/api/memories/{procedure.id}"
    revoked = (await t.client.patch(url, json={"approved": False})).json()
    assert not revoked["approved"] and revoked["scope"] == "project"
    assert not await call(t.db, knowledge.recall_procedures, peer.id, "Neptune", [], pid)
    assert not await call(t.db, projects.search_context, pid, 1, peer.id, "sum")
    denied = await t.client.patch(url, json={"approved": True, "scope": "session"})
    assert denied.status_code == 422
    restored = await t.client.patch(url, json={"approved": True, "scope": "project"})
    assert restored.json()["origin_run_id"] is None and restored.json()["kind"] == "procedure"
    assert [
        m.id for m in await call(t.db, knowledge.recall_procedures, peer.id, "Neptune", [], pid)
    ] == [procedure.id]
    assert not await call(t.db, projects.search_context, UUID(t.q), 1, peer.id, "sum")
    records = (await t.client.get(f"/api/memories?project_id={pid}")).json()
    assert {r["kind"] for r in records} == {"fact", "procedure"}
    assert all(r["origin_session_id"] is None and r["project_id"] == t.p for r in records)


async def test_chosen_threads_belong_to_the_project(project, monkeypatch):
    t = project
    peer = await sessions.create_session(t.db, project_id=UUID(t.p))
    foreign = await sessions.create_session(t.db, project_id=UUID(t.q))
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


async def test_project_skill_survives_source_thread(project):
    t = project
    name = "cedar-check"
    content = (
        b"---\nname: cedar-check\ndescription: Check Cedar totals\n---\nUse the latest source.\n"
    )
    await call(t.db, knowledge.install_skill, name, content, UUID(t.p))
    await call(t.db, knowledge.install_skill, name, content, UUID(t.p))
    with pytest.raises(models.SkillConflictError):
        await call(t.db, knowledge.install_skill, name, content + b"Other.\n", UUID(t.p))
    async with t.db.begin() as conn:
        await conn.execute(delete(models.Session).where(models.Session.id == t.a))
    path = f"/api/projects/{t.p}/skills"
    assert (await t.client.get(path)).json() == [name]
    for suffix, status in (("", 404), (f"?project_id={t.q}", 404), (f"?project_id={t.p}", 200)):
        assert (await t.client.get("/api/skills/" + name + suffix)).status_code == status
    deleted = await t.client.delete(path + "/" + name)
    assert deleted.status_code == 204
    assert (await t.client.get(path)).json() == []


async def test_project_memory_locks_the_project_before_its_thread(project):
    """Saving a file locks the project, then the thread. Memories must use the same order."""
    t = project
    pid = UUID(t.p)
    async with t.db.begin() as saving:
        await saving.get(Project, pid, with_for_update=True)
        remembering = asyncio.create_task(
            call(
                t.db,
                knowledge.save_or_update_memory,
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
                select(models.Session.id)
                .where(models.Session.id == t.a)
                .with_for_update(nowait=True)
            )
    memory = await asyncio.wait_for(remembering, 5)
    assert memory.project_id == pid


async def _finish_artifact(t, path, content, *, session_id=None, share=True, inputs=None):
    """End a turn with one file, shared with the project as a turn shares its results."""
    sid = session_id or t.a
    root = await sessions.start_run(t.db, sid, "generate")
    assert await sessions.finish_run(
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
    root = await sessions.start_run(t.db, t.a, "total")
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

    peer = await sessions.create_session(t.db, project_id=UUID(t.p))
    async with t.db() as connection:
        page = await history.runs(connection, UUID(t.p), peer.id, t.a, "", ())
        record = page["items"][0]
        assert record["run_id"] == str(root.id)
        assert {(f["path"], f["role"]) for f in record["files"]} == {
            ("files/rows.csv", "input"),
            ("artifacts/total.csv", "artifact"),
            ("artifacts/draft.csv", "artifact"),
        }
        original_id = UUID(record["files"][0]["file_id"])
        original = await history.original(connection, UUID(t.p), peer.id, root.id, original_id)
        assert original.sha256 == record["files"][0]["sha256"]
        with pytest.raises(ValueError, match="unavailable"):
            await history.original(connection, UUID(t.q), peer.id, root.id, original_id)


async def test_history_shows_only_completed_turns_of_other_threads(project):
    t = project
    pid = UUID(t.p)
    peer, leaving = [await sessions.create_session(t.db, project_id=pid) for _ in range(2)]
    foreign = await sessions.create_session(t.db, project_id=UUID(t.q))
    done = {}
    for sid in (peer.id, leaving.id, foreign.id, t.a):
        run = await sessions.start_run(t.db, sid, "done")
        await sessions.finish_run(t.db, run.id, status="completed", answer="done")
        done[sid] = run.id
    stopped = await sessions.start_run(t.db, peer.id, "stopped")
    await sessions.finish_run(t.db, stopped.id, status="cancelled")
    running = await sessions.start_run(t.db, peer.id, "running")
    async with t.db.begin() as conn:
        await conn.execute(
            update(models.Session).where(models.Session.id == leaving.id).values(deleting=True)
        )
        await conn.execute(
            update(models.Session).where(models.Session.id == peer.id).values(title="key hunter2")
        )

    async with t.db() as conn:
        listed = (await history.threads(conn, pid, t.a, "", ("hunter2",)))["items"]
        assert [(row["thread_id"], row["turns"]) for row in listed] == [(str(peer.id), 1)]
        assert listed[0]["title"] == "key [REDACTED]"
        page = await history.runs(conn, pid, t.a, peer.id, "", ())
        assert [row["run_id"] for row in page["items"]] == [str(done[peer.id])]
        for thread in (foreign.id, leaving.id, t.a):
            with pytest.raises(ValueError, match="No visible"):
                await history.runs(conn, pid, t.a, thread, "", ())
    await sessions.finish_run(t.db, running.id, status="cancelled")


async def test_history_batches_file_references_without_changing_pagination(project):
    t = project
    pid = UUID(t.p)
    peer = await sessions.create_session(t.db, project_id=pid)
    runs = []
    workspace_paths = []
    for index in range(5):
        run = await sessions.start_run(t.db, peer.id, "private-marker")
        paths = [f"artifacts/{index}-z.txt", f"artifacts/{index}-a.txt"] if index else []
        files = [await stage(t.db, path, b"source", storage=t.storage) for path in paths]
        assert await sessions.finish_run(
            t.db, run.id, status="completed", answer="source", files=files
        )
        workspace_paths.extend(paths)
        runs.append((run.id, sorted(workspace_paths)))

    statements = []

    def capture(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    async with t.db() as conn:
        connection = (await conn.connection()).sync_connection
        event.listen(connection, "before_cursor_execute", capture)
        try:
            page = await history.runs(conn, pid, t.a, peer.id, "", ("private-marker",))
        finally:
            event.remove(connection, "before_cursor_execute", capture)
        assert len(statements) == 3
        assert page["next_cursor"] == str(runs[3][0])
        assert [row["run_id"] for row in page["items"]] == [str(run) for run, _ in runs[:4]]
        for row, (run_id, paths) in zip(page["items"], runs[:4], strict=True):
            assert row["user"] == "[REDACTED]"
            assert [file["path"] for file in row["files"]] == paths
            for file in row["files"]:
                original = await history.original(conn, pid, t.a, run_id, UUID(file["file_id"]))
                assert original.path == file["path"] and original.sha256 == file["sha256"]
        last = await history.runs(conn, pid, t.a, peer.id, page["next_cursor"], ())
        assert [row["run_id"] for row in last["items"]] == [str(runs[-1][0])]
        assert last["next_cursor"] == ""


async def test_originals_survive_replacement_until_their_thread_is_deleted(project):
    t = project
    pid = UUID(t.p)
    await _finish_artifact(t, "artifacts/total.txt", b"30", share=False)
    await _finish_artifact(t, "artifacts/total.txt", b"31", share=False)
    peer = await sessions.create_session(t.db, project_id=pid)
    await sweep(t)

    async with t.db() as conn:
        first = (await history.runs(conn, pid, peer.id, t.a, "", ()))["items"][0]
        ref = next(f for f in first["files"] if f["path"] == "artifacts/total.txt")
        kept = await history.original(
            conn, pid, peer.id, UUID(first["run_id"]), UUID(ref["file_id"])
        )
        assert t.storage.objects[kept.object.key] == b"30"

    deleted = await t.client.delete(t.session)
    assert deleted.status_code == 204
    await sweep(t)
    assert not t.storage.objects


async def test_search_reaches_the_end_of_a_very_long_turn(project):
    t = project
    pid = UUID(t.p)
    peer = await sessions.create_session(t.db, project_id=pid)
    run = await sessions.start_run(t.db, t.a, "long")
    # This many distinct words exceed Postgres' 1 MiB limit for one text search vector.
    answer = " ".join(f"w{number}" for number in range(200_000)) + " zanzibar"
    assert await sessions.finish_run(t.db, run.id, status="completed", answer=answer)

    found = await call(t.db, projects.search_context, pid, 0, peer.id, "zanzibar")
    assert [(row["kind"], row["id"]) for row in found] == [("exchange", str(run.id))]
    assert "zanzibar" in found[0]["snippet"]
    everything = await call(t.db, projects.search_context, pid, 0, peer.id, "")
    assert [row["id"] for row in everything] == [str(run.id)]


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
            select(models.File).where(
                models.File.session_id == t.a, models.File.path == "artifacts/report.md"
            )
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


async def test_a_turn_that_starts_during_an_upload_wins(project):
    t = project
    put = t.storage.put
    started = []

    async def start_a_turn(*args, **expected):
        started.append(await sessions.start_run(t.db, t.a, "during the upload"))
        await put(*args, **expected)

    t.storage.put = start_a_turn
    response = await t.client.post(t.session + "/files", files={"file": ("rows.csv", b"new")})
    assert response.status_code == 409
    await sessions.finish_run(t.db, started[0].id, status="cancelled")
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


async def test_two_project_sessions(postgres, workspace_api):
    client, runtime = workspace_api
    p1 = (await client.post("/api/projects", json={"name": "Smoke P1"})).json()
    p2 = (await client.post("/api/projects", json={"name": "Smoke P2"})).json()
    p1_id, p2_id = UUID(p1["id"]), UUID(p2["id"])
    a = await sessions.create_session(postgres, project_id=p1_id)
    b = await sessions.create_session(postgres, project_id=p2_id)
    marker = f"fleetcurrency{uuid4().hex}"
    shared_id: UUID | None = None
    try:
        response = await client.post(
            f"/api/sessions/{a.id}/files", files={"file": ("rows.csv", b"10,20")}
        )
        assert response.status_code == 201
        prompt = "private " * 3000
        root = await sessions.start_run(postgres, a.id, prompt)
        await turn_workspace.retain_inline_documents(
            runtime, SimpleNamespace(session_id=a.id, run_id=root.id, prompt=prompt)
        )
        assert await sessions.finish_run(
            postgres,
            root.id,
            status="completed",
            answer="30",
            files=[await stage(postgres, "artifacts/total.txt", b"30")],
        )
        assert {item.path for item in await call(postgres, sessions.list_session_files, a.id)} == {
            "files/rows.csv",
            "artifacts/total.txt",
            sessions.inline_document_path(root.id),
        }
        assert await sessions.get_saved_result(postgres, a.id, root.id) == "30"
        assert await sessions.get_session_prior_prompt(postgres, a.id, root.id) == prompt
        assert not await call(postgres, sessions.list_session_files, b.id)
        assert not await sessions.list_saved_results(postgres, b.id)
        assert not await sessions.get_session_prior_turns(
            postgres, b.id, max_turns=8, max_chars=16000
        )
        for read in [sessions.get_session_prior_prompt, sessions.get_saved_result]:
            with pytest.raises(ValueError, match="unavailable"):
                await read(postgres, b.id, root.id)
        local = await call(
            postgres,
            knowledge.save_or_update_memory,
            project_id=p1_id,
            session_id=a.id,
            content=marker + " private",
            approved=True,
        )
        shared = await call(
            postgres,
            knowledge.save_or_update_memory,
            project_id=p1_id,
            session_id=a.id,
            content=marker + " shared",
            approved=True,
        )
        shared_id = shared.id
        assert {
            m.id
            for m in await call(
                postgres, knowledge.search_memories, marker, project_id=p1_id, include_global=True
            )
        } == {local.id, shared.id}
        assert (
            await call(
                postgres, knowledge.search_memories, marker, project_id=p2_id, include_global=True
            )
            == []
        )
        promoted = await client.patch(
            f"/api/memories/{shared.id}",
            json={
                "approved": True,
                "scope": "global",
                "expected_content": shared.content,
                "expected_scope": "project",
            },
        )
        assert promoted.status_code == 200
        assert promoted.json()["scope"] == "global"
        assert [
            m.id
            for m in await call(
                postgres, knowledge.search_memories, marker, project_id=p2_id, include_global=True
            )
        ] == [shared.id]
        assert (
            await call(
                postgres, knowledge.search_memories, marker, project_id=p2_id, include_global=False
            )
            == []
        )
    finally:
        async with postgres.begin() as connection:
            if shared_id is not None:
                await connection.execute(delete(models.Memory).where(models.Memory.id == shared_id))
            await connection.execute(
                delete(models.Session).where(models.Session.id.in_([a.id, b.id]))
            )
            await connection.execute(
                delete(models.Project).where(models.Project.id.in_([p1_id, p2_id]))
            )


@pytest.fixture
async def files(postgres):
    """A thread, a way to store old objects, and the objects that are left."""
    storage = OfflineStorage(None)
    runtime = SimpleNamespace(sessionmaker=postgres, storage=storage)
    owner = Project(name="Cleanup fixture")
    async with postgres.begin() as connection:
        connection.add(owner)
        await connection.flush()
    session = await sessions.create_session(postgres, project_id=owner.id)
    created = []

    async def old_object(content=b"old"):
        staged = await stage(postgres, "files/rows.csv", content, storage=storage)
        created.append(staged.object.key)
        async with postgres.begin() as connection:
            await connection.execute(
                update(models.StoredObject)
                .where(models.StoredObject.key == staged.object.key)
                .values(created_at=func.now() - timedelta(hours=2))
            )
        return staged

    async def left():
        async with postgres() as connection:
            rows = await connection.scalars(
                select(models.StoredObject.key).where(models.StoredObject.key.in_(created))
            )
            keys = set(rows)
        assert keys == set(created) & set(storage.objects)
        return keys

    try:
        yield SimpleNamespace(
            runtime=runtime, storage=storage, session=session, old_object=old_object, left=left
        )
    finally:
        async with postgres.begin() as connection:
            await connection.execute(delete(models.Session).where(models.Session.id == session.id))
            await connection.execute(delete(Project).where(Project.id == owner.id))


async def test_a_sweep_deletes_old_objects_that_nothing_uses(postgres, files):
    in_thread, in_project = await files.old_object(), await files.old_object()
    unused = await files.old_object()
    fresh = await stage(postgres, "files/new.csv", b"new", storage=files.storage)
    await call(postgres, sessions.publish_files, files.session.id, [in_thread])
    project = Project(name="Sweep")
    async with postgres.begin() as connection:
        connection.add(project)
        await connection.flush()
        connection.add(
            ProjectFile(
                project_id=project.id,
                path="sources/rows.csv",
                object_key=in_project.object.key,
                source_kind="input",
                revision=1,
            )
        )
    try:
        await session_cleanup.sweep_objects(files.runtime)
        assert await files.left() == {in_thread.object.key, in_project.object.key}
        assert unused.object.key not in files.storage.objects
        # An upload that is still running has a record but no file yet.
        assert fresh.object.key in files.storage.objects
    finally:
        async with postgres.begin() as connection:
            await connection.execute(
                delete(ProjectFile).where(ProjectFile.project_id == project.id)
            )
            await connection.execute(delete(Project).where(Project.id == project.id))


async def test_a_failed_deletion_is_repeated_by_the_next_sweep(files, monkeypatch, caplog):
    unused = await files.old_object()

    async def fail(_keys):
        raise StorageError("down")

    with monkeypatch.context() as patch:
        patch.setattr(files.storage, "delete", fail, raising=False)
        await session_cleanup.sweep_objects(files.runtime)
    assert "Unused objects will be deleted later" in caplog.text
    assert await files.left() == {unused.object.key}
    await session_cleanup.sweep_objects(files.runtime)
    assert await files.left() == set()


async def test_a_sweep_leaves_an_object_that_a_file_is_starting_to_use(postgres, files):
    staged = await files.old_object()
    async with postgres.begin() as saving:
        await sessions.publish_files(saving, files.session.id, [staged])
        await session_cleanup.sweep_objects(files.runtime)
    assert await files.left() == {staged.object.key}
    async with postgres() as connection:
        [file] = await sessions.list_session_files(connection, files.session.id)
    assert file.object_key == staged.object.key


async def test_search_matches_words_that_sit_in_different_chunks(project):
    t = project
    pid = UUID(t.p)
    peer = await sessions.create_session(t.db, project_id=pid)
    # The words before "alpha" keep it out of the title, which every chunk carries.
    run = await sessions.start_run(t.db, t.a, "x " * 200 + "alpha beta " + "x " * 3500)
    assert await sessions.finish_run(
        t.db, run.id, status="completed", answer="x " * 40_000 + "omega"
    )

    async def hits(query):
        found = await call(t.db, projects.search_context, pid, 0, peer.id, query)
        return [row["id"] for row in found]

    for query in ("alpha omega", "alpha OR missing", '"alpha beta" omega', "omega - missing"):
        assert await hits(query) == [str(run.id)], query
    for query in ("alpha -omega", "alpha - omega", "alpha missing", '"beta alpha"'):
        assert await hits(query) == [], query
    assert await hits('omega -"alpha beta"') == []

    # "gamma" and "delta" stand at neighbouring positions of two different chunks.
    apart = await sessions.start_run(t.db, t.a, "y " * 10 + "gamma")
    assert await sessions.finish_run(
        t.db, apart.id, status="completed", answer="y " * 32_254 + "delta"
    )
    assert await hits('"gamma delta"') == []
    assert await hits('gamma delta -"gamma delta"') == [str(apart.id)]


async def test_opened_originals_are_counted_reused_and_recorded(project, monkeypatch):
    t = project
    pid = UUID(t.p)
    v1 = (await t.client.post(t.files, json=request(t.file))).json()
    read = [{"id": v1["id"], "path": v1["path"], "revision": 1}]
    await _finish_artifact(t, "artifacts/total.txt", b"30", share=False, inputs=read)
    changed = await t.client.post(t.session + "/files", files={"file": ("rows.csv", b"10,25")})
    await t.client.post(t.files, json=request(changed.json(), base=v1["id"]))
    peer = await sessions.create_session(t.db, project_id=pid)
    root = await sessions.start_run(t.db, peer.id, "compare")
    async with t.db() as conn:
        earlier = (await history.runs(conn, pid, peer.id, t.a, "", ()))["items"][0]
    own = {f["path"]: f["file_id"] for f in earlier["files"]}
    sandbox, view = _view(t, root, session_id=peer.id)

    async with AsyncExitStack() as stack:
        files = view(stack)
        tools = {tool.name: tool.func for tool in files.tools()}
        old = await tools["open_run_file"](earlier["run_id"], v1["id"])
        assert sandbox.files[old["path"]] == b"10,20"
        assert await tools["open_run_file"](earlier["run_id"], v1["id"]) == old
        versions = files.inputs()
        assert [(i["id"], i["historical"]) for i in versions] == [(v1["id"], True)]

        kept = await tools["open_run_file"](earlier["run_id"], own["artifacts/total.txt"])
        assert await tools["open_run_file"](earlier["run_id"], own["artifacts/total.txt"]) == kept
        assert len(sandbox.files) == 2
        mixed = files.inputs()
        record = {
            "run_id": earlier["run_id"],
            "file_id": own["artifacts/total.txt"],
            "path": "artifacts/total.txt",
            "sha256": kept["sha256"],
        }
        assert mixed == [*versions, record]

        monkeypatch.setattr(project_files, "PROJECT_OPENS_PER_TURN", 2)
        with pytest.raises(ValueError, match="already opened"):
            await files._original(earlier["run_id"], own["files/rows.csv"])

    assert await sessions.finish_run(
        t.db, root.id, status="completed", answer="compared", project_inputs=mixed
    )
    async with t.db() as conn:
        (seen,) = (await history.runs(conn, pid, t.a, peer.id, "", ()))["items"]
    assert seen["project_inputs"] == versions and seen["opened_files"] == [record]
    await _finish_artifact(t, "artifacts/from-version.txt", b"1", inputs=versions)
    await _finish_artifact(t, "artifacts/from-own.txt", b"2", inputs=mixed)
    heads = await _heads(t)
    assert heads[result_path(t.a, "artifacts/from-version.txt")]["freshness"] == "stale"
    assert heads[result_path(t.a, "artifacts/from-own.txt")]["freshness"] == "unknown"
