"""Review memories, evaluate them and refine a turn into one."""

import asyncio
import logging
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import db as store
from .. import memory as memories_api
from ..db.projects import lock_active_project
from ..runtime import Runtime
from . import memory_evaluations
from .dependencies import DbDep, RuntimeDep
from .models import _effective_settings, _request_decision_lm, _workspace_sub_lm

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
    evaluation_available: bool | None = None
    evaluation_job_id: UUID | None = None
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
    use_proposal_from: UUID | None = None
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
    evaluations = await memory_evaluations.summaries(
        db, [memory.id for memory in memories if memory_evaluations.covered(memory)]
    )
    sources = {memory.session_id for memory in memories if memory.source_run_id is not None}
    members = select(store.Session.id, store.Session.project_id).where(
        store.Session.id.in_(sources), store.Session.project_id.is_not(None)
    )
    projects = {row.id: row.project_id for row in await db.execute(members)}
    return [
        MemoryView.model_validate(memory).model_copy(
            update={
                "project_id": memory.project_id or projects.get(memory.session_id),
                **evaluations.get(memory.id, {}),
            }
        )
        for memory in memories
    ]


@router.post("/memories/{memory_id}/evaluate", status_code=202)
async def evaluate_memory(
    memory_id: UUID, request: Request, runtime: RuntimeDep
) -> dict[str, UUID]:
    return {"job_id": await memory_evaluations.start(runtime, memory_id)}


async def _memory_evidence(
    runtime: Runtime,
    memory_id: UUID,
    payload: MemoryEdit,
) -> str | None:
    if payload.procedure_scope != "global" and payload.use_proposal_from is None:
        return None
    async with runtime.sessionmaker() as db:
        memory = await db.get(store.Memory, memory_id)
        if memory is None or not memory_evaluations.covered(memory):
            return None
        if not await memory_evaluations.available(db, memory):
            raise HTTPException(409, "Benchmark unavailable for this memory")
    _, snapshot = await memory_evaluations.snapshot(runtime)
    return snapshot["fingerprint"]


async def _apply_memory_proposal(
    db: AsyncSession, memory: store.Memory, job_id: UUID, fingerprint: str
):
    job = await db.get(store.OptimizationJob, job_id)
    evidence = memory_evaluations.report(job, fingerprint)
    versions = evidence.get("versions", {})
    if (
        memory.approved
        or job is None
        or job.memory_id != memory.id
        or evidence.get("offer_proposal") is not True
        or versions.get("current") != memory.content
    ):
        raise HTTPException(409, "This proposed text is no longer available for the pending memory")
    if not (proposal := versions.get("proposal")) or not memory_evaluations.qualifies(
        evidence, proposal
    ):
        raise HTTPException(409, "The proposed text requires qualifying evidence")
    memory.content = proposal


async def _check_global_approval(
    db: AsyncSession,
    memory: store.Memory,
    payload: MemoryEdit,
    content: str | None,
    fingerprint: str | None,
):
    if payload.procedure_scope != "global" or not memory_evaluations.covered(memory):
        return
    if content is not None and content != memory.content:
        raise HTTPException(422, "Save changes before approving globally")
    job = await memory_evaluations.latest_job(db, memory.id)
    evidence = memory_evaluations.report(job, fingerprint or "")
    if not memory_evaluations.qualifies(evidence, memory.content):
        raise HTTPException(
            409, "Evaluate this exact memory text and pass Global qualification first"
        )


async def _edit_memory_record(
    db: AsyncSession,
    memory: store.Memory,
    payload: MemoryEdit,
    content: str | None,
    fingerprint: str | None,
):
    if payload.use_proposal_from is not None:
        if fingerprint is None or content is not None or payload.approved is not None:
            raise HTTPException(422, "Apply a proposal as a separate review action")
        await _apply_memory_proposal(db, memory, payload.use_proposal_from, fingerprint)
        return
    if payload.procedure_scope is not None and (
        memory.source_run_id is None or memory.session_id is None
    ):
        raise HTTPException(422, "Scope can only be chosen for a procedure memory")
    await _check_global_approval(db, memory, payload, content, fingerprint)
    if payload.approved is not None:
        memory.approved = payload.approved
    if payload.procedure_scope is not None:
        memory.procedure_scope = payload.procedure_scope
    if content is not None and content != memory.content:
        memory.content = content
        if (
            memory.procedure_scope == "global"
            and memory_evaluations.covered(memory)
            and payload.procedure_scope != "global"
        ):
            memory.approved = False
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
async def edit_memory(
    memory_id: UUID,
    payload: MemoryEdit,
    db: DbDep,
    runtime: RuntimeDep,
) -> MemoryView:
    content = memories_api.memory_fact(payload.content) if payload.content is not None else None
    if content == "":
        raise HTTPException(422, "Memory content is required")
    if payload.procedure_scope is not None and payload.approved is not True:
        raise HTTPException(422, "Procedure scope requires explicit approval")
    if content is None and payload.approved is None and payload.use_proposal_from is None:
        raise HTTPException(422, "A content or approval change is required")
    fingerprint = await _memory_evidence(runtime, memory_id, payload)
    async with db.begin():
        memory = await db.get(store.Memory, memory_id, with_for_update=True)
        if memory is None:
            raise HTTPException(404, "Memory not found")
        if memory.origin_run_id and memory.project_id and memory.source_run_id is None:
            # Detached procedures have no live session to fall back to on revocation.
            if payload.procedure_scope not in (None, "project") or payload.use_proposal_from:
                raise HTTPException(422, "A retained procedure belongs to its project")
            if payload.approved:
                await lock_active_project(db, memory.project_id)
            memory.procedure_scope = "project"
            if payload.approved is not None:
                memory.approved = payload.approved
            if content is not None:
                memory.content = content
        else:
            await _edit_memory_record(db, memory, payload, content, fingerprint)
        # Include evaluation state for the review UI. A failed lookup rolls the edit back,
        # so an applied proposal stays retryable.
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
        raise HTTPException(409, "Only completed turns can be refined")
    if existing is not None:
        return RefineTurnView(memory=MemoryView.model_validate(existing))
    skills, observations = memories_api.refinement_evidence(run.ui_parts)
    if not observations:
        raise HTTPException(409, "This turn has no saved RLM telemetry")
    effective = await _effective_settings(runtime)
    try:
        async with asyncio.timeout(30):
            draft = await memories_api.refine_turn(
                run.prompt, skills, observations, lm=await _workspace_sub_lm(runtime, effective)
            )
    except memories_api.UngroundedMemoryError as error:
        _LOG.warning("Refinement rejected for %s (%s)", run.id, error)
        draft = None
    except TimeoutError as error:
        raise HTTPException(504, "Refinement timed out. Try again.") from error
    except Exception as error:
        _LOG.warning("Refinement failed for %s (%s)", run.id, type(error).__name__)
        raise HTTPException(502, "Fleet could not refine this turn. Try again.") from error
    if draft is None:
        return RefineTurnView(memory=None)
    suggested_scope: store.MemoryScope = "session"
    try:
        async with asyncio.timeout(5):
            suggested_scope = await memories_api.recommend_procedure_scope(
                draft, lm=await _request_decision_lm(runtime, effective)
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
