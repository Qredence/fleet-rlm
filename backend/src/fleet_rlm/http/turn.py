"""Execute and durably publish an admitted chat turn."""

import asyncio
import logging
import re
from collections.abc import Sequence
from contextlib import AsyncExitStack
from contextvars import Context
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from typing import Literal
from uuid import UUID

import dspy
import mlflow
from fastapi import BackgroundTasks, Request
from mlflow.entities import LiveSpan
from sqlalchemy.exc import DataError, DBAPIError, StatementError

from .. import agent, chatgpt_plan, memory, opt_runner, rlm, tools, ui_stream
from .. import db as store
from ..activity import RunActivity, evidence_secrets
from ..config import Settings
from ..dispatch import (
    DISPATCH_SKILL,
    DispatchRequest,
    ModelBudgetExceeded,
    ModelCallBudget,
    action_options,
    budgeted_model,
    parse_dispatch_request,
)
from ..interpreter import (
    AsyncSandbox,
    DaytonaError,
    SandboxStartupError,
    allocate_session_sandbox,
    delete_sandbox_by_id,
    make_interpreter_factory,
    prepare_sandbox,
    reusable_session_sandbox,
    sandbox_cleanup_failed,
)
from ..skills import (
    SkillRegistry,
    SkillSelection,
    load_host_tools,
    pinned_skills_for_request,
    select_skills,
    unavailable_skill_selection,
)
from ..storage import ObjectStorage, StorageError
from ..tracing import active_span, capture, experiment_link, preview, record, without_tracing
from ..tracing import span as workspace_span
from ..workspace_files import (
    ArtifactPublicationLimit,
    ArtifactScanLimit,
    ArtifactSizeMismatch,
    download_workspace_file,
    list_new_artifacts,
    publication_candidates,
    reconcile_managed_workspace,
    reset_managed_workspace,
    stage_prior_prompt,
    upload_workspace_file,
)
from .dependencies import (
    _WORKSPACE_STARTUP_HELP,
    Runtime,
    _session,
    _try_object_cleanup,
    _valid_file_path,
)
from .models import _effective_settings, _interactive_models, _request_decision_lm

_LOG = logging.getLogger(__name__)
_SKILL_ROUTING_SECONDS = 12
_MEMORY_ADMISSION_SECONDS = 1
_MEMORY_EXECUTION_SECONDS = 30


class _TurnPermit:
    def __init__(self, semaphore: asyncio.Semaphore) -> None:
        self.semaphore: asyncio.Semaphore | None = semaphore

    def release(self) -> None:
        if self.semaphore is not None:
            self.semaphore.release()
            self.semaphore = None


@dataclass
class Turn:
    run_id: UUID
    session_id: UUID
    prompt: str
    pinned_skills: list[str]
    skills: SkillRegistry
    deadline: float
    permit: _TurnPermit
    worker: asyncio.Task[list[dict]] | None = None
    finalizing: bool = False
    finalized: bool = False
    sandbox_for_cleanup: str | None = None


async def _finish_root(
    sessionmaker: store.SessionFactory,
    turn: Turn,
    status: store.TerminalStatus,
    *,
    child_snapshots: dict[str, list[dict]] | None = None,
    **result,
) -> bool:
    committed = await store.finish_run(
        sessionmaker,
        turn.run_id,
        status=status,
        retire_sandbox_id=turn.sandbox_for_cleanup,
        child_snapshots={
            UUID(child_id): parts for child_id, parts in (child_snapshots or {}).items()
        },
        **result,
    )
    turn.finalized = True
    return committed


def _skill_mention(name: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![\w@])@{re.escape(name)}(?![\w-])")


async def _chat_sandbox(
    runtime: Runtime,
    session: store.Session,
    settings: Settings,
    *,
    owner_run_id: UUID,
) -> AsyncSandbox:
    existing_sandbox_id = session.daytona_sandbox_id
    if existing_sandbox_id:
        if session.sandbox_needs_cleanup:
            try:
                await delete_sandbox_by_id(runtime.daytona, existing_sandbox_id)
            except DaytonaError as error:
                raise SandboxStartupError(
                    "Could not retire the previous Daytona workspace"
                ) from error
        elif sandbox := await reusable_session_sandbox(runtime.daytona, existing_sandbox_id):
            return sandbox
    name, recovering = await store.reserve_session_sandbox(
        runtime.sessionmaker, session.id, owner_run_id, expected=existing_sandbox_id
    )
    sandbox = await allocate_session_sandbox(runtime.daytona, settings, name, recovering=recovering)
    # The pending name stays recoverable until the workspace itself is ready.
    await prepare_sandbox(sandbox)
    # A stale worker leaves the reservation for the next owner to reconcile.
    _, won = await store.rebind_session_sandbox(
        runtime.sessionmaker,
        session.id,
        sandbox.id,
        expected=existing_sandbox_id,
        owner_run_id=owner_run_id,
        allocation_name=name,
    )
    if not won:
        raise SandboxStartupError("The Daytona workspace binding changed during startup")
    return sandbox


def _file_manifest(file: store.File) -> dict:
    return {
        "path": file.path,
        "kind": file.kind,
        "sha256": file.sha256,
        "size_bytes": file.size_bytes,
    }


async def _hydrate_workspace(
    runtime: Runtime,
    sandbox: AsyncSandbox,
    files: list[store.File],
    timeout: int,
    *,
    reused: bool = False,
) -> int:
    if any(not _valid_file_path(file.path) for file in files):
        raise StorageError("Invalid durable workspace path")
    if reused and files:
        matched = await reconcile_managed_workspace(
            sandbox, {file.path: (file.sha256, file.size_bytes) for file in files}, timeout=timeout
        )
        files = [file for file in files if file.path not in matched]
    else:
        await reset_managed_workspace(sandbox, timeout=timeout)
    with TemporaryDirectory(prefix="fleet-hydrate-") as temporary:
        remaining = iter(files)

        async def restore(worker: int) -> None:
            path = Path(temporary) / str(worker)
            for file in remaining:
                await runtime.storage.download(
                    file.object_key, path, sha256=file.sha256, size=file.size_bytes
                )
                await upload_workspace_file(
                    sandbox,
                    path,
                    file.path,
                    sha256=file.sha256,
                    size=file.size_bytes,
                    timeout=timeout,
                )

        try:
            async with asyncio.TaskGroup() as workers:
                for worker in range(min(4, len(files))):
                    workers.create_task(restore(worker))
        except ExceptionGroup as failures:
            # Preserve the transfer error and its cause after sibling transfers stop.
            error = failures.exceptions[0]
            raise error from error.__cause__
    return len(files)


async def _restore_turn_files(
    runtime: Runtime, sandbox: AsyncSandbox, files: list[store.File], timeout: int, *, reused: bool
) -> None:
    with workspace_span(
        "fleet.workspace.hydrate", attributes={"fleet.file_count": len(files)}
    ) as span:
        restored = await _hydrate_workspace(runtime, sandbox, files, timeout, reused=reused)
        if span is not None:
            record(span.set_attribute, "fleet.restored_file_count", restored)


async def _put_run_file(runtime: Runtime, turn: Turn, key: str, local: Path) -> tuple[str, int]:
    async def register(upload_id: str) -> None:
        await store.register_object_write(
            runtime.sessionmaker, turn.session_id, key, upload_id, run_id=turn.run_id
        )

    return await runtime.storage.put(key, local, register=register)


async def _retain_inline_documents(runtime: Runtime, turn: Turn) -> None:
    run_ids = await store.list_unpublished_inline_documents(runtime.sessionmaker, turn.session_id)
    if len(turn.prompt) > store.INLINE_DOCUMENT_MIN_CHARS:
        run_ids.append(turn.run_id)
    if not run_ids:
        return
    files: list[store.StagedFile] = []
    with TemporaryDirectory(prefix="fleet-inline-") as temporary:
        local = Path(temporary) / "prompt.txt"
        for run_id in run_ids:
            prompt = (
                turn.prompt
                if run_id == turn.run_id
                else await store.get_session_prior_prompt(
                    runtime.sessionmaker, turn.session_id, run_id
                )
            )
            local.write_text(prompt, encoding="utf-8", newline="")
            key = ObjectStorage.new_key(turn.session_id)
            digest, size = await _put_run_file(runtime, turn, key, local)
            files.append(
                store.StagedFile(
                    path=store.inline_document_path(run_id),
                    kind="input",
                    object_key=key,
                    sha256=digest,
                    size_bytes=size,
                )
            )
    await store.publish_root_inputs(runtime.sessionmaker, turn.session_id, turn.run_id, files)


def _session_tools(
    sessionmaker: store.SessionFactory,
    session_id: UUID,
    sandbox: AsyncSandbox,
    prior_turns: list[dict[str, str]],
    history_files: AsyncExitStack,
    timeout: int,
) -> list[dspy.Tool]:
    async def list_saved_results(before: str = "") -> list[dict[str, str]]:
        """List saved answers in this session. Pass the last run_id as before for older answers."""
        return await store.list_saved_results(
            sessionmaker, session_id, UUID(before) if before else None
        )

    async def open_saved_result(run_id: str) -> str:
        """Get a Daytona file containing a saved answer from list_saved_results."""
        answer = await store.get_saved_result(sessionmaker, session_id, UUID(run_id))
        return await history_files.enter_async_context(
            stage_prior_prompt(
                sandbox, answer, run_id=run_id, timeout=timeout, source_kind="result"
            )
        )

    tools = [dspy.Tool(list_saved_results), dspy.Tool(open_saved_result)]

    allowed = {entry["user_run_id"] for entry in prior_turns if "user_run_id" in entry}
    if not allowed:
        return tools
    paths: dict[str, str] = {}
    lock = asyncio.Lock()

    async def open_prior_user_message(run_id: str) -> str:
        """Get a Daytona file with the full user message for a user_run_id from prior_turns."""
        if run_id not in allowed:
            raise ValueError("Use a user_run_id from prior_turns")
        async with lock:
            if run_id not in paths:
                prompt = await store.get_session_prior_prompt(
                    sessionmaker, session_id, UUID(run_id)
                )
                paths[run_id] = await history_files.enter_async_context(
                    stage_prior_prompt(sandbox, prompt, run_id=run_id, timeout=timeout)
                )
            return paths[run_id]

    return [*tools, dspy.Tool(open_prior_user_message)]


async def _retire_workspace(runtime: Runtime, sandbox_id: str) -> None:
    try:
        await delete_sandbox_by_id(runtime.daytona, sandbox_id)
    except DaytonaError as error:
        _LOG.warning("Could not retire Daytona VM %s (%s)", sandbox_id, type(error).__name__)


async def _consolidate(
    runtime: Runtime,
    turn: Turn,
    answer: str,
    memories: list[dict],
    trace_id: str | None,
    budget: ModelCallBudget | None = None,
) -> None:
    try:
        async with asyncio.timeout(_MEMORY_ADMISSION_SECONDS):
            await runtime.memory_semaphore.acquire()
    except TimeoutError:
        _LOG.info("Skipped memory consolidation for turn %s (worker at capacity)", turn.run_id)
        return

    async def traced() -> None:
        with (
            capture(runtime.settings),
            workspace_span("fleet.memory.consolidate", root=True) as active,
        ):
            if active is None:
                with without_tracing():
                    await _consolidate_memory(runtime, turn, answer, memories, budget)
                return
            tags = {"fleet.run_id": str(turn.run_id), "fleet.trace.kind": "memory"}
            if trace_id:
                tags["fleet.parent_trace_id"] = trace_id
            record(mlflow.update_current_trace, tags=tags, session_id=str(turn.session_id))
            await _consolidate_memory(runtime, turn, answer, memories, budget)

    try:
        async with asyncio.timeout(_MEMORY_EXECUTION_SECONDS):
            if runtime.tracking_pending or not runtime.settings.mlflow_tracking_uri:
                with without_tracing():
                    await _consolidate_memory(runtime, turn, answer, memories, budget)
            else:
                await asyncio.create_task(traced(), context=Context())
    except TimeoutError:
        _LOG.warning("Memory consolidation timed out for turn %s", turn.run_id)
    finally:
        runtime.memory_semaphore.release()


def _memory_context(records: Sequence[store.Memory]) -> list[dict]:
    return [
        {
            "id": str(record.id),
            "content": record.content,
            "scope": "global" if record.session_id is None else "session",
            "approved": bool(record.approved),
        }
        for record in records
    ]


async def _consolidate_memory(
    runtime: Runtime,
    turn: Turn,
    answer: str,
    memories: list[dict],
    budget: ModelCallBudget | None = None,
) -> None:
    if budget is not None and not budget.allows("memory_gate"):
        _record_budget(active_span(), budget)
        return
    answer = store.transcript_value(answer)

    async def save(candidate: memory.MemoryCandidate) -> None:
        if candidate.content is None:
            return
        await store.save_or_update_memory(
            runtime.sessionmaker,
            session_id=turn.session_id if candidate.scope == "session" else None,
            content=candidate.content,
            approved=candidate.approved,
            memory_id=UUID(candidate.supersedes_id) if candidate.supersedes_id else None,
        )

    try:
        effective = await _effective_settings(runtime)
        active_artifacts = await opt_runner.resolve_active_artifacts(runtime, effective)
        effective = active_artifacts.settings
        decision_lm = active_artifacts.memory_decision_lm or await _request_decision_lm(
            runtime, effective
        )
        candidates = await store.search_memories(
            runtime.sessionmaker,
            turn.session_id,
            f"{turn.prompt}\n{answer}",
            limit=3,
            include_unapproved=True,
        )
        merged = _memory_context(candidates)
        seen_ids = {item["id"] for item in merged}
        for item in memories:
            if item["id"] not in seen_ids:
                merged.append(item)
                seen_ids.add(item["id"])
        await memory.consolidate_memory(
            effective,
            turn.prompt,
            answer,
            merged[:3],
            on_save=save,
            decision_lm=decision_lm,
            budget=budget,
        )
    except Exception as error:
        _LOG.warning("Memory consolidation failed for %s (%s)", turn.run_id, type(error).__name__)
        if runtime.settings.mlflow_tracking_uri and (active := active_span()):
            record(active.set_status, "ERROR")
            record(active.set_attribute, "error.type", type(error).__name__)
            record(
                mlflow.update_current_trace,
                tags={"fleet.outcome": "failed", "fleet.error.stage": "memory"},
            )
    else:
        if runtime.settings.mlflow_tracking_uri and active_span() is not None:
            record(mlflow.update_current_trace, tags={"fleet.outcome": "completed"})
    finally:
        _record_budget(active_span(), budget)


def _trace_link(runtime: Runtime, trace_id: str | None) -> str | None:
    return experiment_link(
        runtime.settings.mlflow_tracking_uri,
        runtime.mlflow_experiment_id,
        "traces?traceId=",
        trace_id,
    )


def _turn_failure_message(
    error: Exception, billing_model: tuple[Literal["primary", "decision"], str] | None
) -> str:
    cause: BaseException | None = error
    while cause is not None:
        if isinstance(cause, ModelBudgetExceeded):
            return "The dispatch model-call budget was exhausted before validation completed."
        if isinstance(cause, chatgpt_plan.PlanError):
            return str(cause)
        cause = cause.__cause__
    if type(error.__cause__ or error).__name__ in {"BillingError", "LMBillingError"}:
        if billing_model is None:
            return "Model billing failed. Check the workspace model settings."
        role, label = billing_model
        if role == "decision":
            return (
                f"Billing failed while using the Decision Model ({label}). "
                "Update it in Settings → Models."
            )
        return f"Billing failed while using {label}. Choose another model and retry."
    if isinstance(error, TimeoutError):
        return "Turn timed out"
    if isinstance(error, SandboxStartupError):
        return _WORKSPACE_STARTUP_HELP
    if isinstance(error, (ArtifactPublicationLimit, ArtifactScanLimit, ArtifactSizeMismatch)):
        return str(error)
    return "Turn failed"


def _active_trace_id() -> str | None:
    active = active_span()
    return active.trace_id if active is not None else None


def _record_budget(span: LiveSpan | None, budget: ModelCallBudget | None) -> None:
    if span is not None and budget is not None:
        record(span.set_attributes, budget.attributes())


def _select_dispatch(
    turn: Turn, files: list[store.File], prior_turns: list[dict]
) -> DispatchRequest | None:
    if files or prior_turns or set(turn.pinned_skills) - {DISPATCH_SKILL, f"@{DISPATCH_SKILL}"}:
        return None
    return parse_dispatch_request(turn.prompt)


def _required_dispatch_paths(
    dispatch: DispatchRequest | None,
    result: dspy.Prediction,
    telemetry: rlm.TurnTelemetry,
) -> set[str] | None:
    if dispatch is None:
        return None
    paths = {dispatch.csv_path, dispatch.report_path}
    if telemetry.completion != "submit" or set(result.artifact_paths) != paths:
        raise StorageError("Dispatch did not submit both validated artifacts")
    return paths


def _record_skill_route(routing: LiveSpan | None, selection: SkillSelection) -> None:
    if routing is None:
        return
    selected = [skill.name for skill in selection.active_skills]
    mode = "automatic"
    if selection.pins:
        mode = "mixed" if len(selection.pins) < len(selected) else "pinned"
    outcome = "selected" if selected else "none"
    if not selection.automatic_available:
        outcome = "unavailable"
    record(
        routing.set_attributes,
        {
            "fleet.skills.selected": selected,
            "fleet.skills.pinned": list(selection.pins),
            "fleet.skills.route": mode,
            "fleet.skills.outcome": outcome,
            "fleet.skills.decision_model": selection.decision_model or "",
        },
    )


async def _route_turn_skills(
    runtime: Runtime,
    effective: Settings,
    turn: Turn,
    prior_turns: list[dict[str, str]],
    files: list[store.File],
    budget: ModelCallBudget | None,
    promoted_decision_lm: dspy.BaseLM | None,
) -> SkillSelection:
    registry = turn.skills
    if budget is not None:
        registry = SkillRegistry(
            tuple(skill for skill in registry.skills if skill.name == DISPATCH_SKILL)
        )
    pinned = pinned_skills_for_request(registry, turn.pinned_skills)
    if all(skill in pinned for skill in registry.available_skills(effective)):
        return select_skills(effective, registry, turn.prompt, turn.pinned_skills)
    remaining = turn.deadline - asyncio.get_running_loop().time()
    seconds = min(_SKILL_ROUTING_SECONDS, remaining / 2)
    deadline = monotonic() + seconds
    lm = promoted_decision_lm
    try:
        async with asyncio.timeout(seconds):
            lm = lm or await _request_decision_lm(runtime, effective)
            return await asyncio.to_thread(
                select_skills,
                effective,
                registry,
                turn.prompt,
                turn.pinned_skills,
                prior_turns=prior_turns,
                files=[{"path": file.path, "kind": file.kind} for file in files],
                decision_lm=budgeted_model(lm, budget, "skill"),
                deadline=deadline,
            )
    except Exception as error:
        _LOG.info("Automatic skill selection unavailable (%s)", type(error).__name__)
        return unavailable_skill_selection(
            turn.skills, turn.pinned_skills, getattr(lm, "model", effective.decision_model)
        )


def _record_memory_evidence(
    activity: RunActivity,
    row_id: str | None,
    records: list[store.Memory],
    procedures: list[store.Memory],
    supplied: list[store.Memory],
) -> None:
    for item in (*records, *procedures, *supplied):
        activity.protect_text(item.content)
    activity.evidence(
        row_id,
        outputs={
            "Supplied sources": [
                {
                    "memory_id": str(item.id),
                    "scope": item.procedure_scope
                    or ("global" if item.session_id is None else "session"),
                    "kind": kind,
                    "skill": item.skill_name,
                }
                for kind, entries in (("Memory", supplied), ("Procedure", procedures))
                for item in entries
            ],
            "Matched memories": len(records),
        },
    )


async def _retrieve_turn_memories(
    runtime: Runtime, turn: Turn, selected: list[str]
) -> tuple[list[store.Memory], list[store.Memory], list[store.Memory]]:
    with workspace_span("fleet.memory.retrieve", span_type="RETRIEVER") as retrieval:
        if retrieval is not None:
            record(retrieval.set_inputs, {"selected_skills": selected})
        records = await store.search_memories(runtime.sessionmaker, turn.session_id, turn.prompt)
        procedure_query = turn.prompt
        for name in turn.pinned_skills:
            procedure_query = _skill_mention(name).sub(" ", procedure_query)
        procedures = await store.recall_procedures(
            runtime.sessionmaker,
            turn.session_id,
            procedure_query.strip(),
            [name for name, skill in turn.skills.pin_names().items() if skill.name in selected],
        )
        task_memories = records
        if "skill-creator" in selected:
            task_memories = await store.list_approved_session_memories(
                runtime.sessionmaker, turn.session_id
            )
        if retrieval is not None:
            record(
                retrieval.set_outputs,
                {"memories": len(task_memories), "procedures": len(procedures)},
            )
        return records, procedures, task_memories


def _finalization_error(
    status: store.TerminalStatus,
    stage: str,
    error_type: str | None,
    error: Exception,
) -> tuple[str, str | None]:
    return ("turn.finalize", type(error).__name__) if status == "completed" else (stage, error_type)


async def _stage_turn_artifacts(
    runtime: Runtime,
    turn: Turn,
    sandbox: AsyncSandbox,
    settings: Settings,
    known_files: dict[str, tuple[str, int]],
    required_paths: set[str] | None = None,
) -> list[store.StagedFile]:
    artifacts: list[store.StagedFile] = []

    with (
        workspace_span("fleet.workspace.publish") as publication,
        TemporaryDirectory(prefix="fleet-publish-") as temporary,
    ):
        local = Path(temporary) / "file"
        discovered = await list_new_artifacts(sandbox, known_files, settings=settings)
        pending = publication_candidates(discovered, settings)
        for path, expected_digest, expected_size in pending:
            await download_workspace_file(
                sandbox,
                path,
                local,
                timeout=settings.daytona_exec_timeout_seconds,
                expected_size=expected_size,
            )
            if local.stat().st_size != expected_size:
                raise ArtifactSizeMismatch
            key = ObjectStorage.new_key(turn.session_id)
            digest, size = await _put_run_file(runtime, turn, key, local)
            if (digest, size) != (expected_digest, expected_size):
                raise StorageError("Artifact changed during publication")
            artifacts.append(
                {
                    "path": path,
                    "kind": "artifact",
                    "object_key": key,
                    "sha256": digest,
                    "size_bytes": size,
                }
            )
        if publication is not None:
            record(publication.set_attribute, "fleet.file_count", len(artifacts))
        if required_paths is not None and required_paths != {item["path"] for item in artifacts}:
            raise StorageError("Dispatch artifacts were unavailable for publication")
    return artifacts


@dataclass
class _TurnCommit:
    owns_outcome: bool
    committed: bool
    frames: list[dict]
    error: Exception | None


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
        self.buffering_terminal = False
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

        self.stream = ui_stream.UiStream(self.root_id, self.send_frame)
        self.activity_stream = ui_stream.ActivityStream(self.activity, self.stream)

    async def send_frame(self, frame: dict) -> None:
        if self.buffering_terminal:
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
        effective = await _effective_settings(self.runtime)
        self.active_artifacts = await opt_runner.resolve_active_artifacts(self.runtime, effective)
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
        await _restore_turn_files(
            self.runtime,
            self.sandbox,
            self.files,
            self.effective.daytona_exec_timeout_seconds,
            reused=self.sandbox.id == existing_sandbox_id,
        )
        self.hydrated = True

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

        self.stage = "rlm"
        (root_model, model_label), sub_lm = await _interactive_models(
            self.request,
            self.runtime,
            self.effective,
            self.session.model_override,
            self.session.reasoning_override,
        )
        self.billing_model = ("primary", model_label)
        tool_skills: dict[str, str] = {}
        self.result = await agent.run_workspace_task(
            agent.Workspace(
                self.effective,
                inputs=agent.WorkspaceInputs(
                    task=self.turn.prompt,
                    files_manifest=self.manifest,
                    memories=[
                        *(f"Approved procedure\n{record.content}" for record in self.procedures),
                        *(
                            fact
                            for record in self.task_memories
                            if (fact := memory.memory_fact(record.content))
                        ),
                    ],
                    history=dspy.History.model_validate(self.session.history_json),
                    prior_turns=self.prior_turns,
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
                session_tools=_session_tools(
                    self.sessionmaker,
                    self.turn.session_id,
                    self.sandbox,
                    self.prior_turns,
                    history_files,
                    self.effective.daytona_exec_timeout_seconds,
                ),
                selection=self.selection,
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
        self.buffering_terminal = True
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

    async def persist(self) -> bool:
        completed = self.status == "completed"
        payload = {}
        if completed:
            assert self.result is not None
            payload = {
                "answer": self.result.answer,
                "history_json": self.result.history.model_dump(mode="json"),
                "files": self.artifacts,
            }
        return await _finish_root(
            self.sessionmaker,
            self.turn,
            self.status,
            child_snapshots=None if completed else self.stream.pending_child_snapshots(),
            ui_parts=self.stream.snapshot(self.root_id),
            error=self.error_text,
            **payload,
        )

    async def retry_failure(self, error: Exception, failed_details: dict) -> bool:
        if self.sandbox is not None:
            self.turn.sandbox_for_cleanup = self.sandbox.id
        # Use a minimal transcript when the database rejected the original payload.
        rejected = isinstance(error, DataError) or (
            isinstance(error, StatementError) and not isinstance(error, DBAPIError)
        )
        return await _finish_root(
            self.sessionmaker,
            self.turn,
            "cancelled" if self.status == "cancelled" else "failed",
            error="Could not persist turn",
            ui_parts=[failed_details]
            if rejected
            else self.failure_parts or self.stream.snapshot(self.root_id),
            child_snapshots=None if rejected else self.stream.pending_child_snapshots(),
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
                        fence_committed = await self.retry_failure(error, failed_details)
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
        return _TurnCommit(fence_committed, committed, self.terminal_frames, persistence_error)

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
                await self.route()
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
            self.error_type = type(error.__cause__ or error).__name__
            if self.sandbox is not None and (
                not self.hydrated or self.timed_out or sandbox_cleanup_failed(error)
            ):
                self.turn.sandbox_for_cleanup = self.sandbox.id
            current_task = asyncio.current_task()
            if current_task is not None and current_task.cancelling():
                self.status = "cancelled"
                raise asyncio.CancelledError from error
            self.error_text = _turn_failure_message(error, self.billing_model)
            _LOG.warning(
                "Turn %s failed (%s)", self.turn.run_id, type(error.__cause__ or error).__name__
            )
        finally:
            self.turn.finalizing = True
            publication = await self.finalize()
            if publication.error is not None:
                self.stage, self.error_type = _finalization_error(
                    self.status, self.stage, self.error_type, publication.error
                )
                self.status = "failed"
            with workspace_span("fleet.workspace.cleanup"):
                if publication.owns_outcome and self.turn.sandbox_for_cleanup is not None:
                    await _retire_workspace(self.runtime, self.turn.sandbox_for_cleanup)
                await _try_object_cleanup(self.runtime, self.turn.session_id)
            self.record_outcome(publication.committed)
            _record_budget(self.trace, self.budget)

        self.turn.permit.release()
        if publication.committed and self.status == "completed" and self.result is not None:
            self.background.add_task(
                _consolidate,
                self.runtime,
                self.turn,
                self.result.answer,
                self.memories,
                _active_trace_id(),
                self.budget,
            )
        return publication.frames
