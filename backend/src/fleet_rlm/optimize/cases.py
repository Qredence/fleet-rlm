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
) -> None:
    try:
        asyncio.run(serve())
    except BaseException as error:
        if not ready.done():
            ready.set_exception(error)
            return
        raise


def _schedule_case(
    loop: asyncio.AbstractEventLoop,
    coro: Coroutine[Any, Any, dspy.Prediction],
) -> Future[dspy.Prediction]:
    try:
        return asyncio.run_coroutine_threadsafe(coro, loop)
    except RuntimeError:
        coro.close()
        raise


@contextmanager
def case_loop(settings: Settings) -> Generator[Run]:
    """One event loop and shared Daytona client for the cases DSPy starts from its own threads.

    Leaving cancels the cases still running, waits until their sandboxes are gone, and closes
    the shared client.
    """
    ready: Future[asyncio.AbstractEventLoop] = Future()
    release: Future[None] = Future()
    submit_lock = Lock()
    shared_daytona: interpreter.AsyncDaytona | None = None
    daytona_lock: asyncio.Lock | None = None
    client_stack: AsyncExitStack | None = None
    stopping = False

    async def get_daytona() -> interpreter.AsyncDaytona:
        nonlocal shared_daytona
        assert daytona_lock is not None and client_stack is not None
        async with daytona_lock:
            if stopping or release.done():
                raise RuntimeError("The run is stopping")
            if shared_daytona is None:
                shared_daytona = await client_stack.enter_async_context(
                    interpreter.make_daytona_client(settings)
                )
            return shared_daytona

    async def run_case(case: CaseRunner) -> dspy.Prediction:
        if stopping or release.done():
            raise RuntimeError("The run is stopping")
        return await case(await get_daytona())

    async def serve() -> None:
        nonlocal client_stack, daytona_lock, stopping
        async with AsyncExitStack() as stack:
            client_stack = stack
            daytona_lock = asyncio.Lock()
            ready.set_result(asyncio.get_running_loop())
            try:
                await asyncio.wrap_future(release)
            finally:
                with submit_lock:
                    stopping = True
                await asyncio.sleep(0)
                await _cancel_pending()

    thread = Thread(target=_run_case_loop, args=(serve, ready), name="fleet-cases")
    thread.start()
    try:
        loop = ready.result()

        def run(case: CaseRunner) -> dspy.Prediction:
            with submit_lock:
                if stopping or release.done():
                    raise RuntimeError("The run is stopping")
                future = _schedule_case(loop, run_case(case))
            return future.result()

        yield run
    finally:
        with submit_lock:
            stopping = True
            if not release.done():
                release.set_result(None)
        thread.join()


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
