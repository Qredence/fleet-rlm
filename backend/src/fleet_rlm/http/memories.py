"""Review memories and save a turn as a procedure."""

import asyncio
import logging
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import db as store
from .. import memory as memories_api
from ..db.projects import lock_active_project
from .dependencies import DbDep, RuntimeDep
from .models import effective_settings, request_decision_lm, workspace_sub_lm

router = APIRouter()
_LOG = logging.getLogger(__name__)


class MemoryView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    session_id: UUID | None
    source_run_id: UUID | None
    skill_name: str | None
    procedure_scope: store.MemoryScope | None
    suggested_scope: store.MemoryScope | None
    content: str
    approved: bool
    created_at: datetime
    origin_session_id: UUID | None = None
    origin_run_id: UUID | None = None
    project_id: UUID | None = None

    @field_validator("content")
    @classmethod
    def display_fact(cls, content: str) -> str:
        return memories_api.memory_fact(content)


class MemoryEdit(BaseModel):
    content: str | None = Field(default=None, min_length=1)
    approved: bool | None = None
    procedure_scope: store.MemoryScope | None = None


class RefineTurnView(BaseModel):
    memory: MemoryView | None


@router.get("/memories")
async def list_memories(
    db: DbDep,
    session_id: UUID | None = None,
    project_id: UUID | None = None,
    approved: bool | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    memory_id: UUID | None = None,
    q: Annotated[str, Query(max_length=200)] = "",
    kind: store.MemoryKind | None = None,
    # Project procedures list with session ones: neither is shared across the instance.
    scope: Literal["session", "global"] | None = None,
    before_id: UUID | None = None,
) -> list[MemoryView]:
    term = q.strip()
    if term and before_id is not None:
        raise HTTPException(422, "Search results cannot be paged with before_id")
    memories = await store.list_memories(
        db,
        session_id=session_id,
        project_id=project_id,
        approved=approved,
        memory_id=memory_id,
        kind=kind,
        scope=scope,
        before_id=before_id,
        q=term,
        limit=min(100, limit) if term else limit,
    )
    return await _memory_views(db, memories)


async def _memory_views(db: AsyncSession, memories: list[store.Memory]) -> list[MemoryView]:
    sources = {memory.session_id for memory in memories if memory.source_run_id is not None}
    members = select(store.Session.id, store.Session.project_id).where(
        store.Session.id.in_(sources), store.Session.project_id.is_not(None)
    )
    projects = {row.id: row.project_id for row in await db.execute(members)}
    return [
        MemoryView.model_validate(memory).model_copy(
            update={"project_id": memory.project_id or projects.get(memory.session_id)}
        )
        for memory in memories
    ]


async def _edit_memory_record(
    db: AsyncSession, memory: store.Memory, payload: MemoryEdit, content: str | None
):
    if payload.procedure_scope is not None and (
        memory.source_run_id is None or memory.session_id is None
    ):
        raise HTTPException(422, "Scope can only be chosen for a procedure memory")
    if payload.approved is not None:
        memory.approved = payload.approved
    if payload.procedure_scope is not None:
        memory.procedure_scope = payload.procedure_scope
    if content is not None:
        memory.content = content
    if not memory.approved and memory.procedure_scope in ("global", "project"):
        memory.procedure_scope = "session"
    if memory.source_run_id:
        await _set_procedure_owner(db, memory)


async def _set_procedure_owner(db: AsyncSession, memory: store.Memory) -> None:
    if memory.procedure_scope == "project":
        memory.project_id = await db.scalar(
            select(store.Session.project_id).where(store.Session.id == memory.session_id)
        )
        if memory.project_id is None:
            raise HTTPException(422, "Only a procedure from a project thread can be shared with it")
    else:
        memory.project_id = None
    if memory.project_id:
        await lock_active_project(db, memory.project_id)
    memory.origin_session_id = memory.session_id if memory.project_id else None
    memory.origin_run_id = memory.source_run_id if memory.project_id else None


@router.patch("/memories/{memory_id}")
async def edit_memory(memory_id: UUID, payload: MemoryEdit, db: DbDep) -> MemoryView:
    content = memories_api.memory_fact(payload.content) if payload.content is not None else None
    if content == "":
        raise HTTPException(422, "Memory content is required")
    if payload.procedure_scope is not None and payload.approved is not True:
        raise HTTPException(422, "Procedure scope requires explicit approval")
    if content is None and payload.approved is None:
        raise HTTPException(422, "A content or approval change is required")
    async with db.begin():
        memory = await db.get(store.Memory, memory_id, with_for_update=True)
        if memory is None:
            raise HTTPException(404, "Memory not found")
        if memory.origin_run_id and memory.project_id and memory.source_run_id is None:
            # Detached procedures have no live session to fall back to on revocation.
            if payload.procedure_scope not in (None, "project"):
                raise HTTPException(422, "A retained procedure belongs to its project")
            if payload.approved:
                await lock_active_project(db, memory.project_id)
            memory.procedure_scope = "project"
            if payload.approved is not None:
                memory.approved = payload.approved
            if content is not None:
                memory.content = content
        else:
            await _edit_memory_record(db, memory, payload, content)
        [view] = await _memory_views(db, [memory])
    return view


@router.delete("/memories/{memory_id}", status_code=204)
async def delete_memory(memory_id: UUID, db: DbDep) -> None:
    async with db.begin():
        memory = await db.get(store.Memory, memory_id)
        if memory is None:
            raise HTTPException(404, "Memory not found")
        await db.delete(memory)


@router.post("/sessions/{session_id}/runs/{run_id}/refine")
async def refine_turn(session_id: UUID, run_id: UUID, runtime: RuntimeDep) -> RefineTurnView:
    source = await store.get_turn_for_refinement(runtime.sessionmaker, session_id, run_id)
    if source is None:
        raise HTTPException(404, "Turn not found")
    run, existing = source
    if run.status != "completed":
        raise HTTPException(409, "Only a completed turn can be saved as a procedure")
    if existing is not None:
        return RefineTurnView(memory=MemoryView.model_validate(existing))
    skills, observations = memories_api.refinement_evidence(run.ui_parts)
    if not observations:
        raise HTTPException(409, "This turn has no saved steps to learn from")
    effective = await effective_settings(runtime)
    try:
        async with asyncio.timeout(60):
            draft = await memories_api.refine_turn(
                run.prompt, skills, observations, lm=await workspace_sub_lm(runtime, effective)
            )
    except memories_api.UngroundedMemoryError as error:
        _LOG.warning("Refinement rejected for %s (%s)", run.id, error)
        draft = None
    except TimeoutError as error:
        raise HTTPException(504, "Saving the procedure timed out. Try again.") from error
    except Exception as error:
        _LOG.warning("Refinement failed for %s (%s)", run.id, type(error).__name__)
        raise HTTPException(502, "Fleet could not save a procedure. Try again.") from error
    if draft is None:
        return RefineTurnView(memory=None)
    suggested_scope: store.MemoryScope = "session"
    try:
        async with asyncio.timeout(5):
            suggested_scope = await memories_api.recommend_procedure_scope(
                draft, lm=await request_decision_lm(runtime, effective)
            )
    except Exception as error:
        _LOG.warning(
            "Procedure scope recommendation failed for %s (%s)", run.id, type(error).__name__
        )
    memory = await store.save_turn_memory(
        runtime.sessionmaker,
        session_id,
        run_id,
        content=draft.content,
        skill_name=draft.skill_name,
        suggested_scope=suggested_scope,
    )
    return RefineTurnView(memory=MemoryView.model_validate(memory))
