"""Store a file, find a session's saved file, and copy it out of storage."""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select

from fleet_rlm import db as store
from fleet_rlm.http.dependencies import require_session
from fleet_rlm.runtime import Runtime
from fleet_rlm.storage import StorageIntegrityError, StorageObjectMissing
from fleet_rlm.workspace_files.objects import store_bytes as store_bytes
from fleet_rlm.workspace_files.objects import store_file as store_file
from fleet_rlm.workspace_files.paths import valid_file_path


async def workspace_file(runtime: Runtime, session_id: UUID, file_path: str) -> store.File:
    if not valid_file_path(file_path):
        raise HTTPException(400, "Invalid workspace path")
    async with runtime.sessionmaker() as db:
        file = await db.scalar(
            select(store.File)
            .join(store.Session)
            .where(
                store.File.session_id == session_id,
                store.File.path == file_path,
                store.Session.deleting.is_(False),
            )
        )
        if file is None:
            await require_session(db, session_id)
    if file is None:
        raise HTTPException(404, "File not found")
    return file


async def copy_committed_file(
    runtime: Runtime,
    record: store.File,
    path: Path,
    *,
    max_bytes: int | None = None,
    expected_sha: str | None = None,
) -> None:
    for attempt in range(2):
        if expected_sha is not None and record.sha256 != expected_sha:
            raise StorageIntegrityError("The artifact changed")
        if max_bytes is not None and record.size_bytes > max_bytes:
            raise HTTPException(413, "Workspace file exceeds the preview size limit")
        try:
            await runtime.storage.download(
                record.object_key, path, sha256=record.sha256, size=record.size_bytes
            )
            return
        except StorageObjectMissing:
            if attempt:
                raise
            # A detached manifest snapshot can lose its object to a concurrent replacement.
            current = await workspace_file(runtime, record.session_id, record.path)
            if current.object_key == record.object_key:
                raise
            record = current


async def read_workspace_file(
    runtime: Runtime, record: store.File, *, max_bytes: int, expected_sha: str | None = None
) -> bytes:
    with TemporaryDirectory(prefix="fleet-read-") as temporary:
        path = Path(temporary) / "file"
        await copy_committed_file(
            runtime, record, path, max_bytes=max_bytes, expected_sha=expected_sha
        )
        return await asyncio.to_thread(path.read_bytes)
