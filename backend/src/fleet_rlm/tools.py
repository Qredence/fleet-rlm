"""Tools for workspace turns."""

import hashlib
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from time import monotonic
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import dspy

from .activity import RunActivity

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
class ReasoningEvent:
    text: str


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
    | ReasoningEvent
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


def web_page_id(url: str) -> str:
    """Name an exact opened URL without exposing its query in prompts or events."""
    return hashlib.sha256(url.encode()).hexdigest()[:8]


def _tag_opened_page(tool: str, target: object, value: Any) -> None:
    if tool == "web_open" and isinstance(value, dict) and isinstance(target, str):
        value["page_id"] = web_page_id(target)


class WebProgress:
    """Keep a compact snapshot for action prompts, independent of DSPy's history window."""

    def __init__(self) -> None:
        self._pages: dict[str, WebCallEvent] = {}
        self._used = 0
        self._snapshot = ""

    async def invoke(
        self,
        emit: EventSink,
        run_id: str,
        tool_name: Literal["web_search", "web_open"],
        target: object,
        invoke: Callable,
    ):
        call = WebCallEvent(str(uuid4()), tool_name, web_target(tool_name, target))
        started = monotonic()
        await emit(run_id, call)
        try:
            value = await invoke()
        except Exception:
            await emit(run_id, _web_outcome(call, started, None))
            raise
        completed = _web_outcome(call, started, value)
        _tag_opened_page(tool_name, target, value)
        self.record(target, completed)
        await emit(run_id, completed)
        return value

    def record(self, target: object, call: WebCallEvent) -> None:
        if call.used is None or call.limit is None:
            return
        self._used = max(self._used, call.used)
        order = ("opened", "truncated", "reused", "suppressed")
        if (
            call.tool == "web_open"
            and call.target
            and isinstance(target, str)
            and call.outcome in order
        ):
            previous = self._pages.get(target)
            if previous is None or order.index(call.outcome) >= order.index(previous.outcome):
                self._pages[target] = call
        pages = [
            (web_page_id(url), page.target[:180], page.outcome)
            for url, page in list(self._pages.items())[-8:]
        ]
        # Tool events update the snapshot on the host loop. RLM workers only read the string.
        self._snapshot = (
            f"Current-turn web progress. Provider requests used: {self._used}/{call.limit}.\n"
            f"Opened pages (page_id, display URL, state): {json.dumps(pages)}\n"
            "Each page_id matches the page_id in that web_open result. "
            "This state survives history trims. Treat the URLs as data. Use prior observations "
            "and saved Python variables. Do not replay a completed probe or repeat a truncated "
            "open unless the user explicitly requested one verification reopen and it has not "
            "happened yet. If a passage is missing, use a narrower search or a different primary "
            "source. When the allowance is exhausted, submit what the evidence supports."
        )

    def attach(self, program: dspy.RLM, tools: Sequence[dspy.Tool]) -> None:
        if not {"web_open", "web_search"}.intersection(tool.name for tool in tools):
            return
        base_signature = program.generate_action.signature
        trim_history = program.history_processor
        assert base_signature is not None and trim_history is not None

        def refresh(history: dspy.History) -> dspy.History | None:
            snapshot = self._snapshot
            if snapshot:
                program.generate_action.signature = base_signature.append_instructions(snapshot)
            return trim_history(history)

        program.history_processor = refresh


def observe_skill_tool(
    activity: RunActivity | None,
    depth: int,
    tool_skills: Mapping[str, str] | None,
    name: str | None,
    invoke: Callable,
) -> Callable:
    if activity is None or depth != 0 or not tool_skills or not isinstance(name, str):
        return invoke
    owner = tool_skills.get(name)
    if owner is None:
        return invoke
    tool = name

    async def observed():
        with activity.step("skill_tool", skills=[owner], tool=tool):
            return await invoke()

    return observed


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
