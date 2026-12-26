"""Execute one workspace turn on DSPy 3.5.1's public RLM and callback APIs."""

import asyncio
import re
from collections.abc import Awaitable, Callable, Coroutine, Generator, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from contextvars import copy_context
from dataclasses import KW_ONLY, dataclass, field
from itertools import count
from threading import Lock
from time import monotonic
from typing import Any, Protocol
from uuid import uuid4

import dspy
import mlflow
from dspy import CodeExecutionError, CodeInterpreterError, FinalOutput
from dspy.lm15 import AudioPart, DocumentPart, ImagePart, Request, Response, TextPart
from dspy.utils import BaseCallback
from mlflow.entities import LiveSpan

from . import tools
from .activity import RunActivity
from .config import Settings
from .interpreter import Execution, SandboxCleanupError, ensure_media_types
from .rlm import (
    TurnTelemetry,
    WorkspaceAdapter,
    build_program,
    require_answer,
    scoped_program,
)
from .skills import SkillSelection, render_active_skills
from .tracing import bounded_capture, record, trace_context
from .tracing import span as trace_span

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
    rf"|(?!{_DATA_URI_NL}(?-i:[A-Z][a-z]{{3,11}})(?:[ \t]+[a-z]|[.!?,;:])){_DATA_URI_FINAL_LINE})"
    rf"|(?:{_DATA_URI_WRAP_LINE})++(?:{_DATA_URI_FINAL_LINE})?+"
    rf"|{_DATA_URI_SHORT_WRAP}"
    rf"|[a-z0-9+/_-]{{1,76}}+(?={_DATA_URI_NL}){_DATA_URI_SHORT_WRAP}"
    r"|[a-z0-9+/=_-]++"
    r")",
    re.IGNORECASE,
)


def _redact_data_uris(text: str) -> str:
    return _DATA_URI_RE.sub(lambda match: f"[data:{match.group(1) or 'text/plain'}]", text)


def _part_preview(part: Any) -> str:
    if isinstance(part, TextPart):
        return _redact_data_uris(part.text)
    if isinstance(part, ImagePart):
        return f"[dspy.Image ({part.media_type})]" if part.media_type else "[dspy.Image]"
    if isinstance(part, AudioPart):
        return f"[dspy.Audio ({part.media_type})]" if part.media_type else "[dspy.Audio]"
    if isinstance(part, DocumentPart):
        return f"[dspy.File ({part.media_type})]" if part.media_type else "[dspy.File]"
    return f"[{type(part).__name__}]"


def _prompt_preview(prompt: Any, limit: int) -> str:
    if isinstance(prompt, str):
        return _redact_data_uris(prompt)[:limit]
    if isinstance(prompt, Request):
        pieces = [_part_preview(part) for msg in prompt.messages for part in msg.parts]
        return " ".join(piece for piece in pieces if piece)[:limit]
    return _redact_data_uris(str(prompt))[:limit]


def _lm_output_text(outputs: Any) -> str:
    if isinstance(outputs, Response):
        return outputs.text or ""
    if isinstance(outputs, list) and outputs:
        first = outputs[0]
        if isinstance(first, Mapping):
            return str(first.get("text") or "")
        return "" if first is None else str(first)
    return "" if outputs is None else str(outputs)


def _extract_lm_prompt(inputs: Mapping[str, Any]) -> Any:
    prompt = inputs.get("prompt")
    if prompt is not None:
        return prompt
    options = inputs.get("options")
    return options.get("request") if isinstance(options, Mapping) else None


def _is_direct_llm_query(prompt: Any) -> bool:
    return isinstance(prompt, str) or (isinstance(prompt, Request) and prompt.system is None)


def _lm_call_count(prompt: Any, inputs: Mapping[str, Any], instance: Any) -> int:
    if isinstance(prompt, Request):
        return 1
    options = inputs.get("options")
    n = options.get("n") if isinstance(options, Mapping) else None
    if n is None:
        n = (getattr(instance, "kwargs", None) or {}).get("n")
    return max(1, int(n or 1))


class _AbortableInterpreter(Protocol):
    async def abort(self) -> None:
        raise NotImplementedError


def _trace_rlm_request(span: LiveSpan | None, root_run_id: str, prompt: str) -> None:
    if span is None:
        return
    record(mlflow.update_current_trace, tags={"fleet.run_id": root_run_id})
    if not bounded_capture():
        record(span.set_inputs, {"task": prompt})


@contextmanager
def _observe_workspace(
    activity: RunActivity | None, sub_lm: dspy.BaseLM, selection: SkillSelection | None
) -> Generator[None]:
    if activity is None:
        yield
        return
    with activity.models("primary", submodel=sub_lm):
        if selection is not None and selection.active_skills:
            row_id = activity.start(
                "skill_context", skills=[skill.name for skill in selection.active_skills]
            )
            activity.finish(row_id)
        yield


_RLM_ACTION_INPUTS = frozenset({"history", "variables_info", "iteration"})


def _strip_action_fences(code: str) -> str:
    stripped = code.strip()
    if "```" not in stripped:
        return stripped
    lines = stripped.splitlines()
    while len(lines) >= 2 and lines[0].strip() == "```" and lines[-1].strip() == "```":
        lines.pop(0)
        lines.pop()
    stripped = "\n".join(lines).strip()
    if "```" not in stripped:
        return stripped
    fence_start = stripped.find("```")
    _, separator, remainder = stripped[fence_start + 3 :].partition("\n")
    if not separator:
        return stripped
    block_end = remainder.find("```")
    return remainder[:block_end].strip() if block_end != -1 else remainder.strip()


def _matches_action_code(executed: str, action: str) -> bool:
    exec_lines = executed.strip().splitlines()
    action_lines = action.strip().splitlines()
    if not action_lines:
        return False
    if exec_lines == action_lines:
        return executed.strip() != "import dspy"
    if len(exec_lines) != len(action_lines) + 1:
        return False
    # DSPy inserts a single rebind prelude line at the top or after __future__ imports.
    for index, line in enumerate(action_lines):
        if exec_lines[index] != line:
            return exec_lines[index + 1 :] == action_lines[index:]
    return True


class _RunObserver(BaseCallback):
    """Observe root RLM predictions, nested actions, and direct llm_query calls."""

    def __init__(self, run: "_Run", action_predictor: Any, extract_predictor: Any) -> None:
        self._run = run
        self._action_predictor = action_predictor
        self._extract_predictor = extract_predictor
        self._lock = Lock()
        self._root_calls: dict[str, str] = {}
        self._nested_action_parses: set[str] = set()
        self._llm_queries: dict[str, str] = {}

    def on_module_start(self, call_id: str, instance: Any, inputs: dict[str, Any]) -> None:
        kind = (
            "action"
            if instance is self._action_predictor
            else "extract"
            if instance is self._extract_predictor
            else None
        )
        if kind is None:
            return
        with self._lock:
            self._root_calls[call_id] = kind
        self._run.flush_rejected_submission()

    def on_module_end(
        self, call_id: str, outputs: Any | None, exception: BaseException | None = None
    ) -> None:
        with self._lock:
            kind = self._root_calls.pop(call_id, None)
        if kind == "action" and exception is None:
            self._run.set_action(outputs)

    def on_adapter_parse_start(self, call_id: str, instance: Any, inputs: dict[str, Any]) -> None:
        with self._lock:
            if self._root_calls:
                return
        signature = inputs.get("signature")
        if (
            signature is not None
            and _RLM_ACTION_INPUTS.issubset(signature.input_fields)
            and "code" in signature.output_fields
        ):
            with self._lock:
                self._nested_action_parses.add(call_id)

    def on_adapter_parse_end(
        self, call_id: str, outputs: Any | None, exception: BaseException | None = None
    ) -> None:
        with self._lock:
            if call_id not in self._nested_action_parses:
                return
            self._nested_action_parses.discard(call_id)
        if exception is not None or not isinstance(outputs, Mapping):
            return
        code = outputs.get("code")
        if isinstance(code, str):
            self._run.record_nested_action(code)

    def on_lm_start(self, call_id: str, instance: Any, inputs: dict[str, Any]) -> None:
        with self._lock:
            if self._root_calls:
                return
        prompt = _extract_lm_prompt(inputs)
        if not _is_direct_llm_query(prompt):
            return
        calls = _lm_call_count(prompt, inputs, instance)
        child_id = str(uuid4())
        with self._lock:
            self._run.workspace.telemetry.sub_lm_queries += calls
            self._llm_queries[call_id] = child_id
        preview = _prompt_preview(prompt, self._run.workspace.settings.rlm_max_output_chars)
        child = tools.ChildRun(child_id, self._run.id, "llm_query", preview)
        self._run.emit_sync(self._run.id, tools.SubagentStartedEvent(child))
        self._run.emit_sync(child_id, tools.RunStartedEvent("llm_query"))

    def on_lm_end(
        self, call_id: str, outputs: Any | None, exception: BaseException | None = None
    ) -> None:
        with self._lock:
            child_id = self._llm_queries.pop(call_id, None)
        if child_id is None:
            return
        if exception is not None:
            message = f"llm_query failed ({type(exception).__name__})"
            self._run.emit_sync(self._run.id, tools.SubagentFailedEvent(child_id, message))
            return
        self._run.emit_sync(child_id, tools.RunResultEvent(_lm_output_text(outputs)))
        self._run.emit_sync(self._run.id, tools.SubagentCompletedEvent(child_id))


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
    tools_for_run: list[dspy.Tool] = field(init=False, default_factory=list)
    active_skills: str = field(init=False, default="")

    def __post_init__(self):
        ensure_media_types()
        self.adapter = dspy.settings.adapter or WorkspaceAdapter()
        if self.selection:
            self.active_skills = render_active_skills(
                self.selection.active_skills, skill_dirs=self.skill_dirs
            )
            self.tools_for_run = tools.bind(self.selection.allowed_tools, self.host_tools)


class _Run:
    def __init__(self, workspace: Workspace, loop: asyncio.AbstractEventLoop):
        self.workspace = workspace
        self.id = workspace.run_id
        self._loop = loop
        self.registration = Lock()
        self.cancelled = False
        self._root_interpreter: _AbortableInterpreter | None = None
        self._nested_interpreters: list[_AbortableInterpreter] = []
        self._pending_futures: set[Future[Any]] = set()
        self._current_action: dspy.Prediction | None = None
        self._pending_nested_actions: list[str] = []
        self._pending_submission_exec_id: int | None = None
        self.executions = count(1)
        self.execution_instructions = getattr(
            workspace.interpreter_factory, "execution_instructions", ""
        )

    def set_action(self, action: dspy.Prediction | None) -> None:
        with self.registration:
            self._current_action = action

    def _take_action(self) -> dspy.Prediction | None:
        with self.registration:
            current, self._current_action = self._current_action, None
            return current

    def _take_pending_submission(self) -> int | None:
        with self.registration:
            pending, self._pending_submission_exec_id = self._pending_submission_exec_id, None
            return pending

    def call_on_loop(self, awaitable: Awaitable[Any]) -> Any:
        async def _run() -> Any:
            return await awaitable

        coro: Coroutine[Any, Any, Any] = _run()
        with self.registration:
            if self.cancelled or not self._loop.is_running():
                coro.close()
                raise CodeInterpreterError("Turn cancelled")
            future = asyncio.run_coroutine_threadsafe(coro, self._loop)
            self._pending_futures.add(future)
        future.add_done_callback(self._discard_future)
        return future.result()

    def _discard_future(self, future: Future[Any]) -> None:
        with self.registration:
            self._pending_futures.discard(future)

    def emit_sync(self, run_id: str, event: tools.RunEvent) -> None:
        try:
            self.call_on_loop(self.workspace.emit(run_id, event))
        except CodeInterpreterError:
            return

    def flush_rejected_submission(self) -> None:
        pending_id = self._take_pending_submission()
        if pending_id is not None:
            self.emit_sync(
                self.id,
                tools.PythonExecCompletedEvent(
                    pending_id, "SUBMIT rejected; retrying", submission=False
                ),
            )

    async def _abort_nested(self) -> list[Exception]:
        with self.registration:
            nested = list(self._nested_interpreters)
            self._nested_interpreters.clear()
        if not nested:
            return []
        results = await asyncio.gather(
            *(interp.abort() for interp in nested), return_exceptions=True
        )
        return [error for error in results if isinstance(error, Exception)]

    def record_nested_action(self, code: str) -> None:
        stripped = _strip_action_fences(code)
        if not stripped:
            return
        with self.registration:
            self._pending_nested_actions.append(stripped)

    def _take_nested_action(self, code: str) -> bool:
        with self.registration:
            for index, pending in enumerate(self._pending_nested_actions):
                if _matches_action_code(code, pending):
                    self._pending_nested_actions.pop(index)
                    return True
            return False

    async def _abort_nested_on_timeout(self) -> None:
        errors = await self._abort_nested()
        if not errors:
            return
        cause = (
            errors[0]
            if len(errors) == 1
            else ExceptionGroup("Nested worker cleanup failed", errors)
        )
        raise SandboxCleanupError("Nested worker cleanup failed") from cause

    async def observe_execution(self, _code: str, execute: Execution) -> str | FinalOutput:
        current = self._take_action()
        if current is None:
            return await execute(None, setup=True)  # DSPy's interpreter setup and input injection.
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
            with self.registration:
                self._pending_submission_exec_id = execution_id
            return output
        await self.workspace.emit(
            self.id, tools.PythonExecCompletedEvent(execution_id, output, submission=False)
        )
        return output

    def _nested_observer(self, depth: int):
        action_started = False

        async def observe(code: str, execute: Execution) -> str | FinalOutput:
            nonlocal action_started
            matched = self._take_nested_action(code)
            if matched:
                action_started = True
            is_setup = not action_started
            token = tools.RUN_DEPTH.set(depth)
            try:
                return await execute(None, setup=is_setup)
            finally:
                tools.RUN_DEPTH.reset(token)

        return observe

    def _has_active_nested(self) -> bool:
        with self.registration:
            return bool(self._nested_interpreters)

    def __call__(self) -> _AbortableInterpreter:
        with self.registration:
            if self.cancelled:
                raise CodeInterpreterError("Turn cancelled")
            if self._root_interpreter is None:
                interpreter = self.workspace.interpreter_factory(
                    on_execution=self.observe_execution,
                    on_timeout=self._abort_nested_on_timeout,
                )
                self._root_interpreter = interpreter
                return interpreter
            next_depth = tools.RUN_DEPTH.get() + 1
            if next_depth > self.workspace.settings.rlm_max_depth:
                raise CodeExecutionError("Maximum nested RLM depth reached")
            self.workspace.telemetry.child_rlms += 1
            nested_ref: list[_AbortableInterpreter] = []

            def remove_nested() -> None:
                if nested_ref:
                    with self.registration:
                        if nested_ref[0] in self._nested_interpreters:
                            self._nested_interpreters.remove(nested_ref[0])

            interpreter = self.workspace.interpreter_factory(
                on_execution=self._nested_observer(next_depth),
                on_close=remove_nested,
            )
            nested_ref.append(interpreter)
            self._nested_interpreters.append(interpreter)
            return interpreter

    def _wrapped_tools(self) -> list[dspy.Tool]:
        workspace = self.workspace
        skill_tools = [
            tools.wrap_host_tool(
                tool,
                call_on_loop=self.call_on_loop,
                emit_sync=self.emit_sync,
                run_id=self.id,
            )
            for tool in workspace.tools_for_run
        ]
        session = [
            tools.wrap_host_tool(
                tool,
                call_on_loop=self.call_on_loop,
                emit_sync=self.emit_sync,
                run_id=self.id,
                root_only=True,
                is_nested=self._has_active_nested,
            )
            for tool in workspace.session_tools
        ]
        return [*skill_tools, *session]

    def invoke(self) -> dspy.Prediction:
        workspace = self.workspace
        with (
            trace_context(tags={"fleet.run_id": workspace.run_id}),
            trace_span(
                "fleet.rlm.run",
                root=bool(workspace.settings.mlflow_tracking_uri),
                span_type="AGENT",
                attributes={
                    "fleet.root_run_id": workspace.run_id,
                    "fleet.run_id": self.id,
                    "fleet.parent_run_id": "",
                    "fleet.depth": 0,
                },
            ) as span,
            dspy.context(
                lm=workspace.root_lm,
                interpreter_factory=self,
                adapter=workspace.adapter,
            ),
        ):
            _trace_rlm_request(span, workspace.run_id, workspace.inputs.task)
            run_tools = self._wrapped_tools()
            program_ctx = (
                scoped_program(workspace.program, run_tools)
                if workspace.program is not None
                else nullcontext(
                    build_program(
                        workspace.settings,
                        run_tools,
                        sub_lm=workspace.sub_lm,
                        optimized_state=workspace.optimized_state,
                    )
                )
            )
            with program_ctx as program:
                observer = _RunObserver(self, program.generate_action, program.extract)
                with (
                    dspy.context(callbacks=[observer, *dspy.settings.callbacks]),
                    _observe_workspace(workspace.activity, workspace.sub_lm, workspace.selection),
                ):
                    prediction = program(
                        task=workspace.inputs.task,
                        files_manifest=workspace.inputs.files_manifest,
                        memories=workspace.inputs.memories,
                        active_skills=workspace.active_skills,
                        prior_turns=list(workspace.inputs.prior_turns),
                        project_instructions=workspace.inputs.project_instructions,
                    )
            if span is not None and not bounded_capture():
                record(span.set_outputs, {"answer": prediction.answer})
            return prediction

    async def _cancel_and_cleanup(self, worker: asyncio.Future[dspy.Prediction]) -> None:
        with self.registration:
            self.cancelled = True
            pending = list(self._pending_futures)
            root = self._root_interpreter
        for future in pending:
            future.cancel()
        try:
            # Abort and settle nested interpreters BEFORE root so DSPy's _NestedInterpreter
            # delivers its error before session.close() runs.
            errors = await self._abort_nested()
            if root is not None:
                root_result = await asyncio.gather(root.abort(), return_exceptions=True)
                errors.extend(e for e in root_result if isinstance(e, Exception))
        finally:
            await asyncio.gather(worker, return_exceptions=True)
        if errors:
            raise ExceptionGroup("RLM worker cleanup failed", errors) from None

    async def _finish_submission(self, result: dspy.Prediction) -> None:
        pending_id = self._take_pending_submission()
        answer = result.answer or ""
        if not answer.strip():
            if pending_id is not None:
                await self.workspace.emit(
                    self.id,
                    tools.PythonExecFailedEvent(
                        pending_id, "The model did not produce a final answer"
                    ),
                )
            require_answer(answer)
        if pending_id is not None:
            payload = {
                "answer": _redact_data_uris(answer),
                "artifact_paths": [_redact_data_uris(path) for path in result.artifact_paths],
            }
            await self.workspace.emit(
                self.id,
                tools.PythonExecCompletedEvent(pending_id, payload, submission=True),
            )

    async def run(self) -> dspy.Prediction:
        workspace = self.workspace
        workspace.telemetry.started_at = monotonic()
        await workspace.emit(self.id, tools.RunStartedEvent("workspace"))
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="fleet-rlm")
        worker = self._loop.run_in_executor(executor, copy_context().run, self.invoke)
        try:
            result = await asyncio.shield(worker)
        except asyncio.CancelledError:
            await self._cancel_and_cleanup(worker)
            raise
        except Exception:
            if (pending_id := self._take_pending_submission()) is not None:
                await workspace.emit(
                    self.id, tools.PythonExecFailedEvent(pending_id, "Python execution failed")
                )
            raise
        finally:
            executor.shutdown(wait=False)
            if workspace.telemetry.started_at is not None:
                workspace.telemetry.elapsed_ms = round(
                    (monotonic() - workspace.telemetry.started_at) * 1000
                )
        await self._finish_submission(result)
        workspace.telemetry.record_completion(result)
        await workspace.emit(self.id, tools.RunResultEvent(result.answer))
        return result


async def run_workspace_task(workspace: Workspace) -> dspy.Prediction:
    return await _Run(workspace, asyncio.get_running_loop()).run()
