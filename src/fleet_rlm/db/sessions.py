"""Sessions, their runs and their files."""

from collections.abc import Callable, Iterable
from datetime import timedelta
from pathlib import PurePosixPath
from typing import Any
from uuid import UUID

from sqlalchemy import (
    Text,
    cast,
    delete,
    exists,
    func,
    literal,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB, JSONPATH, insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from fleet_rlm.db.core import completed_turns, lock_session, on_conflict, require_running
from fleet_rlm.db.models import (
    INLINE_DOCUMENT_MIN_CHARS,
    INLINE_DOCUMENT_PREFIX,
    RUNNING_INDEX,
    File,
    JsonObject,
    Project,
    ProjectFile,
    Run,
    RunFile,
    Session,
    SessionFactory,
    SessionNotFoundError,
    StagedFile,
    StoredObject,
    TerminalStatus,
    TurnConflictError,
    WorkspaceSettings,
)
from fleet_rlm.db.projects import (
    ProjectError,
    lock_active_project,
    lock_member,
    policy_snapshot,
    share_results,
)
from fleet_rlm.db.providers import lock_model_providers

# An upload records its object first and its file last. This is longer than any upload takes.
_UPLOAD_TIME = timedelta(hours=1)


def inline_document_path(run_id: UUID) -> str:
    return f"{INLINE_DOCUMENT_PREFIX}{run_id}.txt"


async def list_unpublished_inline_documents(db: AsyncSession, session_id: UUID) -> list[UUID]:
    registered = select(File.id).where(
        File.session_id == session_id,
        File.path == literal(INLINE_DOCUMENT_PREFIX) + cast(Run.id, Text) + literal(".txt"),
    )
    rows = await db.scalars(
        select(Run.id)
        .where(
            *completed_turns(session_id),
            func.length(Run.prompt) > INLINE_DOCUMENT_MIN_CHARS,
            ~registered.exists(),
        )
        .order_by(Run.id)
    )
    return list(rows)


async def list_session_files(db: AsyncSession, session_id: UUID) -> list[File]:
    return list(
        await db.scalars(select(File).where(File.session_id == session_id).order_by(File.path))
    )


async def require_file_version(db: AsyncSession, session_id: UUID, path: str, sha256: str) -> None:
    """Refuse an edit of a missing or newer file. The caller holds the session's row lock."""
    current = await db.scalar(
        select(StoredObject.sha256)
        .join(File)
        .where(File.session_id == session_id, File.path == path)
    )
    if current is None:
        raise ProjectError("File not found", 404)
    if current != sha256:
        raise ProjectError("File changed since it was opened")


def replaced_file_paths(existing: Iterable[str], new: Iterable[str]) -> list[str]:
    replacements = {PurePosixPath(name) for name in new}
    ancestors = {parent for path in replacements for parent in path.parents}
    if replacements & ancestors:
        raise ValueError("Artifact paths cannot be both files and directories")

    shadowed = []
    for name in existing:
        path = PurePosixPath(name)
        if path in ancestors or any(parent in replacements for parent in path.parents):
            shadowed.append(name)
    return shadowed


async def publish_files(
    db: AsyncSession, session_id: UUID, files: list[StagedFile], *, run_id: UUID | None = None
) -> list[File]:
    """Point the thread's paths at these objects. The caller holds the session's row lock."""
    paths = await db.scalars(select(File.path).where(File.session_id == session_id))
    if shadowed := replaced_file_paths(paths, [file.path for file in files]):
        await db.execute(delete(File).where(File.session_id == session_id, File.path.in_(shadowed)))
    published = []
    for file in files:
        values = {"object_key": file.object.key, "kind": file.kind, "origin_run_id": run_id}
        rows = await db.scalars(
            insert(File)
            .values(session_id=session_id, path=file.path, **values)
            .on_conflict_do_update(constraint="uq_files_session_path", set_=values)
            .returning(File)
            .options(selectinload(File.object))
            .execution_options(populate_existing=True)
        )
        published.append(rows.one())
    return published


async def publish_turn_inputs(
    db: AsyncSession, session_id: UUID, run_id: UUID, files: list[StagedFile]
) -> None:
    await lock_session(db, session_id)
    await require_running(db, session_id, run_id)
    await publish_files(db, session_id, files, run_id=run_id)


async def retain_run_files(db: AsyncSession, session_id: UUID, run_id: UUID) -> None:
    """Keep the thread's files as the run left them. The caller holds the session's row lock."""
    await db.execute(
        insert(RunFile).from_select(
            ["run_id", "path", "object_key", "role"],
            select(literal(run_id), File.path, File.object_key, File.kind).where(
                File.session_id == session_id
            ),
        )
    )


async def delete_unused_objects(db: AsyncSession, limit: int) -> list[str]:
    """Delete the records of up to `limit` objects that no file points at. Return their keys."""
    unused = [
        ~exists().where(model.object_key == StoredObject.key)
        for model in (File, ProjectFile, RunFile)
    ]
    keys = await db.scalars(
        select(StoredObject.key)
        .where(StoredObject.created_at < func.now() - _UPLOAD_TIME, *unused)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    # A file can start using an object just before its lock. This second look sees that file.
    deleted = await db.scalars(
        delete(StoredObject)
        .where(StoredObject.key.in_(keys.all()), *unused)
        .returning(StoredObject.key)
    )
    return list(deleted)


async def insert_session(
    connection: AsyncSession,
    *,
    project_id: UUID,
    title: str,
    model_override: str | None = None,
) -> Session:
    await lock_active_project(connection, project_id)
    await lock_model_providers(connection, (model_override,))
    session = Session(title=title, model_override=model_override, project_id=project_id)
    connection.add(session)
    return session


async def create_session(
    db: SessionFactory,
    *,
    project_id: UUID,
    title: str = "New session",
    model_override: str | None = None,
) -> Session:
    async with db.begin() as connection:
        session = await insert_session(
            connection, project_id=project_id, title=title, model_override=model_override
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
        session = await lock_session(connection, session_id)
        if owner_run_id is not None:
            await require_running(connection, session_id, owner_run_id)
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
        session = await lock_session(connection, session_id)
        await require_running(connection, session_id, owner_run_id)
        if session.daytona_sandbox_id != expected:
            raise TurnConflictError("Workspace allocation changed while reserving a sandbox")
        if session.pending_sandbox_name is not None:
            return session.pending_sandbox_name, True
        name = f"fleet-{owner_run_id.hex}"
        session.pending_sandbox_name = name
        return name, False


async def start_run(
    db: SessionFactory,
    session_id: UUID,
    prompt: str,
    admit: Callable[[dict], None] | None = None,
) -> Run:
    """Admit a turn. `admit` checks the frozen project policy and may reject it."""
    busy = TurnConflictError(f"Session {session_id} already has a running turn")
    with on_conflict(RUNNING_INDEX, busy):
        async with db.begin() as connection:
            session = await lock_member(connection, session_id)
            if session.title == "New session" and not await connection.scalar(
                select(Run.id).where(Run.session_id == session_id).limit(1)
            ):
                title = " ".join(prompt.split())
                if title:
                    session.title = title if len(title) <= 80 else title[:79].rstrip() + "…"
            # The shared project lock holds this view stable until the run row exists.
            project = await connection.get_one(Project, session.project_id)
            policy = policy_snapshot(project)
            if admit is not None:
                admit(policy)
            overrides = select(WorkspaceSettings.overrides).where(WorkspaceSettings.id == 1)
            run = insert(Run).values(
                session_id=session_id,
                prompt=prompt,
                project_revision=project.revision,
                # Freeze the nonsecret workspace overrides this turn runs with.
                settings_snapshot=func.coalesce(overrides.scalar_subquery(), literal({}, JSONB)),
                project_policy=policy,
            )
            return (await connection.scalars(run.returning(Run))).one()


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
    files: list[StagedFile] | None = None,
    results: dict[str, str] | None = None,
    retire_sandbox_id: str | None = None,
    project_inputs: list[JsonObject] | None = None,
) -> bool:
    """Commit how the turn ended, with its files. Return false on a late retry.

    `results` maps the files to share to their path in the thread's project.
    """
    if status not in ("completed", "failed", "cancelled"):
        raise ValueError("finish_run requires a terminal status")

    async with db.begin() as connection:
        project = None
        if results:  # Every writer locks the project before the session.
            project = await connection.scalar(
                select(Project)
                .join(Session)
                .join(Run)
                .where(Run.id == run_id)
                .with_for_update(of=Project)
            )
        session = await connection.scalar(
            select(Session)
            .join(Run, Run.session_id == Session.id)
            .where(Run.id == run_id, Run.status == "running")
            .with_for_update(of=Session, key_share=True)
        )
        finished = await connection.scalar(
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
            .returning(Run.id)
        )
        if session is None or finished is None:
            return False
        if status == "completed":
            session.updated_at = func.now()
        if retire_sandbox_id is not None and session.daytona_sandbox_id == retire_sandbox_id:
            session.sandbox_needs_cleanup = True
        if files:
            published = await publish_files(connection, session.id, files, run_id=run_id)
            if project is not None and results:
                await share_results(connection, project, published, results)
        if status == "completed":
            await retain_run_files(connection, session.id, run_id)
    return True


async def reap_stale_runs(
    db: SessionFactory,
    timeout_seconds: int,
    *,
    session_id: UUID | None = None,
) -> int:
    """Fail turns that outlived their time and mark their sandboxes for cleanup."""
    cutoff = func.now() - timedelta(seconds=timeout_seconds)
    stale = [Run.status == "running", Run.created_at < cutoff]
    if session_id is not None:
        stale.append(Run.session_id == session_id)
    async with db.begin() as connection:
        sessions = (
            await connection.scalars(
                select(Session)
                .where(Session.id.in_(select(Run.session_id).where(*stale)))
                .order_by(Session.id)
                .with_for_update(key_share=True)
            )
        ).all()
        reaped = set(
            await connection.scalars(
                update(Run)
                .where(*stale, Run.session_id.in_([session.id for session in sessions]))
                .values(status="failed", error="Run expired", finished_at=func.now())
                .returning(Run.session_id)
                .execution_options(synchronize_session=False)
            )
        )
        for session in sessions:
            if session.id in reaped and session.daytona_sandbox_id is not None:
                session.sandbox_needs_cleanup = True
        return len(reaped)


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


async def get_session_prior_turns(
    db: SessionFactory, session_id: UUID, *, max_turns: int, max_chars: int
) -> list[dict[str, str]]:
    """Read bounded prompt/answer pairs from previous successful turns."""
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
                .where(*completed_turns(session_id))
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
            select(Run.prompt).where(Run.id == run_id, *completed_turns(session_id))
        )
    if prompt is None:
        raise ValueError("Saved user message is unavailable")
    return prompt


async def list_saved_results(
    db: SessionFactory, session_id: UUID, before: UUID | None = None
) -> list[dict[str, str]]:
    query = select(Run.id, func.left(Run.prompt, 160), func.left(Run.answer, 160)).where(
        *completed_turns(session_id)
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
            select(Run.answer).where(Run.id == run_id, *completed_turns(session_id))
        )
    if answer is None:
        raise ValueError("Saved result is unavailable")
    return answer
