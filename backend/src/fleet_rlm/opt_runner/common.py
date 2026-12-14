"""Shared optimization runtime types, paths and MLflow links."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal, Protocol
from uuid import UUID

import dspy
from pydantic import Field

from .. import db as store
from .. import llm_registry, opt_datasets
from ..config import Settings
from ..opt_spec import (
    JobOptions,
    OptimizationTarget,
    RoleName,
)
from ..skills import SkillRegistry, _bundled_skills_dir
from ..storage import (
    ObjectStorage,
)
from ..tracing import experiment_link

type OptimizationBranchMode = Literal[
    "auto_neon", "configured_branch", "custom_branch", "direct_readonly"
]
type DatasetStorageBackend = Literal["builtin", "neon", "daytona_volume"]


class OptimizationRuntimeLike(Protocol):
    settings: Settings
    sessionmaker: store.SessionFactory
    daytona: Any
    volume_daytona: Any
    storage: ObjectStorage
    skills: SkillRegistry
    sub_lm: dspy.BaseLM
    decision_lm: dspy.BaseLM
    optimized_program_state: dict[str, Any] | None
    mlflow_experiment_id: str | None
    mlflow_optimization_experiment_id: str | None
    artifact_cache_dir: Path
    rlm_state_cache: dict[str, dict[str, Any]]
    optimization_tasks: dict[UUID, asyncio.Task[None]]
    optimization_procs: dict[UUID, Any]
    optimization_cancel_events: dict[UUID, asyncio.Event]
    shutdown_event: asyncio.Event


class ResolvedRoleCredential(llm_registry.RoleModelConfig):
    provider_id: UUID | None = None

    def to_credentials_payload(self) -> dict[str, Any]:
        return self.model_dump(exclude={"provider_id"}, exclude_none=True)

    def to_provenance(self) -> dict[str, Any]:
        """Non-secret metadata safe to persist in config_json."""
        return {
            **({"reasoning_effort": self.reasoning_effort} if self.reasoning_effort else {}),
            "provider_id": str(self.provider_id) if self.provider_id is not None else None,
            "provider_name": self.provider_name,
            "dialect": self.dialect,
            "api_mode": self.api_mode,
            "model": self.model,
        }


class JobRunSpec(JobOptions, frozen=True):
    target: store.OptimizationJobTarget
    comparison_candidate: Path | None = None
    search_report: Mapping[str, Any] | None = Field(default=None, repr=False)
    role_credentials: Mapping[RoleName, ResolvedRoleCredential] = Field(default_factory=dict)
    decision_provider_id: UUID | None = None
    memory_id: UUID | None = None
    evaluation: Mapping[str, Any] = Field(default_factory=dict, repr=False)


def memory_workflow() -> Path:
    return _bundled_skills_dir() / "workflows" / "evaluate-memory"


def resolve_eval_datasets_dir(settings: Settings) -> Path:
    configured = settings.eval_datasets_dir
    if configured.is_absolute() or configured.is_dir():
        return configured.resolve()
    candidate = opt_datasets.BACKEND_ROOT / configured
    if candidate.is_dir():
        return candidate.resolve()
    packaged = Path(__file__).parent.with_name("eval_datasets")
    if configured == Path("eval_datasets") and packaged.is_dir():
        return packaged
    return configured


def resolve_skills_dir(settings: Settings) -> Path:
    configured = settings.skills_dir
    if configured.is_absolute() or configured.is_dir():
        return configured.resolve()
    candidate = opt_datasets.BACKEND_ROOT / configured
    return candidate.resolve() if candidate.is_dir() else configured


def coerce_target(value: str) -> OptimizationTarget:
    if value in opt_datasets.VALID_OPT_TARGETS:
        return value
    raise ValueError(f"Unsupported optimization target: {value!r}")


def env_path_for_target(settings: Settings, target: OptimizationTarget) -> str | None:
    path = {
        "rlm": settings.optimized_program_path,
        "skills": settings.skill_selector_path,
        "memory": settings.memory_gate_path,
    }[target]
    return str(path) if path else None


def optimization_experiment(settings: Settings) -> str:
    return f"{settings.mlflow_experiment}-optimization"


def mlflow_run_url(
    runtime: OptimizationRuntimeLike,
    experiment_name: str | None,
    run_id: str | None,
) -> str | None:
    """Return an MLflow UI run URL only when tracking URI and matching experiment ID are known."""
    tracking_uri = runtime.settings.mlflow_tracking_uri
    experiments = {
        runtime.settings.mlflow_experiment: runtime.mlflow_experiment_id,
        optimization_experiment(runtime.settings): runtime.mlflow_optimization_experiment_id,
    }
    exp_id = experiments.get(experiment_name or runtime.settings.mlflow_experiment)
    return experiment_link(tracking_uri, exp_id, "runs/", run_id or None)


# Job admission


class JobAdmissionError(ValueError):
    """A job could not be admitted with the requested dataset or database."""

    def __init__(self, message: str, *, not_found: bool = False) -> None:
        super().__init__(message)
        self.not_found = not_found
