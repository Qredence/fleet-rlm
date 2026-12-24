"""Score the workspace agent on dataset cases, through the code that runs chat turns."""

import asyncio
from collections.abc import Callable, Coroutine, Generator, Mapping
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass, field
from threading import Thread
from typing import Any, NoReturn, cast
from uuid import uuid4

import dspy
from dspy import AdapterParseError

from .. import agent, interpreter, rlm, skills, workspace_files
from ..config import Settings
from ..skills import SkillDefinition
from .recorded_web import CaseTelemetry, RecordedWeb

type Run = Callable[[Coroutine[Any, Any, dspy.Prediction]], dspy.Prediction]


@dataclass(frozen=True, slots=True)
class AgentCase:
    """What one case puts in the workspace before the agent starts."""

    files: Mapping[str, bytes] = field(default_factory=dict, repr=False)
    web: Mapping[str, Any] = field(default_factory=dict, repr=False)
    skills: tuple[SkillDefinition, ...] = field(default=(), repr=False)
    memories: list[str] = field(default_factory=list)
    prior_turns: list[dict[str, str]] = field(default_factory=list)
    project_instructions: str = ""


@contextmanager
def case_loop() -> Generator[Run]:
    """One event loop for the cases DSPy starts from its own threads.

    Leaving cancels the cases still running and waits until their sandboxes are gone.
    """
    ready: Future[asyncio.AbstractEventLoop] = Future()
    release: Future[None] = Future()

    async def serve() -> None:
        ready.set_result(asyncio.get_running_loop())
        await asyncio.wrap_future(release)

    def run(case: Coroutine[Any, Any, dspy.Prediction]) -> dspy.Prediction:
        if release.done():
            case.close()
            raise RuntimeError("The run is stopping")
        return asyncio.run_coroutine_threadsafe(case, loop).result()

    thread = Thread(target=lambda: asyncio.run(serve()), name="fleet-cases")
    thread.start()
    loop = ready.result()
    try:
        yield run
    finally:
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
            solve(settings, sub_lm, program, task, cases[case_id])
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
    settings: Settings, sub_lm: dspy.BaseLM, program: dspy.RLM, task: str, case: AgentCase
) -> dspy.Prediction:
    """Run one case as a chat turn, in a sandbox of its own."""
    timeout = settings.daytona_exec_timeout_seconds
    telemetry = CaseTelemetry()
    web = RecordedWeb(case.web, telemetry)
    async with (
        interpreter.make_daytona_client(settings) as daytona,
        interpreter.ephemeral_sandbox(daytona, settings) as sandbox,
    ):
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
