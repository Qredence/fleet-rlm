"""Optimization runs. The caller owns the transaction."""

from datetime import timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from fleet_rlm.db.core import on_conflict
from fleet_rlm.db.models import (
    OPTIMIZATION_LOCK_INDEX,
    JsonObject,
    OptimizationBusyError,
    OptimizationRun,
    ProgramName,
    TerminalStatus,
)
from fleet_rlm.db.sessions import transcript_value

_SILENCE = timedelta(minutes=1)


async def start_optimization(session: AsyncSession, run: OptimizationRun) -> UUID:
    """Admit one run at a time. A run whose process went silent no longer counts."""
    await fail_silent_optimizations(session)
    session.add(run)
    with on_conflict(
        OPTIMIZATION_LOCK_INDEX, OptimizationBusyError("Another optimization is running")
    ):
        await session.flush()
    return run.id


async def fail_silent_optimizations(session: AsyncSession) -> None:
    await session.execute(
        update(OptimizationRun)
        .where(
            OptimizationRun.status == "running",
            OptimizationRun.heartbeat_at < func.now() - _SILENCE,
        )
        .values(status="failed", error="The optimizer stopped answering", finished_at=func.now())
    )


async def _update_running(session: AsyncSession, run_id: UUID, **values: Any) -> bool:
    updated = await session.scalar(
        update(OptimizationRun)
        .where(OptimizationRun.id == run_id, OptimizationRun.status == "running")
        .values(heartbeat_at=func.now(), **values)
        .returning(OptimizationRun.id)
    )
    return updated is not None


async def save_optimization_progress(
    session: AsyncSession, run_id: UUID, progress: JsonObject
) -> bool:
    """False means the run was cancelled, so its process must stop."""
    return await _update_running(session, run_id, progress=progress)


async def finish_optimization(
    session: AsyncSession, run_id: UUID, status: TerminalStatus, **outcome: Any
) -> bool:
    """Close a running run. A cancelled run keeps its status, whatever its process reports."""
    return await _update_running(
        session, run_id, status=status, finished_at=func.now(), **transcript_value(outcome)
    )


async def active_versions(
    session: AsyncSession, *programs: ProgramName
) -> dict[ProgramName, JsonObject | None]:
    """The state of each version in use. A program without one runs Fleet's default."""
    rows = await session.execute(
        select(OptimizationRun.program, OptimizationRun.state).where(
            OptimizationRun.active, OptimizationRun.program.in_(programs)
        )
    )
    return {row.program: row.state for row in rows}


async def use_version(session: AsyncSession, program: ProgramName, run_id: UUID | None) -> bool:
    """Make chats use the version a run produced, or Fleet's default without one."""
    await session.execute(
        update(OptimizationRun)
        .where(OptimizationRun.program == program, OptimizationRun.active)
        .values(active=False)
    )
    if run_id is None:
        return True
    used = await session.scalar(
        update(OptimizationRun)
        .where(
            OptimizationRun.id == run_id,
            OptimizationRun.program == program,
            OptimizationRun.status == "completed",
            OptimizationRun.state.is_not(None),
        )
        .values(active=True)
        .returning(OptimizationRun.id)
    )
    return used is not None
