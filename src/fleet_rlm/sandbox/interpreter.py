"""Daytona v2 code interpreter: guest worker, cells and host tool transport."""

import asyncio
import base64
import codecs
import importlib
import inspect
import json
import logging
import re
import sys
from collections.abc import (
    AsyncGenerator,
    Awaitable,
    Callable,
    Coroutine,
    Iterable,
    Mapping,
    Sequence,
)
from contextlib import (
    AbstractContextManager,
    aclosing,
    nullcontext,
    suppress,
)
from contextvars import Context, copy_context
from functools import partial
from typing import Any, NoReturn, Protocol, cast
from uuid import uuid4

import dspy
from daytona.v2 import (
    AsyncProcessHandle,
    AsyncSandbox,
    ClientTimeoutError,
    DaytonaError,
    NotFoundError,
    PayloadTooLargeError,
    RequestTimeoutError,
    StreamLogEvent,
)
from daytona.v2 import ConnectionError as DaytonaConnectionError
from dspy import CodeExecutionError, CodeInterpreterError, FinalOutput

from fleet_rlm.config import DAYTONA_EXECUTION_INSTRUCTIONS, Settings
from fleet_rlm.llm.factory import is_timeout_error, iter_error_chain
from fleet_rlm.resources import guest_script
from fleet_rlm.sandbox.daytona import WORKSPACE, SandboxCleanupError, sandbox_cleanup_failed
from fleet_rlm.tracing import active_span, bounded_capture, record
from fleet_rlm.tracing import payload as trace_payload
from fleet_rlm.tracing import span as workspace_span

_LOG = logging.getLogger(__name__)
_MAX_FRAME = 4 * 1024 * 1024
_MAX_REQUEST_FRAME = 4 * 1024 * 1024
_DAYTONA_TIMEOUT_ERRORS = (ClientTimeoutError, RequestTimeoutError)


def _with_timeout_cause(error: Exception, message: str) -> Exception:
    chain = tuple(iter_error_chain(error))
    if not any(isinstance(item, TimeoutError) for item in chain) and any(
        isinstance(item, _DAYTONA_TIMEOUT_ERRORS) for item in chain
    ):
        timeout = TimeoutError(message)
        timeout.__cause__ = error
        return timeout
    return error


def _raise_stream_error(error: Exception) -> NoReturn:
    if isinstance(error, ClientTimeoutError):
        raise TimeoutError("Daytona log stream timed out") from error
    raise error


StdoutObserver = Callable[[str], Awaitable[None]]


class Execution(Protocol):
    async def __call__(
        self, on_stdout: StdoutObserver | None = None, *, setup: bool = False
    ) -> str | FinalOutput:
        raise NotImplementedError


ExecutionObserver = Callable[[str, Mapping[str, Any], Execution], Awaitable[str | FinalOutput]]


def ensure_media_types() -> None:
    """Ensure DSPy's public media types are loaded in sys.modules for sandbox deserialization."""
    for cls in (dspy.Image, dspy.File, dspy.Audio):
        if cls.__module__ not in sys.modules:
            importlib.import_module(cls.__module__)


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


def _raise_guest_error(err: Any) -> NoReturn:
    if not isinstance(err, Mapping):
        raise CodeExecutionError(str(err))
    name = err.get("name")
    detail = err.get("traceback") or f"{name or 'Error'}: {err.get('message', '')}"
    if name in {"SyntaxError", "IndentationError", "TabError"}:
        raise SyntaxError(detail)
    raise CodeExecutionError(detail)


def _proxy_tool_name(name: str, args: Sequence[Any], kwargs: Mapping[str, Any]) -> str | None:
    if not name.startswith("__"):
        return None
    candidate = kwargs["tool"] if "tool" in kwargs else (args[0] if args else None)
    return candidate if isinstance(candidate, str) else None


def _display_tool_name(name: str, args: Sequence[Any], kwargs: Mapping[str, Any]) -> str:
    target = _proxy_tool_name(name, args, kwargs)
    return target if target is not None else name


def _check_blocked_tool(
    blocked_tools: frozenset[str],
    name: str,
    args: Sequence[Any],
    kwargs: Mapping[str, Any],
    tool_name: str,
) -> None:
    if not blocked_tools:
        return
    if name in blocked_tools or tool_name in blocked_tools:
        raise CodeExecutionError(f"Tool {tool_name!r} is only available in the root workspace")
    if name == "__dspy_tool_call__" and _proxy_tool_name(name, args, kwargs) is None:
        raise CodeExecutionError("Tool '__dspy_tool_call__' requires a valid tool name")


def _format_tool_error(tool_name: str, error: Exception) -> str:
    text = str(error)
    if isinstance(error, CodeExecutionError) and text:
        return text[:512]
    if isinstance(error, RuntimeError) and text.startswith("LLM call limit exceeded"):
        return text[:512]
    return f"Host tool {tool_name!r} failed ({type(error).__name__})"


def _sanitize_tool_result(name: str, value: Any) -> Any:
    if name == "llm_query_batched" and isinstance(value, list):
        return [
            "[ERROR] Model query failed"
            if isinstance(item, str) and item.startswith("[ERROR] ")
            else item
            for item in value
        ]
    return value


class _Cell:
    """Count active Python time separately from the wall deadline during host calls."""

    def __init__(self, timeout, tools):
        self.token = uuid4().hex
        self.tools = tools
        self.active = True
        self.wall_timeout = max(timeout * 4, 600)
        self.seen: set[str] = set()
        self.done: asyncio.Future[dict] = asyncio.get_running_loop().create_future()
        self.tasks: set[asyncio.Task[None]] = set()
        self.remaining = timeout
        self.started: float | None = None
        self.changed = asyncio.Event()
        self.timed_out = False

    def receive(self, frame: dict, group: asyncio.TaskGroup, reply):
        if frame.get("kind") == "done" and not self.done.done():
            self.done.set_result(frame)
            return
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


def _accepts_positional(function: Callable[..., Any]) -> bool:
    try:
        params = inspect.signature(function, follow_wrapped=False).parameters.values()
    except TypeError, ValueError:
        return True
    return any(
        param.kind
        in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.VAR_POSITIONAL,
        )
        for param in params
    )


def _bind_tool_arguments(
    function: Callable[..., Any], args: list[Any], kwargs: dict[str, Any]
) -> tuple[list[Any], dict[str, Any]]:
    if args and not _accepts_positional(function):
        bound = inspect.signature(function).bind(*args, **kwargs)
        return [], dict(bound.arguments)
    return args, kwargs


def _non_log_event_error(event: StreamLogEvent) -> CodeInterpreterError:
    if event.type == "warning":
        return CodeInterpreterError("Daytona log history was truncated before the cell completed")
    if event.type == "state":
        return CodeInterpreterError(
            f"Daytona worker changed state ({event.result.reason}, "
            f"exit_code={event.result.exit_code}) before completing"
        )
    if event.type == "eof":
        return CodeInterpreterError("Daytona worker exited before completing the cell")
    return CodeInterpreterError(f"Unexpected Daytona stream event: {event.type}")


class DaytonaCodeInterpreter:
    """One isolated Daytona v2 worker process, driven by a DSPy worker thread."""

    execution_instructions = DAYTONA_EXECUTION_INSTRUCTIONS

    def __init__(
        self,
        sandbox: AsyncSandbox,
        loop: asyncio.AbstractEventLoop,
        *,
        timeout: int,
        max_output_chars: int,
        turn_deadline: float | None = None,
        on_execution: ExecutionObserver | None = None,
        on_timeout: Callable[[], Awaitable[None]] | None = None,
        on_close: Callable[[], None] | None = None,
        observe_startup: Callable[[], AbstractContextManager[None]] = nullcontext,
        blocked_tools: Iterable[str] = (),
    ):
        ensure_media_types()
        self.tools: dict[str, Callable] = {}
        self.output_fields: list[dict] = []
        self._sandbox = sandbox
        self._loop = loop
        self._timeout = timeout
        self._turn_deadline = turn_deadline
        self._limit = max(0, max_output_chars)
        self._on_execution = on_execution
        self._on_timeout = on_timeout
        self._on_close = on_close
        self._observe_startup = observe_startup
        self._blocked_tools = frozenset(blocked_tools)
        self._tag: str | None = None
        self._cursor: str | None = None
        self._handle: AsyncProcessHandle | None = None
        self._worker_context: Context | None = None
        self._stdin_lock = asyncio.Lock()
        self._operation: asyncio.Task | None = None
        self._closing = asyncio.Lock()
        self._closed = False
        self._setup_cells: list[tuple[str, dict[str, Any]]] = []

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

    async def _replay_setup_cells(self) -> None:
        for setup_code, setup_variables in self._setup_cells:
            await self._execute(setup_code, setup_variables, None)

    async def _execute_traced(
        self, code: str, variables: dict[str, Any], on_stdout: StdoutObserver | None
    ) -> str | FinalOutput:
        with workspace_span(
            "daytona.python.execute",
            span_type="TOOL",
            attributes={
                "daytona.sandbox_id": self._sandbox.id,
                "daytona.worker_id": self._handle.id if self._handle else "",
            },
        ) as span:
            if span is None:
                return await self._execute(code, variables, on_stdout)
            record(span.set_inputs, trace_payload({"code": code}, bounded=bounded_capture()))
            try:
                output = await self._execute(code, variables, on_stdout)
            except asyncio.CancelledError:
                record(span.set_status, "ERROR")
                record(span.set_attribute, "daytona.execution.status", "cancelled")
                raise
            record(
                span.set_outputs,
                trace_payload(
                    {"submission": output.output}
                    if isinstance(output, FinalOutput)
                    else {"stdout": output},
                    bounded=bounded_capture(),
                ),
            )
            return output

    def execute(self, code: str, variables: dict[str, Any] | None = None) -> str | FinalOutput:
        async def run() -> str | FinalOutput:
            await self._start()
            values = variables or {}

            async def cell(
                on_stdout: StdoutObserver | None = None, *, setup: bool = False
            ) -> str | FinalOutput:
                output = await self._execute_traced(code, values, on_stdout)
                if setup:
                    self._setup_cells.append((code, dict(values)))
                return output

            if self._on_execution is not None:
                return await self._on_execution(code, values, cell)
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
                    # -P: the worker adds /workspace to the import path once it has its own modules.
                    argv=["python", "-P", "-u", "-c", guest_script("worker")],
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
            await self._replay_setup_cells()
        except (Exception, asyncio.CancelledError) as error:
            self._closed = True
            if isinstance(error, asyncio.CancelledError):
                await self._reset()
                raise
            cause = _with_timeout_cause(error, "Daytona worker startup timed out")
            await self._reset_after_error(cause, "Daytona worker startup")
            raise CodeInterpreterError("Daytona worker startup failed") from cause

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
            try:
                await self._reset()
            finally:
                if self._on_close is not None:
                    self._on_close()
            if cleanup_error is not None:
                raise SandboxCleanupError("A child worker could not be stopped") from cleanup_error

    async def _reset_after_error(self, cause: Exception, stage: str) -> None:
        try:
            await self._reset()
        except Exception as reset_error:
            if is_timeout_error(cause):
                raise ExceptionGroup(
                    f"{stage} timed out and cleanup failed", [cause, reset_error]
                ) from None
            raise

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
                            raise _non_log_event_error(event)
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
            except (ConnectionError, DaytonaConnectionError, ClientTimeoutError) as error:
                if attempt == 2:
                    _raise_stream_error(error)
        raise AssertionError("Unreachable Daytona stream retry state")

    async def _tool_reply(self, tools, token, request):
        name, args, kwargs = request["name"], request["args"], request["kwargs"]
        frame = {"kind": "reply", "token": token, "id": request["id"]}
        tool_name = _display_tool_name(name, args, kwargs)
        try:
            _check_blocked_tool(self._blocked_tools, name, args, kwargs, tool_name)
            function = tools[name]
            call_args, call_kwargs = _bind_tool_arguments(function, args, kwargs)
            if inspect.iscoroutinefunction(function):
                value = await function(*call_args, **call_kwargs)
            else:
                value = await asyncio.to_thread(function, *call_args, **call_kwargs)
                if inspect.isawaitable(value):
                    value = await value
            value = _sanitize_tool_result(name, value)
            frame["value"] = value
            encoded = json.dumps(
                frame, allow_nan=False, ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")
            if len(encoded) + 1 > _MAX_REQUEST_FRAME:
                raise ValueError("Host tool response exceeds the size limit")
        except Exception as error:
            if sandbox_cleanup_failed(error):
                raise
            frame.pop("value", None)
            frame["error"] = _format_tool_error(tool_name, error)
        return frame

    async def _run_cell(
        self,
        handle: AsyncProcessHandle,
        cell: _Cell,
        message: dict,
        on_stdout: StdoutObserver | None,
    ) -> _Output:
        """Send one cell and serve its host calls until it ends or runs out of time."""

        async def reply(request: dict) -> None:
            frame = await self._tool_reply(cell.tools, cell.token, request)
            if cell.active and not self._closed:
                await self._send(handle, frame)

        def receive(frame: dict) -> None:
            if cell.active and not self._closed:
                cell.receive(frame, group, reply)

        output = _Output(cell.token, self._limit, receive)
        async with asyncio.TaskGroup() as group:
            await self._send(handle, message)
            cell.resume()
            background = []
            if on_stdout is not None:
                background.append(group.create_task(output.publish_stdout(on_stdout, cell.done)))
            task = group.create_task(self._read_cell(handle, output, cell.done))
            if self._timeout:
                deadline = asyncio.get_running_loop().time() + cell.wall_timeout
                background.append(group.create_task(cell.watch(task, deadline)))
            try:
                await task
            except asyncio.CancelledError:
                if not cell.timed_out:
                    raise
            finally:
                cell.active = False
                for pending in (*cell.tasks, *background):
                    pending.cancel()
        return output

    async def _handle_timeout(self) -> NoReturn:
        timeout_error: Exception | None = None
        try:
            if self._on_timeout is not None:
                await self._on_timeout()
        except Exception as error:
            timeout_error = error
        finally:
            try:
                await self._reset()
            except Exception as reset_error:
                if timeout_error is not None:
                    self._closed = True
                    raise ExceptionGroup(
                        "Daytona timeout cleanup failed", [timeout_error, reset_error]
                    ) from None
                raise
        if timeout_error is not None:
            self._closed = True
            raise timeout_error
        raise CodeExecutionError(
            f"Python execution timed out after {self._timeout}s; interpreter context was "
            "reset (in-memory variables cleared, /workspace files preserved)."
        )

    async def _execute(
        self, code: str, variables: dict, on_stdout: StdoutObserver | None
    ) -> str | FinalOutput:
        if self._handle is None:
            raise CodeInterpreterError("Daytona worker is unavailable")
        allowed_tools = {
            name: fn for name, fn in self.tools.items() if name not in self._blocked_tools
        }
        cell = _Cell(self._timeout, allowed_tools)
        message = {
            "kind": "execute",
            "token": cell.token,
            "code": code,
            "variables": variables,
            "fields": [field["name"] for field in self.output_fields],
            "tools": list(cell.tools),
            "rpc_timeout": cell.wall_timeout,
            "limit": self._limit,
            "frame_limit": _MAX_FRAME,
        }
        try:
            output = await self._run_cell(self._handle, cell, message, on_stdout)
        except* PayloadTooLargeError as group:
            await self._reset()
            raise CodeExecutionError(
                "Interpreter output exceeded the transport limit; interpreter context was "
                "reset (in-memory variables cleared, /workspace files preserved)."
            ) from group.exceptions[0]
        except* Exception as group:
            self._closed = True
            error = group.exceptions[0] if len(group.exceptions) == 1 else group
            cause = _with_timeout_cause(error, "Daytona execution timed out")
            await self._reset_after_error(cause, "Daytona execution")
            raise CodeInterpreterError("Daytona execution transport failed or timed out") from cause

        if cell.timed_out:
            await self._handle_timeout()
        result = cell.done.result()
        if "error" in result:
            _raise_guest_error(result["error"])
        if "submission" in result:
            return FinalOutput(result["submission"])
        return output.finish()


# CodeQL misreads a subscripted base, partial[...], and reports every factory call.
class _InterpreterFactory(partial):
    """A constructor that also carries the instructions DSPy reads from its factory."""

    execution_instructions = DaytonaCodeInterpreter.execution_instructions


def make_interpreter_factory(
    sandbox: AsyncSandbox,
    settings: Settings,
    loop: asyncio.AbstractEventLoop,
    *,
    turn_deadline: float | None = None,
    observe_startup: Callable[[], AbstractContextManager[None]] = nullcontext,
) -> Callable[..., DaytonaCodeInterpreter]:
    return _InterpreterFactory(
        DaytonaCodeInterpreter,
        sandbox,
        loop,
        timeout=settings.daytona_exec_timeout_seconds,
        max_output_chars=settings.rlm_max_output_chars,
        turn_deadline=turn_deadline,
        observe_startup=observe_startup,
    )
