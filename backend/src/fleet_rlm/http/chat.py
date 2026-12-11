"""Chat turn admission, persistence, and SSE delivery."""

import asyncio
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, suppress
from contextvars import Context
from dataclasses import asdict, dataclass
from os import getenv
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from typing import Annotated, Any, Literal
from urllib.parse import quote, urlsplit, urlunsplit
from uuid import UUID

import dspy
import mlflow
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response
from fastapi.sse import EventSourceResponse, ServerSentEvent
from mlflow.entities import LiveSpan
from mlflow.exceptions import MlflowException
from pydantic import BaseModel, Field
from sqlalchemy.exc import DataError, DBAPIError, IntegrityError, StatementError

from .. import agent, chatgpt_plan, opt_runner, ui_stream
from .. import db as store
from ..activity import RunActivity
from ..activity_evidence import evidence_secrets, historical_evidence
from ..config import Settings
from ..dispatch import DISPATCH_SKILL, DispatchRequest, action_options, parse_dispatch_request
from ..interpreter import (
    WORKSPACE,
    ArtifactScanLimit,
    ArtifactSizeMismatch,
    AsyncSandbox,
    DaytonaError,
    SandboxStartupError,
    allocate_session_sandbox,
    delete_sandbox_by_id,
    download_workspace_file,
    list_new_artifacts,
    make_interpreter_factory,
    prepare_sandbox,
    reconcile_managed_workspace,
    reset_managed_workspace,
    reusable_session_sandbox,
    sandbox_cleanup_failed,
    stage_prior_prompt,
    upload_workspace_file,
)
from ..model_budget import ModelBudgetExceeded, ModelCallBudget, budgeted_model
from ..skills import (
    SkillRegistry,
    SkillSelection,
    explicit_skill_pins,
    load_host_tools,
    select_skills,
    unavailable_skill_selection,
)
from ..storage import ObjectStorage, StorageError
from ..tracing import active_span, capture, preview, record, without_tracing
from ..tracing import span as workspace_span
from .dependencies import _STREAM_HEADER, Runtime, RuntimeDep, _skill_registry
from .settings import _effective_settings, _interactive_models, _request_decision_lm
from .workspace import (
    _WORKSPACE_STARTUP_HELP,
    _session,
    _try_object_cleanup,
    _valid_file_path,
)

router = APIRouter()
_LOG = logging.getLogger(__name__)


class MessagePart(BaseModel):
    type: str
    text: str | None = None


class Message(BaseModel):
    role: str
    parts: list[MessagePart]


class ChatPayload(BaseModel):
    messages: list[Message]
    pinned_skills: list[str] = Field(default_factory=list)

    def latest_prompt(self) -> str:
        for message in reversed(self.messages):
            if message.role == "user":
                prompt = "\n".join(
                    part.text for part in message.parts if part.type == "text" and part.text
                ).strip()
                if prompt:
                    return prompt
                break
        raise HTTPException(422, "The latest user message must contain text")


_CHAT_ADMISSION_SECONDS = 15
_SKILL_ROUTING_SECONDS = 12


_MEMORY_ADMISSION_SECONDS = 1


_MEMORY_EXECUTION_SECONDS = 30


def _chat_body_limit() -> int | None:
    raw = getenv("FLEET_CHAT_MAX_BODY_BYTES")
    if raw is None:
        return None  # Inherit the app's request limit.
    try:
        limit = int(raw)
    except ValueError:
        limit = 0
    if limit <= 0:
        raise ValueError("FLEET_CHAT_MAX_BODY_BYTES must be a positive integer")
    return limit


class _TurnPermit:
    def __init__(self, semaphore: asyncio.Semaphore) -> None:
        self.semaphore: asyncio.Semaphore | None = semaphore

    def release(self) -> None:
        if self.semaphore is not None:
            self.semaphore.release()
            self.semaphore = None


async def _wait_for_disconnect(request: Request) -> None:
    # FastAPI has consumed the request body. Stop this reader before the SSE response owns receive.
    while (await request.receive())["type"] != "http.disconnect":
        pass


async def _acquire_turn_permit(request: Request, semaphore: asyncio.Semaphore) -> _TurnPermit:
    slot = asyncio.create_task(semaphore.acquire())
    disconnect = asyncio.create_task(_wait_for_disconnect(request))
    transferred = False
    try:
        done, _ = await asyncio.wait(
            {slot, disconnect}, timeout=_CHAT_ADMISSION_SECONDS, return_when=asyncio.FIRST_COMPLETED
        )
        if disconnect in done:
            disconnect.result()
            raise HTTPException(499, "Client disconnected")
        if slot not in done:
            raise HTTPException(
                503, "Fleet is busy. Try again shortly.", headers={"Retry-After": "1"}
            )
        slot.result()
        disconnect.cancel()
        await asyncio.gather(disconnect, return_exceptions=True)
        if not disconnect.cancelled() or await request.is_disconnected():
            raise HTTPException(499, "Client disconnected")
        transferred = True
        return _TurnPermit(semaphore)
    finally:
        if not transferred:
            disconnect.cancel()
            slot.cancel()
            if slot.done() and not slot.cancelled() and slot.exception() is None:
                semaphore.release()
            await asyncio.gather(slot, disconnect, return_exceptions=True)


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


async def _prepare_turn(
    session_id: UUID,
    payload: ChatPayload,
    request: Request,
    response: Response,
    runtime: RuntimeDep,
) -> AsyncIterator[Turn]:
    prompt = payload.latest_prompt()
    registry = await _skill_registry(runtime)
    skills_by_name = registry.pin_names()
    pinned = list(explicit_skill_pins(registry, prompt, payload.pinned_skills))
    if set(pinned) - skills_by_name.keys():
        raise HTTPException(422, "Unknown pinned Skill")
    for name in pinned:
        if reason := skills_by_name[name].unavailable_reason(runtime.settings):
            raise HTTPException(422, reason)

    permit = await _acquire_turn_permit(request, runtime.turn_semaphore)
    try:
        deadline = (
            asyncio.get_running_loop().time() + runtime.settings.stale_run_timeout_seconds - 5
        )
        run = await _admit_root(request, runtime, session_id, prompt)
        turn = Turn(run.id, session_id, prompt, pinned, registry, deadline, permit)
        response.headers[_STREAM_HEADER] = "v1"
        try:
            yield turn
        finally:
            await _close_turn(runtime.sessionmaker, turn)
    finally:
        permit.release()


async def _admit_root(
    request: Request, runtime: Runtime, session_id: UUID, prompt: str
) -> store.Run:
    sessionmaker = runtime.sessionmaker
    await store.get_session_or_raise(sessionmaker, session_id)
    if await request.is_disconnected():
        raise HTTPException(499, "Client disconnected")
    try:
        try:
            return await store.acquire_root_run(sessionmaker, session_id, prompt)
        except store.UploadConflictError:
            raise
        except store.TurnConflictError as error:
            reaped = await store.reap_stale_runs(
                sessionmaker,
                runtime.settings.stale_run_timeout_seconds,
                session_id=session_id,
            )
            if reaped <= 0:
                raise HTTPException(409, "Session already has a running turn") from error
            try:
                return await store.acquire_root_run(sessionmaker, session_id, prompt)
            except store.UploadConflictError:
                raise
            except store.TurnConflictError as retry_error:
                raise HTTPException(409, "Session already has a running turn") from retry_error
    except store.UploadConflictError as error:
        raise HTTPException(409, "Session already has an upload in progress") from error
    except IntegrityError:
        # Resolve a deletion that raced the existence check.
        await store.get_session_or_raise(sessionmaker, session_id)
        raise


async def _close_turn(sessionmaker: store.SessionFactory, turn: Turn) -> None:
    try:
        if turn.worker is not None:
            if not turn.finalizing and not turn.worker.done():
                turn.worker.cancel()
            with suppress(asyncio.CancelledError):
                await turn.worker
    finally:
        if not turn.finalized:
            await _finish_root(sessionmaker, turn, "cancelled")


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


def _saved_result_tools(
    sessionmaker: store.SessionFactory,
    session_id: UUID,
    sandbox: AsyncSandbox,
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

    return [dspy.Tool(list_saved_results), dspy.Tool(open_saved_result)]


def _prior_prompt_reader(
    sessionmaker: store.SessionFactory,
    session_id: UUID,
    sandbox: AsyncSandbox,
    prior_turns: list[dict[str, str]],
    history_files: AsyncExitStack,
    timeout: int,
) -> Callable[[str], Awaitable[str]] | None:
    allowed = {entry["user_run_id"] for entry in prior_turns if "user_run_id" in entry}
    if not allowed:
        return None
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

    return open_prior_user_message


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

    async def save(candidate: agent.MemoryCandidate) -> None:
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
        merged = [
            {
                "id": str(record.id),
                "content": record.content,
                "scope": "global" if record.session_id is None else "session",
                "approved": bool(record.approved),
            }
            for record in candidates
        ]
        seen_ids = {item["id"] for item in merged}
        for memory in memories:
            if memory["id"] not in seen_ids:
                merged.append(memory)
                seen_ids.add(memory["id"])
        await agent.consolidate_memory(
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


async def _run_turn(
    request: Request,
    runtime: Runtime,
    turn: Turn,
    queue: asyncio.Queue[dict],
    background: BackgroundTasks,
) -> list[dict]:
    if runtime.tracking_pending or not runtime.settings.mlflow_tracking_uri:
        with without_tracing():
            return await _execute_turn(request, runtime, turn, queue, background, trace=None)
    with (
        capture(runtime.settings),
        workspace_span(
            "fleet.turn",
            root=True,
            attributes={"fleet.run_id": str(turn.run_id), "fleet.turn.status": "failed"},
        ) as trace,
    ):
        if trace is None:
            with without_tracing():
                return await _execute_turn(request, runtime, turn, queue, background, trace=None)
        record(
            mlflow.update_current_trace,
            tags={"fleet.run_id": str(turn.run_id), "fleet.trace.kind": "turn"},
            session_id=str(turn.session_id),
            request_preview=preview(turn.prompt),
        )
        try:
            return await _execute_turn(request, runtime, turn, queue, background, trace=trace)
        except Exception:
            record(
                mlflow.update_current_trace,
                tags={"fleet.outcome": "failed", "fleet.error.stage": "turn.finalize"},
                response_preview="failed during turn.finalize",
            )
            raise
        finally:
            _LOG.info("Turn %s MLflow trace %s", turn.run_id, trace.trace_id)


def _trace_link(runtime: Runtime, trace_id: str | None) -> str | None:
    if (
        trace_id is None
        or not runtime.mlflow_experiment_id
        or not runtime.settings.mlflow_tracking_uri
    ):
        return None
    try:
        uri = urlsplit(runtime.settings.mlflow_tracking_uri)
        if uri.scheme not in {"http", "https"} or not uri.hostname or uri.username is not None:
            return None
    except ValueError:
        return None
    experiment = quote(runtime.mlflow_experiment_id, safe="")
    trace_id = quote(trace_id, safe="")
    return urlunsplit(
        (
            uri.scheme,
            uri.netloc,
            uri.path.rstrip("/") + "/",
            "",
            f"/experiments/{experiment}/traces?traceId={trace_id}",
        )
    )


@router.get("/traces/{trace_id}/link")
async def resolve_trace_link(trace_id: str, runtime: RuntimeDep) -> dict[str, str | None]:
    link = _trace_link(runtime, trace_id)
    uri = runtime.settings.mlflow_tracking_uri
    if not link or not uri or not re.fullmatch(r"tr-[a-f0-9]{32}", trace_id):
        return {"url": None}
    try:
        async with asyncio.timeout(3):
            trace = await asyncio.to_thread(
                mlflow.MlflowClient(tracking_uri=uri).get_trace, trace_id, display=False
            )
    except (MlflowException, OSError, TimeoutError):
        return {"url": None}
    experiment = trace.info.trace_location.mlflow_experiment
    if experiment is None or experiment.experiment_id != runtime.mlflow_experiment_id:
        return {"url": None}
    return {"url": link}


@router.get("/sessions/{session_id}/runs/{run_id}/trace")
async def run_trace_evidence(session_id: UUID, run_id: UUID, runtime: RuntimeDep) -> dict:
    context = await store.get_turn_trace_context(runtime.sessionmaker, session_id, run_id)
    if context is None:
        raise HTTPException(404, "Run not found")
    prompt, parts = context
    trace_url = next(
        (p.get("data", {}).get("trace_url") for p in parts if p.get("type") == "data-turn-details"),
        None,
    )
    match = re.search(r"[?&]traceId=(tr-[a-f0-9]{32})\Z", trace_url or "")
    uri = runtime.settings.mlflow_tracking_uri
    if not match or not uri or not runtime.mlflow_experiment_id:
        return {"spans": []}
    try:
        async with asyncio.timeout(3):
            trace = await asyncio.to_thread(
                mlflow.MlflowClient(tracking_uri=uri).get_trace, match[1], display=False
            )
    except (MlflowException, OSError, TimeoutError):
        return {"spans": []}
    experiment = trace.info.trace_location.mlflow_experiment if trace is not None else None
    if not (
        experiment
        and experiment.experiment_id == runtime.mlflow_experiment_id
        and trace.info.tags.get("fleet.run_id") == str(run_id)
        and trace.info.tags.get("fleet.trace.kind") == "turn"
        and trace.info.trace_metadata.get("mlflow.trace.session") == str(session_id)
    ):
        return {"spans": []}
    return {"spans": historical_evidence(trace, prompt, evidence_secrets(runtime.settings))}


async def _persist_turn_outcome(
    sessionmaker: store.SessionFactory,
    turn: Turn,
    status: store.TerminalStatus,
    stream: ui_stream.UiStream,
    *,
    result: dspy.Prediction | None,
    artifacts: list[store.StagedFile],
    error: str | None,
) -> bool:
    completed = status == "completed"
    persisted: dict[str, Any] = {}
    if completed and result is not None:
        persisted = {
            "answer": result.answer,
            "history_json": result.history.model_dump(mode="json"),
            "files": artifacts,
        }
    return await _finish_root(
        sessionmaker,
        turn,
        status,
        child_snapshots=None if completed else stream.pending_child_snapshots(),
        ui_parts=stream.snapshot(str(turn.run_id)),
        error=error,
        **persisted,
    )


async def _persist_failed_finalization(
    sessionmaker: store.SessionFactory,
    turn: Turn,
    status: store.TerminalStatus,
    sandbox: AsyncSandbox | None,
    error: Exception,
    failed_details: dict,
    parts: list[dict],
    child_snapshots: dict[str, list[dict]],
) -> bool:
    if sandbox is not None:
        turn.sandbox_for_cleanup = sandbox.id
    # Retry with a minimal transcript if binding or storing the previous payload failed.
    payload_rejected = isinstance(error, DataError) or (
        isinstance(error, StatementError) and not isinstance(error, DBAPIError)
    )
    return await _finish_root(
        sessionmaker,
        turn,
        "cancelled" if status == "cancelled" else "failed",
        error="Could not persist turn",
        ui_parts=[failed_details] if payload_rejected else parts,
        child_snapshots=None if payload_rejected else child_snapshots,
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
    dispatch: DispatchRequest | None, result: dspy.Prediction, telemetry: agent.TurnTelemetry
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
    known = registry.pin_names()
    pinned = {known[name] for name in turn.pinned_skills}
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


def _record_turn_outcome(
    trace: LiveSpan | None,
    status: store.TerminalStatus,
    committed: bool,
    timed_out: bool,
    stage: str,
    error_type: str | None,
    telemetry: agent.TurnTelemetry,
    *,
    answer: str | None,
) -> None:
    if trace is None:
        return
    if status == "completed" and not committed:
        status, stage = "failed", "turn.finalize"
    outcome = status
    trace_outcome = "timeout" if timed_out and outcome == "failed" else outcome
    record(
        trace.set_attributes,
        {
            "fleet.turn.status": outcome,
            "fleet.rlm.root_actions": telemetry.root_actions,
            "fleet.rlm.child_rlms": telemetry.child_rlms,
            "fleet.rlm.sub_lm_queries": telemetry.sub_lm_queries,
            "fleet.rlm.completion": telemetry.completion
            if outcome == "completed"
            else trace_outcome,
        },
    )
    record(trace.set_status, "OK" if outcome == "completed" else "ERROR")
    tags = {"fleet.outcome": trace_outcome}
    if outcome == "completed":
        response_preview = preview(answer or "")
    else:
        tags["fleet.error.stage"] = stage
        record(trace.set_attribute, "fleet.error.stage", stage)
        if error_type is not None:
            record(trace.set_attribute, "error.type", error_type)
        response_preview = f"{trace_outcome} during {stage}"
    record(mlflow.update_current_trace, tags=tags, response_preview=response_preview)


class ArtifactPublicationLimit(RuntimeError):
    """New or changed artifacts exceeded the server's publication budget."""


def _validate_artifact_budget(sizes: list[int], settings: Settings) -> None:
    if settings.artifact_max_files and len(sizes) > settings.artifact_max_files:
        raise ArtifactPublicationLimit(
            f"New or changed artifacts exceed the count limit ({settings.artifact_max_files:,})."
        )
    if (
        settings.artifact_max_file_bytes
        and max(sizes, default=0) > settings.artifact_max_file_bytes
    ):
        raise ArtifactPublicationLimit(
            f"An artifact exceeds the per-file limit ({settings.artifact_max_file_bytes:,} bytes)."
        )
    if settings.artifact_max_total_bytes and sum(sizes) > settings.artifact_max_total_bytes:
        raise ArtifactPublicationLimit(
            "Artifacts exceed the per-turn size limit "
            f"({settings.artifact_max_total_bytes:,} bytes)."
        )


async def _publication_candidates(
    sandbox: AsyncSandbox, known_files: dict[str, tuple[str, int]], settings: Settings
) -> list[tuple[str, str, int]]:
    pending = []
    for artifact in await list_new_artifacts(
        sandbox,
        known_files,
        max_entries=settings.artifact_scan_max_entries,
        max_bytes=settings.artifact_scan_max_bytes,
    ):
        path = artifact["path"].removeprefix(f"{WORKSPACE}/")
        if not (_valid_file_path(path) and path.startswith("artifacts/")):
            continue
        size = artifact["size_bytes"]
        if type(size) is not int or size < 0:
            raise StorageError("Invalid artifact size")
        pending.append((path, artifact["sha256"], size))
    _validate_artifact_budget([size for _, _, size in pending], settings)
    return pending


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
        pending = await _publication_candidates(sandbox, known_files, settings)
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


async def _commit_publication(
    sessionmaker: store.SessionFactory,
    turn: Turn,
    status: store.TerminalStatus,
    stream: ui_stream.UiStream,
    *,
    result: dspy.Prediction | None,
    artifacts: list[store.StagedFile],
    error_text: str | None,
    sandbox: AsyncSandbox | None,
    activity_stream: ui_stream.ActivityStream,
    details: Callable[[str], dict],
    failure_parts: list[dict] | None,
    interruption_frames: list[dict],
    terminal_frames: list[dict],
) -> _TurnCommit:
    persistence_error = None
    with workspace_span("fleet.turn.finalize") as finalization:
        fence_committed = False
        try:
            committed = await _persist_turn_outcome(
                sessionmaker,
                turn,
                status,
                stream,
                result=result,
                artifacts=artifacts,
                error=error_text,
            )
            fence_committed = committed
        except Exception as error:
            persistence_error = error
            _LOG.warning("Could not finalize turn %s (%s)", turn.run_id, type(error).__name__)
            if not turn.finalized:
                failed_details = stream.turn_details(
                    details("cancelled" if status == "cancelled" else "failed")
                )
                # Keep the failed transcript free of an answer that did not commit.
                if failure_parts is not None:
                    interruption_frames.extend(activity_stream.rejected_publication(failure_parts))
                    failure_parts.append(failed_details)
                terminal_frames[:] = [*interruption_frames, failed_details]
                try:
                    fence_committed = await _persist_failed_finalization(
                        sessionmaker,
                        turn,
                        status,
                        sandbox,
                        error,
                        failed_details,
                        failure_parts or stream.snapshot(str(turn.run_id)),
                        stream.pending_child_snapshots(),
                    )
                except Exception as retry_error:
                    _LOG.warning(
                        "Could not confirm turn %s after finalization retry (%s)",
                        turn.run_id,
                        type(retry_error).__name__,
                    )
            status = "failed"
            committed = False
        if finalization is not None and not committed:
            record(finalization.set_status, "ERROR")

    if not fence_committed:
        terminal_frames = [ui_stream.error_frame("Could not confirm the turn outcome.")]
    elif status != "completed":
        terminal_frames.append(ui_stream.error_frame(error_text or "Could not persist turn"))
    return _TurnCommit(fence_committed, committed, terminal_frames, persistence_error)


async def _execute_turn(
    request: Request,
    runtime: Runtime,
    turn: Turn,
    queue: asyncio.Queue[dict],
    background: BackgroundTasks,
    *,
    trace: LiveSpan | None,
) -> list[dict]:
    sessionmaker = runtime.sessionmaker
    root_id = str(turn.run_id)
    status: store.TerminalStatus = "failed"
    error_text = None
    billing_model: tuple[Literal["primary", "decision"], str] | None = None
    result = None
    terminal_frames: list[dict] = []
    artifacts: list[store.StagedFile] = []
    memories: list[dict] = []
    sandbox: AsyncSandbox | None = None
    hydrated = False
    buffering_terminal = False
    failure_parts = None
    timed_out = False
    stage = "prepare"
    error_type: str | None = None
    telemetry = agent.TurnTelemetry()
    activity = RunActivity(prompt=turn.prompt, secrets=evidence_secrets(runtime.settings))
    publication_id: str | None = None
    budget: ModelCallBudget | None = None

    async def send_frame(frame: dict) -> None:
        if buffering_terminal:
            # Publish newly discovered paths and completion after their Neon writes.
            terminal_frames.append(frame)
        else:
            await queue.put(frame)

    stream = ui_stream.UiStream(root_id, send_frame)
    activity_stream = ui_stream.ActivityStream(activity, stream)

    def details(outcome: str) -> dict:
        completion = telemetry.completion if outcome == "completed" else outcome
        return {
            "runtime": "dspy.RLM" if telemetry.started_at is not None else None,
            "root_actions": telemetry.root_actions,
            "child_rlms": telemetry.child_rlms,
            "sub_lm_queries": telemetry.sub_lm_queries,
            "elapsed_ms": telemetry.elapsed_ms,
            "completion": completion,
            "trace_url": _trace_link(runtime, trace.trace_id if trace else None),
        }

    async def start_child(child: agent.ChildRun) -> UUID:
        call_id = stream.reserve_call(child.parent_id)
        row = await store.create_child_run(
            sessionmaker, UUID(child.parent_id), kind=child.kind, prompt=child.prompt
        )
        stream.add_child(str(row.id), child.parent_id, call_id)
        return row.id

    async def finish_child(
        child: agent.ChildRun,
        status: agent.ChildStatus,
        answer: str | None,
        error: str | None,
    ) -> None:
        committed = await store.finish_run(
            sessionmaker,
            UUID(child.id),
            status=status,
            answer=answer,
            ui_parts=stream.snapshot(child.id),
            error=error,
        )
        if not committed:
            raise store.TurnConflictError("Child run is no longer active")
        if status == "cancelled":
            stream.discard_child(child.id)

    try:
        async with asyncio.timeout_at(turn.deadline), AsyncExitStack() as history_files:
            await send_frame(stream.start())
            effective = await _effective_settings(runtime)
            active_artifacts = await opt_runner.resolve_active_artifacts(runtime, effective)
            effective = active_artifacts.settings
            optimized_program_state = active_artifacts.rlm_state
            # Read history after acquiring the root so it includes the previous completed turn.
            async with sessionmaker() as db:
                session = await _session(db, turn.session_id)
            prior_turns = await store.get_session_prior_turns(
                sessionmaker,
                turn.session_id,
                max_turns=effective.history_max_turns,
                max_chars=effective.history_max_chars,
            )
            stage = "workspace.retain"
            await _retain_inline_documents(runtime, turn)
            stage = "sandbox.acquire"
            with (
                activity.step("sandbox") as (sandbox_row, acquired),
                workspace_span("daytona.sandbox.acquire") as acquisition,
            ):
                existing_sandbox_id = session.daytona_sandbox_id
                sandbox = await _chat_sandbox(runtime, session, effective, owner_run_id=turn.run_id)
                acquired["reused"] = sandbox.id == existing_sandbox_id
                activity.evidence(sandbox_row, outputs={"Reused sandbox": acquired["reused"]})
                if acquisition is not None:
                    record(
                        acquisition.set_attributes,
                        {
                            "daytona.sandbox_id": sandbox.id,
                            "daytona.sandbox.reused": sandbox.id == existing_sandbox_id,
                        },
                    )
            stage = "workspace.hydrate"
            files = await store.list_session_files(sessionmaker, turn.session_id)
            dispatch = _select_dispatch(turn, files, prior_turns)
            budget = ModelCallBudget() if dispatch is not None else None
            await _restore_turn_files(
                runtime,
                sandbox,
                files,
                effective.daytona_exec_timeout_seconds,
                reused=sandbox.id == existing_sandbox_id,
            )
            hydrated = True
            stage = "skills.route"
            with (
                activity.step("skill_route", pinned=bool(turn.pinned_skills)) as (route_id, routed),
                workspace_span("fleet.skills.route") as routing,
            ):
                with activity.models("decision", parent_id=route_id):
                    selection = await _route_turn_skills(
                        runtime,
                        effective,
                        turn,
                        prior_turns,
                        files,
                        budget,
                        active_artifacts.skills_decision_lm,
                    )
                selected_skill_names = [skill.name for skill in selection.active_skills]
                routed.update(
                    skills=selected_skill_names,
                    pinned_skills=list(selection.pins),
                    routing_unavailable=not selection.automatic_available,
                )
                activity.evidence(
                    route_id,
                    inputs={"Pinned skills": list(selection.pins)},
                    outputs={
                        "Decision model": selection.decision_model,
                        "Model-selected skills": {
                            name: selection.scores[name]
                            for name in selected_skill_names
                            if name not in selection.pins
                        },
                    },
                )
                _record_skill_route(routing, selection)
            stage = "memory.retrieve"
            with activity.step("memory") as (memory_row, retrieved):
                records, procedures, task_memories = await _retrieve_turn_memories(
                    runtime, turn, selected_skill_names
                )
                retrieved.update(memories=len(task_memories), procedures=len(procedures))
                _record_memory_evidence(activity, memory_row, records, procedures, task_memories)
            memories = [
                {
                    "id": str(record.id),
                    "content": record.content,
                    "scope": "global" if record.session_id is None else "session",
                    "approved": bool(record.approved),
                }
                for record in records
            ]
            manifest = [_file_manifest(file) for file in files]
            activity.workspace_inputs = {
                "Workspace files": [entry["path"] for entry in manifest],
                "Selected skills": selected_skill_names,
                **({"dispatch_inputs": asdict(dispatch)} if dispatch is not None else {}),
            }
            known_files = {file.path: (file.sha256, file.size_bytes) for file in files}

            async def emit(run_id: str, event: agent.RunEvent) -> None:
                # The root result waits for artifact commit. A Python preview forwards a
                # single frame without suspending before the queue put.
                if (run_id == root_id and isinstance(event, agent.RunResultEvent)) or (
                    isinstance(event, agent.PythonExecProgressEvent) and queue.full()
                ):
                    return
                await stream.publish(run_id, event)
                if isinstance(event, agent.RunStartedEvent) and event.kind == "workspace":
                    await stream.skills(
                        run_id,
                        [
                            (skill.name, selection.scores[skill.name])
                            for skill in selection.active_skills
                        ],
                        pins=selection.pins,
                    )
                    await stream.files(run_id, manifest)

            stage = "rlm"
            (root_model, model_label), sub_lm = await _interactive_models(
                request, runtime, effective, session.model_override, session.reasoning_override
            )
            billing_model = ("primary", model_label)
            tool_skills: dict[str, str] = {}
            result = await agent.run_workspace_task(
                effective,
                task=turn.prompt,
                files_manifest=manifest,
                memories=[
                    *(f"Approved procedure\n{record.content}" for record in procedures),
                    *(
                        fact
                        for record in task_memories
                        if (fact := agent.memory_fact(record.content))
                    ),
                ],
                interpreter_factory=make_interpreter_factory(
                    sandbox,
                    effective,
                    asyncio.get_running_loop(),
                    turn_deadline=turn.deadline,
                    observe_startup=activity.worker_startup,
                    dispatch=dispatch,
                ),
                run_id=root_id,
                emit=emit,
                history=dspy.History.model_validate(session.history_json),
                prior_turns=prior_turns,
                session_tools=_saved_result_tools(
                    sessionmaker,
                    turn.session_id,
                    sandbox,
                    history_files,
                    effective.daytona_exec_timeout_seconds,
                ),
                open_prior_user_message=_prior_prompt_reader(
                    sessionmaker,
                    turn.session_id,
                    sandbox,
                    prior_turns,
                    history_files,
                    effective.daytona_exec_timeout_seconds,
                ),
                selection=selection,
                host_tools=load_host_tools(
                    runtime.skills, selection, effective, owners=tool_skills
                ),
                model_override=root_model,
                sub_lm=sub_lm,
                budget=budget,
                optimized_state=optimized_program_state,
                callbacks=agent.ChildCallbacks(start_child, finish_child),
                telemetry=telemetry,
                activity=activity,
                tool_skills=tool_skills,
                **action_options(dispatch),
            )
            billing_model = None
            stage = "workspace.publish"
            publication_id = activity.start("publish")
            artifacts = await _stage_turn_artifacts(
                runtime,
                turn,
                sandbox,
                effective,
                known_files,
                _required_dispatch_paths(dispatch, result, telemetry),
            )
            if await request.is_disconnected():
                raise asyncio.CancelledError
            await activity_stream.stop()
            buffering_terminal = True
            activity.evidence(publication_id, artifacts=[item["path"] for item in artifacts])
            activity.finish(publication_id, artifacts=len(artifacts))
            terminal_frames.extend(activity_stream.close())
            failure_parts = stream.snapshot(root_id)
            if artifacts:
                updated_files = {entry["path"]: entry for entry in manifest}
                for old_path in store.replaced_file_paths(
                    updated_files, (artifact["path"] for artifact in artifacts)
                ):
                    del updated_files[old_path]
                for entry in artifacts:
                    updated_files[entry["path"]] = {
                        field: value for field, value in entry.items() if field != "object_key"
                    }
                await stream.files(
                    root_id, sorted(updated_files.values(), key=lambda file: file["path"])
                )
            await send_frame(stream.turn_details(details("completed")))
            await stream.publish(root_id, agent.RunResultEvent(result.answer))
        status = "completed"
    except asyncio.CancelledError:
        status = "cancelled"
        error_type = "CancelledError"
        turn.finalizing = True
        if sandbox is not None and not hydrated:
            turn.sandbox_for_cleanup = sandbox.id
        raise
    except Exception as error:
        turn.finalizing = True
        timed_out = isinstance(error, TimeoutError)
        if not timed_out and stage == "workspace.publish":
            activity.finish(publication_id, "failed", error="operation_failed")
        error_type = type(error.__cause__ or error).__name__
        if sandbox is not None and (not hydrated or timed_out or sandbox_cleanup_failed(error)):
            turn.sandbox_for_cleanup = sandbox.id
        current_task = asyncio.current_task()
        if current_task is not None and current_task.cancelling():
            status = "cancelled"
            raise asyncio.CancelledError from error
        error_text = _turn_failure_message(error, billing_model)
        _LOG.warning("Turn %s failed (%s)", turn.run_id, type(error.__cause__ or error).__name__)
    finally:
        turn.finalizing = True
        interruption_frames = []
        if status != "completed":
            await activity_stream.stop()
            interruption_frames = [
                *activity_stream.close(timed_out=timed_out, failed=True),
                *stream.interrupt_web_calls(),
            ]
            terminal_frames[:] = [
                *interruption_frames,
                stream.turn_details(details("timeout" if timed_out else status)),
            ]
        publication = await _commit_publication(
            sessionmaker,
            turn,
            status,
            stream,
            result=result,
            artifacts=artifacts,
            error_text=error_text,
            sandbox=sandbox,
            activity_stream=activity_stream,
            details=details,
            failure_parts=failure_parts,
            interruption_frames=interruption_frames,
            terminal_frames=terminal_frames,
        )
        if publication.error is not None:
            stage, error_type = _finalization_error(status, stage, error_type, publication.error)
            status = "failed"
        with workspace_span("fleet.workspace.cleanup"):
            if publication.owns_outcome and turn.sandbox_for_cleanup is not None:
                await _retire_workspace(runtime, turn.sandbox_for_cleanup)
            await _try_object_cleanup(runtime, turn.session_id)
        _record_turn_outcome(
            trace,
            status,
            publication.committed,
            timed_out,
            stage,
            error_type,
            telemetry,
            answer=result.answer if result is not None else None,
        )
        _record_budget(trace, budget)

    turn.permit.release()
    if publication.committed and status == "completed" and result is not None:
        background.add_task(
            _consolidate,
            runtime,
            turn,
            result.answer,
            memories,
            _active_trace_id(),
            budget,
        )
    return publication.frames


@router.post(
    "/sessions/{session_id}/chat",
    response_class=EventSourceResponse,
    max_body_size=_chat_body_limit(),
    responses={
        409: {"description": "Session already has a running turn"},
        503: {"description": "Turn admission timed out"},
    },
)
async def chat(
    request: Request,
    runtime: RuntimeDep,
    turn: Annotated[Turn, Depends(_prepare_turn)],
    background: BackgroundTasks,
) -> AsyncIterator[ServerSentEvent]:
    queue: asyncio.Queue[dict] = asyncio.Queue(maxsize=1)
    # The worker owns its trace through finalization, independently of the HTTP span.
    turn.worker = asyncio.create_task(
        _run_turn(request, runtime, turn, queue, background), context=Context()
    )
    seq = 0
    while not await request.is_disconnected():
        if turn.worker.done() and queue.empty():
            if not turn.worker.cancelled():
                for frame in turn.worker.result():
                    if await request.is_disconnected():
                        return
                    yield ServerSentEvent(id=f"{turn.run_id}:{seq}", data=frame)
                    seq += 1
                yield ServerSentEvent(raw_data="[DONE]")
            return
        try:
            frame = await asyncio.wait_for(queue.get(), timeout=0.1)
        except TimeoutError:
            continue
        if await request.is_disconnected():
            return
        yield ServerSentEvent(id=f"{turn.run_id}:{seq}", data=frame)
        seq += 1
