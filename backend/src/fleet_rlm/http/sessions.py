"""Sessions, their chat model and their transcripts."""

import asyncio
from datetime import datetime
from typing import Annotated, Literal, Self
from urllib.parse import urlencode
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)
from pydantic_core import PydanticCustomError
from sqlalchemy import case, func, select, update
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession

from .. import chatgpt_plan
from .. import db as store
from ..activity import public_transcript
from ..db.projects import lock_member
from ..interpreter import DaytonaError, SandboxStartupError
from ..session_cleanup import release_deleting_session
from ..storage import StorageError
from .access import local_chatgpt
from .dependencies import DbDep, OptionalText, RuntimeDep, refuse_null, require_idle
from .models import (
    ChatModel,
    ReasoningEffort,
    _applied_effort,
    _chat_defaults,
    _effective_settings,
    _primary_chat_model,
)

router = APIRouter()


SessionTitle = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)
]


class SessionCreate(BaseModel):
    project_id: UUID | None = None
    title: str = Field(default="New session", min_length=1)


class ReasoningOverride(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str
    effort: ReasoningEffort


class SessionEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: SessionTitle | None = None
    model_override: OptionalText = None
    reasoning_override: ReasoningOverride | None = None

    _not_null = field_validator("title", mode="before")(refuse_null)

    @model_validator(mode="after")
    def _has_changes(self) -> Self:
        if not self.model_fields_set:
            raise PydanticCustomError("no_changes", "At least one field to update is required")
        return self


class SessionView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    project_id: UUID | None = None
    title: str
    model_override: str | None = None
    reasoning_override: ReasoningOverride | None = None
    daytona_sandbox_id: str | None = None
    deleting: bool = False
    created_at: datetime
    updated_at: datetime
    # The latest turn's status, so lists can show which threads work or need attention.
    last_run_status: Literal["running", "completed", "failed", "cancelled"] | None = None


async def _session_views(db: AsyncSession, sessions: list[store.Session]) -> list[SessionView]:
    if not sessions:
        return []
    latest = (
        select(store.Run.session_id, store.Run.status)
        .where(
            store.Run.session_id.in_([session.id for session in sessions]),
            store.Run.parent_run_id.is_(None),
        )
        .order_by(store.Run.session_id, store.Run.id.desc())
        .ext(distinct_on(store.Run.session_id))
    )
    statuses = {row.session_id: row.status for row in await db.execute(latest)}
    return [
        SessionView.model_validate(session).model_copy(
            update={"last_run_status": statuses.get(session.id)}
        )
        for session in sessions
    ]


@router.post("/sessions", status_code=201)
async def create_session(db: DbDep, payload: SessionCreate | None = None) -> SessionView:
    payload = payload or SessionCreate()
    async with db.begin():
        session = await store.insert_session(db, title=payload.title, project_id=payload.project_id)
    return SessionView.model_validate(session)


@router.get("/sessions")
async def list_sessions(
    db: DbDep,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    project_id: UUID | None = None,
    standalone: bool = False,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[SessionView]:
    query = select(store.Session)
    if project_id:
        if standalone:
            raise HTTPException(422, "Choose either project_id or standalone")
        query = query.where(store.Session.project_id == project_id)
    elif standalone:
        query = query.where(store.Session.project_id.is_(None))
    sessions = await db.scalars(
        query.order_by(store.Session.updated_at.desc(), store.Session.id.desc())
        .offset(offset)
        .limit(limit)
    )
    return await _session_views(db, list(sessions))


@router.get("/sessions/{session_id}")
async def get_session(session_id: UUID, db: DbDep) -> SessionView:
    session = await db.get(store.Session, session_id)
    if session is None:
        raise store.SessionNotFoundError(session_id)
    return (await _session_views(db, [session]))[0]


@router.get("/chat-model")
async def preview_chat_model(
    request: Request, response: Response, runtime: RuntimeDep, model: str | None = None
) -> ChatModel:
    """Resolve supported effort choices before creating a thread."""
    settings = await _effective_settings(runtime)
    _, defaults = await _chat_defaults(request, runtime)
    response.headers["Cache-Control"] = "private, no-store"
    return await _primary_chat_model(runtime, settings, model, defaults.get("primary"))


@router.get("/sessions/{session_id}/chat-model")
async def get_chat_model(
    session_id: UUID, request: Request, response: Response, runtime: RuntimeDep
) -> ChatModel:
    session = await store.get_session_or_raise(runtime.sessionmaker, session_id)
    model = await preview_chat_model(request, response, runtime, session.model_override)
    return model.model_copy(update={"effort": _applied_effort(model, session.reasoning_override)})


@router.patch("/sessions/{session_id}")
async def edit_session(
    session_id: UUID, payload: SessionEdit, db: DbDep, request: Request, runtime: RuntimeDep
) -> SessionView:
    changes = payload.model_dump(exclude_unset=True)
    if payload.model_override and chatgpt_plan.is_plan_model(payload.model_override):
        service = local_chatgpt(request, runtime)
        if service is None:
            raise HTTPException(403, "ChatGPT plan models are available on local Fleet only")
        await asyncio.to_thread(service.validate_model, payload.model_override)
    conditions = [store.Session.id == session_id, store.Session.deleting.is_(False)]
    if reasoning := payload.reasoning_override:
        session = await store.get_session_or_raise(runtime.sessionmaker, session_id)
        settings = await _effective_settings(runtime)
        _, defaults = await _chat_defaults(request, runtime)
        model = await _primary_chat_model(
            runtime,
            settings,
            changes.get("model_override", session.model_override),
            defaults.get("primary"),
        )
        if reasoning.model != model.id:
            raise HTTPException(409, "The active model changed. Select thinking effort again.")
        if reasoning.effort not in model.efforts:
            raise HTTPException(422, "This model does not support the selected thinking effort")
        conditions.append(store.Session.model_override.is_not_distinct_from(session.model_override))
    elif "model_override" in changes and "reasoning_override" not in changes:
        changes["reasoning_override"] = case(
            (store.Session.model_override.is_distinct_from(changes["model_override"]), None),
            else_=store.Session.reasoning_override,
        )
    async with db.begin():
        await lock_member(db, session_id)
        await store.lock_model_providers(db, (changes.get("model_override"),))
        session = await db.scalar(
            update(store.Session)
            .where(*conditions)
            .values(**changes, updated_at=func.now())
            .returning(store.Session)
        )
        if session is None:
            if len(conditions) > 2 and await db.get(store.Session, session_id) is not None:
                raise HTTPException(409, "The active model changed. Select thinking effort again.")
            raise store.SessionNotFoundError(session_id)
    return (await _session_views(db, [session]))[0]


@router.delete("/sessions/{session_id}", status_code=204)
async def delete_session(session_id: UUID, runtime: RuntimeDep) -> None:
    async with runtime.sessionmaker() as db, db.begin():
        session = await db.get(store.Session, session_id, with_for_update=store.SESSION_WRITE_LOCK)
        if session is None:
            raise store.SessionNotFoundError(session_id)
        if not session.deleting:
            await require_idle(db, session)
            session.deleting = True
            session.upload_key = session.upload_started_at = None
        sandbox_id = session.daytona_sandbox_id
        pending_name = session.pending_sandbox_name
    try:
        await release_deleting_session(runtime, session_id, sandbox_id, pending_name)
    except (DaytonaError, SandboxStartupError, StorageError) as error:
        raise HTTPException(503, "Workspace deletion can be retried") from error


@router.get("/sessions/{session_id}/messages")
async def session_messages(
    session_id: UUID,
    request: Request,
    response: Response,
    runtime: RuntimeDep,
    limit: Annotated[int | None, Query(ge=1, le=50)] = None,
    before: UUID | None = None,
) -> list[dict]:
    await store.get_session_or_raise(runtime.sessionmaker, session_id)
    page_size = 25 if before is not None and limit is None else limit
    messages, next_before = await store.get_session_ui_message_page(
        runtime.sessionmaker, session_id, limit=page_size, before=before
    )
    if next_before is not None:
        path = request.url_for("session_messages", session_id=session_id).path
        params = urlencode({"limit": page_size, "before": str(next_before)})
        response.headers["Link"] = f'<{path}?{params}>; rel="prev"'
    return public_transcript(messages)
