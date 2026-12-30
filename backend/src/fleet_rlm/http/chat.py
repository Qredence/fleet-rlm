"""Chat turn admission, persistence, and SSE delivery."""

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import suppress
from contextvars import Context
from itertools import count
from typing import Annotated
from uuid import UUID

import mlflow
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response
from fastapi.sse import EventSourceResponse, ServerSentEvent
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError

from fleet_rlm import db as store
from fleet_rlm.accounts import Account, require_account_keys
from fleet_rlm.config import Settings
from fleet_rlm.db import projects as project_store
from fleet_rlm.http.access import AccountDep, PrincipalDep
from fleet_rlm.http.dependencies import RuntimeDep, skill_registry
from fleet_rlm.http.models import effective_settings, ensure_usable_override
from fleet_rlm.http.turn import Turn, TurnExecution, TurnPermit, finish_turn
from fleet_rlm.runtime import Runtime
from fleet_rlm.sandbox_image import require_user_sandbox
from fleet_rlm.skills import SkillRegistry, explicit_skill_pins
from fleet_rlm.tracing import record, root_trace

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


async def _prepare_turn(
    session_id: UUID,
    payload: ChatPayload,
    request: Request,
    response: Response,
    runtime: RuntimeDep,
    principal: PrincipalDep,
    account: AccountDep,
) -> AsyncIterator[Turn]:
    prompt = payload.latest_prompt()
    member = await store.get_session_or_raise(
        runtime.sessionmaker, session_id, user_id=principal.user_id
    )
    keys = await require_account_keys(
        runtime.sessionmaker, runtime.settings, account, member.model_override
    )
    if (
        member.model_override
        and account.owner is None
        and not member.model_override.startswith("provider/")
    ):
        await ensure_usable_override(
            runtime, account, await effective_settings(runtime, account), member.model_override
        )
    await require_user_sandbox(runtime, account)
    settings = account.scope(runtime.settings)
    permit = await _acquire_turn_permit(request, runtime.turn_semaphore)
    try:
        registry = await skill_registry(runtime, member.project_id)
        skills_by_name = registry.pin_names()
        pinned = list(explicit_skill_pins(registry, prompt, payload.pinned_skills))
        if set(pinned) - skills_by_name.keys():
            raise HTTPException(422, "Unknown pinned Skill")
        for name in pinned:
            if reason := skills_by_name[name].unavailable_reason(settings):
                raise HTTPException(422, reason)

        admitted = (registry, pinned)

        def admit(policy: dict) -> None:
            # Checked against the project's settings snapshot while admission holds its lock.
            nonlocal admitted
            admitted = _project_skills(registry, pinned, policy, settings)

        margin = max(5.0, runtime.settings.turn_cancel_grace_seconds + 2.0)
        deadline = (
            asyncio.get_running_loop().time() + runtime.settings.stale_run_timeout_seconds - margin
        )
        selected = tuple(dict.fromkeys(payload.selected_project_file_ids))
        threads = tuple(dict.fromkeys(payload.selected_project_thread_ids))
        run = await _admit_root(
            request,
            runtime,
            member,
            prompt,
            selected,
            threads,
            admit,
            user_id=principal.user_id,
            account=account,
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
            project_id=member.project_id,
            project_revision=run.project_revision,
            project_policy=run.project_policy,
            settings_snapshot=run.settings_snapshot,
            selected_project_files=selected,
            selected_project_threads=threads,
            is_admin=principal.is_admin,
            account=account,
            account_keys=keys,
        )
        response.headers["x-vercel-ai-ui-message-stream"] = "v1"
        try:
            yield turn
        finally:
            await _close_turn(runtime.sessionmaker, turn)
    finally:
        permit.release()


def _project_skills(
    registry: SkillRegistry, pinned: list[str], policy: dict, settings: Settings
) -> tuple[SkillRegistry, list[str]]:
    """Confine a project turn to its allowed Skills and add the project's default pins."""
    allowed = registry.only(policy["skill_allowlist"])
    names = allowed.pin_names()
    if set(pinned) - names.keys():
        raise HTTPException(422, "This project does not allow that Skill")
    # Vanished deleted global Skills degrade gracefully instead of blocking turns.
    defaults = [name for name in policy["default_pins"] if name in names]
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
    threads: tuple[UUID, ...],
    admit: Callable[[dict], None],
    *,
    user_id: str,
    account: Account,
) -> store.Run:
    if selected or threads:
        async with runtime.sessionmaker() as db:
            await project_store.require_versions(db, session.project_id, list(selected))
            await project_store.require_threads(db, session.project_id, session.id, list(threads))
    if await request.is_disconnected():
        raise HTTPException(499, "Client disconnected")
    return await _acquire_root(runtime, session.id, prompt, admit, user_id=user_id, account=account)


async def _acquire_root(
    runtime: Runtime,
    session_id: UUID,
    prompt: str,
    admit: Callable[[dict], None],
    *,
    user_id: str,
    account: Account,
) -> store.Run:
    sessionmaker = runtime.sessionmaker
    conflict_reaped = False
    quota_reaped = False
    while True:
        try:
            return await store.start_run(
                sessionmaker,
                session_id,
                prompt,
                admit,
                user_id=user_id,
                max_concurrent_turns_per_user=runtime.settings.max_concurrent_turns_per_user,
                models=account.models,
                daytona_key=account.daytona_key_ciphertext,
            )
        except store.TurnConflictError as error:
            # Try once more after ending a turn whose worker is gone.
            if conflict_reaped or not await store.reap_stale_runs(
                sessionmaker, runtime.settings.stale_run_timeout_seconds, session_id=session_id
            ):
                raise HTTPException(409, "Session already has a running turn") from error
            conflict_reaped = True
        except store.QuotaExceededError:
            if quota_reaped or not await store.reap_stale_runs(
                sessionmaker, runtime.settings.stale_run_timeout_seconds, user_id=user_id
            ):
                raise
            quota_reaped = True
        except IntegrityError:
            # Resolve a deletion that raced the existence check.
            await store.get_session_or_raise(sessionmaker, session_id, user_id=user_id)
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
            await finish_turn(sessionmaker, turn, "cancelled")


async def _run_turn(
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
        secrets=turn.account_keys,
    ) as trace:
        if trace is not None:
            _LOG.info("Turn %s MLflow trace %s", turn.run_id, trace.trace_id)
        try:
            return await TurnExecution(runtime, turn, queue, background, trace=trace).execute()
        except Exception:
            if trace is not None:
                record(
                    mlflow.update_current_trace,
                    tags={"fleet.outcome": "failed", "fleet.error.stage": "turn.finalize"},
                    response_preview="failed during turn.finalize",
                )
            raise


@router.post(
    "/{session_id}/chat",
    response_class=EventSourceResponse,
    max_body_size=3 * 1024 * 1024,
    responses={
        409: {"description": "Session already has a running turn"},
        429: {"description": "Too many concurrent turns active"},
        503: {"description": "Turn admission timed out"},
    },
)
async def chat(
    runtime: RuntimeDep,
    turn: Annotated[Turn, Depends(_prepare_turn)],
    background: BackgroundTasks,
) -> AsyncIterator[ServerSentEvent]:
    """Stream the turn. FastAPI stops this generator when the browser leaves."""
    queue: asyncio.Queue[dict] = asyncio.Queue(maxsize=1)
    # The worker owns its trace through finalization, independently of the HTTP span.
    turn.worker = asyncio.create_task(
        _run_turn(runtime, turn, queue, background), context=Context()
    )
    turn.worker.add_done_callback(lambda _: queue.shutdown())
    ids = (f"{turn.run_id}:{number}" for number in count())
    with suppress(asyncio.QueueShutDown):
        while True:
            frame = await queue.get()
            yield ServerSentEvent(id=next(ids), data=frame)
    if not turn.worker.cancelled():
        for frame in turn.worker.result():
            yield ServerSentEvent(id=next(ids), data=frame)
        yield ServerSentEvent(raw_data="[DONE]")
