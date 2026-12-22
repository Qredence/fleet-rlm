"""Verified project copies and durable thread publication."""

import asyncio
import hashlib
import logging
import unicodedata
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import datetime
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

from fastapi import HTTPException, Response, UploadFile
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import projects as catalog
from ..db.models import Deliverable, ProjectFile, Run, Session
from ..runtime import Runtime
from ..session_cleanup import try_object_cleanup
from ..storage import StorageError, StorageIntegrityError, StorageObjectMissing
from .dependencies import safe_component

_TRANSFER_SECONDS = 240
_transfers: set[asyncio.Task[str | None]] = set()


_SEARCHABLE_SUFFIXES = {
    ".txt",
    ".md",
    ".markdown",
    ".csv",
    ".tsv",
    ".json",
    ".jsonl",
    ".py",
    ".yaml",
    ".yml",
    ".log",
}


class Version(BaseModel, from_attributes=True):
    id: UUID
    project_id: UUID
    request_id: UUID
    state: str
    path: str
    revision: int | None
    sha256: str
    size_bytes: int
    source_kind: str
    source_session_id: UUID | None
    source_file_id: UUID | None
    source_run_id: UUID | None
    dependency_ids: list[UUID] | None
    created_at: datetime
    freshness: catalog.Freshness | None = None


def checked_path(raw: str) -> str:
    path = unicodedata.normalize("NFC", raw)
    folder, _, name = path.partition("/")
    if (
        folder not in {"sources", "results", "notes"}
        or not safe_component(name)
        or name.startswith("inline-message-")
    ):
        raise HTTPException(422, "Use sources, results or notes followed by one safe filename")
    return path


def version_of(row: ProjectFile, freshness: catalog.Freshness | None = None) -> Version:
    return Version.model_validate(row).model_copy(update={"freshness": freshness})


async def _committed(db: AsyncSession, row: ProjectFile) -> Version:
    if row.revision is None:
        return version_of(row)
    verdicts = await catalog.freshness(db, row.project_id, row.revision, [row])
    return version_of(row, verdicts[row.id])


async def _transfer(runtime: Runtime, row: ProjectFile, source: str | bytes) -> str | None:
    """Copy a stored object or upload new content, and return the text that search may show."""
    if isinstance(source, str):
        preview = await runtime.storage.copy_verified(
            source, row.object_key, sha256=row.sha256, size=row.size_bytes
        )
    else:
        with TemporaryDirectory(prefix="fleet-save-") as directory:
            path = Path(directory) / "content"
            await asyncio.to_thread(path.write_bytes, source)
            stored = await runtime.storage.put_object(row.object_key, path)
        if stored != (row.sha256, row.size_bytes):
            raise StorageIntegrityError("Save verification failed")
        preview = b"" if b"\x00" in source else source[:65536]
    searchable = Path(row.path).suffix.lower() in _SEARCHABLE_SUFFIXES
    if not searchable or not preview or b"\x00" in preview:
        return None
    return preview.decode("utf-8", "replace")


async def _copy_and_commit(
    runtime: Runtime,
    row: ProjectFile,
    source: str | bytes,
    publish: Callable[..., Awaitable[ProjectFile]],
) -> ProjectFile:
    # The blocking SDK can outlive the deadline. Only this request may commit.
    transfer = asyncio.create_task(_transfer(runtime, row, source))
    _transfers.add(transfer)
    transfer.add_done_callback(_transfers.discard)
    try:
        search_text = await asyncio.wait_for(asyncio.shield(transfer), _TRANSFER_SECONDS)
        return await publish(search_text=search_text)
    except (Exception, asyncio.CancelledError) as error:
        # A lost commit acknowledgement must never cause deletion of a committed object.
        with suppress(SQLAlchemyError):
            await catalog.abandon(runtime.sessionmaker, row.id)
        # An edit brings its own content, so it has no source to lose.
        if isinstance(error, StorageObjectMissing) and row.source_kind != "edit":
            raise HTTPException(409, "Source unavailable. Refresh before retrying.") from error
        if isinstance(error, (StorageError, TimeoutError, SQLAlchemyError)):
            raise HTTPException(
                503,
                "Save unavailable. Retry the same request to check its status.",
                headers={"Retry-After": "2"},
            ) from error
        raise


async def _finish(
    runtime: Runtime,
    response: Response,
    row: ProjectFile,
    source: str | bytes | None,
    publish: Callable[..., Awaitable[ProjectFile]],
) -> Version:
    """Commit a new receipt, or report the earlier save when there is nothing to copy."""
    if source is not None:
        row = await _copy_and_commit(runtime, row, source, publish)
    elif row.state == "staging":
        response.status_code = 202
        response.headers["Retry-After"] = "2"
    else:
        response.status_code = 200
    async with runtime.sessionmaker() as db:
        return await _committed(db, row)


async def save_to_project(
    project_id: UUID,
    payload: catalog.Save,
    response: Response,
    runtime: Runtime,
    deliverable: UUID | None = None,
) -> Version:
    factory = runtime.sessionmaker
    row, source = await catalog.reserve(factory, project_id, payload, deliverable=deliverable)
    publish = partial(catalog.publish, factory, row, payload, deliverable=deliverable)
    return await _finish(runtime, response, row, source, publish)


async def save_edit(
    project_id: UUID,
    file_id: UUID,
    request_id: UUID,
    upload: UploadFile,
    response: Response,
    runtime: Runtime,
) -> Version:
    content = await upload.read()  # The route bounds the body.
    digest = await asyncio.to_thread(hashlib.sha256, content)
    factory = runtime.sessionmaker
    row, created = await catalog.reserve_edit(
        factory,
        project_id,
        file_id=file_id,
        request_id=request_id,
        sha256=digest.hexdigest(),
        size_bytes=len(content),
    )
    publish = partial(catalog.publish_edit, factory, row)
    return await _finish(runtime, response, row, content if created else None, publish)


def completed_results(project_id: UUID, session_id: UUID, *columns):
    return (
        select(*(columns or (Deliverable,)))
        .join(Run)
        .join(Session, Session.id == Run.session_id)
        .where(
            Session.project_id == project_id,
            Session.id == session_id,
            Session.deleting.is_(False),
            Run.status == "completed",
            Run.kind == "root",
        )
    )


async def retry_result(
    project_id: UUID,
    session_id: UUID,
    item_id: UUID,
    runtime: Runtime,
    *,
    response: Response | None = None,
) -> Version:
    async with runtime.sessionmaker() as db:
        item = await db.scalar(
            completed_results(project_id, session_id).where(Deliverable.id == item_id)
        )
        if item is None:
            raise HTTPException(404, "Thread result not found")
        if item.published_id and (saved := await db.get(ProjectFile, item.published_id)):
            return await _committed(db, saved)
        name = Path(item.path)
        suffix = hashlib.sha256(f"{session_id}/{item.path}".encode()).hexdigest()[:20]
        stem = name.stem.encode()[:140].decode(errors="ignore")
        filename = unicodedata.normalize("NFC", f"{stem}-{suffix}{name.suffix[:16].rstrip()}")
        if filename.startswith("inline-message-"):
            filename = f"result-{filename}"
        if not safe_component(filename):
            filename = f"result-{suffix}"
        path = checked_path(f"results/{filename}")
        head = await db.scalar(
            select(ProjectFile)
            .where(
                ProjectFile.project_id == project_id,
                ProjectFile.path == path,
                ProjectFile.state == "committed",
            )
            .order_by(ProjectFile.revision.desc())
            .limit(1)
        )
        if head and (
            head.source_session_id != session_id
            or not head.source_run_id
            or head.source_run_id >= item.run_id
        ):
            raise HTTPException(409, "A newer or unrelated result already occupies this path.")
        payload = catalog.Save(
            request_id=uuid4(),
            path=path,
            expected_file_id=head.id if head else None,
            source=catalog.FileSource(
                kind="file",
                session_id=session_id,
                file_id=item.file_id,
                version=item.version,
                sha256=item.sha256,
            ),
        )
    saved = await save_to_project(project_id, payload, response or Response(), runtime, item.id)
    if saved.state == "committed":
        await try_object_cleanup(runtime, session_id)
    return saved


async def share_completed(runtime: Runtime, project_id: UUID, session_id: UUID, run_id: UUID):
    """The thread is already committed. Leave interrupted copies available for retry."""
    try:
        async with runtime.sessionmaker() as db:
            items = list(
                await db.scalars(
                    completed_results(project_id, session_id).where(
                        Deliverable.run_id == run_id, Deliverable.published_id.is_(None)
                    )
                )
            )
    except Exception:
        logging.getLogger(__name__).warning("Could not load pending results for %s", run_id)
        return
    for item in items:
        try:
            await retry_result(project_id, session_id, item.id, runtime)
        except Exception as error:
            logging.getLogger(__name__).warning(
                "Result %s remains pending (%s)", item.id, type(error).__name__
            )
