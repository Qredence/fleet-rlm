"""Chat turn admission, persistence, and SSE delivery."""

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from contextvars import Context
from itertools import count
from typing import Annotated
from uuid import UUID

import mlflow
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response
from fastapi.sse import EventSourceResponse, ServerSentEvent
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError

from fleet_rlm.api.deps import RuntimeDep, skill_registry
from fleet_rlm.config import Settings
from fleet_rlm.db import models, sessions
from fleet_rlm.db import projects as project_store
from fleet_rlm.llm.access import ensure_usable_env_override
from fleet_rlm.runtime import Runtime
from fleet_rlm.skills.registry import SkillRegistry, explicit_skill_pins
from fleet_rlm.tracing import record, root_trace
from fleet_rlm.turn.runner import TurnExecution
from fleet_rlm.turn.sse import LiveRun
from fleet_rlm.turn.state import Turn, TurnPermit, finish_turn

router = APIRouter(prefix="/sessions", tags=["chat"])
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
    selected_project_thread_ids: list[UUID] = Field(default_factory=list, max_length=8)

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


async def _wait_for_disconnect(request: Request) -> None:
    # FastAPI has consumed the request body. Stop this reader before the SSE response owns receive.
    while (await request.receive())["type"] != "http.disconnect":
        pass


async def _acquire_turn_permit(request: Request, semaphore: asyncio.Semaphore) -> TurnPermit:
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
        return TurnPermit(semaphore)
    finally:
        if not transferred:
            disconnect.cancel()
            slot.cancel()
            if slot.done() and not slot.cancelled() and slot.exception() is None:
                semaphore.release()
            await asyncio.gather(slot, disconnect, return_exceptions=True)


async def _admit_turn(
    request: Request,
    runtime: Runtime,
    session_id: UUID,
    payload: ChatPayload,
    prompt: str,
    permit: TurnPermit,
) -> Turn:
    """Check the request and take the thread's one running turn."""
    member = await sessions.get_session_or_raise(runtime.sessionmaker, session_id)
    if member.model_override and not member.model_override.startswith("provider/"):
        await ensure_usable_env_override(runtime.settings, member.model_override)
    registry = await skill_registry(runtime, member.project_id)
    skills_by_name = registry.pin_names()
    pinned = list(explicit_skill_pins(registry, prompt, payload.pinned_skills))
    if set(pinned) - skills_by_name.keys():
        raise HTTPException(422, "Unknown pinned Skill")
    for name in pinned:
        if reason := skills_by_name[name].unavailable_reason(runtime.settings):
            raise HTTPException(422, reason)

    admitted = (registry, pinned)

    def admit(policy: dict) -> None:
        # Checked against the project's settings snapshot while admission holds its lock.
        nonlocal admitted
        admitted = _project_skills(registry, pinned, policy, runtime.settings)

    margin = max(5.0, runtime.settings.turn_cancel_grace_seconds + 2.0)
    deadline = (
        asyncio.get_running_loop().time() + runtime.settings.stale_run_timeout_seconds - margin
    )
    selected = tuple(dict.fromkeys(payload.selected_project_file_ids))
    threads = tuple(dict.fromkeys(payload.selected_project_thread_ids))
    run = await _admit_root(request, runtime, member, prompt, selected, threads, admit)
    skills, pins = admitted
    return Turn(
        run.id,
        session_id,
        prompt,
        pins,
        skills,
        deadline,
        permit,
        project_id=member.project_id,
        project_revision=run.project_revision,
        project_policy=run.project_policy,
        settings_snapshot=run.settings_snapshot,
        selected_project_files=selected,
        selected_project_threads=threads,
    )


Viewer = tuple[UUID, AsyncIterator[dict]]


def _stream_headers(response: Response, run_id: UUID) -> None:
    response.headers["x-vercel-ai-ui-message-stream"] = "v1"
    response.headers["x-fleet-run"] = str(run_id)


async def _start_run(
    session_id: UUID,
    payload: ChatPayload,
    request: Request,
    response: Response,
    runtime: RuntimeDep,
) -> Viewer:
    """Admit a turn and start it. The app owns the run, and the response only watches it."""
    prompt = payload.latest_prompt()
    permit = await _acquire_turn_permit(request, runtime.turn_semaphore)
    try:
        turn = await _admit_turn(request, runtime, session_id, payload, prompt, permit)
    except BaseException:
        permit.release()
        raise
    live = LiveRun(turn)
    runtime.active_runs[turn.run_id] = live
    # Attach before the worker starts, so the first viewer misses no frame.
    frames = live.follow()
    after = BackgroundTasks()
    # The worker exists before the client learns the run id, so an early Stop reaches it.
    # It owns its trace through finalization, independently of the HTTP span.
    turn.worker = asyncio.create_task(_run_turn(runtime, turn, live, after), context=Context())
    task = asyncio.create_task(_own_run(runtime, live, turn.worker, after), context=Context())
    runtime.run_tasks.add(task)
    task.add_done_callback(runtime.run_tasks.discard)
    _stream_headers(response, turn.run_id)
    return turn.run_id, frames


def _project_skills(
    registry: SkillRegistry, pinned: list[str], policy: dict, settings: Settings
) -> tuple[SkillRegistry, list[str]]:
    """Confine a project turn to its allowed Skills and add the project's default pins."""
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
    session: models.Session,
    prompt: str,
    selected: tuple[UUID, ...],
    threads: tuple[UUID, ...],
    admit: Callable[[dict], None],
) -> models.Run:
    if selected or threads:
        async with runtime.sessionmaker() as db:
            await project_store.require_versions(db, session.project_id, list(selected))
            await project_store.require_threads(db, session.project_id, session.id, list(threads))
    if await request.is_disconnected():
        raise HTTPException(499, "Client disconnected")
    return await _acquire_root(runtime, session.id, prompt, admit)


async def _acquire_root(
    runtime: Runtime, session_id: UUID, prompt: str, admit: Callable[[dict], None]
) -> models.Run:
    sessionmaker = runtime.sessionmaker
    reaped = False
    while True:
        try:
            return await sessions.start_run(sessionmaker, session_id, prompt, admit)
        except models.TurnConflictError as error:
            # Try once more after ending a turn whose worker is gone.
            if reaped or not await sessions.reap_stale_runs(
                sessionmaker, runtime.settings.stale_run_timeout_seconds, session_id=session_id
            ):
                raise HTTPException(409, "Session already has a running turn") from error
            reaped = True
        except IntegrityError:
            # Resolve a deletion that raced the existence check.
            await sessions.get_session_or_raise(sessionmaker, session_id)
            raise


async def _run_turn(
    runtime: Runtime,
    turn: Turn,
    live: LiveRun,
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
            return await TurnExecution(runtime, turn, live, background, trace=trace).execute()
        except Exception:
            if trace is not None:
                record(
                    mlflow.update_current_trace,
                    tags={"fleet.outcome": "failed", "fleet.error.stage": "turn.finalize"},
                    response_preview="failed during turn.finalize",
                )
            raise


async def _own_run(
    runtime: Runtime,
    live: LiveRun,
    worker: asyncio.Task[list[dict]],
    after: BackgroundTasks,
) -> None:
    turn = live.turn
    try:
        for frame in await worker:
            await live.put(frame)
    except asyncio.CancelledError:
        await live.put({"type": "error", "errorText": "Stopped"})
    except Exception:
        _LOG.exception("Run %s could not finish", turn.run_id)
        await live.put({"type": "error", "errorText": "Run failed"})
    finally:
        try:
            if not turn.finalized:
                await finish_turn(runtime.sessionmaker, turn, "cancelled")
        finally:
            live.close()
            runtime.active_runs.pop(turn.run_id, None)
            turn.permit.release()
    await after()


async def _events(viewer: Viewer) -> AsyncIterator[ServerSentEvent]:
    run_id, frames = viewer
    ids = (f"{run_id}:{number}" for number in count())
    async for frame in frames:
        yield ServerSentEvent(id=next(ids), data=frame)
    yield ServerSentEvent(raw_data="[DONE]")


@router.post(
    "/{session_id}/chat",
    response_class=EventSourceResponse,
    max_body_size=3 * 1024 * 1024,
    responses={
        409: {"description": "Session already has a running turn"},
        503: {"description": "Turn admission timed out"},
    },
)
async def chat(viewer: Annotated[Viewer, Depends(_start_run)]) -> AsyncIterator[ServerSentEvent]:
    """Start a run and stream it. The run continues when the browser leaves."""
    async for event in _events(viewer):
        yield event


@router.get("/{session_id}/runs/active")
async def active_run(session_id: UUID, runtime: RuntimeDep) -> dict | None:
    await sessions.get_session_or_raise(runtime.sessionmaker, session_id)
    for live in runtime.active_runs.values():
        if live.turn.session_id == session_id:
            return {"run_id": str(live.turn.run_id), "prompt": live.turn.prompt}
    return None


async def _lookup(session_id: UUID, run_id: UUID, runtime: RuntimeDep) -> LiveRun | None:
    await sessions.get_session_or_raise(runtime.sessionmaker, session_id)
    live = runtime.active_runs.get(run_id)
    return live if live and live.turn.session_id == session_id else None


async def _watch_run(
    session_id: UUID, run_id: UUID, response: Response, runtime: RuntimeDep
) -> Viewer:
    live = await _lookup(session_id, run_id, runtime)
    if live is None:
        raise HTTPException(204)
    _stream_headers(response, run_id)
    return run_id, live.follow()


@router.get(
    "/{session_id}/runs/{run_id}/stream",
    response_class=EventSourceResponse,
    responses={204: {"description": "The run has ended"}},
)
async def reconnect(
    viewer: Annotated[Viewer, Depends(_watch_run)],
) -> AsyncIterator[ServerSentEvent]:
    """Replay a live run and follow it."""
    async for event in _events(viewer):
        yield event


@router.post("/{session_id}/runs/{run_id}/cancel", status_code=204)
async def stop(session_id: UUID, run_id: UUID, runtime: RuntimeDep) -> Response:
    live = await _lookup(session_id, run_id, runtime)
    if live and not live.turn.finalizing:
        task = live.turn.worker
        if task and not task.cancelling():
            task.cancel()
    return Response(status_code=204)
