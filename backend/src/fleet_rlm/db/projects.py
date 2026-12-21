"""Project locks, immutable publication receipts and revision-pinned queries."""

import hashlib
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Annotated, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, Field, model_validator
from sqlalchemy import case, delete, func, literal_column, select, text, update
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from .core import _lock_session
from .models import (
    _UPLOAD_LEASE,
    INLINE_DOCUMENT_PREFIX,
    Deliverable,
    File,
    Project,
    ProjectFile,
    Run,
    Session,
    SessionFactory,
    SessionNotFoundError,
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
    if project_id is not None:
        await lock_active_project(db, project_id)
    session = await _lock_session(db, session_id)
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
            running = (
                select(Run.id)
                .join(Session)
                .where(
                    Session.project_id == project_id, Run.kind == "root", Run.status == "running"
                )
            )
            uploading = select(Session.id).where(
                Session.project_id == project_id,
                Session.upload_started_at > func.now() - _UPLOAD_LEASE,
            )
            pending = select(ProjectFile.id).where(
                ProjectFile.project_id == project_id,
                ProjectFile.state == "staging",
                ProjectFile.retry_at > func.clock_timestamp(),
            )
            if await db.scalar(select(running.exists() | pending.exists() | uploading.exists())):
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
    def _bounded(self) -> "Policy":
        if len(self.instructions.encode()) > 2048:
            raise ValueError("Project instructions exceed 2 KiB")
        allowed = self.skill_allowlist
        if allowed is not None and set(self.default_pins) - set(allowed):
            raise ValueError("Default Skills must be allowed in the project")
        return self


def policy_snapshot(project: Project) -> dict:
    """The policy a root run is admitted with, frozen beside its project revision."""
    return {
        "version": project.policy_version,
        "instructions": project.instructions,
        "skill_allowlist": project.skill_allowlist,
        "default_pins": project.default_pins,
    }


async def edit_policy(db: AsyncSession, project_id: UUID, expected: int, policy: Policy) -> Project:
    async with db.begin():
        project = await lock_active_project(db, project_id, exclusive=True)
        if project.policy_version != expected:
            raise ProjectError("Project instructions changed")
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
    version: Digest


class AnswerSource(Source):
    kind: Literal["answer"]
    run_id: UUID


class Save(BaseModel, extra="forbid"):
    request_id: UUID
    path: str
    expected_file_id: UUID | None
    source: FileSource | AnswerSource = Field(discriminator="kind")


@dataclass(frozen=True)
class _Answer:
    """Reviewed answer bytes and the project versions its run opened."""

    content: bytes
    run_id: UUID
    inputs: list[dict] | None


async def _deliverable_item(
    db: AsyncSession, session_id: UUID, deliverable: UUID
) -> Deliverable | None:
    query = (
        select(Deliverable)
        .join(Run)
        .where(
            Deliverable.id == deliverable,
            Run.session_id == session_id,
            Run.status == "completed",
            Run.kind == "root",
        )
        .with_for_update(of=Deliverable)
    )
    return (await db.scalars(query)).one_or_none()


def _deliverable_file(
    session_id: UUID, item: Deliverable, source: FileSource | AnswerSource
) -> File:
    file = File(
        id=item.file_id,
        session_id=session_id,
        path=item.path,
        kind="artifact",
        origin_run_id=item.run_id,
        object_key=item.object_key,
        size_bytes=item.size_bytes,
        sha256=item.sha256,
    )
    if (
        not isinstance(source, FileSource)
        or source.file_id != file.id
        or source.version != file.version
        or source.sha256 != file.sha256
    ):
        raise ProjectError("Source file changed")
    return file


async def _source(
    db: AsyncSession,
    project_id: UUID,
    source: FileSource | AnswerSource,
) -> File | _Answer:
    member = await _lock_session(db, source.session_id)
    if member.project_id != project_id:
        raise ProjectError("Source not found", 404)
    if isinstance(source, FileSource):
        file = await db.scalar(
            select(File)
            .where(File.id == source.file_id, File.session_id == member.id)
            .with_for_update()
        )
        if file is None:
            raise ProjectError("File not found", 404)
        if file.path.startswith(INLINE_DOCUMENT_PREFIX):
            raise ProjectError("Inline messages cannot be published", 422)
        if file.version != source.version or file.sha256 != source.sha256:
            raise ProjectError("Source file changed")
        return file
    run = await db.scalar(
        select(Run)
        .where(Run.id == source.run_id, Run.session_id == member.id, Run.kind == "root")
        .with_for_update()
    )
    if run is None:
        raise ProjectError("Answer not found", 404)
    if run.status != "completed" or not run.answer:
        raise ProjectError("A completed answer is required")
    content = run.answer.encode()
    if hashlib.sha256(content).hexdigest() != source.sha256:
        raise ProjectError("Reviewed answer changed")
    return _Answer(content, run.id, run.project_inputs)


async def _lineage(db: AsyncSession, source: File | _Answer) -> list[str] | None:
    """Record opened versions conservatively. None means the inputs are unknown."""
    if isinstance(source, File):
        if source.kind == "input" and source.origin_run_id is None:
            return []  # A person's upload is a primary source.
        inputs = (
            await db.scalar(select(Run.project_inputs).where(Run.id == source.origin_run_id))
            if source.origin_run_id is not None
            else None
        )
    else:
        inputs = source.inputs
    return sorted({str(item["id"]) for item in inputs}) if inputs else None


async def _check_head_path(
    db: AsyncSession, project_id: UUID, path: str, expected_file_id: UUID | None
) -> None:
    head = await db.scalar(
        select(ProjectFile.id)
        .where(
            ProjectFile.project_id == project_id,
            ProjectFile.path == path,
            ProjectFile.state == "committed",
        )
        .order_by(ProjectFile.revision.desc())
        .limit(1)
    )
    if head != expected_file_id:
        # 412 alone means the head moved. The client reviews it before a new attempt.
        raise ProjectError(
            "Target changed. Review the current version or choose another path.", 412
        )


async def _check_head(db: AsyncSession, project_id: UUID, save: Save) -> None:
    await _check_head_path(db, project_id, save.path, save.expected_file_id)


async def _existing_receipt(
    db: AsyncSession, project_id: UUID, request_id: UUID, digest: str
) -> ProjectFile | None:
    receipt = await db.scalar(
        select(ProjectFile).where(
            ProjectFile.project_id == project_id, ProjectFile.request_id == request_id
        )
    )
    if receipt is None:
        return None
    if receipt.request_digest != digest:
        raise ProjectError("Request ID already used for a different save")
    if receipt.state == "staging" and await db.scalar(
        select(func.clock_timestamp() >= receipt.retry_at)
    ):
        # The writer's lease ended. Its commit now fails, so report the outcome.
        receipt.state = "abandoned"
    if receipt.state == "abandoned":
        # 410 tells the client this receipt can never commit, so a new one is safe.
        raise ProjectError("Save abandoned. Retry with a new request ID.", 410)
    return receipt


async def _reserve_deliverable(
    db: AsyncSession, project: Project, project_id: UUID, save: Save, deliverable: UUID
) -> tuple[ProjectFile | None, File | None]:
    member = await _lock_session(db, save.source.session_id)
    if member.project_id != project_id:
        raise ProjectError("Source not found", 404)
    item = await _deliverable_item(db, member.id, deliverable)
    if item is None:
        raise ProjectError("Thread result not found", 404)
    if item.published_id is not None and (saved := await db.get(ProjectFile, item.published_id)):
        return saved, None
    source = _deliverable_file(member.id, item, save.source)
    active = await db.scalar(
        select(ProjectFile)
        .where(
            ProjectFile.project_id == project_id,
            ProjectFile.state == "staging",
            ProjectFile.retry_at > func.clock_timestamp(),
            ProjectFile.path == save.path,
            ProjectFile.source_session_id == member.id,
            ProjectFile.source_run_id == item.run_id,
            ProjectFile.source_file_id == item.file_id,
            ProjectFile.source_version == source.version,
            ProjectFile.sha256 == item.sha256,
        )
        .order_by(ProjectFile.created_at.desc())
        .limit(1)
    )
    if active is not None:
        return active, None
    if project.archived_at:
        raise ProjectError("Project is archived")
    return None, source


async def reserve(
    factory: SessionFactory, project_id: UUID, save: Save, *, deliverable: UUID | None = None
) -> tuple[ProjectFile, str | bytes | None]:
    digest = hashlib.sha256(save.model_dump_json().encode()).hexdigest()
    async with factory.begin() as db:
        project = await db.get(Project, project_id, with_for_update=True)
        if project is None:
            raise ProjectError("Project not found", 404)
        if existing := await _existing_receipt(db, project_id, save.request_id, digest):
            return existing, None
        if deliverable is not None:
            reused, deliverable_source = await _reserve_deliverable(
                db, project, project_id, save, deliverable
            )
            if reused is not None:
                return reused, None
            assert deliverable_source is not None
            source: File | _Answer = deliverable_source
        else:
            if project.archived_at:
                raise ProjectError("Project is archived")
            source = await _source(db, project_id, save.source)
        await _check_head(db, project_id, save)
        size = source.size_bytes if isinstance(source, File) else len(source.content)
        if size > 256 * 1024**2:
            raise ProjectError("Project file exceeds 256 MiB", 413)
        file_id = uuid4()
        dependencies = await _lineage(db, source)
        receipt = ProjectFile(
            id=file_id,
            project_id=project_id,
            path=save.path,
            request_id=save.request_id,
            request_digest=digest,
            expected_file_id=save.expected_file_id,
            object_key=f"projects/{project_id}/objects/{file_id}",
            sha256=save.source.sha256,
            size_bytes=size,
            source_session_id=save.source.session_id,
            source_file_id=source.id if isinstance(source, File) else None,
            source_version=source.version if isinstance(source, File) else None,
            source_kind=source.kind if isinstance(source, File) else "answer",
            source_run_id=source.origin_run_id if isinstance(source, File) else source.run_id,
            dependency_ids=dependencies,
            state="staging",
            retry_at=func.clock_timestamp() + timedelta(minutes=5),
        )
        db.add(receipt)
        return receipt, source.object_key if isinstance(source, File) else source.content


async def _publish_deliverable(
    db: AsyncSession, project_id: UUID, save: Save, row: ProjectFile, deliverable: UUID
) -> tuple[ProjectFile | None, File | None]:
    try:
        member = await _lock_session(db, save.source.session_id)
        if member.project_id != project_id:
            raise ProjectError("Source not found", 404)
        item = await _deliverable_item(db, member.id, deliverable)
    except (SessionNotFoundError, ProjectError) as error:
        raise ProjectError("Source changed during save") from error
    if item is None:
        raise ProjectError("Source changed during save")
    if item.published_id is not None and (saved := await db.get(ProjectFile, item.published_id)):
        receipt = await db.get(ProjectFile, row.id, with_for_update=True)
        if receipt is not None and receipt.state == "staging":
            receipt.state = "abandoned"
            receipt.retry_at = func.now()
        return saved, None
    try:
        return None, _deliverable_file(member.id, item, save.source)
    except ProjectError as error:
        raise ProjectError("Source changed during save") from error


async def publish(
    factory: SessionFactory, row: ProjectFile, save: Save, *, deliverable: UUID | None = None
) -> ProjectFile:
    async with factory.begin() as db:
        project = await lock_active_project(db, row.project_id, exclusive=True)
        if deliverable is not None:
            saved, deliverable_source = await _publish_deliverable(
                db, project.id, save, row, deliverable
            )
            if saved is not None:
                return saved
            assert deliverable_source is not None
            source: File | _Answer = deliverable_source
        else:
            try:
                source = await _source(db, project.id, save.source)
            except (SessionNotFoundError, ProjectError) as error:
                raise ProjectError("Source changed during save") from error
        receipt = await db.get(ProjectFile, row.id, with_for_update=True)
        await _check_head(db, project.id, save)
        if (
            receipt is None
            or receipt.state != "staging"
            or await db.scalar(select(func.clock_timestamp() >= receipt.retry_at))
        ):
            raise ProjectError("Save expired. Retry with a new request ID.", 410)
        project.revision += 1
        receipt.revision = project.revision
        receipt.search_text = row.search_text if "search_text" in vars(row) else None
        receipt.state = "committed"
        if deliverable is not None:
            await db.execute(
                update(Deliverable).where(Deliverable.id == deliverable).values(published_id=row.id)
            )
            # A newer head makes older retries for this thread path impossible.
            assert isinstance(source, File) and source.origin_run_id is not None
            older = select(Run.id).where(
                Run.session_id == source.session_id, Run.id < source.origin_run_id
            )
            await db.execute(
                delete(Deliverable).where(
                    Deliverable.run_id.in_(older),
                    Deliverable.path == source.path,
                    Deliverable.published_id.is_(None),
                )
            )
    return receipt


async def reserve_edit(
    factory: SessionFactory,
    project_id: UUID,
    *,
    file_id: UUID,
    request_id: UUID,
    sha256: str,
    size_bytes: int,
) -> tuple[ProjectFile, bool]:
    digest = hashlib.sha256(f"edit:{file_id}:{sha256}:{size_bytes}".encode()).hexdigest()
    async with factory.begin() as db:
        project = await db.get(Project, project_id, with_for_update=True)
        if project is None:
            raise ProjectError("Project not found", 404)
        if existing := await _existing_receipt(db, project_id, request_id, digest):
            return existing, False
        if project.archived_at:
            raise ProjectError("Project is archived")
        if size_bytes > MAX_EDIT_BYTES:
            raise ProjectError("File exceeds 20 MiB", 413)
        base = await db.scalar(
            select(ProjectFile).where(
                ProjectFile.id == file_id,
                ProjectFile.project_id == project_id,
                ProjectFile.state == "committed",
            )
        )
        if base is None:
            raise ProjectError("File not found", 404)
        await _check_head_path(db, project_id, base.path, file_id)
        new_id = uuid4()
        receipt = ProjectFile(
            id=new_id,
            project_id=project_id,
            path=base.path,
            request_id=request_id,
            request_digest=digest,
            expected_file_id=file_id,
            object_key=f"projects/{project_id}/objects/{new_id}",
            sha256=sha256,
            size_bytes=size_bytes,
            source_session_id=None,
            source_file_id=file_id,
            source_version=base.sha256,
            source_kind="edit",
            source_run_id=None,
            dependency_ids=[] if base.path.startswith("sources/") else None,
            state="staging",
            retry_at=func.clock_timestamp() + timedelta(minutes=5),
        )
        db.add(receipt)
        return receipt, True


async def publish_edit(factory: SessionFactory, row: ProjectFile) -> ProjectFile:
    async with factory.begin() as db:
        project = await lock_active_project(db, row.project_id, exclusive=True)
        receipt = await db.get(ProjectFile, row.id, with_for_update=True)
        await _check_head_path(db, project.id, row.path, row.expected_file_id)
        if (
            receipt is None
            or receipt.state != "staging"
            or await db.scalar(select(func.clock_timestamp() >= receipt.retry_at))
        ):
            raise ProjectError("Save expired. Retry with a new request ID.", 410)
        project.revision += 1
        receipt.revision = project.revision
        receipt.search_text = row.search_text if "search_text" in vars(row) else None
        receipt.state = "committed"
    return receipt


async def abandon(factory: SessionFactory, file_id: UUID) -> None:
    async with factory.begin() as db:
        await db.execute(
            update(ProjectFile)
            .where(ProjectFile.id == file_id, ProjectFile.state == "staging")
            .values(state="abandoned", retry_at=func.now())
        )


# A transfer stops within minutes. Deleting once after this window removes any late copy.
LATE_COPY_WINDOW = timedelta(hours=1)
# A claimed final delete is retried after this lease unless finish_cleanup retires it.
CLEANUP_LEASE = timedelta(minutes=10)


async def claim_cleanup(factory: SessionFactory, limit: int) -> list[str]:
    """Claim due tombstones. A final delete keeps only a lease until finish_cleanup."""
    async with factory.begin() as db:
        due = (
            select(ProjectFile.id)
            .where(ProjectFile.state != "committed", ProjectFile.retry_at <= func.now())
            .order_by(ProjectFile.retry_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        final = ProjectFile.created_at <= func.now() - LATE_COPY_WINDOW
        keys = await db.scalars(
            update(ProjectFile)
            .where(ProjectFile.id.in_(due), ProjectFile.state != "committed")
            .values(
                state="abandoned",
                retry_at=case(
                    (final, func.now() + CLEANUP_LEASE),
                    else_=ProjectFile.created_at + LATE_COPY_WINDOW,
                ),
            )
            .returning(ProjectFile.object_key)
        )
        return list(keys)


async def finish_cleanup(factory: SessionFactory, keys: list[str]) -> None:
    """Retire tombstones whose final delete succeeded while their lease was held.

    A row claimed before the late-copy window ended is due again at the window's end,
    so it never holds a lease here and is revisited for its final delete.
    """
    if keys:
        async with factory.begin() as db:
            await db.execute(
                update(ProjectFile)
                .where(
                    ProjectFile.object_key.in_(keys),
                    ProjectFile.state == "abandoned",
                    ProjectFile.created_at <= func.now() - LATE_COPY_WINDOW,
                    ProjectFile.retry_at > func.now(),
                )
                .values(retry_at=literal_column("'9999-01-01 00:00:00+00'::timestamptz"))
            )


async def retry_cleanup(factory: SessionFactory, keys: list[str]) -> None:
    """Reschedule tombstones whose delete failed."""
    if keys:
        async with factory.begin() as db:
            await db.execute(
                update(ProjectFile)
                .where(ProjectFile.object_key.in_(keys), ProjectFile.state == "abandoned")
                .values(retry_at=func.now() + timedelta(minutes=10))
            )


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
        ProjectFile.project_id == project_id,
        ProjectFile.state == "committed",
        ProjectFile.revision <= pin,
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
) -> "_Verdicts":
    known = await _ancestors(db, project_id, rows)
    heads = dict(
        (
            await db.execute(
                select(ProjectFile.path, func.max(ProjectFile.revision))
                .where(
                    ProjectFile.project_id == project_id,
                    ProjectFile.state == "committed",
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
                ProjectFile.state == "committed",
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
            if parent is None or parent.revision is None:
                verdict = "unknown"
            elif self.heads.get(parent.path, 0) > parent.revision:
                return "stale"
            elif (upstream := self.judge(dependency, trail)) == "stale":
                return "stale"
            elif upstream == "unknown":
                verdict = "unknown"
        return verdict


async def require_versions(factory: SessionFactory, project_id: UUID, ids: list[UUID]) -> None:
    """Reject selected ids outside the session's project before admitting a turn."""
    if not ids:
        return
    async with factory() as db:
        found = set(
            await db.scalars(
                select(ProjectFile.id).where(
                    ProjectFile.project_id == project_id,
                    ProjectFile.id.in_(ids),
                    ProjectFile.state == "committed",
                )
            )
        )
    if found != set(ids):
        raise ProjectError("Project file not found", 404)


async def pinned_versions(
    factory: SessionFactory, project_id: UUID, pin: int, ids: tuple[UUID, ...]
) -> dict[UUID, tuple[ProjectFile, bool, Freshness]]:
    async with factory() as db:
        rows = list(
            await db.scalars(
                select(ProjectFile).where(
                    ProjectFile.id.in_(ids),
                    ProjectFile.project_id == project_id,
                    ProjectFile.state == "committed",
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


async def pinned_heads(
    factory: SessionFactory, project_id: UUID, pin: int, query: str, after: str, limit: int
) -> tuple[list[ProjectFile], dict[UUID, Freshness]]:
    """Page the heads at a pin by path, optionally filtered by a case-insensitive substring."""
    heads = (
        select(ProjectFile)
        .where(
            ProjectFile.project_id == project_id,
            ProjectFile.state == "committed",
            ProjectFile.revision <= pin,
        )
        .ext(distinct_on(ProjectFile.path))
        .order_by(ProjectFile.path, ProjectFile.revision.desc())
        .subquery()
    )
    head = aliased(ProjectFile, heads)
    page = select(head).where(head.path > after)
    for term in query.split():
        escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        page = page.where(head.path.ilike(f"%{escaped}%", escape="\\"))
    async with factory() as db:
        rows = list(await db.scalars(page.order_by(head.path).limit(limit)))
        return rows, await freshness(db, project_id, pin, rows)


async def search_context(
    factory: SessionFactory,
    project_id: UUID,
    pin: int,
    session_id: UUID | None,
    query: str,
    offset: int = 0,
) -> list[dict]:
    """Search only visible heads, shared knowledge and completed sibling exchanges."""
    statement = text("""
        WITH heads AS (
            SELECT DISTINCT ON (path) id,path,search_text FROM project_files
            WHERE project_id=:project AND state='committed' AND revision<=:pin
            ORDER BY path,revision DESC
        ), items(kind,id,title,body,thread) AS (
            SELECT 'file',id,path,translate(path,'/._-','    ')||' '||coalesce(search_text,''),
                NULL::uuid FROM heads
            UNION ALL
            SELECT 'exchange',r.id,s.title,left(r.prompt,8192)||chr(10)||left(r.answer,65536),s.id
            FROM runs r JOIN sessions s ON r.session_id=s.id
            WHERE s.project_id=:project AND NOT s.deleting AND s.id IS DISTINCT FROM :session
            AND r.kind='root' AND r.status='completed' AND r.answer IS NOT NULL
            UNION ALL
            SELECT 'memory',id,coalesce(procedure_scope,'fact'),content,NULL FROM memories
            WHERE project_id=:project AND approved
        ), matches AS (
            SELECT *,to_tsvector('simple',title||' '||body) AS doc,
            websearch_to_tsquery('simple',:query) AS terms FROM items
        )
        SELECT kind,id,title,thread,ts_headline('simple',left(body,65536),terms,
            'MaxWords=35,MinWords=8,StartSel="",StopSel=""') AS snippet
        FROM matches WHERE doc @@ terms OR :query=''
        ORDER BY ts_rank(doc,terms) DESC,id DESC LIMIT 20 OFFSET :offset
    """)
    async with factory() as db:
        rows = await db.execute(
            statement,
            dict(
                project=project_id,
                pin=pin,
                session=session_id,
                query=query.strip()[:200],
                offset=max(0, offset),
            ),
        )
        return [
            dict(
                kind=r.kind,
                id=str(r.id),
                title=r.title[:256],
                snippet=r.snippet[:480],
                link=f"#/sessions/{r.thread}?run={r.id}" if r.thread else None,
            )
            for r in rows
        ]


async def exchange_excerpt(
    factory: SessionFactory, project_id: UUID, session_id: UUID, run_id: UUID, offset: int
) -> dict:
    body = Run.prompt + "\n" + Run.answer
    async with factory() as db:
        row = (
            await db.execute(
                select(Session.id, func.substr(body, max(0, offset) + 1, 4001))
                .join(Run, Run.session_id == Session.id)
                .where(
                    Session.project_id == project_id,
                    Session.id != session_id,
                    Session.deleting.is_(False),
                    Run.id == run_id,
                    Run.kind == "root",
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
    factory: SessionFactory, project_id: UUID, session_id: UUID, ids: list[UUID]
) -> bool:
    if not ids:
        return True
    async with factory() as db:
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
                Run.kind == "root",
                Run.answer.is_not(None),
            )
        )
        return count == len(ids)
