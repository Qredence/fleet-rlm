"""Store a file, find a session's saved file, and copy it out of storage."""

import asyncio
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from fleet_rlm import db as store
from fleet_rlm.runtime import Runtime
from fleet_rlm.storage import StorageIntegrityError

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
    runtime: Runtime,
    path: Path,
    *,
    searchable_as: str | None = None,
    expected_digest: str | None = None,
) -> store.StoredObject:
    """Record an object, upload it and check the stored bytes.

    The record comes first, so a sweep finds the bytes of an upload that never became a file.
    Pass the file's name when a project may share it, so that project search can read it.
    """
    stored = await asyncio.to_thread(_describe, path, searchable_as)
    if expected_digest is not None and stored.sha256 != expected_digest:
        raise StorageIntegrityError("Artifact changed during publication")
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
