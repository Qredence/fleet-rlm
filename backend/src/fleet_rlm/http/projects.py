"""Workspace-authorized projects and explicit publication."""

import asyncio
import unicodedata
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from ..db import projects as catalog
from ..db.models import Project, ProjectFile
from ..storage import StorageError, StorageIntegrityError, StorageObjectMissing
from .dependencies import (
    DbDep,
    Runtime,
    RuntimeDep,
    _clean_display_name,
    _safe_component,
    _TemporaryFileResponse,
)


def enabled(runtime: RuntimeDep) -> None:
    if not runtime.settings.projects_enabled:
        raise HTTPException(404, "Projects are disabled")


_TRANSFER_SECONDS = 240
_transfers: set[asyncio.Task[None]] = set()

router = APIRouter(prefix="/projects", dependencies=[Depends(enabled)])
Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0, le=2**63 - 1)]
Revision = Annotated[int, Field(ge=0, le=2**63 - 1)]


class ProjectCreate(BaseModel, extra="forbid"):
    name: str


class ProjectEdit(BaseModel, extra="forbid"):
    expected_revision: Revision
    name: str | None = None
    archive: bool = False


class ProjectView(BaseModel, from_attributes=True):
    id: UUID
    name: str
    revision: int
    archived_at: datetime | None
    created_at: datetime


class Version(BaseModel, from_attributes=True):
    id: UUID
    project_id: UUID
    request_id: UUID
    state: str
    path: str
    revision: int | None
    sha256: str
    size_bytes: int
    source_kind: str
    source_session_id: UUID
    source_file_id: UUID | None
    source_run_id: UUID | None
    dependency_ids: list[UUID] | None
    created_at: datetime
    freshness: catalog.Freshness | None = None


class Page(BaseModel):
    revision: int
    files: list[Version]


@router.post("", status_code=201)
async def create_project(payload: ProjectCreate, db: DbDep) -> ProjectView:
    async with db.begin():
        project = Project(name=_clean_display_name(payload.name, field_label="Name"))
        db.add(project)
    return ProjectView.model_validate(project)


@router.get("")
async def list_projects(
    db: DbDep, limit: Limit = 20, offset: Offset = 0, archived: bool = False
) -> list[ProjectView]:
    projects = await db.scalars(
        select(Project)
        .where(Project.archived_at.is_not(None) if archived else Project.archived_at.is_(None))
        .order_by(Project.id.desc())
        .offset(offset)
        .limit(limit)
    )
    return [ProjectView.model_validate(project) for project in projects]


@router.get("/{project_id}")
async def get_project(project_id: UUID, db: DbDep) -> ProjectView:
    project = await db.get(Project, project_id)
    if project is None:
        raise HTTPException(404, "Project not found")
    return ProjectView.model_validate(project)


@router.patch("/{project_id}")
async def edit_project(project_id: UUID, payload: ProjectEdit, db: DbDep) -> ProjectView:
    if not payload.archive and payload.name is None:
        raise HTTPException(422, "Choose a name or archive the project")
    name = (
        _clean_display_name(payload.name, field_label="Name") if payload.name is not None else None
    )
    return ProjectView.model_validate(
        await catalog.edit_project(db, project_id, payload.expected_revision, name, payload.archive)
    )


def _path(raw: str) -> str:
    path = unicodedata.normalize("NFC", raw)
    folder, _, name = path.partition("/")
    if (
        folder not in {"sources", "results", "notes"}
        or not _safe_component(name)
        or name.startswith("inline-message-")
    ):
        raise HTTPException(422, "Use sources, results or notes followed by one safe filename")
    return path


@router.get("/{project_id}/files")
async def files(
    project_id: UUID,
    db: DbDep,
    revision: Revision | None = None,
    path: str | None = None,
    limit: Limit = 20,
    offset: Offset = 0,
) -> Page:
    pin, rows = await catalog.catalog(
        db, project_id, revision, _path(path) if path is not None else None, offset, limit
    )
    verdicts = await catalog.freshness(db, project_id, pin, rows)
    return Page(revision=pin, files=[_version(row, verdicts.get(row.id)) for row in rows])


def _version(row: ProjectFile, freshness: catalog.Freshness | None = None) -> Version:
    return Version.model_validate(row).model_copy(update={"freshness": freshness})


async def _committed(factory: catalog.SessionFactory, row: ProjectFile) -> Version:
    if row.revision is None:
        return _version(row)
    async with factory() as db:
        verdicts = await catalog.freshness(db, row.project_id, row.revision, [row])
    return _version(row, verdicts[row.id])


async def _transfer(runtime: Runtime, row: ProjectFile, source: str | bytes) -> None:
    if isinstance(source, str):
        await runtime.storage.copy_verified(
            source, row.object_key, sha256=row.sha256, size=row.size_bytes
        )
    else:
        with TemporaryDirectory(prefix="fleet-note-") as directory:
            path = Path(directory) / "answer.txt"
            await asyncio.to_thread(path.write_bytes, source)
            if await runtime.storage.put_object(row.object_key, path) != (
                row.sha256,
                row.size_bytes,
            ):
                raise StorageIntegrityError("Note verification failed")


@router.post("/{project_id}/files", status_code=201)
async def save_file(
    project_id: UUID, payload: catalog.Save, response: Response, runtime: RuntimeDep
) -> Version:
    payload.path = _path(payload.path)
    if isinstance(payload.source, catalog.AnswerSource) and not payload.path.startswith("notes/"):
        raise HTTPException(422, "Save reviewed answers under notes/")
    factory = runtime.sessionmaker
    row, source = await catalog.reserve(factory, project_id, payload)
    if source is None:
        response.status_code = 200 if row.state == "committed" else 202
        if row.state == "staging":
            response.headers["Retry-After"] = "2"
        return await _committed(factory, row)
    try:
        # The blocking SDK can outlive the deadline. Only this request may commit.
        transfer = asyncio.create_task(_transfer(runtime, row, source))
        _transfers.add(transfer)
        transfer.add_done_callback(_transfers.discard)
        async with asyncio.timeout(_TRANSFER_SECONDS):
            await asyncio.shield(transfer)
        committed = await catalog.publish(factory, row, payload)
    except (Exception, asyncio.CancelledError) as error:
        # A lost commit acknowledgement must never cause deletion of a committed object.
        with suppress(SQLAlchemyError):
            await catalog.abandon(factory, row.id)
        if isinstance(error, StorageObjectMissing):
            raise HTTPException(409, "Source unavailable. Refresh before retrying.") from error
        if isinstance(error, (StorageError, TimeoutError, SQLAlchemyError)):
            raise HTTPException(
                503,
                "Save unavailable. Retry the same request to check its status.",
                headers={"Retry-After": "2"},
            ) from error
        raise
    return await _committed(factory, committed)


@router.get("/{project_id}/files/{file_id}")
async def download(project_id: UUID, file_id: UUID, runtime: RuntimeDep) -> Response:
    async with runtime.sessionmaker() as db:
        row = await db.scalar(
            select(ProjectFile).where(
                ProjectFile.id == file_id,
                ProjectFile.project_id == project_id,
                ProjectFile.state == "committed",
            )
        )
    if row is None:
        raise HTTPException(404, "File not found")
    with NamedTemporaryFile(prefix="fleet-project-", delete=False) as temporary:
        path = Path(temporary.name)
    try:
        await runtime.storage.download(row.object_key, path, sha256=row.sha256, size=row.size_bytes)
        return _TemporaryFileResponse(
            path, filename=row.path.split("/")[1], media_type="application/octet-stream"
        )
    except (Exception, asyncio.CancelledError):
        await asyncio.to_thread(path.unlink, missing_ok=True)
        raise
