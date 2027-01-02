"""Reviewed memories and installed Skills."""

import asyncio
import logging
from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

import mlflow
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from fleet_rlm.api.deps import DbDep, RuntimeDep, skill_registry
from fleet_rlm.api.files import read_workspace_file, workspace_file
from fleet_rlm.config import Settings
from fleet_rlm.db import knowledge, models
from fleet_rlm.db.core import lock_session
from fleet_rlm.db.projects import lock_active_project, lock_member
from fleet_rlm.llm.access import effective_settings, open_decision_lm, open_sub_lm
from fleet_rlm.llm.factory import is_timeout_error
from fleet_rlm.memory import module as memories_api
from fleet_rlm.runtime import Runtime
from fleet_rlm.skills.registry import MAX_SKILL_BYTES
from fleet_rlm.storage import StorageIntegrityError
from fleet_rlm.tracing import active_span, record, record_trace_failure, root_trace

memories_router = APIRouter(prefix="/memories", tags=["memories"])
_LOG = logging.getLogger(__name__)


class MemoryView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    kind: models.MemoryKind
    scope: models.MemoryScope
    suggested_scope: models.MemoryScope | None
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
    scope: models.MemoryScope | None = None
    expected_content: str | None = None
    expected_scope: models.MemoryScope | None = None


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
    kind: models.MemoryKind | None = None
    scope: models.MemoryScope | None = None
    before_id: UUID | None = None


@memories_router.get("")
async def list_memories(
    db: DbDep,
    query: Annotated[MemoryQuery, Query()],
) -> list[MemoryView]:
    term = query.q.strip()
    if term and query.before_id is not None:
        raise HTTPException(422, "Search results cannot be paged with before_id")
    memories = await knowledge.list_memories(
        db,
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
    return await _memory_views(db, memories)


async def _memory_views(db: AsyncSession, memories: list[models.Memory]) -> list[MemoryView]:
    sources = {
        memory.origin_session_id
        for memory in memories
        if memory.origin_session_id
        and memory.project_id is None
        and memory.origin_project_id is None
    }
    members = select(models.Session.id, models.Session.project_id).where(
        models.Session.id.in_(sources)
    )
    projects = {row.id: row.project_id for row in await db.execute(members)} if sources else {}
    return [
        MemoryView.model_validate(memory).model_copy(
            update={
                "project_id": (
                    memory.project_id
                    or memory.origin_project_id
                    or projects.get(memory.origin_session_id)
                )
            }
        )
        for memory in memories
    ]


async def _origin_project_id(db: AsyncSession, memory: models.Memory) -> UUID | None:
    if memory.project_id is not None:
        return memory.project_id
    if memory.origin_project_id is not None:
        return memory.origin_project_id
    if memory.origin_session_id is None:
        return None
    return await db.scalar(
        select(models.Session.project_id).where(models.Session.id == memory.origin_session_id)
    )


def _set_memory_scope(
    memory: models.Memory, scope: models.MemoryScope, target_project_id: UUID | None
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


async def _lock_session_memory_for_edit(db: AsyncSession, memory_id: UUID) -> models.Memory:
    unlocked = await db.get(models.Memory, memory_id)
    if unlocked is None:
        raise HTTPException(404, "Memory not found")
    origin_session_id = unlocked.origin_session_id
    if origin_session_id is None:
        raise HTTPException(422, "The thread this memory came from was deleted")
    # Always lock Session before Memory to match release_deleting_session cascade order.
    try:
        await lock_session(db, origin_session_id)
    except models.SessionNotFoundError as error:
        raise HTTPException(422, "The thread this memory came from was deleted") from error
    memory = await db.get(models.Memory, memory_id, with_for_update=True, populate_existing=True)
    if memory is None:
        raise HTTPException(404, "Memory not found")
    if memory.origin_session_id != origin_session_id:
        raise HTTPException(409, "Memory ownership changed; retry")
    return memory


async def _lock_project_memory_for_edit(
    db: AsyncSession, memory_id: UUID
) -> tuple[models.Memory, UUID]:
    unlocked = await db.get(models.Memory, memory_id)
    if unlocked is None:
        raise HTTPException(404, "Memory not found")
    target_project_id = await _origin_project_id(db, unlocked)
    if target_project_id is None:
        raise HTTPException(422, "The thread this memory came from was deleted")
    # Always lock Project before Memory to match save_or_update_memory and edit_project.
    await lock_active_project(db, target_project_id)
    memory = await db.get(models.Memory, memory_id, with_for_update=True, populate_existing=True)
    if memory is None:
        raise HTTPException(404, "Memory not found")
    if await _origin_project_id(db, memory) != target_project_id:
        raise HTTPException(409, "Memory ownership changed; retry")
    return memory, target_project_id


async def _lock_memory_for_edit(
    db: AsyncSession, memory_id: UUID, scope: models.MemoryScope | None
) -> tuple[models.Memory, UUID | None]:
    if scope == "project":
        return await _lock_project_memory_for_edit(db, memory_id)
    if scope == "session":
        return await _lock_session_memory_for_edit(db, memory_id), None
    memory = await db.get(models.Memory, memory_id, with_for_update=True)
    if memory is None:
        raise HTTPException(404, "Memory not found")
    return memory, None


def _check_expected_memory(memory: models.Memory, payload: MemoryEdit) -> None:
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


@memories_router.patch("/{memory_id}")
async def edit_memory(memory_id: UUID, payload: MemoryEdit, db: DbDep) -> MemoryView:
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
        memory, target_project_id = await _lock_memory_for_edit(db, memory_id, payload.scope)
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
        [view] = await _memory_views(db, [memory])
    return view


@memories_router.delete("/{memory_id}", status_code=204)
async def delete_memory(memory_id: UUID, db: DbDep) -> None:
    async with db.begin():
        memory = await db.get(models.Memory, memory_id)
        if memory is None:
            raise HTTPException(404, "Memory not found")
        await db.delete(memory)


async def _suggest_procedure_scope(
    runtime: Runtime,
    effective: Settings,
    run_id: UUID,
    draft: memories_api.ProcedureDraft,
) -> models.MemoryScope:
    try:
        async with asyncio.timeout(5), open_decision_lm(runtime, effective) as decision_lm:
            return await memories_api.recommend_procedure_scope(draft, lm=decision_lm)
    except Exception as error:
        _LOG.warning(
            "Procedure scope recommendation failed for %s (%s)", run_id, type(error).__name__
        )
        return "session"


async def _run_refinement(
    runtime: Runtime,
    effective: Settings,
    turn: TurnSource,
    run: models.Run,
    skills: list[str],
    observations: dict[str, Any],
) -> tuple[memories_api.ProcedureDraft, models.MemoryScope] | None:
    tags = {"fleet.run_id": str(turn.run_id), "fleet.trace.kind": "memory_refine"}
    with root_trace(
        runtime.settings,
        "fleet.memory.refine",
        enabled=runtime.tracing_enabled,
        session_id=str(turn.session_id),
        tags=tags,
    ):
        try:
            try:
                async with asyncio.timeout(60), open_sub_lm(runtime, effective) as sub_lm:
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
            suggested_scope = await _suggest_procedure_scope(runtime, effective, run.id, draft)
        except asyncio.CancelledError as error:
            record_trace_failure("cancelled", error, stage="memory_refine")
            raise
        except Exception as error:
            outcome = "timeout" if is_timeout_error(error) else "failed"
            record_trace_failure(outcome, error, stage="memory_refine")
            raise
        if active_span() is not None:
            record(mlflow.update_current_trace, tags={"fleet.outcome": "completed"})
        return draft, suggested_scope


@memories_router.post("")
async def refine_turn(turn: TurnSource, runtime: RuntimeDep) -> RefineTurnView:
    """Learn a procedure from a completed turn."""
    async with runtime.sessionmaker() as db:
        source = await knowledge.get_turn_for_refinement(db, turn.session_id, turn.run_id)
        if source is None:
            raise HTTPException(404, "Turn not found")
        run, existing = source
        if run.status != "completed":
            raise HTTPException(409, "Only a completed turn can be saved as a procedure")
        if existing is not None:
            [view] = await _memory_views(db, [existing])
            return RefineTurnView(memory=view)
    skills, observations = memories_api.refinement_evidence(run.ui_parts)
    if not observations:
        raise HTTPException(409, "This turn has no saved steps to learn from")
    effective = await effective_settings(runtime)
    try:
        refined = await _run_refinement(runtime, effective, turn, run, skills, observations)
    except Exception as error:
        if is_timeout_error(error):
            raise HTTPException(504, "Saving the procedure timed out. Try again.") from error
        _LOG.warning("Refinement failed for %s (%s)", run.id, type(error).__name__)
        raise HTTPException(502, "Fleet could not save a procedure. Try again.") from error
    if refined is None:
        return RefineTurnView(memory=None)
    draft, suggested_scope = refined
    async with runtime.sessionmaker.begin() as db:
        memory = await knowledge.save_turn_memory(
            db,
            turn.session_id,
            turn.run_id,
            content=draft.content,
            skill_name=draft.skill_name,
            suggested_scope=suggested_scope,
        )
        [view] = await _memory_views(db, [memory])
    return RefineTurnView(memory=view)


skills_router = APIRouter(prefix="/skills", tags=["skills"])


class SkillView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    name: str
    description: str


class SkillDetail(SkillView):
    body: str


class SkillInstall(BaseModel, extra="forbid"):
    session_id: UUID
    path: str = Field(min_length=1, max_length=4096)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    scope: Literal["project", "global"] = "project"


@skills_router.get("")
async def list_skills(runtime: RuntimeDep, project_id: UUID | None = None) -> list[SkillView]:
    registry = await skill_registry(runtime, project_id)
    return [
        SkillView.model_validate(skill) for skill in registry.available_skills(runtime.settings)
    ]


@skills_router.get("/{name}")
async def get_skill(name: str, runtime: RuntimeDep, project_id: UUID | None = None) -> SkillDetail:
    registry = await skill_registry(runtime, project_id)
    skill = registry.pin_names().get(name)
    if skill and not skill.unavailable_reason(runtime.settings):
        return SkillDetail.model_validate(skill)
    raise HTTPException(404, "Skill not found")


@skills_router.post("", status_code=201)
async def install_skill(payload: SkillInstall, runtime: RuntimeDep) -> SkillView:
    if not payload.path.startswith("artifacts/") or not payload.path.endswith("/SKILL.md"):
        raise HTTPException(400, "Only generated SKILL.md artifacts can be installed")
    file = await workspace_file(runtime, payload.session_id, payload.path)
    if file.kind != "artifact":
        raise HTTPException(400, "Only generated SKILL.md artifacts can be installed")
    if file.size_bytes > MAX_SKILL_BYTES:
        raise HTTPException(413, "SKILL.md must be at most 64 KiB")
    if file.sha256 != payload.sha256:
        raise HTTPException(409, "The artifact changed. Reopen its preview and try again.")
    try:
        content = await read_workspace_file(
            runtime, file, max_bytes=MAX_SKILL_BYTES, expected_sha=payload.sha256
        )
    except StorageIntegrityError as error:
        raise HTTPException(
            409, "The artifact changed. Reopen its preview and try again."
        ) from error
    try:
        skill = runtime.skills.validate_install(content)
    except FileExistsError as error:
        raise HTTPException(409, str(error)) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    try:
        async with runtime.sessionmaker.begin() as db:
            member = await lock_member(db, payload.session_id)
            target_project_id = member.project_id if payload.scope == "project" else None
            await knowledge.install_skill(db, skill.name, content, target_project_id)
    except models.SkillConflictError as error:
        raise HTTPException(409, str(error)) from error
    return SkillView.model_validate(skill)


@skills_router.delete("/{name}", status_code=204)
async def remove_global_skill(name: str, runtime: RuntimeDep) -> None:
    try:
        async with runtime.sessionmaker.begin() as db:
            deleted = await knowledge.delete_global_skill(db, name)
    except models.SkillConflictError as error:
        raise HTTPException(409, str(error)) from error
    if not deleted:
        raise HTTPException(404, "Global Skill not found")
