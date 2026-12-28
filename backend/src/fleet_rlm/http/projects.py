"""Workspace-authorized projects and explicit publication."""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Response, UploadFile
from fastapi import File as Upload
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import projects as catalog
from ..db.models import Project, ProjectMember, Skill
from .access import PrincipalDep
from .dependencies import DbDep, DisplayName, RuntimeDep, skill_registry, stream_temp_download
from .publication import (
    Version,
    checked_path,
    save_edit,
    save_to_project,
    version_of,
)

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
async def create_project(
    payload: ProjectCreate, db: DbDep, principal: PrincipalDep, runtime: RuntimeDep
) -> ProjectView:
    if runtime.settings.auth_mode == "neon_auth" and principal.auth_kind == "provider_admin":
        raise HTTPException(403, "Administrator token cannot create projects")
    async with db.begin():
        project = Project(name=payload.name)
        db.add(project)
        await db.flush()
        db.add(ProjectMember(project_id=project.id, user_id=principal.user_id, role="owner"))
    return ProjectView.model_validate(project)


@router.get("")
async def list_projects(
    db: DbDep,
    principal: PrincipalDep,
    limit: Limit = 20,
    offset: Offset = 0,
    archived: bool = False,
) -> list[ProjectView]:
    projects = await db.scalars(
        select(Project)
        .join(ProjectMember, ProjectMember.project_id == Project.id)
        .where(
            ProjectMember.user_id == principal.user_id,
            Project.archived_at.is_not(None) if archived else Project.archived_at.is_(None),
        )
        .order_by(Project.id.desc())
        .offset(offset)
        .limit(limit)
    )
    return [ProjectView.model_validate(project) for project in projects]


async def _require_project(db: AsyncSession, project_id: UUID, user_id: str) -> Project:
    project = await db.scalar(
        select(Project)
        .join(ProjectMember, ProjectMember.project_id == Project.id)
        .where(Project.id == project_id, ProjectMember.user_id == user_id)
    )
    if project is None:
        raise HTTPException(404, "Project not found")
    return project


@router.get("/{project_id}")
async def get_project(project_id: UUID, db: DbDep, principal: PrincipalDep) -> ProjectView:
    return ProjectView.model_validate(await _require_project(db, project_id, principal.user_id))


@router.patch("/{project_id}")
async def edit_project(
    project_id: UUID, payload: ProjectEdit, db: DbDep, principal: PrincipalDep
) -> ProjectView:
    if not payload.archive and payload.name is None:
        raise HTTPException(422, "Choose a name or archive the project")
    return ProjectView.model_validate(
        await catalog.edit_project(
            db,
            project_id,
            payload.expected_revision,
            payload.name,
            payload.archive,
            user_id=principal.user_id,
        )
    )


@router.put("/{project_id}/policy")
async def edit_policy(
    project_id: UUID,
    payload: PolicyEdit,
    db: DbDep,
    runtime: RuntimeDep,
    principal: PrincipalDep,
) -> ProjectView:
    """Replace the reviewed instructions and Skill policy. Names resolve to installed Skills."""
    async with runtime.sessionmaker() as check_db:
        existing = await _require_project(check_db, project_id, principal.user_id)
        previous_allowlist = (
            set(existing.skill_allowlist) if existing.skill_allowlist is not None else set()
        )
        previous_pins = set(existing.default_pins)
    known = (await skill_registry(runtime, project_id)).pin_names()

    def canonical(names: list[str], persisted: set[str]) -> tuple[list[str], bool]:
        kept: list[str] = []
        unknown: list[str] = []
        pruned = False
        for name in names:
            if name in known:
                kept.append(known[name].name)
            elif name in persisted:
                pruned = True
            else:
                unknown.append(name)
        if unknown:
            raise HTTPException(422, f"Unknown Skill: {', '.join(sorted(set(unknown)))}")
        return list(dict.fromkeys(kept)), pruned

    try:
        skill_allowlist: list[str] | None = None
        if payload.skill_allowlist is not None:
            allowlist_names, allowlist_pruned = canonical(
                payload.skill_allowlist, previous_allowlist
            )
            skill_allowlist = None if allowlist_pruned and not allowlist_names else allowlist_names
        default_pins, _ = canonical(payload.default_pins, previous_pins)
        policy = catalog.Policy(
            instructions=payload.instructions,
            skill_allowlist=skill_allowlist,
            default_pins=default_pins,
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
            user_id=principal.user_id,
            installed_skills=referenced_installed,
        )
    )


@router.get("/{project_id}/files")
async def files(
    project_id: UUID,
    db: DbDep,
    principal: PrincipalDep,
    revision: Annotated[int | None, Query(ge=0, le=2**63 - 1)] = None,
    path: str | None = None,
    limit: Limit = 20,
    offset: Offset = 0,
) -> Page:
    pin, rows = await catalog.catalog(
        db,
        project_id,
        revision,
        checked_path(path) if path is not None else None,
        offset,
        limit,
        user_id=principal.user_id,
    )
    verdicts = await catalog.freshness(db, project_id, pin, rows)
    return Page(revision=pin, files=[version_of(row, verdicts.get(row.id)) for row in rows])


@router.post("/{project_id}/files", status_code=201)
async def save_file(
    project_id: UUID, payload: catalog.Save, runtime: RuntimeDep, principal: PrincipalDep
) -> Version:
    payload.path = checked_path(payload.path)
    if isinstance(payload.source, catalog.AnswerSource) and not payload.path.startswith("notes/"):
        raise HTTPException(422, "Save reviewed answers under notes/")
    return await save_to_project(project_id, payload, runtime, user_id=principal.user_id)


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
    principal: PrincipalDep,
) -> Version:
    return await save_edit(project_id, file_id, file, runtime, user_id=principal.user_id)


@router.get("/{project_id}/files/{file_id}")
async def download(
    project_id: UUID, file_id: UUID, runtime: RuntimeDep, principal: PrincipalDep
) -> Response:
    async with runtime.sessionmaker() as db:
        row = await catalog.get_file(db, project_id, file_id, user_id=principal.user_id)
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
    principal: PrincipalDep,
    q: Annotated[str, Query(max_length=200)] = "",
    offset: Offset = 0,
) -> list[SearchHit]:
    project = await _require_project(db, project_id, principal.user_id)
    hits = await catalog.search_context(db, project_id, project.revision, None, q, offset)
    return [SearchHit.model_validate(hit) for hit in hits]


@router.get("/{project_id}/skills")
async def owned_skills(project_id: UUID, db: DbDep, principal: PrincipalDep) -> list[str]:
    await _require_project(db, project_id, principal.user_id)
    return list(
        await db.scalars(
            select(Skill.name).where(Skill.project_id == project_id).order_by(Skill.name)
        )
    )


@router.delete("/{project_id}/skills/{name}", status_code=204)
async def remove_skill(project_id: UUID, name: str, db: DbDep, principal: PrincipalDep) -> None:
    async with db.begin():
        project = await catalog.lock_active_project(
            db, project_id, user_id=principal.user_id, exclusive=True
        )
        if name in project.default_pins or name in (project.skill_allowlist or []):
            raise HTTPException(409, "Remove this Skill from the project policy first")
        skill = await db.scalar(
            select(Skill).where(Skill.project_id == project_id, Skill.name == name)
        )
        if not skill:
            raise HTTPException(404, "Project Skill not found")
        await db.delete(skill)
