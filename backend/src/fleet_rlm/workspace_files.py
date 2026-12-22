"""Stage, verify and collect files in a Daytona workspace."""

import asyncio
import base64
import hashlib
import json
from collections.abc import (
    AsyncGenerator,
    Mapping,
    Sequence,
)
from contextlib import (
    asynccontextmanager,
    suppress,
)
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from uuid import uuid4

from . import interpreter
from .config import Settings
from .interpreter import (
    AsyncSandbox,
    DaytonaError,
    NotFoundError,
    SandboxCleanupError,
    SandboxStartupError,
    TransferCancelledError,
    safe_workspace_component,
)
from .skills import SkillDefinition, skill_support_digest, skill_support_files
from .tracing import span as workspace_span

OPT_SKILLS_ROOT = "/opt/skills"
STAGED_SKILLS_ROOT = "/tmp/fleet-skills"
_SKILL_DIGEST_FILENAME = ".fleet_digest"


async def reset_managed_workspace(sandbox: AsyncSandbox, *, timeout: int) -> None:
    # Running workers are closed before the next root can reconcile this private disk.
    result = await sandbox.process.run(
        argv=[
            "python",
            "-c",
            r'''
"""Empty the folders Fleet manages. Argument: the workspace root."""

import shutil
import sys
from pathlib import Path

for name in ("files", "artifacts"):
    path = Path(sys.argv[1]) / name
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path)
    path.mkdir(parents=True, exist_ok=True)
''',
            interpreter.WORKSPACE,
        ],
        execution_timeout=timeout,
        timeout=timeout,
    )
    if result.exit_code != 0:
        raise SandboxStartupError("Could not reset the Daytona workspace")


async def reconcile_managed_workspace(
    sandbox: AsyncSandbox, manifest: dict[str, tuple[str, int]], *, timeout: int
) -> set[str]:
    """Prune uncommitted entries and retain only verified, independent regular files."""
    encoded = json.dumps(manifest)
    if len(encoded) > 64 * 1024:
        # Avoid platform argument limits for unusually large manifests.
        await reset_managed_workspace(sandbox, timeout=timeout)
        return set()
    script = r'''
"""Delete every managed entry whose bytes don't match, and print the names that do.

Arguments: the workspace root, and JSON that maps each path to its SHA-256 and size.
"""

import hashlib
import json
import shutil
import stat
import sys
from pathlib import Path

root = Path(sys.argv[1])
expected = json.loads(sys.argv[2])
directories = {Path("files"), Path("artifacts")}
for name in expected:
    directories.update(Path(name).parents)
matched = []


def reconcile(relative):
    path = root / relative
    info = path.lstat()
    if stat.S_ISDIR(info.st_mode):
        if relative not in directories:
            shutil.rmtree(path)
            return
        for child in path.iterdir():
            reconcile(relative / child.name)
        return
    name = str(relative)
    if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and name in expected:
        digest, size = expected[name]
        if info.st_size == size:
            with path.open("rb") as f:
                if hashlib.file_digest(f, "sha256").hexdigest() == digest:
                    matched.append(name)
                    return
    path.unlink()


for name in ("files", "artifacts"):
    path = root / name
    if path.exists() or path.is_symlink():
        reconcile(Path(name))
    path.mkdir(exist_ok=True)
print(json.dumps(matched))
'''
    result = await sandbox.process.run(
        argv=["python", "-c", script, interpreter.WORKSPACE, encoded],
        execution_timeout=timeout,
        timeout=timeout,
    )
    if result.exit_code != 0:
        raise SandboxStartupError("Could not reconcile the Daytona workspace")
    return set(json.loads(result.stdout))


def _is_valid_relative_path(path: str, *, root: str) -> bool:
    directory, *parts = path.split("/")
    return directory == root and bool(parts) and all(map(safe_workspace_component, parts))


def _normalize_input_path(raw_path: str) -> str:
    parts = raw_path.split("/")
    if not all(safe_workspace_component(part) for part in parts):
        raise ValueError(f"Invalid workspace input path: {raw_path!r}")
    normalized_parts = parts if parts[0] == "files" and len(parts) >= 2 else ["files", *parts]
    return "/".join(normalized_parts)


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
    manifest: list[dict] = []
    if not staged:
        return manifest

    with TemporaryDirectory(prefix="fleet-stage-") as temporary:
        local = Path(temporary) / "file"
        for relative_path in sorted(staged):
            data = staged[relative_path]
            digest = hashlib.sha256(data).hexdigest()
            size = len(data)
            local.write_bytes(data)
            await upload_workspace_file(
                sandbox,
                local,
                relative_path,
                sha256=digest,
                size=size,
                timeout=timeout,
            )
            manifest.append(
                {
                    "path": relative_path,
                    "kind": "input",
                    "sha256": digest,
                    "size_bytes": size,
                }
            )
    return manifest


def _collect_skill_manifests(
    active_skills: Sequence[SkillDefinition],
) -> dict[str, tuple[dict[str, bytes], str]]:
    manifests: dict[str, tuple[dict[str, bytes], str]] = {}
    for skill in active_skills:
        if skill.name in manifests or not safe_workspace_component(skill.name):
            continue
        files = skill_support_files(skill)
        if files:
            manifests[skill.name] = (files, skill_support_digest(files))
    return manifests


async def _probe_staged_skills(
    sandbox: AsyncSandbox,
    manifests: Mapping[str, tuple[dict[str, bytes], str]],
    *,
    timeout: int,
) -> dict[str, str]:
    expected = {
        name: {
            "digest": digest,
            "files": {
                relpath: hashlib.sha256(content).hexdigest() for relpath, content in files.items()
            },
        }
        for name, (files, digest) in manifests.items()
    }
    async with asyncio.timeout(timeout):
        result = await sandbox.process.run(
            argv=[
                "python",
                "-c",
                _PROBE_SKILLS,
                OPT_SKILLS_ROOT,
                STAGED_SKILLS_ROOT,
                json.dumps(expected, separators=(",", ":")),
            ],
            timeout=timeout,
            execution_timeout=timeout,
        )
    if result.exit_code != 0:
        raise SandboxStartupError("Could not probe bundled skill files in the Daytona workspace")
    parsed = json.loads(result.stdout)
    if not isinstance(parsed, dict):
        raise SandboxStartupError("Invalid bundled skill probe result from Daytona workspace")
    return {str(name): str(path) for name, path in parsed.items()}


async def _stage_single_skill(
    sandbox: AsyncSandbox,
    name: str,
    files: Mapping[str, bytes],
    digest: str,
    *,
    timeout: int,
) -> str:
    target = f"{STAGED_SKILLS_ROOT.rstrip('/')}/{name}"
    subdirs = sorted({parent for rel in files if (parent := str(PurePosixPath(rel).parent)) != "."})
    async with asyncio.timeout(timeout):
        prepared = await sandbox.process.run(
            argv=[
                "python",
                "-c",
                _PREPARE_STAGED_SKILL,
                STAGED_SKILLS_ROOT,
                name,
                json.dumps(subdirs, separators=(",", ":")),
            ],
            timeout=timeout,
            execution_timeout=timeout,
        )
        if prepared.exit_code != 0:
            raise SandboxStartupError(f"Could not prepare staged skill directory for {name}")
        for relpath in sorted(files):
            await sandbox.fs.write_bytes(f"{target}/{relpath}", files[relpath], atomic=True)
        await sandbox.fs.write_bytes(
            f"{target}/{_SKILL_DIGEST_FILENAME}", digest.encode("utf-8"), atomic=True
        )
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
    manifests = _collect_skill_manifests(active_skills)
    if not manifests:
        return {}
    resolved = await _probe_staged_skills(sandbox, manifests, timeout=timeout)
    for name, (files, digest) in manifests.items():
        if name not in resolved:
            resolved[name] = await _stage_single_skill(
                sandbox, name, files, digest, timeout=timeout
            )
    return resolved


async def upload_workspace_file(
    sandbox: AsyncSandbox,
    source: Path,
    relative_path: str,
    *,
    sha256: str,
    size: int,
    timeout: int,
) -> None:
    await _upload_verified_file(
        sandbox,
        source,
        f"{interpreter.WORKSPACE}/{relative_path}",
        sha256=sha256,
        size=size,
        timeout=timeout,
    )


@asynccontextmanager
async def stage_prior_prompt(
    sandbox: AsyncSandbox, prompt: str, *, run_id: str, timeout: int, source_kind: str = "prompt"
) -> AsyncGenerator[str]:
    """Expose a saved prompt to Python for this turn without creating a workspace attachment."""
    destination = f"/tmp/fleet-history-{uuid4().hex}.txt"
    data = prompt.encode("utf-8")
    try:
        with (
            TemporaryDirectory(prefix="fleet-history-") as temporary,
            workspace_span(
                "daytona.history.stage",
                attributes={
                    "daytona.sandbox_id": sandbox.id,
                    "fleet.prior_run_id": run_id,
                    "fleet.prompt_size_bytes": len(data),
                    "fleet.session_source": source_kind,
                },
            ),
        ):
            source = Path(temporary) / "prompt.txt"
            source.write_bytes(data)
            await _upload_verified_file(
                sandbox,
                source,
                destination,
                sha256=hashlib.sha256(data).hexdigest(),
                size=len(data),
                timeout=timeout,
            )
        yield destination
    finally:
        try:
            async with asyncio.timeout(min(timeout, 10)):
                await sandbox.fs.remove(destination)
        except NotFoundError:
            pass  # The staged file is already absent, so cleanup is complete.
        except (DaytonaError, TimeoutError) as error:
            raise SandboxCleanupError("Could not remove the staged prior message") from error


@asynccontextmanager
async def project_staging_directory(sandbox: AsyncSandbox, *, timeout: int) -> AsyncGenerator[str]:
    """Hold this turn's verified project copies outside the managed workspace folders."""
    directory = f"/tmp/fleet-project-{uuid4().hex}"
    try:
        yield directory
    finally:
        try:
            async with asyncio.timeout(min(timeout, 10)):
                result = await sandbox.process.run(
                    argv=["rm", "-rf", directory], timeout=timeout, execution_timeout=timeout
                )
        except (DaytonaError, TimeoutError) as error:
            raise SandboxCleanupError("Could not remove staged project files") from error
        if result.exit_code != 0:
            raise SandboxCleanupError("Could not remove staged project files")


async def stage_verified_file(
    sandbox: AsyncSandbox, source: Path, destination: str, *, sha256: str, size: int, timeout: int
) -> None:
    """Upload bytes to an absolute sandbox path and verify their digest there."""
    await _upload_verified_file(
        sandbox, source, destination, sha256=sha256, size=size, timeout=timeout
    )


async def _upload_verified_file(
    sandbox: AsyncSandbox, source: Path, destination: str, *, sha256: str, size: int, timeout: int
) -> None:
    async with asyncio.timeout(timeout):
        result = await sandbox.process.run(
            argv=["mkdir", "-p", str(PurePosixPath(destination).parent)],
            timeout=timeout,
            execution_timeout=timeout,
        )
        if result.exit_code != 0:
            raise SandboxStartupError("Could not create the Daytona file directory")
        await sandbox.fs.upload_file(source, destination, atomic=True)
        await verify_staged_file(sandbox, destination, sha256, size, timeout)


async def verify_staged_file(
    sandbox: AsyncSandbox, destination: str, sha256: str, size: int, timeout: int
) -> None:
    async with asyncio.timeout(timeout):
        result = await sandbox.process.run(
            argv=[
                "python",
                "-c",
                r'''
"""Exit with 1 unless a regular file has the expected bytes. Arguments: path, SHA-256, size."""

import hashlib
import os
import stat
import sys

with open(
    sys.argv[1],
    "rb",
    opener=lambda path, flags: os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK),
) as file:
    info = os.fstat(file.fileno())
    expected_size = int(sys.argv[3])
    if not stat.S_ISREG(info.st_mode) or info.st_size != expected_size:
        raise SystemExit(1)
    digest = hashlib.file_digest(file, "sha256").hexdigest()
    if (digest, file.tell()) != (sys.argv[2], expected_size):
        raise SystemExit(1)
''',
                destination,
                sha256,
                str(size),
            ],
            timeout=timeout,
            execution_timeout=timeout,
        )
        if result.exit_code != 0:
            raise SandboxStartupError("Daytona workspace file failed integrity verification")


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


class WorkspaceBrowseLimit(RuntimeError):
    pass


async def _workspace_query(sandbox: AsyncSandbox, code: str, timeout: int, *args: str):
    result = await sandbox.process.run(
        argv=["python", "-c", code, *args], timeout=timeout, execution_timeout=timeout
    )
    if result.exit_code != 0:
        raise RuntimeError("Could not read the Daytona workspace")
    return json.loads(result.stdout)


async def list_workspace_files(sandbox: AsyncSandbox, *, timeout: int) -> list[dict]:
    entries = await _workspace_query(
        sandbox,
        r'''
"""Print the regular files a person can browse, or null when there are too many.

Argument: the workspace root.
"""

import json
import os
import stat
import sys

root = sys.argv[1]
entries = []
for directory, folders, names, fd in os.fwalk(root, follow_symlinks=False):
    folders[:] = sorted(
        name
        for name in folders
        if name != ".git" and not (directory == root and name == "artifacts")
    )
    for name in sorted(names):
        if name == ".git":
            continue
        try:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if stat.S_ISREG(info.st_mode):
            entries.append(
                {
                    "path": os.path.relpath(os.path.join(directory, name), root),
                    "size_bytes": info.st_size,
                    "revision": str(info.st_mtime_ns),
                }
            )
        if len(entries) > 5000:
            break
    if len(entries) > 5000:
        entries = None
        break
print(json.dumps(entries, separators=(",", ":")))
''',
        timeout,
        interpreter.WORKSPACE,
    )
    if entries is None:
        raise WorkspaceBrowseLimit("Workspace browsing supports up to 5,000 files")
    return entries


async def read_browsable_workspace_file(
    sandbox: AsyncSandbox, relative_path: str, *, timeout: int
) -> bytes | None:
    # Open each component relative to an already-open directory. A symlink
    # swap cannot redirect the read to another mount or outside the volume.
    result = await _workspace_query(
        sandbox,
        r'''
"""Print one small file as base64 JSON, or null when it can't be browsed.

Arguments: the workspace root and a relative path. Each folder is opened relative to the last, so
swapping one for a link can't redirect the read.
"""

import base64
import errno
import json
import os
import stat
import sys
from contextlib import ExitStack

root = sys.argv[1]
parts = sys.argv[2].split("/")
limit = 1024 * 1024
result = None
try:
    with ExitStack() as stack:
        directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        fd = os.open(root, directory_flags)
        stack.callback(os.close, fd)
        for part in parts[:-1]:
            fd = os.open(part, directory_flags, dir_fd=fd)
            stack.callback(os.close, fd)
        file_fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(file_fd, "rb") as file:
            info = os.fstat(file.fileno())
            if stat.S_ISREG(info.st_mode):
                data = file.read(limit + 1) if info.st_size <= limit else None
                result = (
                    {"data": base64.b64encode(data).decode()}
                    if (data is not None and len(data) <= limit)
                    else {"too_large": True}
                )
except OSError as error:
    if error.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.EACCES):
        raise
print(json.dumps(result))
''',
        timeout,
        interpreter.WORKSPACE,
        relative_path,
    )
    if result is None:
        return None
    if result.get("too_large"):
        raise WorkspaceBrowseLimit("Workspace file preview and download support files up to 1 MiB")
    return base64.b64decode(result["data"], validate=True)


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
    manifest = f"/tmp/fleet-manifest-{uuid4().hex}.json"
    try:
        async with asyncio.timeout(60):
            await sandbox.fs.write_bytes(manifest, json.dumps(known).encode(), atomic=True)
            result = await _workspace_query(
                sandbox,
                _SCAN_ARTIFACTS,
                60,
                interpreter.ARTIFACTS,
                manifest,
                str(max_entries),
                str(max_bytes),
            )
    except (Exception, asyncio.CancelledError):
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


_SCAN_ARTIFACTS = r'''
"""Print the regular files that differ from a manifest, or the name of the limit the scan hit.

Arguments: the artifact folder, the manifest file, and the entry and byte limits.
"""

import hashlib
import json
import os
import stat
import sys

root, manifest, entry_limit, byte_limit = sys.argv[1:]
with open(manifest, encoding="utf-8") as file:
    known = json.load(file)
os.unlink(manifest)
entries_left, bytes_left = int(entry_limit), int(byte_limit)
dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
files = []


class ScanLimit(Exception):
    pass


def hash_file(name, dir_fd):
    global bytes_left
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    with os.fdopen(fd, "rb") as data:
        info = os.fstat(data.fileno())
        if not stat.S_ISREG(info.st_mode):
            return None
        if info.st_size > bytes_left:
            raise ScanLimit("bytes")
        digest = hashlib.sha256()
        size = 0
        # Probe one byte past the remaining allowance to distinguish EOF from a growing file.
        while chunk := data.read(min(1024 * 1024, bytes_left + 1)):
            if len(chunk) > bytes_left:
                raise ScanLimit("bytes")
            bytes_left -= len(chunk)
            size += len(chunk)
            digest.update(chunk)
        return digest.hexdigest(), size


def walk(path, dir_fd, depth):
    global entries_left
    with os.scandir(dir_fd) as entries:
        for entry in entries:
            if entries_left == 0:
                raise ScanLimit("entries")
            entries_left -= 1
            mode = entry.stat(follow_symlinks=False).st_mode
            child = os.path.join(path, entry.name)
            if stat.S_ISDIR(mode):
                if depth == 64:
                    raise ScanLimit("depth")
                child_fd = os.open(entry.name, dir_flags, dir_fd=dir_fd)
                try:
                    walk(child, child_fd, depth + 1)
                finally:
                    os.close(child_fd)
            elif stat.S_ISREG(mode):
                info = hash_file(entry.name, dir_fd)
                if info is not None and known.get(child) != list(info):
                    digest, size = info
                    files.append({"path": child, "sha256": digest, "size_bytes": size})


try:
    if os.path.isdir(root) and not os.path.islink(root):
        root_fd = os.open(root, dir_flags)
        try:
            walk(root, root_fd, 0)
        finally:
            os.close(root_fd)
except ScanLimit as error:
    print(json.dumps(str(error)))
else:
    print(json.dumps(sorted(files, key=lambda item: item["path"])))
'''


_PROBE_SKILLS = r'''
"""Print the folder of each Skill whose support files are already in the sandbox.

Arguments: the image's Skill folder, the staging folder, and JSON that maps each Skill name to its
digest and the SHA-256 of every support file.
"""

import hashlib
import json
import os
import stat
import sys
from contextlib import contextmanager
from pathlib import Path

WRITABLE = 0o222


def check(info, is_type, locked):
    """Refuse links, special files and, in a locked tree, anything writable."""
    if not is_type(info.st_mode) or (locked and info.st_mode & WRITABLE):
        raise PermissionError("Untrusted Skill entry")


@contextmanager
def open_regular(path, locked):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        check(os.fstat(fd), stat.S_ISREG, locked)
        yield handle


def support_files(folder, locked):
    check(folder.lstat(), stat.S_ISDIR, locked)
    for dirpath, dirnames, filenames in os.walk(folder, followlinks=False):
        dirnames[:] = sorted(set(dirnames) - {"__pycache__"})
        for name in dirnames:
            check(Path(dirpath, name).lstat(), stat.S_ISDIR, locked)
        for name in sorted(filenames):
            if not name.endswith((".pyc", ".pyo")):
                yield Path(dirpath, name)


def matches(skill_dir, files, locked=False):
    """Whether a Skill folder holds exactly these support files."""
    found = {}
    try:
        check(skill_dir.lstat(), stat.S_ISDIR, locked)
        for folder in ("references", "scripts"):
            if not os.path.lexists(skill_dir / folder):
                continue
            for path in support_files(skill_dir / folder, locked):
                with open_regular(path, locked) as handle:
                    digest = hashlib.file_digest(handle, "sha256").hexdigest()
                found[path.relative_to(skill_dir).as_posix()] = digest
    except OSError:
        return False
    return found == files


def staged_digest(skill_dir):
    try:
        with open_regular(skill_dir / ".fleet_digest", locked=True) as handle:
            data = handle.read(257)
        return data.decode().strip() if len(data) <= 256 else None
    except (OSError, UnicodeDecodeError):
        return None


image_root, staged_root = (root.rstrip("/") for root in sys.argv[1:3])
try:
    staged_root_ok = stat.S_ISDIR(os.lstat(staged_root).st_mode)
except OSError:
    staged_root_ok = False

resolved = {}
for name, skill in json.loads(sys.argv[3]).items():
    staged = Path(staged_root, name)
    if matches(Path(image_root, name), skill["files"]):
        resolved[name] = f"{image_root}/{name}"
    elif (
        staged_root_ok
        and staged_digest(staged) == skill["digest"]
        and matches(staged, skill["files"], locked=True)
    ):
        resolved[name] = f"{staged_root}/{name}"

print(json.dumps(resolved, separators=(",", ":")))
'''


_PREPARE_STAGED_SKILL = r'''
"""Replace one staged Skill with empty folders. Arguments: staging root, name, JSON folders."""

import json
import os
import shutil
import stat
import sys
from pathlib import Path

root = Path(sys.argv[1])
target = root / sys.argv[2]
subdirs = json.loads(sys.argv[3])

if root.is_symlink() or (root.exists() and not root.is_dir()):
    root.unlink()
root.mkdir(parents=True, exist_ok=True)

if target.is_symlink() or target.is_file():
    target.unlink()
elif target.exists():
    for dirpath, dirnames, filenames in os.walk(target, followlinks=False):
        os.chmod(dirpath, stat.S_IRWXU)
        for entry in (*dirnames, *filenames):
            path = Path(dirpath) / entry
            if not path.is_symlink():
                os.chmod(path, stat.S_IRWXU)
    shutil.rmtree(target)

target.mkdir(parents=True, exist_ok=True)
for rel_dir in subdirs:
    (target / rel_dir).mkdir(parents=True, exist_ok=True)
'''
