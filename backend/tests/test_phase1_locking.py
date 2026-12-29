"""Integration checks for run admission and Neon Postgres 18 persistence."""

import asyncio
import hashlib
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from pydantic import ValidationError
from sqlalchemy import delete, func, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DataError, IntegrityError
from support.db import call, stage

from fleet_rlm.config import WORKSPACE_USER_ID, Settings
from fleet_rlm.db import (
    Base,
    Memory,
    Project,
    ProjectMember,
    ProviderConflictError,
    Run,
    Session,
    SessionFactory,
    SessionNotFoundError,
    TurnConflictError,
    WorkspaceSettings,
    create_llm_provider,
    create_session,
    delete_llm_provider,
    finish_run,
    get_session_or_raise,
    get_session_prior_prompt,
    get_session_prior_turns,
    get_session_ui_message_page,
    get_turn_for_refinement,
    get_workspace_settings_overrides,
    list_approved_session_memories,
    list_memories,
    list_session_files,
    publish_files,
    reap_stale_runs,
    rebind_session_sandbox,
    recall_procedures,
    reserve_session_sandbox,
    reset_workspace_settings_overrides,
    save_or_update_memory,
    save_turn_memory,
    search_memories,
    start_run,
    update_workspace_settings_overrides,
)


async def _make_project(
    db: SessionFactory, name: str = "Locking test", *, user_id: str = WORKSPACE_USER_ID
) -> Project:
    project = Project(name=name)
    async with db.begin() as connection:
        connection.add(project)
        await connection.flush()
        connection.add(ProjectMember(project_id=project.id, user_id=user_id, role="owner"))
    return project


async def _delete_projects(db: SessionFactory, *project_ids: UUID) -> None:
    if not project_ids:
        return
    async with db.begin() as connection:
        await connection.execute(delete(Session).where(Session.project_id.in_(project_ids)))
        await connection.execute(delete(Project).where(Project.id.in_(project_ids)))


def _base_settings_kwargs() -> dict[str, object]:
    return {
        "_env_file": None,
        "database_url": "postgresql://localhost/unused",
        "database_direct_url": "postgresql://localhost/unused",
        "daytona_api_key": "offline",
        "daytona_image": "offline",
        "llm_model": "openai/gpt-4o-mini",
        "sub_llm_model": "openai/gpt-4o-mini",
        "llm_api_key": "offline",
    }


@pytest.mark.parametrize(
    "overrides",
    [
        {"max_concurrent_turns_per_worker": 0},
        {"max_concurrent_turns_per_worker": 257},
        {"stale_run_timeout_seconds": 29},
        {"stale_run_timeout_seconds": 86_401},
        {"daytona_idle_timeout_minutes": 0},
        {"daytona_idle_timeout_minutes": 1441},
        {"daytona_exec_timeout_seconds": 4},
        {"daytona_exec_timeout_seconds": 601},
        {"rlm_max_iters": 0},
        {"rlm_max_iters": 101},
        {"rlm_max_llm_calls": 0},
        {"rlm_max_llm_calls": 501},
        {"rlm_max_output_chars": 499},
        {"rlm_max_output_chars": 200_001},
        {"rlm_max_depth": 0},
        {"rlm_max_depth": 8},
        {"history_max_turns": -1},
        {"history_max_turns": 101},
        {"history_max_chars": 999},
        {"history_max_chars": 200_001},
    ],
)
def test_settings_rejects_out_of_bounds_values(overrides: dict[str, object]) -> None:
    kwargs = _base_settings_kwargs()
    kwargs.update(overrides)
    with pytest.raises(ValidationError):
        Settings(**kwargs)  # type: ignore[arg-type]


def test_settings_accepts_boundary_values() -> None:
    kwargs = _base_settings_kwargs()
    kwargs.update(
        {
            "max_concurrent_turns_per_worker": 1,
            "stale_run_timeout_seconds": 30,
            "daytona_idle_timeout_minutes": 1,
            "daytona_exec_timeout_seconds": 5,
            "rlm_max_iters": 1,
            "rlm_max_llm_calls": 1,
            "rlm_max_output_chars": 500,
            "rlm_max_depth": 7,
            "history_max_turns": 0,
            "history_max_chars": 1_000,
        }
    )
    settings = Settings(**kwargs)  # type: ignore[arg-type]
    assert settings.rlm_max_depth == 7
    assert settings.history_max_turns == 0


async def test_models_match_the_migrated_schema(db: SessionFactory) -> None:
    async with db() as session:
        connection = await session.connection()
        differences = await connection.run_sync(
            lambda sync: compare_metadata(MigrationContext.configure(sync), Base.metadata)
        )
    assert differences == []


async def test_session_override_does_not_block_provider_deletion(db: SessionFactory) -> None:
    project = await _make_project(db, "Provider override")
    provider = await create_llm_provider(
        db, owner=None, name=f"Session provider {uuid4()}", dialect="openai"
    )
    try:
        model = f"provider/{provider.id.hex.upper()}/gpt-4.1"
        session = await create_session(
            db, project_id=project.id, user_id=WORKSPACE_USER_ID, model_override=model
        )
        try:
            assert await delete_llm_provider(db, provider.id, owner=None) is not None
            assert (
                await get_session_or_raise(db, session.id, user_id=WORKSPACE_USER_ID)
            ).model_override == model
            with pytest.raises(ProviderConflictError, match="no longer exists"):
                await create_session(
                    db, project_id=project.id, user_id=WORKSPACE_USER_ID, model_override=model
                )
        finally:
            await _delete_projects(db, project.id)
    finally:
        await delete_llm_provider(db, provider.id, owner=None)


async def test_session_title_uses_first_admitted_prompt(db: SessionFactory) -> None:
    project = await _make_project(db, "Session title")
    session = await create_session(db, project_id=project.id, user_id=WORKSPACE_USER_ID)
    try:
        first = await start_run(
            db, session.id, "  Analyze\n  " + "é" * 100, user_id=WORKSPACE_USER_ID
        )
        title = "Analyze " + "é" * 71 + "…"
        assert (
            await get_session_or_raise(db, session.id, user_id=WORKSPACE_USER_ID)
        ).title == title
        assert await finish_run(db, first.id, status="failed")
        await start_run(db, session.id, "A later prompt", user_id=WORKSPACE_USER_ID)
        assert (
            await get_session_or_raise(db, session.id, user_id=WORKSPACE_USER_ID)
        ).title == title
    finally:
        await _delete_projects(db, project.id)


async def test_a_thread_runs_one_turn_at_a_time(db: SessionFactory) -> None:
    project = await _make_project(db, "Phase 1 locking")
    session = await create_session(
        db, project_id=project.id, user_id=WORKSPACE_USER_ID, title="Phase 1 locking test"
    )
    try:
        contenders = await asyncio.gather(
            start_run(db, session.id, "First contender", user_id=WORKSPACE_USER_ID),
            start_run(db, session.id, "Second contender", user_id=WORKSPACE_USER_ID),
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
            await get_session_or_raise(db, session.id, user_id=WORKSPACE_USER_ID)
        ).title == "Phase 1 locking test"
        assert root.status == "running"
        with pytest.raises(TurnConflictError):
            await start_run(db, session.id, "Still locked", user_id=WORKSPACE_USER_ID)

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
        assert await finish_run(db, root.id, status="completed", answer="Done", ui_parts=parts)
        assert (await get_session_ui_message_page(db, session.id))[0] == [
            {
                "id": f"{root.id}:user",
                "role": "user",
                "parts": [{"type": "text", "text": root.prompt}],
            },
            {"id": str(root.id), "role": "assistant", "parts": parts},
        ]
        (prior,) = await get_session_prior_turns(db, session.id, max_turns=1, max_chars=100)
        assert prior["assistant"] == "Done"
        assert prior["runtime"] == (
            "dspy.RLM, 2 root actions, 1 child RLMs started, "
            "3 sub-LM queries launched. Completion: submit."
        )
        (excerpt,) = await get_session_prior_turns(db, session.id, max_turns=1, max_chars=1)
        assert excerpt["user_excerpt"] == root.prompt[:1]
        assert "user" not in excerpt
        assert excerpt["user_run_id"] == str(root.id)
        assert await get_session_prior_prompt(db, session.id, root.id) == root.prompt
        with pytest.raises(ValueError, match="unavailable"):
            await get_session_prior_prompt(db, uuid4(), root.id)
        next_root = await start_run(db, session.id, "Next turn", user_id=WORKSPACE_USER_ID)
        assert next_root.id != root.id
        assert next_root.status == "running"
        binary_output = "PDF stream\x00bytes and literal " + r"\u0000"
        visible = binary_output.replace("\x00", "␀")
        assert await finish_run(
            db,
            next_root.id,
            status="completed",
            answer=binary_output,
            ui_parts=[{"type": "text", "text": binary_output}],
        )
        assert (await get_session_ui_message_page(db, session.id))[0][-1]["parts"] == [
            {"type": "text", "text": visible}
        ]
        await start_run(db, session.id, "After binary output", user_id=WORKSPACE_USER_ID)

    finally:
        await _delete_projects(db, project.id)


@pytest.mark.parametrize("status", ["failed", "cancelled"])
async def test_a_turn_ends_once(db: SessionFactory, status) -> None:
    project = await _make_project(db, "Turn ends once")
    session = await create_session(db, project_id=project.id, user_id=WORKSPACE_USER_ID)
    try:
        run = await start_run(db, session.id, "Stop halfway", user_id=WORKSPACE_USER_ID)
        with pytest.raises(DataError):
            await finish_run(db, run.id, status=status, ui_parts=[{"\x00": 1}])
        async with db() as connection:
            assert (await connection.get_one(Run, run.id)).status == "running"

        parts = [{"type": "text", "text": "Partial result"}]
        assert await finish_run(db, run.id, status=status, ui_parts=parts)
        assert not await finish_run(db, run.id, status="completed", answer="Too late")
        async with db() as connection:
            settled = await connection.get_one(Run, run.id)
        assert (settled.status, settled.answer, settled.ui_parts) == (status, None, parts)
        assert settled.finished_at is not None
    finally:
        await _delete_projects(db, project.id)


async def test_reap_stale_runs_session_scoped_and_global(db: SessionFactory) -> None:
    project = await _make_project(db, "Reap stale")
    session_a = await create_session(
        db, project_id=project.id, user_id=WORKSPACE_USER_ID, title="Reap test A"
    )
    session_b = await create_session(
        db, project_id=project.id, user_id=WORKSPACE_USER_ID, title="Reap test B"
    )

    async def age(*runs: Run) -> None:
        async with db.begin() as connection:
            await connection.execute(
                update(Run)
                .where(Run.id.in_([run.id for run in runs]))
                .values(created_at=func.now() - timedelta(seconds=600))
            )

    async def reload(run: Run) -> Run:
        async with db() as connection:
            return await connection.get_one(Run, run.id)

    try:
        run_a = await start_run(db, session_a.id, "Stale turn A", user_id=WORKSPACE_USER_ID)
        vm_a = f"vm-{uuid4().hex}"
        await rebind_session_sandbox(db, session_a.id, vm_a, owner_run_id=run_a.id)
        run_b = await start_run(db, session_b.id, "Stale turn B", user_id=WORKSPACE_USER_ID)
        await age(run_a, run_b)

        assert await reap_stale_runs(db, 300, session_id=session_a.id) == 1
        retiring = await get_session_or_raise(db, session_a.id, user_id=WORKSPACE_USER_ID)
        assert retiring.daytona_sandbox_id == vm_a and retiring.sandbox_needs_cleanup
        with pytest.raises(TurnConflictError, match="active turn"):
            await rebind_session_sandbox(
                db, session_a.id, f"vm-{uuid4().hex}", expected=vm_a, owner_run_id=run_a.id
            )
        expired = await reload(run_a)
        assert (expired.status, expired.error) == ("failed", "Run expired")
        assert expired.finished_at is not None
        assert (await reload(run_b)).status == "running"

        # The thread is free again, and a fresh turn in it survives the next sweep.
        fresh = await start_run(db, session_a.id, "Fresh turn A", user_id=WORKSPACE_USER_ID)
        new_vm = f"vm-{uuid4().hex}"
        assert await rebind_session_sandbox(
            db, session_a.id, new_vm, expected=vm_a, owner_run_id=fresh.id
        ) == (new_vm, True)
        assert not (
            await get_session_or_raise(db, session_a.id, user_id=WORKSPACE_USER_ID)
        ).sandbox_needs_cleanup

        assert await reap_stale_runs(db, 300) >= 1
        assert (await reload(run_b)).status == "failed"
        assert (await reload(fresh)).status == "running"
    finally:
        await _delete_projects(db, project.id)


async def test_rebind_session_sandbox(db: SessionFactory) -> None:
    project = await _make_project(db, "Rebind sandbox")
    session_single = await create_session(
        db, project_id=project.id, user_id=WORKSPACE_USER_ID, title="Sandbox single bind"
    )
    session_race = await create_session(
        db, project_id=project.id, user_id=WORKSPACE_USER_ID, title="Sandbox race bind"
    )
    try:
        with pytest.raises(SessionNotFoundError):
            await rebind_session_sandbox(db, uuid4(), f"sb-missing-{uuid4().hex}")

        single_id = f"sb-single-{uuid4().hex}"
        bound_id, won = await rebind_session_sandbox(db, session_single.id, single_id)
        assert (bound_id, won) == (single_id, True)
        assert (
            await get_session_or_raise(db, session_single.id, user_id=WORKSPACE_USER_ID)
        ).daytona_sandbox_id == single_id

        original = await start_run(
            db, session_single.id, "Reserve replacement", user_id=WORKSPACE_USER_ID
        )
        name, recovering = await reserve_session_sandbox(
            db, session_single.id, original.id, expected=single_id, sandbox_user_id=None
        )
        assert not recovering
        finished = await finish_run(db, original.id, status="failed", retire_sandbox_id=single_id)
        assert finished
        fenced = await get_session_or_raise(db, session_single.id, user_id=WORKSPACE_USER_ID)
        assert fenced.sandbox_needs_cleanup and fenced.pending_sandbox_name == name
        retry = await start_run(
            db, session_single.id, "Recover replacement", user_id=WORKSPACE_USER_ID
        )
        resumed = await reserve_session_sandbox(
            db, session_single.id, retry.id, expected=single_id, sandbox_user_id=None
        )
        assert resumed == (name, True)
        rebound = await rebind_session_sandbox(
            db,
            session_single.id,
            "test-recovered-" + retry.id.hex,
            expected=single_id,
            owner_run_id=retry.id,
            allocation_name=name,
        )
        assert rebound[1]
        active = await get_session_or_raise(db, session_single.id, user_id=WORKSPACE_USER_ID)
        assert not active.sandbox_needs_cleanup and active.pending_sandbox_name is None

        sb_a = f"sb-race-a-{uuid4().hex}"
        sb_b = f"sb-race-b-{uuid4().hex}"
        results = await asyncio.gather(
            rebind_session_sandbox(db, session_race.id, sb_a),
            rebind_session_sandbox(db, session_race.id, sb_b),
        )
        winners = [item for item in results if item[1]]
        losers = [item for item in results if not item[1]]
        assert len(winners) == len(losers) == 1
        winning_id = winners[0][0]
        assert winning_id in {sb_a, sb_b}
        assert losers[0] == (winning_id, False)
        assert (
            await get_session_or_raise(db, session_race.id, user_id=WORKSPACE_USER_ID)
        ).daytona_sandbox_id == winning_id

        follow_up_id, follow_up_won = await rebind_session_sandbox(
            db, session_race.id, f"sb-race-c-{uuid4().hex}"
        )
        assert (follow_up_id, follow_up_won) == (winning_id, False)
        replacement_id = f"sb-replacement-{uuid4().hex}"
        assert await rebind_session_sandbox(
            db, session_race.id, replacement_id, expected=winning_id
        ) == (replacement_id, True)
        assert await rebind_session_sandbox(db, session_race.id, None, expected=winning_id) == (
            replacement_id,
            False,
        )
    finally:
        await _delete_projects(db, project.id)


async def test_a_threads_paths_point_at_their_latest_objects(db: SessionFactory) -> None:
    project = await _make_project(db, "File records")
    session = await create_session(
        db, project_id=project.id, user_id=WORKSPACE_USER_ID, title="File records test"
    )

    async def publish(path: str, content: bytes, kind="artifact"):
        [file] = await call(
            db, publish_files, session.id, [await stage(db, path, content, kind=kind)]
        )
        return file

    async def listed():
        files = await call(db, list_session_files, session.id)
        return [(file.path, file.size_bytes) for file in files]

    try:
        source = await publish("files/data.csv", b"1,2", "input")
        first = await publish("artifacts/report.md", b"draft")
        assert await listed() == [("artifacts/report.md", 5), ("files/data.csv", 3)]
        second = await publish("artifacts/report.md", b"final report")
        assert second.id == first.id and second.object_key != first.object_key
        assert second.sha256 == hashlib.sha256(b"final report").hexdigest()
        assert await listed() == [("artifacts/report.md", 12), ("files/data.csv", 3)]

        # A file that becomes a folder replaces the old file, and the other way round.
        for path in ("artifacts/report.md/appendix.md", "artifacts/report.md"):
            run = await start_run(
                db, session.id, "Replace the artifact path", user_id=WORKSPACE_USER_ID
            )
            files = [await stage(db, path, b"new")]
            assert await finish_run(db, run.id, status="completed", files=files)
            assert await listed() == [(path, 3), (source.path, 3)]
    finally:
        await _delete_projects(db, project.id)


async def test_search_memories_and_save_or_update_memory(db: SessionFactory) -> None:
    project_a = await _make_project(db, "Memory scope A")
    project_b = await _make_project(db, "Memory scope B")
    session_a = await create_session(
        db, project_id=project_a.id, user_id=WORKSPACE_USER_ID, title="Memory scope A"
    )
    session_b = await create_session(
        db, project_id=project_b.id, user_id=WORKSPACE_USER_ID, title="Memory scope B"
    )
    global_ids: list[UUID] = []
    token = f"nebula{uuid4().hex[:8]}"
    calibration_token = f"calibration{uuid4().hex[:8]}"
    try:
        global_approved = Memory(
            kind="fact",
            scope="global",
            content=f"Global {token} guideline for deterministic outputs",
            approved=True,
        )
        global_draft = Memory(
            kind="fact",
            scope="global",
            content=f"Global {token} unapproved draft note",
            approved=False,
        )
        async with db.begin() as connection:
            connection.add_all([global_approved, global_draft])
        global_ids.extend([global_approved.id, global_draft.id])

        project_a_mem = await call(
            db,
            save_or_update_memory,
            project_id=project_a.id,
            session_id=session_a.id,
            content=f"Project A {token} {calibration_token} result",
            approved=True,
        )
        project_b_mem = await call(
            db,
            save_or_update_memory,
            project_id=project_b.id,
            session_id=session_b.id,
            content=f"Project B {token} private metric",
            approved=True,
        )
        project_a_draft = await call(
            db,
            save_or_update_memory,
            project_id=project_a.id,
            session_id=session_a.id,
            content=f"Pending {token} calibration proposal",
            approved=False,
        )

        project_a_only = await call(db, search_memories, token, project_id=project_a.id)
        assert [m.id for m in project_a_only] == [project_a_mem.id]

        project_a_all = await call(
            db, search_memories, token, project_id=project_a.id, include_unapproved=True
        )
        assert {m.id for m in project_a_all} == {project_a_mem.id, project_a_draft.id}

        # Tiered recall returns project facts first, then approved global facts (never drafts).
        tiered_hits = await call(
            db, search_memories, token, project_id=project_a.id, include_global=True
        )
        assert [m.id for m in tiered_hits] == [project_a_mem.id, global_approved.id]
        assert project_b_mem.id not in {m.id for m in tiered_hits}
        assert global_draft.id not in {m.id for m in tiered_hits}

        # Multi-word conversational prompt with extra words still matches via relaxed OR fallback.
        conversational_hits = await call(
            db,
            search_memories,
            f"{token} unmatched{uuid4().hex[:8]}",
            project_id=project_a.id,
            include_global=True,
        )
        assert {m.id for m in conversational_hits} == {global_approved.id, project_a_mem.id}
        assert project_b_mem.id not in {m.id for m in conversational_hits}

        # Fixture-specific terms keep both overlap cases independent of existing global memories.
        unmatched_terms = f"samples{uuid4().hex[:8]} analysis{uuid4().hex[:8]}"
        incidental_prompt = f"{token} {unmatched_terms}"
        assert (
            await call(
                db, search_memories, incidental_prompt, project_id=project_a.id, include_global=True
            )
            == []
        )
        topical_prompt = f"{token} {calibration_token} {unmatched_terms}"
        topical_hits = await call(
            db, search_memories, topical_prompt, project_id=project_a.id, include_global=True
        )
        assert [m.id for m in topical_hits] == [project_a_mem.id]

        ledger_terms = " ".join(f"ledger{row:05d}" for row in range(50_000))
        large_prompt_hits = await call(
            db,
            search_memories,
            f"{topical_prompt} {ledger_terms}",
            project_id=project_a.id,
            include_global=True,
        )
        assert [m.id for m in large_prompt_hits] == [project_a_mem.id]

        # Ordinary prompts without lexical matches should not receive arbitrary memories.
        assert (
            await call(
                db,
                search_memories,
                f"unmatched{uuid4().hex[:8]}",
                project_id=project_a.id,
                include_global=True,
            )
            == []
        )
        synthesis_memories = await call(db, list_approved_session_memories, session_a.id)
        assert [memory.id for memory in synthesis_memories] == [project_a_mem.id]

        updated_project_a = await call(
            db,
            save_or_update_memory,
            project_id=project_a.id,
            session_id=session_a.id,
            content=f"Project A {token} revised calibration schema",
            approved=True,
            memory_id=project_a_mem.id,
        )
        assert updated_project_a.id == project_a_mem.id
        assert "revised calibration schema" in updated_project_a.content

        # Updating a fact outside its project or attempting to overwrite a global fact fails.
        for bad_id in (project_a_mem.id, global_approved.id):
            with pytest.raises(LookupError):
                await call(
                    db,
                    save_or_update_memory,
                    project_id=project_b.id,
                    session_id=session_b.id,
                    content="Wrong scope update",
                    approved=True,
                    memory_id=bad_id,
                )
    finally:
        async with db.begin() as connection:
            if global_ids:
                await connection.execute(delete(Memory).where(Memory.id.in_(global_ids)))
        await _delete_projects(db, project_a.id, project_b.id)


async def test_review_memories_search_scope_and_keyset(db: SessionFactory) -> None:
    project = await _make_project(db, "Memory review")
    session = await create_session(
        db, project_id=project.id, user_id=WORKSPACE_USER_ID, title="Memory review"
    )
    other = await create_session(
        db, project_id=project.id, user_id=WORKSPACE_USER_ID, title="Other memory review"
    )
    token = f"orbit{uuid4().hex[:8]}"
    try:
        global_fact = Memory(
            kind="fact",
            scope="global",
            content=f"{token} global fact",
            approved=True,
        )
        async with db.begin() as connection:
            connection.add(global_fact)
        fact = await call(
            db,
            save_or_update_memory,
            project_id=project.id,
            session_id=session.id,
            content=f"{token} source fact",
            approved=False,
        )
        procedures = []
        for scope in ("global", "session", "session"):
            run = await start_run(db, session.id, "Memory review source", user_id=WORKSPACE_USER_ID)
            assert await finish_run(db, run.id, status="completed")
            memory = await call(
                db,
                save_turn_memory,
                session.id,
                run.id,
                user_id=WORKSPACE_USER_ID,
                content=f"{token} calibration procedure",
                skill_name=None,
            )
            async with db.begin() as connection:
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
        async with db() as connection:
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
        async with db.begin() as connection:
            await connection.execute(delete(Memory).where(Memory.id == local.id))
        async with db() as connection:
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
        async with db.begin() as connection:
            await connection.execute(
                update(Session).where(Session.id == session.id).values(deleting=True)
            )
        async with db() as connection:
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
        async with db.begin() as connection:
            await connection.execute(delete(Memory).where(Memory.content.startswith(token)))
        await _delete_projects(db, project.id)


async def test_procedure_recall_requires_approval_scope_and_context(
    db: SessionFactory,
) -> None:
    project_a = await _make_project(db, "Procedure recall A")
    project_b = await _make_project(db, "Procedure recall B")
    session = await create_session(
        db, project_id=project_a.id, user_id=WORKSPACE_USER_ID, title="Procedure recall"
    )
    shared = []
    try:
        other = await create_session(
            db,
            project_id=project_b.id,
            user_id=WORKSPACE_USER_ID,
            title="Cross-project procedure recall",
        )
        typed = await start_run(db, session.id, "Compare web citations", user_id=WORKSPACE_USER_ID)
        assert await finish_run(db, typed.id, status="completed")
        generic = await start_run(
            db, session.id, "Verify migration revisions", user_id=WORKSPACE_USER_ID
        )
        assert await finish_run(db, generic.id, status="completed")
        assert (
            await call(db, get_turn_for_refinement, other.id, typed.id, user_id=WORKSPACE_USER_ID)
            is None
        )
        procedure_query = f"Narrow the source after a truncated extract {uuid4().hex}"

        targeted, duplicate = await asyncio.gather(
            *(
                call(
                    db,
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
            db, get_turn_for_refinement, session.id, typed.id, user_id=WORKSPACE_USER_ID
        )
        assert source is not None and source[1] is not None and source[1].id == targeted.id
        query = f"Verify migration revisions {uuid4().hex}"
        general = await call(
            db,
            save_turn_memory,
            session.id,
            generic.id,
            user_id=WORKSPACE_USER_ID,
            content=f"{query} before deploying.",
            skill_name=None,
        )
        shared.extend([targeted.id, general.id])
        assert (
            await call(db, recall_procedures, session.id, query, ["web-research"], project_a.id)
            == []
        )
        async with db.begin() as connection:
            await connection.execute(
                update(Memory).where(Memory.session_id == session.id).values(approved=True)
            )
        recalled = await call(
            db, recall_procedures, session.id, query, ["web-research"], project_a.id
        )
        assert [memory.id for memory in recalled] == [targeted.id, general.id]
        recalled = await call(db, recall_procedures, session.id, query, ["xlsx"], project_a.id)
        assert [memory.id for memory in recalled] == [general.id]
        assert targeted.id not in {
            memory.id
            for memory in await call(
                db, recall_procedures, other.id, procedure_query, ["web-research"], project_b.id
            )
        }

        facts = await call(
            db, search_memories, query, project_id=project_a.id, include_unapproved=True
        )
        assert general.id not in {memory.id for memory in facts}
        with pytest.raises(LookupError):
            await call(
                db,
                save_or_update_memory,
                project_id=project_a.id,
                session_id=session.id,
                content="Attempted fact update",
                memory_id=targeted.id,
            )
        async with db.begin() as connection:
            await connection.execute(
                update(Memory)
                .where(Memory.id == targeted.id)
                .values(scope="global", session_id=None)
            )
        recalled = await call(
            db, recall_procedures, other.id, procedure_query, ["web-research"], project_b.id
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
                    db, recall_procedures, other.id, task, skills, project_b.id
                )
            }
        recalled = await call(
            db,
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
                db, search_memories, procedure_query, project_id=project_b.id, include_global=True
            )
        }
        async with db.begin() as connection:
            await connection.execute(
                update(Memory).where(Memory.id == targeted.id).values(approved=False)
            )
        assert targeted.id not in {
            memory.id
            for memory in await call(
                db, recall_procedures, other.id, procedure_query, ["web-research"], project_b.id
            )
        }
        async with db.begin() as connection:
            await connection.execute(
                update(Memory)
                .where(Memory.id == general.id)
                .values(scope="global", session_id=None)
            )
        recalled = await call(db, recall_procedures, other.id, query, [], project_b.id)
        assert recalled[0].id == general.id
        async with db.begin() as connection:
            await connection.execute(
                update(Memory).where(Memory.id == targeted.id).values(approved=True)
            )
            await connection.execute(delete(Session).where(Session.id == session.id))
        # Deleting a thread keeps the procedures it shared with every thread.
        recalled = await call(db, recall_procedures, other.id, query, [], project_b.id)
        assert recalled[0].id == general.id
        assert recalled[0].origin_session_id is None and recalled[0].origin_run_id is None
    finally:
        async with db.begin() as connection:
            await connection.execute(delete(Memory).where(Memory.id.in_(shared)))
        await _delete_projects(db, project_a.id, project_b.id)


async def test_workspace_settings_overrides_lifecycle(db: SessionFactory) -> None:
    async with db() as connection:
        existing = await connection.get(WorkspaceSettings, 1)
        prior_exists = existing is not None
        prior_overrides = dict(existing.overrides) if existing is not None else None
    try:
        assert await reset_workspace_settings_overrides(db) == {}
        assert await get_workspace_settings_overrides(db) == {}

        merged = await update_workspace_settings_overrides(
            db, {"rlm_max_iters": 12, "daytona_target": "us"}
        )
        assert merged == {"rlm_max_iters": 12, "daytona_target": "us"}
        assert await get_workspace_settings_overrides(db) == merged

        patched = await update_workspace_settings_overrides(
            db, {"rlm_max_depth": 5, "daytona_target": None}
        )
        assert patched == {"rlm_max_iters": 12, "rlm_max_depth": 5}
        assert await get_workspace_settings_overrides(db) == patched

        assert await reset_workspace_settings_overrides(db) == {}
        assert await get_workspace_settings_overrides(db) == {}
    finally:
        async with db.begin() as connection:
            if not prior_exists:
                await connection.execute(delete(WorkspaceSettings).where(WorkspaceSettings.id == 1))
            else:
                await connection.execute(
                    insert(WorkspaceSettings)
                    .values(id=1, overrides=prior_overrides or {})
                    .on_conflict_do_update(
                        index_elements=[WorkspaceSettings.id],
                        set_={"overrides": prior_overrides or {}, "updated_at": func.now()},
                    )
                )
