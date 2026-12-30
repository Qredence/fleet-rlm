"""Store a file, find a session's saved file, and copy it out of storage."""

import asyncio
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import select

from fleet_rlm import db as store
from fleet_rlm.http.dependencies import require_session, valid_file_path
from fleet_rlm.runtime import Runtime
from fleet_rlm.storage import StorageIntegrityError, StorageObjectMissing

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
_SEARCHABLE_BYTES = 65536


def _describe(path: Path, searchable_as: str | None) -> store.StoredObject:
    with path.open("rb") as body:
        digest = hashlib.file_digest(body, "sha256").hexdigest()
        size = body.tell()
        body.seek(0)
        start = body.read(_SEARCHABLE_BYTES)
    text = None
    if searchable_as and Path(searchable_as).suffix.lower() in _SEARCHABLE_SUFFIXES:
        text = start.decode("utf-8", "replace") if start and b"\x00" not in start else None
    return store.StoredObject(
        key=f"objects/{uuid4()}", sha256=digest, size_bytes=size, search_text=text
    )


async def store_file(
    runtime: Runtime, path: Path, *, searchable_as: str | None = None
) -> store.StoredObject:
    """Record an object, upload it and check the stored bytes.

    The record comes first, so a sweep finds the bytes of an upload that never became a file.
    Pass the file's name when a project may share it, so that project search can read it.
    """
    stored = await asyncio.to_thread(_describe, path, searchable_as)
    async with runtime.sessionmaker.begin() as db:
        db.add(stored)
    await runtime.storage.put(stored.key, path, sha256=stored.sha256, size=stored.size_bytes)
    return stored


async def store_bytes(
    runtime: Runtime, content: bytes, searchable_as: str | None
) -> store.StoredObject:
    with TemporaryDirectory(prefix="fleet-save-") as directory:
        path = Path(directory) / "content"
        await asyncio.to_thread(path.write_bytes, content)
        return await store_file(runtime, path, searchable_as=searchable_as)


async def workspace_file(
    runtime: Runtime, session_id: UUID, file_path: str, *, user_id: str
) -> store.File:
    if not valid_file_path(file_path):
        raise HTTPException(400, "Invalid workspace path")
    async with runtime.sessionmaker() as db:
        file = await db.scalar(
            select(store.File)
            .join(store.Session)
            .join(store.ProjectMember, store.ProjectMember.project_id == store.Session.project_id)
            .where(
                store.File.session_id == session_id,
                store.File.path == file_path,
                store.ProjectMember.user_id == user_id,
                store.Session.deleting.is_(False),
            )
        )
        if file is None:
            await require_session(db, session_id, user_id)
    if file is None:
        raise HTTPException(404, "File not found")
    return file


async def copy_committed_file(
    runtime: Runtime,
    record: store.File,
    path: Path,
    *,
    user_id: str,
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
            current = await workspace_file(runtime, record.session_id, record.path, user_id=user_id)
            if current.object_key == record.object_key:
                raise
            record = current


async def read_workspace_file(
    runtime: Runtime,
    record: store.File,
    *,
    user_id: str,
    max_bytes: int,
    expected_sha: str | None = None,
) -> bytes:
    with TemporaryDirectory(prefix="fleet-read-") as temporary:
        path = Path(temporary) / "file"
        await copy_committed_file(
            runtime,
            record,
            path,
            user_id=user_id,
            max_bytes=max_bytes,
            expected_sha=expected_sha,
        )
        return await asyncio.to_thread(path.read_bytes)
