"""Score the workspace agent on dataset cases, through the code that runs chat turns."""

import asyncio
from collections.abc import Callable, Coroutine, Generator, Mapping
from concurrent.futures import Future
from contextlib import AsyncExitStack, contextmanager
from dataclasses import dataclass, field
from threading import Lock, Thread
from typing import Any, NoReturn, cast
from uuid import uuid4

import dspy
from dspy import AdapterParseError

from .. import agent, interpreter, rlm, skills, workspace_files
from ..config import Settings
from ..skills import SkillDefinition
from .recorded_web import CaseTelemetry, RecordedWeb

type CaseRunner = Callable[[interpreter.AsyncDaytona], Coroutine[Any, Any, dspy.Prediction]]
type Run = Callable[[CaseRunner], dspy.Prediction]

_UNSET: Any = object()


@dataclass(frozen=True, slots=True)
class AgentCase:
    """What one case puts in the workspace before the agent starts."""

    files: Mapping[str, bytes] = field(default_factory=dict, repr=False)
    web: Mapping[str, Any] = field(default_factory=dict, repr=False)
    skills: tuple[SkillDefinition, ...] = field(default=(), repr=False)
    memories: list[str] = field(default_factory=list)
    prior_turns: list[dict[str, str]] = field(default_factory=list)
    project_instructions: str = ""


async def _cancel_pending() -> None:
    current = asyncio.current_task()
    pending = [task for task in asyncio.all_tasks() if task is not current]
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


def _run_case_loop(
    serve: Callable[[], Coroutine[Any, Any, None]],
    ready: Future[asyncio.AbstractEventLoop],
    teardown_errors: list[Exception],
) -> None:
    try:
        asyncio.run(serve())
    except Exception as error:
        if not ready.done():
            ready.set_exception(error)
            return
        teardown_errors.append(error)
    finally:
        if not ready.done():
            ready.set_exception(RuntimeError("Case loop exited before startup"))


def _schedule_case(
    loop: asyncio.AbstractEventLoop,
    coro: Coroutine[Any, Any, dspy.Prediction],
) -> Future[dspy.Prediction]:
    try:
        return asyncio.run_coroutine_threadsafe(coro, loop)
    except RuntimeError:
        coro.close()
        raise


class _CaseLoop:
    """Thread-safe shared event loop and lazy Daytona client for dataset cases."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.ready: Future[asyncio.AbstractEventLoop] = Future()
        self.release: Future[None] = Future()
        self.submit_lock = Lock()
        self.shared_daytona: interpreter.AsyncDaytona | None = None
        self.daytona_lock: asyncio.Lock | None = None
        self.client_stack: AsyncExitStack | None = None
        self.stopping = False
        self.teardown_errors: list[Exception] = []

    def stop(self) -> None:
        with self.submit_lock:
            self.stopping = True
            if not self.release.done():
                self.release.set_result(None)

    def _ensure_active(self) -> None:
        if self.stopping or self.release.done():
            raise RuntimeError("The run is stopping")

    async def get_daytona(self) -> interpreter.AsyncDaytona:
        assert self.daytona_lock is not None and self.client_stack is not None
        async with self.daytona_lock:
            self._ensure_active()
            if self.shared_daytona is None:
                self.shared_daytona = await self.client_stack.enter_async_context(
                    interpreter.make_daytona_client(self.settings)
                )
            return self.shared_daytona

    async def run_case(self, case: CaseRunner) -> dspy.Prediction:
        self._ensure_active()
        return await case(await self.get_daytona())

    async def serve(self) -> None:
        async with AsyncExitStack() as stack:
            self.client_stack = stack
            self.daytona_lock = asyncio.Lock()
            self.ready.set_result(asyncio.get_running_loop())
            try:
                await asyncio.wrap_future(self.release)
            finally:
                self.stop()
                await asyncio.sleep(0)
                await _cancel_pending()

    def submit(self, loop: asyncio.AbstractEventLoop, case: CaseRunner) -> dspy.Prediction:
        with self.submit_lock:
            self._ensure_active()
            future = _schedule_case(loop, self.run_case(case))
        return future.result()


@contextmanager
def case_loop(settings: Settings) -> Generator[Run]:
    """One event loop and shared Daytona client for the cases DSPy starts from its own threads.

    Leaving cancels the cases still running, waits until their sandboxes are gone, and closes
    the shared client.
    """
    state = _CaseLoop(settings)
    thread = Thread(
        target=_run_case_loop,
        args=(state.serve, state.ready, state.teardown_errors),
        name="fleet-cases",
    )
    thread.start()
    completed = False
    try:
        loop = state.ready.result()
        yield lambda case: state.submit(loop, case)
        completed = True
    finally:
        state.stop()
        thread.join()
        if completed and state.teardown_errors:
            raise state.teardown_errors[0]


class _ExecutionRules:
    """DSPy reads the interpreter's rules when it builds a program. Each run brings its own."""

    execution_instructions = interpreter.DaytonaCodeInterpreter.execution_instructions

    def __call__(self) -> NoReturn:
        raise RuntimeError("Each case runs in its own sandbox")


class AgentCases(dspy.Module):
    """The agent as one DSPy program, so Evaluate scores it and GEPA rewrites its prompts."""

    def __init__(
        self,
        settings: Settings,
        sub_lm: dspy.BaseLM,
        cases: Mapping[str, AgentCase],
        run: Run,
        state: dict[str, Any] | None = None,
    ) -> None:
        super().__init__()
        with dspy.context(interpreter_factory=_ExecutionRules()):
            self.rlm = rlm.build_program(settings, [], sub_lm=sub_lm, optimized_state=state)
        # GEPA copies the program for each candidate. A function is shared by the copies.
        self._solve = lambda program, task, case_id: run(
            lambda daytona: solve(settings, sub_lm, program, task, cases[case_id], daytona=daytona)
        )

    def forward(self, task: str, case_id: str) -> dspy.Prediction:
        try:
            return self._solve(self.rlm, task, case_id)
        except AdapterParseError as error:
            # Each run derives its own signature. GEPA looks for the one this program declares.
            fields = cast(type[dspy.Signature], error.signature).output_fields
            predictor = self.rlm.generate_action if "code" in fields else self.rlm.extract
            error.signature = cast(dspy.Signature, predictor.signature)
            raise


async def _ignore(*_: object) -> None:
    """Chat streams these events to the browser. A case has nobody watching."""


async def solve(
    settings: Settings,
    sub_lm: dspy.BaseLM,
    program: dspy.RLM,
    task: str,
    case: AgentCase,
    *,
    daytona: Any = _UNSET,
) -> dspy.Prediction:
    """Run one case as a chat turn, in a sandbox of its own."""
    timeout = settings.daytona_exec_timeout_seconds
    telemetry = CaseTelemetry()
    web = RecordedWeb(case.web, telemetry)
    async with AsyncExitStack() as stack:
        client = (
            await stack.enter_async_context(interpreter.make_daytona_client(settings))
            if daytona is _UNSET
            else daytona
        )
        sandbox = await stack.enter_async_context(interpreter.ephemeral_sandbox(client, settings))
        manifest = await workspace_files.stage_workspace_bytes(sandbox, case.files, timeout=timeout)
        workspace = agent.Workspace(
            settings,
            inputs=agent.WorkspaceInputs(
                task, manifest, case.memories, case.prior_turns, case.project_instructions
            ),
            root_lm=dspy.settings.lm,
            sub_lm=sub_lm,
            run_id=str(uuid4()),
            emit=_ignore,
            interpreter_factory=interpreter.make_interpreter_factory(
                sandbox, settings, asyncio.get_running_loop()
            ),
            host_tools={"web_search": web.web_search, "web_open": web.web_open},
            selection=skills.build_selection(case.skills, pins=case.skills),
            skill_dirs=await workspace_files.stage_bundled_skill_files(
                sandbox, case.skills, timeout=timeout
            ),
            program=program,
            telemetry=telemetry,
        )
        result = await agent.run_workspace_task(workspace)
        artifacts = await workspace_files.collect_workspace_artifacts(
            sandbox, {}, settings=settings
        )
    return dspy.Prediction(
        answer=result.answer,
        artifact_paths=result.artifact_paths,
        artifacts=artifacts,
        telemetry=telemetry,
    )
