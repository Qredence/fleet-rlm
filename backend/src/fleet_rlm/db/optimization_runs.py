"""Optimization runs. The caller owns the transaction."""

from datetime import timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .core import on_conflict
from .models import (
    OPTIMIZATION_LOCK_INDEX,
    JsonObject,
    OptimizationBusyError,
    OptimizationRun,
    ProgramName,
    TerminalStatus,
)
from .sessions import transcript_value

_SILENCE = timedelta(minutes=5)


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


async def active_version(session: AsyncSession, program: ProgramName) -> JsonObject | None:
    """The state of the version in use, or None for Fleet's default."""
    return await session.scalar(
        select(OptimizationRun.state).where(
            OptimizationRun.program == program, OptimizationRun.active
        )
    )
