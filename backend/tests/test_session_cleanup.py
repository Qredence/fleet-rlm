"""Deleting stored objects that no file points at, against a migrated Postgres branch."""

from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, select, update
from support.api import OfflineStorage
from support.db import call, stage

from fleet_rlm import db as store
from fleet_rlm import session_cleanup
from fleet_rlm.config import WORKSPACE_USER_ID
from fleet_rlm.db.models import Project, ProjectFile, ProjectMember
from fleet_rlm.storage import StorageError


@pytest.fixture
async def files(db):
    """A thread, a way to store old objects, and the objects that are left."""
    storage = OfflineStorage(None)
    runtime = SimpleNamespace(sessionmaker=db, storage=storage)
    owner = Project(name="Cleanup fixture")
    async with db.begin() as connection:
        connection.add(owner)
        await connection.flush()
        connection.add(ProjectMember(project_id=owner.id, user_id=WORKSPACE_USER_ID, role="owner"))
    session = await store.create_session(db, project_id=owner.id, user_id=WORKSPACE_USER_ID)
    created = []

    async def old_object(content=b"old"):
        staged = await stage(db, "files/rows.csv", content, storage=storage)
        created.append(staged.object.key)
        async with db.begin() as connection:
            await connection.execute(
                update(store.StoredObject)
                .where(store.StoredObject.key == staged.object.key)
                .values(created_at=func.now() - timedelta(hours=2))
            )
        return staged

    async def left():
        async with db() as connection:
            rows = await connection.scalars(
                select(store.StoredObject.key).where(store.StoredObject.key.in_(created))
            )
            keys = set(rows)
        assert keys == set(created) & set(storage.objects)
        return keys

    try:
        yield SimpleNamespace(
            runtime=runtime, storage=storage, session=session, old_object=old_object, left=left
        )
    finally:
        async with db.begin() as connection:
            await connection.execute(delete(store.Session).where(store.Session.id == session.id))
            await connection.execute(delete(Project).where(Project.id == owner.id))


async def test_a_sweep_deletes_old_objects_that_nothing_uses(db, files):
    in_thread, in_project = await files.old_object(), await files.old_object()
    unused = await files.old_object()
    fresh = await stage(db, "files/new.csv", b"new", storage=files.storage)
    await call(db, store.publish_files, files.session.id, [in_thread])
    project = Project(name="Sweep")
    async with db.begin() as connection:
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
        async with db.begin() as connection:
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


async def test_a_sweep_leaves_an_object_that_a_file_is_starting_to_use(db, files):
    staged = await files.old_object()
    async with db.begin() as saving:
        await store.publish_files(saving, files.session.id, [staged])
        await session_cleanup.sweep_objects(files.runtime)
    assert await files.left() == {staged.object.key}
    async with db() as connection:
        [file] = await store.list_session_files(connection, files.session.id)
    assert file.object_key == staged.object.key


async def test_a_sweep_works_in_batches(files, monkeypatch):
    monkeypatch.setattr(session_cleanup, "_SWEEP_OBJECTS", 2)
    batches = []
    remove = files.storage.delete

    async def record(keys):
        batches.append(len(keys))
        await remove(keys)

    monkeypatch.setattr(files.storage, "delete", record, raising=False)
    for _ in range(5):
        await files.old_object(uuid4().bytes)
    await session_cleanup.sweep_objects(files.runtime)
    assert batches == [2, 2, 1]
    assert await files.left() == set()
