"""Project locks, immutable publication receipts and revision-pinned queries."""

import hashlib
from datetime import timedelta
from typing import Annotated, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, Field
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession

from .core import _lock_session
from .models import (
    _UPLOAD_LEASE,
    INLINE_DOCUMENT_PREFIX,
    File,
    Project,
    ProjectFile,
    Run,
    Session,
    SessionFactory,
    SessionNotFoundError,
)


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


async def lock_member(db: AsyncSession, session_id: UUID, *, enabled: bool = True) -> Session:
    project_id = await db.scalar(select(Session.project_id).where(Session.id == session_id))
    if project_id is not None:
        if not enabled:
            raise ProjectError("Projects are disabled", 404)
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
                ProjectFile.project_id == project_id, ProjectFile.state == "staging"
            )
            if await db.scalar(select(running.exists() | pending.exists() | uploading.exists())):
                raise ProjectError("Project still has active work")
            project.archived_at = await db.scalar(select(func.now()))
        if name is not None:
            project.name = name
        project.revision += 1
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


async def _source(
    db: AsyncSession, project_id: UUID, source: FileSource | AnswerSource
) -> File | bytes:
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
    return content


async def _check_head(db: AsyncSession, project_id: UUID, save: Save) -> None:
    head = await db.scalar(
        select(ProjectFile.id)
        .where(
            ProjectFile.project_id == project_id,
            ProjectFile.path == save.path,
            ProjectFile.state == "committed",
        )
        .order_by(ProjectFile.revision.desc())
        .limit(1)
    )
    if head != save.expected_file_id:
        raise ProjectError("Target changed. Review the current version or choose another path.")


async def reserve(
    factory: SessionFactory, project_id: UUID, save: Save
) -> tuple[ProjectFile, str | bytes | None]:
    digest = hashlib.sha256(save.model_dump_json().encode()).hexdigest()
    async with factory.begin() as db:
        project = await db.get(Project, project_id, with_for_update=True)
        if project is None:
            raise ProjectError("Project not found", 404)
        receipt = await db.scalar(
            select(ProjectFile).where(
                ProjectFile.project_id == project_id, ProjectFile.request_id == save.request_id
            )
        )
        if receipt:
            if receipt.request_digest != digest:
                raise ProjectError("Request ID already used for a different save")
            if receipt.state == "abandoned":
                raise ProjectError("Save abandoned. Refresh and retry with a new request ID.")
            return receipt, None
        if project.archived_at:
            raise ProjectError("Project is archived")
        source = await _source(db, project_id, save.source)
        await _check_head(db, project_id, save)
        size = source.size_bytes if isinstance(source, File) else len(source)
        if size > 256 * 1024**2:
            raise ProjectError("Project file exceeds 256 MiB", 413)
        file_id = uuid4()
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
            source_run_id=save.source.run_id if isinstance(save.source, AnswerSource) else None,
            state="staging",
            retry_at=func.clock_timestamp() + timedelta(minutes=5),
        )
        db.add(receipt)
        return receipt, source.object_key if isinstance(source, File) else source


async def publish(factory: SessionFactory, row: ProjectFile, save: Save) -> ProjectFile:
    async with factory.begin() as db:
        project = await lock_active_project(db, row.project_id, exclusive=True)
        try:
            await _source(db, project.id, save.source)
        except (SessionNotFoundError, ProjectError) as error:
            raise ProjectError("Source changed during save") from error
        receipt = await db.get(ProjectFile, row.id, with_for_update=True)
        await _check_head(db, project.id, save)
        if (
            receipt is None
            or receipt.state != "staging"
            or await db.scalar(select(func.clock_timestamp() >= receipt.retry_at))
        ):
            raise ProjectError("Save expired")
        project.revision += 1
        receipt.revision = project.revision
        receipt.state = "committed"
    return receipt


async def abandon(factory: SessionFactory, file_id: UUID) -> None:
    async with factory.begin() as db:
        await db.execute(
            update(ProjectFile)
            .where(ProjectFile.id == file_id, ProjectFile.state == "staging")
            .values(state="abandoned", retry_at=func.now())
        )


async def claim_cleanup(factory: SessionFactory, limit: int) -> list[str]:
    # Revisit tombstones even after a successful delete. A timed-out copy may land late.
    async with factory.begin() as db:
        due = (
            select(ProjectFile.id)
            .where(ProjectFile.state != "committed", ProjectFile.retry_at <= func.now())
            .order_by(ProjectFile.retry_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        keys = await db.scalars(
            update(ProjectFile)
            .where(ProjectFile.id.in_(due), ProjectFile.state != "committed")
            .values(state="abandoned", retry_at=func.now() + timedelta(hours=1))
            .returning(ProjectFile.object_key)
        )
        return list(keys)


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
