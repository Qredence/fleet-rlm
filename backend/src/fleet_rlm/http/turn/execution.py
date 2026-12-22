"""Execute and durably publish an admitted chat turn."""

import asyncio
import logging
from contextlib import AsyncExitStack
from dataclasses import dataclass, replace
from uuid import UUID

import dspy
import mlflow
from fastapi import BackgroundTasks, Request
from mlflow.entities import LiveSpan
from sqlalchemy.exc import DataError, DBAPIError, StatementError

from ... import agent, memory, opt_runner, rlm, tools, ui_stream, workspace_files
from ... import db as store
from ...activity import RunActivity, evidence_secrets
from ...config import Settings
from ...interpreter import (
    AsyncSandbox,
    discard_sandbox,
    make_interpreter_factory,
    sandbox_cleanup_failed,
)
from ...runtime import Runtime
from ...session_cleanup import try_object_cleanup
from ...skills import SkillSelection, load_host_tools, skill_read_tools
from ...tracing import preview, record
from ...tracing import span as workspace_span
from ..dependencies import require_session
from ..models import _effective_settings, _interactive_models
from ..publication import share_completed
from .memories import (
    consolidate_turn,
    memory_context,
    record_memory_evidence,
    retrieve_turn_memories,
)
from .project_files import ProjectFiles
from .routing import record_skill_route, route_turn_skills
from .state import Turn, finish_root, trace_link, turn_failure_message
from .workspace import (
    chat_sandbox,
    file_manifest,
    hydrate_workspace,
    published_manifest,
    retain_inline_documents,
    session_tools,
    stage_turn_artifacts,
)

_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class _Prepared:
    """The settings, history and restored sandbox the turn starts from."""

    active: opt_runner.ActiveArtifacts
    session: store.Session
    prior_turns: list[dict[str, str]]
    sandbox: AsyncSandbox
    files: list[store.File]

    @property
    def settings(self) -> Settings:
        return self.active.settings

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
    # The new files the model declared as results. Only a project records them.
    declared_paths: tuple[str, ...]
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

    def unsaved(self, error: Exception | None = None) -> "_Outcome":
        """The same turn after the database did not take its outcome."""
        return replace(
            self,
            status="failed",
            stage="turn.finalize",
            answer=None,
            error_type=type(error).__name__ if error is not None else None,
        )


class TurnExecution:
    def __init__(
        self,
        request: Request,
        runtime: Runtime,
        turn: Turn,
        queue: asyncio.Queue[dict],
        background: BackgroundTasks,
        *,
        trace: LiveSpan | None,
    ):
        self.request = request
        self.runtime = runtime
        self.turn = turn
        self.queue = queue
        self.background = background
        self.trace = trace
        self.root_id = str(turn.run_id)
        self.telemetry = rlm.TurnTelemetry()
        self.activity = RunActivity(prompt=turn.prompt, secrets=evidence_secrets(runtime.settings))
        self.stream = ui_stream.UiStream(self.root_id, queue.put)
        self.activity_stream = ui_stream.ActivityStream(self.activity, self.stream)
        # How far the turn got. Only a turn that fails or stops reads these back.
        self.stage = "prepare"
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
            "trace_url": trace_link(self.runtime, self.trace_id),
        }

    async def start_child(self, child: tools.ChildRun) -> UUID:
        call_id = self.stream.reserve_call(child.parent_id)
        row = await store.create_child_run(
            self.runtime.sessionmaker, UUID(child.parent_id), kind=child.kind, prompt=child.prompt
        )
        self.stream.add_child(str(row.id), child.parent_id, call_id)
        return row.id

    async def finish_child(
        self,
        child: tools.ChildRun,
        child_status: tools.ChildStatus,
        answer: str | None,
        error: str | None,
    ) -> None:
        committed = await store.finish_run(
            self.runtime.sessionmaker,
            UUID(child.id),
            status=child_status,
            answer=answer,
            ui_parts=self.stream.snapshot(child.id),
            error=error,
        )
        if not committed:
            raise store.TurnConflictError("Child run is no longer active")
        if child_status == "cancelled":
            self.stream.discard_child(child.id)

    async def prepare(self) -> _Prepared:
        await self.queue.put(self.stream.start())
        sessionmaker, turn = self.runtime.sessionmaker, self.turn
        effective = await _effective_settings(self.runtime, turn.settings_snapshot)
        active = await opt_runner.resolve_active_artifacts(
            self.runtime, effective, targets=("skills", "rlm")
        )
        # Read history after acquiring the root so it includes the previous completed turn.
        async with sessionmaker() as db:
            session = await require_session(db, turn.session_id)
        prior_turns = await store.get_session_prior_turns(
            sessionmaker,
            turn.session_id,
            max_turns=active.settings.history_max_turns,
            max_chars=active.settings.history_max_chars,
        )
        self.stage = "workspace.retain"
        await retain_inline_documents(self.runtime, turn)
        sandbox, files = await self.open_sandbox(session, active.settings)
        return _Prepared(active, session, prior_turns, sandbox, files)

    async def open_sandbox(
        self, session: store.Session, settings: Settings
    ) -> tuple[AsyncSandbox, list[store.File]]:
        self.stage = "sandbox.acquire"
        existing_sandbox_id = session.daytona_sandbox_id
        with (
            self.activity.step("sandbox") as (row_id, info),
            workspace_span("daytona.sandbox.acquire") as span,
        ):
            sandbox = await chat_sandbox(
                self.runtime, session, settings, owner_run_id=self.turn.run_id
            )
            # The sandbox is discarded with this turn unless its files are restored.
            self.sandbox_id = self.turn.sandbox_for_cleanup = sandbox.id
            reused = sandbox.id == existing_sandbox_id
            info["reused"] = reused
            self.activity.evidence(row_id, outputs={"Reused sandbox": reused})
            if span is not None:
                record(
                    span.set_attributes,
                    {"daytona.sandbox_id": sandbox.id, "daytona.sandbox.reused": reused},
                )
        self.stage = "workspace.hydrate"
        files = await store.list_session_files(self.runtime.sessionmaker, self.turn.session_id)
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
        selected_inputs: list[dict] = []
        if self.turn.project_id is not None:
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
                    prepared.active.skills_decision_lm,
                    selected_inputs,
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
        self.activity.workspace_inputs = {
            "Workspace files": [file.path for file in prepared.files],
            "Selected skills": skill_names,
        }
        return _Routed(selected_inputs, selection, memories, procedures, task_memories)

    def emitter(self, manifest: list[dict], selection: SkillSelection) -> tools.EventSink:
        async def emit(run_id: str, event: tools.RunEvent) -> None:
            # The root result waits for artifact commit. A Python preview forwards a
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
        inputs_manifest = [*manifest, *routed.selected_inputs]
        if self.project and not inputs_manifest:
            inputs_manifest = await self.project.catalog_preview()
        self.stage = "skills.stage"
        with workspace_span("fleet.skills.stage"):
            skill_dirs = await workspace_files.stage_bundled_skill_files(
                sandbox, selection.active_skills, timeout=timeout
            )
        self.stage = "rlm"
        (root_lm, self.primary_model), self.turn.sub_lm = await _interactive_models(
            self.request,
            self.runtime,
            settings,
            session.model_override,
            session.reasoning_override,
        )
        tool_skills: dict[str, str] = {}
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
                    project_instructions=(self.turn.project_policy or {}).get("instructions", ""),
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
                opened_files=self.project.opened if self.project else None,
                session_tools=[
                    *session_tools(
                        self.runtime.sessionmaker,
                        self.turn.session_id,
                        sandbox,
                        prepared.prior_turns,
                        staged,
                        timeout,
                    ),
                    *(self.project.tools() if self.project else []),
                    *skill_read_tools(self.turn.skills, settings, self.activity),
                ],
                selection=selection,
                skill_dirs=skill_dirs,
                host_tools=load_host_tools(
                    self.runtime.skills, selection, settings, owners=tool_skills
                ),
                root_lm=root_lm,
                sub_lm=self.turn.sub_lm,
                optimized_state=prepared.active.rlm_state,
                callbacks=tools.ChildCallbacks(self.start_child, self.finish_child),
                telemetry=self.telemetry,
                activity=self.activity,
                tool_skills=tool_skills,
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
            if await self.request.is_disconnected():
                raise asyncio.CancelledError
            # New files and their completed row wait for the commit.
            await self.activity_stream.stop()
            self.activity.evidence(row_id, artifacts=[item["path"] for item in artifacts])
            info["artifacts"] = len(artifacts)
        return artifacts

    async def respond(self) -> _Answer:
        async with asyncio.timeout_at(self.turn.deadline), AsyncExitStack() as staged:
            prepared = await self.prepare()
            routed = await self.route(prepared, staged)
            result = await self.invoke(prepared, routed, staged)
            artifacts = await self.publish(prepared)
        frames = self.activity_stream.close()
        draft = self.stream.snapshot(self.root_id)
        if artifacts:
            manifest = published_manifest(prepared.files, artifacts)
            frames.append(self.stream.file_tree(self.root_id, manifest))
        frames.append(self.stream.turn_details(self.details("completed")))
        frames.extend(self.stream.finish(result.answer))
        declared = getattr(result, "artifact_paths", None) if self.project and artifacts else None
        return _Answer(
            result.answer,
            artifacts,
            tuple(declared or ()),
            memory_context(routed.memories),
            frames,
            draft,
        )

    def failure(self, error: Exception) -> _Outcome:
        timed_out = isinstance(error, TimeoutError)
        if timed_out or sandbox_cleanup_failed(error):
            self.turn.sandbox_for_cleanup = self.sandbox_id
        # DSPy chains XML and field validation errors under AdapterParseError.
        cause = error if isinstance(error, dspy.AdapterParseError) else error.__cause__ or error
        task = asyncio.current_task()
        cancelled = task is not None and task.cancelling() > 0
        return _Outcome(
            "cancelled" if cancelled else "failed",
            self.stage,
            error_type=type(cause).__name__,
            message=None if cancelled else turn_failure_message(error, self.primary_model),
            timed_out=timed_out,
        )

    async def write(
        self, status: store.TerminalStatus, parts: list[dict], error: str | None, **result
    ) -> bool:
        if self.project is not None:
            result["project_inputs"] = self.project.inputs()
        return await finish_root(
            self.runtime.sessionmaker, self.turn, status, ui_parts=parts, error=error, **result
        )

    async def commit(self, outcome: _Outcome) -> bool:
        parts = self.stream.snapshot(self.root_id)
        if outcome.answer is None:
            children = self.stream.pending_child_snapshots()
            return await self.write(
                outcome.status, parts, outcome.message, child_snapshots=children
            )
        return await self.write(
            outcome.status,
            parts,
            None,
            answer=outcome.answer.text,
            files=outcome.answer.artifacts,
            declared_paths=outcome.answer.declared_paths,
        )

    async def commit_failure(
        self, outcome: _Outcome, error: Exception, interrupted: list[dict]
    ) -> tuple[bool, list[dict]]:
        """Record that the outcome could not be saved, without the answer it would have held."""
        self.turn.sandbox_for_cleanup = self.sandbox_id
        status = "cancelled" if outcome.status == "cancelled" else "failed"
        details = self.stream.turn_details(self.details(status))
        children = self.stream.pending_child_snapshots()
        if outcome.answer is None:
            parts = self.stream.snapshot(self.root_id)
        else:
            interrupted = self.activity_stream.rejected_publication(outcome.answer.draft)
            parts = [*outcome.answer.draft, details]
        # A rejected payload can contain a value the database cannot store.
        if isinstance(error, DataError) or (
            isinstance(error, StatementError) and not isinstance(error, DBAPIError)
        ):
            parts, children = [details], {}
        try:
            owned = await self.write(
                status, parts, "Could not persist turn", child_snapshots=children
            )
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
            if owned and self.turn.sandbox_for_cleanup is not None:
                await discard_sandbox(self.runtime.daytona, self.turn.sandbox_for_cleanup)
            await try_object_cleanup(self.runtime, self.turn.session_id)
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
        turn = self.turn
        if turn.project_id is not None and answer.declared_paths:
            self.background.add_task(
                share_completed, self.runtime, turn.project_id, turn.session_id, turn.run_id
            )
        self.background.add_task(
            consolidate_turn, self.runtime, turn, answer.text, answer.memories, self.trace_id
        )

    async def execute(self) -> list[dict]:
        outcome = _Outcome("failed", self.stage)
        try:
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
