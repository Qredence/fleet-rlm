"""Shared optimizer settings, credentials, progress and report helpers."""

import json
import logging
import os
import re
import threading
import time
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast, get_args

import mlflow
import mlflow.dspy
from mlflow.environment_variables import (
    MLFLOW_HTTP_REQUEST_MAX_RETRIES,
    MLFLOW_HTTP_REQUEST_TIMEOUT,
)

from .. import llm
from ..config import Settings, psycopg_url, scrub_secrets
from ..datasets import same_db_endpoint
from ..llm import RoleModelConfig
from ..opt_spec import OptimizationTarget, RoleName, WorkerSpec
from ..storage import write_private_file
from ..tracing import record, telemetry_operation

_LOG = logging.getLogger(__name__)


DEFAULT_OUTPUTS: dict[OptimizationTarget, Path] = {
    "rlm": Path("artifacts/rlm_program.json"),
    "skills": Path("artifacts/skill_selector.json"),
    "memory": Path("artifacts/memory_gate.json"),
}
DEFAULT_MAX_METRIC_CALLS = 80
DEFAULT_HOLDOUT_REPEATS = 3

_VALID_ROLE_NAMES = get_args(RoleName.__value__)


def _warn_if_permissive(path: Path, label: str) -> None:
    if os.name != "posix":
        return
    try:
        mode = path.stat().st_mode & 0o777
    except OSError:
        # The read reports access and file errors; this check is advisory.
        return
    if mode & 0o077:
        _LOG.warning("%s file %s has permissive mode %04o; expected 0600", label, path, mode)


def _read_database_url_file(path: Path) -> str:
    if not path.is_file():
        raise FileNotFoundError(f"Database URL file not found: {path}")
    _warn_if_permissive(path, "Database URL")
    value = path.read_text(encoding="utf-8").strip()
    if not value:
        raise ValueError(f"Database URL file is empty: {path}")
    return value


def load_role_credentials(path: Path) -> dict[RoleName, RoleModelConfig]:
    """Load per-role LLM credentials from a private JSON file."""
    if not path.is_file():
        raise FileNotFoundError(f"Credentials file not found: {path}")
    _warn_if_permissive(path, "Credentials")

    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise ValueError("Credentials file must contain a JSON object mapping role names to specs")

    configs: dict[RoleName, RoleModelConfig] = {}
    for role_key, entry in raw.items():
        if role_key not in _VALID_ROLE_NAMES:
            raise ValueError(
                f"Unknown role {role_key!r} in credentials file "
                f"(expected one of {sorted(_VALID_ROLE_NAMES)})"
            )
        if entry is None:
            continue
        configs[cast(RoleName, role_key)] = RoleModelConfig.model_validate(entry)
    return configs


class DatabaseSafetyError(ValueError):
    """Raised when an optimization run targets the configured primary database."""


@dataclass(frozen=True, slots=True)
class OptimizationResult:
    target: OptimizationTarget
    output_path: Path
    saved: bool
    baseline_score: float | None
    optimized_score: float | None
    train_size: int
    holdout_size: int
    val_size: int = 0
    reminder: str | None = None
    mlflow_run_id: str | None = None
    report: dict[str, Any] = field(default_factory=dict)


class ProgressEmitter:
    """Thread-safe JSONL writer for live UI progress tracking with cumulative stage timeline."""

    def __init__(
        self,
        path: Path | None,
        *,
        extra_secrets: Sequence[str] = (),
    ) -> None:
        self._path = path
        self.enabled = path is not None
        self._lock = threading.Lock()
        self._extra_secrets: list[str] = [s for s in extra_secrets if s]
        self._timeline: list[dict[str, Any]] = []
        self._stage_start = 0.0
        self._last_baseline_score: float | None = None
        self._last_best_score: float | None = None
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)

    def add_secrets(self, secrets: Sequence[str]) -> None:
        with self._lock:
            self._extra_secrets.extend(
                secret for secret in secrets if secret and secret not in self._extra_secrets
            )

    def scrub[T](self, value: T) -> T:
        return scrub_secrets(value, self._extra_secrets)

    def _update_timeline_locked(
        self,
        stage: str,
        label: str,
        status: Literal["running", "completed", "failed", "cancelled"],
        now_iso: str,
        now_mono: float,
    ) -> list[dict[str, Any]]:
        terminal = next(
            (name for name in ("cancelled", "failed", "completed") if name in (stage, status)), None
        )
        current = self._timeline[-1] if self._timeline else None
        if current and current["status"] == "running":
            current["duration_seconds"] = round(max(0.0, now_mono - self._stage_start), 3)
            if terminal or current["stage"] != stage:
                current.update(status=terminal or "completed", finished_at=now_iso)
            else:
                current["label"] = label

        if not current or (not terminal and current["stage"] != stage):
            self._stage_start = now_mono
            self._timeline.append(
                {
                    "stage": stage,
                    "label": label,
                    "status": terminal or "running",
                    "started_at": now_iso,
                    "finished_at": now_iso if terminal else None,
                    "duration_seconds": 0.0,
                }
            )
        return self._timeline

    def emit(
        self,
        stage: str,
        label: str,
        *,
        status: Literal["running", "completed", "failed", "cancelled"] = "running",
        completed: int | None = None,
        total: int | None = None,
        baseline_score: float | None = None,
        best_score: float | None = None,
        message: str | None = None,
    ) -> None:
        if self._path is None:
            return
        with self._lock:
            now_iso = datetime.now(UTC).isoformat()
            now_mono = time.monotonic()
            if baseline_score is not None:
                self._last_baseline_score = baseline_score
            if best_score is not None:
                self._last_best_score = best_score
            stage_timeline = self._update_timeline_locked(stage, label, status, now_iso, now_mono)
            payload = {
                "stage": stage,
                "label": label,
                "status": status,
                "completed": completed,
                "total": total,
                "baseline_score": self._last_baseline_score,
                "best_score": self._last_best_score,
                "message": self.scrub(message),
                "stage_timeline": stage_timeline,
                "ts": now_iso,
            }
            line = json.dumps(payload, default=str) + "\n"
            with self._path.open("a", encoding="utf-8") as handle:
                handle.write(line)


def guard_database_url(
    database_url: str | None,
    settings: Settings,
    *,
    allow_direct: bool = False,
) -> str | None:
    """Guard supplied credentials even when fixture workers do not need them."""
    if database_url is None:
        return None
    normalized = psycopg_url(database_url)
    if not allow_direct and same_db_endpoint(normalized, settings):
        raise DatabaseSafetyError(
            "Refusing to run optimization against configured database_url/database_direct_url. "
            "Pass an ephemeral Neon branch URL or --allow-direct to override."
        )
    return normalized


@dataclass(frozen=True, slots=True)
class WorkerRun:
    """A validated job with the settings, credentials and progress log it runs with."""

    spec: WorkerSpec
    settings: Settings
    progress: ProgressEmitter
    database_url: str | None
    role_models: Mapping[RoleName, RoleModelConfig]

    @property
    def output_path(self) -> Path:
        return self.spec.output or DEFAULT_OUTPUTS[self.spec.target]

    def route(self, role: RoleName, model: str) -> dict[str, Any]:
        """Describe the model behind a role. Only public routing metadata may be reported."""
        credential = self.role_models.get(role)
        prefix = re.match(r"^([^:/]+)[:/]", model.strip())
        return self.progress.scrub(
            {
                "dialect": (credential.dialect if credential else None)
                or (prefix[1].lower() if prefix else None),
                "model": model.strip(),
                "provider_name": credential.provider_name if credential else None,
            }
        )


def prepare_run(spec: WorkerSpec, settings: Settings, progress: ProgressEmitter) -> WorkerRun:
    """Read the job's private files, and refuse the primary database before any work."""
    database_url = (
        _read_database_url_file(spec.database_url_file)
        if spec.database_url_file
        else spec.database_url
    )
    role_models = load_role_credentials(spec.credentials_file) if spec.credentials_file else {}
    progress.add_secrets(llm.optimizer_secrets(settings, database_url, role_models))
    database_url = guard_database_url(
        database_url, settings, allow_direct=spec.allow_direct and spec.dataset is not None
    )
    return WorkerRun(spec, settings, progress, database_url, role_models)


def write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_private_file(path, (json.dumps(payload, indent=2, default=str) + "\n").encode())


@contextmanager
def mlflow_tracking(
    settings: Settings, target: OptimizationTarget | Literal["skill_revision"]
) -> Generator[str | None]:
    """Yield the ID of the MLflow run that covers this block, or None when MLflow can't keep one."""
    active = None
    if settings.mlflow_tracking_uri:
        with telemetry_operation("start run"):
            MLFLOW_HTTP_REQUEST_TIMEOUT.set(10)
            MLFLOW_HTTP_REQUEST_MAX_RETRIES.set(1)
            mlflow.set_tracking_uri(settings.mlflow_tracking_uri)
            mlflow.set_experiment(settings.mlflow_experiment)
            active = mlflow.start_run(run_name=f"optimize-{target}")
            mlflow.dspy.autolog(log_compiles=True, log_evals=True, log_traces_from_compile=True)
    if active is None:
        yield None
        return
    status = "FAILED"
    try:
        yield active.info.run_id
        status = "FINISHED"
    finally:
        record(mlflow.dspy.autolog, disable=True)
        record(mlflow.end_run, status)


@dataclass(frozen=True, slots=True)
class Outcome:
    """A finished target with what MLflow and the last progress event say about it."""

    result: OptimizationResult
    params: dict[str, Any]
    metrics: Mapping[str, float | None]
    message: str | None = None
    label: str = "Optimization complete"


def run_tracked(run: WorkerRun, work: Callable[[str | None], Outcome]) -> OptimizationResult:
    """Do the work in one MLflow run, then record its report before announcing completion."""
    log_dir = run.spec.log_dir
    with mlflow_tracking(run.settings, run.spec.target) as run_id:
        outcome = work(run_id)
        result = outcome.result
        report = json.dumps(result.report, indent=2, default=str) + "\n"
        if log_dir is not None:
            log_dir.mkdir(parents=True, exist_ok=True)
            (log_dir / "report.json").write_text(report, encoding="utf-8")
        if run_id is not None:
            with telemetry_operation("report"):
                mlflow.log_text(report, "report.json")
                mlflow.log_params(outcome.params)
                mlflow.log_metrics(
                    {name: value for name, value in outcome.metrics.items() if value is not None}
                )
                if result.saved:
                    mlflow.log_artifact(str(result.output_path))
    run.progress.emit(
        "completed",
        outcome.label,
        status="completed",
        baseline_score=result.baseline_score,
        best_score=result.optimized_score,
        message=outcome.message,
    )
    return result


def file_worker_settings() -> Settings:
    """Prevent serving credentials from leaking in through .env or inherited variables."""
    disabled = "postgresql+psycopg://disabled.invalid/unused"
    return Settings(
        database_url=disabled, database_direct_url=disabled, optimization_database_url=None
    )
