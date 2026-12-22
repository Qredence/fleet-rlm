"""List the available Skills and install one from an artifact."""

from uuid import UUID

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.dialects.postgresql import insert

from .. import db as store
from ..db.models import ProjectSkill
from ..db.projects import lock_member
from ..skills import MAX_SKILL_BYTES
from ..storage import StorageIntegrityError
from .dependencies import RuntimeDep, skill_registry
from .stored_files import read_workspace_file, workspace_file

router = APIRouter()


class SkillView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    name: str
    description: str


class SkillDetail(SkillView):
    body: str


class SkillInstall(BaseModel):
    path: str = Field(min_length=1, max_length=4096)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


@router.get("/skills")
async def list_skills(runtime: RuntimeDep, project_id: UUID | None = None) -> list[SkillView]:
    registry = await skill_registry(runtime, project_id)
    return [
        SkillView.model_validate(skill) for skill in registry.available_skills(runtime.settings)
    ]


@router.get("/skills/{name}")
async def get_skill(name: str, runtime: RuntimeDep, project_id: UUID | None = None) -> SkillDetail:
    registry = await skill_registry(runtime, project_id)
    skill = registry.pin_names().get(name)
    if skill and not skill.unavailable_reason(runtime.settings):
        return SkillDetail.model_validate(skill)
    raise HTTPException(404, "Skill not found")


@router.post("/sessions/{session_id}/skills", status_code=201)
async def install_skill(session_id: UUID, payload: SkillInstall, runtime: RuntimeDep) -> SkillView:
    if not payload.path.startswith("artifacts/") or not payload.path.endswith("/SKILL.md"):
        raise HTTPException(400, "Only generated SKILL.md artifacts can be installed")
    file = await workspace_file(runtime, session_id, payload.path)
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
        member = await store.get_session_or_raise(runtime.sessionmaker, session_id)
        if member.project_id:
            await _install_project_skill(
                runtime, session_id, member.project_id, skill.name, content
            )
        else:
            await store.install_skill(runtime.sessionmaker, skill.name, content)
    except store.InstalledSkillConflictError as error:
        raise HTTPException(409, str(error)) from error
    return SkillView.model_validate(skill)


async def _install_project_skill(
    runtime: RuntimeDep, session_id: UUID, project_id: UUID, name: str, content: bytes
) -> None:
    registry = await skill_registry(runtime)
    if name in registry.pin_names():
        raise HTTPException(409, "Skill already exists in the workspace")
    async with runtime.sessionmaker.begin() as db:
        await lock_member(db, session_id)
        body = content.decode()
        await db.execute(
            insert(ProjectSkill)
            .values(project_id=project_id, name=name, markdown=body)
            .on_conflict_do_nothing()
        )
        stored = await db.get(ProjectSkill, (project_id, name))
        if not stored or stored.markdown != body:
            raise HTTPException(409, "Project Skill name already in use")
