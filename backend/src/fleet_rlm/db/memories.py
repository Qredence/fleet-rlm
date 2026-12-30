"""Fact and procedure memories and their search."""

from uuid import UUID

from sqlalchemy import (
    Select,
    Text,
    case,
    cast,
    func,
    or_,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import TSQUERY
from sqlalchemy.ext.asyncio import (
    AsyncSession,
)
from sqlalchemy.sql.elements import ColumnElement

from fleet_rlm.db.models import (
    SESSION_WRITE_LOCK,
    Memory,
    MemoryKind,
    MemoryScope,
    Project,
    ProjectMember,
    Run,
    Session,
    SessionNotFoundError,
)


async def list_memories(
    connection: AsyncSession,
    *,
    user_id: str,
    is_admin: bool,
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
    owned_projects = select(ProjectMember.project_id).where(ProjectMember.user_id == user_id)
    owned_sessions = select(Session.id).where(Session.project_id.in_(owned_projects))
    global_visible = (
        (Memory.scope == "global")
        if is_admin
        else ((Memory.scope == "global") & Memory.approved.is_(True))
    )
    visible = or_(
        Memory.project_id.in_(owned_projects),
        Memory.project_id.is_(None) & Memory.session_id.in_(owned_sessions),
        global_visible,
    )
    deleting = select(Session.id).where(Session.id == Memory.session_id, Session.deleting)
    filters: list[ColumnElement[bool]] = [~deleting.exists(), visible]
    if session_id is not None:
        filters.append(Memory.origin_session_id == session_id)
    if project_id is not None:
        members = select(Session.id).where(Session.project_id == project_id)
        filters.append((Memory.project_id == project_id) | Memory.session_id.in_(members))
    if approved is not None:
        filters.append(Memory.approved.is_(approved))
    if memory_id is not None:
        filters.append(Memory.id == memory_id)
    if kind is not None:
        filters.append(Memory.kind == kind)
    if scope is not None:
        filters.append(Memory.scope == scope)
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
    db: AsyncSession,
    query: str,
    *,
    project_id: UUID,
    limit: int = 10,
    include_unapproved: bool = False,
    include_global: bool = False,
) -> list[Memory]:
    """Search a project's facts first, then fill remaining slots with approved global facts."""
    project_filters: list[ColumnElement[bool]] = [
        Memory.kind == "fact",
        Memory.project_id == project_id,
    ]
    if not include_unapproved:
        project_filters.append(Memory.approved.is_(True))
    matches = await _match_memories(db, query, project_filters, limit)
    if include_global and len(matches) < limit:
        global_filters: list[ColumnElement[bool]] = [
            Memory.kind == "fact",
            Memory.scope == "global",
            Memory.approved.is_(True),
        ]
        if matches:
            global_filters.append(Memory.id.not_in([row.id for row in matches]))
        matches.extend(await _match_memories(db, query, global_filters, limit - len(matches)))
    return matches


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


async def recall_procedures(
    db: AsyncSession,
    session_id: UUID,
    query: str,
    selected_skills: list[str],
    project_id: UUID,
) -> list[Memory]:
    """Prefer procedures from this thread, then the project's, then task-matched global ones."""
    limit = 2
    approved: list[ColumnElement[bool]] = [
        Memory.kind == "procedure",
        Memory.approved.is_(True),
    ]
    local = [*approved, Memory.origin_session_id == session_id, Memory.scope != "global"]
    shared = [*approved, Memory.skill_name.is_(None) | Memory.skill_name.in_(selected_skills)]
    searches = [
        [*local, Memory.skill_name.is_(None)],
        [*shared, Memory.project_id == project_id],
        [*shared, Memory.scope == "global"],
    ]
    procedures = []
    if selected_skills:
        procedures = list(
            await db.scalars(
                select(Memory)
                .where(*local, Memory.skill_name.in_(selected_skills))
                .order_by(Memory.id.desc())
                .limit(limit)
            )
        )
    for filters in searches:
        if len(procedures) >= limit:
            break
        # A concurrent scope change between statements must not duplicate a procedure.
        if procedures:
            filters.append(Memory.id.not_in([row.id for row in procedures]))
        procedures.extend(await _match_memories(db, query, filters, limit - len(procedures)))
    return procedures


async def list_approved_session_memories(
    db: AsyncSession, session_id: UUID, *, limit: int = 10
) -> list[Memory]:
    """Return the most recent approved facts that came from this session."""
    result = await db.scalars(
        select(Memory)
        .where(Memory.origin_session_id == session_id, Memory.approved, Memory.kind == "fact")
        .order_by(Memory.id.desc())
        .limit(limit)
    )
    return list(result)


async def save_or_update_memory(
    db: AsyncSession,
    *,
    project_id: UUID,
    session_id: UUID,
    content: str,
    approved: bool = False,
    memory_id: UUID | None = None,
) -> Memory:
    """Save or revise a project-scoped fact from one of its live threads."""
    # Lock the project before the thread, the order project saves and turns use.
    # The memory's project foreign key would otherwise take it after the thread.
    if not await db.scalar(
        select(Project.id)
        .where(Project.id == project_id, Project.archived_at.is_(None))
        .with_for_update(read=True, key_share=True)
    ):
        raise LookupError("Project unavailable")
    if not await db.scalar(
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
            kind="fact",
            scope="project",
            session_id=None,
            project_id=project_id,
            origin_session_id=session_id,
            origin_project_id=project_id,
            content=content,
            approved=approved,
        )
        db.add(memory)
        await db.flush()
        return memory
    memory = await db.scalar(
        update(Memory)
        .where(
            Memory.id == memory_id,
            Memory.kind == "fact",
            Memory.scope == "project",
            Memory.project_id == project_id,
            Memory.session_id.is_(None),
        )
        .values(content=content, approved=approved)
        .returning(Memory)
    )
    if memory is None:
        raise LookupError(f"Memory {memory_id} does not exist in this scope")
    return memory


async def get_turn_for_refinement(
    db: AsyncSession, session_id: UUID, run_id: UUID, *, user_id: str
) -> tuple[Run, Memory | None] | None:
    query = (
        select(Run, Memory)
        .join(Session, Session.id == Run.session_id)
        .join(ProjectMember, ProjectMember.project_id == Session.project_id)
        .outerjoin(Memory, Memory.origin_run_id == Run.id)
        .where(
            Run.id == run_id,
            Run.session_id == session_id,
            ProjectMember.user_id == user_id,
            Session.deleting.is_(False),
        )
    )
    row = (await db.execute(query)).one_or_none()
    return (row[0], row[1]) if row is not None else None


async def save_turn_memory(
    db: AsyncSession,
    session_id: UUID,
    run_id: UUID,
    *,
    user_id: str,
    content: str,
    skill_name: str | None,
    suggested_scope: MemoryScope | None = None,
) -> Memory:
    """Save one procedure per turn, for its own thread until someone shares it."""
    # Recheck the source after the model call. The project and membership locks come first and
    # hold off a transfer. An archived project may still save.
    await db.execute(
        select(Project.id)
        .join(ProjectMember, ProjectMember.project_id == Project.id)
        .join(Session, Session.project_id == Project.id)
        .where(Session.id == session_id, ProjectMember.user_id == user_id)
        .with_for_update(of=(Project, ProjectMember), read=True)
    )
    # The session lock serializes concurrent saves.
    project_id = await db.scalar(
        select(Session.project_id)
        .join(ProjectMember, ProjectMember.project_id == Session.project_id)
        .join(Run, Run.session_id == Session.id)
        .where(
            Session.id == session_id,
            ProjectMember.user_id == user_id,
            Session.deleting.is_(False),
            Run.id == run_id,
            Run.status == "completed",
        )
        .with_for_update(of=Session, **SESSION_WRITE_LOCK)
    )
    if project_id is None:
        raise SessionNotFoundError(session_id)
    existing = await db.scalar(select(Memory).where(Memory.origin_run_id == run_id))
    if existing is not None:
        return existing
    memory = Memory(
        kind="procedure",
        scope="session",
        session_id=session_id,
        origin_session_id=session_id,
        origin_project_id=project_id,
        origin_run_id=run_id,
        content=content,
        skill_name=skill_name,
        suggested_scope=suggested_scope,
    )
    db.add(memory)
    await db.flush()
    return memory
