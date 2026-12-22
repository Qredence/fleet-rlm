"""Verified project copies and durable thread publication."""

import asyncio
import hashlib
import logging
import unicodedata
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from uuid import UUID, uuid4

from fastapi import HTTPException, Response, UploadFile
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from ..db import projects as catalog
from ..db.models import Deliverable, ProjectFile, Run, Session
from ..storage import StorageError, StorageIntegrityError, StorageObjectMissing
from .dependencies import (
    Runtime,
    _safe_component,
    _try_object_cleanup,
)

_TRANSFER_SECONDS = 240
_transfers: set[asyncio.Task[None]] = set()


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


def _path(raw: str) -> str:
    path = unicodedata.normalize("NFC", raw)
    folder, _, name = path.partition("/")
    if (
        folder not in {"sources", "results", "notes"}
        or not _safe_component(name)
        or name.startswith("inline-message-")
    ):
        raise HTTPException(422, "Use sources, results or notes followed by one safe filename")
    return path


def _version(row: ProjectFile, freshness: catalog.Freshness | None = None) -> Version:
    return Version.model_validate(row).model_copy(update={"freshness": freshness})


async def _committed(factory: catalog.SessionFactory, row: ProjectFile) -> Version:
    if row.revision is None:
        return _version(row)
    async with factory() as db:
        verdicts = await catalog.freshness(db, row.project_id, row.revision, [row])
    return _version(row, verdicts[row.id])


def _read_search_preview(path: Path) -> bytes:
    with path.open("rb") as handle:
        preview = handle.read(65536)
        if not preview or b"\x00" in preview:
            return b""
        while chunk := handle.read(1024 * 1024):
            if b"\x00" in chunk:
                return b""
        return preview


async def _transfer(runtime: Runtime, row: ProjectFile, source: str | bytes | Path) -> None:
    if isinstance(source, str):
        preview = await runtime.storage.copy_verified(
            source, row.object_key, sha256=row.sha256, size=row.size_bytes
        )
    elif isinstance(source, Path):
        try:
            if await runtime.storage.put_object(row.object_key, source) != (
                row.sha256,
                row.size_bytes,
            ):
                raise StorageIntegrityError("Edit verification failed")
            preview = (
                await asyncio.to_thread(_read_search_preview, source)
                if Path(row.path).suffix.lower() in _SEARCHABLE_SUFFIXES
                else b""
            )
        finally:
            await asyncio.to_thread(source.unlink, missing_ok=True)
    else:
        with TemporaryDirectory(prefix="fleet-note-") as directory:
            path = Path(directory) / "answer.txt"
            await asyncio.to_thread(path.write_bytes, source)
            if await runtime.storage.put_object(row.object_key, path) != (
                row.sha256,
                row.size_bytes,
            ):
                raise StorageIntegrityError("Note verification failed")
        preview = b"" if b"\x00" in source else source[:65536]

    if preview and b"\x00" not in preview and Path(row.path).suffix.lower() in _SEARCHABLE_SUFFIXES:
        row.search_text = preview[:65536].decode("utf-8", "replace")


async def _save(
    project_id: UUID,
    payload: catalog.Save,
    response: Response,
    runtime: Runtime,
    deliverable: UUID | None = None,
) -> Version:
    factory = runtime.sessionmaker
    row, source = await catalog.reserve(factory, project_id, payload, deliverable=deliverable)
    if source is None:
        response.status_code = 200 if row.state == "committed" else 202
        if row.state == "staging":
            response.headers["Retry-After"] = "2"
        return await _committed(factory, row)
    try:
        # The blocking SDK can outlive the deadline. Only this request may commit.
        transfer = asyncio.create_task(_transfer(runtime, row, source))
        _transfers.add(transfer)
        transfer.add_done_callback(_transfers.discard)
        async with asyncio.timeout(_TRANSFER_SECONDS):
            await asyncio.shield(transfer)
        committed = await catalog.publish(factory, row, payload, deliverable=deliverable)
    except (Exception, asyncio.CancelledError) as error:
        # A lost commit acknowledgement must never cause deletion of a committed object.
        with suppress(SQLAlchemyError):
            await catalog.abandon(factory, row.id)
        if isinstance(error, StorageObjectMissing):
            raise HTTPException(409, "Source unavailable. Refresh before retrying.") from error
        if isinstance(error, (StorageError, TimeoutError, SQLAlchemyError)):
            raise HTTPException(
                503,
                "Save unavailable. Retry the same request to check its status.",
                headers={"Retry-After": "2"},
            ) from error
        raise
    return await _committed(factory, committed)


async def _spool_edit(upload: UploadFile, destination_path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    with destination_path.open("wb") as destination:
        while chunk := await upload.read(1024 * 1024):
            total += len(chunk)
            if total > catalog.MAX_EDIT_BYTES:
                raise HTTPException(413, "File exceeds 20 MiB")
            digest.update(chunk)
            destination.write(chunk)
    return digest.hexdigest(), total


async def _save_edit(
    project_id: UUID,
    file_id: UUID,
    request_id: UUID,
    upload: UploadFile,
    response: Response,
    runtime: Runtime,
) -> Version:
    with NamedTemporaryFile(prefix="fleet-edit-", delete=False) as temporary:
        spool_path = Path(temporary.name)
    handed_off = False
    try:
        sha256, size_bytes = await _spool_edit(upload, spool_path)
        factory = runtime.sessionmaker
        row, should_upload = await catalog.reserve_edit(
            factory,
            project_id,
            file_id=file_id,
            request_id=request_id,
            sha256=sha256,
            size_bytes=size_bytes,
        )
        if not should_upload:
            response.status_code = 200 if row.state == "committed" else 202
            if row.state == "staging":
                response.headers["Retry-After"] = "2"
            return await _committed(factory, row)
        try:
            transfer = asyncio.create_task(_transfer(runtime, row, spool_path))
            handed_off = True
            _transfers.add(transfer)
            transfer.add_done_callback(_transfers.discard)
            async with asyncio.timeout(_TRANSFER_SECONDS):
                await asyncio.shield(transfer)
            committed = await catalog.publish_edit(factory, row)
        except (Exception, asyncio.CancelledError) as error:
            with suppress(SQLAlchemyError):
                await catalog.abandon(factory, row.id)
            if isinstance(error, (StorageError, TimeoutError, SQLAlchemyError)):
                raise HTTPException(
                    503,
                    "Save unavailable. Retry the same request to check its status.",
                    headers={"Retry-After": "2"},
                ) from error
            raise
        return await _committed(factory, committed)
    finally:
        if not handed_off:
            await asyncio.to_thread(spool_path.unlink, missing_ok=True)


def _results(project_id: UUID, session_id: UUID, *columns):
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
        item = await db.scalar(_results(project_id, session_id).where(Deliverable.id == item_id))
        if item is None:
            raise HTTPException(404, "Thread result not found")
        if item.published_id:
            saved = await db.get(ProjectFile, item.published_id)
            if saved is not None:
                verdicts = (
                    await catalog.freshness(db, saved.project_id, saved.revision, [saved])
                    if saved.revision is not None
                    else {}
                )
                return _version(saved, verdicts.get(saved.id))
        name = Path(item.path)
        suffix = hashlib.sha256(f"{session_id}/{item.path}".encode()).hexdigest()[:20]
        stem = name.stem.encode()[:140].decode(errors="ignore")
        filename = unicodedata.normalize("NFC", f"{stem}-{suffix}{name.suffix[:16].rstrip()}")
        if filename.startswith("inline-message-"):
            filename = f"result-{filename}"
        if not _safe_component(filename):
            filename = f"result-{suffix}"
        path = _path(f"results/{filename}")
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
                version=hashlib.sha256(item.object_key.encode()).hexdigest(),
                sha256=item.sha256,
            ),
        )
    saved = await _save(project_id, payload, response or Response(), runtime, item.id)
    if saved.state == "committed":
        await _try_object_cleanup(runtime, session_id)
    return saved


async def share_completed(runtime: Runtime, project_id: UUID, session_id: UUID, run_id: UUID):
    """The thread is already committed. Leave interrupted copies available for retry."""
    try:
        async with runtime.sessionmaker() as db:
            items = list(
                await db.scalars(
                    _results(project_id, session_id).where(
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
