"""Daytona workspace and the synchronous DSPy interpreter boundary."""

import asyncio
import base64
import codecs
import hashlib
import inspect
import json
import logging
import os
import re
from collections.abc import (
    AsyncGenerator,
    Awaitable,
    Callable,
    Coroutine,
    Mapping,
)
from contextlib import (
    AbstractContextManager,
    AsyncExitStack,
    aclosing,
    asynccontextmanager,
    nullcontext,
    suppress,
)
from contextvars import Context, copy_context
from dataclasses import dataclass
from functools import partial
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import Any, cast
from uuid import uuid4

from daytona import AsyncDaytona, DaytonaConfig
from daytona.v2 import AsyncSandbox
from daytona.v2.errors import (
    AtomicUploadUnsupportedError,
    BadRequestError,
    BucketCreateFailedError,
    ClientTimeoutError,
    DaytonaError,
    ForbiddenError,
    NameConflictError,
    NotFoundError,
    NotSupportedError,
    ReadOnlyUnsupportedError,
    SandboxCreateConnectionError,
    SandboxCreateRequestTimeoutError,
    SandboxNotRunningError,
    TransferCancelledError,
)
from daytona.v2.errors import ConnectionError as DaytonaConnectionError
from daytona.v2.errors import FileNotFoundError as DaytonaFileNotFoundError
from daytona.v2.process import AsyncProcessHandle
from daytona.v2.types import LifecyclePolicyOptions, NetworkPolicyInput, StreamLogEvent, VolumeMount
from dspy.primitives.code_interpreter import CodeExecutionError, CodeInterpreterError, FinalOutput
from dspy.primitives.sandbox_guest import INTERPRETER_TOOL
from mlflow.environment_variables import MLFLOW_USE_DEFAULT_TRACER_PROVIDER

from .config import Settings
from .dispatch import DISPATCH_INSTRUCTIONS, DispatchRequest
from .tracing import active_span, record
from .tracing import payload as trace_payload
from .tracing import span as workspace_span

WORKSPACE = "/workspace"
ARTIFACTS = f"{WORKSPACE}/artifacts"
_MAX_FRAME = 1024 * 1024
_MAX_REQUEST_FRAME = 4 * 1024 * 1024
_LOG = logging.getLogger(__name__)

StdoutObserver = Callable[[str], Awaitable[None]]
Execution = Callable[[StdoutObserver | None], Awaitable[str | FinalOutput]]
ExecutionObserver = Callable[[str, Execution], Awaitable[str | FinalOutput]]
ToolObserver = Callable[[str, list, dict, Callable[[], Awaitable[Any]]], Awaitable[Any]]


@asynccontextmanager
async def make_daytona_client(settings: Settings) -> AsyncGenerator[AsyncDaytona]:
    if "DAYTONA_V2_API_URL" in os.environ:
        raise ValueError("Unset DAYTONA_V2_API_URL for Daytona v2")
    shared_mlflow_provider = (
        settings.mlflow_tracking_uri and not MLFLOW_USE_DEFAULT_TRACER_PROVIDER.get()
    )
    sdk_otel = settings.daytona_otel_enabled
    if sdk_otel and shared_mlflow_provider and not settings.mlflow_full_trace_capture:
        _LOG.info("Using Fleet Daytona spans for bounded MLflow tracing")
        sdk_otel = False
    async with AsyncDaytona(
        DaytonaConfig(
            api_key=settings.daytona_api_key.get_secret_value(),
            request_timeout=30,
            otel_enabled=sdk_otel,
        )
    ) as daytona:
        yield daytona


class SandboxStartupError(RuntimeError):
    """The Session workspace could not be started."""


class SandboxCleanupError(CodeInterpreterError):
    """The sandbox must be retired because its turn resources could not be cleaned up."""


def sandbox_cleanup_failed(error: BaseException) -> bool:
    if isinstance(error, SandboxCleanupError):
        return True
    if isinstance(error, BaseExceptionGroup) and any(map(sandbox_cleanup_failed, error.exceptions)):
        return True
    return error.__cause__ is not None and sandbox_cleanup_failed(error.__cause__)


async def _provision_sandbox(
    daytona: AsyncDaytona, settings: Settings, *, spot: bool = False
) -> AsyncSandbox:
    name = f"fleet-{uuid4().hex}"
    sandbox = None
    try:
        async with asyncio.timeout(120):
            sandbox = await _create_sandbox(daytona, settings, name, spot=spot)
            await prepare_sandbox(sandbox)
            return sandbox
    except (Exception, asyncio.CancelledError) as error:
        # A timed-out create may have allocated a sandbox before the response arrived.
        try:
            async with asyncio.timeout(20):
                candidates = (sandbox,) if sandbox else ()
                if sandbox is None:
                    uncertain = isinstance(
                        error,
                        (
                            asyncio.CancelledError,
                            TimeoutError,
                            SandboxCreateConnectionError,
                            SandboxCreateRequestTimeoutError,
                        ),
                    )
                    delays = (0, 0.5, 1.5, 3) if uncertain else (0,)
                    for delay in delays:
                        await asyncio.sleep(delay)
                        candidates = await daytona.v2.find_by_name(
                            name, region=settings.daytona_region
                        )
                        if candidates:
                            break
                for candidate in candidates:
                    await delete_sandbox_by_id(daytona, candidate.id)
        except (DaytonaError, TimeoutError) as cleanup_error:
            _LOG.warning(
                "Could not clean up Daytona allocation %s (%s)", name, type(cleanup_error).__name__
            )
        if isinstance(error, (DaytonaError, TimeoutError)):
            raise SandboxStartupError("Daytona workspace startup failed") from error
        raise


async def _create_sandbox(
    daytona: AsyncDaytona, settings: Settings, name: str, *, spot: bool = False
) -> AsyncSandbox:
    return await daytona.v2.create(
        settings.daytona_image,
        name=name,
        region=settings.daytona_region,
        spot=spot,
        create_timeout_seconds=110,
        wait_seconds=0,
        lifecycle_policy={
            "idle_expiry_seconds": settings.daytona_idle_timeout_minutes * 60,
            "on_idle_timeout": "delete",
            "timeout_seconds": settings.daytona_max_lifetime_minutes * 60,
            "on_timeout": "delete",
        },
        network_policy={"block_all": True, "allow_domains": settings.daytona_network_allow_domains},
        labels={"fleet-runtime": "v2"},
    )


_STARTING_SANDBOX_STATES = frozenset({"queued", "creating", "starting"})


async def _prepare_toolbox(sandbox: AsyncSandbox) -> None:
    if sandbox.state != "started":
        await sandbox.wait(until="started", timeout=110)
    # A wait can finish before a detail read supplies current state and the toolbox URL.
    while True:
        await sandbox.refresh_data()
        if sandbox.state == "started":
            return
        if sandbox.state not in _STARTING_SANDBOX_STATES:
            raise SandboxStartupError("Daytona sandbox stopped before toolbox preparation")
        await asyncio.sleep(0.5)


async def prepare_sandbox(sandbox: AsyncSandbox) -> None:
    try:
        async with asyncio.timeout(120):
            await _prepare_toolbox(sandbox)
            result = await sandbox.process.run(
                argv=["mkdir", "-p", f"{WORKSPACE}/files", ARTIFACTS],
                timeout=10,
                execution_timeout=10,
            )
            if result.exit_code != 0:
                raise SandboxStartupError("Could not initialize the Daytona workspace")
    except (DaytonaError, TimeoutError) as error:
        raise SandboxStartupError("Daytona workspace startup failed") from error


_TERMINAL_SANDBOX_STATES = frozenset({"destroyed", "destroying", "error"})


async def allocate_session_sandbox(
    daytona: AsyncDaytona, settings: Settings, name: str, *, recovering: bool = False
) -> AsyncSandbox:
    """Resume a persisted allocation using the same name-derived idempotency key."""
    try:
        if recovering:
            matches = await daytona.v2.find_by_name(name, region=settings.daytona_region)
            if matches:
                # Name search can lag writes. Confirm state by ID before reusing or deleting.
                with suppress(NotFoundError):
                    sandbox = await daytona.v2.get(matches[0].id)
                    if sandbox.state not in _TERMINAL_SANDBOX_STATES:
                        return sandbox
                    # Deletion releases Daytona's name-derived key before recreating.
                    await delete_sandbox_by_id(daytona, sandbox.id)
        return await _create_sandbox(daytona, settings, name)
    except DaytonaError as error:
        raise SandboxStartupError("Daytona workspace allocation failed") from error


@asynccontextmanager
async def ephemeral_sandbox(
    daytona: AsyncDaytona, settings: Settings
) -> AsyncGenerator[AsyncSandbox]:
    sandbox = await _provision_sandbox(daytona, settings, spot=settings.daytona_optimize_spot)
    try:
        yield sandbox
    finally:
        await delete_sandbox_by_id(daytona, sandbox.id)


async def get_running_sandbox(daytona: AsyncDaytona, sandbox_id: str) -> AsyncSandbox | None:
    try:
        sandbox = await daytona.v2.get(sandbox_id)
    except NotFoundError:
        return None
    return sandbox if sandbox.state == "started" else None


async def reusable_session_sandbox(daytona: AsyncDaytona, sandbox_id: str) -> AsyncSandbox | None:
    try:
        sandbox = await daytona.v2.get(sandbox_id)
        if sandbox.state == "started":
            return sandbox
        if sandbox.state in _STARTING_SANDBOX_STATES:
            await prepare_sandbox(sandbox)
            return sandbox
        if sandbox.state not in _TERMINAL_SANDBOX_STATES:
            raise SandboxStartupError("Daytona workspace is in an unexpected state")
        await delete_sandbox_by_id(daytona, sandbox.id)
    except NotFoundError:
        return None  # Daytona confirmed the binding is gone.
    except DaytonaError as error:
        raise SandboxStartupError("Daytona workspace startup failed") from error
    return None


async def delete_sandbox_by_id(daytona: AsyncDaytona, sandbox_id: str) -> None:
    with suppress(NotFoundError):
        await daytona.v2.delete(sandbox_id, timeout=30)


async def delete_pending_sandbox(daytona: AsyncDaytona, settings: Settings, name: str) -> None:
    for sandbox in await daytona.v2.find_by_name(name, region=settings.daytona_region):
        await delete_sandbox_by_id(daytona, sandbox.id)


async def reset_managed_workspace(sandbox: AsyncSandbox, *, timeout: int) -> None:
    # Running workers are closed before the next root can reconcile this private disk.
    result = await sandbox.process.run(
        argv=[
            "python",
            "-c",
            f"root = {WORKSPACE!r}\n"
            + """from pathlib import Path
import shutil
for name in ('files', 'artifacts'):
    path = Path(root) / name
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path)
    path.mkdir(parents=True, exist_ok=True)
""",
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
    script = """from pathlib import Path
import hashlib, json, shutil, stat, sys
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
"""
    result = await sandbox.process.run(
        argv=["python", "-c", script, WORKSPACE, encoded],
        execution_timeout=timeout,
        timeout=timeout,
    )
    if result.exit_code != 0:
        raise SandboxStartupError("Could not reconcile the Daytona workspace")
    return set(json.loads(result.stdout))


def _safe_workspace_component(name: str) -> bool:
    return (
        bool(name)
        and name == name.strip()
        and name not in {".", ".."}
        and not any(char in name for char in "/\\")
        and "\x00" not in name
        and name.isprintable()
        and len(name.encode("utf-8")) <= 255
    )


def _is_valid_relative_path(path: str, *, root: str) -> bool:
    if not path or path.startswith("/") or "\\" in path:
        return False
    parts = path.split("/")
    return (
        len(parts) >= 2
        and parts[0] == root
        and all(_safe_workspace_component(part) for part in parts)
    )


def _normalize_input_path(raw_path: str) -> str:
    if not raw_path or raw_path.startswith("/") or "\\" in raw_path:
        raise ValueError(f"Invalid workspace input path: {raw_path!r}")
    parts = raw_path.split("/")
    if not all(_safe_workspace_component(part) for part in parts):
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
        sandbox, source, f"{WORKSPACE}/{relative_path}", sha256=sha256, size=size, timeout=timeout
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
        result = await sandbox.process.run(
            argv=[
                "python",
                "-c",
                """\
import hashlib
import sys

with open(sys.argv[1], 'rb') as file:
    digest = hashlib.file_digest(file, 'sha256').hexdigest()
    if (digest, file.tell()) != (sys.argv[2], int(sys.argv[3])):
        raise SystemExit(1)
""",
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
    source = f"{WORKSPACE}/{relative_path}"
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
        f"root = {WORKSPACE!r}\n"
        + """
import json
import os
import stat

entries = []
for directory, folders, names, fd in os.fwalk(root, follow_symlinks=False):
    folders[:] = sorted(name for name in folders if name != ".git"
                        and not (directory == root and name == "artifacts"))
    for name in sorted(names):
        if name == ".git":
            continue
        try:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if stat.S_ISREG(info.st_mode):
            entries.append({
                "path": os.path.relpath(os.path.join(directory, name), root),
                "size_bytes": info.st_size,
                "revision": str(info.st_mtime_ns),
            })
        if len(entries) > 5000:
            break
    if len(entries) > 5000:
        entries = None
        break
print(json.dumps(entries, separators=(",", ":")))
""",
        timeout,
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
        f"root = {WORKSPACE!r}\nparts = {relative_path.split('/')!r}\n"
        + """
import base64
from contextlib import ExitStack
import errno
import json
import os
import stat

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
                result = {"data": base64.b64encode(data).decode()} if (
                    data is not None and len(data) <= limit
                ) else {"too_large": True}
except OSError as error:
    if error.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.EACCES):
        raise
print(json.dumps(result))
""",
        timeout,
    )
    if result is None:
        return None
    if result.get("too_large"):
        raise WorkspaceBrowseLimit("Workspace file preview and download support files up to 1 MiB")
    return base64.b64decode(result["data"], validate=True)


_WORKER = r"""
import contextlib
import io
import json
import queue
import sys
import threading
import traceback
import uuid

stdin, stdout, stderr = sys.stdin, sys.stdout, sys.stderr
sys.stdin = io.StringIO("")
cells = queue.Queue()
pending = {}
pending_lock = threading.Lock()
output_lock = threading.Lock()
namespace = {"__name__": "__main__"}
if len(sys.argv) > 1:
    exec(compile(sys.argv[1], "<fleet-dispatch>", "exec"), namespace)


def read_requests():
    for line in stdin:
        request = json.loads(line)
        if request["kind"] == "execute":
            cells.put(request)
        else:
            with pending_lock:
                reply = pending.get((request["token"], request["id"]))
                if reply is not None:
                    reply.put_nowait(request)
    cells.put(None)


class Submitted(BaseException):
    pass


class BoundedWriter:
    def __init__(self, stream, limit):
        self.stream = stream
        self.remaining = limit

    def write(self, text):
        with output_lock:
            if self.remaining > 0:
                self.stream.write(text[:self.remaining])
                self.remaining -= len(text)
        return len(text)

    def __getattr__(self, name):
        return getattr(self.stream, name)


def run(request):
    token = request["token"]
    fields = request["fields"]
    limit = request["limit"]
    frame_limit = request["frame_limit"]
    active = True
    submitted = None

    def emit(data):
        payload = json.dumps(data, allow_nan=False, separators=(",", ":"))
        if len(payload) > frame_limit:
            raise ValueError("Interpreter message exceeds the size limit")
        with output_lock:
            stdout.write("\x1e" + token + " " + payload + "\n")
            stdout.flush()

    def tool(name):
        def call(*args, **kwargs):
            if not active:
                raise RuntimeError("Tool call belongs to a finished execution")
            request_id = uuid.uuid4().hex
            key = (token, request_id)
            reply = queue.Queue()
            with pending_lock:
                pending[key] = reply
            try:
                emit({"kind": "call", "id": request_id, "name": name,
                      "args": args, "kwargs": kwargs})
                try:
                    response = reply.get(timeout=request["rpc_timeout"])
                except queue.Empty:
                    raise TimeoutError("Host tool response timed out") from None
            finally:
                with pending_lock:
                    pending.pop(key, None)
            if "error" in response:
                raise RuntimeError(response["error"])
            return response["value"]
        return call

    def submit(*args, **kwargs):
        nonlocal submitted
        if len(args) > len(fields):
            raise TypeError("Too many positional SUBMIT arguments")
        values = dict(zip(fields, args))
        if values.keys() & kwargs.keys() or kwargs.keys() - set(fields):
            raise TypeError("Invalid SUBMIT arguments")
        values.update(kwargs)
        serialized = json.dumps(values, allow_nan=False)
        if len(serialized) > frame_limit // 2:
            raise ValueError("Interpreter submission exceeds the size limit")
        submitted = json.loads(serialized)
        raise Submitted()

    namespace.update(request["variables"])
    namespace.update({name: tool(name) for name in request["tools"]})
    namespace["SUBMIT"] = submit
    terminal = {"kind": "done"}
    try:
        with (
            contextlib.redirect_stdout(BoundedWriter(stdout, limit)),
            contextlib.redirect_stderr(BoundedWriter(stderr, limit)),
        ):
            exec(compile(request["code"], "<workspace>", "exec"), namespace)
    except Submitted:
        terminal["submission"] = submitted
    except BaseException as error:
        budget = max(256, min(limit, frame_limit // 16))
        terminal["error"] = {
            "name": type(error).__name__[:128],
            "message": str(error)[:budget],
            "traceback": traceback.format_exc()[-budget:],
        }
    finally:
        active = False
    emit(terminal)


threading.Thread(target=read_requests, daemon=True).start()
while (request := cells.get()) is not None:
    run(request)
"""


class _Output:
    """Collect bounded stdout and handle private records split across SDK chunks."""

    def __init__(self, token: str, limit: int, receive: Callable[[dict], None]):
        self.prefix = f"\x1e{token} "
        self.remaining = limit
        self.receive = receive
        self.parts: list[str] = []
        self.buffer = ""
        self.received = 0
        self._updated = asyncio.Event()

    def _append(self, value: str) -> None:
        if value and self.remaining:
            self.parts.append(value[: self.remaining])
            self.remaining -= min(len(value), self.remaining)
            self._updated.set()

    def feed(self, message: str) -> None:
        self.received += len(message)
        # The SDK also keeps its own copy. Bound traffic bypassing the guest writers.
        if self.received > 8 * _MAX_FRAME:
            raise CodeExecutionError("Interpreter output exceeded the transport limit")
        self.buffer += message
        while self.buffer:
            before, marker, record = self.buffer.partition("\x1e")
            self._append(before)
            self.buffer = marker + record
            if not marker:
                return
            if self.prefix.startswith(self.buffer):
                return
            if not self.buffer.startswith(self.prefix):
                self._append(marker)
                self.buffer = record
                continue
            payload, newline, rest = self.buffer[len(self.prefix) :].partition("\n")
            if len(payload) > _MAX_FRAME:
                raise CodeExecutionError("Interpreter message exceeds the size limit")
            if not newline:
                return
            self.receive(json.loads(payload))
            self.buffer = rest

    def finish(self) -> str:
        if self.buffer.startswith(self.prefix):
            raise CodeInterpreterError("Incomplete interpreter message")
        self._append(self.buffer)
        return "".join(self.parts)

    async def publish_stdout(self, observer: StdoutObserver, done: asyncio.Future[dict]) -> None:
        loop = asyncio.get_running_loop()
        published_chars = 0
        next_update = 0.0
        try:
            while not done.done():
                await self._updated.wait()
                if (delay := next_update - loop.time()) > 0:
                    await asyncio.sleep(delay)
                if done.done():
                    return
                self._updated.clear()
                stdout = "".join(self.parts)
                # A log frame can split a line. The final result includes any tail.
                end = stdout.rfind("\n") + 1
                if end > published_chars:
                    published_chars = end
                    next_update = loop.time() + 0.5
                    await observer(stdout[:end])
        except Exception as error:
            _LOG.warning("Could not publish Python stdout (%s)", type(error).__name__)


def _final_output(submission: dict[str, Any]) -> FinalOutput:
    answer = submission.get("answer")
    if isinstance(answer, str) and not answer.strip():
        raise CodeExecutionError("SUBMIT requires a nonempty answer. Submit the answer text.")
    return FinalOutput(submission)


class DaytonaCodeInterpreter:
    """One isolated Daytona context, driven by a DSPy worker thread."""

    execution_instructions = (
        "Execute Python in /workspace. Inputs are under /workspace/files. "
        "Place generated files under /workspace/artifacts. For high-precision arithmetic, "
        "prefer gmpy2 (MPFR) or mpmath when available. Package installation may be "
        "unavailable in the sandbox. Use spawn_agent for recursive RLM "
        "delegation through the host's depth limit. Keep each Python cell well within the "
        "execution timeout; once an answer is verified with a trusted library or two independent "
        "checks, call SUBMIT rather than re-implementing heavy algorithms from scratch."
    )

    def __init__(
        self,
        sandbox: AsyncSandbox,
        loop: asyncio.AbstractEventLoop,
        *,
        timeout: int,
        max_output_chars: int,
        turn_deadline: float | None = None,
        on_execution: ExecutionObserver | None = None,
        on_tool: ToolObserver | None = None,
        observe_startup: Callable[[], AbstractContextManager[None]] = nullcontext,
        worker_arguments: tuple[str, ...] = (),
    ):
        self.tools: dict[str, Callable] = {}
        self.output_fields: list[dict] = []
        self._sandbox = sandbox
        self._loop = loop
        self._timeout = timeout
        self._turn_deadline = turn_deadline
        self._limit = max(0, max_output_chars)
        self._on_execution = on_execution
        self._on_tool = on_tool
        self._observe_startup = observe_startup
        self._worker_arguments = worker_arguments
        self._tag: str | None = None
        self._cursor: str | None = None
        self._handle: AsyncProcessHandle | None = None
        self._worker_context: Context | None = None
        self._stdin_lock = asyncio.Lock()
        self._operation: asyncio.Task | None = None
        self._closing = asyncio.Lock()
        self._closed = False

    def _bridge[T](self, operation: Coroutine[Any, Any, T]) -> T:
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if running_loop is self._loop or not self._loop.is_running():
            operation.close()
            raise CodeInterpreterError("Drive Daytona from a worker of the running caller loop")
        return asyncio.run_coroutine_threadsafe(operation, self._loop).result()

    def start(self) -> None:
        self._bridge(self._perform(self._start))

    def execute(self, code: str, variables: dict[str, Any] | None = None) -> str | FinalOutput:
        async def run() -> str | FinalOutput:
            await self._start()

            async def cell(on_stdout: StdoutObserver | None = None) -> str | FinalOutput:
                with workspace_span(
                    "daytona.python.execute",
                    span_type="TOOL",
                    attributes={
                        "daytona.sandbox_id": self._sandbox.id,
                        "daytona.worker_id": self._handle.id if self._handle else "",
                    },
                ) as span:
                    if span is None:
                        return await self._execute(code, variables or {}, on_stdout)
                    record(span.set_inputs, trace_payload({"code": code}))
                    try:
                        output = await self._execute(code, variables or {}, on_stdout)
                    except asyncio.CancelledError:
                        record(span.set_status, "ERROR")
                        record(span.set_attribute, "daytona.execution.status", "cancelled")
                        raise
                    record(
                        span.set_outputs,
                        trace_payload(
                            {"submission": output.output}
                            if isinstance(output, FinalOutput)
                            else {"stdout": output}
                        ),
                    )
                    return output

            if self._on_execution is not None:
                return await self._on_execution(code, cell)
            return await cell()

        return self._bridge(self._perform(run))

    def shutdown(self) -> None:
        self._bridge(self.abort())

    async def _perform[T](self, operation: Callable[[], Awaitable[T]]) -> T:
        if self._closed or self._operation is not None:
            raise CodeInterpreterError("Interpreter is closed or already executing")
        self._operation = asyncio.current_task()
        try:
            return await operation()
        finally:
            self._operation = None

    async def _start(self) -> None:
        if self._handle is not None:
            return
        remaining = None
        if self._turn_deadline is not None:
            remaining = self._turn_deadline - self._loop.time()
            if remaining <= 0:
                raise TimeoutError("Turn timed out before Daytona worker startup")
        self._tag = f"fleet-python-{uuid4().hex}"
        self._cursor = None
        if active_span() is not None:
            self._worker_context = copy_context()
        try:
            with (
                self._observe_startup(),
                workspace_span(
                    "daytona.worker.start", attributes={"daytona.sandbox_id": self._sandbox.id}
                ) as span,
            ):
                self._handle = await self._sandbox.process.start(
                    argv=["python", "-u", "-c", _WORKER, *self._worker_arguments],
                    cwd=WORKSPACE,
                    stdin="open",
                    tag=self._tag,
                    execution_timeout=remaining,
                )
                if span is not None:
                    record(span.set_attribute, "daytona.worker_id", self._handle.id)
                    if remaining is not None:
                        record(
                            span.set_attribute,
                            "daytona.worker.execution_timeout_seconds",
                            remaining,
                        )
        except (Exception, asyncio.CancelledError) as error:
            self._closed = True
            await self._reset()
            if isinstance(error, asyncio.CancelledError):
                raise
            raise CodeInterpreterError("Daytona worker startup failed") from error

    async def abort(self) -> None:
        """Fence replies and wait for the worker and its descendants to stop."""
        context = self._worker_context
        cleanup = asyncio.create_task(self._abort(), context=context.copy() if context else None)
        cancelled = False
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                cancelled = True
        cleanup.result()
        if cancelled:
            raise asyncio.CancelledError

    async def _abort(self) -> None:
        async with self._closing:
            self._closed = True
            operation = self._operation
            cleanup_error = None
            if operation is not None:
                if self._handle is not None:
                    operation.cancel()
                try:
                    with suppress(asyncio.CancelledError):
                        await asyncio.shield(operation)
                except Exception as error:
                    if sandbox_cleanup_failed(error):
                        cleanup_error = error
            await self._reset()
            if cleanup_error is not None:
                raise SandboxCleanupError("A child worker could not be stopped") from cleanup_error

    async def _reset(self) -> None:
        if self._tag is None:
            return
        with workspace_span(
            "daytona.worker.stop", attributes={"daytona.sandbox_id": self._sandbox.id}
        ) as span:
            if span is not None and self._handle is not None:
                record(span.set_attribute, "daytona.worker_id", self._handle.id)
            try:
                with suppress(NotFoundError):
                    await self._sandbox.process.kill_all(tag=self._tag, timeout=10)
            except Exception as error:
                self._closed = True
                raise SandboxCleanupError("Daytona worker cleanup could not be verified") from error
            if self._handle is not None:
                with suppress(DaytonaError):
                    await self._handle.delete()
        self._handle = None
        self._tag = None
        self._cursor = None
        self._worker_context = None

    async def _send(self, handle: AsyncProcessHandle, frame: dict) -> None:
        message = (
            json.dumps(frame, allow_nan=False, ensure_ascii=False, separators=(",", ":")) + "\n"
        )
        if len(message.encode("utf-8")) > _MAX_REQUEST_FRAME:
            raise CodeInterpreterError("Interpreter request exceeds the size limit")
        # Serialize stdin writes. A request with unknown delivery must never be replayed.
        async with self._stdin_lock:
            if self._closed:
                raise CodeInterpreterError("Interpreter is closed")
            await handle.write_stdin(message)

    async def _read_cell(
        self, handle: AsyncProcessHandle, output: _Output, done: asyncio.Future[dict]
    ) -> dict:
        decode = codecs.getincrementaldecoder("utf-8")(errors="replace")
        stderr_bytes = 0
        for attempt in range(3):
            try:
                log_stream = cast(
                    AsyncGenerator[StreamLogEvent],
                    handle.stream_logs(cursor=self._cursor, encoding="base64"),
                )
                async with aclosing(log_stream) as logs:
                    async for event in logs:
                        if event.type != "log":
                            raise CodeInterpreterError(
                                "Daytona log history was truncated or the worker stopped"
                            )
                        if event.cursor == self._cursor:
                            continue
                        chunk = base64.b64decode(event.frame.data, validate=True)
                        if event.frame.channel == "stdout":
                            output.feed(decode.decode(chunk))
                        else:
                            stderr_bytes += len(chunk)
                            if stderr_bytes > 8 * _MAX_FRAME:
                                raise CodeInterpreterError(
                                    "Interpreter stderr exceeded the transport limit"
                                )
                        self._cursor = event.cursor
                        if done.done():
                            return done.result()
                raise ConnectionError("Daytona log stream ended before the cell completed")
            except (ConnectionError, DaytonaConnectionError, ClientTimeoutError):
                if attempt == 2:
                    raise
        raise AssertionError("Unreachable Daytona stream retry state")

    async def _execute(
        self, code: str, variables: dict, on_stdout: StdoutObserver | None
    ) -> str | FinalOutput:
        handle = self._handle
        if handle is None:
            raise CodeInterpreterError("Daytona worker is unavailable")
        token = uuid4().hex
        tools = self.tools.copy()
        tasks: set[asyncio.Task[None]] = set()
        seen: set[str] = set()
        active = True
        loop = asyncio.get_running_loop()
        done: asyncio.Future[dict] = loop.create_future()
        active_elapsed = 0.0
        active_started_at: float | None = loop.time()
        changed = asyncio.Event()
        timed_out = False

        async def reply(request: dict) -> None:
            name, args, kwargs = request["name"], request["args"], request["kwargs"]

            async def invoke() -> Any:
                if name == INTERPRETER_TOOL:
                    raise CodeExecutionError("Use spawn_agent for recursive workspace RLM calls")
                function = tools[name]
                if inspect.iscoroutinefunction(function):
                    return await function(*args, **kwargs)
                value = await asyncio.to_thread(function, *args, **kwargs)
                return await value if inspect.isawaitable(value) else value

            frame = {"kind": "reply", "token": token, "id": request["id"]}
            try:
                value = (
                    await self._on_tool(name, args, kwargs, invoke)
                    if self._on_tool
                    else await invoke()
                )
                if len(json.dumps(value, allow_nan=False)) > _MAX_FRAME:
                    raise ValueError("Host tool response exceeds the size limit")
                frame["value"] = value
            except Exception as error:
                if isinstance(error, CodeInterpreterError) and not isinstance(
                    error, CodeExecutionError
                ):
                    raise
                frame["error"] = (
                    str(error)[:512]
                    if isinstance(error, CodeExecutionError) and str(error)
                    else f"Host tool {name!r} failed ({type(error).__name__})"
                )
            if active and not self._closed:
                await self._send(handle, frame)

        def on_task_done(task: asyncio.Task[None]) -> None:
            nonlocal active_started_at
            tasks.discard(task)
            if not tasks and active_started_at is None:
                active_started_at = loop.time()
                changed.set()

        def receive(frame: dict) -> None:
            nonlocal active_elapsed, active_started_at
            if not active or self._closed:
                return
            if frame.get("kind") == "done" and not done.done():
                done.set_result(frame)
                return
            request_id = frame.get("id")
            if (
                frame.get("kind") != "call"
                or not isinstance(request_id, str)
                or not re.fullmatch(r"[a-f0-9]{32}", request_id)
                or not isinstance(frame.get("name"), str)
                or frame["name"] not in tools
                or not isinstance(frame.get("args"), list)
                or not isinstance(frame.get("kwargs"), dict)
                or done.done()
            ):
                raise CodeInterpreterError("Invalid interpreter tool request")
            if request_id in seen:
                return
            if len(tasks) >= 32 or len(seen) >= 1024:
                raise CodeInterpreterError("Interpreter tool request limit exceeded")
            seen.add(request_id)
            task = group.create_task(reply(frame))
            if active_started_at is not None:
                active_elapsed += loop.time() - active_started_at
                active_started_at = None
                changed.set()
            tasks.add(task)
            task.add_done_callback(on_task_done)

        wall_timeout = max(self._timeout * 4, 600)

        async def watch(target: asyncio.Task, deadline: float) -> None:
            nonlocal timed_out
            while not target.done():
                changed.clear()
                started = active_started_at
                now = loop.time()
                remaining = deadline - now
                if started is not None:
                    remaining = min(remaining, self._timeout - active_elapsed - (now - started))
                if remaining <= 0:
                    timed_out = True
                    target.cancel()
                    return
                with suppress(TimeoutError):
                    await asyncio.wait_for(changed.wait(), remaining)

        output = _Output(token, self._limit, receive)
        message = {
            "kind": "execute",
            "token": token,
            "code": code,
            "variables": variables,
            "fields": [field["name"] for field in self.output_fields],
            "tools": list(tools),
            "rpc_timeout": wall_timeout,
            "limit": self._limit,
            "frame_limit": _MAX_FRAME,
        }
        try:
            async with asyncio.TaskGroup() as group:
                await self._send(handle, message)
                started = active_started_at = loop.time()
                background = (
                    [group.create_task(output.publish_stdout(on_stdout, done))]
                    if on_stdout is not None
                    else []
                )
                task = group.create_task(self._read_cell(handle, output, done))
                if self._timeout:
                    background.append(group.create_task(watch(task, started + wall_timeout)))
                try:
                    await task
                except asyncio.CancelledError:
                    if not timed_out:
                        raise
                finally:
                    active = False
                    for pending in (*tasks, *background):
                        pending.cancel()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self._closed = True
            await self._reset()
            raise CodeInterpreterError("Daytona execution transport failed or timed out") from error

        if timed_out:
            await self._reset()
            raise CodeExecutionError(
                f"Python execution timed out after {self._timeout}s; interpreter context was "
                "reset (in-memory variables cleared, /workspace files preserved)."
            )
        result = task.result()
        if "error" in result:
            raise CodeExecutionError(json.dumps(result["error"]))
        if "submission" in result:
            return _final_output(result["submission"])
        return output.finish()


class _DaytonaInterpreterFactory:
    execution_instructions: str = DaytonaCodeInterpreter.execution_instructions

    def __init__(
        self,
        sandbox: AsyncSandbox,
        settings: Settings,
        loop: asyncio.AbstractEventLoop,
        *,
        turn_deadline: float | None,
        observe_startup: Callable[[], AbstractContextManager[None]],
        dispatch: DispatchRequest | None,
    ) -> None:
        self._sandbox = sandbox
        self._settings = settings
        self._loop = loop
        self._turn_deadline = turn_deadline
        self._observe_startup = observe_startup
        self._worker_arguments = (dispatch.bootstrap(),) if dispatch is not None else ()
        if dispatch is not None:
            self.execution_instructions = DISPATCH_INSTRUCTIONS

    def __call__(
        self,
        *,
        on_execution: ExecutionObserver | None = None,
        on_tool: ToolObserver | None = None,
    ) -> DaytonaCodeInterpreter:
        return DaytonaCodeInterpreter(
            self._sandbox,
            self._loop,
            timeout=self._settings.daytona_exec_timeout_seconds,
            max_output_chars=self._settings.rlm_max_output_chars,
            turn_deadline=self._turn_deadline,
            on_execution=on_execution,
            on_tool=on_tool,
            observe_startup=self._observe_startup,
            worker_arguments=self._worker_arguments,
        )


def make_interpreter_factory(
    sandbox: AsyncSandbox,
    settings: Settings,
    loop: asyncio.AbstractEventLoop,
    *,
    turn_deadline: float | None = None,
    observe_startup: Callable[[], AbstractContextManager[None]] = nullcontext,
    dispatch: DispatchRequest | None = None,
) -> Callable[..., DaytonaCodeInterpreter]:
    return _DaytonaInterpreterFactory(
        sandbox,
        settings,
        loop,
        turn_deadline=turn_deadline,
        observe_startup=observe_startup,
        dispatch=dispatch,
    )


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
    known = {str(PurePosixPath(WORKSPACE) / path): info for path, info in known_paths.items()}
    manifest = f"/tmp/fleet-manifest-{uuid4().hex}.json"
    try:
        async with asyncio.timeout(60):
            await sandbox.fs.write_bytes(manifest, json.dumps(known).encode(), atomic=True)
            result = await _workspace_query(
                sandbox, _SCAN_ARTIFACTS, 60, ARTIFACTS, manifest, str(max_entries), str(max_bytes)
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
        path = artifact["path"].removeprefix(f"{WORKSPACE}/")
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


_SCAN_ARTIFACTS = """\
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
"""


# ---------------------------------------------------------------------------
# Daytona Volume dataset storage helpers (Daytona SDK v2 isolated here)
# ---------------------------------------------------------------------------

DATASET_VOLUME_MOUNT = "/mnt/datasets"
_DATASET_MAX_BYTES = 12 * 1024 * 1024
_DISK_HELPER_IDLE_SECONDS = 120.0
_BUCKET_FALLBACK_ERRORS = (
    ForbiddenError,
    NotSupportedError,
    BucketCreateFailedError,
    BadRequestError,
)


class DatasetVolumeError(RuntimeError):
    """A Daytona dataset volume operation failed."""


class DatasetVolumeObjectMissing(DatasetVolumeError):
    """The requested dataset file was not found in the Daytona volume."""


@dataclass
class _DiskVolumeHelper:
    volume_id: str
    sandbox: AsyncSandbox
    client: AsyncDaytona
    exit_stack: AsyncExitStack | None
    idle_task: asyncio.Task[None] | None = None


_DATASET_VOLUME_CACHE: dict[str, tuple[str, str]] = {}
_DISK_HELPERS: dict[str, _DiskVolumeHelper] = {}
_VOLUME_LOOP_LOCKS: dict[int, asyncio.Lock] = {}


def _volume_lock() -> asyncio.Lock:
    loop_id = id(asyncio.get_running_loop())
    lock = _VOLUME_LOOP_LOCKS.get(loop_id)
    if lock is None:
        lock = asyncio.Lock()
        _VOLUME_LOOP_LOCKS[loop_id] = lock
    return lock


def _validate_dataset_rel_path(rel_path: str) -> str:
    cleaned = rel_path.strip()
    if not cleaned or cleaned.startswith("/") or "\\" in cleaned:
        raise ValueError(f"Invalid dataset volume path: {rel_path!r}")
    parts = cleaned.split("/")
    if not all(_safe_workspace_component(part) for part in parts):
        raise ValueError(f"Invalid dataset volume path: {rel_path!r}")
    return cleaned


@asynccontextmanager
async def _daytona_client_scope(
    settings: Settings, daytona: AsyncDaytona | None
) -> AsyncGenerator[AsyncDaytona]:
    if daytona is not None:
        yield daytona
        return
    async with make_daytona_client(settings) as client:
        yield client


async def ensure_dataset_volume(
    settings: Settings, *, daytona: AsyncDaytona | None = None
) -> tuple[str, str]:
    """Ensure the managed Daytona dataset volume exists and return (volume_id, volume_type).

    Prefers a managed ``bucket`` volume (immediate consistency, read-only mounts) and falls
    back cleanly to a ``disk`` volume when bucket volumes are unsupported or forbidden.
    """
    volume_name = settings.daytona_dataset_volume.strip()
    if not volume_name:
        raise DatasetVolumeError("FLEET_DAYTONA_DATASET_VOLUME must not be empty")
    if volume_name == "search":
        message = "Daytona reserves the volume name 'search'. Use the existing volume ID."
        _LOG.warning(message)
        raise DatasetVolumeError(message)
    if (cached := _DATASET_VOLUME_CACHE.get(volume_name)) is not None:
        return cached

    async with _volume_lock():
        if (cached := _DATASET_VOLUME_CACHE.get(volume_name)) is not None:
            return cached
        try:
            async with _daytona_client_scope(settings, daytona) as client:
                try:
                    volume = await client.v2.volumes.get(volume_name)
                except NotFoundError:
                    try:
                        try:
                            volume = await client.v2.volumes.create(name=volume_name, type="bucket")
                        except _BUCKET_FALLBACK_ERRORS:
                            _LOG.info(
                                "Daytona bucket volume %s unsupported or forbidden; "
                                "falling back to disk",
                                volume_name,
                            )
                            volume = await client.v2.volumes.create(name=volume_name, type="disk")
                    except NameConflictError:
                        volume = await client.v2.volumes.get(volume_name)
        except DaytonaError as error:
            raise DatasetVolumeError(
                f"Could not ensure Daytona dataset volume {volume_name!r}"
            ) from error

        volume_type = "bucket" if volume.type == "bucket" else "disk"
        resolved = (volume.id, volume_type)
        _DATASET_VOLUME_CACHE[volume_name] = resolved
        return resolved


async def _create_volume_helper_sandbox(
    daytona: AsyncDaytona,
    settings: Settings,
    *,
    volume_id: str,
    read_only: bool,
    idle_expiry_seconds: int,
) -> AsyncSandbox:
    mount = VolumeMount(
        volume_id=volume_id,
        mount_path=DATASET_VOLUME_MOUNT,
        read_only=True if read_only else None,
    )
    sandbox: AsyncSandbox | None = None
    try:
        async with asyncio.timeout(120):
            create = partial(
                daytona.v2.create,
                settings.daytona_image,
                name=f"fleet-vol-{uuid4().hex[:16]}",
                region=settings.daytona_region,
                create_timeout_seconds=110,
                wait_seconds=0,
                lifecycle_policy=LifecyclePolicyOptions(
                    idle_expiry_seconds=idle_expiry_seconds,
                    on_idle_timeout="delete",
                    timeout_seconds=max(idle_expiry_seconds * 4, 1800),
                    on_timeout="delete",
                ),
                network_policy=NetworkPolicyInput(block_all=True),
                labels={"fleet-runtime": "v2", "fleet-role": "dataset-volume-helper"},
            )
            try:
                sandbox = await create(volumes=[mount])
            except ReadOnlyUnsupportedError:
                if not read_only:
                    raise
                sandbox = await create(
                    volumes=[VolumeMount(volume_id=volume_id, mount_path=DATASET_VOLUME_MOUNT)]
                )
            await _prepare_toolbox(sandbox)
            return sandbox
    except (Exception, asyncio.CancelledError) as error:
        if sandbox is not None:
            with suppress(DaytonaError, TimeoutError):
                await delete_sandbox_by_id(daytona, sandbox.id)
        if isinstance(error, (DaytonaError, TimeoutError, SandboxStartupError)):
            raise DatasetVolumeError("Could not start Daytona dataset helper sandbox") from error
        raise


async def _retire_disk_helper(volume_id: str) -> None:
    target = _DISK_HELPERS.pop(volume_id, None)
    if target is None:
        return
    if target.idle_task is not None and target.idle_task is not asyncio.current_task():
        target.idle_task.cancel()
        with suppress(asyncio.CancelledError):
            await target.idle_task
    target.idle_task = None
    with suppress(Exception):
        await delete_sandbox_by_id(target.client, target.sandbox.id)
    if target.exit_stack is not None:
        with suppress(Exception):
            await target.exit_stack.aclose()


def _schedule_disk_helper_reap(helper: _DiskVolumeHelper) -> None:
    async def _reap_after_idle() -> None:
        await asyncio.sleep(_DISK_HELPER_IDLE_SECONDS)
        async with _volume_lock():
            if _DISK_HELPERS.get(helper.volume_id) is helper:
                await _retire_disk_helper(helper.volume_id)

    helper.idle_task = asyncio.create_task(_reap_after_idle())


async def _run_on_volume_helper[T](
    settings: Settings,
    *,
    volume_id: str,
    volume_type: str,
    read_only: bool,
    daytona: AsyncDaytona | None,
    operation: Callable[[AsyncSandbox], Awaitable[T]],
) -> T:
    if volume_type == "bucket":
        async with _daytona_client_scope(settings, daytona) as client:
            sandbox = await _create_volume_helper_sandbox(
                client,
                settings,
                volume_id=volume_id,
                read_only=read_only,
                idle_expiry_seconds=120,
            )
            try:
                return await operation(sandbox)
            finally:
                with suppress(DaytonaError, TimeoutError):
                    await delete_sandbox_by_id(client, sandbox.id)

    # Disk volumes support single attachment; reuse an idle-reaped helper sandbox under lock.
    async with _volume_lock():
        for attempt in range(2):
            helper = _DISK_HELPERS.get(volume_id)
            if helper is not None and helper.sandbox.state != "started":
                await _retire_disk_helper(volume_id)
                helper = None
            if helper is None:
                exit_stack: AsyncExitStack | None = None
                client = daytona
                if client is None:
                    exit_stack = AsyncExitStack()
                    client = await exit_stack.enter_async_context(make_daytona_client(settings))
                try:
                    sandbox = await _create_volume_helper_sandbox(
                        client,
                        settings,
                        volume_id=volume_id,
                        read_only=False,
                        idle_expiry_seconds=max(int(_DISK_HELPER_IDLE_SECONDS) + 60, 120),
                    )
                except BaseException:
                    if exit_stack is not None:
                        with suppress(Exception):
                            await exit_stack.aclose()
                    raise
                helper = _DiskVolumeHelper(
                    volume_id=volume_id,
                    sandbox=sandbox,
                    client=client,
                    exit_stack=exit_stack,
                )
                _DISK_HELPERS[volume_id] = helper
            try:
                if helper.idle_task is not None:
                    idle_task, helper.idle_task = helper.idle_task, None
                    idle_task.cancel()
                    await asyncio.gather(idle_task, return_exceptions=True)
                return await operation(helper.sandbox)
            except (NotFoundError, SandboxNotRunningError) as error:
                if isinstance(error, DaytonaFileNotFoundError):
                    raise
                await _retire_disk_helper(volume_id)
                if attempt == 1:
                    raise DatasetVolumeError(
                        "Daytona disk dataset helper sandbox stopped unexpectedly"
                    ) from error
            finally:
                if _DISK_HELPERS.get(volume_id) is helper:
                    _schedule_disk_helper_reap(helper)
    raise AssertionError("Unreachable disk helper retry state")


async def write_volume_dataset(
    settings: Settings,
    rel_path: str,
    content: bytes,
    *,
    daytona: AsyncDaytona | None = None,
) -> tuple[str, str]:
    """Write dataset bytes to the managed Daytona Volume and return (volume_name, rel_path)."""
    normalized = _validate_dataset_rel_path(rel_path)
    volume_id, volume_type = await ensure_dataset_volume(settings, daytona=daytona)
    remote_path = f"{DATASET_VOLUME_MOUNT}/{normalized}"
    parent_dir = str(PurePosixPath(remote_path).parent)
    payload = bytes(content)

    async def _write(sandbox: AsyncSandbox) -> None:
        if parent_dir != DATASET_VOLUME_MOUNT:
            with suppress(DaytonaError):
                await sandbox.fs.mkdir(parent_dir)
        # Bucket mounts do not support atomic rename. Each dataset gets a fresh key.
        if volume_type == "bucket":
            await sandbox.fs.write_bytes(remote_path, payload, atomic=False)
            return
        try:
            await sandbox.fs.write_bytes(remote_path, payload, atomic=True)
        except AtomicUploadUnsupportedError:
            await sandbox.fs.write_bytes(remote_path, payload, atomic=False)

    try:
        await _run_on_volume_helper(
            settings,
            volume_id=volume_id,
            volume_type=volume_type,
            read_only=False,
            daytona=daytona,
            operation=_write,
        )
    except DaytonaError as error:
        raise DatasetVolumeError(
            f"Could not write dataset {normalized!r} to Daytona volume"
        ) from error
    return settings.daytona_dataset_volume.strip(), normalized


async def read_volume_dataset(
    settings: Settings,
    rel_path: str,
    *,
    daytona: AsyncDaytona | None = None,
) -> bytes:
    """Read dataset bytes from the managed Daytona Volume."""
    normalized = _validate_dataset_rel_path(rel_path)
    volume_id, volume_type = await ensure_dataset_volume(settings, daytona=daytona)
    remote_path = f"{DATASET_VOLUME_MOUNT}/{normalized}"

    async def _read(sandbox: AsyncSandbox) -> bytes:
        try:
            return await sandbox.fs.read_bytes(remote_path, max_response_bytes=_DATASET_MAX_BYTES)
        except NotFoundError as error:
            raise DatasetVolumeObjectMissing(
                f"Dataset {normalized!r} was not found in Daytona volume"
            ) from error

    try:
        return await _run_on_volume_helper(
            settings,
            volume_id=volume_id,
            volume_type=volume_type,
            read_only=True,
            daytona=daytona,
            operation=_read,
        )
    except DaytonaError as error:
        raise DatasetVolumeError(
            f"Could not read dataset {normalized!r} from Daytona volume"
        ) from error


async def delete_volume_dataset(
    settings: Settings,
    rel_path: str,
    *,
    daytona: AsyncDaytona | None = None,
) -> None:
    """Delete a dataset file from the managed Daytona Volume (idempotent if already absent)."""
    normalized = _validate_dataset_rel_path(rel_path)
    volume_id, volume_type = await ensure_dataset_volume(settings, daytona=daytona)
    remote_path = f"{DATASET_VOLUME_MOUNT}/{normalized}"

    async def _delete(sandbox: AsyncSandbox) -> None:
        with suppress(NotFoundError):
            await sandbox.fs.remove(remote_path)

    try:
        await _run_on_volume_helper(
            settings,
            volume_id=volume_id,
            volume_type=volume_type,
            read_only=False,
            daytona=daytona,
            operation=_delete,
        )
    except DaytonaError as error:
        raise DatasetVolumeError(
            f"Could not delete dataset {normalized!r} from Daytona volume"
        ) from error


async def close_dataset_volume_helpers() -> None:
    """Tear down all cached Daytona dataset helper sandboxes and clear volume cache."""
    async with _volume_lock():
        volume_ids = list(_DISK_HELPERS)
        for volume_id in volume_ids:
            await _retire_disk_helper(volume_id)
        _DATASET_VOLUME_CACHE.clear()
    _VOLUME_LOOP_LOCKS.pop(id(asyncio.get_running_loop()), None)
