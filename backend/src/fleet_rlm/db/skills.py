"""Installed Skills, shared by every worker."""

from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import distinct_on, insert
from sqlalchemy.ext.asyncio import AsyncSession

from fleet_rlm.db.models import Skill, SkillConflictError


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

    A project cannot take a name that every project already uses for another Skill. A global
    install checks conflicts only against existing global Skills so private projects cannot squat
    global names.
    """
    markdown = content.decode()
    await lock_skill_name(db, name)
    conflict_scope = (Skill.name == name) & (
        Skill.project_id.is_(None)
        if project_id is None
        else (Skill.project_id.is_(None) | (Skill.project_id == project_id))
    )
    existing = {
        (row.project_id, row.markdown)
        for row in await db.execute(select(Skill.project_id, Skill.markdown).where(conflict_scope))
    }
    if (project_id, markdown) in existing:
        return
    if any(other != markdown for _, other in existing):
        raise SkillConflictError(f"Skill '{name}' already exists")
    await db.execute(
        insert(Skill)
        .values(project_id=project_id, name=name, markdown=markdown)
        .on_conflict_do_nothing()
    )


async def delete_global_skill(db: AsyncSession, name: str) -> bool:
    """Delete a global (project_id IS NULL) Skill without locking or scanning projects."""
    await lock_skill_name(db, name)
    skill = await db.scalar(select(Skill).where(Skill.project_id.is_(None), Skill.name == name))
    if skill is None:
        return False
    await db.delete(skill)
    return True
