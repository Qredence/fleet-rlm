"""Execute and durably publish an admitted chat turn."""

import asyncio
import logging
from contextlib import AsyncExitStack
from dataclasses import dataclass, replace
from typing import Any

import dspy
import mlflow
from fastapi import BackgroundTasks
from mlflow.entities import LiveSpan
from sqlalchemy.exc import DataError, DBAPIError, StatementError

from fleet_rlm import agent, llm, memory, rlm, tools, ui_stream, workspace_files
from fleet_rlm import db as store
from fleet_rlm.accounts import open_daytona
from fleet_rlm.activity import RunActivity
from fleet_rlm.config import Settings
from fleet_rlm.http.models import effective_settings, open_chat_model, open_sub_lm
from fleet_rlm.http.publication import result_path
from fleet_rlm.http.turn.memories import (
    consolidate_turn,
    memory_context,
    record_memory_evidence,
    retrieve_turn_memories,
)
from fleet_rlm.http.turn.project_files import ProjectFiles
from fleet_rlm.http.turn.routing import record_skill_route, route_turn_skills
from fleet_rlm.http.turn.state import Turn, finish_turn, trace_link, turn_failure_message
from fleet_rlm.http.turn.workspace import (
    chat_sandbox,
    file_manifest,
    hydrate_workspace,
    published_manifest,
    retain_inline_documents,
    session_tools,
    stage_turn_artifacts,
)
from fleet_rlm.interpreter import (
    WORKSPACE,
    AsyncDaytona,
    AsyncSandbox,
    discard_sandbox,
    make_interpreter_factory,
    sandbox_cleanup_failed,
)
from fleet_rlm.runtime import Runtime
from fleet_rlm.session_cleanup import sweep_objects
from fleet_rlm.skills import SkillSelection, load_host_tools, skill_read_tools
from fleet_rlm.tracing import model_option_secrets, preview, record
from fleet_rlm.tracing import span as workspace_span

_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class _Prepared:
    """The settings, history and restored sandbox the turn starts from."""

    settings: Settings
    versions: dict[store.ProgramName, store.JsonObject | None]
    session: store.Session
    prior_turns: list[dict[str, str]]
    sandbox: AsyncSandbox
    files: list[store.File]

    @property
    def manifest(self) -> list[dict]:
        return [file_manifest(file) for file in self.files]


@dataclass(frozen=True)
class _Routed:
    """The project files, Skills and memories chosen for the prompt."""

    selected_inputs: list[dict]
    selection: SkillSelection
    memories: list[store.Memory]
    procedures: list[store.Memory]
    task_memories: list[store.Memory]


@dataclass(frozen=True)
class _Answer:
    """An answer ready to commit. Its frames reach the browser only after the commit."""

    text: str
    artifacts: list[store.StagedFile]
    # Where the files that the model declared as results go in the thread's project.
    results: dict[str, str]
    memories: list[dict]
    frames: list[dict]
    # The transcript without the answer, kept for a commit that fails.
    draft: list[dict]


@dataclass(frozen=True)
class _Outcome:
    """How the turn ended. Only a completed turn has an answer."""

    status: store.TerminalStatus
    stage: str
    answer: _Answer | None = None
    error_type: str | None = None
    message: str | None = None
    timed_out: bool = False

    def unsaved(self, error: Exception | None = None) -> _Outcome:
        """The same turn after the database did not take its outcome."""
        return replace(
            self,
            status="failed",
            stage="turn.finalize",
            answer=None,
            error_type=type(error).__name__ if error is not None else None,
        )


def _being_cancelled() -> bool:
    task = asyncio.current_task()
    return task is not None and task.cancelling() > 0


class TurnExecution:
    def __init__(
        self,
        runtime: Runtime,
        turn: Turn,
        queue: asyncio.Queue[dict],
        background: BackgroundTasks,
        *,
        trace: LiveSpan | None,
    ):
        self.runtime = runtime
        self.turn = turn
        self.queue = queue
        self.background = background
        self.trace = trace
        self.root_id = str(turn.run_id)
        self.telemetry = rlm.TurnTelemetry()
        self.activity = RunActivity(secrets=(*runtime.settings.secrets(), *turn.account_keys))
        self.stream = ui_stream.UiStream(self.root_id, queue.put)
        self.activity_stream = ui_stream.ActivityStream(self.activity, self.stream)
        # How far the turn got. Only a turn that fails or stops reads these back.
        self.stage = "prepare"
        self.daytona: AsyncDaytona | None = None
        self.sandbox_id: str | None = None
        self.project: ProjectFiles | None = None
        self.primary_model: str | None = None

    @property
    def trace_id(self) -> str | None:
        return self.trace.trace_id if self.trace is not None else None

    def counters(self, ending: str) -> dict:
        return {
            "root_actions": self.telemetry.root_actions,
            "child_rlms": self.telemetry.child_rlms,
            "sub_lm_queries": self.telemetry.sub_lm_queries,
            "completion": self.telemetry.completion if ending == "completed" else ending,
        }

    def details(self, ending: str) -> dict:
        return {
            "runtime": "dspy.RLM" if self.telemetry.started_at is not None else None,
            **self.counters(ending),
            "elapsed_ms": self.telemetry.elapsed_ms,
            "trace_url": trace_link(
                self.runtime, self.trace_id, include_trace_link=self.turn.is_admin
            ),
        }

    async def prepare(self) -> _Prepared:
        await self.queue.put(self.stream.start())
        sessionmaker, turn = self.runtime.sessionmaker, self.turn
        effective = await effective_settings(self.runtime, turn.account, turn.settings_snapshot)
        # Read history after starting the run so it includes the previous completed turn.
        async with sessionmaker() as db:
            session = await db.get(store.Session, turn.session_id)
            if session is None or session.deleting:
                raise store.SessionNotFoundError(turn.session_id)
            versions = await store.active_versions(db, "agent", "skills")
        prior_turns = await store.get_session_prior_turns(
            sessionmaker,
            turn.session_id,
            max_turns=effective.history_max_turns,
            max_chars=effective.history_max_chars,
        )
        self.stage = "workspace.retain"
        await retain_inline_documents(self.runtime, turn)
        sandbox, files = await self.open_sandbox(session, effective)
        return _Prepared(effective, versions, session, prior_turns, sandbox, files)

    async def open_sandbox(
        self, session: store.Session, settings: Settings
    ) -> tuple[AsyncSandbox, list[store.File]]:
        self.stage = "sandbox.acquire"
        existing_sandbox_id = session.daytona_sandbox_id
        with (
            self.activity.step("sandbox") as (_, info),
            workspace_span("daytona.sandbox.acquire") as span,
        ):
            if self.daytona is None:
                raise RuntimeError("Daytona client must be initialized before acquiring a sandbox")
            sandbox = await chat_sandbox(
                self.runtime,
                session,
                settings,
                owner_run_id=self.turn.run_id,
                account=self.turn.account,
                daytona=self.daytona,
            )
            # The sandbox is discarded with this turn unless its files are restored.
            self.sandbox_id = self.turn.sandbox_for_cleanup = sandbox.id
            reused = sandbox.id == existing_sandbox_id
            info["reused"] = reused
            if span is not None:
                record(
                    span.set_attributes,
                    {"daytona.sandbox_id": sandbox.id, "daytona.sandbox.reused": reused},
                )
        self.stage = "workspace.hydrate"
        async with self.runtime.sessionmaker() as db:
            files = await store.list_session_files(db, self.turn.session_id)
        with workspace_span(
            "fleet.workspace.hydrate", attributes={"fleet.file_count": len(files)}
        ) as span:
            restored = await hydrate_workspace(
                self.runtime, sandbox, files, settings.daytona_exec_timeout_seconds, reused=reused
            )
            if span is not None:
                record(span.set_attribute, "fleet.restored_file_count", restored)
        self.turn.sandbox_for_cleanup = None
        return sandbox, files

    async def route(self, prepared: _Prepared, staged: AsyncExitStack) -> _Routed:
        settings = prepared.settings
        self.stage = "project.stage"
        self.project = ProjectFiles(
            self.runtime,
            self.turn,
            prepared.sandbox,
            staged,
            settings.daytona_exec_timeout_seconds,
            self.activity,
        )
        # Selected versions are verified in Daytona before the model sees the task.
        selected_inputs = await self.project.stage_selected()
        self.stage = "skills.route"
        with (
            self.activity.step("skill_route", pinned=bool(self.turn.pinned_skills)) as (
                row_id,
                info,
            ),
            workspace_span("fleet.skills.route") as span,
        ):
            with self.activity.models("decision", parent_id=row_id):
                selection = await route_turn_skills(
                    self.runtime,
                    settings,
                    self.turn,
                    prepared.prior_turns,
                    prepared.files,
                    selected_inputs,
                    prepared.versions.get("skills"),
                )
            skill_names = [skill.name for skill in selection.active_skills]
            info.update(
                skills=skill_names,
                pinned_skills=list(selection.pins),
                routing_unavailable=not selection.automatic_available,
            )
            record_skill_route(self.activity, row_id, span, selection)
        self.stage = "memory.retrieve"
        with self.activity.step("memory") as (row_id, info):
            memories, procedures, task_memories = await retrieve_turn_memories(
                self.runtime, self.turn, skill_names
            )
            info.update(memories=len(task_memories), procedures=len(procedures))
            record_memory_evidence(self.activity, row_id, memories, procedures, task_memories)
        return _Routed(selected_inputs, selection, memories, procedures, task_memories)

    def emitter(self, manifest: list[dict], selection: SkillSelection) -> tools.EventSink:
        async def emit(run_id: str, event: tools.RunEvent) -> None:
            # The turn's result waits for artifact commit. A Python preview forwards a
            # single frame without suspending before the queue put.
            if (run_id == self.root_id and isinstance(event, tools.RunResultEvent)) or (
                isinstance(event, tools.PythonExecProgressEvent) and self.queue.full()
            ):
                return
            await self.stream.publish(run_id, event)
            if isinstance(event, tools.RunStartedEvent) and event.kind == "workspace":
                await self.stream.skills(
                    run_id,
                    [
                        (skill.name, selection.scores[skill.name])
                        for skill in selection.active_skills
                    ],
                    pins=selection.pins,
                )
                await self.stream.files(run_id, manifest)

        return emit

    async def invoke(
        self, prepared: _Prepared, routed: _Routed, staged: AsyncExitStack
    ) -> dspy.Prediction:
        settings, sandbox, session = prepared.settings, prepared.sandbox, prepared.session
        timeout = settings.daytona_exec_timeout_seconds
        manifest, selection = prepared.manifest, routed.selection
        if self.project is None:
            raise RuntimeError("Project context must be initialized before staging inputs")
        inputs_manifest = await self.project.manifest([*manifest, *routed.selected_inputs])
        self.stage = "skills.stage"
        with workspace_span("fleet.skills.stage"):
            skill_dirs = await workspace_files.stage_bundled_skill_files(
                sandbox, selection.active_skills, timeout=timeout
            )
        self.stage = "rlm"
        owned_lms = llm.OwnedLMs()
        root_lm, self.primary_model = await staged.enter_async_context(
            open_chat_model(
                self.runtime,
                self.turn.account,
                settings,
                session.model_override,
                session.reasoning_override,
                owned_lms=owned_lms,
            )
        )
        sub_lm = await staged.enter_async_context(
            open_sub_lm(
                self.runtime,
                self.turn.account,
                settings,
                owned_lms=owned_lms,
            )
        )
        # A key replaced since admission is not among the turn's `account_keys`.
        for lm in (root_lm, sub_lm):
            self.activity.protect(*model_option_secrets(lm, None))

        def hand_off_worker(worker: asyncio.Future[Any]) -> int:
            # Hand off close ownership and turn permit until the orphaned worker exits.
            owned_lms.defer_to(worker)
            self.turn.permit.defer_to(worker)
            return self.runtime.track_orphaned_worker(worker)

        return await agent.run_workspace_task(
            agent.Workspace(
                settings,
                inputs=agent.WorkspaceInputs(
                    task=self.turn.prompt,
                    files_manifest=inputs_manifest,
                    memories=[
                        *(f"Approved procedure\n{item.content}" for item in routed.procedures),
                        *(
                            fact
                            for item in routed.task_memories
                            if (fact := memory.memory_fact(item.content))
                        ),
                    ],
                    prior_turns=prepared.prior_turns,
                    project_instructions=self.turn.project_policy.get("instructions", ""),
                ),
                interpreter_factory=make_interpreter_factory(
                    sandbox,
                    settings,
                    asyncio.get_running_loop(),
                    turn_deadline=self.turn.deadline,
                    observe_startup=self.activity.worker_startup,
                ),
                run_id=self.root_id,
                emit=self.emitter(manifest, selection),
                session_tools=[
                    *session_tools(
                        self.runtime.sessionmaker,
                        self.turn.session_id,
                        sandbox,
                        prepared.prior_turns,
                        staged,
                        timeout,
                    ),
                    *self.project.tools(),
                    *skill_read_tools(self.turn.skills, settings, self.activity),
                ],
                selection=selection,
                skill_dirs=skill_dirs,
                host_tools=load_host_tools(self.runtime.skills, selection, settings),
                root_lm=root_lm,
                sub_lm=sub_lm,
                optimized_state=prepared.versions.get("agent"),
                telemetry=self.telemetry,
                activity=self.activity,
                on_orphan_worker=hand_off_worker,
            )
        )

    async def publish(self, prepared: _Prepared) -> list[store.StagedFile]:
        self.stage = "workspace.publish"
        with self.activity.step("publish") as (row_id, info):
            artifacts = await stage_turn_artifacts(
                self.runtime,
                self.turn,
                prepared.sandbox,
                prepared.settings,
                {file.path: (file.sha256, file.size_bytes) for file in prepared.files},
            )
            # New files and their completed row wait for the commit.
            await self.activity_stream.stop()
            self.activity.evidence(row_id, artifacts=[item.path for item in artifacts])
            info["artifacts"] = len(artifacts)
        return artifacts

    async def respond(self) -> _Answer:
        deadline = asyncio.timeout_at(self.turn.deadline)
        try:
            async with deadline, AsyncExitStack() as staged:
                prepared = await self.prepare()
                routed = await self.route(prepared, staged)
                result = await self.invoke(prepared, routed, staged)
                artifacts = await self.publish(prepared)
        except Exception as error:
            if deadline.expired() and not _being_cancelled() and not llm.is_timeout_error(error):
                raise TimeoutError("Turn timed out") from error
            raise
        frames = self.activity_stream.close()
        draft = self.stream.snapshot(self.root_id)
        if artifacts:
            manifest = published_manifest(prepared.files, artifacts)
            frames.append(self.stream.file_tree(self.root_id, manifest))
        frames.append(self.stream.turn_details(self.details("completed")))
        frames.extend(self.stream.finish(result.answer))
        return _Answer(
            result.answer,
            artifacts,
            self.results(result, artifacts),
            memory_context(routed.memories),
            frames,
            draft,
        )

    def results(self, result: dspy.Prediction, artifacts: list[store.StagedFile]) -> dict[str, str]:
        declared = {
            path.removeprefix(f"{WORKSPACE}/")
            for path in getattr(result, "artifact_paths", None) or ()
        }
        return {
            file.path: result_path(self.turn.session_id, file.path)
            for file in artifacts
            if file.path in declared and file.path.startswith("artifacts/")
        }

    def failure(self, error: Exception) -> _Outcome:
        cancelled = _being_cancelled()
        is_timeout = llm.is_timeout_error(error)
        if is_timeout or sandbox_cleanup_failed(error):
            self.turn.sandbox_for_cleanup = self.sandbox_id
        # DSPy chains XML, validation, and provider errors under AdapterParseError / LMError.
        cause = (
            error
            if isinstance(error, (dspy.AdapterParseError, dspy.LMError))
            else error.__cause__ or error
        )
        return _Outcome(
            "cancelled" if cancelled else "failed",
            self.stage,
            error_type=type(cause).__name__,
            message=None
            if cancelled
            else turn_failure_message(
                error,
                self.primary_model,
                is_admin=self.turn.is_admin,
                own_keys=self.turn.account.owner is not None,
            ),
            timed_out=is_timeout and not cancelled,
        )

    async def write(
        self, status: store.TerminalStatus, parts: list[dict], error: str | None, **result
    ) -> bool:
        if self.project is not None:
            result["project_inputs"] = self.project.inputs()
        return await finish_turn(
            self.runtime.sessionmaker, self.turn, status, ui_parts=parts, error=error, **result
        )

    async def commit(self, outcome: _Outcome) -> bool:
        parts = self.stream.snapshot(self.root_id)
        if outcome.answer is None:
            return await self.write(outcome.status, parts, outcome.message)
        return await self.write(
            outcome.status,
            parts,
            None,
            answer=outcome.answer.text,
            files=outcome.answer.artifacts,
            results=outcome.answer.results,
        )

    async def commit_failure(
        self, outcome: _Outcome, error: Exception, interrupted: list[dict]
    ) -> tuple[bool, list[dict]]:
        """Record that the outcome could not be saved, without the answer it would have held."""
        self.turn.sandbox_for_cleanup = self.sandbox_id
        status = "cancelled" if outcome.status == "cancelled" else "failed"
        details = self.stream.turn_details(self.details(status))
        if outcome.answer is None:
            parts = self.stream.snapshot(self.root_id)
        else:
            interrupted = self.activity_stream.rejected_publication(outcome.answer.draft)
            parts = [*outcome.answer.draft, details]
        # A rejected payload can contain a value the database cannot store.
        if isinstance(error, DataError) or (
            isinstance(error, StatementError) and not isinstance(error, DBAPIError)
        ):
            parts = [details]
        try:
            owned = await self.write(status, parts, "Could not persist turn")
        except Exception as retry_error:
            _LOG.warning(
                "Could not confirm turn %s after finalization retry (%s)",
                self.turn.run_id,
                type(retry_error).__name__,
            )
            owned = False
        return owned, [*interrupted, details]

    async def settle(self, outcome: _Outcome) -> tuple[_Outcome, bool, list[dict]]:
        """Commit the outcome once. The flag says whether this turn wrote its run's end state."""
        interrupted: list[dict] = []
        if outcome.answer is not None:
            frames = outcome.answer.frames
        else:
            await self.activity_stream.stop()
            interrupted = [
                *self.activity_stream.close(timed_out=outcome.timed_out, failed=True),
                *self.stream.interrupt_web_calls(),
            ]
            ending = "timeout" if outcome.timed_out else outcome.status
            frames = [*interrupted, self.stream.turn_details(self.details(ending))]
        with workspace_span("fleet.turn.finalize") as span:
            try:
                owned = committed = await self.commit(outcome)
                if not committed and outcome.answer is not None:
                    outcome = outcome.unsaved()
            except Exception as error:
                _LOG.warning(
                    "Could not finalize turn %s (%s)", self.turn.run_id, type(error).__name__
                )
                owned, frames = await self.commit_failure(outcome, error, interrupted)
                outcome, committed = outcome.unsaved(error), False
            if span is not None and not committed:
                record(span.set_status, "ERROR")
        if not owned:
            frames = [ui_stream.error_frame("Could not confirm the turn outcome.")]
        elif outcome.answer is None:
            frames.append(ui_stream.error_frame(outcome.message or "Could not persist turn"))
        return outcome, owned, frames

    async def finalize(self, outcome: _Outcome) -> tuple[_Outcome, list[dict]]:
        outcome, owned, frames = await self.settle(outcome)
        with workspace_span("fleet.workspace.cleanup"):
            if owned and self.turn.sandbox_for_cleanup is not None and self.daytona is not None:
                await discard_sandbox(self.daytona, self.turn.sandbox_for_cleanup)
        self.record_outcome(outcome)
        return outcome, frames

    def record_outcome(self, outcome: _Outcome) -> None:
        if self.trace is None:
            return
        ending = "timeout" if outcome.timed_out and outcome.status == "failed" else outcome.status
        counters = {f"fleet.rlm.{key}": value for key, value in self.counters(ending).items()}
        record(self.trace.set_attributes, {"fleet.turn.status": outcome.status, **counters})
        record(self.trace.set_status, "ERROR" if outcome.answer is None else "OK")
        tags = {"fleet.outcome": ending}
        if outcome.answer is not None:
            response_preview = preview(outcome.answer.text)
        else:
            tags["fleet.error.stage"] = outcome.stage
            record(self.trace.set_attribute, "fleet.error.stage", outcome.stage)
            if outcome.error_type is not None:
                record(self.trace.set_attribute, "error.type", outcome.error_type)
            response_preview = f"{ending} during {outcome.stage}"
        record(mlflow.update_current_trace, tags=tags, response_preview=response_preview)

    def follow_up(self, answer: _Answer) -> None:
        self.background.add_task(
            consolidate_turn, self.runtime, self.turn, answer.text, answer.memories, self.trace_id
        )
        self.background.add_task(sweep_objects, self.runtime)

    async def execute(self) -> list[dict]:
        outcome = _Outcome("failed", self.stage)
        # A user's Daytona client closes after the cleanup that needs it.
        async with AsyncExitStack() as clients:
            try:
                self.daytona = await clients.enter_async_context(
                    open_daytona(self.runtime, self.turn.account)
                )
                answer = await self.respond()
                outcome = _Outcome("completed", self.stage, answer)
            except asyncio.CancelledError:
                outcome = _Outcome("cancelled", self.stage, error_type="CancelledError")
                raise
            except Exception as error:
                outcome = self.failure(error)
                if outcome.status == "cancelled":
                    raise asyncio.CancelledError from error
                _LOG.warning("Turn %s failed (%s)", self.turn.run_id, outcome.error_type)
            finally:
                self.turn.finalizing = True
                outcome, frames = await self.finalize(outcome)
        self.turn.permit.release()
        if outcome.answer is not None:
            self.follow_up(outcome.answer)
        return frames
