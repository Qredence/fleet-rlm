"""Fact and procedure memories and their search."""

from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import (
    Select,
    Text,
    case,
    cast,
    func,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import TSQUERY
from sqlalchemy.ext.asyncio import (
    AsyncSession,
)
from sqlalchemy.sql.elements import ColumnElement

from .models import Memory, MemoryKind, MemoryScope, Project, Session, SessionFactory


async def list_memories(
    connection: AsyncSession,
    *,
    session_id: UUID | None = None,
    project_id: UUID | None = None,
    approved: bool | None = None,
    memory_id: UUID | None = None,
    kind: MemoryKind | None = None,
    scope: MemoryScope | None = None,
    before_id: UUID | None = None,
    q: str = "",
    limit: int = 100,
) -> list[Memory]:
    deleting_source = select(Session.id).where(
        Session.id == Memory.session_id, Session.deleting.is_(True)
    )
    filters: list[ColumnElement[bool]] = [~deleting_source.exists()]
    if session_id is not None:
        filters.append(Memory.session_id == session_id)
    if project_id is not None:
        members = select(Session.id).where(Session.project_id == project_id)
        filters.append((Memory.project_id == project_id) | Memory.session_id.in_(members))
    if approved is not None:
        filters.append(Memory.approved.is_(approved))
    if memory_id is not None:
        filters.append(Memory.id == memory_id)
    if kind is not None:
        filters.append(
            (Memory.source_run_id.is_not(None) | Memory.origin_run_id.is_not(None))
            if kind == "procedure"
            else (Memory.source_run_id.is_(None) & Memory.origin_run_id.is_(None))
        )
    if scope is not None:
        # A procedure keeps its source session even after Global approval.
        global_scope = (Memory.source_run_id.is_(None) & Memory.session_id.is_(None)) | (
            Memory.source_run_id.is_not(None)
            & Memory.procedure_scope.is_not_distinct_from("global")
            & Memory.approved.is_(True)
        )
        global_scope &= Memory.project_id.is_(None)
        filters.append(global_scope if scope == "global" else ~global_scope)
    if before_id is not None:
        filters.append(Memory.id < before_id)

    if q:
        # Explicit searches honor query terms; unlike recall, do not broaden them.
        stmt = _ranked_memory_query(q, filters)
    else:
        stmt = select(Memory).where(*filters).order_by(Memory.id.desc())
    return list(await connection.scalars(stmt.limit(limit)))


def _ranked_memory_query(query: str, filters: list[ColumnElement[bool]]) -> Select[Memory]:
    tsquery = func.websearch_to_tsquery("english", query)
    return (
        select(Memory)
        .where(*filters, Memory.search_tsv.bool_op("@@")(tsquery))
        .order_by(func.ts_rank(Memory.search_tsv, tsquery).desc(), Memory.id.desc())
    )


async def search_memories(
    db: SessionFactory,
    session_id: UUID | None,
    query: str,
    *,
    limit: int = 10,
    include_unapproved: bool = False,
    include_global: bool = True,
    project_id: UUID | None = None,
) -> list[Memory]:
    # Excluded scopes are filtered before ranking, so they never consume the limit.
    scope = Memory.session_id.is_(None) & Memory.project_id.is_(None)
    if session_id is not None:
        local = Memory.session_id == session_id
        scope = scope | local if include_global else local
    if project_id is not None:
        scope = scope | (Memory.project_id == project_id)
    filters = [scope, Memory.source_run_id.is_(None), Memory.origin_run_id.is_(None)]
    if not include_unapproved:
        filters.append(Memory.approved.is_(True))
    async with db() as connection:
        return await _match_memories(connection, query, filters, limit)


async def _match_memories(
    connection: AsyncSession, query: str, filters: list[ColumnElement[bool]], limit: int
) -> list[Memory]:
    # Keep PostgreSQL full-text queries within its parser limits for large chat messages.
    query = query[:8192]
    relaxed_q = cast(
        func.replace(cast(func.plainto_tsquery("english", query), Text), " & ", " | "),
        TSQUERY,
    )
    query_lexemes = func.tsvector_to_array(func.to_tsvector("english", query))
    memory_lexeme = func.unnest(func.tsvector_to_array(Memory.search_tsv)).column_valued("lexeme")
    overlap_count = (
        select(func.count()).where(memory_lexeme == func.any_(query_lexemes)).scalar_subquery()
    )
    min_overlap = case((func.cardinality(query_lexemes) <= 2, 1), else_=2)
    matches = list(await connection.scalars(_ranked_memory_query(query, filters).limit(limit)))
    if len(matches) < limit:
        relaxed_stmt = (
            select(Memory)
            .where(
                *filters,
                Memory.search_tsv.bool_op("@@")(relaxed_q),
                overlap_count >= min_overlap,
            )
            .order_by(
                overlap_count.desc(),
                func.ts_rank(Memory.search_tsv, relaxed_q).desc(),
                Memory.id.desc(),
            )
            .limit(limit - len(matches))
        )
        if matches:
            relaxed_stmt = relaxed_stmt.where(Memory.id.not_in([memory.id for memory in matches]))
        matches.extend(await connection.scalars(relaxed_stmt))
    return matches


def _shared_procedure_scopes(
    filters: Sequence[ColumnElement[bool]], selected_skills: list[str], project_id: UUID | None
) -> list[list[ColumnElement[bool]]]:
    """Approved project procedures rank above qualified global ones."""
    live = select(Session.id).where(Session.deleting.is_(False))
    shared = [*filters, Memory.skill_name.is_(None) | Memory.skill_name.in_(selected_skills)]
    scopes = []
    if project_id is not None:
        scopes.append(
            [*shared, Memory.procedure_scope == "project", Memory.project_id == project_id]
        )
    scopes.append([*shared, Memory.procedure_scope == "global", Memory.session_id.in_(live)])
    return scopes


async def recall_procedures(
    db: SessionFactory,
    session_id: UUID,
    query: str,
    selected_skills: list[str],
    project_id: UUID | None = None,
) -> list[Memory]:
    """Prefer source-session procedures, then the project's, then task-matched global ones."""
    limit = 2
    filters = [
        Memory.approved.is_(True),
        Memory.source_run_id.is_not(None) | Memory.origin_run_id.is_not(None),
    ]
    local = [
        *filters,
        Memory.session_id == session_id,
        Memory.procedure_scope.is_distinct_from("global"),
    ]
    async with db() as connection:
        procedures = []
        if selected_skills:
            procedures = list(
                await connection.scalars(
                    select(Memory)
                    .where(*local, Memory.skill_name.in_(selected_skills))
                    .order_by(Memory.id.desc())
                    .limit(limit)
                )
            )
        for scope in (
            [*local, Memory.skill_name.is_(None)],
            *_shared_procedure_scopes(filters, selected_skills, project_id),
        ):
            if len(procedures) >= limit:
                break
            # A concurrent scope change between statements must not duplicate a procedure.
            if procedures:
                scope.append(Memory.id.not_in([row.id for row in procedures]))
            procedures.extend(
                await _match_memories(connection, query, scope, limit - len(procedures))
            )
        return procedures


async def list_approved_session_memories(
    db: SessionFactory, session_id: UUID, *, limit: int = 10
) -> list[Memory]:
    """Return the most recent approved factual memories belonging to this session."""
    async with db() as connection:
        result = await connection.scalars(
            select(Memory)
            .where(
                Memory.session_id == session_id,
                Memory.approved.is_(True),
                Memory.source_run_id.is_(None),
            )
            .order_by(Memory.id.desc())
            .limit(limit)
        )
        return list(result)


async def save_or_update_memory(
    db: SessionFactory,
    *,
    session_id: UUID | None,
    content: str,
    approved: bool = False,
    project_id: UUID | None = None,
    memory_id: UUID | None = None,
) -> Memory:
    async with db.begin() as connection:
        if project_id is not None:
            # Lock the project before the thread, the order project saves and turns use.
            # The memory's project foreign key would otherwise take it after the thread.
            await connection.execute(
                select(Project.id)
                .where(Project.id == project_id)
                .with_for_update(read=True, key_share=True)
            )
        if project_id is not None and not await connection.scalar(
            select(Session.id)
            .where(
                Session.id == session_id,
                Session.project_id == project_id,
                Session.deleting.is_(False),
            )
            .with_for_update()
        ):
            raise LookupError("Project thread unavailable")
        if memory_id is None:
            memory = Memory(
                project_id=project_id,
                origin_session_id=session_id if project_id else None,
                session_id=session_id,
                content=content,
                approved=approved,
            )
            connection.add(memory)
        else:
            memory = await connection.scalar(
                update(Memory)
                .where(
                    Memory.id == memory_id,
                    Memory.project_id == project_id,
                    Memory.session_id == session_id
                    if project_id is None
                    else Memory.origin_run_id.is_(None),
                    Memory.source_run_id.is_(None),
                )
                .values(content=content, approved=approved)
                .returning(Memory)
            )
            if memory is None:
                raise LookupError(f"Memory {memory_id} does not exist in this scope")
    return memory
