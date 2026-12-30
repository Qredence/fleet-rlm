"""Review memories and save a turn as a procedure."""

import asyncio
import logging
from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

import dspy
import mlflow
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import db as store
from .. import memory as memories_api
from ..accounts import Account, require_account_keys
from ..auth import Principal
from ..config import Settings
from ..db.core import lock_session
from ..db.projects import assert_project_member, lock_active_project
from ..llm import is_timeout_error
from ..runtime import Runtime
from ..tracing import active_span, record, root_trace
from .access import AccountDep, PrincipalDep
from .dependencies import DbDep, RuntimeDep
from .models import effective_settings, open_decision_lm, open_sub_lm

router = APIRouter(prefix="/memories", tags=["memories"])
_LOG = logging.getLogger(__name__)


class MemoryView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    kind: store.MemoryKind
    scope: store.MemoryScope
    suggested_scope: store.MemoryScope | None
    origin_session_id: UUID | None
    origin_run_id: UUID | None
    # Its project, or the project of the thread it came from.
    project_id: UUID | None
    skill_name: str | None
    content: str
    approved: bool
    created_at: datetime

    @field_validator("content")
    @classmethod
    def display_fact(cls, content: str) -> str:
        return memories_api.memory_fact(content)


class MemoryEdit(BaseModel):
    content: str | None = Field(default=None, min_length=1)
    approved: bool | None = None
    scope: store.MemoryScope | None = None
    expected_content: str | None = None
    expected_scope: store.MemoryScope | None = None


class TurnSource(BaseModel):
    session_id: UUID
    run_id: UUID


class RefineTurnView(BaseModel):
    memory: MemoryView | None


class MemoryQuery(BaseModel):
    session_id: UUID | None = None
    project_id: UUID | None = None
    approved: bool | None = None
    limit: int = Field(default=100, ge=1, le=500)
    memory_id: UUID | None = None
    q: str = Field(default="", max_length=200)
    kind: store.MemoryKind | None = None
    scope: store.MemoryScope | None = None
    before_id: UUID | None = None


@router.get("")
async def list_memories(
    db: DbDep,
    principal: PrincipalDep,
    query: Annotated[MemoryQuery, Query()],
) -> list[MemoryView]:
    term = query.q.strip()
    if term and query.before_id is not None:
        raise HTTPException(422, "Search results cannot be paged with before_id")
    if query.project_id is not None:
        await assert_project_member(db, query.project_id, principal.user_id)
    if query.session_id is not None:
        # Join ProjectMember without rejecting deleting=True sessions so callers can inspect them.
        found_session = await db.scalar(
            select(store.Session.id)
            .join(store.ProjectMember, store.ProjectMember.project_id == store.Session.project_id)
            .where(
                store.Session.id == query.session_id,
                store.ProjectMember.user_id == principal.user_id,
            )
        )
        if found_session is None:
            raise HTTPException(404, "Session not found")
    memories = await store.list_memories(
        db,
        user_id=principal.user_id,
        is_admin=principal.is_admin,
        session_id=query.session_id,
        project_id=query.project_id,
        approved=query.approved,
        memory_id=query.memory_id,
        kind=query.kind,
        scope=query.scope,
        before_id=query.before_id,
        q=term,
        limit=min(100, query.limit) if term else query.limit,
    )
    return await _memory_views(db, memories, user_id=principal.user_id)


async def _member_project_ids(db: AsyncSession, project_ids: set[UUID], user_id: str) -> set[UUID]:
    if not project_ids:
        return set()
    return set(
        await db.scalars(
            select(store.ProjectMember.project_id).where(
                store.ProjectMember.project_id.in_(project_ids),
                store.ProjectMember.user_id == user_id,
            )
        )
    )


async def _memory_views(
    db: AsyncSession, memories: list[store.Memory], *, user_id: str
) -> list[MemoryView]:
    sources = {
        memory.origin_session_id
        for memory in memories
        if memory.origin_session_id
        and memory.project_id is None
        and memory.origin_project_id is None
    }
    members = select(store.Session.id, store.Session.project_id).where(
        store.Session.id.in_(sources)
    )
    projects = {row.id: row.project_id for row in await db.execute(members)} if sources else {}
    resolved = [
        (
            memory,
            memory.project_id or memory.origin_project_id or projects.get(memory.origin_session_id),
        )
        for memory in memories
    ]
    global_pids = {pid for memory, pid in resolved if memory.scope == "global" and pid is not None}
    caller_projects = await _member_project_ids(db, global_pids, user_id)
    views: list[MemoryView] = []
    for memory, derived_pid in resolved:
        if memory.scope == "global" and derived_pid not in caller_projects:
            update: dict[str, Any] = {
                "origin_session_id": None,
                "origin_run_id": None,
                "project_id": None,
            }
        else:
            update = {"project_id": derived_pid}
        views.append(MemoryView.model_validate(memory).model_copy(update=update))
    return views


async def _origin_project_id(db: AsyncSession, memory: store.Memory) -> UUID | None:
    if memory.project_id is not None:
        return memory.project_id
    if memory.origin_project_id is not None:
        return memory.origin_project_id
    session_id = memory.origin_session_id or memory.session_id
    if session_id is None:
        return None
    return await db.scalar(select(store.Session.project_id).where(store.Session.id == session_id))


def _set_memory_scope(
    memory: store.Memory, scope: store.MemoryScope, target_project_id: UUID | None
) -> None:
    """Apply a reviewer-chosen scope to a fact (project|global) or procedure."""
    if memory.kind == "fact":
        if scope == "session":
            raise HTTPException(422, "Facts can only use project or global scope")
        if scope == "project" and target_project_id is None:
            raise HTTPException(422, "The thread this memory came from was deleted")
        memory.scope = scope
        memory.project_id = target_project_id if scope == "project" else None
        memory.session_id = None
        return
    if scope == "project" and target_project_id is None:
        raise HTTPException(422, "The thread this memory came from was deleted")
    if scope == "session" and memory.origin_session_id is None:
        raise HTTPException(422, "The thread this memory came from was deleted")
    memory.scope = scope
    memory.project_id = target_project_id if scope == "project" else None
    memory.session_id = memory.origin_session_id if scope == "session" else None


async def _is_project_member(db: AsyncSession, project_id: UUID | None, user_id: str) -> bool:
    if project_id is None:
        return False
    return bool(await _member_project_ids(db, {project_id}, user_id))


async def _destination_project_id(
    db: AsyncSession, memory: store.Memory, target_scope: store.MemoryScope
) -> UUID | None:
    if target_scope == "session" and memory.origin_session_id is not None:
        session_pid = await db.scalar(
            select(store.Session.project_id).where(store.Session.id == memory.origin_session_id)
        )
        if session_pid is not None:
            return session_pid
    return await _origin_project_id(db, memory)


async def _authorize_memory(
    db: AsyncSession,
    memory: store.Memory,
    principal: Principal,
    *,
    target_scope: store.MemoryScope | None = None,
) -> UUID | None:
    """Enforce global/admin and project-member authorization before 422/409 checks."""
    if memory.scope == "global":
        if not principal.is_admin:
            if memory.approved:
                raise HTTPException(403, "Administrator access required")
            raise HTTPException(404, "Memory not found")
        if target_scope in ("project", "session"):
            dest_pid = await _destination_project_id(db, memory, target_scope)
            if not await _is_project_member(db, dest_pid, principal.user_id):
                raise HTTPException(404, "Memory not found")
            return dest_pid
        return None
    origin_pid = await _origin_project_id(db, memory)
    if not await _is_project_member(db, origin_pid, principal.user_id):
        raise HTTPException(404, "Memory not found")
    if target_scope == "global" and not principal.is_admin:
        raise HTTPException(403, "Administrator access required")
    return origin_pid


async def _lock_session_memory_for_edit(
    db: AsyncSession, memory_id: UUID, principal: Principal
) -> store.Memory:
    unlocked = await db.get(store.Memory, memory_id)
    if unlocked is None:
        raise HTTPException(404, "Memory not found")
    await _authorize_memory(db, unlocked, principal, target_scope="session")
    origin_session_id = unlocked.origin_session_id
    if origin_session_id is None:
        raise HTTPException(422, "The thread this memory came from was deleted")
    # Always lock Session before Memory to match release_deleting_session cascade order.
    try:
        await lock_session(db, origin_session_id)
    except store.SessionNotFoundError as error:
        raise HTTPException(422, "The thread this memory came from was deleted") from error
    memory = await db.get(store.Memory, memory_id, with_for_update=True, populate_existing=True)
    if memory is None:
        raise HTTPException(404, "Memory not found")
    await _authorize_memory(db, memory, principal, target_scope="session")
    if memory.origin_session_id != origin_session_id:
        raise HTTPException(409, "Memory ownership changed; retry")
    return memory


async def _lock_project_memory_for_edit(
    db: AsyncSession, memory_id: UUID, principal: Principal
) -> tuple[store.Memory, UUID]:
    unlocked = await db.get(store.Memory, memory_id)
    if unlocked is None:
        raise HTTPException(404, "Memory not found")
    target_project_id = await _authorize_memory(db, unlocked, principal, target_scope="project")
    assert target_project_id is not None
    # Always lock Project before Memory to match save_or_update_memory and edit_project.
    await lock_active_project(db, target_project_id, user_id=principal.user_id)
    memory = await db.get(store.Memory, memory_id, with_for_update=True, populate_existing=True)
    if memory is None:
        raise HTTPException(404, "Memory not found")
    await _authorize_memory(db, memory, principal, target_scope="project")
    if await _origin_project_id(db, memory) != target_project_id:
        raise HTTPException(409, "Memory ownership changed; retry")
    return memory, target_project_id


async def _lock_memory_for_edit(
    db: AsyncSession,
    memory_id: UUID,
    scope: store.MemoryScope | None,
    principal: Principal,
) -> tuple[store.Memory, UUID | None]:
    if scope == "project":
        return await _lock_project_memory_for_edit(db, memory_id, principal)
    if scope == "session":
        return await _lock_session_memory_for_edit(db, memory_id, principal), None
    memory = await db.get(store.Memory, memory_id, with_for_update=True)
    if memory is None:
        raise HTTPException(404, "Memory not found")
    await _authorize_memory(db, memory, principal, target_scope=scope)
    return memory, None


def _check_expected_memory(memory: store.Memory, payload: MemoryEdit) -> None:
    if payload.expected_content is not None and memories_api.memory_fact(
        memory.content
    ) != memories_api.memory_fact(payload.expected_content):
        raise HTTPException(
            409, "Memory changed since it was opened; refresh to review the latest version"
        )
    if payload.expected_scope is not None and memory.scope != payload.expected_scope:
        raise HTTPException(
            409, "Memory scope changed since it was opened; refresh to review the latest version"
        )


@router.patch("/{memory_id}")
async def edit_memory(
    memory_id: UUID, payload: MemoryEdit, db: DbDep, principal: PrincipalDep
) -> MemoryView:
    content = memories_api.memory_fact(payload.content) if payload.content is not None else None
    if content == "":
        raise HTTPException(422, "Memory content is required")
    if payload.scope is not None and payload.approved is not True:
        raise HTTPException(422, "Changing memory scope requires explicit approval")
    if payload.scope == "global" and content is None and payload.expected_content is None:
        raise HTTPException(422, "expected_content is required when promoting a memory globally")
    if content is None and payload.approved is None:
        raise HTTPException(422, "A content or approval change is required")
    async with db.begin():
        memory, target_project_id = await _lock_memory_for_edit(
            db, memory_id, payload.scope, principal
        )
        _check_expected_memory(memory, payload)
        if payload.scope is not None:
            if memory.origin_project_id is None and target_project_id is not None:
                memory.origin_project_id = target_project_id
            elif memory.origin_project_id is None and memory.project_id is not None:
                memory.origin_project_id = memory.project_id
            _set_memory_scope(memory, payload.scope, target_project_id)
        if payload.approved is not None:
            memory.approved = payload.approved
        if content is not None:
            memory.content = content
        [view] = await _memory_views(db, [memory], user_id=principal.user_id)
    return view


@router.delete("/{memory_id}", status_code=204)
async def delete_memory(memory_id: UUID, db: DbDep, principal: PrincipalDep) -> None:
    async with db.begin():
        memory = await db.get(store.Memory, memory_id, with_for_update=True)
        if memory is None:
            raise HTTPException(404, "Memory not found")
        await _authorize_memory(db, memory, principal)
        await db.delete(memory)


async def _suggest_procedure_scope(
    runtime: Runtime,
    account: Account,
    effective: Settings,
    run_id: UUID,
    draft: memories_api.ProcedureDraft,
) -> store.MemoryScope:
    try:
        async with asyncio.timeout(5), open_decision_lm(runtime, account, effective) as decision_lm:
            return await memories_api.recommend_procedure_scope(draft, lm=decision_lm)
    except Exception as error:
        _LOG.warning(
            "Procedure scope recommendation failed for %s (%s)", run_id, type(error).__name__
        )
        return "session"


def _record_refinement_error(outcome: str, error: BaseException) -> None:
    if active := active_span():
        record(active.set_status, "ERROR")
        record(active.set_attribute, "error.type", type(error).__name__)
        record(
            mlflow.update_current_trace,
            tags={"fleet.outcome": outcome, "fleet.error.stage": "memory_refine"},
        )


async def _run_refinement(
    runtime: Runtime,
    account: Account,
    keys: tuple[str, ...],
    effective: Settings,
    turn: TurnSource,
    run: store.Run,
    skills: list[str],
    observations: dict[str, Any],
) -> tuple[memories_api.ProcedureDraft, store.MemoryScope] | None:
    tags = {"fleet.run_id": str(turn.run_id), "fleet.trace.kind": "memory_refine"}
    with (
        root_trace(
            runtime.settings,
            "fleet.memory.refine",
            enabled=runtime.tracing_enabled,
            session_id=str(turn.session_id),
            tags=tags,
            secrets=keys,
        ),
        dspy.context(disable_history=True),
    ):
        try:
            try:
                async with asyncio.timeout(60), open_sub_lm(runtime, account, effective) as sub_lm:
                    draft = await memories_api.refine_turn(
                        run.prompt, skills, observations, lm=sub_lm
                    )
            except memories_api.UngroundedMemoryError as error:
                _LOG.warning("Refinement rejected for %s (%s)", run.id, error)
                draft = None
            if draft is None:
                if active_span() is not None:
                    record(mlflow.update_current_trace, tags={"fleet.outcome": "completed"})
                return None
            suggested_scope = await _suggest_procedure_scope(
                runtime, account, effective, run.id, draft
            )
        except asyncio.CancelledError as error:
            _record_refinement_error("cancelled", error)
            raise
        except Exception as error:
            _record_refinement_error("timeout" if is_timeout_error(error) else "failed", error)
            raise
        if active_span() is not None:
            record(mlflow.update_current_trace, tags={"fleet.outcome": "completed"})
        return draft, suggested_scope


async def _refined_view(
    db: AsyncSession, memory: store.Memory, principal: Principal
) -> RefineTurnView:
    # The turn may already have a memory that was shared globally and then revoked.
    if memory.scope == "global" and not memory.approved and not principal.is_admin:
        raise HTTPException(404, "Memory not found")
    [view] = await _memory_views(db, [memory], user_id=principal.user_id)
    return RefineTurnView(memory=view)


@router.post("")
async def refine_turn(
    turn: TurnSource, runtime: RuntimeDep, principal: PrincipalDep, account: AccountDep
) -> RefineTurnView:
    """Learn a procedure from a completed turn."""
    async with runtime.sessionmaker() as db:
        source = await store.get_turn_for_refinement(
            db, turn.session_id, turn.run_id, user_id=principal.user_id
        )
        if source is None:
            raise HTTPException(404, "Turn not found")
        run, existing = source
        if run.status != "completed":
            raise HTTPException(409, "Only a completed turn can be saved as a procedure")
        if existing is not None:
            return await _refined_view(db, existing, principal)
    skills, observations = memories_api.refinement_evidence(run.ui_parts)
    if not observations:
        raise HTTPException(409, "This turn has no saved steps to learn from")
    keys = await require_account_keys(runtime.sessionmaker, runtime.settings, account)
    effective = await effective_settings(runtime, account)
    try:
        refined = await _run_refinement(
            runtime, account, keys, effective, turn, run, skills, observations
        )
    except Exception as error:
        if is_timeout_error(error):
            raise HTTPException(504, "Saving the procedure timed out. Try again.") from error
        _LOG.warning("Refinement failed for %s (%s)", run.id, type(error).__name__)
        raise HTTPException(502, "Fleet could not save a procedure. Try again.") from error
    if refined is None:
        return RefineTurnView(memory=None)
    draft, suggested_scope = refined
    async with runtime.sessionmaker.begin() as db:
        memory = await store.save_turn_memory(
            db,
            turn.session_id,
            turn.run_id,
            user_id=principal.user_id,
            content=draft.content,
            skill_name=draft.skill_name,
            suggested_scope=suggested_scope,
        )
        return await _refined_view(db, memory, principal)
