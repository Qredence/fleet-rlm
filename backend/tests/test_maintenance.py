"""Shared installed skills and operator recovery against a migrated Postgres branch."""

import asyncio
import hashlib
import json
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import delete, update

from fleet_rlm import db as store
from fleet_rlm import maintenance, skills
from fleet_rlm.config import Settings
from fleet_rlm.interpreter import DaytonaError
from fleet_rlm.opt_runner import supervisor
from fleet_rlm.skills import SkillRegistry


def _markdown(name: str, body: str = "Follow the checklist.") -> bytes:
    return f"---\nname: {name}\ndescription: Test skill\n---\n{body}\n".encode()


@pytest.fixture
async def db() -> AsyncIterator[store.SessionFactory]:
    if not Path(".env").is_file() and "FLEET_DATABASE_URL" not in os.environ:
        pytest.skip("Configure backend/.env with a migrated Neon Postgres 18 branch")
    try:
        settings = Settings()  # type: ignore[call-arg]
    except ValidationError:
        pytest.skip("Configure backend/.env with a migrated Neon Postgres 18 branch")
    if (urlparse(settings.database_url).hostname or "").startswith("ep-example"):
        pytest.skip("Configure backend/.env with a real Neon Postgres 18 branch URL")
    engine, factory = store.create_db(settings)
    try:
        yield factory
    finally:
        await engine.dispose()


async def _forget_skills(db: store.SessionFactory, *names: str) -> None:
    async with db.begin() as connection:
        await connection.execute(
            delete(store.InstalledSkill).where(store.InstalledSkill.name.in_(names))
        )


async def test_installed_skill_rows_are_written_once_per_name(db):
    name = f"shared-{uuid4().hex[:8]}"
    content = _markdown(name)
    try:
        created = await asyncio.gather(*(store.install_skill(db, name, content) for _ in range(5)))
        assert sorted(created) == [False, False, False, False, True]
        assert await store.install_skill(db, name, content) is False
        with pytest.raises(store.InstalledSkillConflictError):
            await store.install_skill(db, name, _markdown(name, "Different rules."))
        (row,) = [row for row in await store.list_installed_skills(db) if row.name == name]
        assert row.markdown.encode() == content
        assert row.sha256 == hashlib.sha256(content).hexdigest()
    finally:
        await _forget_skills(db, name)


async def test_import_reports_conflicts_and_reruns_safely(db, tmp_path, monkeypatch):
    bundled_dir = tmp_path / "bundled"
    (bundled_dir / "table").mkdir(parents=True)
    (bundled_dir / "table" / "SKILL.md").write_bytes(_markdown("table"))
    monkeypatch.setattr(skills, "bundled_skills_dir", lambda: bundled_dir)
    bundled = SkillRegistry.load(bundled_dir)

    suffix = uuid4().hex[:8]
    fresh, existing = f"fresh-{suffix}", f"existing-{suffix}"
    legacy = tmp_path / "skills" / ".installed"
    legacy.mkdir(parents=True)
    files = {
        f"{fresh}.md": _markdown(fresh),
        # The second file for the same name sorts later and differs, so it is a conflict.
        f"{fresh}~copy.md": _markdown(fresh, "Other rules."),
        f"{existing}.md": _markdown(existing, "Local edit."),
        "table.md": _markdown("table", "Shadow the bundled skill."),
        "broken.md": b"Not a skill",
    }
    for filename, content in files.items():
        (legacy / filename).write_bytes(content)
    await store.install_skill(db, existing, _markdown(existing))
    try:
        first = await maintenance.import_installed_skills(db, bundled, tmp_path / "skills")
        assert first.imported == [fresh]
        assert first.unchanged == []
        assert [item["file"] for item in first.conflicts] == [
            f"{existing}.md",
            f"{fresh}~copy.md",
            "table.md",
        ]
        assert [item["file"] for item in first.invalid] == ["broken.md"]
        assert not first.ok

        second = await maintenance.import_installed_skills(db, bundled, tmp_path / "skills")
        assert (second.imported, second.unchanged) == ([], [fresh])
        assert second.conflicts == first.conflicts and second.invalid == first.invalid

        rows = {row.name: row for row in await store.list_installed_skills(db)}
        assert rows[fresh].markdown.encode() == files[f"{fresh}.md"]
        assert rows[existing].markdown.encode() == _markdown(existing)
        assert "table" not in rows
        assert sorted(path.name for path in legacy.iterdir()) == sorted(files)
    finally:
        await _forget_skills(db, fresh, existing)


async def test_optimizer_snapshot_carries_the_same_revisions(db, tmp_path):
    name = f"snapshot-{uuid4().hex[:8]}"
    content = _markdown(name)
    await store.install_skill(db, name, content)
    try:
        bundled = SkillRegistry.load(tmp_path / "unused", fallback_to_bundled=True)
        runtime = SimpleNamespace(sessionmaker=db, skills=bundled)
        path, revisions = await supervisor._installed_skills_snapshot(runtime, tmp_path)
        assert revisions[name] == hashlib.sha256(content).hexdigest()
        assert content.decode() in json.loads(path.read_text())
        settings = Settings(  # type: ignore[call-arg]
            skills_dir=tmp_path / "worker-dir", installed_skills_file=path
        )
        worker = SkillRegistry.discover(settings).pin_names()[name]
        assert worker.revision == revisions[name]
    finally:
        await _forget_skills(db, name)


class _FakeStorage:
    def __init__(self):
        self.deleted: list[UUID] = []
        self.reclaimed: list[str] = []

    async def reclaim(self, key, _upload_id):
        self.reclaimed.append(key)

    async def delete_session(self, session_id):
        self.deleted.append(session_id)


async def test_resume_session_deletes_is_bounded_and_retryable(db, monkeypatch):
    settings = Settings()  # type: ignore[call-arg]
    healthy = await store.create_session(db, title="Interrupted delete")
    flaky = await store.create_session(db, title="Provider still failing")
    queued = await store.create_session(db, title="Next pass")
    neighbor = await store.create_session(db, title="Neighbor")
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

    storage = _FakeStorage()
    daytona = SimpleNamespace(v2=SimpleNamespace(delete=delete_vm))
    runtime = maintenance._CleanupRuntime(settings, db, daytona, storage)  # type: ignore[arg-type]
    try:
        first = await maintenance.resume_session_deletes(runtime, limit=2)
        assert first.completed == [str(healthy.id)]
        assert first.failed == [{"session_id": str(flaky.id), "error": "DaytonaError"}]
        assert first.deferred >= 1
        assert deleted_vms == [f"sb-{healthy.id}"]
        # An unconfirmed VM deletion keeps the row and its committed files.
        assert storage.deleted == [healthy.id]
        async with db() as connection:
            assert await connection.get(store.Session, healthy.id) is None
            assert (await connection.get(store.Session, flaky.id)).deleting is True
            assert (await connection.get(store.Session, neighbor.id)).deleting is False

        failing.clear()
        second = await maintenance.resume_session_deletes(runtime, limit=2)
        assert second.completed == [str(flaky.id), str(queued.id)]
        assert second.failed == []
        # The completed session is not visited again, and the neighbor is never touched.
        assert storage.deleted == [healthy.id, flaky.id, queued.id]
        assert deleted_vms == [f"sb-{session_id}" for session_id in marked]
        async with db() as connection:
            assert (await connection.get(store.Session, neighbor.id)).deleting is False
    finally:
        async with db.begin() as connection:
            await connection.execute(
                delete(store.Session).where(store.Session.id.in_([*marked, neighbor.id]))
            )


def test_the_old_module_entry_point_fails_and_names_the_new_commands() -> None:
    import subprocess
    import sys

    result = subprocess.run(
        [sys.executable, "-m", "fleet_rlm.maintenance", "resume-session-deletes"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "fleet-rlm resume-session-deletes" in result.stderr
