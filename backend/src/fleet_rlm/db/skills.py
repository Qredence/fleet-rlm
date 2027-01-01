"""Installed Skills, shared by every worker."""

from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import distinct_on, insert
from sqlalchemy.ext.asyncio import AsyncSession

from fleet_rlm.db.models import Project, Skill, SkillConflictError


async def lock_skill_name(db: AsyncSession, name: str) -> None:
    lock = func.pg_advisory_xact_lock(func.hashtextextended(f"fleet_skill:{name}", 0))
    await db.execute(select(lock))


async def list_installed_skills(db: AsyncSession, project_id: UUID | None = None) -> list[bytes]:
    """The SKILL.md of each Skill a thread can use, with its project's own Skills preferred."""
    scope = (
        Skill.project_id.is_(None)
        if project_id is None
        else (Skill.project_id.is_(None) | (Skill.project_id == project_id))
    )
    rows = await db.scalars(
        select(Skill.markdown)
        .where(scope)
        .ext(distinct_on(Skill.name))
        .order_by(Skill.name, Skill.project_id.is_(None))
    )
    return [markdown.encode() for markdown in rows]


async def install_skill(
    db: AsyncSession, name: str, content: bytes, project_id: UUID | None = None
) -> None:
    """Store a validated SKILL.md once. Installing the same text again changes nothing.

    A project cannot take a name that every project already uses for another Skill, and a
    global install cannot collide with a different Skill already installed under that name.
    """
    markdown = content.decode()
    await lock_skill_name(db, name)
    conflict_scope = (
        Skill.name == name
        if project_id is None
        else (Skill.name == name) & (Skill.project_id.is_(None) | (Skill.project_id == project_id))
    )
    existing = list(await db.scalars(select(Skill.markdown).where(conflict_scope)))
    if existing and set(existing) != {markdown}:
        raise SkillConflictError(f"Skill '{name}' already exists")
    await db.execute(
        insert(Skill)
        .values(project_id=project_id, name=name, markdown=markdown)
        .on_conflict_do_nothing()
    )


async def delete_global_skill(db: AsyncSession, name: str) -> bool:
    """Delete a global (project_id IS NULL) Skill when no active project policy references it."""
    await lock_skill_name(db, name)
    skill = await db.scalar(select(Skill).where(Skill.project_id.is_(None), Skill.name == name))
    if skill is None:
        return False
    in_use = await db.scalar(
        select(Project.id)
        .where(
            Project.archived_at.is_(None),
            Project.default_pins.contains([name]) | Project.skill_allowlist.contains([name]),
        )
        .limit(1)
    )
    if in_use is not None:
        raise SkillConflictError("Remove this Skill from project policies first")
    await db.delete(skill)
    return True
