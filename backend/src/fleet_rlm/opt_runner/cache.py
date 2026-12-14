"""Verified host cache for optimization artifacts and dataset bytes."""

from __future__ import annotations

import asyncio
import hashlib
import os
import weakref
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

from .. import db as store
from .. import interpreter, opt_datasets
from ..config import Settings
from ..opt_spec import (
    OptimizationTarget,
)
from ..storage import (
    ObjectStorage,
    StorageIntegrityError,
    private_temp_path,
    write_private_file,
)
from .common import OptimizationRuntimeLike, resolve_eval_datasets_dir

_LOOP_SHA_LOCKS: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, weakref.WeakValueDictionary[str, asyncio.Lock]
] = weakref.WeakKeyDictionary()


def _sha_lock(key: str) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    locks = _LOOP_SHA_LOCKS.setdefault(loop, weakref.WeakValueDictionary())
    return locks.setdefault(key, asyncio.Lock())


# Private 0700 host SHA-256 cache (artifacts & datasets)


def ensure_private_cache_dir(cache_dir: Path) -> Path:
    cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name == "posix":
        with suppress(OSError):
            os.chmod(cache_dir, 0o700)
    return cache_dir


def _verify_cached_file(path: Path, expected_sha256: str, expected_size: int | None = None) -> bool:
    if not path.is_file():
        return False
    try:
        if expected_size is not None and path.stat().st_size != expected_size:
            return False
        with path.open("rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest() == expected_sha256
    except OSError:
        return False


async def _download_verified(
    storage: ObjectStorage, target: Path, key: str, digest: str, size: int
) -> None:
    temporary = await asyncio.to_thread(private_temp_path, target)
    try:
        await storage.download(key, temporary, sha256=digest, size=size)
        await asyncio.to_thread(temporary.replace, target)
    finally:
        await asyncio.to_thread(temporary.unlink, missing_ok=True)


async def materialize_artifact(
    runtime: OptimizationRuntimeLike,
    *,
    object_key: str,
    sha256: str,
    size_bytes: int,
) -> Path:
    """Download and SHA-256 verify an optimization artifact into the 0700 host cache."""
    async with _sha_lock(f"artifact:{sha256}"):
        cache_dir = await asyncio.to_thread(ensure_private_cache_dir, runtime.artifact_cache_dir)
        cached = cache_dir / f"{sha256}.json"
        if await asyncio.to_thread(_verify_cached_file, cached, sha256, size_bytes):
            return cached
        await _download_verified(runtime.storage, cached, object_key, sha256, size_bytes)
        return cached


async def evict_cached_dataset(cache_dir: Path, sha256: str) -> None:
    async with _sha_lock(f"dataset:{sha256}"):
        await asyncio.to_thread((cache_dir / f"{sha256}.jsonl").unlink, missing_ok=True)


def _matches_dataset(raw: bytes, record: store.OptimizationDataset) -> bool:
    return len(raw) == record.size_bytes and hashlib.sha256(raw).hexdigest() == record.sha256


async def materialize_dataset_bytes(
    runtime: OptimizationRuntimeLike,
    record: store.OptimizationDataset,
) -> bytes:
    """Read dataset bytes from host SHA cache, falling back to Neon S3 or Daytona Volume."""
    async with _sha_lock(f"dataset:{record.sha256}"):
        cache_dir = await asyncio.to_thread(ensure_private_cache_dir, runtime.artifact_cache_dir)
        cached = cache_dir / f"{record.sha256}.jsonl"
        with suppress(OSError):
            if (await asyncio.to_thread(cached.stat)).st_size == record.size_bytes:
                raw = await asyncio.to_thread(cached.read_bytes)
                if await asyncio.to_thread(_matches_dataset, raw, record):
                    return raw

        if record.storage_backend == "daytona_volume":
            raw = await interpreter.read_volume_dataset(
                runtime.settings.model_copy(
                    update={"daytona_dataset_volume": record.storage_volume}
                )
                if record.storage_volume
                else runtime.settings,
                record.object_key,
                daytona=runtime.volume_daytona or runtime.daytona,
            )
            if not await asyncio.to_thread(_matches_dataset, raw, record):
                raise StorageIntegrityError("Daytona volume dataset integrity check failed")
            await asyncio.to_thread(write_private_file, cached, raw)
            return raw

        await _download_verified(
            runtime.storage, cached, record.object_key, record.sha256, record.size_bytes
        )
        return await asyncio.to_thread(cached.read_bytes)


# Dataset storage dispatch & built-in summary cache


def builtin_dataset_path(
    settings: Settings, dataset_id: str
) -> tuple[OptimizationTarget, Path] | None:
    builtin = opt_datasets.BUILTIN_DATASETS.get(dataset_id)
    if builtin is None:
        return None
    target, filename = builtin
    return target, resolve_eval_datasets_dir(settings) / filename


async def store_dataset_bytes(
    runtime: OptimizationRuntimeLike,
    *,
    dataset_id: UUID,
    raw_bytes: bytes,
) -> tuple[str, str, int]:
    object_key = runtime.storage.optimization_dataset_key(dataset_id)
    with TemporaryDirectory(prefix="fleet-opt-ds-") as temporary:
        path = Path(temporary) / "dataset.jsonl"
        await asyncio.to_thread(path.write_bytes, raw_bytes)
        digest, size_bytes = await runtime.storage.put_object(object_key, path)

    with suppress(OSError):
        async with _sha_lock(f"dataset:{digest}"):
            cache = await asyncio.to_thread(ensure_private_cache_dir, runtime.artifact_cache_dir)
            await asyncio.to_thread(write_private_file, cache / f"{digest}.jsonl", raw_bytes)
    return object_key, digest, size_bytes


async def delete_dataset_from_backend(
    runtime: OptimizationRuntimeLike,
    *,
    storage_backend: str,
    object_key: str,
    storage_volume: str | None = None,
) -> None:
    if storage_backend == "daytona_volume":
        await interpreter.delete_volume_dataset(
            runtime.settings.model_copy(update={"daytona_dataset_volume": storage_volume})
            if storage_volume
            else runtime.settings,
            object_key,
            daytona=runtime.volume_daytona or runtime.daytona,
        )
    else:
        await runtime.storage.delete_object(object_key)
