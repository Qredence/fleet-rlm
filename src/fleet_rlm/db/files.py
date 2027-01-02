"""A thread's files, and the stored objects that files point at."""

from collections.abc import Iterable
from datetime import timedelta
from pathlib import PurePosixPath
from uuid import UUID

from sqlalchemy import Text, cast, delete, exists, func, literal, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from fleet_rlm.db.core import completed_turns, lock_session, require_running
from fleet_rlm.db.models import (
    INLINE_DOCUMENT_MIN_CHARS,
    INLINE_DOCUMENT_PREFIX,
    File,
    ProjectFile,
    Run,
    RunFile,
    StagedFile,
    StoredObject,
)
from fleet_rlm.db.projects import ProjectError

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
