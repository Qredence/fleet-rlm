"""The clients and shared state that the application builds at startup."""

import asyncio
from dataclasses import dataclass, field

import dspy

from . import db as store
from .auth import NeonAuthVerifier
from .config import Settings
from .interpreter import AsyncDaytona
from .skills import SkillRegistry
from .storage import ObjectStorage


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
    auth_verifier: NeonAuthVerifier | None = None
    optimizations: set[asyncio.Task[None]] = field(default_factory=set)
    memory_semaphore: asyncio.Semaphore = field(init=False)

    def __post_init__(self) -> None:
        self.memory_semaphore = asyncio.Semaphore(
            min(4, self.settings.max_concurrent_turns_per_worker)
        )

    @property
    def tracing_enabled(self) -> bool:
        return bool(self.settings.mlflow_tracking_uri) and not self.tracking_pending
