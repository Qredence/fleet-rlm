"""Find, check and download the files a run produced."""

import asyncio
import hashlib
import json
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from uuid import uuid4

from fleet_rlm import interpreter
from fleet_rlm.config import Settings
from fleet_rlm.interpreter import (
    AsyncSandbox,
    DaytonaError,
    TransferCancelledError,
    safe_workspace_component,
)
from fleet_rlm.workspace_files.browse import workspace_query


def _is_valid_relative_path(path: str, *, root: str) -> bool:
    directory, *parts = path.split("/")
    return directory == root and bool(parts) and all(map(safe_workspace_component, parts))


class ArtifactSizeMismatch(RuntimeError):
    """The transferred artifact differs from its scanned size."""

    def __init__(self) -> None:
        super().__init__("An artifact changed size during publication. Retry the turn.")


async def download_workspace_file(
    sandbox: AsyncSandbox,
    relative_path: str,
    destination: Path,
    *,
    timeout: int,
    expected_size: int | None = None,
) -> None:
    """Stream a workspace file, optionally cancelling if its scanned size is exceeded."""
    source = f"{interpreter.WORKSPACE}/{relative_path}"
    async with asyncio.timeout(timeout):
        if expected_size is None:
            await sandbox.fs.download_file(source, destination)
            return
        exceeded = asyncio.Event()

        def stop_if_larger(written: int, _total: int | None) -> None:
            if written > expected_size:
                exceeded.set()

        try:
            await sandbox.fs.download_file(
                source, destination, on_progress=stop_if_larger, cancel=exceeded
            )
        except TransferCancelledError as error:
            if not exceeded.is_set():
                raise
            raise ArtifactSizeMismatch from error


class ArtifactScanLimit(RuntimeError):
    """Discovery exceeded its work budget before artifact transfer."""


async def list_new_artifacts(
    sandbox: AsyncSandbox,
    known_paths: Mapping[str, tuple[str, int]],
    *,
    settings: Settings,
) -> list[dict]:
    """Discover changed regular files within a bounded walk and hash pass."""
    max_entries = settings.artifact_scan_max_entries
    max_bytes = settings.artifact_scan_max_bytes
    known = {
        str(PurePosixPath(interpreter.WORKSPACE) / path): info for path, info in known_paths.items()
    }
    manifest = f"/tmp/fleet-manifest-{uuid4().hex}.json"  # noqa: S108  # Isolated Daytona guest VM path
    try:
        async with asyncio.timeout(60):
            await sandbox.fs.write_bytes(manifest, json.dumps(known).encode(), atomic=True)
            result = await workspace_query(
                sandbox,
                "scan_artifacts",
                interpreter.ARTIFACTS,
                manifest,
                str(max_entries),
                str(max_bytes),
                timeout=60,
            )
    except Exception, asyncio.CancelledError:
        with suppress(DaytonaError):
            await sandbox.fs.remove(manifest)
        raise
    if isinstance(result, list):
        return result
    limits = {
        "entries": f"{max_entries:,} entries",
        "bytes": f"{max_bytes:,} bytes hashed",
        "depth": "64 nested directories",
    }
    if isinstance(result, str) and result in limits:
        raise ArtifactScanLimit(
            f"Artifact scan exceeded its limit ({limits[result]}). "
            "Reduce the number or size of files in artifacts/."
        )
    raise RuntimeError("Invalid Daytona artifact scan result")


class ArtifactPublicationLimit(RuntimeError):
    """New or changed artifacts exceeded the server's publication budget."""


def _validate_artifact_budget(sizes: list[int], settings: Settings) -> None:
    if settings.artifact_max_files and len(sizes) > settings.artifact_max_files:
        raise ArtifactPublicationLimit(
            f"New or changed artifacts exceed the count limit ({settings.artifact_max_files:,})."
        )
    if (
        settings.artifact_max_file_bytes
        and max(sizes, default=0) > settings.artifact_max_file_bytes
    ):
        raise ArtifactPublicationLimit(
            f"An artifact exceeds the per-file limit ({settings.artifact_max_file_bytes:,} bytes)."
        )
    if settings.artifact_max_total_bytes and sum(sizes) > settings.artifact_max_total_bytes:
        raise ArtifactPublicationLimit(
            "Artifacts exceed the per-turn size limit "
            f"({settings.artifact_max_total_bytes:,} bytes)."
        )


def publication_candidates(
    discovered: list[dict], settings: Settings
) -> list[tuple[str, str, int]]:
    pending = []
    for artifact in discovered:
        path = artifact["path"].removeprefix(f"{interpreter.WORKSPACE}/")
        if ":" in path or "%" in path or not _is_valid_relative_path(path, root="artifacts"):
            continue
        size = artifact["size_bytes"]
        if type(size) is not int or size < 0:
            raise ValueError("Invalid artifact size")
        pending.append((path, artifact["sha256"], size))
    _validate_artifact_budget([size for _, _, size in pending], settings)
    return pending


async def collect_workspace_artifacts(
    sandbox: AsyncSandbox,
    known_files: Mapping[str, tuple[str, int]],
    *,
    settings: Settings,
    max_bytes: int = 2 * 1024 * 1024,
) -> dict[str, bytes]:
    """Download newly created or modified artifacts/... files within max_bytes."""
    if max_bytes < 0:
        raise ValueError("max_bytes must be non-negative")
    discovered = await list_new_artifacts(sandbox, known_files, settings=settings)
    collected: dict[str, bytes] = {}
    pending = publication_candidates(discovered, settings)
    if not pending:
        return collected
    with TemporaryDirectory(prefix="fleet-collect-") as temporary:
        local = Path(temporary) / "artifact"
        for path, digest, size in pending:
            if size > max_bytes:
                continue
            await download_workspace_file(
                sandbox,
                path,
                local,
                timeout=settings.daytona_exec_timeout_seconds,
                expected_size=size,
            )
            if local.stat().st_size != size:
                raise ArtifactSizeMismatch
            data = local.read_bytes()
            if hashlib.sha256(data).hexdigest() != digest:
                raise RuntimeError("Artifact changed during collection")
            collected[path] = data
    return collected
