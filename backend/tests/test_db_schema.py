"""The schema revision that startup requires, and saved model providers."""

import asyncio
import importlib.util
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, delete, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from fleet_rlm import db
from fleet_rlm.config import WORKSPACE_USER_ID
from fleet_rlm.db.projects import ProjectError


async def test_schema_revision_check():
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    scripts = ScriptDirectory.from_config(config)
    (head,) = scripts.get_heads()
    previous = scripts.get_revision(head).down_revision
    database = create_engine("sqlite://")

    @asynccontextmanager
    async def connect():
        with database.connect() as connection:
            yield SimpleNamespace(run_sync=AsyncMock(side_effect=lambda fn: fn(connection)))

    engine = SimpleNamespace(connect=connect)
    try:
        with pytest.raises(RuntimeError, match="current: none"):
            await db.check_schema_revision(engine)
        with database.begin() as connection:
            connection.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32))"))
            connection.execute(
                text("INSERT INTO alembic_version VALUES (:revision)"), {"revision": previous}
            )
        with pytest.raises(RuntimeError, match=f"current: {previous}; expected: {head}"):
            await db.check_schema_revision(engine)
        with database.begin() as connection:
            connection.execute(
                text("UPDATE alembic_version SET version_num = :revision"), {"revision": head}
            )
        await db.check_schema_revision(engine)
    finally:
        database.dispose()


async def test_partial_provider_update_preserves_credentials_and_fences_old_versions(postgres):
    provider = await db.create_llm_provider(
        postgres,
        owner=None,
        name=str(uuid4()),
        dialect="openai",
        api_key_ciphertext="stored",
        default_model="previous",
    )
    try:
        updated = await db.update_llm_provider(
            postgres,
            provider.id,
            owner=None,
            expected_updated_at=provider.updated_at,
            default_model=None,
        )
        assert updated is not None and updated.default_model is None
        assert updated.api_key_ciphertext == "stored"
        with pytest.raises(db.ProviderConflictError, match="already exists"):
            await db.create_llm_provider(postgres, owner=None, name=provider.name, dialect="openai")
        with pytest.raises(db.ProviderConflictError, match="Provider changed"):
            await db.update_llm_provider(
                postgres,
                provider.id,
                owner=None,
                expected_updated_at=provider.updated_at,
                api_key_ciphertext=None,
            )
    finally:
        await db.delete_llm_provider(postgres, provider.id, owner=None)


async def test_llm_provider_branch_env_shape_constraint(postgres):
    valid = await db.create_llm_provider(
        postgres,
        owner=None,
        name=str(uuid4()),
        dialect="neon_ai_gateway",
        credential_source="branch_env",
        base_url=None,
        api_key_ciphertext=None,
        api_key_hint=None,
    )
    try:
        assert valid.credential_source == "branch_env"
        for invalid_kwargs in (
            {"dialect": "openai", "credential_source": "branch_env"},
            {
                "dialect": "neon_ai_gateway",
                "credential_source": "branch_env",
                "base_url": "https://br-branch-123-api.ai.us-east-2.aws.neon.tech",
            },
            {
                "dialect": "neon_ai_gateway",
                "credential_source": "branch_env",
                "api_key_ciphertext": "encrypted",
            },
            {
                "dialect": "neon_ai_gateway",
                "credential_source": "branch_env",
                "api_key_hint": "nt_...1234",
            },
        ):
            with pytest.raises(IntegrityError, match="ck_llm_providers_branch_env_shape"):
                await db.create_llm_provider(
                    postgres, owner=None, name=str(uuid4()), **invalid_kwargs
                )
        for missing in (
            {"base_url": None},
            {"api_key_ciphertext": None},
            {"api_key_ciphertext": " "},
        ):
            credentials = {"base_url": "https://example.test", "api_key_ciphertext": "encrypted"}
            with pytest.raises(IntegrityError, match="ck_llm_providers_explicit_gateway"):
                await db.create_llm_provider(
                    postgres,
                    owner=None,
                    name=str(uuid4()),
                    dialect="neon_ai_gateway",
                    **(credentials | missing),
                )
    finally:
        await db.delete_llm_provider(postgres, valid.id, owner=None)


async def test_migration_0033_backfills_existing_projects(isolated_settings):
    migration_path = (
        Path(__file__).resolve().parents[1] / "alembic/versions/0033_neon_auth_tenancy.py"
    )
    spec = importlib.util.spec_from_file_location("migration_0033", migration_path)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    schema = f"tmp_0033_{uuid4().hex[:12]}"
    project_id = uuid4()
    direct_engine = create_async_engine(isolated_settings.database_direct_url)
    try:
        async with direct_engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            await connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
            await connection.execute(text("CREATE TABLE projects (id UUID PRIMARY KEY)"))
            await connection.execute(
                text("INSERT INTO projects (id) VALUES (:pid)"), {"pid": project_id}
            )

            def run_upgrade(conn):
                with Operations.context(MigrationContext.configure(conn)):
                    migration.upgrade()

            await connection.run_sync(run_upgrade)
            rows = (
                await connection.execute(
                    text("SELECT project_id, user_id, role FROM project_members")
                )
            ).all()
            assert rows == [(project_id, WORKSPACE_USER_ID, "owner")]
            with pytest.raises(IntegrityError, match="ck_project_members_user_id"):
                async with connection.begin_nested():
                    await connection.execute(
                        text(
                            "INSERT INTO project_members (project_id, user_id, role) "
                            "VALUES (:pid, 'fleet:admin-token', 'owner')"
                        ),
                        {"pid": project_id},
                    )
            with pytest.raises(IntegrityError, match="ck_project_members_role"):
                async with connection.begin_nested():
                    await connection.execute(
                        text(
                            "INSERT INTO project_members (project_id, user_id, role) "
                            "VALUES (:pid, 'neon:usr_1', 'viewer')"
                        ),
                        {"pid": project_id},
                    )
    finally:
        async with direct_engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await direct_engine.dispose()


async def test_transfer_projects_and_unclaimed_count(postgres):
    active_id = uuid4()
    archived_id = uuid4()
    running_id = uuid4()
    session_id = uuid4()
    target_user = f"neon:usr_{uuid4().hex[:8]}"

    async with postgres.begin() as connection:
        connection.add_all(
            [
                db.Project(id=active_id, name="Active"),
                db.Project(
                    id=archived_id,
                    name="Archived",
                    archived_at=await connection.scalar(text("SELECT now()")),
                ),
                db.Project(id=running_id, name="Running"),
            ]
        )
        await connection.flush()
        connection.add_all(
            [
                db.ProjectMember(project_id=active_id, user_id=WORKSPACE_USER_ID, role="owner"),
                db.ProjectMember(project_id=archived_id, user_id=WORKSPACE_USER_ID, role="owner"),
                db.ProjectMember(project_id=running_id, user_id=WORKSPACE_USER_ID, role="owner"),
                db.Session(id=session_id, project_id=running_id, title="Busy"),
            ]
        )
        await connection.flush()
        connection.add(
            db.Run(
                session_id=session_id,
                prompt="hi",
                status="running",
                project_revision=0,
                project_policy={},
            )
        )
    try:
        assert await db.count_unclaimed_workspace_projects(postgres) >= 2
        with pytest.raises(ValueError, match="must differ"):
            await db.transfer_projects(postgres, WORKSPACE_USER_ID, WORKSPACE_USER_ID)
        with pytest.raises(Exception, match="not found"):
            await db.transfer_projects(postgres, WORKSPACE_USER_ID, target_user, project_id=uuid4())
        with pytest.raises(Exception, match="active work"):
            await db.transfer_projects(
                postgres, WORKSPACE_USER_ID, target_user, project_id=running_id
            )
        # Active and archived projects transfer cleanly by ID.
        assert (
            await db.transfer_projects(
                postgres, WORKSPACE_USER_ID, target_user, project_id=active_id
            )
            == 1
        )
        assert (
            await db.transfer_projects(
                postgres, WORKSPACE_USER_ID, target_user, project_id=archived_id
            )
            == 1
        )
        async with postgres() as connection:
            owners = set(
                await connection.scalars(
                    select(db.ProjectMember.user_id).where(
                        db.ProjectMember.project_id.in_([active_id, archived_id])
                    )
                )
            )
            assert owners == {target_user}
        # Zero owned projects returns 0 without error.
        assert (
            await db.transfer_projects(postgres, f"neon:empty_{uuid4().hex[:6]}", target_user) == 0
        )
    finally:
        async with postgres.begin() as connection:
            await connection.execute(delete(db.Session).where(db.Session.id == session_id))
            await connection.execute(
                delete(db.Project).where(db.Project.id.in_([active_id, archived_id, running_id]))
            )


@pytest.mark.parametrize("waiting", ["transfer", "turn", "memory"])
async def test_work_that_waited_for_a_transfer_rechecks_ownership(postgres, waiting):
    project_id, session_id = uuid4(), uuid4()
    old, new, other = (f"neon:{name}_{uuid4().hex[:8]}" for name in ("old", "new", "other"))
    async with postgres.begin() as connection:
        connection.add(db.Project(id=project_id, name="Handoff"))
        await connection.flush()
        connection.add_all(
            [
                db.ProjectMember(project_id=project_id, user_id=old, role="owner"),
                db.Session(id=session_id, project_id=project_id, title="Thread"),
            ]
        )
    run = await db.start_run(postgres, session_id, "hi", user_id=old)
    await db.finish_run(postgres, run.id, status="completed", answer="ok")

    async def save():
        async with postgres.begin() as connection:
            await db.save_turn_memory(
                connection, session_id, run.id, user_id=old, content="Late", skill_name=None
            )

    work = {
        "transfer": lambda: db.transfer_projects(postgres, old, other),
        "turn": lambda: db.start_run(postgres, session_id, "late", user_id=old),
        "memory": save,
    }[waiting]
    task = None
    try:
        # Hold the locks and the writes of a transfer that has not committed yet.
        async with postgres.begin() as transfer:
            pid = await transfer.scalar(text("SELECT pg_backend_pid()"))
            await transfer.execute(
                select(db.Project.id).where(db.Project.id == project_id).with_for_update()
            )
            transfer.add(db.ProjectMember(project_id=project_id, user_id=new, role="owner"))
            await transfer.flush()
            await transfer.execute(
                delete(db.ProjectMember).where(
                    db.ProjectMember.project_id == project_id, db.ProjectMember.user_id == old
                )
            )
            task = asyncio.create_task(work())
            blocked = text(
                "SELECT count(*) FROM pg_stat_activity WHERE :pid = ANY(pg_blocking_pids(pid))"
            )
            async with asyncio.timeout(20):
                while not task.done():
                    async with postgres() as watcher:
                        if await watcher.scalar(blocked, {"pid": pid}):
                            break
                    await asyncio.sleep(0.05)
            assert not task.done()
        if waiting == "transfer":
            assert await task == 0
        else:
            with pytest.raises((ProjectError, db.SessionNotFoundError)):
                await task
        async with postgres() as connection:
            members = await connection.scalars(
                select(db.ProjectMember.user_id).where(db.ProjectMember.project_id == project_id)
            )
            assert list(members) == [new]
            runs = await connection.scalars(
                select(db.Run.id).where(db.Run.session_id == session_id)
            )
            assert list(runs) == [run.id]
    finally:
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        async with postgres.begin() as connection:
            await connection.execute(delete(db.Session).where(db.Session.id == session_id))
            await connection.execute(delete(db.Project).where(db.Project.id == project_id))
