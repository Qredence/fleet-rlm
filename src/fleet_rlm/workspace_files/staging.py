"""Put files into a sandbox and verify them there."""

import asyncio
import hashlib
import json
from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import asynccontextmanager
from itertools import batched
from pathlib import Path
from uuid import uuid4

from fleet_rlm import interpreter
from fleet_rlm.interpreter import (
    AsyncSandbox,
    DaytonaError,
    NotFoundError,
    SandboxCleanupError,
    SandboxStartupError,
    run_script,
    safe_workspace_component,
)
from fleet_rlm.skills import SkillDefinition, skill_support_files
from fleet_rlm.tracing import span as workspace_span

OPT_SKILLS_ROOT = "/opt/skills"
STAGED_SKILLS_ROOT = "/tmp/fleet-skills"  # noqa: S108  # Isolated Daytona guest VM path


async def reset_managed_workspace(sandbox: AsyncSandbox, *, timeout: int) -> None:
    # Running workers are closed before the next root can reconcile this private disk.
    await run_script(
        sandbox,
        "reset_workspace",
        interpreter.WORKSPACE,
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
        interpreter.WORKSPACE,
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
    prefix = f"{interpreter.WORKSPACE}/"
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
