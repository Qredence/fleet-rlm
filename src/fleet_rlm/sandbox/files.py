"""Names, browsing, collection and staging of files in a sandbox and its results."""

import asyncio
import base64
import hashlib
import json
import unicodedata
from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import asynccontextmanager, suppress
from itertools import batched
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

from fleet_rlm.config import Settings
from fleet_rlm.sandbox import daytona as daytona_host
from fleet_rlm.sandbox.daytona import (
    AsyncSandbox,
    DaytonaError,
    NotFoundError,
    SandboxCleanupError,
    SandboxStartupError,
    TransferCancelledError,
    run_script,
    safe_workspace_component,
)
from fleet_rlm.skills.registry import SkillDefinition, skill_support_files
from fleet_rlm.tracing import span as workspace_span


def safe_component(name: str) -> bool:
    return safe_workspace_component(name) and ":" not in name and "%" not in name


def valid_file_path(path: str, *, roots: tuple[str, ...] = ("files", "artifacts")) -> bool:
    root, *parts = path.split("/")
    return root in roots and bool(parts) and all(map(safe_component, parts))


def result_path(session_id: UUID, path: str) -> str:
    """Where a turn's result goes in its project. Each thread path has its own project path."""
    name = Path(path)
    suffix = hashlib.sha256(f"{session_id}/{path}".encode()).hexdigest()[:20]
    stem = name.stem.encode()[:140].decode(errors="ignore")
    filename = unicodedata.normalize("NFC", f"{stem}-{suffix}{name.suffix[:16].rstrip()}")
    if filename.startswith("inline-message-"):
        filename = f"result-{filename}"
    return f"results/{filename if safe_component(filename) else f'result-{suffix}'}"


class WorkspaceBrowseLimit(RuntimeError):
    pass


async def workspace_query(sandbox: AsyncSandbox, name: str, *args: str, timeout: int):
    error = RuntimeError("Could not read the Daytona workspace")
    result = await run_script(sandbox, name, *args, timeout=timeout, error=error)
    return json.loads(result.stdout)


async def list_workspace_files(sandbox: AsyncSandbox, *, timeout: int) -> list[dict]:
    entries = await workspace_query(sandbox, "list_files", daytona_host.WORKSPACE, timeout=timeout)
    if entries is None:
        raise WorkspaceBrowseLimit("Workspace browsing supports up to 5,000 files")
    return entries


async def read_browsable_workspace_file(
    sandbox: AsyncSandbox, relative_path: str, *, timeout: int
) -> bytes | None:
    result = await workspace_query(
        sandbox, "read_file", daytona_host.WORKSPACE, relative_path, timeout=timeout
    )
    if result is None:
        return None
    if result.get("too_large"):
        raise WorkspaceBrowseLimit("Workspace file preview and download support files up to 1 MiB")
    return base64.b64decode(result["data"], validate=True)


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
    expected_size: int,
) -> None:
    """Download a workspace file and require its scanned size."""
    source = f"{daytona_host.WORKSPACE}/{relative_path}"
    async with asyncio.timeout(timeout):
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
    if (await asyncio.to_thread(destination.stat)).st_size != expected_size:
        raise ArtifactSizeMismatch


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
        str(PurePosixPath(daytona_host.WORKSPACE) / path): info
        for path, info in known_paths.items()
    }
    manifest = f"/tmp/fleet-manifest-{uuid4().hex}.json"  # noqa: S108  # Isolated Daytona guest VM path
    try:
        async with asyncio.timeout(60):
            await sandbox.fs.write_bytes(manifest, json.dumps(known).encode(), atomic=True)
            result = await workspace_query(
                sandbox,
                "scan_artifacts",
                daytona_host.ARTIFACTS,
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
        path = artifact["path"].removeprefix(f"{daytona_host.WORKSPACE}/")
        if not valid_file_path(path, roots=("artifacts",)):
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
            data = local.read_bytes()
            if hashlib.sha256(data).hexdigest() != digest:
                raise RuntimeError("Artifact changed during collection")
            collected[path] = data
    return collected


OPT_SKILLS_ROOT = "/opt/skills"
STAGED_SKILLS_ROOT = "/tmp/fleet-skills"  # noqa: S108  # Isolated Daytona guest VM path


async def reset_managed_workspace(sandbox: AsyncSandbox, *, timeout: int) -> None:
    # Running workers are closed before the next root can reconcile this private disk.
    await run_script(
        sandbox,
        "reset_workspace",
        daytona_host.WORKSPACE,
        timeout=timeout,
        error=SandboxStartupError("Could not reset the Daytona workspace"),
    )


async def reconcile_managed_workspace(
    sandbox: AsyncSandbox, manifest: dict[str, tuple[str, int]], *, timeout: int
) -> set[str]:
    """Prune uncommitted entries and retain only verified, independent regular files."""
    encoded = json.dumps(manifest)
    if len(encoded) > 64 * 1024:
        # Avoid platform argument limits for unusually large manifests.
        await reset_managed_workspace(sandbox, timeout=timeout)
        return set()
    result = await run_script(
        sandbox,
        "reconcile_workspace",
        daytona_host.WORKSPACE,
        encoded,
        timeout=timeout,
        error=SandboxStartupError("Could not reconcile the Daytona workspace"),
    )
    return set(json.loads(result.stdout))


def _normalize_input_path(raw_path: str) -> str:
    parts = raw_path.split("/")
    if not all(safe_workspace_component(part) for part in parts):
        raise ValueError(f"Invalid workspace input path: {raw_path!r}")
    normalized_parts = parts if parts[0] == "files" and len(parts) >= 2 else ["files", *parts]
    return "/".join(normalized_parts)


async def _write_files(sandbox: AsyncSandbox, files: Mapping[str, bytes]) -> None:
    """Write in-memory files to absolute paths. Daytona creates the missing folders."""
    result = await sandbox.fs.write_many(files, atomic=True)
    if result.errors:  # Daytona reports a file it couldn't write here and doesn't raise.
        raise SandboxStartupError("Could not write every file to the Daytona workspace")


async def verify_staged_files(
    sandbox: AsyncSandbox, files: Mapping[str, tuple[str, int]], *, timeout: int
) -> None:
    """Check the SHA-256 and size of files at absolute paths, inside the sandbox."""
    # Batches keep the command line within the system limit in very large sessions.
    for batch in batched(files.items(), 200, strict=False):
        async with asyncio.timeout(timeout):
            await run_script(
                sandbox,
                "verify_files",
                *(str(value) for path, expected in batch for value in (path, *expected)),
                timeout=timeout,
                error=SandboxStartupError("Daytona workspace file failed integrity verification"),
            )


async def _stage_bytes(
    sandbox: AsyncSandbox, files: Mapping[str, bytes], *, timeout: int
) -> dict[str, tuple[str, int]]:
    """Write in-memory files to absolute paths and verify them there."""
    expected = {path: (hashlib.sha256(data).hexdigest(), len(data)) for path, data in files.items()}
    async with asyncio.timeout(timeout):
        await _write_files(sandbox, files)
        await verify_staged_files(sandbox, expected, timeout=timeout)
    return expected


async def stage_verified_file(
    sandbox: AsyncSandbox, source: Path, destination: str, *, sha256: str, size: int, timeout: int
) -> None:
    """Upload a local file to an absolute path and verify it there."""
    async with asyncio.timeout(timeout):
        await sandbox.fs.upload_file(source, destination, atomic=True)
        await verify_staged_files(sandbox, {destination: (sha256, size)}, timeout=timeout)


async def _remove_staged(sandbox: AsyncSandbox, path: str, *, timeout: int, failure: str) -> None:
    try:
        async with asyncio.timeout(min(timeout, 10)):
            await sandbox.fs.remove(path, recursive=True)
    except NotFoundError:
        pass  # Nothing was staged, or it is already gone.
    except (DaytonaError, TimeoutError) as error:
        raise SandboxCleanupError(failure) from error


async def stage_workspace_bytes(
    sandbox: AsyncSandbox,
    files: Mapping[str, bytes],
    *,
    timeout: int,
) -> list[dict]:
    """Reset /workspace and stage in-memory input files with verified SHA-256 and size."""
    staged: dict[str, bytes] = {}
    for raw_path, payload in files.items():
        relative_path = _normalize_input_path(raw_path)
        if relative_path in staged:
            raise ValueError(f"Duplicate workspace input path: {relative_path!r}")
        staged[relative_path] = bytes(payload)

    await reset_managed_workspace(sandbox, timeout=timeout)
    if not staged:
        return []
    prefix = f"{daytona_host.WORKSPACE}/"
    expected = await _stage_bytes(
        sandbox, {f"{prefix}{path}": data for path, data in staged.items()}, timeout=timeout
    )
    return [
        {
            "path": path.removeprefix(prefix),
            "kind": "input",
            "sha256": digest,
            "size_bytes": size,
        }
        for path, (digest, size) in sorted(expected.items())
    ]


def _skill_files_to_stage(
    active_skills: Sequence[SkillDefinition],
) -> dict[str, dict[str, bytes]]:
    staged: dict[str, dict[str, bytes]] = {}
    for skill in active_skills:
        if skill.name in staged or not safe_workspace_component(skill.name):
            continue
        if files := skill_support_files(skill):
            staged[skill.name] = files
    return staged


async def _probe_staged_skills(
    sandbox: AsyncSandbox, skill_files: Mapping[str, Mapping[str, bytes]], *, timeout: int
) -> dict[str, str]:
    expected = {
        name: {path: hashlib.sha256(data).hexdigest() for path, data in files.items()}
        for name, files in skill_files.items()
    }
    async with asyncio.timeout(timeout):
        result = await run_script(
            sandbox,
            "probe_skills",
            OPT_SKILLS_ROOT,
            STAGED_SKILLS_ROOT,
            json.dumps(expected, separators=(",", ":")),
            timeout=timeout,
            error=SandboxStartupError(
                "Could not probe bundled skill files in the Daytona workspace"
            ),
        )
    parsed = json.loads(result.stdout)
    if not isinstance(parsed, dict):
        raise SandboxStartupError("Invalid bundled skill probe result from Daytona workspace")
    return {str(name): str(path) for name, path in parsed.items()}


async def _stage_single_skill(
    sandbox: AsyncSandbox, name: str, files: Mapping[str, bytes], *, timeout: int
) -> str:
    target = f"{STAGED_SKILLS_ROOT}/{name}"
    async with asyncio.timeout(timeout):
        await run_script(
            sandbox,
            "prepare_skill",
            STAGED_SKILLS_ROOT,
            name,
            timeout=timeout,
            error=SandboxStartupError(f"Could not prepare staged skill directory for {name}"),
        )
        await _write_files(sandbox, {f"{target}/{path}": data for path, data in files.items()})
        locked = await sandbox.process.run(
            argv=["chmod", "-R", "a-w", target],
            timeout=timeout,
            execution_timeout=timeout,
        )
        if locked.exit_code != 0:
            raise SandboxStartupError(f"Could not lock staged skill directory for {name}")
    return target


async def stage_bundled_skill_files(
    sandbox: AsyncSandbox,
    active_skills: Sequence[SkillDefinition],
    *,
    timeout: int,
) -> dict[str, str]:
    """Ensure bundled skill support files exist in /opt/skills or /tmp/fleet-skills."""
    skill_files = _skill_files_to_stage(active_skills)
    if not skill_files:
        return {}
    resolved = await _probe_staged_skills(sandbox, skill_files, timeout=timeout)
    for name, files in skill_files.items():
        if name not in resolved:
            resolved[name] = await _stage_single_skill(sandbox, name, files, timeout=timeout)
    return resolved


@asynccontextmanager
async def stage_prior_prompt(
    sandbox: AsyncSandbox, prompt: str, *, run_id: str, timeout: int, source_kind: str = "prompt"
) -> AsyncGenerator[str]:
    """Expose a saved prompt to Python for this turn without creating a workspace attachment."""
    destination = f"/tmp/fleet-history-{uuid4().hex}.txt"  # noqa: S108  # Isolated Daytona guest VM path
    data = prompt.encode("utf-8")
    try:
        with workspace_span(
            "daytona.history.stage",
            attributes={
                "daytona.sandbox_id": sandbox.id,
                "fleet.prior_run_id": run_id,
                "fleet.prompt_size_bytes": len(data),
                "fleet.session_source": source_kind,
            },
        ):
            await _stage_bytes(sandbox, {destination: data}, timeout=timeout)
        yield destination
    finally:
        await _remove_staged(
            sandbox,
            destination,
            timeout=timeout,
            failure="Could not remove the staged prior message",
        )


@asynccontextmanager
async def project_staging_directory(sandbox: AsyncSandbox, *, timeout: int) -> AsyncGenerator[str]:
    """Hold this turn's verified project copies outside the managed workspace folders."""
    directory = f"/tmp/fleet-project-{uuid4().hex}"  # noqa: S108  # Isolated Daytona guest VM path
    try:
        yield directory
    finally:
        await _remove_staged(
            sandbox, directory, timeout=timeout, failure="Could not remove staged project files"
        )
