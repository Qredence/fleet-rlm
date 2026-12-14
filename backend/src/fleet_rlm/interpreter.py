"""Daytona workspace and the synchronous DSPy interpreter boundary."""

import asyncio
import base64
import codecs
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
from typing import Any, cast
from uuid import uuid4

from daytona import AsyncDaytona, DaytonaConfig
from daytona.v2 import AsyncSandbox
from daytona.v2.errors import (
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
)
from daytona.v2.errors import ConnectionError as DaytonaConnectionError
from daytona.v2.errors import FileNotFoundError as DaytonaFileNotFoundError
from daytona.v2.errors import (
    TransferCancelledError as TransferCancelledError,
)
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


def safe_workspace_component(name: str) -> bool:
    return (
        bool(name)
        and name == name.strip()
        and name not in {".", ".."}
        and not any(char in name for char in "/\\")
        and "\x00" not in name
        and name.isprintable()
        and len(name.encode("utf-8")) <= 255
    )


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


class _Cell:
    """Count active Python time separately from the wall deadline during host calls."""

    def __init__(self, timeout, tools):
        self.tools = tools
        self.seen: set[str] = set()
        self.done: asyncio.Future[dict] = asyncio.get_running_loop().create_future()
        self.tasks: set[asyncio.Task[None]] = set()
        self.remaining = timeout
        self.started: float | None = None
        self.changed = asyncio.Event()
        self.timed_out = False

    def schedule(self, frame: dict, group: asyncio.TaskGroup, reply):
        request_id = frame.get("id")
        if (
            frame.get("kind") != "call"
            or not isinstance(request_id, str)
            or not re.fullmatch(r"[a-f0-9]{32}", request_id)
            or not isinstance(frame.get("name"), str)
            or frame["name"] not in self.tools
            or not isinstance(frame.get("args"), list)
            or not isinstance(frame.get("kwargs"), dict)
            or self.done.done()
        ):
            raise CodeInterpreterError("Invalid interpreter tool request")
        if request_id in self.seen:
            return
        if len(self.tasks) >= 32 or len(self.seen) >= 1024:
            raise CodeInterpreterError("Interpreter tool request limit exceeded")
        self.seen.add(request_id)
        task = group.create_task(reply(frame))
        self.pause()
        self.tasks.add(task)
        task.add_done_callback(self.finished)

    def finished(self, task):
        self.tasks.discard(task)
        if not self.tasks:
            self.resume()

    def pause(self):
        if self.started is not None:
            self.remaining -= asyncio.get_running_loop().time() - self.started
            self.started = None
            self.changed.set()

    def resume(self):
        self.started = asyncio.get_running_loop().time()
        self.changed.set()

    async def watch(self, target: asyncio.Task, deadline: float):
        while not target.done():
            self.changed.clear()
            now = asyncio.get_running_loop().time()
            end = deadline if self.started is None else min(deadline, self.started + self.remaining)
            if now >= end:
                self.timed_out = True
                target.cancel()
                return
            with suppress(TimeoutError):
                await asyncio.wait_for(self.changed.wait(), end - now)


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

    async def _tool_reply(self, tools, token, request):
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
                await self._on_tool(name, args, kwargs, invoke) if self._on_tool else await invoke()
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
        return frame

    async def _execute(
        self, code: str, variables: dict, on_stdout: StdoutObserver | None
    ) -> str | FinalOutput:
        handle = self._handle
        if handle is None:
            raise CodeInterpreterError("Daytona worker is unavailable")
        token = uuid4().hex
        cell = _Cell(self._timeout, self.tools.copy())
        active = True
        loop = asyncio.get_running_loop()
        done = cell.done

        wall_timeout = max(self._timeout * 4, 600)

        async def reply(request: dict) -> None:
            frame = await self._tool_reply(cell.tools, token, request)
            if active and not self._closed:
                await self._send(handle, frame)

        def receive(frame: dict) -> None:
            if not active or self._closed:
                return
            if frame.get("kind") == "done" and not done.done():
                done.set_result(frame)
                return
            cell.schedule(frame, group, reply)

        output = _Output(token, self._limit, receive)
        message = {
            "kind": "execute",
            "token": token,
            "code": code,
            "variables": variables,
            "fields": [field["name"] for field in self.output_fields],
            "tools": list(cell.tools),
            "rpc_timeout": wall_timeout,
            "limit": self._limit,
            "frame_limit": _MAX_FRAME,
        }
        try:
            async with asyncio.TaskGroup() as group:
                await self._send(handle, message)
                cell.resume()
                background = (
                    [group.create_task(output.publish_stdout(on_stdout, done))]
                    if on_stdout is not None
                    else []
                )
                task = group.create_task(self._read_cell(handle, output, done))
                if self._timeout:
                    background.append(
                        group.create_task(cell.watch(task, loop.time() + wall_timeout))
                    )
                try:
                    await task
                except asyncio.CancelledError:
                    if not cell.timed_out:
                        raise
                finally:
                    active = False
                    for pending in (*cell.tasks, *background):
                        pending.cancel()
        except Exception as error:
            self._closed = True
            await self._reset()
            raise CodeInterpreterError("Daytona execution transport failed or timed out") from error

        if cell.timed_out:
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


def make_interpreter_factory(
    sandbox: AsyncSandbox,
    settings: Settings,
    loop: asyncio.AbstractEventLoop,
    *,
    turn_deadline: float | None = None,
    observe_startup: Callable[[], AbstractContextManager[None]] = nullcontext,
    dispatch: DispatchRequest | None = None,
) -> Callable[..., DaytonaCodeInterpreter]:
    worker_arguments = (dispatch.bootstrap(),) if dispatch else ()

    class Factory:
        execution_instructions = (
            DISPATCH_INSTRUCTIONS if dispatch else DaytonaCodeInterpreter.execution_instructions
        )

        def __call__(
            self,
            *,
            on_execution: ExecutionObserver | None = None,
            on_tool: ToolObserver | None = None,
        ):
            return DaytonaCodeInterpreter(
                sandbox,
                loop,
                timeout=settings.daytona_exec_timeout_seconds,
                max_output_chars=settings.rlm_max_output_chars,
                turn_deadline=turn_deadline,
                observe_startup=observe_startup,
                worker_arguments=worker_arguments,
                on_execution=on_execution,
                on_tool=on_tool,
            )

    return Factory()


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
    if not all(safe_workspace_component(part) for part in parts):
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
