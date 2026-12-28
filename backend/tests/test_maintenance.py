"""Shared installed skills and operator recovery against a migrated Postgres branch."""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import delete, update
from support.db import call

from fleet_rlm import db as store
from fleet_rlm import maintenance
from fleet_rlm.config import WORKSPACE_USER_ID
from fleet_rlm.interpreter import DaytonaError
from fleet_rlm.runtime import Services


def _markdown(name: str, body: str = "Follow the checklist.") -> bytes:
    return f"---\nname: {name}\ndescription: Test skill\n---\n{body}\n".encode()


async def _forget_skills(db: store.SessionFactory, *names: str) -> None:
    async with db.begin() as connection:
        await connection.execute(delete(store.Skill).where(store.Skill.name.in_(names)))


async def test_installed_skill_rows_are_written_once_per_name(db):
    name = f"shared-{uuid4().hex[:8]}"
    content = _markdown(name)
    try:
        await asyncio.gather(*(call(db, store.install_skill, name, content) for _ in range(5)))
        await call(db, store.install_skill, name, content)
        with pytest.raises(store.SkillConflictError):
            await call(db, store.install_skill, name, _markdown(name, "Different rules."))
        assert (await call(db, store.list_installed_skills)).count(content) == 1
    finally:
        await _forget_skills(db, name)


async def test_resume_session_deletes_is_bounded_and_retryable(db, isolated_settings, monkeypatch):
    project = store.Project(name="Maintenance deletes")
    async with db.begin() as connection:
        connection.add(project)
        await connection.flush()
        connection.add(
            store.ProjectMember(project_id=project.id, user_id=WORKSPACE_USER_ID, role="owner")
        )
    healthy = await store.create_session(
        db, project_id=project.id, user_id=WORKSPACE_USER_ID, title="Interrupted delete"
    )
    flaky = await store.create_session(
        db, project_id=project.id, user_id=WORKSPACE_USER_ID, title="Provider still failing"
    )
    queued = await store.create_session(
        db, project_id=project.id, user_id=WORKSPACE_USER_ID, title="Next pass"
    )
    neighbor = await store.create_session(
        db, project_id=project.id, user_id=WORKSPACE_USER_ID, title="Neighbor"
    )
    marked = [healthy.id, flaky.id, queued.id]
    # Oldest first, ahead of any rows that other tests left marked.
    async with db.begin() as connection:
        for index, session_id in enumerate(marked):
            await connection.execute(
                update(store.Session)
                .where(store.Session.id == session_id)
                .values(
                    deleting=True,
                    daytona_sandbox_id=f"sb-{session_id}",
                    updated_at=datetime(2000, 1, 1, index, tzinfo=UTC),
                )
            )
        await connection.execute(
            update(store.Session)
            .where(store.Session.id == neighbor.id)
            .values(daytona_sandbox_id=f"sb-{neighbor.id}")
        )

    failing = {f"sb-{flaky.id}"}
    deleted_vms: list[str] = []

    async def delete_vm(sandbox_id, *, timeout):
        if sandbox_id in failing:
            raise DaytonaError("Daytona did not confirm deletion")
        deleted_vms.append(sandbox_id)

    daytona = SimpleNamespace(v2=SimpleNamespace(delete=delete_vm))
    runtime = Services(isolated_settings, db, daytona, SimpleNamespace())  # type: ignore[arg-type]
    try:
        first = await maintenance.resume_session_deletes(runtime, limit=2)
        assert first.completed == [str(healthy.id)]
        assert first.failed == [{"session_id": str(flaky.id), "error": "DaytonaError"}]
        assert first.deferred >= 1
        assert deleted_vms == [f"sb-{healthy.id}"]
        # An unconfirmed VM deletion keeps the row and its files.
        async with db() as connection:
            assert await connection.get(store.Session, healthy.id) is None
            assert (await connection.get(store.Session, flaky.id)).deleting is True
            assert (await connection.get(store.Session, neighbor.id)).deleting is False

        failing.clear()
        second = await maintenance.resume_session_deletes(runtime, limit=2)
        assert second.completed == [str(flaky.id), str(queued.id)]
        assert second.failed == []
        # The completed session is not visited again, and the neighbor is never touched.
        assert deleted_vms == [f"sb-{session_id}" for session_id in marked]
        async with db() as connection:
            assert (await connection.get(store.Session, neighbor.id)).deleting is False
    finally:
        async with db.begin() as connection:
            await connection.execute(
                delete(store.Session).where(store.Session.id.in_([*marked, neighbor.id]))
            )
            await connection.execute(delete(store.Project).where(store.Project.id == project.id))
