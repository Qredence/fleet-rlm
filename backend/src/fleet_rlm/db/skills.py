"""Installed Skills, shared by every worker."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from .models import Skill, SkillConflictError


async def list_installed_skills(db: AsyncSession, project_id: UUID | None = None) -> list[bytes]:
    """The SKILL.md of each Skill a thread can use, with its project's own Skills first."""
    rows = await db.scalars(
        select(Skill.markdown)
        .where(Skill.project_id.is_(None) | (Skill.project_id == project_id))
        .order_by(Skill.project_id.is_(None), Skill.name)
    )
    return [markdown.encode() for markdown in rows]


async def install_skill(
    db: AsyncSession, name: str, content: bytes, project_id: UUID | None = None
) -> None:
    """Store a validated SKILL.md once. Installing the same text again changes nothing.

    A project cannot take a name that every project already uses for another Skill.
    """
    markdown = content.decode()
    await db.execute(
        insert(Skill)
        .values(project_id=project_id, name=name, markdown=markdown)
        .on_conflict_do_nothing()
    )
    stored = await db.scalars(
        select(Skill.markdown).where(
            Skill.name == name, Skill.project_id.is_(None) | (Skill.project_id == project_id)
        )
    )
    if set(stored) != {markdown}:
        raise SkillConflictError(f"Skill '{name}' already exists")
