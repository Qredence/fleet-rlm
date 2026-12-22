"""File manifests, inline documents and object cleanup records."""

from collections.abc import Iterable
from pathlib import PurePosixPath
from typing import Any, Unpack
from uuid import UUID

from sqlalchemy import (
    Text,
    cast,
    delete,
    func,
    literal,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import (
    AsyncSession,
)

from .core import _completed_turns, _lock_session, _require_active_root
from .models import (
    INLINE_DOCUMENT_MIN_CHARS,
    INLINE_DOCUMENT_PREFIX,
    Deliverable,
    File,
    ObjectCleanup,
    Run,
    Session,
    SessionFactory,
    SessionNotFoundError,
    StagedFile,
)
from .projects import ProjectError, lock_member


def inline_document_path(run_id: UUID) -> str:
    return f"{INLINE_DOCUMENT_PREFIX}{run_id}.txt"


async def list_unpublished_inline_documents(db: SessionFactory, session_id: UUID) -> list[UUID]:
    registered = select(File.id).where(
        File.session_id == session_id,
        File.path == literal(INLINE_DOCUMENT_PREFIX) + cast(Run.id, Text) + literal(".txt"),
    )
    async with db() as connection:
        rows = await connection.scalars(
            select(Run.id)
            .where(
                *_completed_turns(session_id),
                func.length(Run.prompt) > INLINE_DOCUMENT_MIN_CHARS,
                ~registered.exists(),
            )
            .order_by(Run.id)
        )
        return list(rows)


async def publish_root_inputs(
    db: SessionFactory, session_id: UUID, run_id: UUID, files: list[StagedFile]
) -> list[File]:
    async with db.begin() as connection:
        await _lock_session(connection, session_id)
        await _require_active_root(connection, session_id, run_id)
        return await _publish_files(connection, session_id, files, origin_run_id=run_id)


async def upsert_file_record(
    db: SessionFactory,
    session_id: UUID,
    *,
    expected_upload: str | None = None,
    **file: Unpack[StagedFile],
) -> File:
    async with db.begin() as connection:
        if expected_upload is not None:
            session = await lock_member(connection, session_id)
            if session.upload_key != expected_upload:
                raise SessionNotFoundError(session_id)
            session.upload_key = session.upload_started_at = None
        return (await _publish_files(connection, session_id, [file]))[0]


async def require_file_version(
    connection: AsyncSession, session_id: UUID, path: str, sha256: str
) -> None:
    """Refuse an edit of a missing or newer file. The caller holds the session's row lock."""
    current = await connection.scalar(
        select(File.sha256).where(File.session_id == session_id, File.path == path)
    )
    if current is None:
        raise ProjectError("File not found", 404)
    if current != sha256:
        raise ProjectError("File changed since it was opened")


async def replace_file_record(
    db: SessionFactory, session_id: UUID, *, expected_sha256: str, **file: Unpack[StagedFile]
) -> File:
    async with db.begin() as connection:
        session = await lock_member(connection, session_id)
        if session.upload_key != file["object_key"]:
            raise ProjectError("Upload lease expired")
        await require_file_version(connection, session_id, file["path"], expected_sha256)
        session.upload_key = session.upload_started_at = None
        return (await _publish_files(connection, session_id, [file]))[0]


def _file_upsert(session_id: UUID, *, path: str, **values: Any):
    return (
        insert(File)
        .values(session_id=session_id, path=path, **values)
        .on_conflict_do_update(constraint="uq_files_session_path", set_=values)
        .returning(File)
        .execution_options(populate_existing=True)
    )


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


async def _publish_files(
    connection: AsyncSession,
    session_id: UUID,
    files: list[StagedFile],
    *,
    origin_run_id: UUID | None = None,
) -> list[File]:
    existing = dict(
        (
            await connection.execute(
                select(File.path, File.object_key).where(File.session_id == session_id)
            )
        ).all()
    )
    if any(file.keys() != StagedFile.__annotations__.keys() for file in files):
        raise ValueError("Invalid staged file fields")
    incoming = {file["path"]: file["object_key"] for file in files}
    shadowed = replaced_file_paths(existing, incoming)
    obsolete = {existing[path] for path in shadowed} | {
        existing[path]
        for path, key in incoming.items()
        if path in existing and existing[path] != key
    }
    if obsolete:
        await connection.execute(
            insert(ObjectCleanup)
            .values([{"session_id": session_id, "object_key": key} for key in obsolete])
            .on_conflict_do_nothing(index_elements=[ObjectCleanup.object_key])
        )
    if shadowed:
        await connection.execute(
            delete(File).where(File.session_id == session_id, File.path.in_(shadowed))
        )
    published = [
        (
            await connection.scalars(_file_upsert(session_id, origin_run_id=origin_run_id, **file))
        ).one()
        for file in files
    ]
    await connection.execute(
        delete(ObjectCleanup).where(
            ObjectCleanup.session_id == session_id, ObjectCleanup.object_key.in_(incoming.values())
        )
    )
    return published


async def register_object_write(
    db: SessionFactory,
    session_id: UUID,
    key: str,
    upload_id: str,
    *,
    run_id: UUID | None = None,
) -> None:
    async with db.begin() as connection:
        session = await _lock_session(connection, session_id)
        if run_id is None and session.upload_key != key:
            raise SessionNotFoundError(session_id)
        if run_id is not None:
            await _require_active_root(connection, session_id, run_id)
        connection.add(
            ObjectCleanup(session_id=session_id, object_key=key, upload_id=upload_id, run_id=run_id)
        )


async def list_discarded_objects(db: SessionFactory, session_id: UUID) -> list[ObjectCleanup]:
    active_root = select(Run.id).where(Run.id == ObjectCleanup.run_id, Run.status == "running")
    referenced = select(File.id).where(
        File.session_id == ObjectCleanup.session_id, File.object_key == ObjectCleanup.object_key
    )
    async with db() as connection:
        rows = await connection.scalars(
            select(ObjectCleanup)
            .join(Session, Session.id == ObjectCleanup.session_id)
            .where(
                ObjectCleanup.session_id == session_id,
                ~referenced.exists(),
                ~select(Deliverable.id)
                .where(
                    Deliverable.object_key == ObjectCleanup.object_key,
                    Deliverable.published_id.is_(None),
                )
                .exists(),
                (
                    ObjectCleanup.run_id.is_(None)
                    & Session.upload_key.is_distinct_from(ObjectCleanup.object_key)
                )
                | (ObjectCleanup.run_id.is_not(None) & ~active_root.exists()),
            )
        )
        return list(rows)


async def forget_discarded_objects(db: SessionFactory, keys: list[str]) -> None:
    async with db.begin() as connection:
        await connection.execute(delete(ObjectCleanup).where(ObjectCleanup.object_key.in_(keys)))


async def release_upload(db: SessionFactory, session_id: UUID, key: str) -> None:
    async with db.begin() as connection:
        await connection.execute(
            update(Session)
            .where(Session.id == session_id, Session.upload_key == key)
            .values(upload_key=None, upload_started_at=None)
        )


async def list_session_files(db: SessionFactory, session_id: UUID) -> list[File]:
    async with db() as connection:
        result = await connection.scalars(
            select(File).where(File.session_id == session_id).order_by(File.path)
        )
        return list(result)
