"""Engine creation, schema checks and shared locking helpers."""

import asyncio
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID

from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from ..config import Settings
from .models import (
    SESSION_WRITE_LOCK,
    Run,
    Session,
    SessionFactory,
    SessionNotFoundError,
    TurnConflictError,
)


def create_db(settings: Settings) -> tuple[AsyncEngine, SessionFactory]:
    engine = create_async_engine(
        settings.database_url,
        connect_args={"prepare_threshold": None},
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_pre_ping=True,
        pool_recycle=settings.db_pool_recycle_seconds,
        hide_parameters=True,
    )
    return engine, async_sessionmaker(engine, expire_on_commit=False)


def alembic_config_path() -> Path:
    """The packaged alembic.ini in a wheel, or backend/alembic.ini in a checkout."""
    config_path = Path(__file__).parent.with_name("alembic.ini")
    if not config_path.is_file():
        config_path = Path(__file__).resolve().parents[3] / "alembic.ini"
    return config_path


def _schema_heads() -> tuple[Path, set[str]]:
    config_path = alembic_config_path()
    scripts = ScriptDirectory.from_config(Config(str(config_path)))
    return config_path, set(scripts.get_heads())


async def check_schema_revision(engine: AsyncEngine) -> None:
    config_path, expected = await asyncio.to_thread(_schema_heads)
    async with engine.connect() as connection:
        current = set(
            await connection.run_sync(
                lambda conn: MigrationContext.configure(conn).get_current_heads()
            )
        )
    if current != expected:
        installed = ", ".join(sorted(current)) or "none"
        required = ", ".join(sorted(expected))
        raise RuntimeError(
            f"Database schema is incompatible (current: {installed}; expected: {required}). "
            "If the database is behind, apply the pending migrations using the backend's "
            "database settings (load the same .env file if used). Confirm "
            "FLEET_DATABASE_DIRECT_URL targets the database used by FLEET_DATABASE_URL. "
            f"Use the Alembic configuration at {config_path}. "
            "If the database is newer, run a Fleet-RLM version that supports its revision."
        )


@contextmanager
def _on_conflict(constraint: str, error: Exception):
    """Translate only the named unique violation, including failures at commit."""
    try:
        yield
    except IntegrityError as exc:
        if getattr(getattr(exc.orig, "diag", None), "constraint_name", None) == constraint:
            raise error from exc
        raise


async def _lock_session(connection: AsyncSession, session_id: UUID) -> Session:
    session = await connection.get(Session, session_id, with_for_update=SESSION_WRITE_LOCK)
    if session is None or session.deleting:
        raise SessionNotFoundError(session_id)
    return session


async def _require_active_root(connection: AsyncSession, session_id: UUID, run_id: UUID) -> None:
    owner = await connection.get(Run, run_id)
    if (
        owner is None
        or owner.session_id != session_id
        or owner.parent_run_id is not None
        or owner.status != "running"
    ):
        raise TurnConflictError("Workspace allocation no longer belongs to an active turn")


def _completed_turns(session_id: UUID):
    return (
        Run.session_id == session_id,
        Run.parent_run_id.is_(None),
        Run.status == "completed",
        Run.answer.is_not(None),
    )
