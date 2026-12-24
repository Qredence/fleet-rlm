"""List the available Skills and install one from an artifact."""

from uuid import UUID

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from .. import db as store
from ..db.projects import lock_active_project
from ..skills import MAX_SKILL_BYTES
from ..storage import StorageIntegrityError
from .dependencies import RuntimeDep, skill_registry
from .stored_files import read_workspace_file, workspace_file

router = APIRouter(prefix="/skills", tags=["skills"])


class SkillView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    name: str
    description: str


class SkillDetail(SkillView):
    body: str


class SkillInstall(BaseModel):
    session_id: UUID
    path: str = Field(min_length=1, max_length=4096)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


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
    member = await store.get_session_or_raise(runtime.sessionmaker, payload.session_id)
    try:
        async with runtime.sessionmaker.begin() as db:
            if member.project_id:
                await lock_active_project(db, member.project_id)
            await store.install_skill(db, skill.name, content, member.project_id)
    except store.SkillConflictError as error:
        raise HTTPException(409, str(error)) from error
    return SkillView.model_validate(skill)
