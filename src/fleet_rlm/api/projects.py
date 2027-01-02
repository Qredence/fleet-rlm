"""Projects, their files and published results."""

import unicodedata
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Response, UploadFile
from fastapi import File as Upload
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from fleet_rlm.api.deps import DbDep, DisplayName, RuntimeDep, skill_registry, stream_temp_download
from fleet_rlm.db import projects as catalog
from fleet_rlm.db.models import Project, ProjectFile, Skill
from fleet_rlm.runtime import Runtime
from fleet_rlm.sandbox.files import safe_component
from fleet_rlm.turn.workspace import store_bytes


class Version(BaseModel, from_attributes=True):
    id: UUID
    project_id: UUID
    path: str
    revision: int
    sha256: str
    size_bytes: int
    source_kind: str
    source_session_id: UUID | None
    source_file_id: UUID | None
    source_run_id: UUID | None
    dependency_ids: list[UUID] | None
    created_at: datetime
    freshness: catalog.Freshness | None = None


def checked_path(raw: str) -> str:
    path = unicodedata.normalize("NFC", raw)
    folder, _, name = path.partition("/")
    if (
        folder not in {"sources", "results", "notes"}
        or not safe_component(name)
        or name.startswith("inline-message-")
    ):
        raise HTTPException(422, "Use sources, results or notes followed by one safe filename")
    return path


def version_of(row: ProjectFile, freshness: catalog.Freshness | None = None) -> Version:
    return Version.model_validate(row).model_copy(update={"freshness": freshness})


async def _saved(db: AsyncSession, row: ProjectFile) -> Version:
    verdicts = await catalog.freshness(db, row.project_id, row.revision, [row])
    return version_of(row, verdicts[row.id])


async def save_to_project(project_id: UUID, payload: catalog.Save, runtime: Runtime) -> Version:
    answer = None
    if isinstance(payload.source, catalog.AnswerSource):
        async with runtime.sessionmaker() as db:
            content = await catalog.reviewed_answer(db, payload.source)
        answer = await store_bytes(runtime, content, payload.path)
    async with runtime.sessionmaker.begin() as db:
        return await _saved(db, await catalog.save_file(db, project_id, payload, answer))


async def save_edit(
    project_id: UUID, file_id: UUID, upload: UploadFile, runtime: Runtime
) -> Version:
    content = await upload.read()  # The route bounds the body.
    if len(content) > catalog.MAX_EDIT_BYTES:
        raise HTTPException(413, "File exceeds 20 MiB")
    async with runtime.sessionmaker() as db:
        path = (await catalog.get_file(db, project_id, file_id)).path
    stored = await store_bytes(runtime, content, path)
    async with runtime.sessionmaker.begin() as db:
        return await _saved(db, await catalog.save_edit(db, project_id, file_id, stored))


router = APIRouter(prefix="/projects", tags=["projects"])
Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0, le=2**63 - 1)]
Revision = Annotated[int, Field(ge=0, le=2**63 - 1)]


class ProjectCreate(BaseModel, extra="forbid"):
    name: DisplayName


class ProjectEdit(BaseModel, extra="forbid"):
    expected_revision: Revision
    name: DisplayName | None = None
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


class SearchHit(BaseModel):
    kind: Literal["file", "exchange", "memory"]
    id: UUID
    title: str
    snippet: str
    link: str | None


@router.post("", status_code=201)
async def create_project(payload: ProjectCreate, db: DbDep) -> ProjectView:
    async with db.begin():
        project = Project(name=payload.name)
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


async def _require_project(db: AsyncSession, project_id: UUID) -> Project:
    project = await db.get(Project, project_id)
    if project is None:
        raise HTTPException(404, "Project not found")
    return project


@router.get("/{project_id}")
async def get_project(project_id: UUID, db: DbDep) -> ProjectView:
    return ProjectView.model_validate(await _require_project(db, project_id))


@router.patch("/{project_id}")
async def edit_project(project_id: UUID, payload: ProjectEdit, db: DbDep) -> ProjectView:
    if not payload.archive and payload.name is None:
        raise HTTPException(422, "Choose a name or archive the project")
    return ProjectView.model_validate(
        await catalog.edit_project(
            db, project_id, payload.expected_revision, payload.name, payload.archive
        )
    )


@router.put("/{project_id}/policy")
async def edit_policy(
    project_id: UUID, payload: PolicyEdit, db: DbDep, runtime: RuntimeDep
) -> ProjectView:
    """Replace the reviewed instructions and Skill policy. Names resolve to installed Skills."""
    known = (await skill_registry(runtime, project_id)).pin_names()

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
    bundled = {skill.name for skill in runtime.skills.skills}
    referenced_installed = (set(policy.default_pins) | set(policy.skill_allowlist or ())) - bundled
    return ProjectView.model_validate(
        await catalog.edit_policy(
            db,
            project_id,
            payload.expected_version,
            policy,
            installed_skills=referenced_installed,
        )
    )


@router.get("/{project_id}/files")
async def files(
    project_id: UUID,
    db: DbDep,
    revision: Annotated[int | None, Query(ge=0, le=2**63 - 1)] = None,
    path: str | None = None,
    limit: Limit = 20,
    offset: Offset = 0,
) -> Page:
    pin, rows = await catalog.catalog(
        db, project_id, revision, checked_path(path) if path is not None else None, offset, limit
    )
    verdicts = await catalog.freshness(db, project_id, pin, rows)
    return Page(revision=pin, files=[version_of(row, verdicts.get(row.id)) for row in rows])


@router.post("/{project_id}/files", status_code=201)
async def save_file(project_id: UUID, payload: catalog.Save, runtime: RuntimeDep) -> Version:
    payload.path = checked_path(payload.path)
    if isinstance(payload.source, catalog.AnswerSource) and not payload.path.startswith("notes/"):
        raise HTTPException(422, "Save reviewed answers under notes/")
    return await save_to_project(project_id, payload, runtime)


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
    runtime: RuntimeDep,
) -> Version:
    return await save_edit(project_id, file_id, file, runtime)


@router.get("/{project_id}/files/{file_id}")
async def download(project_id: UUID, file_id: UUID, runtime: RuntimeDep) -> Response:
    async with runtime.sessionmaker() as db:
        row = await catalog.get_file(db, project_id, file_id)
    return await stream_temp_download(
        row.path.split("/")[1],
        lambda path: runtime.storage.download(
            row.object_key, path, sha256=row.sha256, size=row.size_bytes
        ),
        prefix="fleet-project-",
    )


@router.get("/{project_id}/search")
async def search(
    project_id: UUID,
    db: DbDep,
    q: Annotated[str, Query(max_length=200)] = "",
    offset: Offset = 0,
) -> list[SearchHit]:
    project = await _require_project(db, project_id)
    hits = await catalog.search_context(db, project_id, project.revision, None, q, offset)
    return [SearchHit.model_validate(hit) for hit in hits]


@router.get("/{project_id}/skills")
async def owned_skills(project_id: UUID, db: DbDep) -> list[str]:
    return list(
        await db.scalars(
            select(Skill.name).where(Skill.project_id == project_id).order_by(Skill.name)
        )
    )


@router.delete("/{project_id}/skills/{name}", status_code=204)
async def remove_skill(project_id: UUID, name: str, db: DbDep) -> None:
    async with db.begin():
        project = await catalog.lock_active_project(db, project_id, exclusive=True)
        if name in project.default_pins or name in (project.skill_allowlist or []):
            raise HTTPException(409, "Remove this Skill from the project policy first")
        skill = await db.scalar(
            select(Skill).where(Skill.project_id == project_id, Skill.name == name)
        )
        if not skill:
            raise HTTPException(404, "Project Skill not found")
        await db.delete(skill)
