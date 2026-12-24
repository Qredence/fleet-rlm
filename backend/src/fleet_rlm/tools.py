"""Tools for workspace turns."""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from time import monotonic
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import dspy

ChildStatus = Literal["completed", "failed", "cancelled"]


@dataclass(frozen=True, slots=True)
class ChildRun:
    id: str
    parent_id: str
    depth: int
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


@dataclass(frozen=True, slots=True)
class ChildCallbacks:
    """A start hook can return the ID assigned by the caller's persistence layer."""

    on_child_start: Callable[[ChildRun], Awaitable[str | UUID | None]]
    on_child_finish: Callable[[ChildRun, ChildStatus, str | None, str | None], Awaitable[None]]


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


async def observe_web_call(
    emit: EventSink,
    run_id: str,
    tool_name: Literal["web_search", "web_open"],
    target: object,
    invoke: Callable,
):
    """Show a web call and its outcome in the thread."""
    call = WebCallEvent(str(uuid4()), tool_name, web_target(tool_name, target))
    started = monotonic()
    await emit(run_id, call)
    try:
        value = await invoke()
    except Exception:
        await emit(run_id, _web_outcome(call, started, None))
        raise
    await emit(run_id, _web_outcome(call, started, value))
    return value


def delegation_tool(delegate: Callable[[str], Awaitable[dict]]) -> dspy.Tool:
    # DSPy deep-copies tools to validate saved state. Keep live run locks outside that copy.
    async def spawn_agent(task: str) -> dict:
        """Delegate one distinct subtask to an isolated RLM.

        Reuse its returned answer and artifact paths in later steps.
        """
        return await delegate(task)

    return dspy.Tool(spawn_agent)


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
