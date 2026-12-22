"""Upload, edit, browse and download a session's files."""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Annotated
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Form, HTTPException, Response, UploadFile
from fastapi import File as Upload
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from .. import db as store
from ..db.projects import MAX_EDIT_BYTES, lock_member
from ..interpreter import AsyncSandbox, DaytonaError, get_running_sandbox
from ..runtime import Runtime
from ..session_cleanup import try_object_cleanup
from ..storage import ObjectStorage
from ..workspace_files import (
    WorkspaceBrowseLimit,
    list_workspace_files,
    read_browsable_workspace_file,
)
from .dependencies import (
    DbDep,
    RuntimeDep,
    TemporaryFileResponse,
    require_idle,
    require_session,
    safe_component,
    valid_file_path,
)
from .models import _effective_settings
from .stored_files import copy_committed_file, read_workspace_file, workspace_file

router = APIRouter()


class FileView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    session_id: UUID
    path: str
    version: str
    sha256: str
    size_bytes: int
    kind: str
    origin_run_id: UUID | None = None
    created_at: datetime


async def _spool_upload(upload: UploadFile, path: Path, limit: int | None = None) -> None:
    """Copy an upload to disk, because storage reads a file by its path."""
    if limit is not None and (upload.size or 0) > limit:
        raise HTTPException(413, f"File exceeds {limit // 1024**2} MiB")
    with path.open("wb") as destination:
        while chunk := await upload.read(1024 * 1024):
            destination.write(chunk)


@asynccontextmanager
async def _stored_upload(
    runtime: Runtime,
    session_id: UUID,
    upload: UploadFile,
    *,
    replaces: tuple[str, str] | None = None,
    limit: int | None = None,
) -> AsyncGenerator[store.StoredObject]:
    """Store an upload while holding the session's upload lease, and yield it for recording.

    ``replaces`` is the path and SHA-256 that the editor opened. An error or a cancellation
    releases the lease. Objects that no file uses are deleted in every case.
    """
    key = ObjectStorage.new_key(session_id)
    async with runtime.sessionmaker() as db, db.begin():
        session = await lock_member(db, session_id)
        await require_idle(db, session)
        if replaces is not None:
            await store.require_file_version(db, session_id, *replaces)
        session.upload_key = key
        session.upload_started_at = datetime.now(UTC)

    async def register(upload_id: str) -> None:
        await store.register_object_write(runtime.sessionmaker, session_id, key, upload_id)

    try:
        with TemporaryDirectory(prefix="fleet-upload-") as temporary:
            path = Path(temporary) / "upload"
            await _spool_upload(upload, path, limit)
            sha256, size = await runtime.storage.put(key, path, register=register)
        yield {"object_key": key, "sha256": sha256, "size_bytes": size}
    except (Exception, asyncio.CancelledError):
        with suppress(SQLAlchemyError):
            await store.release_upload(runtime.sessionmaker, session_id, key)
        raise
    finally:
        await try_object_cleanup(runtime, session_id)


@router.post(
    "/sessions/{session_id}/files",
    status_code=201,
    max_body_size=100 * 1024 * 1024,
    form_limits={"max_files": 1, "max_fields": 4, "max_part_size": 64 * 1024},
)
async def upload_file(
    session_id: UUID, file: Annotated[UploadFile, Upload()], runtime: RuntimeDep
) -> FileView:
    name = file.filename or ""
    if not safe_component(name):
        raise HTTPException(400, "Invalid filename")
    path = f"files/{name}"
    if path.startswith(store.INLINE_DOCUMENT_PREFIX):
        raise HTTPException(400, "This filename prefix is reserved for saved inline documents")
    async with _stored_upload(runtime, session_id, file) as stored:
        record = await store.upsert_file_record(
            runtime.sessionmaker,
            session_id,
            expected_upload=stored["object_key"],
            path=path,
            kind="input",
            **stored,
        )
    return FileView.model_validate(record)


def _validate_editable_path(file_path: str) -> None:
    if not valid_file_path(file_path):
        raise HTTPException(400, "Invalid file path")
    if file_path.startswith(store.INLINE_DOCUMENT_PREFIX):
        raise HTTPException(422, "Inline messages cannot be edited")
    if file_path.startswith("artifacts/") and file_path.rsplit("/", 1)[-1] == "SKILL.md":
        raise HTTPException(422, "SKILL.md artifacts are read-only")


@router.put(
    "/sessions/{session_id}/files/{file_path:path}",
    max_body_size=MAX_EDIT_BYTES + 128 * 1024,
    form_limits={"max_files": 1, "max_fields": 4, "max_part_size": 64 * 1024},
)
async def save_edited_file(
    session_id: UUID,
    file_path: str,
    file: Annotated[UploadFile, Upload()],
    expected_sha256: Annotated[str, Form(pattern=r"^[0-9a-f]{64}$")],
    runtime: RuntimeDep,
) -> FileView:
    _validate_editable_path(file_path)
    async with _stored_upload(
        runtime, session_id, file, replaces=(file_path, expected_sha256), limit=MAX_EDIT_BYTES
    ) as stored:
        record = await store.replace_file_record(
            runtime.sessionmaker,
            session_id,
            expected_sha256=expected_sha256,
            path=file_path,
            kind="artifact" if file_path.startswith("artifacts/") else "input",
            **stored,
        )
    return FileView.model_validate(record)


@router.get("/sessions/{session_id}/files")
async def session_files(session_id: UUID, db: DbDep) -> list[FileView]:
    await require_session(db, session_id)
    files = await db.scalars(
        select(store.File).where(store.File.session_id == session_id).order_by(store.File.path)
    )
    return [FileView.model_validate(file) for file in files]


class WorkspaceEntry(BaseModel):
    path: str
    size_bytes: int
    revision: str


def _browsable_workspace_path(path: str) -> bool:
    parts = path.split("/")
    return parts[0] != "artifacts" and ".git" not in parts and all(map(safe_component, parts))


async def _browse_sandbox(runtime: Runtime, session_id: UUID) -> tuple[AsyncSandbox | None, int]:
    async with runtime.sessionmaker() as db:
        session = await require_session(db, session_id)
        sandbox_id = session.daytona_sandbox_id
    if sandbox_id is None or session.sandbox_needs_cleanup:
        return None, 0
    effective = await _effective_settings(runtime)
    try:
        sandbox = await get_running_sandbox(runtime.daytona, sandbox_id)
    except DaytonaError:
        sandbox = None
    return sandbox, effective.daytona_exec_timeout_seconds


@router.get("/sessions/{session_id}/workspace")
async def browse_workspace(session_id: UUID, runtime: RuntimeDep) -> list[WorkspaceEntry]:
    sandbox, timeout = await _browse_sandbox(runtime, session_id)
    records = await store.list_session_files(runtime.sessionmaker, session_id)
    entries = {
        record.path: WorkspaceEntry(
            path=record.path, size_bytes=record.size_bytes, revision=record.sha256
        )
        for record in records
        if record.kind == "input" and _browsable_workspace_path(record.path)
    }
    if sandbox is None:
        return sorted(entries.values(), key=lambda value: value.path)
    try:
        workspace = await list_workspace_files(sandbox, timeout=timeout)
    except WorkspaceBrowseLimit as error:
        raise HTTPException(413, str(error)) from error
    except (DaytonaError, RuntimeError, ValueError):
        workspace = []
    for entry in workspace:
        if entry["path"] not in entries and _browsable_workspace_path(entry["path"]):
            entries[entry["path"]] = WorkspaceEntry.model_validate(entry)
    return sorted(entries.values(), key=lambda value: value.path)


@router.get("/sessions/{session_id}/workspace/{file_path:path}")
async def download_workspace_entry(
    session_id: UUID, file_path: str, runtime: RuntimeDep
) -> Response:
    if not _browsable_workspace_path(file_path):
        raise HTTPException(400, "Invalid workspace path")
    if valid_file_path(file_path):
        try:
            stored = await workspace_file(runtime, session_id, file_path)
        except HTTPException as error:
            if error.status_code != 404:
                raise
        else:
            if stored.size_bytes > 1024 * 1024:
                raise HTTPException(413, "Workspace file preview supports files up to 1 MiB")
            content = await read_workspace_file(runtime, stored, max_bytes=1024 * 1024)
            return _workspace_response(file_path, content)
    sandbox, timeout = await _browse_sandbox(runtime, session_id)
    if sandbox is None:
        raise HTTPException(404, "File not found")
    try:
        content = await read_browsable_workspace_file(sandbox, file_path, timeout=timeout)
    except WorkspaceBrowseLimit as error:
        raise HTTPException(413, str(error)) from error
    if content is None:
        raise HTTPException(404, "File not found")
    return _workspace_response(file_path, content)


def _attachment_headers(file_path: str) -> dict[str, str]:
    filename = quote(file_path.rsplit("/", 1)[-1], safe="")
    return {"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"}


def _workspace_response(file_path: str, content: bytes) -> Response:
    return Response(
        content,
        media_type="application/octet-stream",
        headers=_attachment_headers(file_path),
    )


@router.get("/sessions/{session_id}/files/{file_path:path}")
async def download_file(session_id: UUID, file_path: str, runtime: RuntimeDep) -> Response:
    record = await workspace_file(runtime, session_id, file_path)
    with NamedTemporaryFile(prefix="fleet-download-", delete=False) as temporary:
        path = Path(temporary.name)
    try:
        await copy_committed_file(runtime, record, path)
    except (Exception, asyncio.CancelledError):
        await asyncio.to_thread(path.unlink, missing_ok=True)
        raise
    return TemporaryFileResponse(
        path,
        headers=_attachment_headers(file_path),
        media_type="application/octet-stream",
    )
