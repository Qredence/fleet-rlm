"""Workspace-authorized projects and explicit publication."""

import asyncio
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Form, HTTPException, Query, Response, UploadFile
from fastapi import File as Upload
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select

from ..db import projects as catalog
from ..db.models import Deliverable, Project, ProjectFile, ProjectSkill
from .dependencies import (
    DbDep,
    RuntimeDep,
    _clean_display_name,
    _skill_registry,
    _TemporaryFileResponse,
)
from .publication import (
    Version,
    _path,
    _results,
    _save,
    _save_edit,
    _version,
    retry_result,
)

router = APIRouter(prefix="/projects")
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
    instructions: str
    skill_allowlist: list[str] | None
    default_pins: list[str]
    policy_version: int


class PolicyEdit(catalog.Policy):
    expected_version: Revision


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


@router.put("/{project_id}/policy")
async def edit_policy(
    project_id: UUID, payload: PolicyEdit, db: DbDep, runtime: RuntimeDep
) -> ProjectView:
    """Replace the reviewed instructions and Skill policy. Names resolve to installed Skills."""
    known = (await _skill_registry(runtime, project_id)).pin_names()

    def canonical(names: list[str]) -> list[str]:
        if unknown := sorted(set(names) - known.keys()):
            raise HTTPException(422, f"Unknown Skill: {', '.join(unknown)}")
        return list(dict.fromkeys(known[name].name for name in names))

    try:
        policy = catalog.Policy(
            instructions=payload.instructions,
            skill_allowlist=(
                canonical(payload.skill_allowlist) if payload.skill_allowlist is not None else None
            ),
            default_pins=canonical(payload.default_pins),
        )
    except ValidationError as error:
        raise HTTPException(422, "Default Skills must be allowed in the project") from error
    # Admission refuses turns whose default Skill cannot run, so never save one.
    for name in policy.default_pins:
        if reason := known[name].unavailable_reason(runtime.settings):
            raise HTTPException(422, f"Default Skill {name} is unavailable. {reason}")
    return ProjectView.model_validate(
        await catalog.edit_policy(db, project_id, payload.expected_version, policy)
    )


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


@router.post("/{project_id}/files", status_code=201)
async def save_file(
    project_id: UUID, payload: catalog.Save, response: Response, runtime: RuntimeDep
) -> Version:
    payload.path = _path(payload.path)
    if isinstance(payload.source, catalog.AnswerSource) and not payload.path.startswith("notes/"):
        raise HTTPException(422, "Save reviewed answers under notes/")
    return await _save(project_id, payload, response, runtime)


@router.post(
    "/{project_id}/files/{file_id}/versions",
    status_code=201,
    max_body_size=catalog.MAX_EDIT_BYTES + 128 * 1024,
    form_limits={"max_files": 1, "max_fields": 4, "max_part_size": 64 * 1024},
)
async def save_file_version(
    project_id: UUID,
    file_id: UUID,
    file: Annotated[UploadFile, Upload()],
    request_id: Annotated[UUID, Form()],
    response: Response,
    runtime: RuntimeDep,
) -> Version:
    return await _save_edit(project_id, file_id, request_id, file, response, runtime)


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


@router.get("/{project_id}/search")
async def search(
    project_id: UUID,
    runtime: RuntimeDep,
    q: Annotated[str, Query(max_length=200)] = "",
    offset: Offset = 0,
) -> list[dict]:
    async with runtime.sessionmaker() as db:
        project = await get_project(project_id, db)
    return await catalog.search_context(
        runtime.sessionmaker, project_id, project.revision, None, q, offset
    )


@router.get("/{project_id}/skills")
async def owned_skills(project_id: UUID, db: DbDep) -> list[str]:
    return list(
        await db.scalars(
            select(ProjectSkill.name)
            .where(ProjectSkill.project_id == project_id)
            .order_by(ProjectSkill.name)
        )
    )


@router.delete("/{project_id}/skills/{name}", status_code=204)
async def remove_skill(project_id: UUID, name: str, db: DbDep) -> None:
    async with db.begin():
        project = await catalog.lock_active_project(db, project_id, exclusive=True)
        if name in project.default_pins or name in (project.skill_allowlist or []):
            raise HTTPException(409, "Remove this Skill from the project policy first")
        skill = await db.get(ProjectSkill, (project_id, name))
        if not skill:
            raise HTTPException(404, "Project Skill not found")
        await db.delete(skill)


class ThreadResultView(BaseModel):
    id: UUID
    path: str
    run_id: UUID
    published_id: UUID | None


@router.get("/{project_id}/threads/{session_id}/results")
async def thread_results(
    project_id: UUID, session_id: UUID, db: DbDep, limit: Limit = 100
) -> list[ThreadResultView]:
    columns = (Deliverable.id, Deliverable.path, Deliverable.run_id, Deliverable.published_id)
    pending = await db.execute(
        _results(project_id, session_id, *columns)
        .where(Deliverable.published_id.is_(None))
        .order_by(Deliverable.id.desc())
        .limit(100)
    )
    published = await db.execute(
        _results(project_id, session_id, *columns)
        .where(Deliverable.published_id.is_not(None))
        .order_by(Deliverable.id.desc())
        .limit(limit)
    )
    rows = sorted([*pending, *published], key=lambda row: row.id, reverse=True)
    return [
        ThreadResultView(id=row.id, path=row.path, run_id=row.run_id, published_id=row.published_id)
        for row in rows
    ]


@router.post("/{project_id}/threads/{session_id}/results/{item_id}/retry")
async def retry_share(
    project_id: UUID, session_id: UUID, item_id: UUID, response: Response, runtime: RuntimeDep
) -> Version:
    return await retry_result(project_id, session_id, item_id, runtime, response=response)
