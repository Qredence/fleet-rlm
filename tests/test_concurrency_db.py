"""Postgres transactions, contention, migrations and worker ownership."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, delete, func, text, update
from sqlalchemy.exc import DataError, IntegrityError
from support.workspace import call

from fleet_rlm.cli import maintenance
from fleet_rlm.db import core, models, optimize, providers, sessions
from fleet_rlm.db.knowledge import (
    get_turn_for_refinement,
    list_memories,
    recall_procedures,
    save_or_update_memory,
    save_turn_memory,
    search_memories,
)
from fleet_rlm.db.models import (
    Base,
    Memory,
    Project,
    Run,
    Session,
    SessionFactory,
    SessionNotFoundError,
    TurnConflictError,
)
from fleet_rlm.db.sessions import (
    create_session,
    finish_run,
    get_session_or_raise,
    get_session_prior_prompt,
    get_session_prior_turns,
    get_session_ui_message_page,
    reap_stale_runs,
    rebind_session_sandbox,
    reserve_session_sandbox,
    start_run,
)
from fleet_rlm.optimize import jobs as optimize_runs
from fleet_rlm.optimize.jobs import Request
from fleet_rlm.runtime import Services
from fleet_rlm.sandbox.daytona import DaytonaError


async def _make_project(postgres: SessionFactory, name: str = "Locking test") -> Project:
    project = Project(name=name)
    async with postgres.begin() as connection:
        connection.add(project)
        await connection.flush()
    return project


async def _delete_projects(postgres: SessionFactory, *project_ids: UUID) -> None:
    if not project_ids:
        return
    async with postgres.begin() as connection:
        await connection.execute(delete(Session).where(Session.project_id.in_(project_ids)))
        await connection.execute(delete(Project).where(Project.id.in_(project_ids)))


async def test_models_match_the_migrated_schema(postgres: SessionFactory) -> None:
    async with postgres() as session:
        connection = await session.connection()
        differences = await connection.run_sync(
            lambda sync: compare_metadata(MigrationContext.configure(sync), Base.metadata)
        )
    assert differences == []


async def test_a_thread_runs_one_turn_at_a_time(postgres: SessionFactory) -> None:
    project = await _make_project(postgres, "Phase 1 locking")
    session = await create_session(postgres, project_id=project.id, title="Phase 1 locking test")
    try:
        contenders = await asyncio.gather(
            start_run(postgres, session.id, "First contender"),
            start_run(postgres, session.id, "Second contender"),
            return_exceptions=True,
        )
        winners = [result for result in contenders if isinstance(result, Run)]
        conflicts = [result for result in contenders if isinstance(result, TurnConflictError)]
        assert len(winners) == len(conflicts) == 1, contenders
        cause = conflicts[0].__cause__
        assert isinstance(cause, IntegrityError)
        assert (
            getattr(getattr(cause.orig, "diag", None), "constraint_name", None)
            == "uq_runs_one_running"
        )

        root = winners[0]
        assert root.id.version == 7
        assert (await get_session_or_raise(postgres, session.id)).title == "Phase 1 locking test"
        assert root.status == "running"
        with pytest.raises(TurnConflictError):
            await start_run(postgres, session.id, "Still locked")

        parts = [
            {
                "type": "data-turn-details",
                "data": {
                    "runtime": "dspy.RLM",
                    "root_actions": 2,
                    "child_rlms": 1,
                    "sub_lm_queries": 3,
                    "completion": "submit",
                    "trace_url": "https://mlflow.test/",
                },
            },
            {"type": "text", "text": "Done"},
        ]
        assert await finish_run(
            postgres, root.id, status="completed", answer="Done", ui_parts=parts
        )
        assert (await get_session_ui_message_page(postgres, session.id))[0] == [
            {
                "id": f"{root.id}:user",
                "role": "user",
                "parts": [{"type": "text", "text": root.prompt}],
            },
            {"id": str(root.id), "role": "assistant", "parts": parts},
        ]
        (prior,) = await get_session_prior_turns(postgres, session.id, max_turns=1, max_chars=100)
        assert prior["assistant"] == "Done"
        assert prior["runtime"] == (
            "dspy.RLM, 2 root actions, 1 child RLMs started, "
            "3 sub-LM queries launched. Completion: submit."
        )
        (excerpt,) = await get_session_prior_turns(postgres, session.id, max_turns=1, max_chars=1)
        assert excerpt["user_excerpt"] == root.prompt[:1]
        assert "user" not in excerpt
        assert excerpt["user_run_id"] == str(root.id)
        assert await get_session_prior_prompt(postgres, session.id, root.id) == root.prompt
        with pytest.raises(ValueError, match="unavailable"):
            await get_session_prior_prompt(postgres, uuid4(), root.id)
        next_root = await start_run(postgres, session.id, "Next turn")
        assert next_root.id != root.id
        assert next_root.status == "running"
        binary_output = "PDF stream\x00bytes and literal " + r"\u0000"
        visible = binary_output.replace("\x00", "␀")
        assert await finish_run(
            postgres,
            next_root.id,
            status="completed",
            answer=binary_output,
            ui_parts=[{"type": "text", "text": binary_output}],
        )
        assert (await get_session_ui_message_page(postgres, session.id))[0][-1]["parts"] == [
            {"type": "text", "text": visible}
        ]
        await start_run(postgres, session.id, "After binary output")

    finally:
        await _delete_projects(postgres, project.id)


@pytest.mark.parametrize("status", ["failed", "cancelled"])
async def test_a_turn_ends_once(postgres: SessionFactory, status) -> None:
    project = await _make_project(postgres, "Turn ends once")
    session = await create_session(postgres, project_id=project.id)
    try:
        run = await start_run(postgres, session.id, "Stop halfway")
        with pytest.raises(DataError):
            await finish_run(postgres, run.id, status=status, ui_parts=[{"\x00": 1}])
        async with postgres() as connection:
            assert (await connection.get_one(Run, run.id)).status == "running"

        parts = [{"type": "text", "text": "Partial result"}]
        assert await finish_run(postgres, run.id, status=status, ui_parts=parts)
        assert not await finish_run(postgres, run.id, status="completed", answer="Too late")
        async with postgres() as connection:
            settled = await connection.get_one(Run, run.id)
        assert (settled.status, settled.answer, settled.ui_parts) == (status, None, parts)
        assert settled.finished_at is not None
    finally:
        await _delete_projects(postgres, project.id)


async def test_reap_stale_runs_session_scoped_and_global(postgres: SessionFactory) -> None:
    project = await _make_project(postgres, "Reap stale")
    session_a = await create_session(postgres, project_id=project.id, title="Reap test A")
    session_b = await create_session(postgres, project_id=project.id, title="Reap test B")

    async def age(*runs: Run) -> None:
        async with postgres.begin() as connection:
            await connection.execute(
                update(Run)
                .where(Run.id.in_([run.id for run in runs]))
                .values(created_at=func.now() - timedelta(seconds=600))
            )

    async def reload(run: Run) -> Run:
        async with postgres() as connection:
            return await connection.get_one(Run, run.id)

    try:
        run_a = await start_run(postgres, session_a.id, "Stale turn A")
        vm_a = f"vm-{uuid4().hex}"
        await rebind_session_sandbox(postgres, session_a.id, vm_a, owner_run_id=run_a.id)
        run_b = await start_run(postgres, session_b.id, "Stale turn B")
        await age(run_a, run_b)

        assert await reap_stale_runs(postgres, 300, session_id=session_a.id) == 1
        retiring = await get_session_or_raise(postgres, session_a.id)
        assert retiring.daytona_sandbox_id == vm_a and retiring.sandbox_needs_cleanup
        with pytest.raises(TurnConflictError, match="active turn"):
            await rebind_session_sandbox(
                postgres, session_a.id, f"vm-{uuid4().hex}", expected=vm_a, owner_run_id=run_a.id
            )
        expired = await reload(run_a)
        assert (expired.status, expired.error) == ("failed", "Run expired")
        assert expired.finished_at is not None
        assert (await reload(run_b)).status == "running"

        # The thread is free again, and a fresh turn in it survives the next sweep.
        fresh = await start_run(postgres, session_a.id, "Fresh turn A")
        new_vm = f"vm-{uuid4().hex}"
        assert await rebind_session_sandbox(
            postgres, session_a.id, new_vm, expected=vm_a, owner_run_id=fresh.id
        ) == (new_vm, True)
        assert not (await get_session_or_raise(postgres, session_a.id)).sandbox_needs_cleanup

        assert await reap_stale_runs(postgres, 300) >= 1
        assert (await reload(run_b)).status == "failed"
        assert (await reload(fresh)).status == "running"
    finally:
        await _delete_projects(postgres, project.id)


async def test_rebind_session_sandbox(postgres: SessionFactory) -> None:
    project = await _make_project(postgres, "Rebind sandbox")
    session_single = await create_session(
        postgres, project_id=project.id, title="Sandbox single bind"
    )
    session_race = await create_session(postgres, project_id=project.id, title="Sandbox race bind")
    try:
        with pytest.raises(SessionNotFoundError):
            await rebind_session_sandbox(postgres, uuid4(), f"sb-missing-{uuid4().hex}")

        single_id = f"sb-single-{uuid4().hex}"
        bound_id, won = await rebind_session_sandbox(postgres, session_single.id, single_id)
        assert (bound_id, won) == (single_id, True)
        assert (
            await get_session_or_raise(postgres, session_single.id)
        ).daytona_sandbox_id == single_id

        original = await start_run(postgres, session_single.id, "Reserve replacement")
        name, recovering = await reserve_session_sandbox(
            postgres, session_single.id, original.id, expected=single_id
        )
        assert not recovering
        finished = await finish_run(
            postgres, original.id, status="failed", retire_sandbox_id=single_id
        )
        assert finished
        fenced = await get_session_or_raise(postgres, session_single.id)
        assert fenced.sandbox_needs_cleanup and fenced.pending_sandbox_name == name
        retry = await start_run(postgres, session_single.id, "Recover replacement")
        resumed = await reserve_session_sandbox(
            postgres, session_single.id, retry.id, expected=single_id
        )
        assert resumed == (name, True)
        rebound = await rebind_session_sandbox(
            postgres,
            session_single.id,
            "test-recovered-" + retry.id.hex,
            expected=single_id,
            owner_run_id=retry.id,
            allocation_name=name,
        )
        assert rebound[1]
        active = await get_session_or_raise(postgres, session_single.id)
        assert not active.sandbox_needs_cleanup and active.pending_sandbox_name is None

        sb_a = f"sb-race-a-{uuid4().hex}"
        sb_b = f"sb-race-b-{uuid4().hex}"
        results = await asyncio.gather(
            rebind_session_sandbox(postgres, session_race.id, sb_a),
            rebind_session_sandbox(postgres, session_race.id, sb_b),
        )
        winners = [item for item in results if item[1]]
        losers = [item for item in results if not item[1]]
        assert len(winners) == len(losers) == 1
        winning_id = winners[0][0]
        assert winning_id in {sb_a, sb_b}
        assert losers[0] == (winning_id, False)
        assert (
            await get_session_or_raise(postgres, session_race.id)
        ).daytona_sandbox_id == winning_id

        follow_up_id, follow_up_won = await rebind_session_sandbox(
            postgres, session_race.id, f"sb-race-c-{uuid4().hex}"
        )
        assert (follow_up_id, follow_up_won) == (winning_id, False)
        replacement_id = f"sb-replacement-{uuid4().hex}"
        assert await rebind_session_sandbox(
            postgres, session_race.id, replacement_id, expected=winning_id
        ) == (replacement_id, True)
        assert await rebind_session_sandbox(
            postgres, session_race.id, None, expected=winning_id
        ) == (
            replacement_id,
            False,
        )
    finally:
        await _delete_projects(postgres, project.id)


async def test_review_memories_search_scope_and_keyset(postgres: SessionFactory) -> None:
    project = await _make_project(postgres, "Memory review")
    session = await create_session(postgres, project_id=project.id, title="Memory review")
    other = await create_session(postgres, project_id=project.id, title="Other memory review")
    token = f"orbit{uuid4().hex[:8]}"
    try:
        global_fact = Memory(
            kind="fact",
            scope="global",
            content=f"{token} global fact",
            approved=True,
        )
        async with postgres.begin() as connection:
            connection.add(global_fact)
        fact = await call(
            postgres,
            save_or_update_memory,
            project_id=project.id,
            session_id=session.id,
            content=f"{token} source fact",
            approved=False,
        )
        procedures = []
        for scope in ("global", "session", "session"):
            run = await start_run(postgres, session.id, "Memory review source")
            assert await finish_run(postgres, run.id, status="completed")
            memory = await call(
                postgres,
                save_turn_memory,
                session.id,
                run.id,
                content=f"{token} calibration procedure",
                skill_name=None,
            )
            async with postgres.begin() as connection:
                await connection.execute(
                    update(Memory)
                    .where(Memory.id == memory.id)
                    .values(
                        scope=scope,
                        session_id=session.id if scope == "session" else None,
                        approved=True,
                    )
                )
            procedures.append(memory)
        promoted, local, latest = procedures
        async with postgres() as connection:
            rows = await list_memories(
                connection,
                scope="global",
                q=token,
            )
            assert {row.id for row in rows} == {promoted.id, global_fact.id}

            rows = await list_memories(
                connection,
                session_id=session.id,
                scope="global",
                kind="procedure",
                approved=True,
            )
            assert [(row.id, row.origin_session_id) for row in rows] == [(promoted.id, session.id)]
            assert not await list_memories(
                connection,
                session_id=other.id,
                scope="global",
            )
            rows = await list_memories(
                connection,
                session_id=session.id,
                scope="session",
                kind="procedure",
                q=f'{token} "calibration procedure"',
            )
            assert [row.id for row in rows] == sorted([local.id, latest.id], reverse=True)
            assert not await list_memories(
                connection,
                q=f"{token} absent{uuid4().hex}",
            )

            first = await list_memories(
                connection,
                session_id=session.id,
                limit=2,
            )
            assert [row.id for row in first] == [latest.id, local.id]

        # A cursor remains useful even when its anchor row has been removed.
        async with postgres.begin() as connection:
            await connection.execute(delete(Memory).where(Memory.id == local.id))
        async with postgres() as connection:
            rest = await list_memories(
                connection,
                session_id=session.id,
                before_id=local.id,
                limit=2,
            )
            assert [row.id for row in rest] == [promoted.id, fact.id]
            assert not await list_memories(
                connection,
                session_id=session.id,
                before_id=fact.id,
            )
            assert [
                row.id
                for row in await list_memories(
                    connection,
                    memory_id=promoted.id,
                )
            ] == [promoted.id]

        # A thread pending deletion hides session-scoped items, keeping project/global ones.
        async with postgres.begin() as connection:
            await connection.execute(
                update(Session).where(Session.id == session.id).values(deleting=True)
            )
        async with postgres() as connection:
            rows = await list_memories(
                connection,
                session_id=session.id,
            )
            assert [row.id for row in rows] == [promoted.id, fact.id]
            assert not await list_memories(
                connection,
                memory_id=latest.id,
            )
            rows = await list_memories(
                connection,
                scope="global",
                q=token,
            )
            assert {row.id for row in rows} == {global_fact.id, promoted.id}
    finally:
        async with postgres.begin() as connection:
            await connection.execute(delete(Memory).where(Memory.content.startswith(token)))
        await _delete_projects(postgres, project.id)


async def test_procedure_recall_requires_approval_scope_and_context(
    postgres: SessionFactory,
) -> None:
    project_a = await _make_project(postgres, "Procedure recall A")
    project_b = await _make_project(postgres, "Procedure recall B")
    session = await create_session(postgres, project_id=project_a.id, title="Procedure recall")
    shared = []
    try:
        other = await create_session(
            postgres,
            project_id=project_b.id,
            title="Cross-project procedure recall",
        )
        typed = await start_run(postgres, session.id, "Compare web citations")
        assert await finish_run(postgres, typed.id, status="completed")
        generic = await start_run(postgres, session.id, "Verify migration revisions")
        assert await finish_run(postgres, generic.id, status="completed")
        assert await call(postgres, get_turn_for_refinement, other.id, typed.id) is None
        procedure_query = f"Narrow the source after a truncated extract {uuid4().hex}"

        targeted, duplicate = await asyncio.gather(
            *(
                call(
                    postgres,
                    save_turn_memory,
                    session.id,
                    typed.id,
                    content=procedure_query,
                    skill_name="web-research",
                    suggested_scope="global",
                )
                for _ in range(2)
            )
        )
        assert targeted.id == duplicate.id and targeted.approved is False
        assert targeted.scope == "session" and targeted.suggested_scope == "global"
        source = await call(postgres, get_turn_for_refinement, session.id, typed.id)
        assert source is not None and source[1] is not None and source[1].id == targeted.id
        query = f"Verify migration revisions {uuid4().hex}"
        general = await call(
            postgres,
            save_turn_memory,
            session.id,
            generic.id,
            content=f"{query} before deploying.",
            skill_name=None,
        )
        shared.extend([targeted.id, general.id])
        assert (
            await call(
                postgres, recall_procedures, session.id, query, ["web-research"], project_a.id
            )
            == []
        )
        async with postgres.begin() as connection:
            await connection.execute(
                update(Memory).where(Memory.session_id == session.id).values(approved=True)
            )
        recalled = await call(
            postgres, recall_procedures, session.id, query, ["web-research"], project_a.id
        )
        assert [memory.id for memory in recalled] == [targeted.id, general.id]
        recalled = await call(
            postgres, recall_procedures, session.id, query, ["xlsx"], project_a.id
        )
        assert [memory.id for memory in recalled] == [general.id]
        assert targeted.id not in {
            memory.id
            for memory in await call(
                postgres,
                recall_procedures,
                other.id,
                procedure_query,
                ["web-research"],
                project_b.id,
            )
        }

        facts = await call(
            postgres, search_memories, query, project_id=project_a.id, include_unapproved=True
        )
        assert general.id not in {memory.id for memory in facts}
        with pytest.raises(LookupError):
            await call(
                postgres,
                save_or_update_memory,
                project_id=project_a.id,
                session_id=session.id,
                content="Attempted fact update",
                memory_id=targeted.id,
            )
        async with postgres.begin() as connection:
            await connection.execute(
                update(Memory)
                .where(Memory.id == targeted.id)
                .values(scope="global", session_id=None)
            )
        recalled = await call(
            postgres, recall_procedures, other.id, procedure_query, ["web-research"], project_b.id
        )
        assert recalled[0].id == targeted.id and recalled[0].origin_session_id == session.id
        assert recalled[0].origin_run_id == typed.id
        for task, skills in (
            (procedure_query, []),
            (procedure_query, ["xlsx"]),
            ("Count wild orchid species", ["web-research"]),
        ):
            assert targeted.id not in {
                memory.id
                for memory in await call(
                    postgres, recall_procedures, other.id, task, skills, project_b.id
                )
            }
        recalled = await call(
            postgres,
            recall_procedures,
            session.id,
            f"{query} {procedure_query}",
            ["web-research"],
            project_a.id,
        )
        assert [memory.id for memory in recalled] == [general.id, targeted.id]
        assert targeted.id not in {
            memory.id
            for memory in await call(
                postgres,
                search_memories,
                procedure_query,
                project_id=project_b.id,
                include_global=True,
            )
        }
        async with postgres.begin() as connection:
            await connection.execute(
                update(Memory).where(Memory.id == targeted.id).values(approved=False)
            )
        assert targeted.id not in {
            memory.id
            for memory in await call(
                postgres,
                recall_procedures,
                other.id,
                procedure_query,
                ["web-research"],
                project_b.id,
            )
        }
        async with postgres.begin() as connection:
            await connection.execute(
                update(Memory)
                .where(Memory.id == general.id)
                .values(scope="global", session_id=None)
            )
        recalled = await call(postgres, recall_procedures, other.id, query, [], project_b.id)
        assert recalled[0].id == general.id
        async with postgres.begin() as connection:
            await connection.execute(
                update(Memory).where(Memory.id == targeted.id).values(approved=True)
            )
            await connection.execute(delete(Session).where(Session.id == session.id))
        # Deleting a thread keeps the procedures it shared with every thread.
        recalled = await call(postgres, recall_procedures, other.id, query, [], project_b.id)
        assert recalled[0].id == general.id
        assert recalled[0].origin_session_id is None and recalled[0].origin_run_id is None
    finally:
        async with postgres.begin() as connection:
            await connection.execute(delete(Memory).where(Memory.id.in_(shared)))
        await _delete_projects(postgres, project_a.id, project_b.id)


async def test_resume_session_deletes_is_bounded_and_retryable(
    postgres, isolated_settings, monkeypatch
):
    project = models.Project(name="Maintenance deletes")
    async with postgres.begin() as connection:
        connection.add(project)
        await connection.flush()
    healthy = await sessions.create_session(
        postgres, project_id=project.id, title="Interrupted delete"
    )
    flaky = await sessions.create_session(
        postgres, project_id=project.id, title="Provider still failing"
    )
    queued = await sessions.create_session(postgres, project_id=project.id, title="Next pass")
    neighbor = await sessions.create_session(postgres, project_id=project.id, title="Neighbor")
    marked = [healthy.id, flaky.id, queued.id]
    # Oldest first, ahead of any rows that other tests left marked.
    async with postgres.begin() as connection:
        for index, session_id in enumerate(marked):
            await connection.execute(
                update(models.Session)
                .where(models.Session.id == session_id)
                .values(
                    deleting=True,
                    daytona_sandbox_id=f"sb-{session_id}",
                    updated_at=datetime(2000, 1, 1, index, tzinfo=UTC),
                )
            )
        await connection.execute(
            update(models.Session)
            .where(models.Session.id == neighbor.id)
            .values(daytona_sandbox_id=f"sb-{neighbor.id}")
        )

    failing = {f"sb-{flaky.id}"}
    deleted_vms: list[str] = []

    async def delete_vm(sandbox_id, *, timeout):
        if sandbox_id in failing:
            raise DaytonaError("Daytona did not confirm deletion")
        deleted_vms.append(sandbox_id)

    daytona = SimpleNamespace(v2=SimpleNamespace(delete=delete_vm))
    storage = SimpleNamespace(delete=AsyncMock())
    runtime = Services(isolated_settings, postgres, daytona, storage)  # type: ignore[arg-type]
    try:
        first = await maintenance.resume_session_deletes(runtime, limit=2)
        assert first.completed == [str(healthy.id)]
        assert first.failed == [{"session_id": str(flaky.id), "error": "DaytonaError"}]
        assert first.deferred >= 1
        assert deleted_vms == [f"sb-{healthy.id}"]
        # An unconfirmed VM deletion keeps the row and its files.
        async with postgres() as connection:
            assert await connection.get(models.Session, healthy.id) is None
            assert (await connection.get(models.Session, flaky.id)).deleting is True
            assert (await connection.get(models.Session, neighbor.id)).deleting is False

        failing.clear()
        second = await maintenance.resume_session_deletes(runtime, limit=2)
        assert second.completed == [str(flaky.id), str(queued.id)]
        assert second.failed == []
        # The completed session is not visited again, and the neighbor is never touched.
        assert deleted_vms == [f"sb-{session_id}" for session_id in marked]
        async with postgres() as connection:
            assert (await connection.get(models.Session, neighbor.id)).deleting is False
    finally:
        async with postgres.begin() as connection:
            await connection.execute(
                delete(models.Session).where(models.Session.id.in_([*marked, neighbor.id]))
            )
            await connection.execute(delete(models.Project).where(models.Project.id == project.id))


async def test_schema_revision_check():
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    scripts = ScriptDirectory.from_config(config)
    (head,) = scripts.get_heads()
    previous = "0032_neon_ai_gateway"  # A revision from before the baseline.
    database = create_engine("sqlite://")

    @asynccontextmanager
    async def connect():
        with database.connect() as connection:
            yield SimpleNamespace(run_sync=AsyncMock(side_effect=lambda fn: fn(connection)))

    engine = SimpleNamespace(connect=connect)
    try:
        with pytest.raises(RuntimeError, match="current: none"):
            await core.check_schema_revision(engine)
        with database.begin() as connection:
            connection.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32))"))
            connection.execute(
                text("INSERT INTO alembic_version VALUES (:revision)"), {"revision": previous}
            )
        with pytest.raises(RuntimeError, match=f"current: {previous}; expected: {head}"):
            await core.check_schema_revision(engine)
        with database.begin() as connection:
            connection.execute(
                text("UPDATE alembic_version SET version_num = :revision"), {"revision": head}
            )
        await core.check_schema_revision(engine)
    finally:
        database.dispose()


async def test_partial_provider_update_preserves_credentials_and_fences_old_versions(postgres):
    provider = await providers.create_llm_provider(
        postgres,
        name=str(uuid4()),
        dialect="openai",
        api_key_ciphertext="stored",
        default_model="previous",
    )
    try:
        updated = await providers.update_llm_provider(
            postgres,
            provider.id,
            expected_updated_at=provider.updated_at,
            default_model=None,
        )
        assert updated is not None and updated.default_model is None
        assert updated.api_key_ciphertext == "stored"
        with pytest.raises(models.ProviderConflictError, match="already exists"):
            await providers.create_llm_provider(postgres, name=provider.name, dialect="openai")
        with pytest.raises(models.ProviderConflictError, match="Provider changed"):
            await providers.update_llm_provider(
                postgres,
                provider.id,
                expected_updated_at=provider.updated_at,
                api_key_ciphertext=None,
            )
    finally:
        await providers.delete_llm_provider(postgres, provider.id)


async def test_llm_provider_branch_env_shape_constraint(postgres):
    valid = await providers.create_llm_provider(
        postgres,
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
                await providers.create_llm_provider(postgres, name=str(uuid4()), **invalid_kwargs)
        for missing in (
            {"base_url": None},
            {"api_key_ciphertext": None},
            {"api_key_ciphertext": " "},
        ):
            credentials = {"base_url": "https://example.test", "api_key_ciphertext": "encrypted"}
            with pytest.raises(IntegrityError, match="ck_llm_providers_explicit_gateway"):
                await providers.create_llm_provider(
                    postgres,
                    name=str(uuid4()),
                    dialect="neon_ai_gateway",
                    **(credentials | missing),
                )
    finally:
        await providers.delete_llm_provider(postgres, valid.id)


async def test_concurrent_workspace_settings_edits_preserve_separate_fields(
    postgres: SessionFactory,
) -> None:
    saved = await providers.get_workspace_settings_overrides(postgres)
    try:
        await providers.reset_workspace_settings_overrides(postgres)
        await asyncio.gather(
            providers.update_workspace_settings_overrides(postgres, {"rlm_max_iters": 9}),
            providers.update_workspace_settings_overrides(postgres, {"history_max_turns": 6}),
        )
        assert await providers.get_workspace_settings_overrides(postgres) == {
            "rlm_max_iters": 9,
            "history_max_turns": 6,
        }
        await asyncio.gather(
            providers.update_workspace_settings_overrides(postgres, {"rlm_max_depth": 3}),
            providers.update_workspace_settings_overrides(postgres, {"history_max_turns": None}),
        )
        assert await providers.get_workspace_settings_overrides(postgres) == {
            "rlm_max_iters": 9,
            "rlm_max_depth": 3,
        }
    finally:
        await providers.reset_workspace_settings_overrides(postgres)
        if saved:
            await providers.update_workspace_settings_overrides(postgres, saved)


@pytest.fixture
async def runs(postgres):
    async def clear():
        async with postgres.begin() as session:
            await session.execute(delete(models.OptimizationRun))

    await clear()
    yield postgres
    await clear()


def _saved_run(**values) -> models.OptimizationRun:
    return models.OptimizationRun(
        **{"program": "memory", "kind": "optimize", "dataset": "d", "settings": {}} | values
    )


async def _start(postgres, **values):
    async with postgres.begin() as session:
        return await optimize.start_optimization(session, _saved_run(**values))


async def test_one_run_at_a_time(runs, isolated_settings):
    request = Request(program="memory", kind="evaluate", rows=[{"task": "x"}])
    started = await asyncio.gather(
        *(optimize_runs.start(runs, isolated_settings, request) for _ in range(3)),
        return_exceptions=True,
    )
    [(run_id, job)] = [item for item in started if isinstance(item, tuple)]
    assert sum(isinstance(item, models.OptimizationBusyError) for item in started) == 2
    assert job.rows == request.rows and job.state is None

    # A run that stopped answering gives up its place.
    async with runs.begin() as session:
        await session.execute(
            update(models.OptimizationRun).values(heartbeat_at=func.now() - timedelta(minutes=2))
        )
    second = await _start(runs, program="agent")
    async with runs() as session:
        silent = await session.get_one(models.OptimizationRun, run_id)
        assert silent.status == "failed" and silent.finished_at
        assert silent.settings == {"model": isolated_settings.decision_model, "version": None}
        assert (await session.get_one(models.OptimizationRun, second)).status == "running"


async def test_a_cancelled_run_keeps_its_status(runs):
    run_id = await _start(runs)
    async with runs.begin() as session:
        assert await optimize.save_optimization_progress(session, run_id, {"cases": 1})
        assert await optimize.finish_optimization(session, run_id, "cancelled")
    async with runs.begin() as session:
        assert not await optimize.save_optimization_progress(session, run_id, {"cases": 2})
        assert not await optimize.finish_optimization(session, run_id, "completed", state={})
    async with runs() as session:
        run = await session.get_one(models.OptimizationRun, run_id)
        assert (run.status, run.progress) == ("cancelled", {"cases": 1})


async def test_a_program_has_one_active_version(runs):
    versions = []
    for number in (1, 2):
        versions.append(await _start(runs))
        async with runs.begin() as session:
            outcome = {"cases": [{"task": "NUL \x00"}], "state": {"v": number}}
            await optimize.finish_optimization(session, versions[-1], "completed", **outcome)
    first, second = versions

    async def use(run_id):
        async with runs.begin() as session:
            return await optimize.use_version(session, "memory", run_id)

    async def active():
        async with runs() as session:
            return await optimize.active_versions(session, "memory", "agent")

    assert await active() == {}
    assert await use(first) and await active() == {"memory": {"v": 1}}
    assert await use(second) and await active() == {"memory": {"v": 2}}
    # The table itself allows one version per program, and only from a finished run.
    row = update(models.OptimizationRun).values(active=True)
    for run_id, rule in (
        (first, "optimization_runs_one_active"),
        (await _start(runs), "optimization_runs_check"),
    ):
        with pytest.raises(IntegrityError, match=rule):
            async with runs.begin() as session:
                await session.execute(row.where(models.OptimizationRun.id == run_id))
    assert await use(None) and await active() == {}
