"""The clients and shared state that the application builds at startup."""

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import gettempdir
from typing import Any
from uuid import UUID

import dspy

from . import chatgpt_plan
from . import db as store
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
    optimized_program_state: dict[str, Any] | None
    mlflow_experiment_id: str | None = None
    mlflow_optimization_experiment_id: str | None = None
    tracking_pending: bool = False
    chatgpt: chatgpt_plan.ChatGPTPlan | None = None
    artifact_cache_dir: Path = field(
        default_factory=lambda: Path(gettempdir()) / "fleet-rlm-artifacts"
    )
    rlm_state_cache: dict[str, dict[str, Any]] = field(default_factory=dict)
    optimization_tasks: dict[UUID, asyncio.Task[None]] = field(default_factory=dict)
    optimization_procs: dict[UUID, Any] = field(default_factory=dict)
    optimization_cancel_events: dict[UUID, asyncio.Event] = field(default_factory=dict)
    shutdown_event: asyncio.Event = field(default_factory=asyncio.Event)
    memory_semaphore: asyncio.Semaphore = field(init=False)

    def __post_init__(self) -> None:
        self.memory_semaphore = asyncio.Semaphore(
            min(4, self.settings.max_concurrent_turns_per_worker)
        )

    @property
    def tracing_enabled(self) -> bool:
        return bool(self.settings.mlflow_tracking_uri) and not self.tracking_pending
