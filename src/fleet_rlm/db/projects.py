"""Project locks, the versions of a project's files, and queries pinned to a revision."""

import hashlib
import json
import re
from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, Field, model_validator
from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from fleet_rlm.db.core import lock_session
from fleet_rlm.db.knowledge import lock_skill_name
from fleet_rlm.db.models import (
    INLINE_DOCUMENT_PREFIX,
    File,
    Project,
    ProjectFile,
    Run,
    Session,
    SessionNotFoundError,
    Skill,
    StoredObject,
)

MAX_EDIT_BYTES = 20 * 1024 * 1024


class ProjectError(Exception):
    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


async def lock_active_project(
    db: AsyncSession, project_id: UUID, *, exclusive: bool = False
) -> Project:
    project = await db.get(Project, project_id, with_for_update={"read": not exclusive})
    if project is None:
        raise ProjectError("Project not found", 404)
    if project.archived_at:
        raise ProjectError("Project is archived")
    return project


async def lock_member(db: AsyncSession, session_id: UUID) -> Session:
    project_id = await db.scalar(select(Session.project_id).where(Session.id == session_id))
    if project_id is None:
        raise SessionNotFoundError(session_id)
    await lock_active_project(db, project_id)
    session = await lock_session(db, session_id)
    if session.project_id != project_id:
        raise ProjectError("Session membership changed")
    return session


async def edit_project(
    db: AsyncSession, project_id: UUID, expected: int, name: str | None, archive: bool
) -> Project:
    async with db.begin():
        project = await lock_active_project(db, project_id, exclusive=True)
        if project.revision != expected:
            raise ProjectError("Project revision changed")
        if archive:
            if await db.scalar(
                select(Run.id)
                .join(Session)
                .where(Session.project_id == project_id, Run.status == "running")
                .limit(1)
            ):
                raise ProjectError("Project still has active work")
            project.archived_at = await db.scalar(select(func.now()))
        if name is not None:
            project.name = name
        project.revision += 1
    return project


SkillName = Annotated[str, Field(min_length=1, max_length=64)]


class Policy(BaseModel, extra="forbid"):
    """Reviewed project guidance. None inherits all available skills; [] disables them."""

    instructions: str = ""
    skill_allowlist: list[SkillName] | None = Field(default=None, max_length=64)
    default_pins: list[SkillName] = Field(default_factory=list, max_length=8)

    @model_validator(mode="after")
    def _bounded(self) -> Policy:
        if len(self.instructions.encode()) > 2048:
            raise ValueError("Project instructions exceed 2 KiB")
        allowed = self.skill_allowlist
        if allowed is not None and set(self.default_pins) - set(allowed):
            raise ValueError("Default Skills must be allowed in the project")
        return self


def policy_snapshot(project: Project) -> dict:
    """The policy a turn is admitted with, frozen beside its project revision."""
    return {
        "version": project.policy_version,
        "instructions": project.instructions,
        "skill_allowlist": project.skill_allowlist,
        "default_pins": project.default_pins,
    }


async def _verify_installed_skills(
    db: AsyncSession, project_id: UUID, names: Collection[str]
) -> None:
    ordered = sorted(set(names))
    for name in ordered:
        await lock_skill_name(db, name)
    present = set(
        await db.scalars(
            select(Skill.name).where(
                Skill.name.in_(ordered),
                Skill.project_id.is_(None) | (Skill.project_id == project_id),
            )
        )
    )
    if missing := sorted(set(ordered) - present):
        raise ProjectError(f"Unknown Skill: {', '.join(missing)}", 422)


async def edit_policy(
    db: AsyncSession,
    project_id: UUID,
    expected: int,
    policy: Policy,
    *,
    installed_skills: Collection[str] = (),
) -> Project:
    async with db.begin():
        project = await lock_active_project(db, project_id, exclusive=True)
        if project.policy_version != expected:
            raise ProjectError("Project instructions changed")
        if installed_skills:
            await _verify_installed_skills(db, project_id, installed_skills)
        project.instructions = policy.instructions
        project.skill_allowlist = policy.skill_allowlist
        project.default_pins = policy.default_pins
        project.policy_version += 1
    return project


Digest = Annotated[str, Field(pattern="^[0-9a-f]{64}$")]


class Source(BaseModel, extra="forbid"):
    session_id: UUID
    sha256: Digest


class FileSource(Source):
    kind: Literal["file"]
    file_id: UUID


class AnswerSource(Source):
    kind: Literal["answer"]
    run_id: UUID


class Save(BaseModel, extra="forbid"):
    path: str
    expected_file_id: UUID | None
    source: FileSource | AnswerSource = Field(discriminator="kind")


async def reviewed_answer(db: AsyncSession, source: AnswerSource) -> bytes:
    """Read the answer that the reader reviewed. A finished turn never changes."""
    run = await db.get(Run, source.run_id)
    if run is None or run.session_id != source.session_id:
        raise ProjectError("Answer not found", 404)
    if run.status != "completed" or not run.answer:
        raise ProjectError("A completed answer is required")
    content = run.answer.encode()
    if hashlib.sha256(content).hexdigest() != source.sha256:
        raise ProjectError("Reviewed answer changed")
    return content


async def _reviewed_file(db: AsyncSession, source: FileSource) -> File:
    file = await db.scalar(
        select(File).where(File.id == source.file_id, File.session_id == source.session_id)
    )
    if file is None:
        raise ProjectError("File not found", 404)
    if file.path.startswith(INLINE_DOCUMENT_PREFIX):
        raise ProjectError("Inline messages cannot be published", 422)
    if file.sha256 != source.sha256:
        raise ProjectError("Source file changed")
    return file


async def _head(db: AsyncSession, project_id: UUID, path: str) -> ProjectFile | None:
    return await db.scalar(
        select(ProjectFile)
        .where(ProjectFile.project_id == project_id, ProjectFile.path == path)
        .order_by(ProjectFile.revision.desc())
        .limit(1)
    )


def _origin(file: ProjectFile) -> tuple:
    return (
        file.sha256,
        file.source_kind,
        file.source_session_id,
        file.source_file_id,
        file.source_run_id,
    )


async def _lineage(db: AsyncSession, file: ProjectFile) -> list[str] | None:
    """Record opened versions conservatively. None means the inputs are unknown."""
    if file.source_kind == "edit":
        return [] if file.path.startswith("sources/") else None
    if file.source_run_id is None:
        return [] if file.source_kind == "input" else None  # A person's upload is a source.
    inputs = await db.scalar(select(Run.project_inputs).where(Run.id == file.source_run_id))
    if not inputs or any("id" not in item for item in inputs):
        return None  # A thread's own file is no version, so the versions are not the whole list.
    return sorted({str(item["id"]) for item in inputs})


async def _add_version(
    db: AsyncSession, project: Project, file: ProjectFile, expected: UUID | None
) -> ProjectFile:
    """Add a version to its path. The caller holds the project's exclusive lock.

    A repeated save returns the version that the first one added, so a client that lost
    the reply can send the same request again.
    """
    head = await _head(db, project.id, file.path)
    if head is not None and _origin(head) == _origin(file):
        return head
    if (head.id if head is not None else None) != expected:
        # 412 alone means the head moved. The client reviews it before a new attempt.
        raise ProjectError(
            "Target changed. Review the current version or choose another path.", 412
        )
    file.dependency_ids = await _lineage(db, file)
    project.revision += 1
    file.project_id, file.revision = project.id, project.revision
    db.add(file)
    await db.flush()
    return file


def _from_thread(file: File, path: str) -> ProjectFile:
    return ProjectFile(
        path=path,
        object=file.object,
        source_kind=file.kind,
        source_session_id=file.session_id,
        source_file_id=file.id,
        source_run_id=file.origin_run_id,
    )


async def save_file(
    db: AsyncSession, project_id: UUID, save: Save, answer: StoredObject | None = None
) -> ProjectFile:
    """Share a thread's file, or its stored answer, as a new version of a project path."""
    project = await lock_active_project(db, project_id, exclusive=True)
    source = save.source
    if (await lock_session(db, source.session_id)).project_id != project_id:
        raise ProjectError("Source not found", 404)
    if isinstance(source, FileSource):
        file = _from_thread(await _reviewed_file(db, source), save.path)
    else:
        file = ProjectFile(
            path=save.path,
            object=answer,
            source_kind="answer",
            source_session_id=source.session_id,
            source_run_id=source.run_id,
        )
    return await _add_version(db, project, file, save.expected_file_id)


async def save_edit(
    db: AsyncSession, project_id: UUID, file_id: UUID, content: StoredObject
) -> ProjectFile:
    """Replace the version that the editor opened."""
    project = await lock_active_project(db, project_id, exclusive=True)
    base = await get_file(db, project_id, file_id)
    file = ProjectFile(path=base.path, object=content, source_kind="edit", source_file_id=base.id)
    return await _add_version(db, project, file, base.id)


async def share_results(
    db: AsyncSession, project: Project, files: list[File], paths: dict[str, str]
) -> None:
    """Share a turn's files at these project paths, keyed by their path in the thread.

    A path that holds another thread's work or a person's edit keeps it. The new file then
    stays in the thread, where it can be reviewed and saved.
    """
    for file in files:
        if file.path in paths:
            head = await _head(db, project.id, paths[file.path])
            if head is None or head.source_session_id == file.session_id:
                shared = _from_thread(file, paths[file.path])
                await _add_version(db, project, shared, head.id if head is not None else None)


async def get_file(db: AsyncSession, project_id: UUID, file_id: UUID) -> ProjectFile:
    file = await db.get(ProjectFile, file_id)
    if file is None or file.project_id != project_id:
        raise ProjectError("File not found", 404)
    return file


async def catalog(
    db: AsyncSession,
    project_id: UUID,
    revision: int | None,
    path: str | None,
    offset: int,
    limit: int,
) -> tuple[int, list[ProjectFile]]:
    project = await db.get(Project, project_id)
    if project is None:
        raise ProjectError("Project not found", 404)
    pin = project.revision if revision is None else revision
    if pin > project.revision:
        raise ProjectError("Revision is unavailable")
    query = select(ProjectFile).where(
        ProjectFile.project_id == project_id, ProjectFile.revision <= pin
    )
    if path is None:
        query = query.ext(distinct_on(ProjectFile.path)).order_by(ProjectFile.path)
    else:
        query = query.where(ProjectFile.path == path)
    rows = await db.scalars(query.order_by(ProjectFile.revision.desc()).offset(offset).limit(limit))
    return pin, list(rows)


Freshness = Literal["source", "current", "stale", "unknown"]


async def freshness(
    db: AsyncSession, project_id: UUID, pin: int, rows: list[ProjectFile]
) -> dict[UUID, Freshness]:
    """Compare each recorded dependency, transitively, with its path's head at the pin."""
    verdicts = await _file_verdicts(db, project_id, pin, rows)
    return {row.id: verdicts.judge(row.id) for row in rows}


async def _file_verdicts(
    db: AsyncSession, project_id: UUID, pin: int, rows: list[ProjectFile]
) -> _Verdicts:
    known = await _ancestors(db, project_id, rows)
    heads = dict(
        (
            await db.execute(
                select(ProjectFile.path, func.max(ProjectFile.revision))
                .where(
                    ProjectFile.project_id == project_id,
                    ProjectFile.revision <= pin,
                    ProjectFile.path.in_({row.path for row in known.values()}),
                )
                .group_by(ProjectFile.path)
            )
        ).all()
    )
    return _Verdicts(known, heads)


async def _ancestors(
    db: AsyncSession, project_id: UUID, rows: list[ProjectFile]
) -> dict[UUID, ProjectFile]:
    known: dict[UUID, ProjectFile] = {row.id: row for row in rows}
    for _ in range(8):  # Lineage is shallow. Unresolved deeper links stay unknown.
        pending = {
            UUID(i) for row in known.values() for i in row.dependency_ids or ()
        } - known.keys()
        if not pending:
            break
        loaded = await db.scalars(
            select(ProjectFile).where(
                ProjectFile.project_id == project_id,
                ProjectFile.id.in_(pending),
            )
        )
        known.update((row.id, row) for row in loaded)
    return known


@dataclass
class _Verdicts:
    known: dict[UUID, ProjectFile]
    heads: dict[str, int]
    seen: dict[UUID, Freshness] = field(default_factory=dict)

    def judge(self, file_id: UUID, trail: frozenset[UUID] = frozenset()) -> Freshness:
        if file_id in self.seen:
            return self.seen[file_id]
        row = self.known.get(file_id)
        if row is None or file_id in trail:
            return "unknown"
        if row.source_kind in ("input", "edit") and row.dependency_ids == []:
            verdict: Freshness = "source"
        elif not row.dependency_ids:
            verdict = "unknown"
        else:
            verdict = self._through(row, trail | {file_id})
        self.seen[file_id] = verdict
        return verdict

    def _through(self, row: ProjectFile, trail: frozenset[UUID]) -> Freshness:
        verdict: Freshness = "current"
        for dependency in map(UUID, row.dependency_ids or ()):
            parent = self.known.get(dependency)
            if parent is None:
                verdict = "unknown"
            elif (
                self.heads.get(parent.path, 0) > parent.revision
                or (upstream := self.judge(dependency, trail)) == "stale"
            ):
                return "stale"
            elif upstream == "unknown":
                verdict = "unknown"
        return verdict


async def require_versions(db: AsyncSession, project_id: UUID, ids: list[UUID]) -> None:
    """Reject selected ids outside the session's project before admitting a turn."""
    found = set(
        await db.scalars(
            select(ProjectFile.id).where(
                ProjectFile.project_id == project_id, ProjectFile.id.in_(ids)
            )
        )
    )
    if found != set(ids):
        raise ProjectError("Project file not found", 404)


async def require_threads(
    db: AsyncSession, project_id: UUID, session_id: UUID, ids: list[UUID]
) -> None:
    """Reject chosen ids that are not other live threads of the session's project."""
    found = set(
        await db.scalars(
            select(Session.id).where(
                Session.project_id == project_id,
                Session.id != session_id,
                Session.deleting.is_(False),
                Session.id.in_(ids),
            )
        )
    )
    if found != set(ids):
        raise ProjectError("Project thread not found", 404)


async def chosen_threads(
    db: AsyncSession, project_id: UUID, session_id: UUID, ids: tuple[UUID, ...], limit: int
) -> list[dict]:
    """Each chosen thread's title and latest finished exchanges, in the order chosen."""
    titles = dict(
        (
            await db.execute(
                select(Session.id, Session.title).where(
                    Session.project_id == project_id,
                    Session.id != session_id,
                    Session.deleting.is_(False),
                    Session.id.in_(ids),
                )
            )
        ).all()
    )
    threads = []
    for thread_id in (item for item in ids if item in titles):
        rows = await db.execute(
            select(Run.id, func.left(Run.prompt, 200))
            .where(
                Run.session_id == thread_id,
                Run.status == "completed",
                Run.answer.is_not(None),
            )
            .order_by(Run.id.desc())
            .limit(limit)
        )
        exchanges = [{"exchange_id": str(run_id), "asked": asked} for run_id, asked in rows]
        threads.append({"title": titles[thread_id][:256], "exchanges": exchanges})
    return threads


async def pinned_versions(
    db: AsyncSession, project_id: UUID, pin: int, ids: tuple[UUID, ...]
) -> dict[UUID, tuple[ProjectFile, bool, Freshness]]:
    rows = list(
        await db.scalars(
            select(ProjectFile).where(
                ProjectFile.id.in_(ids),
                ProjectFile.project_id == project_id,
                ProjectFile.revision <= pin,
            )
        )
    )
    if len(rows) != len(set(ids)):
        raise ProjectError("Project file not found", 404)
    verdicts = await _file_verdicts(db, project_id, pin, rows)
    return {
        row.id: (row, verdicts.heads[row.path] == row.revision, verdicts.judge(row.id))
        for row in rows
    }


def _pinned_heads(project_id: UUID, pin: int):
    heads = (
        select(ProjectFile)
        .where(ProjectFile.project_id == project_id, ProjectFile.revision <= pin)
        .ext(distinct_on(ProjectFile.path))
        .order_by(ProjectFile.path, ProjectFile.revision.desc())
        .subquery()
    )
    return aliased(ProjectFile, heads)


async def recent_sources(db: AsyncSession, project_id: UUID, pin: int) -> list[dict]:
    """Apply the source verdict after resolving each path at the turn's revision."""
    head = _pinned_heads(project_id, pin)
    rows = await db.execute(
        select(head.id, head.path, head.revision)
        .where(head.source_kind.in_(("input", "edit")), head.dependency_ids == [])
        .order_by(head.revision.desc())
        .limit(5)
    )
    return [
        {
            "project_path": path,
            "file_id": str(file_id),
            "revision": revision,
            "freshness": "source",
        }
        for file_id, path, revision in rows
    ]


async def pinned_heads(
    db: AsyncSession, project_id: UUID, pin: int, query: str, after: str, limit: int
) -> tuple[list[ProjectFile], dict[UUID, Freshness]]:
    """Page the heads at a pin by path, optionally filtered by a case-insensitive substring."""
    head = _pinned_heads(project_id, pin)
    page = select(head).where(head.path > after)
    for term in query.split():
        escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        page = page.where(head.path.ilike(f"%{escaped}%", escape="\\"))
    rows = list(await db.scalars(page.order_by(head.path).limit(limit)))
    return rows, await freshness(db, project_id, pin, rows)


# A minus sign, a quoted phrase or a word, as websearch_to_tsquery reads them. Minus signs
# are matched one at a time, because a run of them before a term backtracks quadratically.
_SEARCH_PART = re.compile(r'-|"[^"]*"?|[^\s"-][^\s"]*')


def _search_terms(query: str) -> list[dict]:
    """Split a search into its words and phrases, each in one of its OR alternatives."""
    terms: list[dict] = []
    alternative = minuses = 0
    for part in _SEARCH_PART.findall(query):
        if part == "-":
            minuses += 1
            continue
        follows_term = terms and terms[-1]["alternative"] == alternative
        if part.lower() == "or" and not minuses and follows_term:
            alternative += 1
        else:
            excluded = minuses % 2 == 1
            terms.append({"alternative": alternative, "excluded": excluded, "term": part})
        minuses = 0
    return terms


async def search_context(
    db: AsyncSession,
    project_id: UUID,
    pin: int,
    session_id: UUID | None,
    query: str,
    offset: int = 0,
) -> list[dict]:
    """Search only visible heads, shared knowledge and completed sibling exchanges."""
    query = query.strip()[:200]
    statement = text("""
        WITH heads AS (
            SELECT DISTINCT ON (path) id,path,search_text
            FROM project_files f JOIN objects o ON o.key=f.object_key
            WHERE project_id=:project AND revision<=:pin
            ORDER BY path,revision DESC
        ), items(kind,id,title,body,thread) AS (
            SELECT 'file',id,path,translate(path,'/._-','    ')||' '||coalesce(search_text,''),
                NULL::uuid FROM heads
            UNION ALL
            SELECT 'exchange',r.id,s.title,r.prompt||chr(10)||r.answer,s.id
            FROM runs r JOIN sessions s ON r.session_id=s.id
            WHERE s.project_id=:project AND NOT s.deleting AND s.id IS DISTINCT FROM :session
            AND r.status='completed' AND r.answer IS NOT NULL
            UNION ALL
            SELECT 'memory',id,kind,content,NULL FROM memories
            WHERE project_id=:project AND approved
        ), chunks AS (
            -- One text search vector holds at most 1 MiB, less than a turn can store.
            -- Chunks overlap so that a phrase on a boundary still matches.
            SELECT kind,id,title,thread,part,substr(body,part,65536) AS body
            FROM items CROSS JOIN LATERAL generate_series(1,length(body),64512) AS part
        ), asked AS (
            SELECT alternative,excluded,term,websearch_to_tsquery('simple',term) AS wanted
            FROM jsonb_to_recordset(CAST(:terms AS jsonb))
                AS asked(alternative int, excluded bool, term text)
        ), matches AS (
            SELECT *,to_tsvector('simple',title||' '||body) AS doc,
            websearch_to_tsquery('simple',:query) AS terms FROM chunks
        ), seen AS (
            -- A word or phrase is looked for within a chunk. AND, OR and NOT then apply
            -- to the whole item, so positions of different chunks are never compared.
            SELECT kind,id,alternative,excluded,bool_or(doc @@ wanted) AS found
            FROM matches CROSS JOIN asked WHERE numnode(wanted)>0
            GROUP BY kind,id,alternative,excluded,term
        ), matching AS (
            SELECT kind,id FROM seen GROUP BY kind,id,alternative
            HAVING bool_and(found<>excluded)
        ), best AS (
            SELECT DISTINCT ON (kind,id) * FROM matches
            WHERE :query='' OR (kind,id) IN (SELECT kind,id FROM matching)
            ORDER BY kind,id,ts_rank(doc,terms) DESC,
                (SELECT count(*) FROM asked WHERE NOT excluded AND doc @@ wanted) DESC,part
        )
        SELECT kind,id,title,thread,ts_headline('simple',body,terms,
            'MaxWords=35,MinWords=8,StartSel="",StopSel=""') AS snippet
        FROM best
        ORDER BY ts_rank(doc,terms) DESC,id DESC LIMIT 20 OFFSET :offset
    """)
    rows = await db.execute(
        statement,
        {
            "project": project_id,
            "pin": pin,
            "session": session_id,
            "query": query,
            "terms": json.dumps(_search_terms(query)),
            "offset": max(0, offset),
        },
    )
    return [
        {
            "kind": r.kind,
            "id": str(r.id),
            "title": r.title[:256],
            "snippet": r.snippet[:480],
            "link": f"#/sessions/{r.thread}?run={r.id}" if r.thread else None,
        }
        for r in rows
    ]


async def exchange_excerpt(
    db: AsyncSession, project_id: UUID, session_id: UUID, run_id: UUID, offset: int
) -> dict:
    body = Run.prompt + "\n" + Run.answer
    row = (
        await db.execute(
            select(Session.id, func.substr(body, max(0, offset) + 1, 4001))
            .join(Run, Run.session_id == Session.id)
            .where(
                Session.project_id == project_id,
                Session.id != session_id,
                Session.deleting.is_(False),
                Run.id == run_id,
                Run.status == "completed",
                Run.answer.is_not(None),
            )
        )
    ).one_or_none()
    if row is None:
        raise ValueError("Exchange unavailable")
    return {
        "link": f"#/sessions/{row[0]}?run={run_id}",
        "excerpt": row[1][:4000],
        "exchange_id": str(run_id),
        "thread_id": str(row[0]),
        "next_offset": offset + 4000 if len(row[1]) > 4000 else None,
    }


async def visible_exchanges(
    db: AsyncSession, project_id: UUID, session_id: UUID, ids: list[UUID]
) -> bool:
    count = await db.scalar(
        select(func.count())
        .select_from(Run)
        .join(Session)
        .where(
            Session.project_id == project_id,
            Session.id != session_id,
            Session.deleting.is_(False),
            Run.id.in_(ids),
            Run.status == "completed",
            Run.answer.is_not(None),
        )
    )
    return count == len(ids)
