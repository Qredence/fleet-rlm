"""Sessions, their chat model and their transcripts."""

from datetime import datetime
from typing import Annotated, Any, Literal, Self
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
from sqlalchemy import Select, case, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from fleet_rlm.api.deps import (
    DbDep,
    OptionalText,
    RuntimeDep,
    refuse_null,
    require_idle,
    validate_chat_model,
)
from fleet_rlm.config import ReasoningEffort
from fleet_rlm.db import models, providers, sessions
from fleet_rlm.db.projects import lock_member
from fleet_rlm.llm.access import ChatModel, applied_effort, effective_settings, primary_chat_model
from fleet_rlm.sandbox.daytona import DaytonaError, SandboxStartupError
from fleet_rlm.turn.callbacks import public_transcript
from fleet_rlm.turn.cleanup import release_deleting_session, sweep_objects

router = APIRouter(prefix="/sessions", tags=["sessions"])


SessionTitle = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)
]


class SessionCreate(BaseModel):
    project_id: UUID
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
    project_id: UUID
    title: str
    model_override: str | None = None
    reasoning_override: ReasoningOverride | None = None
    daytona_sandbox_id: str | None = None
    deleting: bool = False
    created_at: datetime
    updated_at: datetime
    # The latest turn's status, so lists can show which threads work or need attention.
    last_run_status: Literal["running", "completed", "failed", "cancelled"] | None = None


_LAST_RUN_STATUS = (
    select(models.Run.status)
    .where(models.Run.session_id == models.Session.id)
    .order_by(models.Run.id.desc())
    .limit(1)
    .scalar_subquery()
)


async def _session_views(db: AsyncSession, query: Select[models.Session]) -> list[SessionView]:
    return [
        SessionView.model_validate(session).model_copy(update={"last_run_status": status})
        for session, status in await db.execute(query.add_columns(_LAST_RUN_STATUS))
    ]


async def _session_view(db: AsyncSession, session_id: UUID) -> SessionView:
    views = await _session_views(db, select(models.Session).where(models.Session.id == session_id))
    if not views:
        raise models.SessionNotFoundError(session_id)
    return views[0]


@router.post("", status_code=201)
async def create_session(payload: SessionCreate, db: DbDep) -> SessionView:
    async with db.begin():
        session = await sessions.insert_session(
            db, project_id=payload.project_id, title=payload.title
        )
    return SessionView.model_validate(session)


@router.get("")
async def list_sessions(
    db: DbDep,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    project_id: UUID | None = None,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[SessionView]:
    query = select(models.Session)
    if project_id:
        query = query.where(models.Session.project_id == project_id)
    query = query.order_by(models.Session.updated_at.desc(), models.Session.id.desc())
    return await _session_views(db, query.offset(offset).limit(limit))


@router.get("/{session_id}")
async def get_session(session_id: UUID, db: DbDep) -> SessionView:
    return await _session_view(db, session_id)


@router.get("/{session_id}/chat-model")
async def get_chat_model(session_id: UUID, response: Response, runtime: RuntimeDep) -> ChatModel:
    session = await sessions.get_session_or_raise(runtime.sessionmaker, session_id)
    settings = await effective_settings(runtime)
    model = await primary_chat_model(
        runtime, settings, session.model_override, fallback_deleted_provider=True
    )
    response.headers["Cache-Control"] = "private, no-store"
    effort = applied_effort(model.id, model.efforts, session.reasoning_override)
    return model.model_copy(update={"effort": effort})


@router.patch("/{session_id}")
async def edit_session(
    session_id: UUID, payload: SessionEdit, db: DbDep, runtime: RuntimeDep
) -> SessionView:
    changes = payload.model_dump(exclude_unset=True)
    settings = None
    if override := changes.get("model_override"):
        settings = await effective_settings(runtime)
        try:
            await validate_chat_model(runtime, override, effective=settings)
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
    conditions = [models.Session.id == session_id, models.Session.deleting.is_(False)]
    if reasoning := payload.reasoning_override:
        session = await sessions.get_session_or_raise(runtime.sessionmaker, session_id)
        if settings is None:
            settings = await effective_settings(runtime)
        model = await primary_chat_model(
            runtime,
            settings,
            changes.get("model_override", session.model_override),
            fallback_deleted_provider=True,
        )
        if reasoning.model != model.id:
            raise HTTPException(409, "The active model changed. Select thinking effort again.")
        if reasoning.effort not in model.efforts:
            raise HTTPException(422, "This model does not support the selected thinking effort")
        conditions.append(
            models.Session.model_override.is_not_distinct_from(session.model_override)
        )
    elif "model_override" in changes and "reasoning_override" not in changes:
        changes["reasoning_override"] = case(
            (models.Session.model_override.is_distinct_from(changes["model_override"]), None),
            else_=models.Session.reasoning_override,
        )
    async with db.begin():
        await lock_member(db, session_id)
        await providers.lock_model_providers(db, (changes.get("model_override"),))
        session = await db.scalar(
            update(models.Session)
            .where(*conditions)
            .values(**changes, updated_at=func.now())
            .returning(models.Session)
        )
        if session is None:
            if len(conditions) > 2 and await db.get(models.Session, session_id) is not None:
                raise HTTPException(409, "The active model changed. Select thinking effort again.")
            raise models.SessionNotFoundError(session_id)
    return await _session_view(db, session_id)


@router.delete("/{session_id}", status_code=204)
async def delete_session(session_id: UUID, runtime: RuntimeDep) -> None:
    async with runtime.sessionmaker() as db, db.begin():
        session = await db.get(
            models.Session, session_id, with_for_update=models.SESSION_WRITE_LOCK
        )
        if session is None:
            raise models.SessionNotFoundError(session_id)
        if not session.deleting:
            await require_idle(db, session)
            session.deleting = True
        sandbox_id = session.daytona_sandbox_id
        pending_name = session.pending_sandbox_name
    try:
        removed = await release_deleting_session(runtime, session_id, sandbox_id, pending_name)
    except (DaytonaError, SandboxStartupError) as error:
        raise HTTPException(503, "Workspace deletion can be retried") from error
    if removed:
        await sweep_objects(runtime)


class UIMessage(BaseModel):
    """A message in the AI SDK's shape. The web app owns the types of its parts."""

    id: str
    role: Literal["user", "assistant"]
    parts: list[dict[str, Any]]


@router.get("/{session_id}/messages")
async def session_messages(
    session_id: UUID,
    request: Request,
    response: Response,
    runtime: RuntimeDep,
    limit: Annotated[int | None, Query(ge=1, le=50)] = None,
    before: UUID | None = None,
) -> list[UIMessage]:
    await sessions.get_session_or_raise(runtime.sessionmaker, session_id)
    page_size = 25 if before is not None and limit is None else limit
    messages, next_before = await sessions.get_session_ui_message_page(
        runtime.sessionmaker, session_id, limit=page_size, before=before
    )
    if next_before is not None:
        path = request.url_for("session_messages", session_id=session_id).path
        params = urlencode({"limit": page_size, "before": str(next_before)})
        response.headers["Link"] = f'<{path}?{params}>; rel="prev"'
    return [UIMessage.model_validate(message) for message in public_transcript(messages)]
