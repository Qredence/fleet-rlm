"""Execute and durably publish an admitted chat turn."""

import asyncio
import logging
from contextlib import AsyncExitStack
from dataclasses import asdict, dataclass
from typing import Literal
from uuid import UUID

import mlflow
from dspy.utils.exceptions import AdapterParseError
from fastapi import BackgroundTasks, Request
from mlflow.entities import LiveSpan
from sqlalchemy.exc import DataError, DBAPIError, StatementError

from .. import agent, memory, opt_runner, rlm, tools, ui_stream, workspace_files
from .. import db as store
from ..activity import RunActivity, evidence_secrets
from ..dispatch import ModelCallBudget, action_options
from ..interpreter import AsyncSandbox, make_interpreter_factory, sandbox_cleanup_failed
from ..skills import load_host_tools, skill_read_tools
from ..tracing import preview, record
from ..tracing import span as workspace_span
from .dependencies import Runtime, _session, _try_object_cleanup
from .models import _effective_settings, _interactive_models
from .publication import share_completed
from .turn_common import (
    Turn,
    _active_trace_id,
    _finish_root,
    _record_budget,
    _trace_link,
    _turn_failure_message,
)
from .turn_context import (
    _consolidate,
    _memory_context,
    _record_memory_evidence,
    _record_skill_route,
    _required_dispatch_paths,
    _retrieve_turn_memories,
    _route_turn_skills,
    _select_dispatch,
)
from .turn_workspace import (
    ProjectFiles,
    _chat_sandbox,
    _file_manifest,
    _hydrate_workspace,
    _retain_inline_documents,
    _retire_workspace,
    _session_tools,
    _stage_turn_artifacts,
)

_LOG = logging.getLogger(__name__)


@dataclass
class _TurnCommit:
    owns_outcome: bool
    committed: bool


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
        self.sessionmaker = self.runtime.sessionmaker
        self.root_id = str(self.turn.run_id)
        self.status: store.TerminalStatus = "failed"
        self.error_text = None
        self.billing_model: tuple[Literal["primary", "decision"], str] | None = None
        self.result = None
        self.terminal_frames: list[dict] = []
        self.artifacts: list[store.StagedFile] = []
        self.memories: list[dict] = []
        self.sandbox: AsyncSandbox | None = None
        self.hydrated = False
        self.failure_parts = None
        self.timed_out = False
        self.stage = "prepare"
        self.error_type: str | None = None
        self.telemetry = rlm.TurnTelemetry()
        self.activity = RunActivity(
            prompt=self.turn.prompt, secrets=evidence_secrets(self.runtime.settings)
        )
        self.publication_id: str | None = None
        self.budget: ModelCallBudget | None = None
        self.project: ProjectFiles | None = None

        self.stream = ui_stream.UiStream(self.root_id, self.send_frame)
        self.activity_stream = ui_stream.ActivityStream(self.activity, self.stream)

    async def send_frame(self, frame: dict) -> None:
        if self.failure_parts is not None:
            # Publish newly discovered paths and completion after their Neon writes.
            self.terminal_frames.append(frame)
        else:
            await self.queue.put(frame)

    def counters(self, outcome: str) -> dict:
        completion = self.telemetry.completion if outcome == "completed" else outcome
        return {
            "root_actions": self.telemetry.root_actions,
            "child_rlms": self.telemetry.child_rlms,
            "sub_lm_queries": self.telemetry.sub_lm_queries,
            "completion": completion,
        }

    def details(self, outcome: str) -> dict:
        return {
            "runtime": "dspy.RLM" if self.telemetry.started_at is not None else None,
            **self.counters(outcome),
            "elapsed_ms": self.telemetry.elapsed_ms,
            "trace_url": _trace_link(self.runtime, self.trace.trace_id if self.trace else None),
        }

    async def start_child(self, child: tools.ChildRun) -> UUID:
        call_id = self.stream.reserve_call(child.parent_id)
        row = await store.create_child_run(
            self.sessionmaker, UUID(child.parent_id), kind=child.kind, prompt=child.prompt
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
            self.sessionmaker,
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

    async def prepare(self):
        await self.send_frame(self.stream.start())
        effective = await _effective_settings(self.runtime, self.turn.settings_snapshot)
        self.active_artifacts = await opt_runner.resolve_active_artifacts(
            self.runtime, effective, targets=("skills", "rlm")
        )
        self.effective = self.active_artifacts.settings

        # Read history after acquiring the root so it includes the previous completed turn.
        async with self.sessionmaker() as db:
            self.session = await _session(db, self.turn.session_id)
        self.prior_turns = await store.get_session_prior_turns(
            self.sessionmaker,
            self.turn.session_id,
            max_turns=self.effective.history_max_turns,
            max_chars=self.effective.history_max_chars,
        )
        self.stage = "workspace.retain"
        await _retain_inline_documents(self.runtime, self.turn)
        self.stage = "sandbox.acquire"
        with (
            self.activity.step("sandbox") as (sandbox_row, acquired),
            workspace_span("daytona.sandbox.acquire") as acquisition,
        ):
            existing_sandbox_id = self.session.daytona_sandbox_id
            self.sandbox = await _chat_sandbox(
                self.runtime, self.session, self.effective, owner_run_id=self.turn.run_id
            )
            acquired["reused"] = self.sandbox.id == existing_sandbox_id
            self.activity.evidence(sandbox_row, outputs={"Reused sandbox": acquired["reused"]})
            if acquisition is not None:
                record(
                    acquisition.set_attributes,
                    {
                        "daytona.sandbox_id": self.sandbox.id,
                        "daytona.sandbox.reused": self.sandbox.id == existing_sandbox_id,
                    },
                )
        self.stage = "workspace.hydrate"
        self.files = await store.list_session_files(self.sessionmaker, self.turn.session_id)
        self.dispatch = _select_dispatch(self.turn, self.files, self.prior_turns)
        self.budget = ModelCallBudget() if self.dispatch is not None else None
        with workspace_span(
            "fleet.workspace.hydrate", attributes={"fleet.file_count": len(self.files)}
        ) as span:
            restored = await _hydrate_workspace(
                self.runtime,
                self.sandbox,
                self.files,
                self.effective.daytona_exec_timeout_seconds,
                reused=self.sandbox.id == existing_sandbox_id,
            )
            if span is not None:
                record(span.set_attribute, "fleet.restored_file_count", restored)
        self.hydrated = True

    async def stage_and_route(self, history_files: AsyncExitStack):
        self.selected_inputs: list[dict] = []
        assert self.sandbox is not None
        if self.turn.project_id is not None:
            self.stage = "project.stage"
            self.project = ProjectFiles(
                self.runtime,
                self.turn,
                self.sandbox,
                history_files,
                self.effective.daytona_exec_timeout_seconds,
                self.activity,
            )
            # Selected versions are verified in Daytona before the model sees the task.
            self.selected_inputs = await self.project.stage_selected()
        await self.route()

    async def route(self):
        self.stage = "skills.route"
        with (
            self.activity.step("skill_route", pinned=bool(self.turn.pinned_skills)) as (
                route_id,
                routed,
            ),
            workspace_span("fleet.skills.route") as routing,
        ):
            with self.activity.models("decision", parent_id=route_id):
                self.selection = await _route_turn_skills(
                    self.runtime,
                    self.effective,
                    self.turn,
                    self.prior_turns,
                    self.files,
                    self.budget,
                    self.active_artifacts.skills_decision_lm,
                    self.selected_inputs,
                )
            selected_skill_names = [skill.name for skill in self.selection.active_skills]
            routed.update(
                skills=selected_skill_names,
                pinned_skills=list(self.selection.pins),
                routing_unavailable=not self.selection.automatic_available,
            )
            self.activity.evidence(
                route_id,
                inputs={"Pinned skills": list(self.selection.pins)},
                outputs={
                    "Decision model": self.selection.decision_model,
                    "Model-selected skills": {
                        name: self.selection.scores[name]
                        for name in selected_skill_names
                        if name not in self.selection.pins
                    },
                    "Selected skill revisions": {
                        skill.name: skill.revision
                        for skill in self.selection.active_skills
                        if skill.revision is not None
                    },
                },
            )
            _record_skill_route(routing, self.selection)
        self.stage = "memory.retrieve"
        with self.activity.step("memory") as (memory_row, retrieved):
            records, self.procedures, self.task_memories = await _retrieve_turn_memories(
                self.runtime, self.turn, selected_skill_names
            )
            retrieved.update(memories=len(self.task_memories), procedures=len(self.procedures))
            _record_memory_evidence(
                self.activity, memory_row, records, self.procedures, self.task_memories
            )
        self.memories = _memory_context(records)
        self.manifest = [_file_manifest(file) for file in self.files]
        self.activity.workspace_inputs = {
            "Workspace files": [entry["path"] for entry in self.manifest],
            "Selected skills": selected_skill_names,
            **({"dispatch_inputs": asdict(self.dispatch)} if self.dispatch is not None else {}),
        }
        self.known_files = {file.path: (file.sha256, file.size_bytes) for file in self.files}

    async def invoke(self, history_files: AsyncExitStack):
        assert self.sandbox is not None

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
                        (skill.name, self.selection.scores[skill.name])
                        for skill in self.selection.active_skills
                    ],
                    pins=self.selection.pins,
                )
                await self.stream.files(run_id, self.manifest)

        inputs_manifest = [*self.manifest, *self.selected_inputs]
        if self.project and not inputs_manifest:
            inputs_manifest = await self.project.catalog_preview()
        project_tools = self.project.tools() if self.project else []
        self.stage = "skills.stage"
        with workspace_span("fleet.skills.stage"):
            skill_dirs = await workspace_files.stage_bundled_skill_files(
                self.sandbox,
                self.selection.active_skills,
                timeout=self.effective.daytona_exec_timeout_seconds,
            )
        self.stage = "rlm"
        (root_model, model_label), sub_lm = await _interactive_models(
            self.request,
            self.runtime,
            self.effective,
            self.session.model_override,
            self.session.reasoning_override,
        )
        self.turn.sub_lm = sub_lm
        self.billing_model = ("primary", model_label)
        tool_skills: dict[str, str] = {}
        self.result = await agent.run_workspace_task(
            agent.Workspace(
                self.effective,
                inputs=agent.WorkspaceInputs(
                    task=self.turn.prompt,
                    files_manifest=inputs_manifest,
                    memories=[
                        *(f"Approved procedure\n{record.content}" for record in self.procedures),
                        *(
                            fact
                            for record in self.task_memories
                            if (fact := memory.memory_fact(record.content))
                        ),
                    ],
                    prior_turns=self.prior_turns,
                    project_instructions=(self.turn.project_policy or {}).get("instructions", ""),
                ),
                interpreter_factory=make_interpreter_factory(
                    self.sandbox,
                    self.effective,
                    asyncio.get_running_loop(),
                    turn_deadline=self.turn.deadline,
                    observe_startup=self.activity.worker_startup,
                    dispatch=self.dispatch,
                ),
                run_id=self.root_id,
                emit=emit,
                opened_files=self.project.opened if self.project else None,
                session_tools=[
                    *_session_tools(
                        self.sessionmaker,
                        self.turn.session_id,
                        self.sandbox,
                        self.prior_turns,
                        history_files,
                        self.effective.daytona_exec_timeout_seconds,
                    ),
                    *project_tools,
                    *(
                        []
                        if self.dispatch is not None
                        else skill_read_tools(self.turn.skills, self.effective, self.activity)
                    ),
                ],
                selection=self.selection,
                skill_dirs=skill_dirs,
                host_tools=load_host_tools(
                    self.runtime.skills, self.selection, self.effective, owners=tool_skills
                ),
                root_lm=root_model,
                sub_lm=sub_lm,
                budget=self.budget,
                optimized_state=self.active_artifacts.rlm_state,
                callbacks=tools.ChildCallbacks(self.start_child, self.finish_child),
                telemetry=self.telemetry,
                activity=self.activity,
                tool_skills=tool_skills,
                **action_options(self.dispatch),
            )
        )
        self.billing_model = None

    async def publish(self):
        assert self.sandbox is not None and self.result is not None
        self.stage = "workspace.publish"
        self.publication_id = self.activity.start("publish")
        self.artifacts = await _stage_turn_artifacts(
            self.runtime,
            self.turn,
            self.sandbox,
            self.effective,
            self.known_files,
            _required_dispatch_paths(self.dispatch, self.result, self.telemetry),
        )
        if await self.request.is_disconnected():
            raise asyncio.CancelledError
        await self.activity_stream.stop()
        self.activity.evidence(
            self.publication_id, artifacts=[item["path"] for item in self.artifacts]
        )
        self.activity.finish(self.publication_id, artifacts=len(self.artifacts))
        self.terminal_frames.extend(self.activity_stream.close())
        self.failure_parts = self.stream.snapshot(self.root_id)
        if self.artifacts:
            updated_files = {entry["path"]: entry for entry in self.manifest}
            for old_path in store.replaced_file_paths(
                updated_files, (artifact["path"] for artifact in self.artifacts)
            ):
                del updated_files[old_path]
            for entry in self.artifacts:
                updated_files[entry["path"]] = {
                    field: value for field, value in entry.items() if field != "object_key"
                }
            await self.stream.files(
                self.root_id, sorted(updated_files.values(), key=lambda file: file["path"])
            )
        await self.send_frame(self.stream.turn_details(self.details("completed")))
        await self.stream.publish(self.root_id, tools.RunResultEvent(self.result.answer))

    async def persist(self, *, failure: tuple[Exception, dict] | None = None) -> bool:
        status = self.status
        error_text = self.error_text
        parts = self.stream.snapshot(self.root_id)
        children = None
        payload = {}
        if failure is not None:
            error, failed_details = failure
            if self.sandbox is not None:
                self.turn.sandbox_for_cleanup = self.sandbox.id
            status = "cancelled" if status == "cancelled" else "failed"
            error_text = "Could not persist turn"
            # A rejected payload can contain a value the database cannot store.
            rejected = isinstance(error, DataError) or (
                isinstance(error, StatementError) and not isinstance(error, DBAPIError)
            )
            parts = [failed_details] if rejected else self.failure_parts or parts
            if not rejected:
                children = self.stream.pending_child_snapshots()
        elif status == "completed":
            assert self.result is not None
            payload = {
                "answer": self.result.answer,
                "files": self.artifacts,
            }
        else:
            children = self.stream.pending_child_snapshots()
        if self.project is not None:
            payload["project_inputs"] = self.project.inputs()
            if status == "completed" and self.artifacts:
                payload["declared_paths"] = tuple(getattr(self.result, "artifact_paths", ()) or ())
        return await _finish_root(
            self.sessionmaker,
            self.turn,
            status,
            ui_parts=parts,
            error=error_text,
            child_snapshots=children,
            **payload,
        )

    async def commit(self, interruption_frames: list[dict]):
        persistence_error = None
        with workspace_span("fleet.turn.finalize") as finalization:
            fence_committed = False
            try:
                committed = await self.persist()
                fence_committed = committed
            except Exception as error:
                persistence_error = error
                _LOG.warning(
                    "Could not finalize turn %s (%s)", self.turn.run_id, type(error).__name__
                )
                if not self.turn.finalized:
                    failed_details = self.stream.turn_details(
                        self.details("cancelled" if self.status == "cancelled" else "failed")
                    )
                    # Keep the failed transcript free of an answer that did not commit.
                    if self.failure_parts is not None:
                        interruption_frames.extend(
                            self.activity_stream.rejected_publication(self.failure_parts)
                        )
                        self.failure_parts.append(failed_details)
                    self.terminal_frames[:] = [*interruption_frames, failed_details]
                    try:
                        fence_committed = await self.persist(failure=(error, failed_details))
                    except Exception as retry_error:
                        _LOG.warning(
                            "Could not confirm turn %s after finalization retry (%s)",
                            self.turn.run_id,
                            type(retry_error).__name__,
                        )
                committed = False
            if finalization is not None and not committed:
                record(finalization.set_status, "ERROR")

        if not fence_committed:
            self.terminal_frames = [ui_stream.error_frame("Could not confirm the turn outcome.")]
        elif persistence_error is not None or self.status != "completed":
            self.terminal_frames.append(
                ui_stream.error_frame(self.error_text or "Could not persist turn")
            )
        if persistence_error is not None:
            self.stage = "turn.finalize"
            self.error_type = type(persistence_error).__name__
            self.status = "failed"
        return _TurnCommit(fence_committed, committed)

    async def finalize(self):
        interruption_frames = []
        if self.status != "completed":
            await self.activity_stream.stop()
            interruption_frames = [
                *self.activity_stream.close(timed_out=self.timed_out, failed=True),
                *self.stream.interrupt_web_calls(),
            ]
            self.terminal_frames[:] = [
                *interruption_frames,
                self.stream.turn_details(
                    self.details("timeout" if self.timed_out else self.status)
                ),
            ]
        return await self.commit(interruption_frames)

    def record_outcome(self, committed: bool) -> None:
        trace = self.trace
        if trace is None:
            return
        outcome, stage = self.status, self.stage
        if outcome == "completed" and not committed:
            outcome, stage = "failed", "turn.finalize"
        trace_outcome = "timeout" if self.timed_out and outcome == "failed" else outcome
        record(
            trace.set_attributes,
            {
                "fleet.turn.status": outcome,
                **{
                    f"fleet.rlm.{key}": value for key, value in self.counters(trace_outcome).items()
                },
            },
        )
        record(trace.set_status, "OK" if outcome == "completed" else "ERROR")
        tags = {"fleet.outcome": trace_outcome}
        if outcome == "completed":
            response_preview = preview(self.result.answer if self.result is not None else "")
        else:
            tags["fleet.error.stage"] = stage
            record(trace.set_attribute, "fleet.error.stage", stage)
            if self.error_type is not None:
                record(trace.set_attribute, "error.type", self.error_type)
            response_preview = f"{trace_outcome} during {stage}"
        record(mlflow.update_current_trace, tags=tags, response_preview=response_preview)

    async def execute(self) -> list[dict]:
        try:
            async with asyncio.timeout_at(self.turn.deadline), AsyncExitStack() as history_files:
                await self.prepare()
                await self.stage_and_route(history_files)
                await self.invoke(history_files)
                await self.publish()
            self.status = "completed"
        except asyncio.CancelledError:
            self.status = "cancelled"
            self.error_type = "CancelledError"
            self.turn.finalizing = True
            if self.sandbox is not None and not self.hydrated:
                self.turn.sandbox_for_cleanup = self.sandbox.id
            raise
        except Exception as error:
            self.turn.finalizing = True
            self.timed_out = isinstance(error, TimeoutError)
            if not self.timed_out and self.stage == "workspace.publish":
                self.activity.finish(self.publication_id, "failed", error="operation_failed")
            # DSPy chains XML and field validation errors under AdapterParseError.
            failure = error if isinstance(error, AdapterParseError) else error.__cause__ or error
            self.error_type = type(failure).__name__
            if self.sandbox is not None and (
                not self.hydrated or self.timed_out or sandbox_cleanup_failed(error)
            ):
                self.turn.sandbox_for_cleanup = self.sandbox.id
            current_task = asyncio.current_task()
            if current_task is not None and current_task.cancelling():
                self.status = "cancelled"
                raise asyncio.CancelledError from error
            self.error_text = _turn_failure_message(error, self.billing_model)
            _LOG.warning("Turn %s failed (%s)", self.turn.run_id, self.error_type)
        finally:
            self.turn.finalizing = True
            publication = await self.finalize()
            with workspace_span("fleet.workspace.cleanup"):
                if publication.owns_outcome and self.turn.sandbox_for_cleanup is not None:
                    await _retire_workspace(self.runtime, self.turn.sandbox_for_cleanup)
                await _try_object_cleanup(self.runtime, self.turn.session_id)
            self.record_outcome(publication.committed)
            _record_budget(self.trace, self.budget)

        self.turn.permit.release()
        if publication.committed and self.status == "completed" and self.result is not None:
            if (
                self.turn.project_id
                and self.artifacts
                and getattr(self.result, "artifact_paths", None)
            ):
                self.background.add_task(
                    share_completed,
                    self.runtime,
                    self.turn.project_id,
                    self.turn.session_id,
                    self.turn.run_id,
                )
            self.background.add_task(
                _consolidate,
                self.runtime,
                self.turn,
                self.result.answer,
                self.memories,
                _active_trace_id(),
                self.budget,
            )
        return self.terminal_frames
