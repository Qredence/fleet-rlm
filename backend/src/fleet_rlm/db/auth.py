"""Project membership count and ownership transfer helpers."""

from uuid import UUID

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert

from fleet_rlm.config import WORKSPACE_USER_ID, normalize_member_user_id
from fleet_rlm.db.models import Project, ProjectMember, Run, Session, SessionFactory
from fleet_rlm.db.projects import ProjectError


async def count_unclaimed_workspace_projects(db: SessionFactory) -> int:
    """Count non-archived projects still owned by the legacy workspace principal."""
    async with db() as connection:
        count = await connection.scalar(
            select(func.count())
            .select_from(ProjectMember)
            .join(Project, Project.id == ProjectMember.project_id)
            .where(
                ProjectMember.user_id == WORKSPACE_USER_ID,
                Project.archived_at.is_(None),
            )
        )
        return int(count or 0)


async def transfer_projects(
    db: SessionFactory,
    from_user_id: str,
    to_user_id: str,
    *,
    project_id: UUID | None = None,
) -> int:
    """Atomically reassign owned projects (including archived) from one principal to another."""
    source = normalize_member_user_id(from_user_id)
    target = normalize_member_user_id(to_user_id)
    if source == target:
        raise ValueError("Source and target user IDs must differ")

    statement = (
        select(Project.id)
        .join(ProjectMember, ProjectMember.project_id == Project.id)
        .where(ProjectMember.user_id == source)
        .order_by(Project.id)
        # A transfer that waited must recheck the source rows an earlier one deleted.
        .with_for_update(of=(Project, ProjectMember))
    )
    if project_id is not None:
        statement = statement.where(Project.id == project_id)

    async with db.begin() as connection:
        matched_ids = list(await connection.scalars(statement))
        if not matched_ids:
            if project_id is not None:
                raise ProjectError("Project not found for source user", 404)
            return 0
        active_run = await connection.scalar(
            select(Run.id)
            .join(Session, Session.id == Run.session_id)
            .where(Session.project_id.in_(matched_ids), Run.status == "running")
            .limit(1)
        )
        if active_run is not None:
            raise ProjectError("Project still has active work", 409)
        await connection.execute(
            insert(ProjectMember)
            .values(
                [{"project_id": pid, "user_id": target, "role": "owner"} for pid in matched_ids]
            )
            .on_conflict_do_nothing(index_elements=["project_id", "user_id"])
        )
        await connection.execute(
            delete(ProjectMember).where(
                ProjectMember.user_id == source,
                ProjectMember.project_id.in_(matched_ids),
            )
        )
        return len(matched_ids)
