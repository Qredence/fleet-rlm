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
from mlflow.entities import Trace
from mlflow.exceptions import MlflowException
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError

from .. import db as store
from ..activity import evidence_secrets, historical_evidence
from ..config import Settings
from ..db import projects as project_store
from ..runtime import Runtime
from ..skills import (
    SkillRegistry,
    explicit_skill_pins,
)
from ..tracing import record, root_trace
from .access import STREAM_HEADER
from .dependencies import RuntimeDep, skill_registry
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
    permit = await _acquire_turn_permit(request, runtime.turn_semaphore)
    try:
        member = await store.get_session_or_raise(runtime.sessionmaker, session_id)
        registry = await skill_registry(runtime, member.project_id)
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

        deadline = (
            asyncio.get_running_loop().time() + runtime.settings.stale_run_timeout_seconds - 5
        )
        selected = tuple(dict.fromkeys(payload.selected_project_file_ids))
        run = await _admit_root(request, runtime, member, prompt, selected, admit)
        skills, pins = admitted
        turn = Turn(
            run.id,
            session_id,
            prompt,
            pins,
            skills,
            deadline,
            permit,
            project_id=member.project_id,
            project_revision=run.project_revision,
            settings_snapshot=run.settings_snapshot,
            project_policy=run.project_policy,
            selected_project_files=selected,
        )
        response.headers[STREAM_HEADER] = "v1"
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
    session: store.Session,
    prompt: str,
    selected: tuple[UUID, ...],
    admit: Callable[[dict | None], None],
) -> store.Run:
    if selected:
        if session.project_id is None:
            raise HTTPException(422, "Only project sessions can select project files")
        await project_store.require_versions(
            runtime.sessionmaker, session.project_id, list(selected)
        )
    if await request.is_disconnected():
        raise HTTPException(499, "Client disconnected")
    return await _acquire_root(runtime, session.id, prompt, admit)


async def _acquire_root(
    runtime: Runtime, session_id: UUID, prompt: str, admit: Callable[[dict | None], None]
) -> store.Run:
    sessionmaker = runtime.sessionmaker
    reaped = False
    while True:
        try:
            return await store.acquire_root_run(sessionmaker, session_id, prompt, admit)
        except store.UploadConflictError as error:
            raise HTTPException(409, "Session already has an upload in progress") from error
        except store.TurnConflictError as error:
            # Try once more after ending a turn whose worker is gone.
            if reaped or not await store.reap_stale_runs(
                sessionmaker, runtime.settings.stale_run_timeout_seconds, session_id=session_id
            ):
                raise HTTPException(409, "Session already has a running turn") from error
            reaped = True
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
    with root_trace(
        runtime.settings,
        "fleet.turn",
        enabled=runtime.tracing_enabled,
        session_id=str(turn.session_id),
        tags={"fleet.run_id": str(turn.run_id), "fleet.trace.kind": "turn"},
        attributes={"fleet.run_id": str(turn.run_id), "fleet.turn.status": "failed"},
        request=turn.prompt,
    ) as trace:
        if trace is not None:
            _LOG.info("Turn %s MLflow trace %s", turn.run_id, trace.trace_id)
        try:
            return await TurnExecution(
                request, runtime, turn, queue, background, trace=trace
            ).execute()
        except Exception:
            if trace is not None:
                record(
                    mlflow.update_current_trace,
                    tags={"fleet.outcome": "failed", "fleet.error.stage": "turn.finalize"},
                    response_preview="failed during turn.finalize",
                )
            raise


async def _stored_trace(runtime: Runtime, trace_id: str) -> Trace | None:
    """Read a trace of this workspace's experiment. None when MLflow can't provide it."""
    uri = runtime.settings.mlflow_tracking_uri
    if not uri or not runtime.mlflow_experiment_id:
        return None
    try:
        async with asyncio.timeout(3):
            trace = await asyncio.to_thread(
                mlflow.MlflowClient(tracking_uri=uri).get_trace, trace_id, display=False
            )
    except (MlflowException, OSError, TimeoutError):
        return None
    experiment = trace.info.trace_location.mlflow_experiment if trace is not None else None
    if experiment is None or experiment.experiment_id != runtime.mlflow_experiment_id:
        return None
    return trace


@router.get("/traces/{trace_id}/link")
async def resolve_trace_link(trace_id: str, runtime: RuntimeDep) -> dict[str, str | None]:
    link = _trace_link(runtime, trace_id)
    if not link or not re.fullmatch(r"tr-[a-f0-9]{32}", trace_id):
        return {"url": None}
    return {"url": link if await _stored_trace(runtime, trace_id) is not None else None}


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
    trace = await _stored_trace(runtime, match[1]) if match else None
    if (
        trace is None
        or trace.info.tags.get("fleet.run_id") != str(run_id)
        or trace.info.tags.get("fleet.trace.kind") != "turn"
        or trace.info.trace_metadata.get("mlflow.trace.session") != str(session_id)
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
