"""Execute one workspace turn with isolated child interpreters."""

import asyncio
import json
from collections.abc import Awaitable, Callable, Generator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from contextvars import copy_context
from dataclasses import KW_ONLY, dataclass, field, replace
from itertools import count
from threading import Lock
from time import monotonic
from typing import Any, Literal, Protocol
from uuid import uuid4

import dspy
import mlflow
from dspy.primitives.code_interpreter import CodeExecutionError, CodeInterpreterError, FinalOutput
from dspy.primitives.sandbox_guest import CALL_TOOL
from dspy.utils.callback import BaseCallback
from mlflow.entities import LiveSpan

from . import tools
from .activity import RunActivity
from .config import Settings
from .dispatch import ModelCallBudget, budgeted_model
from .rlm import (
    DelegationBudget,
    TurnTelemetry,
    WorkspaceAdapter,
    bound_history,
    build_program,
    child_output,
    invoke_workspace,
    require_answer,
)
from .skills import SkillSelection, render_active_skills
from .tracing import bounded_capture, record, trace_context
from .tracing import span as trace_span

Execution = Callable[[Callable[[str], Awaitable[None]] | None], Awaitable[str | FinalOutput]]


class _AbortableInterpreter(Protocol):
    async def abort(self) -> None:
        raise NotImplementedError


class _ActionCapture(BaseCallback):
    """Capture the native DSPy action before its Python cell starts."""

    action: dspy.Prediction | None = None

    def __init__(self, activity: RunActivity | None):
        self.activity = activity
        self.row_id: str | None = None

    def on_module_end(self, call_id, outputs, exception=None):
        if exception is None:
            self.action = outputs
            self.row_id = self.activity.prediction_row(call_id) if self.activity else None

    def evidence(self, **python: object) -> None:
        if self.activity is not None:
            self.activity.evidence(self.row_id, python=python)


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
            for skill in selection.active_skills:
                activity.protect_text(skill.body)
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
    history: dspy.History | None = None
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
    adapter: dspy.Adapter | None = None
    budget: ModelCallBudget | None = None
    host_tools: Mapping[str, Callable | dspy.Tool] = field(default_factory=dict)
    selection: SkillSelection | None = None
    session_tools: Sequence[dspy.Tool] = ()
    opened_files: Mapping | None = None
    optimized_state: dict[str, Any] | None = None
    callbacks: tools.ChildCallbacks | None = None
    activity: RunActivity | None = None
    telemetry: TurnTelemetry = field(default_factory=TurnTelemetry)
    tool_skills: Mapping[str, str] | None = None
    validate_action: Callable[[str], None] = lambda _code: None
    web_progress: tools.WebProgress = field(init=False, default_factory=tools.WebProgress)
    delegation: DelegationBudget = field(init=False)
    tools_for_run: list[dspy.Tool] = field(init=False, default_factory=list)
    active_skills: str = field(init=False, default="")

    def __post_init__(self):
        self.delegation = DelegationBudget(self.settings.rlm_max_llm_calls)
        self.root_lm = budgeted_model(self.root_lm, self.budget, "action")
        self.sub_lm = budgeted_model(self.sub_lm, self.budget, "submodel")
        if self.adapter is None:
            self.adapter = dspy.settings.adapter or WorkspaceAdapter()
        if self.selection:
            self.active_skills = render_active_skills(self.selection.active_skills)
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
        self.action = _ActionCapture(workspace.activity)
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

    async def lifecycle[T](self, callback: Callable[..., Awaitable[T]], *args) -> T:
        try:
            return await callback(*args)
        except Exception as error:
            raise CodeInterpreterError("Child lifecycle callback failed") from error

    async def child(
        self,
        child_prompt: str,
        kind: Literal["subagent", "llm_query"],
        work: Callable[[str], Awaitable[tuple[Any, str]]],
    ) -> Any:
        workspace = self.workspace
        run_info = tools.ChildRun(str(uuid4()), self.id, self.depth + 1, kind, child_prompt)
        if workspace.callbacks is not None:
            persisted_id = await self.lifecycle(workspace.callbacks.on_child_start, run_info)
            if persisted_id is not None:
                run_info = replace(run_info, id=str(persisted_id))

        status: tools.ChildStatus = "failed"
        answer = None
        error_text = None
        try:
            await workspace.emit(self.id, tools.SubagentStartedEvent(run_info))
            with (
                workspace.activity.without_models()
                if workspace.activity is not None
                else nullcontext()
            ):
                value, answer = await work(run_info.id)
            status = "completed"
        except asyncio.CancelledError:
            status = "cancelled"
            raise
        except Exception as error:
            error_text = f"{kind} failed ({type(error).__name__})"
            raise
        finally:
            if workspace.callbacks is not None:
                await self.lifecycle(
                    workspace.callbacks.on_child_finish,
                    run_info,
                    status,
                    answer,
                    error_text,
                )
            if error_text is not None:
                await workspace.emit(self.id, tools.SubagentFailedEvent(run_info.id, error_text))
        await workspace.emit(self.id, tools.SubagentCompletedEvent(run_info.id))
        return value

    async def delegate(self, task: str) -> dict:
        self.workspace.delegation.child(
            self.depth, self.workspace.settings.rlm_max_depth, self.workspace.telemetry
        )

        async def work(child_id: str) -> tuple[dict, str]:
            result = await _Run(self.workspace, task, child_id, self.depth + 1, self.id).run()
            return child_output(result), result.answer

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
        invoke = tools.observe_skill_tool(
            workspace.activity, self.depth, workspace.tool_skills, tool_name, invoke
        )
        if tool_name in ("web_search", "web_open") and any(
            t.name == tool_name for t in workspace.tools_for_run
        ):
            arguments = kwargs.get("arguments", {}) if name == CALL_TOOL else kwargs
            parameter = "query" if tool_name == "web_search" else "url"
            target = arguments.get(parameter, args[0] if args else None)
            return await workspace.web_progress.invoke(
                workspace.emit, self.id, tool_name, target, invoke
            )
        query_count, argument = workspace.delegation.observe(
            name, args, kwargs, workspace.telemetry
        )
        if name not in {"llm_query", "llm_query_batched"}:
            return await invoke()
        batched = name == "llm_query_batched"
        query = argument if isinstance(argument, str) else json.dumps(argument)

        async def work(child_id: str) -> tuple[Any, str]:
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
            return value, answer

        return await self.child(query[: workspace.settings.rlm_max_output_chars], "llm_query", work)

    async def observe_execution(self, _code: str, execute: Execution) -> str | FinalOutput:
        current, self.action.action = self.action.action, None
        if current is None:
            return await execute(None)  # DSPy's interpreter setup and input injection.
        if self.depth == 0:
            self.workspace.telemetry.root_actions += 1
        execution_id = next(self.executions)
        self.action.evidence(action=execution_id, code=current.code, status="running")
        await self.workspace.emit(self.id, tools.PythonExecStartedEvent(execution_id, current.code))
        try:
            self.workspace.validate_action(current.code)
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
            self.action.evidence(action=execution_id, code=current.code, error=message)
            await self.workspace.emit(self.id, tools.PythonExecFailedEvent(execution_id, message))
            raise
        submitted = isinstance(output, FinalOutput)
        result = output.output if submitted else output
        self.action.evidence(
            action=execution_id, code=current.code, result=result, submission=submitted
        )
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
            program = build_program(
                workspace.settings,
                [
                    *workspace.tools_for_run,
                    tools.delegation_tool(self.delegate),
                    *(workspace.session_tools if self.depth == 0 else ()),
                ],
                sub_lm=workspace.sub_lm,
                optimized_state=workspace.optimized_state,
            )
            workspace.web_progress.attach(program, workspace.tools_for_run)
            program.generate_action.callbacks.append(self.action)
            with _observe_workspace(
                workspace.activity, self.depth, workspace.sub_lm, workspace.selection
            ):
                prediction = invoke_workspace(
                    program,
                    self.prompt,
                    settings=workspace.settings,
                    opened_files=None if self.depth else workspace.opened_files,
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
                    history=workspace.inputs.history if self.depth == 0 else None,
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
        result.history = bound_history(
            result.history,
            workspace.settings.history_max_turns,
            workspace.settings.history_max_chars,
        )
        return result


async def run_workspace_task(workspace: Workspace) -> dspy.Prediction:
    return await _Run(workspace, workspace.inputs.task, workspace.run_id).run()
