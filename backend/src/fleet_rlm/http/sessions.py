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

from fleet_rlm import db as store
from fleet_rlm.activity import public_transcript
from fleet_rlm.db.projects import lock_member
from fleet_rlm.http.access import AccountDep, PrincipalDep
from fleet_rlm.http.dependencies import DbDep, OptionalText, RuntimeDep, refuse_null, require_idle
from fleet_rlm.http.models import (
    ChatModel,
    ReasoningEffort,
    applied_effort,
    effective_settings,
    primary_chat_model,
    validate_chat_model,
)
from fleet_rlm.interpreter import DaytonaError, SandboxStartupError
from fleet_rlm.session_cleanup import release_deleting_session, sweep_objects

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
    select(store.Run.status)
    .where(store.Run.session_id == store.Session.id)
    .order_by(store.Run.id.desc())
    .limit(1)
    .scalar_subquery()
)


async def _session_views(db: AsyncSession, query: Select[store.Session]) -> list[SessionView]:
    return [
        SessionView.model_validate(session).model_copy(update={"last_run_status": status})
        for session, status in await db.execute(query.add_columns(_LAST_RUN_STATUS))
    ]


async def _session_view(db: AsyncSession, session_id: UUID, *, user_id: str) -> SessionView:
    views = await _session_views(
        db,
        select(store.Session)
        .join(store.ProjectMember, store.ProjectMember.project_id == store.Session.project_id)
        .where(store.Session.id == session_id, store.ProjectMember.user_id == user_id),
    )
    if not views:
        raise store.SessionNotFoundError(session_id)
    return views[0]


@router.post("", status_code=201)
async def create_session(payload: SessionCreate, db: DbDep, principal: PrincipalDep) -> SessionView:
    async with db.begin():
        session = await store.insert_session(
            db,
            project_id=payload.project_id,
            user_id=principal.user_id,
            title=payload.title,
        )
    return SessionView.model_validate(session)


@router.get("")
async def list_sessions(
    db: DbDep,
    principal: PrincipalDep,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    project_id: UUID | None = None,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[SessionView]:
    query = (
        select(store.Session)
        .join(store.ProjectMember, store.ProjectMember.project_id == store.Session.project_id)
        .where(store.ProjectMember.user_id == principal.user_id)
    )
    if project_id:
        query = query.where(store.Session.project_id == project_id)
    query = query.order_by(store.Session.updated_at.desc(), store.Session.id.desc())
    return await _session_views(db, query.offset(offset).limit(limit))


@router.get("/{session_id}")
async def get_session(session_id: UUID, db: DbDep, principal: PrincipalDep) -> SessionView:
    return await _session_view(db, session_id, user_id=principal.user_id)


@router.get("/{session_id}/chat-model")
async def get_chat_model(
    session_id: UUID,
    response: Response,
    runtime: RuntimeDep,
    principal: PrincipalDep,
    account: AccountDep,
) -> ChatModel:
    session = await store.get_session_or_raise(
        runtime.sessionmaker, session_id, user_id=principal.user_id
    )
    settings = await effective_settings(runtime, account)
    model = await primary_chat_model(
        runtime, account, settings, session.model_override, fallback_deleted_provider=True
    )
    response.headers["Cache-Control"] = "private, no-store"
    return model.model_copy(update={"effort": applied_effort(model, session.reasoning_override)})


@router.patch("/{session_id}")
async def edit_session(
    session_id: UUID,
    payload: SessionEdit,
    db: DbDep,
    runtime: RuntimeDep,
    principal: PrincipalDep,
    account: AccountDep,
) -> SessionView:
    changes = payload.model_dump(exclude_unset=True)
    settings = None
    if override := changes.get("model_override"):
        settings = await effective_settings(runtime, account)
        try:
            await validate_chat_model(runtime, account, override, effective=settings)
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
    conditions = [store.Session.id == session_id, store.Session.deleting.is_(False)]
    if reasoning := payload.reasoning_override:
        session = await store.get_session_or_raise(
            runtime.sessionmaker, session_id, user_id=principal.user_id
        )
        if settings is None:
            settings = await effective_settings(runtime, account)
        model = await primary_chat_model(
            runtime,
            account,
            settings,
            changes.get("model_override", session.model_override),
            fallback_deleted_provider="model_override" not in changes,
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
        await lock_member(db, session_id, user_id=principal.user_id)
        await store.lock_model_providers(db, (changes.get("model_override"),), owner=account.owner)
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
    return await _session_view(db, session_id, user_id=principal.user_id)


@router.delete("/{session_id}", status_code=204)
async def delete_session(session_id: UUID, runtime: RuntimeDep, principal: PrincipalDep) -> None:
    async with runtime.sessionmaker() as db, db.begin():
        session = await db.scalar(
            select(store.Session)
            .join(store.ProjectMember, store.ProjectMember.project_id == store.Session.project_id)
            .where(
                store.Session.id == session_id,
                store.ProjectMember.user_id == principal.user_id,
            )
            .with_for_update(of=store.Session, **store.SESSION_WRITE_LOCK)
        )
        if session is None:
            raise store.SessionNotFoundError(session_id)
        if not session.deleting:
            await require_idle(db, session)
            session.deleting = True
        sandbox_id = session.daytona_sandbox_id
        pending_name = session.pending_sandbox_name
        sandbox_user_id = session.sandbox_user_id
    try:
        removed = await release_deleting_session(
            runtime, session_id, sandbox_id, pending_name, sandbox_user_id
        )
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
    principal: PrincipalDep,
    limit: Annotated[int | None, Query(ge=1, le=50)] = None,
    before: UUID | None = None,
) -> list[UIMessage]:
    await store.get_session_or_raise(runtime.sessionmaker, session_id, user_id=principal.user_id)
    page_size = 25 if before is not None and limit is None else limit
    messages, next_before = await store.get_session_ui_message_page(
        runtime.sessionmaker, session_id, limit=page_size, before=before
    )
    if next_before is not None:
        path = request.url_for("session_messages", session_id=session_id).path
        params = urlencode({"limit": page_size, "before": str(next_before)})
        response.headers["Link"] = f'<{path}?{params}>; rel="prev"'
    visible = public_transcript(messages, is_admin=principal.is_admin)
    return [UIMessage.model_validate(message) for message in visible]
