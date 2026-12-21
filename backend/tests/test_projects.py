"""HTTP publication with independent PostgreSQL transactions and offline objects."""

import asyncio
import hashlib
import os
from contextlib import AsyncExitStack
from datetime import timedelta
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import dspy
import pytest
from botocore.response import StreamingBody
from dspy.primitives.sandbox_guest import CALL_TOOL
from fastapi import BackgroundTasks, HTTPException
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import IntegrityError, OperationalError
from test_phase3_api import (
    postgres as postgres,
)
from test_phase3_api import (
    settings as settings,
)
from test_phase3_api import (
    workspace_api as workspace_api,
)

from fleet_rlm import agent, db, maintenance, memory
from fleet_rlm.activity import RunActivity
from fleet_rlm.db import projects
from fleet_rlm.db.models import Deliverable, Project, ProjectFile
from fleet_rlm.http import chat, turn, turn_common, turn_context, turn_workspace
from fleet_rlm.http import publication as routes
from fleet_rlm.skills import SkillRegistry, bundled_skills_dir
from fleet_rlm.storage import ObjectStorage


def request(file, path="sources/rows.csv", base=None):
    return dict(
        request_id=str(uuid4()),
        path=path,
        expected_file_id=base,
        source=dict(
            kind="file",
            session_id=file["session_id"],
            file_id=file["id"],
            sha256=file["sha256"],
            version=file["version"],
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

    async def copy(source, key, *, sha256, size):
        data = storage.objects[source]
        assert hashlib.sha256(data).hexdigest() == sha256 and len(data) == size
        storage.objects[key] = data
        return data[:65536]

    async def put(key, path):
        data = path.read_bytes()
        storage.objects[key] = data
        return hashlib.sha256(data).hexdigest(), len(data)

    storage.copy_verified = copy
    storage.put_object = put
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
    other = await db.create_session(t.db, project_id=UUID(t.q))
    assert other.project_id == UUID(t.q)
    assert (await c.get(f"/api/sessions?project_id={t.p}&limit=1")).json()[0]["id"] == str(t.a)
    assert (await c.get(f"/api/sessions?project_id={t.p}&standalone=true")).status_code == 422
    assert all(
        not row["project_id"] for row in (await c.get("/api/sessions?standalone=true")).json()
    )
    assert (await c.patch(t.session, json={"project_id": t.q})).status_code == 422
    with pytest.raises(IntegrityError):
        async with t.db.begin() as conn:
            await conn.execute(
                update(db.Session).where(db.Session.id == t.a).values(project_id=UUID(t.q))
            )
    message = {"messages": [{"role": "user", "parts": [{"type": "text", "text": "hello"}]}]}
    standalone = await db.create_session(t.db)
    try:
        chosen = {**message, "selected_project_file_ids": [str(uuid4())]}
        missing = await c.post(t.session + "/chat", json=chosen)
        assert missing.status_code == 404
        loose = await c.post(f"/api/sessions/{standalone.id}/chat", json=chosen)
        assert loose.status_code == 422
        many = {**message, "selected_project_file_ids": [str(uuid4()) for _ in range(17)]}
        assert (await c.post(t.session + "/chat", json=many)).status_code == 422
        foreign = await db.create_session(t.db, project_id=UUID(t.q))
        upload = await c.post(f"/api/sessions/{foreign.id}/files", files={"file": ("q.csv", b"1")})
        saved = await c.post(f"/api/projects/{t.q}/files", json=request(upload.json()))
        across = {**message, "selected_project_file_ids": [saved.json()["id"]]}
        assert (await c.post(t.session + "/chat", json=across)).status_code == 404
    finally:
        async with t.db.begin() as conn:
            await conn.execute(delete(db.Session).where(db.Session.id == standalone.id))
    peer = await db.create_session(t.db, project_id=UUID(t.p))
    roots = await asyncio.gather(
        *(db.acquire_root_run(t.db, sid, "parallel") for sid in (t.a, peer.id))
    )
    assert (await c.patch(url, json={"expected_revision": 0, "archive": True})).status_code == 409
    await asyncio.gather(*(db.finish_run(t.db, r.id, status="cancelled") for r in roots))
    rename = await c.patch(url, json={"expected_revision": 0, "name": "Renamed"})
    assert rename.json()["revision"] == 1
    assert (await c.patch(url, json={"expected_revision": 0, "archive": True})).status_code == 409
    payload = {"expected_revision": 1, "archive": True}
    root, archive = await asyncio.gather(
        db.acquire_root_run(t.db, t.a, "compute"),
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
        await db.acquire_root_run(t.db, t.a, "blocked")


async def test_publication_survives_deletion_and_lost_ack(project, monkeypatch):
    t = project
    c = t.client
    payload = request(t.file)
    publish = projects.publish

    async def lose_ack(*args, **kwargs):
        await publish(*args, **kwargs)
        raise OperationalError("commit", {}, RuntimeError("ack lost"))

    monkeypatch.setattr(projects, "publish", lose_ack)
    assert (await c.post(t.files, json=payload)).status_code == 503
    monkeypatch.setattr(projects, "publish", publish)
    root = await db.acquire_root_run(t.db, t.a, "sum")
    key = t.storage.new_key(t.a)
    t.storage.objects[key] = b"30"
    digest = hashlib.sha256(b"30").hexdigest()
    note = dict(
        request_id=str(uuid4()),
        path="notes/answer.txt",
        expected_file_id=None,
        source=dict(kind="answer", session_id=str(t.a), run_id=str(root.id), sha256=digest),
    )
    assert (await c.post(t.files, json=note)).status_code == 409
    assert await db.finish_run(
        t.db,
        root.id,
        status="completed",
        answer="30",
        files=[
            dict(
                path="artifacts/total.txt",
                kind="artifact",
                object_key=key,
                sha256=digest,
                size_bytes=2,
            )
        ],
    )
    artifact = (await c.get(t.session + "/files")).json()[0]
    assert artifact["kind"] == "artifact"
    result = request(artifact, "results/total.txt")
    for body in [result, note]:
        assert (await c.post(t.files, json=body)).status_code == 201
    assert (await c.delete(t.session)).status_code == 204
    b = await db.create_session(t.db, project_id=UUID(t.p))
    assert not await db.list_session_files(t.db, b.id)
    for body, expected in [(payload, b"10,20"), (note, b"30"), (result, b"30")]:
        replay = await c.post(t.files, json=body)
        assert replay.status_code == 200 and "object_key" not in replay.text
        file_id = replay.json()["id"]
        assert (await c.get(f"{t.files}/{file_id}")).content == expected
        assert (await c.get(f"/api/projects/{t.q}/files/{file_id}")).status_code == 404
    assert (await c.post(t.files, json={**payload, "path": "results/other"})).status_code == 409
    assert (await c.get(t.files)).json()["revision"] == 3
    t.storage.objects[f"projects/{t.p}/objects/{file_id}"] = b"99"
    assert (await c.get(f"{t.files}/{file_id}")).status_code == 503


async def test_session_lists_report_the_latest_turn(project):
    t = project
    other = (await t.client.post("/api/sessions", json={"project_id": t.p})).json()["id"]

    async def statuses():
        listed = await t.client.get("/api/sessions", params={"project_id": t.p})
        return {item["id"]: item["last_run_status"] for item in listed.json()}

    assert await statuses() == {str(t.a): None, other: None}
    first = await db.acquire_root_run(t.db, t.a, "first")
    assert (await statuses())[str(t.a)] == "running"
    await db.finish_run(t.db, first.id, status="completed")
    second = await db.acquire_root_run(t.db, t.a, "second")
    await db.finish_run(t.db, second.id, status="failed", error="boom")
    assert await statuses() == {str(t.a): "failed", other: None}
    assert (await t.client.get(t.session)).json()["last_run_status"] == "failed"


async def test_racing_writers_and_pinned_pages(project):
    t = project
    c = t.client
    first = (await c.post(t.files, json=request(t.file))).json()
    copy = t.storage.copy_verified
    barrier = asyncio.Barrier(2)

    async def together(*args, **kwargs):
        await asyncio.wait_for(barrier.wait(), 5)
        await copy(*args, **kwargs)

    t.storage.copy_verified = together

    async def race(*bodies):
        responses = await asyncio.gather(*(c.post(t.files, json=b) for b in bodies))
        return sorted(r.status_code for r in responses)

    assert await race(request(t.file, base=first["id"]), request(t.file, base=first["id"])) == [
        201,
        412,
    ]
    assert await race(request(t.file, "sources/a"), request(t.file, "sources/z")) == [201, 201]
    page = (await c.get(t.files + "?limit=1&offset=1")).json()
    assert page["revision"] == 4 and page["files"][0]["revision"] == 2
    assert (await c.get(t.files + "?revision=1")).json()["files"] == [first]
    history = (await c.get(t.files, params={"path": first["path"]})).json()
    assert [row["revision"] for row in history["files"]] == [2, 1]
    assert (await c.get(t.session + "/files/files/rows.csv")).content == b"10,20"


@pytest.mark.parametrize("event", ["replace", "delete", "expire"])
async def test_pending_and_late_copy(project, event):
    t = project
    if event == "expire" and os.getenv("FLEET_TEST_ISOLATED_DB") != "1":
        pytest.skip("Global cleanup requires an isolated test database")
    c = t.client
    payload = request(t.file)
    started, release = asyncio.Event(), asyncio.Event()

    async def delayed(source, key, **kwargs):
        data = t.storage.objects[source]
        started.set()
        await release.wait()
        t.storage.objects[key] = data

    t.storage.copy_verified = delayed
    saving = asyncio.create_task(c.post(t.files, json=payload))
    await asyncio.wait_for(started.wait(), 5)
    try:
        pending = await c.post(t.files, json=payload)
        assert pending.status_code == 202 and pending.headers["Retry-After"]
        assert (
            await c.patch(f"/api/projects/{t.p}", json={"archive": True, "expected_revision": 0})
        ).status_code == 409
        file_id = UUID(pending.json()["id"])
        key = f"projects/{t.p}/objects/{file_id}"

        async def reap():
            async with t.db.begin() as conn:
                await conn.execute(
                    update(ProjectFile).where(ProjectFile.id == file_id).values(retry_at=func.now())
                )
            assert key in await projects.claim_cleanup(t.db, 500)
            t.storage.objects.pop(key, None)

        if event == "replace":
            new = await t.upload()
            assert new["id"] == t.file["id"] and new["version"] != t.file["version"]
        elif event == "delete":
            assert (await c.delete(t.session)).status_code == 204
        else:
            await reap()
    finally:
        release.set()
    assert (await saving).status_code == (410 if event == "expire" else 409)
    assert (await c.post(t.files, json=payload)).status_code == 410
    assert (await c.get(t.files)).json() == {"revision": 0, "files": []}
    if event == "expire":
        assert key in t.storage.objects
        await reap()
        assert key not in t.storage.objects


async def test_invalid_sources_and_corrupt_copy(project):
    t = project
    c = t.client
    payload = request(t.file)
    assert (await c.post(f"/api/projects/{t.q}/files", json=payload)).status_code == 404
    for path in ["bad", "results/../x", "sources/inline-message-a", "sources/%2e", "notes/a/b"]:
        assert (await c.post(t.files, json=request(t.file, path))).status_code == 422
    del payload["expected_file_id"]
    assert (await c.post(t.files, json=payload)).status_code == 422
    adapter = ObjectStorage.__new__(ObjectStorage)
    adapter.bucket = "test"
    adapter._client = Mock()
    adapter._client.get_object.return_value = {
        "ContentLength": 5,
        "Body": StreamingBody(BytesIO(b"wrong"), 5),
    }
    copy = t.storage.copy_verified
    t.storage.copy_verified = adapter.copy_verified
    failed = request(t.file)
    response = await c.post(t.files, json=failed)
    assert response.status_code == 503
    adapter._client.copy_object.assert_called_once()
    assert (await c.get(t.files)).json()["files"] == []
    # The replay reports a receipt that can never commit, so the client may start a new one.
    replay = await c.post(t.files, json=failed)
    assert replay.status_code == 410 and "new request ID" in replay.text
    t.storage.copy_verified = copy
    assert (await c.post(t.files, json={**failed, "request_id": str(uuid4())})).status_code == 201


async def test_transfer_deadline_and_operator_cleanup(project, monkeypatch):
    if os.getenv("FLEET_TEST_ISOLATED_DB") != "1":
        pytest.skip("Global cleanup requires an isolated test database")
    t = project
    committed = (await t.client.post(t.files, json=request(t.file))).json()
    safe = f"projects/{t.p}/objects/{committed['id']}"
    done = asyncio.Event()
    release = asyncio.Event()
    late = []

    async def stalled(source, key, **kwargs):
        late.append(key)
        await release.wait()
        t.storage.objects[key] = t.storage.objects[source]
        done.set()

    t.storage.copy_verified = stalled
    monkeypatch.setattr(routes, "_TRANSFER_SECONDS", 0.05)
    payload = request(t.file, "sources/other")
    try:
        response = await asyncio.wait_for(t.client.post(t.files, json=payload), 2)
        assert response.status_code == 503
    finally:
        release.set()
    await asyncio.wait_for(done.wait(), 2)
    assert (await t.client.post(t.files, json=payload)).status_code == 410
    engine = SimpleNamespace(dispose=AsyncMock())
    monkeypatch.setattr(db, "create_db", lambda _: (engine, t.db))
    monkeypatch.setattr(db, "check_schema_revision", AsyncMock())
    monkeypatch.setattr(maintenance, "ObjectStorage", lambda _: t.storage)
    t.storage.delete_object = AsyncMock(side_effect=lambda key: t.storage.objects.pop(key, None))
    ok, report = await maintenance.cleanup_projects(None, 500)
    assert ok and report["checked"] >= 1
    assert late[0] not in t.storage.objects and safe in t.storage.objects
    assert (await t.client.get(t.files)).json()["files"] == [committed]


async def test_normalization_and_source_guards(project):
    t = project
    c = t.client
    payload = request(t.file, "sources/e\u0301.csv")
    saved = await c.post(t.files, json=payload)
    assert saved.status_code == 201
    assert saved.json()["path"] == "sources/é.csv"
    payload["path"] = "sources/é.csv"
    assert (await c.post(t.files, json=payload)).status_code == 200
    assert (await c.post(t.files, json=request(t.file, payload["path"]))).status_code == 412
    bad = request(t.file)
    bad["source"]["object_key"] = "spoof"
    assert (await c.post(t.files, json=bad)).status_code == 422
    async with t.db.begin() as conn:
        file = await conn.get(db.File, UUID(t.file["id"]))
        file.path = db.inline_document_path(uuid4())
    assert (await c.post(t.files, json=request(t.file))).status_code == 422
    async with t.db.begin() as conn:
        file = await conn.get(db.File, UUID(t.file["id"]))
        file.path = "files/large"
        file.size_bytes = 256 * 1024**2 + 1
    assert (await c.post(t.files, json=request(t.file))).status_code == 413


async def test_expired_upload_cannot_commit_after_archive(project):
    t = project
    put = t.storage.put

    async def archive_before_commit(*args, **kwargs):
        result = await put(*args, **kwargs)
        url = f"/api/projects/{t.p}"
        archive = {"expected_revision": 0, "archive": True}
        assert (await t.client.patch(url, json=archive)).status_code == 409
        async with t.db.begin() as conn:
            await conn.execute(
                update(db.Session)
                .where(db.Session.id == t.a)
                .values(upload_started_at=func.now() - timedelta(hours=1))
            )
        assert (await t.client.patch(url, json=archive)).status_code == 200
        return result

    t.storage.put = archive_before_commit
    response = await t.client.post(t.session + "/files", files={"file": ("rows.csv", b"changed")})
    assert response.status_code == 409
    assert (await t.client.get(t.session + "/files")).json() == [t.file]


async def test_expired_receipts_and_bounded_cleanup(project):
    if os.getenv("FLEET_TEST_ISOLATED_DB") != "1":
        pytest.skip("Global cleanup requires an isolated test database")
    t = project
    c = t.client
    payload = request(t.file)
    started, release = asyncio.Event(), asyncio.Event()

    async def stalled(source, key, **kwargs):
        started.set()
        await release.wait()

    t.storage.copy_verified = stalled
    saving = asyncio.create_task(c.post(t.files, json=payload))
    await asyncio.wait_for(started.wait(), 5)
    pending = await c.post(t.files, json=payload)
    assert pending.status_code == 202
    file_id = UUID(pending.json()["id"])
    async with t.db.begin() as conn:
        # The writer's lease ends while its transfer still runs.
        await conn.execute(
            update(ProjectFile)
            .where(ProjectFile.id == file_id)
            .values(retry_at=func.now(), created_at=func.now() - timedelta(hours=2))
        )
    assert (await c.post(t.files, json=payload)).status_code == 410
    archive = {"expected_revision": 0, "archive": True}
    release.set()
    assert (await saving).status_code == 410
    key = f"projects/{t.p}/objects/{file_id}"
    assert key in await projects.claim_cleanup(t.db, 500)
    # A worker that dies before its delete leaves only a lease, so the claim comes back.
    async with t.db.begin() as conn:
        leased = await conn.get(ProjectFile, file_id)
        assert leased.state == "abandoned" and leased.retry_at.year < 9000
        leased.retry_at = func.now()
    assert key in await projects.claim_cleanup(t.db, 500)
    await projects.finish_cleanup(t.db, [key])
    async with t.db() as conn:
        retired = await conn.get(ProjectFile, file_id)
        assert retired.state == "abandoned" and retired.retry_at.year > 9000
    assert key not in await projects.claim_cleanup(t.db, 500)
    await projects.retry_cleanup(t.db, [key])
    async with t.db.begin() as conn:
        await conn.execute(
            update(ProjectFile).where(ProjectFile.id == file_id).values(retry_at=func.now())
        )
    assert key in await projects.claim_cleanup(t.db, 500)
    assert (await c.patch(f"/api/projects/{t.p}", json=archive)).status_code == 200
    assert (await c.get(f"/api/projects/{t.p}")).json()["archived_at"]
    archived = (await c.get("/api/projects?archived=true&limit=100")).json()
    assert t.p in [row["id"] for row in archived]
    assert t.p not in [row["id"] for row in (await c.get("/api/projects?limit=100")).json()]
    assert (await c.get(f"/api/projects/{uuid4()}")).status_code == 404


async def test_lineage_marks_stale_and_unknown_results(project):
    t = project
    c = t.client
    source = (await c.post(t.files, json=request(t.file))).json()
    assert source["freshness"] == "source" and source["dependency_ids"] == []
    root = await db.acquire_root_run(t.db, t.a, "sum the source")
    keys = {name: t.storage.new_key(t.a) for name in ("total", "legacy")}
    for key in keys.values():
        t.storage.objects[key] = b"30"
    digest = hashlib.sha256(b"30").hexdigest()
    staged = [
        dict(
            path="artifacts/total.txt",
            kind="artifact",
            object_key=keys["total"],
            sha256=digest,
            size_bytes=2,
        )
    ]
    async with t.db.begin() as conn:
        await conn.execute(
            update(db.Run)
            .where(db.Run.id == root.id)
            .values(project_inputs=[{"id": source["id"], "path": source["path"], "revision": 1}])
        )
    assert await db.finish_run(t.db, root.id, status="completed", answer="30", files=staged)
    await db.upsert_file_record(
        t.db,
        t.a,
        path="artifacts/legacy.txt",
        kind="artifact",
        object_key=keys["legacy"],
        sha256=digest,
        size_bytes=2,
    )
    listed = {row["path"]: row for row in (await c.get(t.session + "/files")).json()}
    total = (
        await c.post(t.files, json=request(listed["artifacts/total.txt"], "results/total.txt"))
    ).json()
    assert total["dependency_ids"] == [source["id"]] and total["freshness"] == "current"
    note = dict(
        request_id=str(uuid4()),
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


class _Sandbox:
    def __init__(self):
        self.files = {}
        self.removed = []

        async def run(*, argv, **_options):
            if argv[0] == "rm":
                self.removed.append(argv[-1])
            if argv[0] == "python" and "file_digest" in argv[2]:
                content = self.files.get(argv[-3], b"")
                if hashlib.sha256(content).hexdigest() != argv[-2]:
                    return SimpleNamespace(exit_code=1)
            return SimpleNamespace(exit_code=0)

        async def upload(source, destination, *, atomic):
            assert atomic
            self.files[destination] = source.read_bytes()

        self.process = SimpleNamespace(run=run)
        self.fs = SimpleNamespace(upload_file=upload)


def _view(t, root, selected=(), session_id=None):
    turn = SimpleNamespace(
        project_id=UUID(t.p),
        session_id=session_id or t.a,
        project_revision=root.project_revision,
        selected_project_files=selected,
    )
    sandbox = _Sandbox()
    return sandbox, lambda stack, activity=None: turn_workspace.ProjectFiles(
        t.runtime, turn, sandbox, stack, 5, activity
    )


async def test_turn_reads_its_pinned_project_view(project, monkeypatch):
    t = project
    c = t.client
    v1 = (await c.post(t.files, json=request(t.file))).json()
    peer = await db.create_session(t.db, project_id=UUID(t.p))
    await db.update_workspace_settings_overrides(t.db, {"history_max_turns": 3})
    try:
        root = await db.acquire_root_run(t.db, peer.id, "read the rows")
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
            dict(project_path="sources/rows.csv", file_id=v1["id"], revision=1)
        ]
        assert not sandbox.files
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

    later = await db.acquire_root_run(t.db, peer.id, "read again")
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
    root = await db.acquire_root_run(t.db, t.a, "bounded")
    _, view = _view(t, root)
    monkeypatch.setattr(turn_workspace, "PROJECT_PAGE_SIZE", 2)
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
        monkeypatch.setattr(turn_workspace, "PROJECT_OPENS_PER_TURN", 1)
        await files.open(UUID(saved[0]["id"]))
        with pytest.raises(ValueError, match="already opened"):
            await files.open(UUID(saved[1]["id"]))
    async with AsyncExitStack() as stack:
        files = view(stack)
        monkeypatch.setattr(turn_workspace, "PROJECT_BYTES_PER_TURN", 4)
        with pytest.raises(ValueError, match="256 MiB"):
            await files.open(UUID(saved[0]["id"]))
    await db.finish_run(t.db, root.id, status="cancelled")


async def test_project_memory_stays_in_its_project(project, monkeypatch, settings):
    t = project
    marker = f"projectfact{uuid4().hex}"
    fact = await db.save_or_update_memory(t.db, session_id=None, content=marker, approved=True)
    local = await db.save_or_update_memory(
        t.db, session_id=t.a, content=marker + " local", approved=True
    )
    turn = SimpleNamespace(
        session_id=t.a,
        project_id=UUID(t.p),
        prompt=marker,
        run_id=uuid4(),
        sub_lm=object(),
        settings_snapshot=None,
    )
    try:
        assert [
            m.id for m in await db.search_memories(t.db, t.a, marker, include_global=False)
        ] == [local.id]
        records, _, supplied = await turn_context._retrieve_turn_memories(
            SimpleNamespace(sessionmaker=t.db),
            SimpleNamespace(**vars(turn), pinned_skills=[], skills=SkillRegistry(())),
            [],
        )
        assert [m.id for m in records] == [local.id] == [m.id for m in supplied]

        async def gate(_settings, _prompt, _answer, merged, *, on_save, **_options):
            assert {item["scope"] for item in merged} == {"session"}
            await on_save(
                memory.MemoryCandidate(
                    "update", "global", True, 0.95, True, "rewritten", str(fact.id)
                )
            )
            await on_save(memory.MemoryCandidate("insert", "global", True, 0.95, True, "kept"))

        monkeypatch.setattr(turn_context, "_effective_settings", AsyncMock(return_value=settings))
        monkeypatch.setattr(
            turn_context.opt_runner,
            "resolve_active_artifacts",
            AsyncMock(return_value=SimpleNamespace(settings=settings, memory_decision_lm=object())),
        )
        monkeypatch.setattr(turn_context.memory, "consolidate_memory", gate)
        global_item = {"id": str(fact.id), "content": marker, "scope": "global", "approved": True}
        await turn_context._consolidate_memory(
            SimpleNamespace(sessionmaker=t.db, settings=settings), turn, "answer", [global_item]
        )
        async with t.db() as conn:
            assert (await conn.get(db.Memory, fact.id)).content == marker
        kept = await db.search_memories(t.db, t.a, "kept", include_unapproved=True)
        assert [(m.content, m.session_id) for m in kept] == [("kept", t.a)]
    finally:
        async with t.db.begin() as conn:
            await conn.execute(delete(db.Memory).where(db.Memory.id == fact.id))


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
    root = await db.acquire_root_run(t.db, t.a, "Sum it", seen.append)
    await db.finish_run(t.db, root.id, status="cancelled")
    frozen = {"version": 1, **{k: saved[k] for k in policy if k != "expected_version"}}
    assert seen == [root.project_policy] == [frozen]

    settings = t.runtime.settings.model_copy(update={"tavily_api_key": None})
    allowed, pins = chat._project_skills(registry, ["xlsx"], frozen, settings)
    assert [skill.name for skill in allowed.skills] == ["report-writing", "xlsx"]
    assert pins == ["xlsx", "report-writing"]
    assert chat._project_skills(registry, ["pdf"], None, settings) == (registry, ["pdf"])
    disabled = {**frozen, "skill_allowlist": [], "default_pins": []}
    off, _ = chat._project_skills(registry, [], disabled, settings)
    assert off.skills == () and registry.only(None) is registry
    for policy_view, scope in (
        (frozen, registry.only(["xlsx"])),
        ({**frozen, "skill_allowlist": None, "default_pins": ["web-research"]}, registry),
    ):
        with pytest.raises(HTTPException) as stale:
            chat._project_skills(scope, [], policy_view, settings)
        assert stale.value.status_code == 409
        assert "Edit the project's Skills" in str(stale.value.detail)


async def test_project_procedures_are_shared_by_review(project):
    t = project
    c = t.client
    peer = await db.create_session(t.db, project_id=UUID(t.p))
    outsider = await db.create_session(t.db)
    try:
        query = f"Reconcile currency columns {uuid4().hex}"
        procedures = {}
        for sid in (t.a, outsider.id):
            run = await db.acquire_root_run(t.db, sid, query)
            await db.finish_run(t.db, run.id, status="completed", answer="ok")
            procedures[sid] = await db.save_turn_memory(
                t.db, sid, run.id, content=f"{query} first.", skill_name=None
            )
        source, loose = procedures[t.a], procedures[outsider.id]
        listed = (await c.get("/api/memories", params={"memory_id": str(source.id)})).json()
        assert listed[0]["project_id"] == t.p
        share = {"approved": True, "procedure_scope": "project"}
        refused = await c.patch(f"/api/memories/{loose.id}", json=share)
        assert refused.status_code == 422
        assert await db.recall_procedures(t.db, peer.id, query, [], UUID(t.p)) == []
        shared = (await c.patch(f"/api/memories/{source.id}", json=share)).json()
        assert shared["procedure_scope"] == "project" and shared["approved"]
        recalled = await db.recall_procedures(t.db, peer.id, query, [], UUID(t.p))
        assert [m.id for m in recalled] == [source.id]
        assert await db.recall_procedures(t.db, outsider.id, query, []) == []
        revoked = (await c.patch(f"/api/memories/{source.id}", json={"approved": False})).json()
        assert revoked["procedure_scope"] == "session"
        assert await db.recall_procedures(t.db, peer.id, query, [], UUID(t.p)) == []
    finally:
        async with t.db.begin() as conn:
            await conn.execute(delete(db.Session).where(db.Session.id == outsider.id))


async def test_session_tools_run_on_the_caller_loop():
    """Sandboxed code reaches project tools through a synchronous dispatcher.

    The tools share the caller's database pool and Daytona client, so they must not run on a
    temporary loop that closes connections those clients reuse.
    """
    loops = []

    async def open_project_file(file_id: str) -> str:
        loops.append(asyncio.get_running_loop())
        return f"/tmp/fleet-project/{file_id}.csv"

    workspace = SimpleNamespace(
        session_tools=[dspy.Tool(open_project_file)],
        activity=None,
        interpreter_factory=None,
        tool_skills={},
        tools_for_run=[],
        delegation=Mock(observe=Mock(return_value=(0, None))),
        telemetry=None,
    )
    dispatcher = AsyncMock(side_effect=AssertionError("Dispatcher would use a temporary loop"))
    root = agent._Run(workspace, "Total it", "run")
    child = agent._Run(workspace, "Total it", "child", depth=1, parent_id="run")
    request = {"tool": "open_project_file", "arguments": {"file_id": "a"}}

    assert await root.observe_tool(CALL_TOOL, [], request, dispatcher) == "/tmp/fleet-project/a.csv"
    assert loops == [asyncio.get_running_loop()]
    dispatcher.assert_not_awaited()
    with pytest.raises(AssertionError, match="temporary loop"):
        await child.observe_tool(CALL_TOOL, [], request, dispatcher)


async def test_sibling_context_and_retention(project):
    t = project
    pid = UUID(t.p)
    peer = await db.create_session(t.db, project_id=pid)
    run = await db.acquire_root_run(t.db, t.a, "What is the total?")
    await db.finish_run(t.db, run.id, status="completed", answer="Neptune total 30")
    fact = await db.save_or_update_memory(
        t.db, session_id=t.a, project_id=pid, content="Neptune sales", approved=True
    )
    procedure = await db.save_turn_memory(
        t.db, t.a, run.id, content="Neptune total by sum", skill_name=None
    )
    response = await t.client.patch(
        f"/api/memories/{procedure.id}", json={"approved": True, "procedure_scope": "project"}
    )
    assert response.status_code == 200
    await t.client.post(t.files, json=request(t.file))
    results = await projects.search_context(t.db, pid, 1, peer.id, "Neptune OR rows")
    assert all(
        "StopSel" not in item["snippet"] and "</b>" not in item["snippet"] for item in results
    )
    assert {item["kind"] for item in results} == {"file", "memory", "exchange"}
    assert await projects.search_context(t.db, UUID(t.q), 1, peer.id, "Neptune") == []
    assert "30" in (await projects.exchange_excerpt(t.db, pid, peer.id, run.id, 0))["excerpt"]
    with pytest.raises(ValueError, match="Exchange unavailable"):
        await projects.exchange_excerpt(t.db, UUID(t.q), peer.id, run.id, 0)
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
        await projects.exchange_excerpt(t.db, pid, peer.id, run.id, 0)
    assert not await db.search_memories(t.db, None, "Neptune")
    retained = await db.search_memories(t.db, peer.id, "Neptune", project_id=pid)
    assert [m.id for m in retained] == [fact.id]
    with activity.step("memory") as (row_id, _):
        turn_context._record_memory_evidence(activity, row_id, retained, [], retained)
    source = activity.rows()[-1]["evidence"]["outputs"]["Supplied sources"][0]
    assert source["scope"] == "project" and source["memory_id"] == str(fact.id)
    assert [m.id for m in await db.recall_procedures(t.db, peer.id, "Neptune", [], pid)] == [
        procedure.id
    ]
    url = f"/api/memories/{procedure.id}"
    revoked = (await t.client.patch(url, json={"approved": False})).json()
    assert not revoked["approved"] and revoked["procedure_scope"] == "project"
    assert not await db.recall_procedures(t.db, peer.id, "Neptune", [], pid)
    assert not await projects.search_context(t.db, pid, 1, peer.id, "sum")
    for scope in ("session", "global"):
        denied = await t.client.patch(url, json={"approved": True, "procedure_scope": scope})
        assert denied.status_code == 422
    restored = await t.client.patch(url, json={"approved": True, "procedure_scope": "project"})
    assert restored.json()["origin_run_id"] == str(run.id)
    assert [m.id for m in await db.recall_procedures(t.db, peer.id, "Neptune", [], pid)] == [
        procedure.id
    ]
    assert not await projects.search_context(t.db, UUID(t.q), 1, peer.id, "sum")
    records = (await t.client.get(f"/api/memories?project_id={pid}")).json()
    assert len(records) == 2 and all(r["origin_session_id"] == str(t.a) for r in records)


async def test_project_skill_survives_source_thread(project):
    from fleet_rlm.http.workspace import _install_project_skill

    t = project
    name = "cedar-check"
    content = (
        b"---\nname: cedar-check\ndescription: Check Cedar totals\n---\nUse the latest source.\n"
    )
    await _install_project_skill(t.runtime, t.a, UUID(t.p), name, content)
    async with t.db.begin() as conn:
        await conn.execute(delete(db.Session).where(db.Session.id == t.a))
    path = f"/api/projects/{t.p}/skills"
    assert (await t.client.get(path)).json() == [name]
    for suffix, status in (("", 404), (f"?project_id={t.q}", 404), (f"?project_id={t.p}", 200)):
        assert (await t.client.get("/api/skills/" + name + suffix)).status_code == status
    assert (await t.client.delete(path + "/" + name)).status_code == 204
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
            INSERT INTO project_files(id,project_id,path,request_id,request_digest,
                object_key,sha256,size_bytes,source_session_id,source_kind,state,
                retry_at,revision,search_text)
            SELECT uuidv7(),:pid,'sources/'||lpad(n::text,4,'0')||'.csv',uuidv7(),
                repeat('a',64),uuidv7()::text,repeat('b',64),1048576,:sid,'input',
                'committed',now(),n,CASE WHEN n=1000 THEN 'orchid' ELSE 'other' END
            FROM generate_series(1,1000) n
        """),
            dict(pid=pid, sid=t.a),
        )
        await conn.execute(update(Project).where(Project.id == pid).values(revision=1000))
    last = await t.client.get(f"/api/sessions?project_id={pid}&offset=200")
    assert len(last.json()) == 6
    page = (await t.client.get(t.files + "?offset=900&limit=100&revision=1000")).json()
    assert len(page["files"]) == 100 and page["files"][-1]["path"] == "sources/1000.csv"
    assert not await projects.search_context(t.db, pid, 999, t.a, "orchid")
    [hit] = await projects.search_context(t.db, pid, 1000, t.a, "orchid")
    assert hit["title"] == "sources/1000.csv"
    assert len(await projects.search_context(t.db, pid, 1000, t.a, "other")) == 20


async def test_project_memory_locks_the_project_before_its_thread(project):
    """Saving a file locks the project, then the thread. Memories must use the same order."""
    t = project
    pid = UUID(t.p)
    async with t.db.begin() as saving:
        await saving.get(Project, pid, with_for_update=True)
        remembering = asyncio.create_task(
            db.save_or_update_memory(
                t.db, session_id=t.a, project_id=pid, content="Ordered lock", approved=True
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


async def test_declared_results_retry_exact_snapshot_after_replacement(project):
    t = project
    endpoint = f"/api/projects/{t.p}/threads/{t.a}/results"

    async def finish(content, declare):
        root = await db.acquire_root_run(t.db, t.a, "generate")
        key = t.storage.new_key(t.a)
        t.storage.objects[key] = content
        assert await db.finish_run(
            t.db,
            root.id,
            status="completed",
            answer="done",
            declared_paths=(
                "/workspace/artifacts/inline-message-result.txt",
                "artifacts/inline-message-result.txt",
            )
            if declare
            else (),
            files=[
                dict(
                    path="artifacts/inline-message-result.txt",
                    kind="artifact",
                    object_key=key,
                    sha256=hashlib.sha256(content).hexdigest(),
                    size_bytes=len(content),
                )
            ],
        )
        return root, key

    root, key = await finish(b"original", True)
    copy = t.storage.copy_verified
    t.storage.copy_verified = AsyncMock(side_effect=TimeoutError)
    await routes.share_completed(t.runtime, UUID(t.p), t.a, root.id)
    t.storage.copy_verified = copy
    await finish(b"draft", False)
    assert key not in [r.object_key for r in await db.list_discarded_objects(t.db, t.a)]
    [item] = (await t.client.get(endpoint)).json()
    assert item["published_id"] is None
    retry = endpoint + "/" + item["id"] + "/retry"
    assert (await t.client.post(retry.replace(t.p, t.q))).status_code == 404
    response = await t.client.post(retry)
    assert response.status_code == 200
    saved = response.json()
    assert saved["sha256"] == hashlib.sha256(b"original").hexdigest()
    assert (await t.client.post(retry)).json()["id"] == saved["id"]
    await finish(b"stale", True)
    pending = next(r for r in (await t.client.get(endpoint)).json() if not r["published_id"])
    root, _ = await finish(b"new", True)
    await routes.share_completed(t.runtime, UUID(t.p), t.a, root.id)
    [head] = (await t.client.get(t.files)).json()["files"]
    assert head["path"] == saved["path"] and head["revision"] > saved["revision"]
    assert (await t.client.post(endpoint + "/" + pending["id"] + "/retry")).status_code == 404
    assert (await t.client.post(retry)).json()["id"] == saved["id"]


async def _finish_artifact(t, path, content, *, declare=True, session_id=None):
    sid = session_id or t.a
    root = await db.acquire_root_run(t.db, sid, "generate")
    key = t.storage.new_key(sid)
    t.storage.objects[key] = content
    assert await db.finish_run(
        t.db,
        root.id,
        status="completed",
        answer="done",
        declared_paths=(path,) if declare else (),
        files=[
            dict(
                path=path,
                kind="artifact",
                object_key=key,
                sha256=hashlib.sha256(content).hexdigest(),
                size_bytes=len(content),
            )
        ],
    )
    return root, key


async def test_concurrent_deliverable_retry_deduplicates_staging_and_replays_freshness(
    project, monkeypatch
):
    t = project
    endpoint = f"/api/projects/{t.p}/threads/{t.a}/results"
    root, _ = await _finish_artifact(t, "artifacts/report.csv", b"v1")
    [item] = (await t.client.get(endpoint)).json()
    retry = f"{endpoint}/{item['id']}/retry"
    started, release = asyncio.Event(), asyncio.Event()
    calls = 0
    copy = t.storage.copy_verified

    async def blocked_copy(*args, **kwargs):
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return await copy(*args, **kwargs)

    t.storage.copy_verified = blocked_copy
    sharing = asyncio.create_task(routes.share_completed(t.runtime, UUID(t.p), t.a, root.id))
    await asyncio.wait_for(started.wait(), 5)
    try:
        pending = await t.client.post(retry)
        assert pending.status_code == 202
        assert pending.headers["Retry-After"] == "2"
        assert pending.json()["state"] == "staging"
        assert calls == 1
    finally:
        release.set()
    await asyncio.wait_for(sharing, 5)

    replayed = await t.client.post(retry)
    assert replayed.status_code == 200
    assert replayed.json()["state"] == "committed"
    assert replayed.json()["freshness"] == "unknown"
    assert calls == 1
    t.storage.copy_verified = copy

    # Read-to-reserve race: another caller publishes between retry_result's read and reserve().
    race_root, _ = await _finish_artifact(t, "artifacts/race.csv", b"v2")
    race_item = next(
        row for row in (await t.client.get(endpoint)).json() if row["path"] == "artifacts/race.csv"
    )
    real_reserve = projects.reserve
    raced = False

    async def publish_first(*args, **kwargs):
        nonlocal raced
        if not raced and kwargs.get("deliverable") == UUID(race_item["id"]):
            raced = True
            monkeypatch.setattr(projects, "reserve", real_reserve)
            await routes.share_completed(t.runtime, UUID(t.p), t.a, race_root.id)
        return await real_reserve(*args, **kwargs)

    monkeypatch.setattr(projects, "reserve", publish_first)
    race_response = await t.client.post(f"{endpoint}/{race_item['id']}/retry")
    assert race_response.status_code == 200
    assert race_response.json()["state"] == "committed"
    assert race_response.json()["freshness"] == "unknown"

    # Direct publish() race: if a concurrent commit sets published_id, abandon duplicate receipt.
    _, dup_key = await _finish_artifact(t, "artifacts/dup.csv", b"v3")
    dup_item = next(
        row for row in (await t.client.get(endpoint)).json() if row["path"] == "artifacts/dup.csv"
    )
    async with t.db() as conn:
        dup_file_id = await conn.scalar(
            select(Deliverable.file_id).where(Deliverable.id == UUID(dup_item["id"]))
        )
    dup_save = projects.Save(
        request_id=uuid4(),
        path="results/dup-manual.csv",
        expected_file_id=None,
        source=projects.FileSource(
            kind="file",
            session_id=t.a,
            file_id=dup_file_id,
            version=hashlib.sha256(dup_key.encode()).hexdigest(),
            sha256=hashlib.sha256(b"v3").hexdigest(),
        ),
    )
    receipt, _ = await projects.reserve(t.db, UUID(t.p), dup_save, deliverable=UUID(dup_item["id"]))
    other = (await t.client.post(t.files, json=request(t.file, "results/winner.csv"))).json()
    async with t.db.begin() as conn:
        await conn.execute(
            update(Deliverable)
            .where(Deliverable.id == UUID(dup_item["id"]))
            .values(published_id=UUID(other["id"]))
        )
    committed = await projects.publish(t.db, receipt, dup_save, deliverable=UUID(dup_item["id"]))
    assert committed.id == UUID(other["id"])
    async with t.db() as conn:
        assert (await conn.get(ProjectFile, receipt.id)).state == "abandoned"


async def test_deliverable_cleanup_after_publication_and_supersession(project):
    t = project
    endpoint = f"/api/projects/{t.p}/threads/{t.a}/results"
    copy = t.storage.copy_verified

    root1, k1 = await _finish_artifact(t, "artifacts/r.csv", b"v1")
    t.storage.copy_verified = AsyncMock(side_effect=TimeoutError)
    await routes.share_completed(t.runtime, UUID(t.p), t.a, root1.id)
    t.storage.copy_verified = copy
    await _finish_artifact(t, "artifacts/r.csv", b"v2", declare=False)
    assert k1 in t.storage.objects
    assert k1 not in [row.object_key for row in await db.list_discarded_objects(t.db, t.a)]
    [item1] = (await t.client.get(endpoint)).json()
    assert (await t.client.post(f"{endpoint}/{item1['id']}/retry")).status_code == 200
    assert k1 not in t.storage.objects
    assert k1 not in [row.object_key for row in await db.list_discarded_objects(t.db, t.a)]

    root3, k3 = await _finish_artifact(t, "artifacts/r.csv", b"v3")
    t.storage.copy_verified = AsyncMock(side_effect=TimeoutError)
    await routes.share_completed(t.runtime, UUID(t.p), t.a, root3.id)
    t.storage.copy_verified = copy
    root4, _ = await _finish_artifact(t, "artifacts/r.csv", b"v4")
    assert k3 in t.storage.objects
    assert k3 not in [row.object_key for row in await db.list_discarded_objects(t.db, t.a)]
    await routes.share_completed(t.runtime, UUID(t.p), t.a, root4.id)
    assert k3 not in t.storage.objects
    assert k3 not in [row.object_key for row in await db.list_discarded_objects(t.db, t.a)]


async def test_deliverable_lifecycle_deleting_archived_and_cascade(project):
    t = project
    s2 = await db.create_session(t.db, project_id=UUID(t.p))
    s2_endpoint = f"/api/projects/{t.p}/threads/{s2.id}/results"
    pub_root, _ = await _finish_artifact(t, "artifacts/pub.csv", b"published", session_id=s2.id)
    await routes.share_completed(t.runtime, UUID(t.p), s2.id, pub_root.id)
    pend_root, _ = await _finish_artifact(t, "artifacts/pend.csv", b"pending", session_id=s2.id)
    copy = t.storage.copy_verified
    t.storage.copy_verified = AsyncMock(side_effect=TimeoutError)
    await routes.share_completed(t.runtime, UUID(t.p), s2.id, pend_root.id)
    t.storage.copy_verified = copy
    rows = {row["path"]: row for row in (await t.client.get(s2_endpoint)).json()}
    pub_item, pend_item = rows["artifacts/pub.csv"], rows["artifacts/pend.csv"]

    # Deleting session hides results and blocks retry for both pending and published items.
    async with t.db.begin() as conn:
        await conn.execute(update(db.Session).where(db.Session.id == s2.id).values(deleting=True))
    assert (await t.client.get(s2_endpoint)).json() == []
    for item in (pub_item, pend_item):
        assert (await t.client.post(f"{s2_endpoint}/{item['id']}/retry")).status_code == 404

    # Full DELETE cascades pending deliverables while preserving published project objects.
    deleted = await t.client.delete(f"/api/sessions/{s2.id}")
    assert deleted.status_code == 204
    async with t.db() as conn:
        assert await conn.get(Deliverable, UUID(pend_item["id"])) is None
        assert await conn.get(Deliverable, UUID(pub_item["id"])) is None
    assert (await t.client.get(f"{t.files}/{pub_item['published_id']}")).content == b"published"

    # Archived project blocks pending retry (409) while replaying already-published item (200).
    a_endpoint = f"/api/projects/{t.p}/threads/{t.a}/results"
    a_pub_root, _ = await _finish_artifact(t, "artifacts/a-pub.csv", b"ok")
    await routes.share_completed(t.runtime, UUID(t.p), t.a, a_pub_root.id)
    a_pend_root, _ = await _finish_artifact(t, "artifacts/a-pend.csv", b"wait")
    t.storage.copy_verified = AsyncMock(side_effect=TimeoutError)
    await routes.share_completed(t.runtime, UUID(t.p), t.a, a_pend_root.id)
    t.storage.copy_verified = copy
    a_rows = {row["path"]: row for row in (await t.client.get(a_endpoint)).json()}
    assert (
        await t.client.patch(f"/api/projects/{t.p}", json={"expected_revision": 2, "archive": True})
    ).status_code == 200
    assert (
        await t.client.post(f"{a_endpoint}/{a_rows['artifacts/a-pend.csv']['id']}/retry")
    ).status_code == 409
    replay = await t.client.post(f"{a_endpoint}/{a_rows['artifacts/a-pub.csv']['id']}/retry")
    assert replay.status_code == 200
    assert replay.json()["id"] == a_rows["artifacts/a-pub.csv"]["published_id"]
    assert replay.json()["freshness"] == "unknown"


async def test_deliverable_nfc_expansion_subdirs_and_unrelated_head(project):
    t = project
    endpoint = f"/api/projects/{t.p}/threads/{t.a}/results"
    nfc_path = "artifacts/" + "\u0958" * 46 + ".txt"
    await _finish_artifact(t, nfc_path, b"nfc")
    [nfc_item] = (await t.client.get(endpoint)).json()
    nfc_response = await t.client.post(f"{endpoint}/{nfc_item['id']}/retry")
    assert nfc_response.status_code == 200
    nfc_saved = nfc_response.json()
    assert nfc_saved["path"].startswith("results/result-")
    assert len(nfc_saved["path"].encode("utf-8")) <= 255

    # Distinct subdirectories with identical basenames publish separately.
    root = await db.acquire_root_run(t.db, t.a, "subdirs")
    files = []
    for path, content in (("artifacts/a/r.csv", b"a"), ("artifacts/b/r.csv", b"b")):
        key = t.storage.new_key(t.a)
        t.storage.objects[key] = content
        files.append(
            dict(
                path=path,
                kind="artifact",
                object_key=key,
                sha256=hashlib.sha256(content).hexdigest(),
                size_bytes=len(content),
            )
        )
    assert await db.finish_run(
        t.db,
        root.id,
        status="completed",
        answer="done",
        declared_paths=("artifacts/a/r.csv", "artifacts/b/r.csv"),
        files=files,
    )
    await routes.share_completed(t.runtime, UUID(t.p), t.a, root.id)
    by_path = {row["path"]: row for row in (await t.client.get(endpoint)).json()}
    saved_a = (await t.client.post(f"{endpoint}/{by_path['artifacts/a/r.csv']['id']}/retry")).json()
    saved_b = (await t.client.post(f"{endpoint}/{by_path['artifacts/b/r.csv']['id']}/retry")).json()
    assert saved_a["path"] != saved_b["path"]
    assert saved_a["sha256"] != saved_b["sha256"]

    # Unrelated session occupying the target results/ path causes HTTP 409.
    peer = await db.create_session(t.db, project_id=UUID(t.p))
    peer_upload = (
        await t.client.post(f"/api/sessions/{peer.id}/files", files={"file": ("c.csv", b"peer")})
    ).json()
    suffix = hashlib.sha256(f"{t.a}/artifacts/conflict.csv".encode()).hexdigest()[:20]
    assert (
        await t.client.post(t.files, json=request(peer_upload, f"results/conflict-{suffix}.csv"))
    ).status_code == 201
    await _finish_artifact(t, "artifacts/conflict.csv", b"mine")
    conflict_item = next(
        row
        for row in (await t.client.get(endpoint)).json()
        if row["path"] == "artifacts/conflict.csv"
    )
    assert (await t.client.post(f"{endpoint}/{conflict_item['id']}/retry")).status_code == 409


async def test_turn_execution_auto_shares_declared_result_with_lineage(project, monkeypatch):
    t = project
    source = (await t.client.post(t.files, json=request(t.file))).json()
    root = await db.acquire_root_run(t.db, t.a, "total")
    key = t.storage.new_key(t.a)
    content = b"30"
    t.storage.objects[key] = content
    permit = turn_common._TurnPermit(asyncio.Semaphore(1))
    await permit.semaphore.acquire()
    current_turn = turn_common.Turn(
        run_id=root.id,
        session_id=t.a,
        prompt="total",
        pinned_skills=[],
        skills=SkillRegistry(()),
        deadline=asyncio.get_running_loop().time() + 30,
        permit=permit,
        project_id=UUID(t.p),
        project_revision=1,
    )
    background = BackgroundTasks()
    execution = turn.TurnExecution(
        SimpleNamespace(), t.runtime, current_turn, asyncio.Queue(), background, trace=None
    )
    execution.prepare = AsyncMock()
    execution.stage_and_route = AsyncMock()
    execution.invoke = AsyncMock()
    execution.publish = AsyncMock()
    execution.project = SimpleNamespace(
        inputs=lambda: [{"id": source["id"], "path": source["path"], "revision": 1}]
    )
    execution.artifacts = [
        {
            "path": "artifacts/total.csv",
            "kind": "artifact",
            "object_key": key,
            "sha256": hashlib.sha256(content).hexdigest(),
            "size_bytes": len(content),
        }
    ]
    execution.result = SimpleNamespace(answer="30", artifact_paths=["artifacts/total.csv"])
    execution.failure_parts = execution.stream.snapshot(execution.root_id)
    monkeypatch.setattr(turn, "_consolidate", AsyncMock())

    await execution.execute()
    await background()

    [deliverable] = (await t.client.get(f"/api/projects/{t.p}/threads/{t.a}/results")).json()
    assert deliverable["published_id"] is not None
    files = (await t.client.get(t.files)).json()["files"]
    shared = next(row for row in files if row["id"] == deliverable["published_id"])
    assert shared["path"].startswith("results/total-")
    assert shared["dependency_ids"] == [source["id"]]
    assert shared["freshness"] == "current"

    # Draft-only project turn (artifact_paths=[]) skips scheduling share_completed.
    draft_root = await db.acquire_root_run(t.db, t.a, "draft")
    draft_key = t.storage.new_key(t.a)
    t.storage.objects[draft_key] = b"scratch"
    draft_permit = turn_common._TurnPermit(asyncio.Semaphore(1))
    await draft_permit.semaphore.acquire()
    draft_turn = turn_common.Turn(
        run_id=draft_root.id,
        session_id=t.a,
        prompt="draft",
        pinned_skills=[],
        skills=SkillRegistry(()),
        deadline=asyncio.get_running_loop().time() + 30,
        permit=draft_permit,
        project_id=UUID(t.p),
        project_revision=1,
    )
    draft_bg = BackgroundTasks()
    draft_exec = turn.TurnExecution(
        SimpleNamespace(), t.runtime, draft_turn, asyncio.Queue(), draft_bg, trace=None
    )
    draft_exec.prepare = AsyncMock()
    draft_exec.stage_and_route = AsyncMock()
    draft_exec.invoke = AsyncMock()
    draft_exec.publish = AsyncMock()
    draft_exec.artifacts = [
        {
            "path": "artifacts/draft.csv",
            "kind": "artifact",
            "object_key": draft_key,
            "sha256": hashlib.sha256(b"scratch").hexdigest(),
            "size_bytes": 7,
        }
    ]
    draft_exec.result = SimpleNamespace(answer="scratch", artifact_paths=[])
    draft_exec.failure_parts = draft_exec.stream.snapshot(draft_exec.root_id)
    share_spy = AsyncMock()
    monkeypatch.setattr(turn, "share_completed", share_spy)

    await draft_exec.execute()
    await draft_bg()
    share_spy.assert_not_awaited()


async def test_thread_results_keeps_older_pending_deliverables_beyond_published_limit(project):
    t = project
    endpoint = f"/api/projects/{t.p}/threads/{t.a}/results"
    root, _ = await _finish_artifact(t, "artifacts/pending.csv", b"pending")
    published = await t.client.post(t.files, json=request(t.file, path="results/shared.csv"))
    assert published.status_code == 201
    published_id = UUID(published.json()["id"])
    pending_id = UUID("018f0000-0000-7000-8000-000000000001")
    digest = hashlib.sha256(b"done").hexdigest()

    async with t.db.begin() as conn:
        await conn.execute(
            update(Deliverable)
            .where(Deliverable.run_id == root.id, Deliverable.path == "artifacts/pending.csv")
            .values(id=pending_id)
        )
        conn.add_all(
            Deliverable(
                id=UUID(int=int(pending_id) + i + 1),
                run_id=root.id,
                file_id=uuid4(),
                path=f"artifacts/published-{i:03d}.csv",
                object_key=f"test/{t.a}/published-{i:03d}",
                sha256=digest,
                size_bytes=4,
                published_id=published_id,
            )
            for i in range(101)
        )

    rows = (await t.client.get(f"{endpoint}?limit=100")).json()
    assert len(rows) == 101
    assert rows[-1]["id"] == str(pending_id)
    assert rows[-1]["published_id"] is None
    assert sum(1 for row in rows if row["published_id"] is not None) == 100
    assert rows[0]["path"] == "artifacts/published-100.csv"
    assert all(row["path"] != "artifacts/published-000.csv" for row in rows)
    ids = [UUID(row["id"]) for row in rows]
    assert ids == sorted(ids, reverse=True)
