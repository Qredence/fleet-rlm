"""Sessions, root and child runs, and turn history."""

from collections.abc import Callable
from datetime import timedelta
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    SmallInteger,
    Text,
    Uuid,
    case,
    cast,
    func,
    literal,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB, JSONPATH, insert
from sqlalchemy.ext.asyncio import AsyncSession

from .core import _completed_turns, _lock_session, _on_conflict, _require_active_root
from .files import _publish_files
from .models import (
    _ROOT_LOCK_INDEX,
    SESSION_WRITE_LOCK,
    Deliverable,
    JsonObject,
    Memory,
    MemoryScope,
    Project,
    Run,
    Session,
    SessionFactory,
    SessionNotFoundError,
    StagedFile,
    TerminalStatus,
    TurnConflictError,
    UploadConflictError,
    WorkspaceSettings,
    upload_is_active,
)
from .projects import lock_active_project, lock_member, policy_snapshot
from .providers import lock_model_providers


async def insert_session(
    connection: AsyncSession,
    *,
    title: str,
    model_override: str | None = None,
    project_id: UUID | None = None,
) -> Session:
    if project_id is not None:
        await lock_active_project(connection, project_id)
    await lock_model_providers(connection, (model_override,))
    session = Session(title=title, model_override=model_override, project_id=project_id)
    connection.add(session)
    return session


async def create_session(
    db: SessionFactory,
    *,
    title: str = "New session",
    model_override: str | None = None,
    project_id: UUID | None = None,
) -> Session:
    async with db.begin() as connection:
        session = await insert_session(
            connection, title=title, model_override=model_override, project_id=project_id
        )
    return session


async def get_session_or_raise(db: SessionFactory, session_id: UUID) -> Session:
    async with db() as connection:
        session = await connection.get(Session, session_id)
        if session is None or session.deleting:
            raise SessionNotFoundError(f"Session {session_id} does not exist")
        return session


async def rebind_session_sandbox(
    db: SessionFactory,
    session_id: UUID,
    sandbox_id: str | None,
    *,
    expected: str | None = None,
    owner_run_id: UUID | None = None,
    allocation_name: str | None = None,
) -> tuple[str | None, bool]:
    """Compare-and-swap the current allocation without holding a provider connection."""
    async with db.begin() as connection:
        session = await _lock_session(connection, session_id)
        if owner_run_id is not None:
            await _require_active_root(connection, session_id, owner_run_id)
        if session.daytona_sandbox_id != expected:
            return session.daytona_sandbox_id, False
        if allocation_name is not None:
            if session.pending_sandbox_name != allocation_name:
                return session.daytona_sandbox_id, False
            session.pending_sandbox_name = None
        session.daytona_sandbox_id = sandbox_id
        session.sandbox_needs_cleanup = False
        return sandbox_id, True


async def reserve_session_sandbox(
    db: SessionFactory, session_id: UUID, owner_run_id: UUID, *, expected: str | None
) -> tuple[str, bool]:
    """Commit the create identity before sending the provider request."""
    async with db.begin() as connection:
        session = await _lock_session(connection, session_id)
        await _require_active_root(connection, session_id, owner_run_id)
        if session.daytona_sandbox_id != expected:
            raise TurnConflictError("Workspace allocation changed while reserving a sandbox")
        if session.pending_sandbox_name is not None:
            return session.pending_sandbox_name, True
        name = f"fleet-{owner_run_id.hex}"
        session.pending_sandbox_name = name
        return name, False


async def acquire_root_run(
    db: SessionFactory,
    session_id: UUID,
    prompt: str,
    admit: Callable[[dict | None], None] | None = None,
) -> Run:
    """Admit a root run. `admit` checks the frozen project policy and may reject the turn."""
    # One server-generated UUID identifies both the row and its run tree.
    root = select(func.uuidv7(type_=Uuid).label("id")).cte()

    def statement(revision: int | None, policy: dict | None):
        overrides = select(WorkspaceSettings.overrides_json).where(WorkspaceSettings.id == 1)
        return (
            insert(Run)
            .from_select(
                [
                    "id",
                    "session_id",
                    "root_run_id",
                    "depth",
                    "kind",
                    "prompt",
                    "project_revision",
                    "settings_snapshot",
                    "project_policy",
                ],
                select(
                    root.c.id,
                    literal(session_id, Uuid),
                    root.c.id,
                    literal(0, SmallInteger),
                    literal("root", Text),
                    literal(prompt, Text),
                    literal(revision, BigInteger),
                    # Freeze the nonsecret workspace overrides this turn runs with.
                    func.coalesce(overrides.scalar_subquery(), literal({}, JSONB)),
                    literal(policy, JSONB(none_as_null=True)),
                ),
            )
            .returning(Run)
        )

    with _on_conflict(
        _ROOT_LOCK_INDEX, TurnConflictError(f"Session {session_id} already has a running root")
    ):
        async with db.begin() as connection:
            session = await lock_member(connection, session_id)
            if upload_is_active(session):
                raise UploadConflictError(f"Session {session_id} already has an upload in progress")
            if session.upload_key is not None:
                session.upload_key = session.upload_started_at = None
            if session.title == "New session":
                previous_root = await connection.scalar(
                    select(Run.id).where(Run.session_id == session_id, Run.kind == "root").limit(1)
                )
                if previous_root is None:
                    title = " ".join(prompt.split())
                    if title:
                        session.title = title if len(title) <= 80 else title[:79].rstrip() + "…"
            # The shared project lock holds this view stable until the root row exists.
            project = (
                await connection.get(Project, session.project_id)
                if session.project_id is not None
                else None
            )
            policy = policy_snapshot(project) if project is not None else None
            if admit is not None:
                admit(policy)
            revision = project.revision if project is not None else None
            return (await connection.scalars(statement(revision, policy))).one()


async def create_child_run(
    db: SessionFactory,
    parent_run_id: UUID,
    *,
    kind: Literal["subagent", "llm_query"],
    prompt: str,
) -> Run:
    if kind not in ("subagent", "llm_query"):
        raise ValueError("create_child_run requires a child kind")

    async with db.begin() as connection:
        root_id = await connection.scalar(select(Run.root_run_id).where(Run.id == parent_run_id))
        if root_id is None:
            raise LookupError(f"Parent run {parent_run_id} does not exist")

        # Lock root before parent. Shared row locks admit siblings but serialize with finish/reap.
        root = await connection.get(Run, root_id, with_for_update={"read": True})
        parent = (
            root
            if parent_run_id == root_id
            else await connection.get(Run, parent_run_id, with_for_update={"read": True})
        )
        if root is None or root.status != "running" or parent is None or parent.status != "running":
            raise TurnConflictError(f"Parent run {parent_run_id} is no longer active")

        child = Run(
            session_id=parent.session_id,
            parent_run_id=parent.id,
            root_run_id=root.id,
            depth=parent.depth + 1,
            kind=kind,
            prompt=prompt,
        )
        connection.add(child)
    return child


def transcript_value(value: Any) -> Any:
    """Represent NUL in transcript text visibly. Postgres text and JSONB reject U+0000."""
    if isinstance(value, str):
        return value.replace("\x00", "␀")
    if isinstance(value, list):
        return [transcript_value(item) for item in value]
    if isinstance(value, dict):
        # Keep field names intact. Invalid object keys must fail rather than collide.
        return {key: transcript_value(item) for key, item in value.items()}
    return value


async def finish_run(
    db: SessionFactory,
    run_id: UUID,
    *,
    status: TerminalStatus,
    answer: str | None = None,
    ui_parts: list[JsonObject] | None = None,
    error: str | None = None,
    history_json: JsonObject | None = None,
    files: list[StagedFile] | None = None,
    declared_paths: tuple[str, ...] = (),
    retire_sandbox_id: str | None = None,
    child_snapshots: dict[UUID, list[JsonObject]] | None = None,
    project_inputs: list[JsonObject] | None = None,
) -> bool:
    """Commit the terminal result and related root updates. Return false on a late retry."""
    if status not in ("completed", "failed", "cancelled"):
        raise ValueError("finish_run requires a terminal status")

    async with db.begin() as connection:
        await connection.scalar(
            select(Session.id)
            .join(Run, Run.session_id == Session.id)
            .where(Run.id == run_id, Run.parent_run_id.is_(None), Run.status == "running")
            .with_for_update(of=Session, key_share=True)
        )
        result = await connection.execute(
            update(Run)
            .where(Run.id == run_id, Run.status == "running")
            .values(
                status=status,
                answer=transcript_value(answer),
                ui_parts=transcript_value(ui_parts or []),
                error=transcript_value(error),
                finished_at=func.now(),
                **({"project_inputs": project_inputs} if project_inputs is not None else {}),
            )
            .returning(Run.session_id, Run.parent_run_id)
        )
        row = result.one_or_none()
        if row is None:
            return False
        if row.parent_run_id is None and status != "completed":
            # The root update serializes this sweep with child admission.
            running_children = (
                update(Run)
                .where(
                    Run.root_run_id == run_id,
                    Run.parent_run_id.is_not(None),
                    Run.status == "running",
                )
                .values(status=status, finished_at=func.now())
            )
            if child_snapshots:
                snapshots = {
                    child_id: literal(transcript_value(parts), type_=JSONB)
                    for child_id, parts in child_snapshots.items()
                }
                running_children = running_children.values(
                    ui_parts=case(snapshots, value=Run.id, else_=Run.ui_parts)
                )
            await connection.execute(running_children)
        if row.parent_run_id is None and history_json is not None:
            await connection.execute(
                update(Session)
                .where(Session.id == row.session_id)
                .values(history_json=transcript_value(history_json))
            )
        if row.parent_run_id is None and retire_sandbox_id is not None:
            await connection.execute(
                update(Session)
                .where(
                    Session.id == row.session_id, Session.daytona_sandbox_id == retire_sandbox_id
                )
                .values(sandbox_needs_cleanup=True)
            )
        if files:
            published = await _publish_files(
                connection, row.session_id, files, origin_run_id=run_id
            )
            if status == "completed" and row.parent_run_id is None:
                paths = {path.removeprefix("/workspace/") for path in declared_paths}
                connection.add_all(
                    Deliverable(
                        run_id=run_id,
                        file_id=file.id,
                        path=file.path,
                        object_key=file.object_key,
                        sha256=file.sha256,
                        size_bytes=file.size_bytes,
                    )
                    for file in published
                    if file.kind == "artifact"
                    and file.path.startswith("artifacts/")
                    and file.path in paths
                )
    return True


async def reap_stale_runs(
    db: SessionFactory,
    timeout_seconds: int,
    *,
    session_id: UUID | None = None,
) -> int:
    """Fail expired runs and running descendants of expired roots in one transaction."""
    cutoff = func.now() - timedelta(seconds=timeout_seconds)
    running = [Run.status == "running"]
    if session_id is not None:
        running.append(Run.session_id == session_id)
    expired = (
        update(Run)
        .where(*running)
        .values(status="failed", error="Run expired", finished_at=func.now())
    )
    root_expired = (Run.parent_run_id.is_(None), Run.created_at < cutoff)
    async with db.begin() as connection:
        candidates = select(Run.session_id).where(*running, *root_expired)
        sessions = (
            await connection.scalars(
                select(Session)
                .where(Session.id.in_(candidates))
                .order_by(Session.id)
                .with_for_update(key_share=True)
            )
        ).all()
        roots = (
            await connection.execute(
                expired.where(
                    *root_expired, Run.session_id.in_([session.id for session in sessions])
                ).returning(Run.id, Run.session_id)
            )
        ).all()
        expired_sessions = {root.session_id for root in roots}
        for session in sessions:
            if session.id in expired_sessions and session.daytona_sandbox_id is not None:
                session.sandbox_needs_cleanup = True
        child_condition = Run.created_at < cutoff
        if roots:
            child_condition = child_condition | Run.root_run_id.in_([root.id for root in roots])
        children = await connection.execute(
            expired.where(
                Run.parent_run_id.is_not(None),
                child_condition,
            ).execution_options(synchronize_session=False)
        )
        reaped_children = max(getattr(children, "rowcount", 0) or 0, 0)
        return len(roots) + reaped_children


async def list_deleting_sessions(db: SessionFactory, limit: int) -> tuple[list[Session], int]:
    """Oldest sessions already marked deleting, and how many are marked in total."""
    async with db() as connection:
        rows = await connection.scalars(
            select(Session)
            .where(Session.deleting.is_(True))
            .order_by(Session.updated_at, Session.id)
            .limit(limit)
        )
        sessions = list(rows)
        total = await connection.scalar(
            select(func.count()).select_from(Session).where(Session.deleting.is_(True))
        )
    return sessions, int(total or 0)


async def get_session_ui_message_page(
    db: SessionFactory, session_id: UUID, *, limit: int | None = None, before: UUID | None = None
) -> tuple[list[JsonObject], UUID | None]:
    query = select(Run.id, Run.prompt, Run.ui_parts).where(
        Run.session_id == session_id,
        Run.parent_run_id.is_(None),
        Run.status != "running",
    )
    if before is not None:
        query = query.where(Run.id < before)
    if limit is None:
        query = query.order_by(Run.id)
    else:
        query = query.order_by(Run.id.desc()).limit(limit + 1)
    async with db() as connection:
        runs = (await connection.execute(query)).all()

    next_before = None
    if limit is not None:
        if len(runs) > limit:
            next_before = runs[limit - 1].id
        runs = list(reversed(runs[:limit]))

    messages = []
    for run_id, prompt, ui_parts in runs:
        messages.append(
            {
                "id": f"{run_id}:user",
                "role": "user",
                "parts": [{"type": "text", "text": prompt}],
            }
        )
        if ui_parts:
            messages.append({"id": str(run_id), "role": "assistant", "parts": ui_parts})
    return messages, next_before


def _session_root(session_id: UUID, run_id: UUID, *columns):
    return (
        select(*columns)
        .join(Session, Session.id == Run.session_id)
        .where(
            Run.id == run_id,
            Run.session_id == session_id,
            Run.parent_run_id.is_(None),
            Session.deleting.is_(False),
        )
    )


async def get_turn_for_refinement(
    db: SessionFactory, session_id: UUID, run_id: UUID
) -> tuple[Run, Memory | None] | None:
    query = _session_root(session_id, run_id, Run, Memory).outerjoin(
        Memory, Memory.source_run_id == Run.id
    )
    async with db() as connection:
        row = (await connection.execute(query)).one_or_none()
        return (row[0], row[1]) if row is not None else None


async def get_turn_trace_context(
    db: SessionFactory, session_id: UUID, run_id: UUID
) -> tuple[str, list[JsonObject]] | None:
    query = _session_root(session_id, run_id, Run.prompt, Run.ui_parts).where(
        Run.status != "running"
    )
    async with db() as connection:
        row = (await connection.execute(query)).one_or_none()
        return (row[0], row[1]) if row is not None else None


async def save_turn_memory(
    db: SessionFactory,
    session_id: UUID,
    run_id: UUID,
    *,
    content: str,
    skill_name: str | None,
    suggested_scope: MemoryScope | None = None,
) -> Memory:
    async with db.begin() as connection:
        # Recheck the source after the model call and serialize concurrent saves for this session.
        source = await connection.scalar(
            select(Session.id)
            .join(Run, Run.session_id == Session.id)
            .where(
                Session.id == session_id,
                Session.deleting.is_(False),
                Run.id == run_id,
                Run.parent_run_id.is_(None),
                Run.status == "completed",
            )
            .with_for_update(of=Session, **SESSION_WRITE_LOCK)
        )
        if source is None:
            raise SessionNotFoundError(session_id)
        existing = await connection.scalar(select(Memory).where(Memory.source_run_id == run_id))
        if existing is not None:
            return existing
        memory = Memory(
            session_id=session_id,
            source_run_id=run_id,
            content=content,
            skill_name=skill_name,
            procedure_scope="session",
            suggested_scope=suggested_scope,
        )
        connection.add(memory)
    return memory


async def get_session_prior_turns(
    db: SessionFactory, session_id: UUID, *, max_turns: int, max_chars: int
) -> list[dict[str, str]]:
    """Read bounded prompt/answer pairs from previous successful root turns."""
    if max_turns <= 0 or max_chars <= 0:
        return []
    async with db() as connection:
        rows = (
            await connection.execute(
                select(
                    Run.id,
                    func.length(Run.prompt),
                    func.left(Run.prompt, max_chars),
                    func.left(Run.answer, max_chars),
                    func.jsonb_path_query_first(
                        Run.ui_parts, cast('$[*] ? (@.type == "data-turn-details").data', JSONPATH)
                    ),
                )
                .where(*_completed_turns(session_id))
                .order_by(Run.id.desc())
                .limit(max_turns)
            )
        ).all()

    turns = []
    remaining = max_chars
    for run_id, prompt_length, prompt, answer, details in rows:
        if remaining == 0 and prompt_length <= max_chars:
            continue
        user = prompt[:remaining]
        assistant = answer[: remaining - len(user)]
        turn = (
            {"user_run_id": str(run_id), "user_excerpt": user, "assistant": assistant}
            if len(user) < prompt_length
            else {"user": user, "assistant": assistant}
        )
        if details and details.get("runtime") == "dspy.RLM":
            turn["runtime"] = (
                f"dspy.RLM, {details['root_actions']} root actions, "
                f"{details['child_rlms']} child RLMs started, "
                f"{details['sub_lm_queries']} sub-LM queries launched. "
                f"Completion: {details['completion']}."
            )
        turns.append(turn)
        remaining -= len(user) + len(assistant)
    turns.reverse()
    return turns


async def get_session_prior_prompt(db: SessionFactory, session_id: UUID, run_id: UUID) -> str:
    async with db() as connection:
        prompt = await connection.scalar(
            select(Run.prompt).where(Run.id == run_id, *_completed_turns(session_id))
        )
    if prompt is None:
        raise ValueError("Saved user message is unavailable")
    return prompt


async def list_saved_results(
    db: SessionFactory, session_id: UUID, before: UUID | None = None
) -> list[dict[str, str]]:
    query = select(Run.id, func.left(Run.prompt, 160), func.left(Run.answer, 160)).where(
        *_completed_turns(session_id)
    )
    if before is not None:
        query = query.where(Run.id < before)
    async with db() as connection:
        rows = (await connection.execute(query.order_by(Run.id.desc()).limit(20))).all()
    return [
        {"run_id": str(run_id), "question": prompt, "result_excerpt": answer}
        for run_id, prompt, answer in rows
    ]


async def get_saved_result(db: SessionFactory, session_id: UUID, run_id: UUID) -> str:
    async with db() as connection:
        answer = await connection.scalar(
            select(Run.answer).where(Run.id == run_id, *_completed_turns(session_id))
        )
    if answer is None:
        raise ValueError("Saved result is unavailable")
    return answer
