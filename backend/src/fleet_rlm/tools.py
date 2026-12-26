"""Tools for workspace turns."""

import functools
import inspect
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, replace
from time import monotonic
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import uuid4

import dspy
from dspy import CodeExecutionError

RUN_DEPTH: ContextVar[int] = ContextVar("fleet_rlm_run_depth", default=0)


@dataclass(frozen=True, slots=True)
class ChildRun:
    id: str
    parent_id: str
    kind: Literal["subagent", "llm_query"]
    prompt: str


@dataclass(frozen=True, slots=True)
class RunStartedEvent:
    kind: Literal["workspace", "llm_query"]


@dataclass(frozen=True, slots=True)
class PythonExecStartedEvent:
    execution_id: int
    code: str


@dataclass(frozen=True, slots=True)
class PythonExecProgressEvent:
    execution_id: int
    stdout: str


@dataclass(frozen=True, slots=True)
class PythonExecCompletedEvent:
    execution_id: int
    output: Any
    submission: bool = False


@dataclass(frozen=True, slots=True)
class PythonExecFailedEvent:
    execution_id: int
    error: str


@dataclass(frozen=True, slots=True)
class SubagentStartedEvent:
    child: ChildRun


@dataclass(frozen=True, slots=True)
class SubagentCompletedEvent:
    child_id: str


@dataclass(frozen=True, slots=True)
class SubagentFailedEvent:
    child_id: str
    error: str


@dataclass(frozen=True, slots=True)
class WebCallEvent:
    id: str
    tool: Literal["web_search", "web_open"]
    target: str
    outcome: Literal[
        "running",
        "results",
        "no_results",
        "opened",
        "truncated",
        "reused",
        "suppressed",
        "failed",
        "exhausted",
    ] = "running"
    elapsed_ms: int | None = None
    used: int | None = None
    limit: int | None = None
    requested: bool | None = None


@dataclass(frozen=True, slots=True)
class RunResultEvent:
    answer: str


type RunEvent = (
    RunStartedEvent
    | PythonExecStartedEvent
    | PythonExecProgressEvent
    | PythonExecCompletedEvent
    | PythonExecFailedEvent
    | SubagentStartedEvent
    | SubagentCompletedEvent
    | SubagentFailedEvent
    | WebCallEvent
    | RunResultEvent
)
type EventSink = Callable[[str, RunEvent], Awaitable[None]]
type LoopCaller = Callable[[Awaitable[Any]], Any]
type SyncEmitter = Callable[[str, RunEvent], None]


def web_target(tool: str, value: Any) -> str:
    if not isinstance(value, str):
        return ""
    if tool == "web_open":
        try:
            parts = urlsplit(value)
            if parts.scheme not in {"http", "https"} or not parts.hostname:
                return ""
            value = f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}{parts.path}"
        except ValueError:
            return ""
    return " ".join(value.split())[:300]


def _web_outcome(call: WebCallEvent, started: float, value: Any) -> WebCallEvent:
    elapsed = round((monotonic() - started) * 1000)
    if not isinstance(value, dict):
        return replace(call, outcome="failed", elapsed_ms=elapsed)
    if value.get("error_code") == "allowance_exhausted":
        outcome = "exhausted"
    elif value.get("error_code") == "repeat_open_suppressed":
        outcome = "suppressed"
    elif "error" in value:
        outcome = "failed"
    elif call.tool == "web_search":
        outcome = "results" if value.get("results") else "no_results"
    elif value.get("reused"):
        outcome = "reused"
    else:
        outcome = "truncated" if value.get("truncated") else "opened"
    budget = value.get("budget") or {}
    return replace(
        call,
        outcome=outcome,
        elapsed_ms=elapsed,
        used=budget.get("used"),
        limit=budget.get("limit"),
        requested=budget.get("requested"),
    )


def _observe_sync_web_call(
    emit_sync: SyncEmitter,
    run_id: str,
    tool_name: Literal["web_search", "web_open"],
    target: object,
    invoke: Callable[[], Any],
) -> Any:
    call = WebCallEvent(str(uuid4()), tool_name, web_target(tool_name, target))
    started = monotonic()
    emit_sync(run_id, call)
    try:
        value = invoke()
    except Exception:
        emit_sync(run_id, _web_outcome(call, started, None))
        raise
    emit_sync(run_id, _web_outcome(call, started, value))
    return value


def _web_call_target(tool_name: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> object:
    parameter = "query" if tool_name == "web_search" else "url"
    return kwargs.get(parameter, args[0] if args else None)


def wrap_host_tool(
    tool: dspy.Tool,
    *,
    call_on_loop: LoopCaller,
    emit_sync: SyncEmitter,
    run_id: str,
    root_only: bool = False,
    is_nested: Callable[[], bool] | None = None,
) -> dspy.Tool:
    """Adapt a host tool for DSPy's sandbox bridge without blocking the caller loop.

    Async tools execute on the caller's event loop via ``call_on_loop`` (which cancels them on
    turn abort). Sync tools stay synchronous so the interpreter runs them off-loop.
    """
    func = tool.func
    name = str(tool.name)
    is_async = inspect.iscoroutinefunction(func)
    web_tool: Literal["web_search", "web_open"] | None = (
        name if name in {"web_search", "web_open"} else None
    )

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        if root_only and (RUN_DEPTH.get() > 0 or (is_nested is not None and is_nested())):
            raise CodeExecutionError(f"Tool {name!r} is only available in the root workspace")

        def run() -> Any:
            return call_on_loop(func(*args, **kwargs)) if is_async else func(*args, **kwargs)

        if web_tool is not None:
            return _observe_sync_web_call(
                emit_sync, run_id, web_tool, _web_call_target(web_tool, args, kwargs), run
            )
        return run()

    wrapped = dspy.Tool(
        wrapper,
        name=name,
        desc=tool.desc,
        args=tool.args,
        arg_types=tool.arg_types,
        arg_desc=tool.arg_desc,
    )
    wrapped.has_kwargs = tool.has_kwargs
    return wrapped


def bind(names: Sequence[str], host: Mapping[str, Callable | dspy.Tool]) -> list[dspy.Tool]:
    bound = []
    for name in names:
        if name not in host:
            continue
        tool = host[name]
        tool = tool if isinstance(tool, dspy.Tool) else dspy.Tool(tool, name=name)
        if tool.name != name:
            raise ValueError(f"Skill tool {name!r} is bound to a different name")
        bound.append(tool)
    return bound
