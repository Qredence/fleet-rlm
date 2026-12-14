"""Optimization job admission: dataset, branch, incumbent and candidate."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from uuid import UUID

from pydantic import SecretStr

from .. import db as store
from .. import llm_registry, opt_datasets
from ..config import Settings
from ..opt_spec import (
    OptimizationTarget,
    RlmIncumbent,
)
from ..storage import (
    StorageError,
)
from .artifacts import _resolve_rlm_incumbent
from .cache import builtin_dataset_path, materialize_artifact
from .common import (
    JobAdmissionError,
    JobRunSpec,
    OptimizationBranchMode,
    OptimizationRuntimeLike,
    optimization_experiment,
)
from .supervisor import supervise_optimization_job

_LOG = logging.getLogger(__name__)
SKILL_REVISION_BENCHMARK = "route-skill-revision"


async def _admission_incumbent(
    runtime: OptimizationRuntimeLike, spec: JobRunSpec
) -> RlmIncumbent | None:
    if spec.target != "rlm" or spec.program_kind != "rlm":
        return None
    try:
        return await _resolve_rlm_incumbent(runtime)
    except Exception as error:
        _LOG.warning("Could not verify the serving RLM for admission (%s)", type(error).__name__)
        raise JobAdmissionError("The serving RLM could not be verified") from error


async def _comparison_candidate(
    runtime: OptimizationRuntimeLike,
    job_id: UUID | None,
    incumbent: RlmIncumbent | None,
    *,
    dataset_name: str,
    config: Mapping[str, Any],
) -> tuple[Path | None, Mapping[str, Any] | None]:
    if job_id is None:
        return None, None
    job = await store.get_optimization_job(runtime.sessionmaker, job_id)
    if job is None:
        raise JobAdmissionError("Search run not found", not_found=True)
    report = job.report_json or {}
    if (
        job.target != "rlm"
        or job.status != "completed"
        or job.dataset_name != dataset_name
        or report.get("evaluation_mode") != "search"
        or not job.artifact_object_key
        or not job.artifact_sha256
        or job.artifact_size_bytes is None
        or report.get("candidate_sha256") != job.artifact_sha256
    ):
        raise JobAdmissionError("Select a completed search with a saved candidate for this dataset")
    if incumbent is None or report.get("rlm_incumbent") != incumbent.identity.model_dump(
        mode="json"
    ):
        raise JobAdmissionError(
            "The search candidate used a different incumbent. Run a fresh search."
        )
    original = job.config_json or {}
    for key in (
        "seed",
        "num_threads",
        "holdout_repeats",
        "disable_cache",
        "local_interpreter",
        "daytona_exec_timeout_seconds",
        "llm_model",
        "sub_llm_model",
        "models",
    ):
        if original.get(key) != config.get(key):
            raise JobAdmissionError(f"Search setting {key} has changed. Run a fresh search.")
    if not (report.get("provenance") or {}).get("search_binding"):
        raise JobAdmissionError("Search lacks frozen settings. Run a fresh search.")
    try:
        candidate = await materialize_artifact(
            runtime,
            object_key=job.artifact_object_key,
            sha256=job.artifact_sha256,
            size_bytes=job.artifact_size_bytes,
        )
    except (OSError, StorageError) as error:
        _LOG.warning(
            "Could not verify the search candidate for %s (%s)", job_id, type(error).__name__
        )
        raise JobAdmissionError(
            "The search candidate could not be retrieved or verified"
        ) from error
    return candidate.absolute(), report


@dataclass(frozen=True, slots=True)
class _JobDataset:
    source: store.OptimizationDatasetSource
    name: str
    path: Path | None = None
    record: store.OptimizationDataset | None = None


def _select_builtin_job_dataset(
    target: OptimizationTarget, path: Path, *, explicit: bool
) -> _JobDataset:
    if path.is_file():
        return _JobDataset("builtin", path.name, path=path)
    if explicit:
        raise JobAdmissionError("Built-in dataset file not found", not_found=True)
    if target != "rlm":
        raise JobAdmissionError(f"Default dataset {path.name} is missing")
    return _JobDataset("db", "Past Completed Neon Runs")


async def _resolve_job_dataset(
    runtime: OptimizationRuntimeLike, target: OptimizationTarget, requested: str | None
) -> _JobDataset:
    if requested == "db":
        if target != "rlm":
            raise JobAdmissionError(f"Target '{target}' requires a labeled JSONL dataset")
        return _JobDataset("db", "Past Completed Neon Runs")

    builtin_id = f"builtin:{target}" if requested is None else requested
    if (builtin := builtin_dataset_path(runtime.settings, builtin_id)) is not None:
        ds_target, path = builtin
        if ds_target != target:
            raise JobAdmissionError(f"Dataset '{requested}' is for target '{ds_target}'")
        dataset = _select_builtin_job_dataset(target, path, explicit=requested is not None)
        if builtin_id == opt_datasets.CHALLENGE_DATASET_ID:
            return replace(dataset, name=opt_datasets.CHALLENGE_DATASET_NAME)
        return dataset

    assert requested is not None  # every target has a built-in identifier
    try:
        dataset_id = UUID(requested)
    except ValueError as error:
        raise JobAdmissionError("Dataset not found", not_found=True) from error
    dataset = await store.get_optimization_dataset(runtime.sessionmaker, dataset_id)
    if dataset is None:
        raise JobAdmissionError("Dataset not found", not_found=True)
    if dataset.target != target:
        raise JobAdmissionError(f"Dataset '{dataset.name}' is for target '{dataset.target}'")
    return _JobDataset("custom", dataset.name, record=dataset)


def _default_branch_mode(
    custom_url: str, *, auto_ready: bool, configured_url: str
) -> OptimizationBranchMode:
    if custom_url:
        return "custom_branch"
    if auto_ready:
        return "auto_neon"
    if configured_url:
        return "configured_branch"
    raise JobAdmissionError(
        "Configure FLEET_OPTIMIZATION_DATABASE_URL, Neon auto-branching, "
        "or supply a custom branch URL."
    )


async def _resolve_job_branch(
    settings: Settings,
    mode: OptimizationBranchMode | None,
    custom_url: str,
    requires_database: bool,
    *,
    allow_direct_opt_in: bool,
) -> tuple[OptimizationBranchMode | None, str | None]:
    if (
        not requires_database
        and not custom_url
        and mode not in ("custom_branch", "direct_readonly")
    ):
        return None, None
    auto_ready = bool(
        settings.neon_api_key
        and settings.neon_api_key.get_secret_value()
        and settings.neon_project_id
    )
    configured = settings.optimization_database_url
    configured_url = configured.get_secret_value() if configured is not None else ""
    mode = mode or _default_branch_mode(
        custom_url, auto_ready=auto_ready, configured_url=configured_url
    )
    if mode == "auto_neon" and requires_database:
        if not auto_ready:
            raise JobAdmissionError(
                "Auto ephemeral Neon branch requires FLEET_NEON_API_KEY and FLEET_NEON_PROJECT_ID"
            )
        return mode, settings.database_direct_url

    if mode == "direct_readonly":
        if requires_database or not allow_direct_opt_in:
            raise JobAdmissionError(
                "Direct DB mode requires allow_direct_opt_in=true and a read-only JSONL evaluation"
            )
        return None, None

    if mode == "configured_branch":
        if not configured_url:
            raise JobAdmissionError("FLEET_OPTIMIZATION_DATABASE_URL is not configured")
        url = configured_url
        primary_message = (
            "FLEET_OPTIMIZATION_DATABASE_URL points to the primary serving database; "
            "use an isolated branch"
        )
    else:
        if not custom_url:
            raise JobAdmissionError("Supply custom_database_url when branch_mode is custom_branch")
        url = await asyncio.to_thread(
            llm_registry.validate_database_url,
            custom_url,
            allow_private=settings.allow_private_llm_endpoints,
        )
        primary_message = (
            "Custom database URL matches the primary serving database; "
            "pass an isolated Neon branch URL"
        )

    if opt_datasets.same_db_endpoint(url, settings):
        raise JobAdmissionError(primary_message)
    return (mode, url) if requires_database else (None, None)


def _job_config_snapshot(
    spec: JobRunSpec, effective: Settings, mode: OptimizationBranchMode | None
) -> dict[str, Any]:
    is_rlm = spec.target == "rlm"
    models = {role: credential.model for role, credential in spec.role_credentials.items()}
    snapshot: dict[str, Any] = {
        "program_kind": spec.program_kind if is_rlm else None,
        "rlm_experiment": spec.rlm_experiment if is_rlm else None,
        "gepa_component_selector": spec.gepa_component_selector if is_rlm else None,
        "comparison_job_id": str(spec.comparison_job_id) if spec.comparison_job_id else None,
        "branch_mode": mode,
        "train_ratio": spec.train_ratio,
        "val_ratio": spec.val_ratio,
        "seed": spec.seed,
        "auto": spec.auto,
        "max_metric_calls": spec.max_metric_calls if is_rlm and spec.auto is None else None,
        "num_threads": spec.num_threads if is_rlm else None,
        "daytona_exec_timeout_seconds": effective.daytona_exec_timeout_seconds,
        "holdout_repeats": spec.holdout_repeats if is_rlm else None,
        "disable_cache": spec.disable_cache if is_rlm else None,
        "local_interpreter": spec.local_interpreter if is_rlm else None,
        "force": spec.force,
        "llm_model": models.get("root_lm", effective.llm_model),
        "sub_llm_model": models.get("sub_lm", effective.sub_llm_model),
        "decision_model": models.get("decision_lm", effective.decision_model),
    }
    if spec.role_credentials:
        snapshot["models"] = {
            role: credential.to_provenance() for role, credential in spec.role_credentials.items()
        }
    return snapshot


async def admit_optimization_job(
    runtime: OptimizationRuntimeLike,
    spec: JobRunSpec,
    *,
    effective: Settings,
    dataset_id: str | None,
    branch_mode: OptimizationBranchMode | None,
    custom_database_url: SecretStr | None,
    allow_direct_opt_in: bool,
) -> store.OptimizationJob:
    """Admit one durable job before registering its local supervisor."""
    if spec.target == "skill_revision":
        dataset = _JobDataset("builtin", SKILL_REVISION_BENCHMARK)
        mode = url = None
    else:
        dataset = (
            _JobDataset("builtin", str(spec.evaluation["benchmark"]))
            if spec.target == "procedure_memory"
            else await _resolve_job_dataset(runtime, spec.target, dataset_id)
        )
        custom_url = custom_database_url.get_secret_value().strip() if custom_database_url else ""
        requires_database = dataset.source == "db" or spec.target == "procedure_memory"
        try:
            mode, url = await _resolve_job_branch(
                runtime.settings,
                branch_mode,
                custom_url,
                requires_database,
                allow_direct_opt_in=allow_direct_opt_in,
            )
        except llm_registry.EndpointValidationError as error:
            raise JobAdmissionError(str(error)) from error
    config_snapshot = _job_config_snapshot(spec, effective, mode)
    incumbent = await _admission_incumbent(runtime, spec)
    candidate, search_report = await _comparison_candidate(
        runtime,
        spec.comparison_job_id,
        incumbent,
        config=config_snapshot,
        dataset_name=dataset.name,
    )
    spec = spec.model_copy(
        update={"comparison_candidate": candidate, "search_report": search_report}
    )
    if incumbent is not None:
        config_snapshot["rlm_incumbent"] = incumbent.identity.model_dump(mode="json")
    if spec.memory_id is not None:
        config_snapshot["evaluation_fingerprint"] = spec.evaluation["fingerprint"]

    async def create_row() -> store.OptimizationJob:
        return await store.create_optimization_job(
            runtime.sessionmaker,
            target=spec.target,
            program_kind=spec.program_kind if spec.target == "rlm" else None,
            dataset_source=dataset.source,
            dataset_name=dataset.name,
            dataset_id=dataset.record.id if dataset.record is not None else None,
            decision_provider_id=spec.decision_provider_id,
            memory_id=spec.memory_id,
            expected_memory_content=spec.evaluation.get("content"),
            config_json=config_snapshot,
            mlflow_experiment=optimization_experiment(runtime.settings),
            rlm_incumbent=incumbent.identity if incumbent is not None else None,
        )

    try:
        try:
            job = await create_row()
        except store.OptimizationJobBusyError:
            reaped = await store.reap_stale_optimization_jobs(
                runtime.sessionmaker, runtime.settings.optimization_heartbeat_stale_seconds
            )
            if reaped <= 0:
                raise
            job = await create_row()
    except LookupError as error:
        raise JobAdmissionError(str(error), not_found=True) from error
    except store.MemoryEvaluationConflictError as error:
        raise JobAdmissionError(str(error)) from error

    runtime.optimization_cancel_events[job.id] = asyncio.Event()
    runtime.optimization_tasks[job.id] = asyncio.create_task(
        supervise_optimization_job(
            runtime,
            job.id,
            spec=spec,
            branch_mode=mode,
            effective=effective,
            builtin_dataset_path=dataset.path,
            custom_dataset=dataset.record,
            db_url=url,
            incumbent=incumbent,
        )
    )
    return job
