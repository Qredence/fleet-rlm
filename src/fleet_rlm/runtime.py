"""The clients and shared state that the application builds at startup."""

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from uuid import UUID

if TYPE_CHECKING:
    from fleet_rlm.turn.live import LiveRun

import dspy

from fleet_rlm import db as store
from fleet_rlm.config import Settings
from fleet_rlm.llm.factory import drain_pending_lm_closes
from fleet_rlm.sandbox.daytona import AsyncDaytona
from fleet_rlm.skills.registry import SkillRegistry
from fleet_rlm.storage import ObjectStorage


@dataclass
class Services:
    """What an operator command needs to release a session without running the application."""

    settings: Settings
    sessionmaker: store.SessionFactory
    daytona: AsyncDaytona
    storage: ObjectStorage


@dataclass
class Runtime(Services):
    skills: SkillRegistry
    lm: dspy.BaseLM
    sub_lm: dspy.BaseLM
    decision_lm: dspy.BaseLM
    turn_semaphore: asyncio.Semaphore
    mlflow_experiment_id: str | None = None
    mlflow_optimization_experiment_id: str | None = None
    tracking_pending: bool = False
    active_runs: dict[UUID, LiveRun] = field(default_factory=dict)
    run_tasks: set[asyncio.Task[None]] = field(default_factory=set)

    async def close_runs(self) -> None:
        for live in tuple(self.active_runs.values()):
            if live.turn.worker and not live.turn.finalizing:
                live.turn.worker.cancel()
        await asyncio.gather(*tuple(self.run_tasks), return_exceptions=True)

    optimizations: set[asyncio.Task[None]] = field(default_factory=set)
    _orphan_workers: set[asyncio.Future[Any]] = field(default_factory=set, repr=False)
    memory_semaphore: asyncio.Semaphore = field(init=False)

    def __post_init__(self) -> None:
        self.memory_semaphore = asyncio.Semaphore(
            min(4, self.settings.max_concurrent_turns_per_worker)
        )

    @property
    def orphaned_turn_workers(self) -> int:
        return len(self._orphan_workers)

    def track_orphaned_worker(self, worker: asyncio.Future[Any]) -> int:
        """Track a turn worker thread that outlived its cancellation grace period."""
        self._orphan_workers.add(worker)
        worker.add_done_callback(self._orphan_workers.discard)
        return len(self._orphan_workers)

    async def drain_orphaned_workers(self, timeout: float) -> None:
        """Wait briefly on shutdown so orphaned workers and deferred LM closes settle."""
        if timeout <= 0:
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        pending = tuple(self._orphan_workers)
        if pending:
            await asyncio.wait(pending, timeout=timeout)
        else:
            await asyncio.sleep(0)
        remaining = deadline - loop.time()
        if remaining > 0:
            await drain_pending_lm_closes(remaining)

    @property
    def tracing_enabled(self) -> bool:
        return bool(self.settings.mlflow_tracking_uri) and not self.tracking_pending
