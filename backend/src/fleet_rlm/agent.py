"""Execute one workspace turn on DSPy 3.5.1's public RLM and callback APIs."""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine, Generator, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager, nullcontext, suppress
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
    build_program,
    default_agent_adapter,
    require_answer,
    scoped_program,
)
from .skills import SkillSelection, render_active_skills
from .tracing import bounded_capture, record, redact_data_uris, trace_context
from .tracing import payload as trace_payload
from .tracing import span as trace_span

_LOG = logging.getLogger(__name__)


def _part_preview(part: Any) -> str:
    if isinstance(part, TextPart):
        return redact_data_uris(part.text)
    if isinstance(part, ImagePart):
        return f"[dspy.Image ({part.media_type})]" if part.media_type else "[dspy.Image]"
    if isinstance(part, AudioPart):
        return f"[dspy.Audio ({part.media_type})]" if part.media_type else "[dspy.Audio]"
    if isinstance(part, DocumentPart):
        return f"[dspy.File ({part.media_type})]" if part.media_type else "[dspy.File]"
    return f"[{type(part).__name__}]"


def _prompt_preview(prompt: Any, limit: int) -> str:
    if isinstance(prompt, str):
        return redact_data_uris(prompt)[:limit]
    if isinstance(prompt, Request):
        pieces = [_part_preview(part) for msg in prompt.messages for part in msg.parts]
        return " ".join(piece for piece in pieces if piece)[:limit]
    return redact_data_uris(str(prompt))[:limit]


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
        record(span.set_inputs, trace_payload({"task": prompt}, bounded=False))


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


def _is_bootstrap_cell(code: str, variables: Mapping[str, Any]) -> bool:
    """Recognize DSPy 3.5.1 SandboxSession and wire-input setup cells before the first action."""
    if "__dspy_spec" in variables:
        return True
    stripped = code.strip()
    if not variables and stripped == "import dspy":
        return True
    if len(variables) == 1:
        (var_name,) = variables
        if var_name.startswith("_raw_"):
            target = var_name.removeprefix("_raw_")
            return stripped in {
                f"{target} = {var_name}",
                f'{target} = __dspy_values.decode(__import__("json").loads({var_name}))',
            }
    return False


_MISSING_ANSWER = object()


def _submitted_answer(submission: Any) -> Any:
    """Extract the root WorkspaceTask answer from plain or DSPy wire-enveloped submissions.

    WorkspaceTask.answer intentionally stays bare `str` on dspy==3.5.1 because
    dspy.adapters.utils.parse_value only skips json_repair.loads when `annotation is str`;
    any `str` subclass breaks numeric, quoted, JSON, or bracketed markdown answers.
    """
    if not isinstance(submission, Mapping) or "answer" not in submission:
        return _MISSING_ANSWER
    answer = submission["answer"]
    if (
        isinstance(answer, Mapping)
        and answer.keys() == {"__dspy__", "session", "value"}
        and answer["__dspy__"] == "wire"
    ):
        return answer["value"]
    return answer


def _validate_root_submission(output: FinalOutput) -> None:
    submitted = _submitted_answer(output.output)
    if submitted is _MISSING_ANSWER:
        return
    if submitted is None or (isinstance(submitted, str) and not submitted.strip()):
        raise CodeExecutionError("SUBMIT requires a nonempty answer. Submit the answer text.")


def _drain_orphaned_worker(done: asyncio.Future[Any]) -> None:
    if not done.cancelled():
        with suppress(BaseException):
            done.exception()


class _RunObserver(BaseCallback):
    """Observe root RLM predictions, extract fallback, and direct llm_query calls."""

    def __init__(self, run: "_Run", action_predictor: Any, extract_predictor: Any) -> None:
        self._run = run
        self._action_predictor = action_predictor
        self._extract_predictor = extract_predictor
        self._lock = Lock()
        self._root_calls: dict[str, str] = {}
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
        if kind == "extract":
            self._run.mark_extract_used()
        self._run.flush_rejected_submission()

    def on_module_end(
        self, call_id: str, outputs: Any | None, exception: BaseException | None = None
    ) -> None:
        with self._lock:
            kind = self._root_calls.pop(call_id, None)
        if kind == "action" and exception is None:
            self._run.set_action(outputs)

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
    defer_owned_lms: Callable[[asyncio.Future[Any]], None] | None = None
    on_orphan_worker: Callable[[asyncio.Future[Any]], int] | None = None
    adapter: dspy.Adapter = field(init=False)
    tools_for_run: list[dspy.Tool] = field(init=False, default_factory=list)
    active_skills: str = field(init=False, default="")

    def __post_init__(self):
        ensure_media_types()
        self.adapter = dspy.settings.adapter or default_agent_adapter()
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
        self._pending_submission_exec_id: int | None = None
        self._used_extract = False
        self.executions = count(1)
        self.execution_instructions = getattr(
            workspace.interpreter_factory, "execution_instructions", ""
        )

    def __deepcopy__(self, _memo: dict[int, Any]) -> "_Run":
        return self

    def mark_extract_used(self) -> None:
        with self.registration:
            self._used_extract = True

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

    async def observe_execution(
        self, _code: str, _variables: Mapping[str, Any], execute: Execution
    ) -> str | FinalOutput:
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
            if isinstance(output, FinalOutput):
                _validate_root_submission(output)
        except Exception as error:
            if isinstance(error, (CodeExecutionError, SyntaxError)):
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

        async def observe(
            code: str, variables: Mapping[str, Any], execute: Execution
        ) -> str | FinalOutput:
            nonlocal action_started
            if not action_started and _is_bootstrap_cell(code, variables):
                is_setup = True
            else:
                action_started = True
                is_setup = False
            token = tools.RUN_DEPTH.set(depth)
            try:
                return await execute(None, setup=is_setup)
            finally:
                tools.RUN_DEPTH.reset(token)

        return observe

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

            blocked_tools = frozenset(str(tool.name) for tool in self.workspace.session_tools)
            interpreter = self.workspace.interpreter_factory(
                on_execution=self._nested_observer(next_depth),
                on_close=remove_nested,
                blocked_tools=blocked_tools,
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
                        interpreter_factory=self,
                    )
            if span is not None and not bounded_capture():
                record(
                    span.set_outputs, trace_payload({"answer": prediction.answer}, bounded=False)
                )
            return prediction

    def _detach_orphaned_worker(
        self, worker: asyncio.Future[dspy.Prediction], grace: float
    ) -> None:
        worker.add_done_callback(_drain_orphaned_worker)
        if self.workspace.defer_owned_lms is not None:
            # Hand off close ownership so request-scoped LMs are not closed mid-recv().
            self.workspace.defer_owned_lms(worker)
        active_orphans = (
            self.workspace.on_orphan_worker(worker)
            if self.workspace.on_orphan_worker is not None
            else 1
        )
        _LOG.warning(
            "orphaned_turn_worker run_id=%s active_orphans=%d grace_seconds=%.1f",
            self.id,
            active_orphans,
            grace,
        )

    async def _await_worker_or_orphan(
        self, worker: asyncio.Future[dspy.Prediction], *, skip_wait: bool = False
    ) -> None:
        grace = self.workspace.settings.turn_cancel_grace_seconds
        try:
            if not skip_wait:
                done, _ = await asyncio.wait({worker}, timeout=grace)
                if done:
                    _drain_orphaned_worker(worker)
        finally:
            if not worker.done():
                self._detach_orphaned_worker(worker, grace)

    @staticmethod
    async def _shielded_abort(
        interpreters: Sequence[_AbortableInterpreter],
    ) -> tuple[list[Exception], bool]:
        if not interpreters:
            return [], False

        async def _abort_all() -> list[Any]:
            return await asyncio.gather(
                *(interp.abort() for interp in interpreters), return_exceptions=True
            )

        task = asyncio.create_task(_abort_all())
        cancelled = False
        while not task.done():
            try:
                await asyncio.wait({task})
            except asyncio.CancelledError:
                cancelled = True
        return [error for error in task.result() if isinstance(error, Exception)], cancelled

    async def _cancel_and_cleanup(self, worker: asyncio.Future[dspy.Prediction]) -> None:
        with self.registration:
            self.cancelled = True
            pending = list(self._pending_futures)
            nested = list(self._nested_interpreters)
            self._nested_interpreters.clear()
            root = self._root_interpreter
        for future in pending:
            future.cancel()
        errors: list[Exception] = []
        interrupted = False
        try:
            # Abort and settle nested interpreters BEFORE root so DSPy's _NestedInterpreter
            # delivers its error before session.close() runs.
            nested_errors, nested_cancelled = await self._shielded_abort(nested)
            errors.extend(nested_errors)
            interrupted = interrupted or nested_cancelled
        finally:
            if root is not None:
                root_errors, root_cancelled = await self._shielded_abort((root,))
                errors.extend(root_errors)
                interrupted = interrupted or root_cancelled
            try:
                await self._await_worker_or_orphan(worker, skip_wait=interrupted)
            finally:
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
                "answer": redact_data_uris(answer),
                "artifact_paths": [redact_data_uris(path) for path in result.artifact_paths],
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
            await asyncio.wait({worker})
            result = worker.result()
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
        workspace.telemetry.record_completion(result, used_extract=self._used_extract)
        await workspace.emit(self.id, tools.RunResultEvent(result.answer))
        return result


async def run_workspace_task(workspace: Workspace) -> dspy.Prediction:
    return await _Run(workspace, asyncio.get_running_loop()).run()
