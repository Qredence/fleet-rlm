"""Users' own keys and model choices."""

from collections.abc import Mapping
from dataclasses import dataclass

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from fleet_rlm.db.models import (
    SESSION_WRITE_LOCK,
    AccountConflictError,
    ImageStatus,
    JsonObject,
    LLMProvider,
    ProjectMember,
    Run,
    Session,
    SessionFactory,
    UserAccount,
)
from fleet_rlm.db.providers import lock_model_providers


async def get_user_account(db: SessionFactory, user_id: str) -> UserAccount | None:
    async with db() as connection:
        return await connection.get(UserAccount, user_id)


async def update_user_models(
    db: SessionFactory, user_id: str, changes: Mapping[str, str | None]
) -> JsonObject:
    """Save model choices. Null removes one. Each must use a provider of this user."""
    async with db.begin() as connection:
        await connection.execute(
            insert(UserAccount).values(user_id=user_id).on_conflict_do_nothing()
        )
        # Providers are locked before the account, in the order that deleting one uses.
        await lock_model_providers(connection, changes.values(), owner=user_id)
        account = await connection.get_one(UserAccount, user_id, with_for_update=True)
        merged = {**account.models, **changes}
        account.models = {role: model for role, model in merged.items() if model is not None}
        return account.models


async def set_tavily_key(
    db: SessionFactory, user_id: str, ciphertext: str | None, hint: str | None
) -> None:
    values = {"tavily_key_ciphertext": ciphertext, "tavily_key_hint": hint}
    async with db.begin() as connection:
        await connection.execute(
            insert(UserAccount)
            .values(user_id=user_id, **values)
            .on_conflict_do_update(
                index_elements=[UserAccount.user_id], set_={**values, "updated_at": func.now()}
            )
        )


@dataclass(frozen=True, slots=True)
class DaytonaKey:
    """An encrypted Daytona key and the Daytona project it belongs to."""

    ciphertext: str
    hint: str
    project_id: str


@dataclass(frozen=True, slots=True)
class HeldSandbox:
    """A sandbox that its thread no longer points at, and whose Daytona account holds it."""

    user_id: str | None
    sandbox_id: str | None
    pending_name: str | None


def unlink_sandbox(session: Session) -> HeldSandbox:
    """Clear a locked session's sandbox. The caller deletes it after the commit."""
    held = HeldSandbox(
        session.sandbox_user_id, session.daytona_sandbox_id, session.pending_sandbox_name
    )
    session.daytona_sandbox_id = None
    session.pending_sandbox_name = None
    session.sandbox_user_id = None
    session.sandbox_needs_cleanup = False
    return held


def _unlink_all(sessions: list[Session]) -> list[HeldSandbox]:
    for session in sessions:
        # Losing a sandbox is not activity, so the thread keeps its place in the list.
        session.updated_at = Session.updated_at
    return [unlink_sandbox(session) for session in sessions]


async def _lock_idle_account(
    connection: AsyncSession, user_id: str
) -> tuple[UserAccount | None, list[Session]]:
    """Lock a user's sessions that hold sandboxes, then their account. Refuse during a turn.

    Starting a turn locks its session and then shares the account row. It therefore either
    commits first and is seen here, or waits and finds the changed key.
    """
    holding = (
        Session.sandbox_user_id == user_id,
        or_(Session.daytona_sandbox_id.is_not(None), Session.pending_sandbox_name.is_not(None)),
    )
    sessions = list(
        await connection.scalars(
            select(Session)
            .where(*holding)
            .order_by(Session.id)
            .with_for_update(**SESSION_WRITE_LOCK)
        )
    )
    account = await connection.get(UserAccount, user_id, with_for_update=True)
    running = await connection.scalar(
        select(Run.id)
        .join(Session, Session.id == Run.session_id)
        .join(ProjectMember, ProjectMember.project_id == Session.project_id)
        .where(ProjectMember.user_id == user_id, Run.status == "running")
        .limit(1)
    )
    # A turn that ended while this waited can have left a sandbox on another session.
    held = set(await connection.scalars(select(Session.id).where(*holding)))
    if running is not None or held - {session.id for session in sessions}:
        raise AccountConflictError("Wait for the running turn to finish, then try again.")
    return account, sessions


async def set_daytona_key(
    db: SessionFactory, user_id: str, key: DaytonaKey | None
) -> list[HeldSandbox]:
    """Save or remove a Daytona key. Return the sandboxes that the new key can't reach."""
    async with db.begin() as connection:
        await connection.execute(
            insert(UserAccount).values(user_id=user_id).on_conflict_do_nothing()
        )
        account, sessions = await _lock_idle_account(connection, user_id)
        if account is None:
            raise RuntimeError(f"Missing user account row for {user_id}")
        held = []
        if key is None or key.project_id != account.daytona_project_id:
            held = _unlink_all(sessions)
            account.image_id = account.image_name = None
            account.image_status = account.image_error = None
        account.daytona_key_ciphertext = key.ciphertext if key else None
        account.daytona_key_hint = key.hint if key else None
        account.daytona_project_id = key.project_id if key else None
    return held


async def save_image(
    db: SessionFactory,
    user_id: str,
    *,
    daytona_project_id: str | None,
    name: str,
    image_id: str | None,
    status: ImageStatus,
    error: str | None = None,
) -> None:
    """Record a user's image, unless their key moved to another Daytona project meanwhile."""
    async with db.begin() as connection:
        await connection.execute(
            update(UserAccount)
            .where(
                UserAccount.user_id == user_id,
                UserAccount.daytona_project_id == daytona_project_id,
            )
            .values(
                image_name=name,
                image_id=image_id,
                image_status=status,
                image_error=error,
                updated_at=func.now(),
            )
        )


async def delete_user_keys(db: SessionFactory, user_id: str) -> tuple[int, list[HeldSandbox]]:
    """Erase everything a user saved. Return how many providers went, and their sandboxes."""
    async with db.begin() as connection:
        providers = list(
            await connection.scalars(
                select(LLMProvider.id)
                .where(LLMProvider.owner_user_id == user_id)
                .order_by(LLMProvider.id)
                .with_for_update()
            )
        )
        account, sessions = await _lock_idle_account(connection, user_id)
        held = _unlink_all(sessions)
        await connection.execute(delete(LLMProvider).where(LLMProvider.id.in_(providers)))
        if account is not None:
            await connection.delete(account)
    return len(providers), held
