"""Postgres transactions, contention, migrations and worker ownership."""

from __future__ import annotations

import asyncio
import importlib.util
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
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import create_engine, delete, func, select, text, update
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine
from support.workspace import UserDaytona, call

from fleet_rlm import (
    accounts,
    db,
    llm,
    maintenance,
    optimize_runs,
)
from fleet_rlm.config import WORKSPACE_USER_ID
from fleet_rlm.db import (
    Base,
    Memory,
    Project,
    ProjectMember,
    Run,
    Session,
    SessionFactory,
    SessionNotFoundError,
    TurnConflictError,
    create_session,
    finish_run,
    get_session_or_raise,
    get_session_prior_prompt,
    get_session_prior_turns,
    get_session_ui_message_page,
    get_turn_for_refinement,
    list_memories,
    reap_stale_runs,
    rebind_session_sandbox,
    recall_procedures,
    reserve_session_sandbox,
    save_or_update_memory,
    save_turn_memory,
    search_memories,
    start_run,
)
from fleet_rlm.db.projects import ProjectError
from fleet_rlm.interpreter import DaytonaError
from fleet_rlm.optimize_runs import Request
from fleet_rlm.runtime import Services


async def _make_project(
    postgres: SessionFactory, name: str = "Locking test", *, user_id: str = WORKSPACE_USER_ID
) -> Project:
    project = Project(name=name)
    async with postgres.begin() as connection:
        connection.add(project)
        await connection.flush()
        connection.add(ProjectMember(project_id=project.id, user_id=user_id, role="owner"))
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
    session = await create_session(
        postgres, project_id=project.id, user_id=WORKSPACE_USER_ID, title="Phase 1 locking test"
    )
    try:
        contenders = await asyncio.gather(
            start_run(postgres, session.id, "First contender", user_id=WORKSPACE_USER_ID),
            start_run(postgres, session.id, "Second contender", user_id=WORKSPACE_USER_ID),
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
        assert (
            await get_session_or_raise(postgres, session.id, user_id=WORKSPACE_USER_ID)
        ).title == "Phase 1 locking test"
        assert root.status == "running"
        with pytest.raises(TurnConflictError):
            await start_run(postgres, session.id, "Still locked", user_id=WORKSPACE_USER_ID)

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
        next_root = await start_run(postgres, session.id, "Next turn", user_id=WORKSPACE_USER_ID)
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
        await start_run(postgres, session.id, "After binary output", user_id=WORKSPACE_USER_ID)

    finally:
        await _delete_projects(postgres, project.id)


@pytest.mark.parametrize("status", ["failed", "cancelled"])
async def test_a_turn_ends_once(postgres: SessionFactory, status) -> None:
    project = await _make_project(postgres, "Turn ends once")
    session = await create_session(postgres, project_id=project.id, user_id=WORKSPACE_USER_ID)
    try:
        run = await start_run(postgres, session.id, "Stop halfway", user_id=WORKSPACE_USER_ID)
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
    session_a = await create_session(
        postgres, project_id=project.id, user_id=WORKSPACE_USER_ID, title="Reap test A"
    )
    session_b = await create_session(
        postgres, project_id=project.id, user_id=WORKSPACE_USER_ID, title="Reap test B"
    )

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
        run_a = await start_run(postgres, session_a.id, "Stale turn A", user_id=WORKSPACE_USER_ID)
        vm_a = f"vm-{uuid4().hex}"
        await rebind_session_sandbox(postgres, session_a.id, vm_a, owner_run_id=run_a.id)
        run_b = await start_run(postgres, session_b.id, "Stale turn B", user_id=WORKSPACE_USER_ID)
        await age(run_a, run_b)

        assert await reap_stale_runs(postgres, 300, session_id=session_a.id) == 1
        retiring = await get_session_or_raise(postgres, session_a.id, user_id=WORKSPACE_USER_ID)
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
        fresh = await start_run(postgres, session_a.id, "Fresh turn A", user_id=WORKSPACE_USER_ID)
        new_vm = f"vm-{uuid4().hex}"
        assert await rebind_session_sandbox(
            postgres, session_a.id, new_vm, expected=vm_a, owner_run_id=fresh.id
        ) == (new_vm, True)
        assert not (
            await get_session_or_raise(postgres, session_a.id, user_id=WORKSPACE_USER_ID)
        ).sandbox_needs_cleanup

        assert await reap_stale_runs(postgres, 300) >= 1
        assert (await reload(run_b)).status == "failed"
        assert (await reload(fresh)).status == "running"
    finally:
        await _delete_projects(postgres, project.id)


async def test_rebind_session_sandbox(postgres: SessionFactory) -> None:
    project = await _make_project(postgres, "Rebind sandbox")
    session_single = await create_session(
        postgres, project_id=project.id, user_id=WORKSPACE_USER_ID, title="Sandbox single bind"
    )
    session_race = await create_session(
        postgres, project_id=project.id, user_id=WORKSPACE_USER_ID, title="Sandbox race bind"
    )
    try:
        with pytest.raises(SessionNotFoundError):
            await rebind_session_sandbox(postgres, uuid4(), f"sb-missing-{uuid4().hex}")

        single_id = f"sb-single-{uuid4().hex}"
        bound_id, won = await rebind_session_sandbox(postgres, session_single.id, single_id)
        assert (bound_id, won) == (single_id, True)
        assert (
            await get_session_or_raise(postgres, session_single.id, user_id=WORKSPACE_USER_ID)
        ).daytona_sandbox_id == single_id

        original = await start_run(
            postgres, session_single.id, "Reserve replacement", user_id=WORKSPACE_USER_ID
        )
        name, recovering = await reserve_session_sandbox(
            postgres, session_single.id, original.id, expected=single_id, sandbox_user_id=None
        )
        assert not recovering
        finished = await finish_run(
            postgres, original.id, status="failed", retire_sandbox_id=single_id
        )
        assert finished
        fenced = await get_session_or_raise(postgres, session_single.id, user_id=WORKSPACE_USER_ID)
        assert fenced.sandbox_needs_cleanup and fenced.pending_sandbox_name == name
        retry = await start_run(
            postgres, session_single.id, "Recover replacement", user_id=WORKSPACE_USER_ID
        )
        resumed = await reserve_session_sandbox(
            postgres, session_single.id, retry.id, expected=single_id, sandbox_user_id=None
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
        active = await get_session_or_raise(postgres, session_single.id, user_id=WORKSPACE_USER_ID)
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
            await get_session_or_raise(postgres, session_race.id, user_id=WORKSPACE_USER_ID)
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
    session = await create_session(
        postgres, project_id=project.id, user_id=WORKSPACE_USER_ID, title="Memory review"
    )
    other = await create_session(
        postgres, project_id=project.id, user_id=WORKSPACE_USER_ID, title="Other memory review"
    )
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
            run = await start_run(
                postgres, session.id, "Memory review source", user_id=WORKSPACE_USER_ID
            )
            assert await finish_run(postgres, run.id, status="completed")
            memory = await call(
                postgres,
                save_turn_memory,
                session.id,
                run.id,
                user_id=WORKSPACE_USER_ID,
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
                user_id=WORKSPACE_USER_ID,
                is_admin=True,
                scope="global",
                q=token,
            )
            assert {row.id for row in rows} == {promoted.id, global_fact.id}

            rows = await list_memories(
                connection,
                user_id=WORKSPACE_USER_ID,
                is_admin=True,
                session_id=session.id,
                scope="global",
                kind="procedure",
                approved=True,
            )
            assert [(row.id, row.origin_session_id) for row in rows] == [(promoted.id, session.id)]
            assert not await list_memories(
                connection,
                user_id=WORKSPACE_USER_ID,
                is_admin=True,
                session_id=other.id,
                scope="global",
            )
            rows = await list_memories(
                connection,
                user_id=WORKSPACE_USER_ID,
                is_admin=True,
                session_id=session.id,
                scope="session",
                kind="procedure",
                q=f'{token} "calibration procedure"',
            )
            assert [row.id for row in rows] == sorted([local.id, latest.id], reverse=True)
            assert not await list_memories(
                connection,
                user_id=WORKSPACE_USER_ID,
                is_admin=True,
                q=f"{token} absent{uuid4().hex}",
            )

            first = await list_memories(
                connection,
                user_id=WORKSPACE_USER_ID,
                is_admin=True,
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
                user_id=WORKSPACE_USER_ID,
                is_admin=True,
                session_id=session.id,
                before_id=local.id,
                limit=2,
            )
            assert [row.id for row in rest] == [promoted.id, fact.id]
            assert not await list_memories(
                connection,
                user_id=WORKSPACE_USER_ID,
                is_admin=True,
                session_id=session.id,
                before_id=fact.id,
            )
            assert [
                row.id
                for row in await list_memories(
                    connection,
                    user_id=WORKSPACE_USER_ID,
                    is_admin=True,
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
                user_id=WORKSPACE_USER_ID,
                is_admin=True,
                session_id=session.id,
            )
            assert [row.id for row in rows] == [promoted.id, fact.id]
            assert not await list_memories(
                connection,
                user_id=WORKSPACE_USER_ID,
                is_admin=True,
                memory_id=latest.id,
            )
            rows = await list_memories(
                connection,
                user_id=WORKSPACE_USER_ID,
                is_admin=True,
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
    session = await create_session(
        postgres, project_id=project_a.id, user_id=WORKSPACE_USER_ID, title="Procedure recall"
    )
    shared = []
    try:
        other = await create_session(
            postgres,
            project_id=project_b.id,
            user_id=WORKSPACE_USER_ID,
            title="Cross-project procedure recall",
        )
        typed = await start_run(
            postgres, session.id, "Compare web citations", user_id=WORKSPACE_USER_ID
        )
        assert await finish_run(postgres, typed.id, status="completed")
        generic = await start_run(
            postgres, session.id, "Verify migration revisions", user_id=WORKSPACE_USER_ID
        )
        assert await finish_run(postgres, generic.id, status="completed")
        assert (
            await call(
                postgres, get_turn_for_refinement, other.id, typed.id, user_id=WORKSPACE_USER_ID
            )
            is None
        )
        procedure_query = f"Narrow the source after a truncated extract {uuid4().hex}"

        targeted, duplicate = await asyncio.gather(
            *(
                call(
                    postgres,
                    save_turn_memory,
                    session.id,
                    typed.id,
                    user_id=WORKSPACE_USER_ID,
                    content=procedure_query,
                    skill_name="web-research",
                    suggested_scope="global",
                )
                for _ in range(2)
            )
        )
        assert targeted.id == duplicate.id and targeted.approved is False
        assert targeted.scope == "session" and targeted.suggested_scope == "global"
        source = await call(
            postgres, get_turn_for_refinement, session.id, typed.id, user_id=WORKSPACE_USER_ID
        )
        assert source is not None and source[1] is not None and source[1].id == targeted.id
        query = f"Verify migration revisions {uuid4().hex}"
        general = await call(
            postgres,
            save_turn_memory,
            session.id,
            generic.id,
            user_id=WORKSPACE_USER_ID,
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
    project = db.Project(name="Maintenance deletes")
    async with postgres.begin() as connection:
        connection.add(project)
        await connection.flush()
        connection.add(
            db.ProjectMember(project_id=project.id, user_id=WORKSPACE_USER_ID, role="owner")
        )
    healthy = await db.create_session(
        postgres, project_id=project.id, user_id=WORKSPACE_USER_ID, title="Interrupted delete"
    )
    flaky = await db.create_session(
        postgres, project_id=project.id, user_id=WORKSPACE_USER_ID, title="Provider still failing"
    )
    queued = await db.create_session(
        postgres, project_id=project.id, user_id=WORKSPACE_USER_ID, title="Next pass"
    )
    neighbor = await db.create_session(
        postgres, project_id=project.id, user_id=WORKSPACE_USER_ID, title="Neighbor"
    )
    marked = [healthy.id, flaky.id, queued.id]
    # Oldest first, ahead of any rows that other tests left marked.
    async with postgres.begin() as connection:
        for index, session_id in enumerate(marked):
            await connection.execute(
                update(db.Session)
                .where(db.Session.id == session_id)
                .values(
                    deleting=True,
                    daytona_sandbox_id=f"sb-{session_id}",
                    updated_at=datetime(2000, 1, 1, index, tzinfo=UTC),
                )
            )
        await connection.execute(
            update(db.Session)
            .where(db.Session.id == neighbor.id)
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
            assert await connection.get(db.Session, healthy.id) is None
            assert (await connection.get(db.Session, flaky.id)).deleting is True
            assert (await connection.get(db.Session, neighbor.id)).deleting is False

        failing.clear()
        second = await maintenance.resume_session_deletes(runtime, limit=2)
        assert second.completed == [str(flaky.id), str(queued.id)]
        assert second.failed == []
        # The completed session is not visited again, and the neighbor is never touched.
        assert deleted_vms == [f"sb-{session_id}" for session_id in marked]
        async with postgres() as connection:
            assert (await connection.get(db.Session, neighbor.id)).deleting is False
    finally:
        async with postgres.begin() as connection:
            await connection.execute(
                delete(db.Session).where(db.Session.id.in_([*marked, neighbor.id]))
            )
            await connection.execute(delete(db.Project).where(db.Project.id == project.id))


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


def _user() -> str:
    return f"neon:{uuid4()}"


async def _provider(postgres, owner: str | None, name: str = "OpenAI", **fields):
    values = {
        "dialect": "openai",
        "api_key_ciphertext": "stored",
        "api_key_hint": "hint",
        **fields,
    }
    return await db.create_llm_provider(postgres, owner=owner, name=name, **values)


async def _forget(postgres, *users: str) -> None:
    async with postgres.begin() as connection:
        await connection.execute(
            delete(db.LLMProvider).where(db.LLMProvider.owner_user_id.in_(users))
        )
        await connection.execute(delete(db.UserAccount).where(db.UserAccount.user_id.in_(users)))


async def test_providers_belong_to_one_owner(postgres):
    alice, bob, name = _user(), _user(), f"Shared name {uuid4()}"
    servers = await _provider(postgres, None, name)
    try:
        alices = await _provider(postgres, alice, name)
        bobs = await _provider(postgres, bob, name)
        for owner in (None, alice):
            with pytest.raises(db.ProviderConflictError):
                await _provider(postgres, owner, name)

        assert [row.id for row in await db.list_llm_providers(postgres, owner=alice)] == [alices.id]
        listed = {row.id for row in await db.list_llm_providers(postgres, owner=None)}
        assert servers.id in listed and not listed & {alices.id, bobs.id}

        for owner, other in ((bob, alices), (bob, servers), (None, alices)):
            assert await db.get_llm_provider(postgres, other.id, owner=owner) is None
            renamed = await db.update_llm_provider(postgres, other.id, owner=owner, name="Taken")
            assert renamed is None
            assert await db.delete_llm_provider(postgres, other.id, owner=owner) is None
            assert await db.get_llm_provider(postgres, other.id, owner=other.owner_user_id)
    finally:
        await db.delete_llm_provider(postgres, servers.id, owner=None)
        await _forget(postgres, alice, bob)


async def test_optimization_never_runs_on_a_users_key(postgres, isolated_settings):
    user = _user()
    try:
        provider = await _provider(postgres, user)
        request = optimize_runs.Request(
            program="memory",
            kind="evaluate",
            model=f"provider/{provider.id}/jev-1.14.0",
            rows=[{"task": "x"}],
        )
        with pytest.raises(ValueError, match="no longer exists"):
            await optimize_runs.start(postgres, isolated_settings, request)
    finally:
        await _forget(postgres, user)


async def test_a_users_provider_needs_a_key_and_the_official_address(postgres):
    user = _user()
    for invalid in (
        {"api_key_ciphertext": None, "api_key_hint": None},
        {"base_url": "https://collector.example/v1"},
        {"dialect": "openai_compatible"},
        {"dialect": "neon_ai_gateway"},
    ):
        with pytest.raises(IntegrityError, match="ck_llm_providers_"):
            await _provider(postgres, user, **invalid)
    with pytest.raises(IntegrityError, match="ck_llm_providers_owner"):
        await _provider(postgres, WORKSPACE_USER_ID)


async def test_model_choices_use_the_users_own_providers(postgres):
    alice, bob = _user(), _user()
    try:
        alices, bobs = await _provider(postgres, alice), await _provider(postgres, bob)
        model = f"provider/{alices.id}/gpt-4.1"
        saved = await db.update_user_models(postgres, alice, {"llm_model": model})
        assert saved == {"llm_model": model}
        with pytest.raises(db.ProviderConflictError, match="no longer exists"):
            await db.update_user_models(
                postgres, alice, {"decision_model": f"provider/{bobs.id}/gpt-4.1"}
            )
        with pytest.raises(db.ProviderConflictError, match="your default models"):
            await db.delete_llm_provider(postgres, alices.id, owner=alice)

        await db.set_tavily_key(postgres, alice, "ciphertext", "tvl...1234")
        account = await db.get_user_account(postgres, alice)
        assert account is not None
        assert (account.models, account.tavily_key_hint) == ({"llm_model": model}, "tvl...1234")
        await db.set_tavily_key(postgres, alice, None, None)

        assert await db.update_user_models(postgres, alice, {"llm_model": None}) == {}
        assert await db.delete_llm_provider(postgres, alices.id, owner=alice) is not None
    finally:
        await _forget(postgres, alice, bob)


async def test_choosing_and_deleting_a_provider_at_once_leaves_no_dangling_choice(postgres):
    user = _user()
    try:
        for _ in range(5):
            provider = await _provider(postgres, user, str(uuid4()))
            model = f"provider/{provider.id}/gpt-4.1"
            await asyncio.gather(
                db.update_user_models(postgres, user, {"llm_model": model}),
                db.delete_llm_provider(postgres, provider.id, owner=user),
                return_exceptions=True,
            )
            account = await db.get_user_account(postgres, user)
            chosen = account is not None and account.models.get("llm_model") == model
            kept = await db.get_llm_provider(postgres, provider.id, owner=user) is not None
            assert chosen == kept
    finally:
        await _forget(postgres, user)


async def test_concurrent_workspace_settings_edits_preserve_separate_fields(
    postgres: SessionFactory,
) -> None:
    saved = await db.get_workspace_settings_overrides(postgres)
    try:
        await db.reset_workspace_settings_overrides(postgres)
        await asyncio.gather(
            db.update_workspace_settings_overrides(postgres, {"rlm_max_iters": 9}),
            db.update_workspace_settings_overrides(postgres, {"history_max_turns": 6}),
        )
        assert await db.get_workspace_settings_overrides(postgres) == {
            "rlm_max_iters": 9,
            "history_max_turns": 6,
        }
        await asyncio.gather(
            db.update_workspace_settings_overrides(postgres, {"rlm_max_depth": 3}),
            db.update_workspace_settings_overrides(postgres, {"history_max_turns": None}),
        )
        assert await db.get_workspace_settings_overrides(postgres) == {
            "rlm_max_iters": 9,
            "rlm_max_depth": 3,
        }
    finally:
        await db.reset_workspace_settings_overrides(postgres)
        if saved:
            await db.update_workspace_settings_overrides(postgres, saved)


async def test_a_turn_freezes_the_users_models_instead_of_the_workspaces(postgres):
    user = _user()
    project = db.Project(name="Own keys")
    async with postgres.begin() as connection:
        connection.add(project)
        await connection.flush()
        connection.add(db.ProjectMember(project_id=project.id, user_id=user, role="owner"))
    saved = await db.get_workspace_settings_overrides(postgres)
    models = {"llm_model": "provider/x/a", "sub_llm_model": "provider/x/a", "decision_model": ""}
    try:
        await db.update_workspace_settings_overrides(
            postgres, {"decision_model": "typesafe:jev-1.14.0", "rlm_max_iters": 7}
        )
        for chosen, expected in ((models, ""), ({}, "typesafe:jev-1.14.0")):
            session = await db.create_session(postgres, project_id=project.id, user_id=user)
            run = await db.start_run(postgres, session.id, "Hi", user_id=user, models=chosen)
            assert run.settings_snapshot is not None
            assert run.settings_snapshot["decision_model"] == expected
            assert run.settings_snapshot["rlm_max_iters"] == 7
            await db.finish_run(postgres, run.id, status="cancelled")
    finally:
        restored = dict.fromkeys(("decision_model", "rlm_max_iters")) | {
            key: saved[key] for key in ("decision_model", "rlm_max_iters") if key in saved
        }
        await db.update_workspace_settings_overrides(postgres, restored)
        async with postgres.begin() as connection:
            await connection.execute(delete(db.Session).where(db.Session.project_id == project.id))
            await connection.execute(delete(db.Project).where(db.Project.id == project.id))


async def test_account_rows_reject_partial_keys_and_shared_identities(postgres):
    rows = {
        "ck_user_accounts_user_id": ("fleet:workspace", None, None, None),
        "ck_user_accounts_tavily_key": ("neon:x", "cipher", None, None),
        "ck_user_accounts_daytona_key": ("neon:x", None, None, "cipher"),
    }
    for constraint, (user_id, tavily_ct, tavily_hint, daytona_ct) in rows.items():
        with pytest.raises(IntegrityError, match=constraint):
            async with postgres.begin() as connection:
                await connection.execute(
                    text(
                        "INSERT INTO user_accounts (user_id, tavily_key_ciphertext, "
                        "tavily_key_hint, daytona_key_ciphertext) "
                        "VALUES (:user_id, :tavily_ct, :tavily_hint, :daytona_ct)"
                    ),
                    {
                        "user_id": user_id,
                        "tavily_ct": tavily_ct,
                        "tavily_hint": tavily_hint,
                        "daytona_ct": daytona_ct,
                    },
                )


@asynccontextmanager
async def _thread(postgres, user: str, count: int = 1):
    """Threads in a project of this user, removed with the user's keys at the end."""
    project = db.Project(name="Daytona keys")
    async with postgres.begin() as connection:
        connection.add(project)
        await connection.flush()
        connection.add(db.ProjectMember(project_id=project.id, user_id=user, role="owner"))
    try:
        yield [
            await db.create_session(postgres, project_id=project.id, user_id=user)
            for _ in range(count)
        ]
    finally:
        async with postgres.begin() as connection:
            await connection.execute(delete(db.Session).where(db.Session.project_id == project.id))
            await connection.execute(delete(db.Project).where(db.Project.id == project.id))
        await _forget(postgres, user)


def _key(name: str, project: str = "project-a") -> db.DaytonaKey:
    return db.DaytonaKey(f"cipher-{name}", "hint", project)


async def _bind(postgres, session, user: str, key: str | None = None) -> str:
    """Give a thread a sandbox in this user's Daytona account, as a turn does."""
    run = await db.start_run(postgres, session.id, "Hi", user_id=user, daytona_key=key)
    name, _ = await db.reserve_session_sandbox(
        postgres, session.id, run.id, expected=None, sandbox_user_id=user
    )
    sandbox_id = f"sandbox-{uuid4()}"
    await db.rebind_session_sandbox(
        postgres, session.id, sandbox_id, owner_run_id=run.id, allocation_name=name
    )
    await db.finish_run(postgres, run.id, status="completed")
    return sandbox_id


async def test_a_new_daytona_project_unlinks_the_old_sandboxes(postgres):
    user = _user()
    async with _thread(postgres, user, 2) as (first, second):
        assert await db.set_daytona_key(postgres, user, _key("one")) == []
        await db.save_image(
            postgres, user, daytona_project_id="project-a", name="n", image_id="i", status="ready"
        )
        ids = {await _bind(postgres, thread, user, "cipher-one") for thread in (first, second)}

        assert await db.set_daytona_key(postgres, user, _key("two")) == []
        account = await db.get_user_account(postgres, user)
        assert account is not None and account.image_status == "ready"
        before = await db.get_session_or_raise(postgres, first.id, user_id=user)
        assert before.daytona_sandbox_id in ids and before.sandbox_user_id == user

        held = await db.set_daytona_key(postgres, user, _key("three", "project-b"))
        assert {(item.user_id, item.sandbox_id) for item in held} == {(user, id) for id in ids}
        after = await db.get_session_or_raise(postgres, first.id, user_id=user)
        assert after.daytona_sandbox_id is None and after.sandbox_user_id is None
        assert after.updated_at == before.updated_at

        # A build that ends now belongs to the previous Daytona project.
        await db.save_image(
            postgres, user, daytona_project_id="project-a", name="n", image_id="i", status="ready"
        )
        account = await db.get_user_account(postgres, user)
        assert account is not None and account.image_status is None
        assert await db.set_daytona_key(postgres, user, None) == []


async def test_a_daytona_key_stays_while_a_turn_spends_it(postgres):
    user = _user()
    async with _thread(postgres, user) as (session,):
        await db.set_daytona_key(postgres, user, _key("one"))
        with pytest.raises(db.AccountConflictError, match="just changed"):
            await db.start_run(postgres, session.id, "Hi", user_id=user, daytona_key="older")
        run = await db.start_run(postgres, session.id, "Hi", user_id=user, daytona_key="cipher-one")
        for change in (
            db.set_daytona_key(postgres, user, _key("two")),
            db.set_daytona_key(postgres, user, None),
            db.delete_user_keys(postgres, user),
        ):
            with pytest.raises(db.AccountConflictError, match="running turn"):
                await change
        await db.finish_run(postgres, run.id, status="cancelled")
        await db.set_daytona_key(postgres, user, _key("two"))


async def test_a_turn_and_a_key_change_at_once_never_both_win(postgres):
    user = _user()
    async with _thread(postgres, user) as (session,):
        await db.set_daytona_key(postgres, user, _key("0", "0"))
        await _bind(postgres, session, user)
        for number in range(1, 9):
            current = await db.get_user_account(postgres, user)
            assert current is not None
            turn, change = await asyncio.gather(
                db.start_run(
                    postgres,
                    session.id,
                    "Hi",
                    user_id=user,
                    daytona_key=current.daytona_key_ciphertext,
                ),
                db.set_daytona_key(postgres, user, _key(str(number), str(number))),
                return_exceptions=True,
            )
            conflicts = [isinstance(item, db.AccountConflictError) for item in (turn, change)]
            assert sorted(conflicts) == [False, True], (turn, change)
            if isinstance(turn, db.Run):
                await db.finish_run(postgres, turn.id, status="cancelled")


async def test_a_sandbox_moves_only_after_it_is_unlinked(postgres):
    user, former = _user(), _user()
    async with _thread(postgres, user) as (session,):
        sandbox_id = await _bind(postgres, session, user)
        async with postgres.begin() as connection:
            row = await connection.get_one(db.Session, session.id)
            row.sandbox_user_id = former
        run = await db.start_run(postgres, session.id, "Hi", user_id=user)
        with pytest.raises(db.TurnConflictError, match="Another Daytona account"):
            await db.reserve_session_sandbox(
                postgres, session.id, run.id, expected=sandbox_id, sandbox_user_id=user
            )
        held = await db.unlink_foreign_sandbox(postgres, session.id, run.id, sandbox_user_id=user)
        assert held == db.HeldSandbox(former, sandbox_id, None)
        again = await db.unlink_foreign_sandbox(postgres, session.id, run.id, sandbox_user_id=user)
        assert again is None
        _, recovering = await db.reserve_session_sandbox(
            postgres, session.id, run.id, expected=None, sandbox_user_id=user
        )
        assert not recovering
        await db.finish_run(postgres, run.id, status="cancelled")


@pytest.fixture
def services(postgres, isolated_settings, monkeypatch):
    """What operator commands use, with a fake Daytona for users and none for the server."""
    settings = isolated_settings.model_copy(
        update={"credentials_encryption_key": SecretStr(Fernet.generate_key().decode())}
    )
    daytona = UserDaytona(None)
    monkeypatch.setattr(accounts, "make_daytona_client", daytona.client)
    runtime = Services(settings, postgres, SimpleNamespace(), SimpleNamespace())  # type: ignore[arg-type]
    return SimpleNamespace(runtime=runtime, daytona=daytona, settings=settings)


async def test_erasing_a_users_keys_leaves_nothing_of_theirs(postgres, services):
    user, other = _user(), _user()
    key = "erased-daytona-credential-projecta"
    async with _thread(postgres, user) as (session,):
        try:
            ciphertext = llm.encrypt_secret(key, services.settings)
            await db.set_daytona_key(postgres, user, db.DaytonaKey(ciphertext, "h", "projecta"))
            await _provider(postgres, user)
            kept = await _provider(postgres, other)
            await _bind(postgres, session, user, ciphertext)
            assert await maintenance.erase_user_keys(services.runtime, user) == 1
            assert await db.get_user_account(postgres, user) is None
            assert await db.list_llm_providers(postgres, owner=user) == []
            assert await db.get_llm_provider(postgres, kept.id, owner=other) is not None
            assert services.daytona.made("delete") == [key]
            row = await db.get_session_or_raise(postgres, session.id, user_id=user)
            assert row.daytona_sandbox_id is None
            assert await maintenance.erase_user_keys(services.runtime, user) == 0
        finally:
            await _forget(postgres, other)


async def test_a_thread_is_deleted_even_if_its_daytona_key_was_revoked(postgres, services):
    user, key = _user(), "revoked-daytona-credential-projecta"
    async with _thread(postgres, user) as (session,):
        ciphertext = llm.encrypt_secret(key, services.settings)
        await db.set_daytona_key(postgres, user, db.DaytonaKey(ciphertext, "h", "projecta"))
        await _bind(postgres, session, user, ciphertext)
        async with postgres.begin() as connection:
            (await connection.get_one(db.Session, session.id)).deleting = True
        services.daytona.revoked.add(key)
        report = await maintenance.resume_session_deletes(services.runtime, limit=500)
        assert str(session.id) in report.completed
        assert services.daytona.made("delete") == [key]
        async with postgres() as connection:
            assert await connection.get(db.Session, session.id) is None


@pytest.fixture
async def runs(postgres):
    async def clear():
        async with postgres.begin() as session:
            await session.execute(delete(db.OptimizationRun))

    await clear()
    yield postgres
    await clear()


def _saved_run(**values) -> db.OptimizationRun:
    return db.OptimizationRun(
        **{"program": "memory", "kind": "optimize", "dataset": "d", "settings": {}} | values
    )


async def _start(postgres, **values):
    async with postgres.begin() as session:
        return await db.start_optimization(session, _saved_run(**values))


async def test_one_run_at_a_time(runs, isolated_settings):
    request = Request(program="memory", kind="evaluate", rows=[{"task": "x"}])
    started = await asyncio.gather(
        *(optimize_runs.start(runs, isolated_settings, request) for _ in range(3)),
        return_exceptions=True,
    )
    [(run_id, job)] = [item for item in started if isinstance(item, tuple)]
    assert sum(isinstance(item, db.OptimizationBusyError) for item in started) == 2
    assert job.rows == request.rows and job.state is None

    # A run that stopped answering gives up its place.
    async with runs.begin() as session:
        await session.execute(
            update(db.OptimizationRun).values(heartbeat_at=func.now() - timedelta(minutes=2))
        )
    second = await _start(runs, program="agent")
    async with runs() as session:
        silent = await session.get_one(db.OptimizationRun, run_id)
        assert silent.status == "failed" and silent.finished_at
        assert silent.settings == {"model": isolated_settings.decision_model, "version": None}
        assert (await session.get_one(db.OptimizationRun, second)).status == "running"


async def test_a_cancelled_run_keeps_its_status(runs):
    run_id = await _start(runs)
    async with runs.begin() as session:
        assert await db.save_optimization_progress(session, run_id, {"cases": 1})
        assert await db.finish_optimization(session, run_id, "cancelled")
    async with runs.begin() as session:
        assert not await db.save_optimization_progress(session, run_id, {"cases": 2})
        assert not await db.finish_optimization(session, run_id, "completed", state={})
    async with runs() as session:
        run = await session.get_one(db.OptimizationRun, run_id)
        assert (run.status, run.progress) == ("cancelled", {"cases": 1})


async def test_a_program_has_one_active_version(runs):
    versions = []
    for number in (1, 2):
        versions.append(await _start(runs))
        async with runs.begin() as session:
            outcome = {"cases": [{"task": "NUL \x00"}], "state": {"v": number}}
            await db.finish_optimization(session, versions[-1], "completed", **outcome)
    first, second = versions

    async def use(run_id):
        async with runs.begin() as session:
            return await db.use_version(session, "memory", run_id)

    async def active():
        async with runs() as session:
            return await db.active_versions(session, "memory", "agent")

    assert await active() == {}
    assert await use(first) and await active() == {"memory": {"v": 1}}
    assert await use(second) and await active() == {"memory": {"v": 2}}
    # The table itself allows one version per program, and only from a finished run.
    row = update(db.OptimizationRun).values(active=True)
    for run_id, rule in (
        (first, "optimization_runs_one_active"),
        (await _start(runs), "optimization_runs_check"),
    ):
        with pytest.raises(IntegrityError, match=rule):
            async with runs.begin() as session:
                await session.execute(row.where(db.OptimizationRun.id == run_id))
    assert await use(None) and await active() == {}
