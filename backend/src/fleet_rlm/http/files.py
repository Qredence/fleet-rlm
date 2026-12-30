"""Upload, edit, browse and download a session's files."""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, BinaryIO
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Form, HTTPException, Response, UploadFile
from fastapi import File as Upload
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from fleet_rlm import db as store
from fleet_rlm.accounts import Account, open_daytona
from fleet_rlm.db.projects import MAX_EDIT_BYTES, lock_member
from fleet_rlm.http.access import AccountDep, PrincipalDep
from fleet_rlm.http.dependencies import (
    DbDep,
    RuntimeDep,
    require_idle,
    require_session,
    safe_component,
    stream_temp_download,
    valid_file_path,
)
from fleet_rlm.http.models import effective_settings
from fleet_rlm.http.stored_files import (
    copy_committed_file,
    read_workspace_file,
    store_file,
    workspace_file,
)
from fleet_rlm.interpreter import AsyncSandbox, DaytonaError, get_running_sandbox
from fleet_rlm.runtime import Runtime
from fleet_rlm.workspace_files import (
    WorkspaceBrowseLimit,
    list_workspace_files,
    read_browsable_workspace_file,
)

router = APIRouter(prefix="/sessions/{session_id}", tags=["files"])


class FileView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    session_id: UUID
    path: str
    sha256: str
    size_bytes: int
    kind: str
    origin_run_id: UUID | None = None
    created_at: datetime


def _open_binary(path: Path) -> BinaryIO:
    return path.open("wb")


async def _spool_upload(upload: UploadFile, path: Path, limit: int | None = None) -> None:
    """Copy an upload to disk, because storage reads a file by its path."""
    if limit is not None and (upload.size or 0) > limit:
        raise HTTPException(413, f"File exceeds {limit // 1024**2} MiB")
    destination = await asyncio.to_thread(_open_binary, path)
    try:
        while chunk := await upload.read(1024 * 1024):
            await asyncio.to_thread(destination.write, chunk)
    finally:
        await asyncio.to_thread(destination.close)


async def _lock_idle_session(
    db: AsyncSession,
    session_id: UUID,
    path: str,
    expected_sha256: str | None,
    *,
    user_id: str,
) -> store.Session:
    session = await lock_member(db, session_id, user_id=user_id)
    await require_idle(db, session)
    if expected_sha256 is not None:
        await store.require_file_version(db, session_id, path, expected_sha256)
    return session


async def _save_upload(
    runtime: Runtime,
    session_id: UUID,
    path: str,
    upload: UploadFile,
    *,
    user_id: str,
    kind: store.FileKind = "input",
    expected_sha256: str | None = None,
    limit: int | None = None,
) -> FileView:
    """Store an upload as a thread's file. An editor passes the SHA-256 it opened."""
    async with runtime.sessionmaker.begin() as db:
        await _lock_idle_session(db, session_id, path, expected_sha256, user_id=user_id)
    with TemporaryDirectory(prefix="fleet-upload-") as temporary:
        local = Path(temporary) / "upload"
        await _spool_upload(upload, local, limit)
        stored = await store_file(runtime, local, searchable_as=path)
    # A turn, an edit or a deletion can start during the upload. The first one wins.
    async with runtime.sessionmaker.begin() as db:
        await _lock_idle_session(db, session_id, path, expected_sha256, user_id=user_id)
        [file] = await store.publish_files(db, session_id, [store.StagedFile(path, kind, stored)])
    return FileView.model_validate(file)


@router.post(
    "/files",
    status_code=201,
    max_body_size=100 * 1024 * 1024,
    form_limits={"max_files": 1, "max_fields": 4, "max_part_size": 64 * 1024},
)
async def upload_file(
    session_id: UUID,
    file: Annotated[UploadFile, Upload()],
    runtime: RuntimeDep,
    principal: PrincipalDep,
) -> FileView:
    name = file.filename or ""
    if not safe_component(name):
        raise HTTPException(400, "Invalid filename")
    path = f"files/{name}"
    if path.startswith(store.INLINE_DOCUMENT_PREFIX):
        raise HTTPException(400, "This filename prefix is reserved for saved inline documents")
    return await _save_upload(runtime, session_id, path, file, user_id=principal.user_id)


def _validate_editable_path(file_path: str) -> None:
    if not valid_file_path(file_path):
        raise HTTPException(400, "Invalid file path")
    if file_path.startswith(store.INLINE_DOCUMENT_PREFIX):
        raise HTTPException(422, "Inline messages cannot be edited")
    if file_path.startswith("artifacts/") and file_path.rsplit("/", 1)[-1] == "SKILL.md":
        raise HTTPException(422, "SKILL.md artifacts are read-only")


@router.put(
    "/files/{file_path:path}",
    max_body_size=MAX_EDIT_BYTES + 128 * 1024,
    form_limits={"max_files": 1, "max_fields": 4, "max_part_size": 64 * 1024},
)
async def save_edited_file(
    session_id: UUID,
    file_path: str,
    file: Annotated[UploadFile, Upload()],
    expected_sha256: Annotated[str, Form(pattern=r"^[0-9a-f]{64}$")],
    runtime: RuntimeDep,
    principal: PrincipalDep,
) -> FileView:
    _validate_editable_path(file_path)
    return await _save_upload(
        runtime,
        session_id,
        file_path,
        file,
        user_id=principal.user_id,
        kind="artifact" if file_path.startswith("artifacts/") else "input",
        expected_sha256=expected_sha256,
        limit=MAX_EDIT_BYTES,
    )


@router.get("/files")
async def session_files(session_id: UUID, db: DbDep, principal: PrincipalDep) -> list[FileView]:
    await require_session(db, session_id, principal.user_id)
    files = await store.list_session_files(db, session_id)
    return [FileView.model_validate(file) for file in files]


class WorkspaceEntry(BaseModel):
    path: str
    size_bytes: int
    revision: str


def _browsable_workspace_path(path: str) -> bool:
    parts = path.split("/")
    return parts[0] != "artifacts" and ".git" not in parts and all(map(safe_component, parts))


@asynccontextmanager
async def _browse_sandbox(
    runtime: Runtime, account: Account, session_id: UUID, *, user_id: str
) -> AsyncGenerator[tuple[AsyncSandbox | None, int]]:
    """The session's running sandbox, if this account can reach it."""
    async with runtime.sessionmaker() as db:
        session = await require_session(db, session_id, user_id)
        sandbox_id = session.daytona_sandbox_id
    if (
        sandbox_id is None
        or session.sandbox_needs_cleanup
        or session.sandbox_user_id != account.owner
        or (account.owner is not None and account.daytona_api_key is None)
    ):
        yield None, 0
        return
    effective = await effective_settings(runtime, account)
    async with open_daytona(runtime, account) as daytona:
        try:
            sandbox = await get_running_sandbox(daytona, sandbox_id)
        except DaytonaError:
            sandbox = None
        yield sandbox, effective.daytona_exec_timeout_seconds


@router.get("/workspace")
async def browse_workspace(
    session_id: UUID, runtime: RuntimeDep, principal: PrincipalDep, account: AccountDep
) -> list[WorkspaceEntry]:
    workspace: list[dict] = []
    async with _browse_sandbox(runtime, account, session_id, user_id=principal.user_id) as (
        sandbox,
        timeout,
    ):
        async with runtime.sessionmaker() as db:
            records = await store.list_session_files(db, session_id)
        if sandbox is not None:
            try:
                workspace = await list_workspace_files(sandbox, timeout=timeout)
            except WorkspaceBrowseLimit as error:
                raise HTTPException(413, str(error)) from error
            except DaytonaError, TimeoutError, RuntimeError, ValueError:
                workspace = []
    entries = {
        record.path: WorkspaceEntry(
            path=record.path, size_bytes=record.size_bytes, revision=record.sha256
        )
        for record in records
        if record.kind == "input" and _browsable_workspace_path(record.path)
    }
    for entry in workspace:
        if entry["path"] not in entries and _browsable_workspace_path(entry["path"]):
            entries[entry["path"]] = WorkspaceEntry.model_validate(entry)
    return sorted(entries.values(), key=lambda value: value.path)


@router.get("/workspace/{file_path:path}")
async def download_workspace_entry(
    session_id: UUID,
    file_path: str,
    runtime: RuntimeDep,
    principal: PrincipalDep,
    account: AccountDep,
) -> Response:
    if not _browsable_workspace_path(file_path):
        raise HTTPException(400, "Invalid workspace path")
    if valid_file_path(file_path):
        try:
            stored = await workspace_file(runtime, session_id, file_path, user_id=principal.user_id)
        except HTTPException as error:
            if error.status_code != 404:
                raise
        else:
            if stored.size_bytes > 1024 * 1024:
                raise HTTPException(413, "Workspace file preview supports files up to 1 MiB")
            content = await read_workspace_file(
                runtime, stored, user_id=principal.user_id, max_bytes=1024 * 1024
            )
            return _workspace_response(file_path, content)
    async with _browse_sandbox(runtime, account, session_id, user_id=principal.user_id) as (
        sandbox,
        timeout,
    ):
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


@router.get("/files/{file_path:path}")
async def download_file(
    session_id: UUID, file_path: str, runtime: RuntimeDep, principal: PrincipalDep
) -> Response:
    record = await workspace_file(runtime, session_id, file_path, user_id=principal.user_id)
    return await stream_temp_download(
        file_path.rsplit("/", 1)[-1],
        lambda path: copy_committed_file(runtime, record, path, user_id=principal.user_id),
    )
