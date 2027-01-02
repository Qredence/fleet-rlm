"""List the available Skills, install one from an artifact, or delete a global Skill."""

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from fleet_rlm import db as store
from fleet_rlm.api.dependencies import RuntimeDep, skill_registry
from fleet_rlm.api.stored_files import read_workspace_file, workspace_file
from fleet_rlm.db.projects import lock_member
from fleet_rlm.skills.registry import MAX_SKILL_BYTES
from fleet_rlm.storage import StorageIntegrityError

router = APIRouter(prefix="/skills", tags=["skills"])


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


@router.get("")
async def list_skills(runtime: RuntimeDep, project_id: UUID | None = None) -> list[SkillView]:
    registry = await skill_registry(runtime, project_id)
    return [
        SkillView.model_validate(skill) for skill in registry.available_skills(runtime.settings)
    ]


@router.get("/{name}")
async def get_skill(name: str, runtime: RuntimeDep, project_id: UUID | None = None) -> SkillDetail:
    registry = await skill_registry(runtime, project_id)
    skill = registry.pin_names().get(name)
    if skill and not skill.unavailable_reason(runtime.settings):
        return SkillDetail.model_validate(skill)
    raise HTTPException(404, "Skill not found")


@router.post("", status_code=201)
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
            await store.install_skill(db, skill.name, content, target_project_id)
    except store.SkillConflictError as error:
        raise HTTPException(409, str(error)) from error
    return SkillView.model_validate(skill)


@router.delete("/{name}", status_code=204)
async def remove_global_skill(name: str, runtime: RuntimeDep) -> None:
    try:
        async with runtime.sessionmaker.begin() as db:
            deleted = await store.delete_global_skill(db, name)
    except store.SkillConflictError as error:
        raise HTTPException(409, str(error)) from error
    if not deleted:
        raise HTTPException(404, "Global Skill not found")
