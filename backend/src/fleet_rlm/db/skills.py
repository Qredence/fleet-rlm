"""Installed skills shared by every worker."""

import hashlib

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from .models import InstalledSkill, InstalledSkillConflictError, SessionFactory


async def list_installed_skills(db: SessionFactory) -> list[InstalledSkill]:
    async with db() as connection:
        rows = await connection.scalars(select(InstalledSkill).order_by(InstalledSkill.name))
        return list(rows)


async def install_skill(db: SessionFactory, name: str, content: bytes) -> bool:
    """Store a validated SKILL.md once. Returns False when identical bytes already exist."""
    digest = hashlib.sha256(content).hexdigest()
    async with db.begin() as connection:
        created = await connection.scalar(
            insert(InstalledSkill)
            .values(name=name, markdown=content.decode("utf-8"), sha256=digest)
            .on_conflict_do_nothing(index_elements=[InstalledSkill.name])
            .returning(InstalledSkill.name)
        )
        if created is not None:
            return True
        stored = await connection.scalar(
            select(InstalledSkill.sha256).where(InstalledSkill.name == name)
        )
    if stored != digest:
        raise InstalledSkillConflictError(f"Skill '{name}' already exists")
    return False
