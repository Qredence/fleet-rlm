"""Chat turn admission, persistence, and SSE delivery."""

import asyncio
import logging
import re
from collections.abc import AsyncIterator, Callable
from contextlib import suppress
from contextvars import Context
from os import getenv
from typing import Annotated
from uuid import UUID

import mlflow
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response
from fastapi.sse import EventSourceResponse, ServerSentEvent
from mlflow.exceptions import MlflowException
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError

from .. import db as store
from ..activity import evidence_secrets, historical_evidence
from ..config import Settings
from ..db import projects as project_store
from ..skills import (
    SkillRegistry,
    explicit_skill_pins,
)
from ..tracing import capture, preview, record, without_tracing
from ..tracing import span as workspace_span
from .dependencies import (
    _STREAM_HEADER,
    Runtime,
    RuntimeDep,
    _skill_registry,
)
from .turn import TurnExecution
from .turn_common import Turn, _finish_root, _trace_link, _TurnPermit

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
    selected_project_file_ids: list[UUID] = Field(default_factory=list, max_length=16)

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


async def _prepare_turn(
    session_id: UUID,
    payload: ChatPayload,
    request: Request,
    response: Response,
    runtime: RuntimeDep,
) -> AsyncIterator[Turn]:
    prompt = payload.latest_prompt()
    member = await store.get_session_or_raise(runtime.sessionmaker, session_id)
    if member.project_id and not runtime.settings.projects_enabled:
        raise HTTPException(409, "Project chat is disabled")
    registry = await _skill_registry(runtime, member.project_id)
    skills_by_name = registry.pin_names()
    pinned = list(explicit_skill_pins(registry, prompt, payload.pinned_skills))
    if set(pinned) - skills_by_name.keys():
        raise HTTPException(422, "Unknown pinned Skill")
    for name in pinned:
        if reason := skills_by_name[name].unavailable_reason(runtime.settings):
            raise HTTPException(422, reason)

    admitted = (registry, pinned)

    def admit(policy: dict | None) -> None:
        # Checked against the project's settings snapshot while admission holds its lock.
        nonlocal admitted
        admitted = _project_skills(registry, pinned, policy, runtime.settings)

    permit = await _acquire_turn_permit(request, runtime.turn_semaphore)
    try:
        deadline = (
            asyncio.get_running_loop().time() + runtime.settings.stale_run_timeout_seconds - 5
        )
        selected = tuple(dict.fromkeys(payload.selected_project_file_ids))
        run, project_id = await _admit_root(
            request, runtime, session_id, prompt, selected, admit, member
        )
        skills, pins = admitted
        turn = Turn(
            run.id,
            session_id,
            prompt,
            pins,
            skills,
            deadline,
            permit,
            project_id=project_id,
            project_revision=run.project_revision,
            settings_snapshot=run.settings_snapshot,
            project_policy=run.project_policy,
            selected_project_files=selected,
        )
        response.headers[_STREAM_HEADER] = "v1"
        try:
            yield turn
        finally:
            await _close_turn(runtime.sessionmaker, turn)
    finally:
        permit.release()


def _project_skills(
    registry: SkillRegistry, pinned: list[str], policy: dict | None, settings: Settings
) -> tuple[SkillRegistry, list[str]]:
    """Confine a project turn to its allowed Skills and add the project's default pins."""
    if policy is None:
        return registry, pinned
    allowed = registry.only(policy["skill_allowlist"])
    names = allowed.pin_names()
    if set(pinned) - names.keys():
        raise HTTPException(422, "This project does not allow that Skill")
    defaults = policy["default_pins"]
    if missing := sorted(set(defaults) - names.keys()):
        raise HTTPException(
            409,
            f"Default Skill {', '.join(missing)} is no longer installed. "
            "Edit the project's Skills to continue.",
        )
    for name in defaults:
        if reason := names[name].unavailable_reason(settings):
            raise HTTPException(
                409,
                f"Default Skill {name} is unavailable. {reason} "
                "Edit the project's Skills to continue.",
            )
    return allowed, list(dict.fromkeys([*pinned, *defaults]))


async def _admit_root(
    request: Request,
    runtime: Runtime,
    session_id: UUID,
    prompt: str,
    selected: tuple[UUID, ...] = (),
    admit: Callable[[dict | None], None] | None = None,
    session: store.Session | None = None,
) -> tuple[store.Run, UUID | None]:
    sessionmaker = runtime.sessionmaker
    session = session or await store.get_session_or_raise(sessionmaker, session_id)
    project_id = session.project_id
    if project_id is not None and not runtime.settings.projects_enabled:
        raise HTTPException(409, "Project chat is disabled")
    if selected:
        if project_id is None:
            raise HTTPException(422, "Only project sessions can select project files")
        await project_store.require_versions(sessionmaker, project_id, list(selected))
    if await request.is_disconnected():
        raise HTTPException(499, "Client disconnected")
    return await _acquire_root(runtime, session_id, prompt, admit), project_id


async def _acquire_root(
    runtime: Runtime,
    session_id: UUID,
    prompt: str,
    admit: Callable[[dict | None], None] | None = None,
) -> store.Run:
    sessionmaker = runtime.sessionmaker
    try:
        try:
            return await store.acquire_root_run(sessionmaker, session_id, prompt, admit)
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
                return await store.acquire_root_run(sessionmaker, session_id, prompt, admit)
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


async def _run_turn(
    request: Request,
    runtime: Runtime,
    turn: Turn,
    queue: asyncio.Queue[dict],
    background: BackgroundTasks,
) -> list[dict]:
    if runtime.tracking_pending or not runtime.settings.mlflow_tracking_uri:
        with without_tracing():
            return await TurnExecution(
                request, runtime, turn, queue, background, trace=None
            ).execute()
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
                return await TurnExecution(
                    request, runtime, turn, queue, background, trace=None
                ).execute()
        record(
            mlflow.update_current_trace,
            tags={"fleet.run_id": str(turn.run_id), "fleet.trace.kind": "turn"},
            session_id=str(turn.session_id),
            request_preview=preview(turn.prompt),
        )
        try:
            return await TurnExecution(
                request, runtime, turn, queue, background, trace=trace
            ).execute()
        except Exception:
            record(
                mlflow.update_current_trace,
                tags={"fleet.outcome": "failed", "fleet.error.stage": "turn.finalize"},
                response_preview="failed during turn.finalize",
            )
            raise
        finally:
            _LOG.info("Turn %s MLflow trace %s", turn.run_id, trace.trace_id)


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
async def run_trace_evidence(
    session_id: UUID, run_id: UUID, runtime: RuntimeDep, offset: Annotated[int, Query(ge=0)] = 0
) -> dict:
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
    spans = historical_evidence(trace, prompt, evidence_secrets(runtime.settings), offset)
    if len(spans) > 1 and spans[-1]["id"] == "omitted":
        return {"spans": spans, "next_offset": offset + len(spans) - 1}
    return {"spans": spans}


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
