"""Execute one workspace turn with isolated child interpreters."""

import asyncio
import json
import math
import re
from collections.abc import Awaitable, Callable, Generator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from contextvars import copy_context
from dataclasses import KW_ONLY, dataclass, field
from itertools import count
from threading import Lock
from time import monotonic
from typing import Any, Literal, Protocol
from uuid import uuid4

import dspy
import mlflow
from dspy import CodeExecutionError, CodeInterpreterError, FinalOutput
from dspy.utils import BaseCallback
from mlflow.entities import LiveSpan
from pydantic import ValidationError

from . import tools
from .activity import RunActivity
from .config import Settings
from .dspy_internals import (
    CALL_TOOL,
    TAG,
    decode_wire,
    is_wire_envelope,
    parse_value,
    preload_wire_types,
    try_decode_wire,
)
from .rlm import (
    DelegationBudget,
    TurnTelemetry,
    WorkspaceAdapter,
    bind_program,
    build_program,
    child_output,
    invoke_workspace,
    require_answer,
)
from .skills import SkillSelection, render_active_skills
from .tracing import bounded_capture, record, trace_context
from .tracing import span as trace_span

Execution = Callable[[Callable[[str], Awaitable[None]] | None], Awaitable[str | FinalOutput]]
_DATA_URI_NL = r"(?:\r?\n|(?:\\r)?\\n)"
_DATA_URI_LINE_END = rf"""(?=$|[\r\n'"\]}})>]|{_DATA_URI_NL})"""
_DATA_URI_INLINE_END = rf"""(?=$|[\s,.;:!?'"\]}})>]|{_DATA_URI_NL})"""
_DATA_URI_NON_DIVIDER = rf"(?![-_]++{_DATA_URI_INLINE_END})"
_DATA_URI_PADDED_LINE = r"(?:[a-z0-9+/_-]{4}){0,18}+(?:[a-z0-9+/_-]{2}==|[a-z0-9+/_-]{3}=)"
_DATA_URI_WRAP_LINE = (
    rf"{_DATA_URI_NL}{_DATA_URI_NON_DIVIDER}[a-z0-9+/_-]{{60,76}}+{_DATA_URI_LINE_END}"
)
_DATA_URI_FINAL_LINE = (
    rf"{_DATA_URI_NL}(?:"
    rf"{_DATA_URI_PADDED_LINE}{_DATA_URI_INLINE_END}"
    rf"|{_DATA_URI_NON_DIVIDER}[a-z0-9+/_-]{{60,76}}+{_DATA_URI_INLINE_END}"
    rf"|{_DATA_URI_NON_DIVIDER}(?!data:)"
    rf"(?:[a-z0-9+/_-]{{4}}){{1,14}}+{_DATA_URI_INLINE_END}"
    r")"
)
_DATA_URI_SHORT_WRAP = (
    rf"(?:{_DATA_URI_NL}{_DATA_URI_NON_DIVIDER}[a-z0-9+/_-]{{16,76}}+{_DATA_URI_LINE_END})*+"
    rf"{_DATA_URI_NL}{_DATA_URI_PADDED_LINE}{_DATA_URI_INLINE_END}"
)
_DATA_URI_RE = re.compile(
    r"data:([a-z0-9.+_-]+/[a-z0-9.+_-]+)?"
    r'(?:; ?(?:[^;,":\s]|"(?:\\.|[^"\\\r\n])*+")*+)*'
    r"; ?base64,"
    r"(?:"
    rf"[a-z0-9+/_-]{{60,76}}+(?={_DATA_URI_NL})"
    rf"(?:(?:{_DATA_URI_WRAP_LINE})++(?:{_DATA_URI_FINAL_LINE})?+"
    # Only infer wrapping from a second line when it doesn't start a sentence like "Describe this".
    rf"|(?!{_DATA_URI_NL}(?-i:[A-Z][a-z]{{3,11}})[ \t]+[a-z]){_DATA_URI_FINAL_LINE})"
    rf"|(?:{_DATA_URI_WRAP_LINE})++(?:{_DATA_URI_FINAL_LINE})?+"
    rf"|{_DATA_URI_SHORT_WRAP}"
    rf"|[a-z0-9+/_-]{{1,76}}+(?={_DATA_URI_NL}){_DATA_URI_SHORT_WRAP}"
    r"|[a-z0-9+/=_-]++"
    r")",
    re.IGNORECASE,
)
_WIRE_COLLECTIONS = frozenset({"tuple", "set", "frozenset"})
_DSPY_MEDIA_TYPES = frozenset(
    {
        ("dspy.adapters.types.image", "Image"),
        ("dspy.adapters.types.file", "File"),
        ("dspy.adapters.types.audio", "Audio"),
    }
)
_MAX_SUMMARY_DEPTH = 32


def _is_media_instance(value: Any) -> bool:
    return (
        isinstance(value, (dspy.Image, dspy.File, dspy.Audio))
        or (
            type(value).__module__,
            type(value).__name__,
        )
        in _DSPY_MEDIA_TYPES
    )


def _redact_data_uris(text: str) -> str:
    return _DATA_URI_RE.sub(lambda match: f"[data:{match.group(1) or 'text/plain'}]", text)


def _stringify_value(value: Any) -> str:
    try:
        return _redact_data_uris(str(value))
    except Exception:
        return f"[{type(value).__name__}]"


def _data_uri_mime(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    match = _DATA_URI_RE.match(value)
    return (match.group(1) or "text/plain") if match else None


def _wire_object_label(import_path: Any) -> str:
    if not isinstance(import_path, str) or not import_path:
        return "object"
    short = import_path.rsplit(".", 1)[-1]
    return f"dspy.{short}" if import_path.startswith("dspy.") else short


def _format_media_summary(label: str, url: Any, file_data: Any, audio_format: Any) -> str:
    detail = _data_uri_mime(url) or _data_uri_mime(file_data)
    if detail is None and isinstance(audio_format, str):
        detail = f"audio/{audio_format}"
    return f"[{label} ({detail})]" if detail else f"[{label}]"


def _summarize_wire_object(value: Mapping[str, Any]) -> str:
    label = _wire_object_label(value.get("import"))
    fields = value.get("fields")
    if isinstance(fields, Mapping):
        return _format_media_summary(
            label, fields.get("url"), fields.get("file_data"), fields.get("audio_format")
        )
    return f"[{label}]"


def _summarize_media_instance(value: Any) -> str:
    return _format_media_summary(
        f"dspy.{type(value).__name__}",
        getattr(value, "url", None),
        getattr(value, "file_data", None),
        getattr(value, "audio_format", None),
    )


def _summarize_key(key: Any, seen: set[int], depth: int) -> str:
    summarized = _summarize_value(key, seen, depth)
    return summarized if isinstance(summarized, str) else json.dumps(summarized)


def _summarize_mapping(value: Mapping[str, Any], seen: set[int], depth: int) -> Any:
    if is_wire_envelope(value):
        return _summarize_value(value["value"], seen, depth)
    tag = value.get(TAG)
    if isinstance(tag, str):
        if tag == "object":
            return _summarize_wire_object(value)
        if tag == "bytes":
            return "[bytes]"
        if tag in _WIRE_COLLECTIONS and isinstance(value.get("items"), list):
            return [_summarize_value(item, seen, depth) for item in value["items"]]
        return f"[dspy.{tag}]"
    return {
        _summarize_key(key, seen, depth): _summarize_value(item, seen, depth)
        for key, item in value.items()
    }


def _summarize_container(value: Any, seen: set[int], depth: int) -> Any:
    obj_id = id(value)
    if obj_id in seen:
        return "[circular]"
    if depth >= _MAX_SUMMARY_DEPTH:
        return "[max-depth]"
    seen.add(obj_id)
    try:
        if isinstance(value, Mapping):
            return _summarize_mapping(value, seen, depth + 1)
        return [_summarize_value(item, seen, depth + 1) for item in value]
    finally:
        seen.discard(obj_id)


def _summarize_value(value: Any, seen: set[int], depth: int) -> Any:
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, str):
        return _redact_data_uris(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "[bytes]"
    if _is_media_instance(value):
        return _summarize_media_instance(value)
    if isinstance(value, (list, tuple, set, frozenset, Mapping)):
        return _summarize_container(value, seen, depth)
    return _stringify_value(value)


def _summarize_query_argument(value: Any) -> Any:
    return _summarize_value(value, set(), 0)


def _parse_submission(output: Any) -> dict[str, Any] | None:
    if not isinstance(output, Mapping) or not {"answer", "artifact_paths"} <= output.keys():
        return None
    answer, answer_ok = try_decode_wire(output["answer"])
    paths, paths_ok = try_decode_wire(output["artifact_paths"])
    if not answer_ok or not paths_ok:
        return None
    try:
        raw_answer = parse_value(answer, str)
        if not raw_answer.strip():
            return None
        parsed_paths = parse_value(paths, list[str])
    except (ValueError, ValidationError):
        return None
    parsed_answer = (
        _summarize_media_instance(answer)
        if _is_media_instance(answer)
        else _redact_data_uris(raw_answer)
    )
    return {
        "answer": parsed_answer,
        "artifact_paths": [_redact_data_uris(path) for path in parsed_paths],
    }


def _submission_event_output(raw: Any) -> tuple[Any, bool]:
    parsed = _parse_submission(raw)
    if parsed is not None:
        return parsed, True
    unwrapped = decode_wire(raw)
    if isinstance(unwrapped, Mapping):
        decoded = {key: decode_wire(value) for key, value in unwrapped.items()}
        return _summarize_query_argument(decoded), False
    return _summarize_query_argument(unwrapped), False


class _AbortableInterpreter(Protocol):
    async def abort(self) -> None:
        raise NotImplementedError


class _ActionCapture(BaseCallback):
    """Capture the native DSPy action before its Python cell starts."""

    action: dspy.Prediction | None = None

    def on_module_end(self, call_id, outputs, exception=None):
        if exception is None:
            self.action = outputs


def _trace_rlm_request(span: LiveSpan | None, root_run_id: str | None, prompt: str) -> None:
    if span is None:
        return
    if root_run_id is not None:
        record(mlflow.update_current_trace, tags={"fleet.run_id": root_run_id})
    if not bounded_capture():
        record(span.set_inputs, {"task": prompt})


@contextmanager
def _observe_workspace(
    activity: RunActivity | None, depth: int, sub_lm: dspy.BaseLM, selection: SkillSelection | None
) -> Generator[None]:
    if activity is None or depth != 0:
        yield
        return
    with activity.models("primary", submodel=sub_lm):
        if selection is not None and selection.active_skills:
            row_id = activity.start(
                "skill_context", skills=[skill.name for skill in selection.active_skills]
            )
            activity.finish(row_id)
        yield


@dataclass(frozen=True, slots=True)
class WorkspaceInputs:
    task: str
    files_manifest: list[dict]
    memories: list[str]
    prior_turns: Sequence[dict[str, str]] = ()
    project_instructions: str = ""


@dataclass
class Workspace:
    settings: Settings
    _: KW_ONLY
    inputs: WorkspaceInputs
    root_lm: dspy.BaseLM
    sub_lm: dspy.BaseLM
    run_id: str
    emit: tools.EventSink
    interpreter_factory: Callable[..., _AbortableInterpreter]
    host_tools: Mapping[str, Callable | dspy.Tool] = field(default_factory=dict)
    selection: SkillSelection | None = None
    skill_dirs: Mapping[str, str] = field(default_factory=dict)
    session_tools: Sequence[dspy.Tool] = ()
    optimized_state: dict[str, Any] | None = None
    program: dspy.RLM | None = None  # Run this program instead of building chat's.
    activity: RunActivity | None = None
    telemetry: TurnTelemetry = field(default_factory=TurnTelemetry)
    adapter: dspy.Adapter = field(init=False)
    delegation: DelegationBudget = field(init=False)
    tools_for_run: list[dspy.Tool] = field(init=False, default_factory=list)
    active_skills: str = field(init=False, default="")

    def __post_init__(self):
        preload_wire_types()
        self.delegation = DelegationBudget(self.settings.rlm_max_llm_calls)
        self.adapter = dspy.settings.adapter or WorkspaceAdapter()
        if self.selection:
            self.active_skills = render_active_skills(
                self.selection.active_skills, skill_dirs=self.skill_dirs
            )
            self.tools_for_run = tools.bind(self.selection.allowed_tools, self.host_tools)


class _Run:
    def __init__(
        self,
        workspace: Workspace,
        prompt: str,
        run_id: str,
        depth: int = 0,
        parent_id: str | None = None,
    ):
        self.workspace = workspace
        self.prompt = prompt
        self.id = run_id
        self.depth = depth
        self.parent_id = parent_id
        self.action = _ActionCapture()
        self.interpreters: list[_AbortableInterpreter] = []
        self.registration = Lock()
        self.cancelled = False
        self.executions = count(1)
        self.execution_instructions = getattr(
            workspace.interpreter_factory, "execution_instructions", ""
        )

    def trace_run(
        self, name: str, span_type: str, child_id: str, parent_id: str | None, depth: int
    ):
        return trace_span(
            name,
            root=bool(self.workspace.settings.mlflow_tracking_uri),
            span_type=span_type,
            attributes={
                "fleet.root_run_id": self.workspace.run_id,
                "fleet.run_id": child_id,
                "fleet.parent_run_id": parent_id or "",
                "fleet.depth": depth,
            },
        )

    async def child(
        self,
        prompt: str,
        kind: Literal["subagent", "llm_query"],
        work: Callable[[str], Awaitable[Any]],
    ) -> Any:
        workspace = self.workspace
        child = tools.ChildRun(str(uuid4()), self.id, kind, prompt)
        await workspace.emit(self.id, tools.SubagentStartedEvent(child))
        activity = workspace.activity
        try:
            with activity.without_models() if activity is not None else nullcontext():
                value = await work(child.id)
        except Exception as error:
            message = f"{kind} failed ({type(error).__name__})"
            await workspace.emit(self.id, tools.SubagentFailedEvent(child.id, message))
            raise
        await workspace.emit(self.id, tools.SubagentCompletedEvent(child.id))
        return value

    async def delegate(self, task: str) -> dict:
        self.workspace.delegation.child(
            self.depth, self.workspace.settings.rlm_max_depth, self.workspace.telemetry
        )

        async def work(child_id: str) -> dict:
            return child_output(
                await _Run(self.workspace, task, child_id, self.depth + 1, self.id).run()
            )

        return await self.child(task, "subagent", work)

    async def observe_tool(self, name: str, args: list, kwargs: dict, invoke: Callable) -> Any:
        workspace = self.workspace
        if name == CALL_TOOL and kwargs.get("tool") == "spawn_agent":
            # The native guest facade uses a synchronous dispatcher. Keep this
            # async lifecycle on the caller loop, using spawn_agent's JSON contract.
            return await self.delegate(**kwargs["arguments"])
        session_tool = next(
            (tool for tool in workspace.session_tools if tool.name == kwargs.get("tool")), None
        )
        if name == CALL_TOOL and self.depth == 0 and session_tool is not None:
            # The dispatcher would await these on a temporary loop. They share the caller's
            # database pool and Daytona client, so they take plain JSON arguments here.
            return await session_tool.acall(**kwargs.get("arguments", {}))
        tool_name = kwargs.get("tool") if name == CALL_TOOL else name
        if tool_name in ("web_search", "web_open") and any(
            t.name == tool_name for t in workspace.tools_for_run
        ):
            arguments = kwargs.get("arguments", {}) if name == CALL_TOOL else kwargs
            parameter = "query" if tool_name == "web_search" else "url"
            target = arguments.get(parameter, args[0] if args else None)
            return await tools.observe_web_call(workspace.emit, self.id, tool_name, target, invoke)
        query_count, argument = workspace.delegation.observe(
            name, args, kwargs, workspace.telemetry
        )
        if name not in {"llm_query", "llm_query_batched"}:
            return await invoke()
        batched = name == "llm_query_batched"
        summarized = _summarize_query_argument(argument)
        query = summarized if isinstance(summarized, str) else json.dumps(summarized, default=str)

        async def work(child_id: str) -> Any:
            await workspace.emit(child_id, tools.RunStartedEvent("llm_query"))
            with self.trace_run(
                "fleet.rlm.llm_query", "CHAIN", child_id, self.id, self.depth + 1
            ) as span:
                if span is not None:
                    record(
                        span.set_attributes,
                        {"fleet.tool": name, "fleet.query_count": query_count},
                    )
                value = await invoke()
            if batched:
                # DSPy reports batch item failures as provider text. Keep those
                # messages on the host even when the other calls succeed.
                value = [
                    "[ERROR] Model query failed" if item.startswith("[ERROR] ") else item
                    for item in value
                ]
            answer = value if isinstance(value, str) else json.dumps(value)
            await workspace.emit(child_id, tools.RunResultEvent(answer))
            return value

        return await self.child(query[: workspace.settings.rlm_max_output_chars], "llm_query", work)

    async def observe_execution(self, _code: str, execute: Execution) -> str | FinalOutput:
        current, self.action.action = self.action.action, None
        if current is None:
            return await execute(None)  # DSPy's interpreter setup and input injection.
        if self.depth == 0:
            self.workspace.telemetry.root_actions += 1
        execution_id = next(self.executions)
        await self.workspace.emit(self.id, tools.PythonExecStartedEvent(execution_id, current.code))
        try:
            output = await execute(
                lambda stdout: self.workspace.emit(
                    self.id, tools.PythonExecProgressEvent(execution_id, stdout)
                )
            )
        except Exception as error:
            if isinstance(error, CodeExecutionError):
                message = str(error)
                self.workspace.telemetry.python_error(message)
            else:
                message = f"Python execution failed ({type(error).__name__})"
            await self.workspace.emit(self.id, tools.PythonExecFailedEvent(execution_id, message))
            raise
        if isinstance(output, FinalOutput):
            result, submitted = _submission_event_output(output.output)
        else:
            result, submitted = output, False
        await self.workspace.emit(
            self.id, tools.PythonExecCompletedEvent(execution_id, result, submission=submitted)
        )
        return output

    def __call__(self) -> _AbortableInterpreter:
        with self.registration:
            if self.cancelled:
                raise CodeInterpreterError("Turn cancelled")
            interpreter = self.workspace.interpreter_factory(
                on_execution=self.observe_execution, on_tool=self.observe_tool
            )
            self.interpreters.append(interpreter)
            return interpreter

    def invoke(self) -> dspy.Prediction:
        workspace = self.workspace
        with (
            trace_context(tags={"fleet.run_id": workspace.run_id}),
            self.trace_run("fleet.rlm.run", "AGENT", self.id, self.parent_id, self.depth) as span,
            dspy.context(
                lm=workspace.root_lm,
                interpreter_factory=self,
                adapter=workspace.adapter,
            ),
        ):
            _trace_rlm_request(span, workspace.run_id if self.depth == 0 else None, self.prompt)
            run_tools = [
                *workspace.tools_for_run,
                tools.delegation_tool(self.delegate),
                *(workspace.session_tools if self.depth == 0 else ()),
            ]
            program = (
                bind_program(workspace.program, run_tools)
                if workspace.program is not None
                else build_program(
                    workspace.settings,
                    run_tools,
                    sub_lm=workspace.sub_lm,
                    optimized_state=workspace.optimized_state,
                )
            )
            program.generate_action.callbacks.append(self.action)
            with _observe_workspace(
                workspace.activity, self.depth, workspace.sub_lm, workspace.selection
            ):
                prediction = invoke_workspace(
                    program,
                    self.prompt,
                    child_lm=workspace.sub_lm if self.depth else None,
                    files_manifest=[
                        item
                        for item in workspace.inputs.files_manifest
                        if not self.depth or "path" in item
                    ],
                    memories=workspace.inputs.memories,
                    active_skills=workspace.active_skills,
                    prior_turns=workspace.inputs.prior_turns,
                    project_instructions=workspace.inputs.project_instructions,
                )
            if span is not None and not bounded_capture():
                record(span.set_outputs, {"answer": prediction.answer})
            return prediction

    async def run(self) -> dspy.Prediction:
        workspace = self.workspace
        if self.depth == 0:
            workspace.telemetry.started_at = monotonic()
        await workspace.emit(self.id, tools.RunStartedEvent("workspace"))
        # A parent blocks on its interpreter while a child runs. Dedicated workers
        # keep that chain independent of the shared executor used by sync host tools.
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="fleet-rlm")
        worker = asyncio.get_running_loop().run_in_executor(
            executor, copy_context().run, self.invoke
        )
        try:
            result = await asyncio.shield(worker)
        except asyncio.CancelledError:
            with self.registration:
                self.cancelled = True
            try:
                stopped = await asyncio.gather(
                    *(interpreter.abort() for interpreter in self.interpreters),
                    return_exceptions=True,
                )
            finally:
                await asyncio.gather(worker, return_exceptions=True)
            errors = [error for error in stopped if isinstance(error, Exception)]
            if errors:
                raise ExceptionGroup("RLM worker cleanup failed", errors) from None
            raise
        finally:
            executor.shutdown(wait=False)
            if self.depth == 0 and workspace.telemetry.started_at is not None:
                workspace.telemetry.elapsed_ms = round(
                    (monotonic() - workspace.telemetry.started_at) * 1000
                )
        require_answer(result.answer)
        if self.depth == 0:
            workspace.telemetry.record_completion(result)
        await workspace.emit(self.id, tools.RunResultEvent(result.answer))
        return result


async def run_workspace_task(workspace: Workspace) -> dspy.Prediction:
    return await _Run(workspace, workspace.inputs.task, workspace.run_id).run()
