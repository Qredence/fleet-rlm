"""Optimization datasets, job control, and status streams."""

import asyncio
import hashlib
import logging
from collections.abc import AsyncIterator
from contextlib import suppress
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from stat import S_ISREG
from typing import Annotated, Any, Literal, cast
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, UploadFile
from fastapi import File as Upload
from fastapi.sse import EventSourceResponse, ServerSentEvent
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError
from sqlalchemy.exc import IntegrityError

from .. import chatgpt_plan, llm_registry, opt_datasets, opt_runner
from .. import db as store
from ..config import Settings
from ..opt_spec import IncumbentIdentity, JobOptions, RoleName
from ..skills import SkillLabelNames
from ..storage import StorageError
from .dependencies import (
    Runtime,
    RuntimeDep,
    _clean_display_name,
    _display_endpoint_url,
    _safe_component,
    _skill_registry,
)
from .models import _effective_settings, _merge_settings, _registered_model_reference

router = APIRouter()
_LOG = logging.getLogger(__name__)


OptimizationTarget = opt_datasets.OptimizationTarget


OptimizationBranchMode = opt_runner.OptimizationBranchMode


class OptimizationPromotionView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    target: OptimizationTarget
    job_id: UUID
    artifact_object_key: str
    artifact_sha256: str
    artifact_size_bytes: int
    resolved_decision_model: str | None = None
    decision_provider_id: UUID | None = None
    decision_provider_name: str | None = None
    program_kind: str | None = None
    optimized_score: float | None = None
    baseline_score: float | None = None
    activation_mode: Literal["qualified", "experimental"] | None = None
    active: bool
    promoted_at: datetime
    rolled_back_at: datetime | None = None


class OptimizationJobSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    target: store.OptimizationJobTarget
    program_kind: str | None = None
    status: store.OptimizationJobStatus
    stage: str
    dataset_source: store.OptimizationDatasetSource
    dataset_name: str | None = None
    dataset_id: UUID | None = None
    decision_provider_id: UUID | None = None
    config_json: dict[str, Any] = Field(default_factory=dict)
    progress_json: dict[str, Any] = Field(default_factory=dict)
    saved: bool | None = None
    baseline_score: float | None = None
    optimized_score: float | None = None
    train_size: int | None = None
    val_size: int | None = None
    holdout_size: int | None = None
    artifact_object_key: str | None = None
    artifact_sha256: str | None = None
    artifact_size_bytes: int | None = None
    resolved_decision_model: str | None = None
    mlflow_run_id: str | None = None
    mlflow_experiment: str | None = None
    mlflow_run_url: str | None = None
    cancel_requested: bool = False
    error: str | None = None
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None


class OptimizationJobDetail(OptimizationJobSummary):
    report_json: dict[str, Any] | None = None
    log_tail: str = ""
    promotion_blocked_reason: str | None = None


class TargetStatusSummary(BaseModel):
    target: OptimizationTarget
    source: Literal["promoted", "env", "default"]
    env_path: str | None = None
    active_promotion: OptimizationPromotionView | None = None
    previous_promotion: OptimizationPromotionView | None = None
    can_rollback_previous: bool = False
    can_rollback_env: bool = False
    latest_scored_job: OptimizationJobSummary | None = None
    latest_job: OptimizationJobSummary | None = None
    active_job: OptimizationJobSummary | None = None


class OptimizationCapabilities(BaseModel):
    auto_neon_enabled: bool
    configured_branch_enabled: bool
    configured_branch_label: str | None = None
    mlflow_tracking_uri: str | None = None
    mlflow_experiment: str
    daytona_configured: bool
    decision_model: str
    llm_model: str
    sub_llm_model: str
    neon_storage_enabled: bool
    daytona_volume_enabled: bool
    daytona_dataset_volume: str
    credentials_encryption_enabled: bool
    allow_private_llm_endpoints: bool
    allow_local_interpreter: bool


class OptimizationOverview(BaseModel):
    targets: list[TargetStatusSummary]
    capabilities: OptimizationCapabilities


class OptimizationDatasetSummary(BaseModel):
    id: str
    name: str
    target: OptimizationTarget
    source: Literal["builtin", "custom"]
    storage_backend: opt_runner.DatasetStorageBackend = "neon"
    storage_volume: str | None = None
    row_count: int
    size_bytes: int
    sha256: str | None = None
    summary_json: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime | None = None


class OptimizationDatasetPreview(BaseModel):
    dataset: OptimizationDatasetSummary
    rows: list[dict[str, Any]]


class LMRoleSelection(BaseModel):
    reasoning_effort: Literal["low", "medium", "high", "xhigh"] | None = None
    model_config = ConfigDict(extra="forbid")

    provider_id: UUID | None = None
    model: str | None = None


class OptimizationJobCreate(JobOptions):
    model_config = ConfigDict(extra="forbid")

    target: OptimizationTarget | Literal["skill_revision"]
    dataset_id: str | None = None
    branch_mode: OptimizationBranchMode | None = None
    custom_database_url: SecretStr | None = Field(default=None, repr=False)
    allow_direct_opt_in: bool = False
    root_lm: LMRoleSelection | None = None
    sub_lm: LMRoleSelection | None = None
    reflection_lm_config: LMRoleSelection | None = None
    judge_lm_config: LMRoleSelection | None = None
    decision_lm: LMRoleSelection | None = None


class PromoteJobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirm_non_qualifying: bool = False
    pin_decision_model: bool = True


class RollbackTargetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["previous", "env"] = "previous"


def _promotion_view(
    promo: store.OptimizationPromotion,
    *,
    job: store.OptimizationJob | None = None,
    provider_name: str | None = None,
) -> OptimizationPromotionView:
    base = OptimizationPromotionView.model_validate(promo)
    activation_mode = None
    if job is not None and job.target == "rlm" and job.config_json.get("rlm_incumbent"):
        activation_mode = (
            "qualified" if (job.report_json or {}).get("eligible") is True else "experimental"
        )
    return base.model_copy(
        update={
            "decision_provider_name": provider_name,
            "baseline_score": job.baseline_score if job is not None else None,
            "optimized_score": job.optimized_score if job is not None else None,
            "activation_mode": activation_mode,
        }
    )


def _job_summary(runtime: Runtime, job: store.OptimizationJob) -> OptimizationJobSummary:
    data = OptimizationJobSummary.model_validate(job)
    return data.model_copy(
        update={
            "mlflow_run_url": opt_runner.mlflow_run_url(
                runtime, job.mlflow_experiment, job.mlflow_run_id
            )
        }
    )


def _report_only_reason(job: store.OptimizationJob) -> str | None:
    if job.target == "skill_revision":
        return "Skill revision evaluations cannot be promoted"
    if job.program_kind == "flex":
        return "dspy.Flex runs are evaluation-only; chat serving requires dspy.RLM artifacts."
    return None


def _rlm_evidence_blocker(job: store.OptimizationJob) -> str | None:
    report = job.report_json or {}
    try:
        identity = IncumbentIdentity.model_validate(job.config_json.get("rlm_incumbent"))
    except ValidationError:
        return "Candidate lacks an incumbent snapshot. Start a new optimization job."
    evidence = report.get("holdout_evidence")
    if (
        report.get("rlm_incumbent") != identity.model_dump(mode="json")
        or report.get("candidate_sha256") != job.artifact_sha256
        or job.saved is not True
        or not isinstance(evidence, dict)
        or evidence.get("complete") is not True
    ):
        return "Candidate lacks complete evidence for this artifact. Start a new optimization job."
    if (
        report.get("verified_ground_truth") is not True
        or report.get("evaluation_mode") != "qualify"
    ):
        return (
            "Serving activation requires verified qualification evidence. "
            "Run a qualification on a dataset with verified answers."
        )
    return None


def _reanchor_promotion_blocker(job: store.OptimizationJob) -> str | None:
    if job.target not in {"skills", "memory"}:
        return None
    if not job.decision_provider_id:
        return (
            "Promotion requires a registered decision provider. "
            "Re-run this job with a registered LLM provider."
        )
    model = llm_registry.normalize_decision_model(job.resolved_decision_model)
    if not model or llm_registry.is_floating_decision_model(model):
        return (
            "Promotion requires an exact decision model snapshot "
            "(floating models such as typesafe:jev-latest cannot be pinned)."
        )
    return None


def _promotion_blocked_reason(job: store.OptimizationJob) -> str | None:
    """Why this job cannot be promoted, even when the user confirms a failed quality gate."""
    if reason := _report_only_reason(job):
        return reason
    if job.status in {"failed", "cancelled"}:
        return "Re-run this evaluation to produce a candidate for promotion."
    if job.status != "completed":
        return "Wait for the run to complete before promoting."
    if not job.artifact_object_key or not job.artifact_sha256 or job.artifact_size_bytes is None:
        return (
            "No artifact was saved because the automatic quality gate rejected this candidate "
            "(re-run with --force to save non-qualifying artifacts)."
        )
    if job.target == "rlm":
        return _rlm_evidence_blocker(job)
    return _reanchor_promotion_blocker(job)


def _job_detail(runtime: Runtime, job: store.OptimizationJob) -> OptimizationJobDetail:
    summary = _job_summary(runtime, job)
    return OptimizationJobDetail(
        **summary.model_dump(),
        report_json=job.report_json,
        log_tail=job.log_tail,
        promotion_blocked_reason=_promotion_blocked_reason(job),
    )


def _custom_dataset_summary(row: store.OptimizationDataset) -> OptimizationDatasetSummary:
    backend = cast(opt_runner.DatasetStorageBackend, row.storage_backend or "neon")
    return OptimizationDatasetSummary(
        id=str(row.id),
        name=row.name,
        target=opt_runner.coerce_target(row.target),
        source="custom",
        storage_backend=backend,
        storage_volume=row.storage_volume,
        row_count=row.row_count,
        size_bytes=row.size_bytes,
        sha256=row.sha256,
        summary_json=dict(row.summary_json or {}),
        created_at=row.created_at,
    )


@router.get("/optimizations/overview")
async def optimization_overview(runtime: RuntimeDep) -> OptimizationOverview:
    data = await opt_runner.load_overview_data(runtime.sessionmaker)
    effective = _merge_settings(runtime.settings, data.workspace_overrides)

    def promotion_view(promo: store.OptimizationPromotion | None):
        if promo is None:
            return None
        return _promotion_view(
            promo,
            job=data.jobs_by_id.get(promo.job_id),
            provider_name=data.provider_names.get(promo.decision_provider_id)
            if promo.decision_provider_id is not None
            else None,
        )

    targets: list[TargetStatusSummary] = []
    for target in opt_datasets.VALID_OPT_TARGETS:
        t_data = data.targets[target]
        active_promo = t_data.active_promotion
        prev_promo = t_data.previous_promotion
        env_path = opt_runner.env_path_for_target(runtime.settings, target)
        source: Literal["promoted", "env", "default"]
        if active_promo is not None:
            source = "promoted"
        elif env_path is not None:
            source = "env"
        else:
            source = "default"
        targets.append(
            TargetStatusSummary(
                target=target,
                source=source,
                env_path=env_path,
                active_promotion=promotion_view(active_promo),
                previous_promotion=promotion_view(prev_promo),
                can_rollback_previous=prev_promo is not None,
                can_rollback_env=active_promo is not None,
                latest_scored_job=_job_summary(runtime, t_data.latest_scored_job)
                if t_data.latest_scored_job
                else None,
                latest_job=_job_summary(runtime, t_data.latest_job) if t_data.latest_job else None,
                active_job=_job_summary(runtime, t_data.active_job) if t_data.active_job else None,
            )
        )

    opt_db = runtime.settings.optimization_database_url
    capabilities = OptimizationCapabilities(
        auto_neon_enabled=bool(
            runtime.settings.neon_api_key
            and runtime.settings.neon_api_key.get_secret_value()
            and runtime.settings.neon_project_id
        ),
        configured_branch_enabled=bool(opt_db and opt_db.get_secret_value()),
        configured_branch_label=(
            opt_datasets.redact_db_label(opt_db.get_secret_value())
            if opt_db and opt_db.get_secret_value()
            else None
        ),
        mlflow_tracking_uri=_display_endpoint_url(runtime.settings.mlflow_tracking_uri),
        mlflow_experiment=opt_runner.optimization_experiment(runtime.settings),
        daytona_configured=bool(runtime.settings.daytona_api_key.get_secret_value()),
        decision_model=effective.decision_model,
        llm_model=effective.llm_model,
        sub_llm_model=effective.sub_llm_model,
        neon_storage_enabled=runtime.storage is not None,
        daytona_volume_enabled=False,
        daytona_dataset_volume=runtime.settings.daytona_dataset_volume,
        credentials_encryption_enabled=llm_registry.encryption_configured(runtime.settings),
        allow_private_llm_endpoints=runtime.settings.allow_private_llm_endpoints,
        allow_local_interpreter=runtime.settings.allow_local_interpreter,
    )
    return OptimizationOverview(targets=targets, capabilities=capabilities)


def _preview_rows(raw, target, skill_names):
    return opt_datasets.validate_and_summarize_jsonl(
        raw, target, skill_names, strict_secrets=False, enforce_min_rows=False
    )


def _read_builtin(target, dataset_id, path, labels):
    raw = path.read_bytes()
    rows, summary = _preview_rows(raw, target, labels)
    dataset = OptimizationDatasetSummary(
        id=dataset_id,
        name=opt_datasets.CHALLENGE_DATASET_NAME
        if dataset_id == opt_datasets.CHALLENGE_DATASET_ID
        else path.name,
        target=target,
        source="builtin",
        storage_backend="builtin",
        row_count=summary["row_count"],
        size_bytes=len(raw),
        sha256=hashlib.sha256(raw).hexdigest(),
        summary_json=summary,
    )
    return dataset, rows


@lru_cache(maxsize=32)
def _cached_summary(target, dataset_id, path, labels, mtime_ns, size):
    dataset, _ = _read_builtin(target, dataset_id, path, dict(labels))
    return dataset


def _summarize_builtin(
    target: OptimizationTarget, dataset_id: str, path: Path, labels: SkillLabelNames
):
    stat = path.stat()
    if not S_ISREG(stat.st_mode):
        # A FIFO or device would block the read; skip anything but a regular file.
        raise FileNotFoundError(path)
    return _cached_summary(
        target,
        dataset_id,
        path.resolve(),
        tuple(sorted(labels.items())),
        stat.st_mtime_ns,
        stat.st_size,
    )


@router.get("/optimizations/datasets")
async def list_optimization_datasets(runtime: RuntimeDep) -> list[OptimizationDatasetSummary]:
    labels = (await _skill_registry(runtime)).label_names(runtime.settings)
    folder = opt_runner.resolve_eval_datasets_dir(runtime.settings)
    items = []
    for key, (target, filename) in opt_datasets.BUILTIN_DATASETS.items():
        try:
            summary = await asyncio.to_thread(
                _summarize_builtin, target, key, folder / filename, labels
            )
            items.append(summary)
        except (FileNotFoundError, IsADirectoryError):
            continue
        except opt_datasets.DatasetValidationError as error:
            _LOG.warning("Skipping unavailable dataset %s: %s", key, error)
    custom = await store.list_optimization_datasets(runtime.sessionmaker)
    return [*items, *map(_custom_dataset_summary, custom)]


@router.get("/optimizations/datasets/{dataset_id}/preview")
async def preview_optimization_dataset(
    dataset_id: str,
    runtime: RuntimeDep,
    limit: Annotated[int, Query(ge=1, le=50)] = 25,
) -> OptimizationDatasetPreview:
    labels = (await _skill_registry(runtime)).label_names(runtime.settings)
    builtin = opt_runner.builtin_dataset_path(runtime.settings, dataset_id)
    try:
        if builtin:
            target, path = builtin
            if not path.is_file():
                raise HTTPException(404, "Built-in dataset file not found")
            dataset, rows = await asyncio.to_thread(_read_builtin, target, dataset_id, path, labels)
        else:
            try:
                parsed_id = UUID(dataset_id)
            except ValueError as error:
                raise HTTPException(404, "Dataset not found") from error
            record = await store.get_optimization_dataset(runtime.sessionmaker, parsed_id)
            if record is None:
                raise HTTPException(404, "Dataset not found")
            if record.summary_json.get("deletion_pending"):
                raise HTTPException(409, "Dataset deletion is pending; retry deletion")
            raw = await opt_runner.materialize_dataset_bytes(runtime, record)
            target = opt_runner.coerce_target(record.target)
            dataset = _custom_dataset_summary(record)
            rows, _ = await asyncio.to_thread(_preview_rows, raw, target, labels)
    except opt_datasets.DatasetValidationError as error:
        raise HTTPException(422, str(error)) from error
    if dataset_id == opt_datasets.CHALLENGE_DATASET_ID:
        rows = [row for row in rows if row.get("split") != "holdout"]
    return OptimizationDatasetPreview(dataset=dataset, rows=rows[:limit])


@router.post(
    "/optimizations/datasets",
    status_code=201,
    max_body_size=10 * 1024 * 1024,
    form_limits={"max_files": 1, "max_fields": 6, "max_part_size": 64 * 1024},
)
async def upload_optimization_dataset(
    file: Annotated[UploadFile, Upload()],
    runtime: RuntimeDep,
    target: Annotated[OptimizationTarget, Form()],
    name: Annotated[str | None, Form()] = None,
    storage_backend: Annotated[Literal["neon"], Form()] = "neon",
) -> OptimizationDatasetSummary:
    filename = file.filename or "dataset.jsonl"
    if not _safe_component(filename) or not filename.endswith(".jsonl"):
        raise HTTPException(422, "Dataset filename must be a clean .jsonl filename")
    resolved_name = _clean_display_name(
        name if isinstance(name, str) and name.strip() else filename,
        field_label="Dataset name",
        max_length=120,
    )
    if "/" in resolved_name or "\\" in resolved_name:
        raise HTTPException(422, "Dataset name must not contain path separators")

    raw_bytes = await file.read()
    if len(raw_bytes) > opt_datasets.MAX_DATASET_BYTES:
        raise HTTPException(413, "Dataset exceeds 10 MiB limit")

    registry = await _skill_registry(runtime)
    skill_names = registry.label_names(runtime.settings)
    try:
        rows, summary = await asyncio.to_thread(
            opt_datasets.validate_and_summarize_jsonl,
            raw_bytes,
            target,
            skill_names,
        )
    except opt_datasets.DatasetValidationError as error:
        raise HTTPException(422, str(error)) from error

    existing_dataset = await store.get_optimization_dataset_by_name(
        runtime.sessionmaker, resolved_name
    )
    if existing_dataset is not None:
        raise HTTPException(409, f"A dataset named '{resolved_name}' already exists")

    dataset_id = uuid4()
    object_key, digest, size_bytes = await opt_runner.store_dataset_bytes(
        runtime, dataset_id=dataset_id, raw_bytes=raw_bytes
    )

    try:
        record = await store.create_optimization_dataset(
            runtime.sessionmaker,
            dataset_id=dataset_id,
            name=resolved_name,
            target=target,
            object_key=object_key,
            sha256=digest,
            size_bytes=size_bytes,
            row_count=len(rows),
            summary_json=summary,
        )
    except BaseException as error:
        try:
            await runtime.storage.delete_object(object_key)
        except StorageError:
            _LOG.exception("Could not clean up failed dataset upload %s", dataset_id)
        if isinstance(error, IntegrityError):
            raise HTTPException(409, f"A dataset named '{resolved_name}' already exists") from error
        raise

    return _custom_dataset_summary(record)


@router.delete(
    "/optimizations/datasets/{dataset_id}",
    status_code=204,
)
async def delete_optimization_dataset(dataset_id: str, runtime: RuntimeDep) -> None:
    if dataset_id.startswith("builtin:"):
        raise HTTPException(400, "Built-in evaluation datasets cannot be deleted")
    try:
        parsed_id = UUID(dataset_id)
    except ValueError as error:
        raise HTTPException(404, "Dataset not found") from error

    try:
        deleted = await store.begin_optimization_dataset_deletion(runtime.sessionmaker, parsed_id)
    except store.OptimizationConflictError as error:
        raise HTTPException(409, str(error)) from error
    if deleted is None:
        raise HTTPException(404, "Dataset not found")
    await opt_runner.delete_dataset_from_backend(
        runtime,
        storage_backend=deleted.storage_backend,
        storage_volume=deleted.storage_volume,
        object_key=deleted.object_key,
    )
    await opt_runner.evict_cached_dataset(runtime.artifact_cache_dir, deleted.sha256)
    await store.finish_optimization_dataset_deletion(runtime.sessionmaker, parsed_id)


def _optimization_role_selection(
    selection: LMRoleSelection | None, fallback_model: str
) -> LMRoleSelection | None:
    model = (selection.model or "").strip() if selection else ""
    reference = model or fallback_model
    if chatgpt_plan.is_plan_model(reference):
        raise HTTPException(422, "ChatGPT plan models are available for interactive chat only")
    if selection and selection.provider_id is not None:
        return selection
    if not reference.startswith("provider/"):
        return selection
    try:
        provider_id, model = _registered_model_reference(reference)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    return LMRoleSelection(
        provider_id=provider_id,
        model=model,
        reasoning_effort=selection.reasoning_effort if selection else None,
    )


def _requested_roles(
    effective: Settings, payload: OptimizationJobCreate
) -> list[tuple[RoleName, LMRoleSelection | None, str]]:
    if payload.target == "skill_revision":
        return [
            ("root_lm", payload.root_lm, effective.llm_model),
            ("decision_lm", None, effective.decision_model),
        ]
    if payload.target == "rlm":

        def selected(config, name):
            return config or (LMRoleSelection(model=name) if name and name.strip() else None)

        reflection_sel = selected(payload.reflection_lm_config, payload.reflection_lm)
        judge_sel = selected(payload.judge_lm_config, payload.judge_lm)
        return [
            ("root_lm", payload.root_lm, effective.llm_model),
            ("sub_lm", payload.sub_lm, effective.sub_llm_model),
            ("reflection_lm", reflection_sel, effective.llm_model),
            ("judge_lm", judge_sel, effective.llm_model),
        ]
    else:
        return [("decision_lm", payload.decision_lm, effective.decision_model)]


async def _resolve_role_credentials(
    runtime: Runtime,
    effective: Settings,
    payload: OptimizationJobCreate,
) -> tuple[dict[RoleName, opt_runner.ResolvedRoleCredential], UUID | None]:
    provider_cache: dict[UUID, store.LLMProvider] = {}
    resolved: dict[RoleName, opt_runner.ResolvedRoleCredential] = {}

    for role, requested, fallback_model in _requested_roles(effective, payload):
        selection = _optimization_role_selection(requested, fallback_model)
        if selection is None:
            continue
        cleaned_model = (selection.model or "").strip() or None
        if selection.reasoning_effort and (selection.provider_id is None or role == "decision_lm"):
            raise HTTPException(422, "Reasoning effort requires an OpenAI provider and RLM role")
        provider_id = selection.provider_id
        if provider_id is None:
            if cleaned_model:
                resolved[role] = opt_runner.ResolvedRoleCredential(
                    model=cleaned_model,
                    api_key=None
                    if role == "decision_lm"
                    else effective.llm_api_key.get_secret_value(),
                    base_url=None if role == "decision_lm" else effective.llm_base_url,
                )
            continue

        if provider_id not in provider_cache:
            fetched = await store.get_llm_provider(runtime.sessionmaker, provider_id)
            if fetched is None:
                raise HTTPException(404, f"LLM provider {provider_id} not found")
            provider_cache[provider_id] = fetched
        provider = provider_cache[provider_id]
        effective_model = cleaned_model or (provider.default_model or "").strip() or None
        if effective_model is None:
            raise HTTPException(
                422,
                f"Select a model or set a default model on provider '{provider.name}' for {role}",
            )
        decrypted_key: str | None = None
        if provider.api_key_ciphertext:
            try:
                decrypted_key = llm_registry.decrypt_secret(
                    provider.api_key_ciphertext, runtime.settings
                )
            except llm_registry.CredentialEncryptionError as error:
                raise HTTPException(400, str(error)) from error
        if selection.reasoning_effort and provider.dialect != "openai":
            raise HTTPException(422, "Reasoning effort requires an OpenAI provider")
        resolved[role] = opt_runner.ResolvedRoleCredential(
            reasoning_effort=selection.reasoning_effort,
            model=effective_model,
            dialect=cast(llm_registry.ProviderDialect, provider.dialect),
            api_mode=cast(llm_registry.ProviderApiMode, provider.api_mode),
            api_key=decrypted_key,
            base_url=provider.base_url,
            provider_id=provider.id,
            provider_name=provider.name,
        )

    if payload.target == "skill_revision":
        resolved["sub_lm"] = resolved["root_lm"]
    decision = resolved.get("decision_lm")
    return resolved, decision.provider_id if decision else None


@router.get("/optimizations/jobs")
async def list_optimization_jobs(
    runtime: RuntimeDep,
    target: OptimizationTarget | Literal["skill_revision"] | None = None,
    status: store.OptimizationJobStatus | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> list[OptimizationJobSummary]:
    jobs = await store.list_optimization_jobs(
        runtime.sessionmaker, target=target, status=status, limit=limit
    )
    return [_job_summary(runtime, job) for job in jobs]


def _validate_rlm_experiment(payload: OptimizationJobCreate) -> None:
    experiment = payload.rlm_experiment
    challenge = payload.dataset_id == opt_datasets.CHALLENGE_DATASET_ID
    frozen = payload.comparison_job_id is not None
    if experiment != "qualify" or frozen:
        if (
            payload.target != "rlm"
            or payload.program_kind != "rlm"
            or payload.dataset_id in (None, "db")
            or payload.branch_mode == "direct_readonly"
        ):
            raise HTTPException(
                422, "RLM experiments require a file dataset without direct database access"
            )
    if challenge and experiment == "qualify":
        raise HTTPException(422, "Fleet Challenge v1 is experimental only")
    if frozen and experiment == "qualify" and not payload.disable_cache:
        raise HTTPException(422, "Frozen qualification requires uncached repeats")
    if payload.gepa_component_selector != "default" and experiment != "search":
        raise HTTPException(422, "The action selector requires development search")
    if (experiment == "compare" and not frozen) or (
        frozen and experiment not in {"compare", "qualify"}
    ):
        raise HTTPException(422, "Frozen holdout comparison requires a completed search run")
    if experiment == "search" and payload.max_metric_calls is None:
        raise HTTPException(422, "Development search requires an explicit metric-call budget")
    if (
        challenge
        and experiment == "search"
        and payload.max_metric_calls is not None
        and payload.max_metric_calls < 6
    ):
        raise HTTPException(422, "Fleet Challenge search requires at least 6 metric calls")
    if (experiment == "baseline" or frozen) and (
        payload.auto is not None or payload.max_metric_calls is not None or payload.force
    ):
        raise HTTPException(422, "Evaluation-only phases do not accept a GEPA budget or force")


@router.post(
    "/optimizations/jobs",
    status_code=201,
    responses={409: {"description": "Target already has an active optimization job"}},
)
async def create_optimization_job(
    payload: OptimizationJobCreate,
    runtime: RuntimeDep,
) -> OptimizationJobDetail:
    if payload.target == "skill_revision":
        if payload.model_fields_set - {"target", "root_lm"}:
            raise HTTPException(422, "A skill revision evaluation accepts only a root model")
        model = payload.root_lm
        if model is None or model.provider_id is None or not (model.model or "").strip():
            raise HTTPException(422, "Select a registered provider and model for this evaluation")
    if payload.local_interpreter and not runtime.settings.allow_local_interpreter:
        raise HTTPException(
            403,
            "Local interpreter mode is disabled on this server "
            "(enable FLEET_ALLOW_LOCAL_INTERPRETER=true to permit host execution)",
        )
    if (
        payload.target == "rlm"
        and payload.auto is not None
        and payload.max_metric_calls is not None
    ):
        raise HTTPException(422, "Specify at most one of 'auto' and 'max_metric_calls'")

    _validate_rlm_experiment(payload)
    effective = await _effective_settings(runtime)
    role_credentials, decision_provider_id = await _resolve_role_credentials(
        runtime, effective, payload
    )

    spec = opt_runner.JobRunSpec(
        target=payload.target,
        **payload.model_dump(include=set(JobOptions.model_fields)),
        role_credentials=role_credentials,
        decision_provider_id=decision_provider_id,
    )
    try:
        job = await opt_runner.admit_optimization_job(
            runtime,
            spec,
            effective=effective,
            dataset_id=payload.dataset_id,
            branch_mode=payload.branch_mode,
            custom_database_url=payload.custom_database_url,
            allow_direct_opt_in=payload.allow_direct_opt_in,
        )
    except opt_runner.JobAdmissionError as error:
        raise HTTPException(404 if error.not_found else 422, str(error)) from error
    except store.OptimizationConflictError as error:
        raise HTTPException(409, str(error)) from error
    return _job_detail(runtime, job)


@router.get("/optimizations/jobs/{job_id}")
async def get_optimization_job(job_id: UUID, runtime: RuntimeDep) -> OptimizationJobDetail:
    job = await store.get_optimization_job(runtime.sessionmaker, job_id)
    if job is None:
        raise HTTPException(404, "Optimization job not found")
    return _job_detail(runtime, job)


async def _require_optimization_job(job_id: UUID, runtime: RuntimeDep) -> store.OptimizationJob:
    async with runtime.sessionmaker() as db:
        job = await db.get(store.OptimizationJob, job_id)
    if job is None:
        raise HTTPException(404, "Optimization job not found")
    return job


@router.get(
    "/optimizations/jobs/{job_id}/events",
    response_class=EventSourceResponse,
)
async def stream_optimization_job_events(
    job_id: UUID,
    request: Request,
    runtime: RuntimeDep,
    initial: Annotated[store.OptimizationJob, Depends(_require_optimization_job)],
) -> AsyncIterator[ServerSentEvent]:
    seq = 0
    initial_payload = _job_detail(runtime, initial).model_dump(mode="json")
    yield ServerSentEvent(id=f"{job_id}:{seq}", event="snapshot", data=initial_payload)
    seq += 1

    last_sig = (
        initial.status,
        initial.stage,
        initial.cancel_requested,
        initial.progress_json,
        initial.log_tail,
    )
    if initial.status in {"completed", "failed", "cancelled"}:
        yield ServerSentEvent(id=f"{job_id}:{seq}", event="done", data=initial_payload)
        return

    ticks_since_ping = 0
    while not runtime.shutdown_event.is_set() and not await request.is_disconnected():
        with suppress(TimeoutError):
            await asyncio.wait_for(runtime.shutdown_event.wait(), timeout=0.5)
        if runtime.shutdown_event.is_set() or await request.is_disconnected():
            return
        async with runtime.sessionmaker() as db:
            current = await db.get(store.OptimizationJob, job_id)
        if current is None:
            return
        sig = (
            current.status,
            current.stage,
            current.cancel_requested,
            current.progress_json,
            current.log_tail,
        )
        if sig != last_sig:
            last_sig = sig
            ticks_since_ping = 0
            detail_payload = _job_detail(runtime, current).model_dump(mode="json")
            if current.status in {"completed", "failed", "cancelled"}:
                yield ServerSentEvent(id=f"{job_id}:{seq}", event="done", data=detail_payload)
                return
            yield ServerSentEvent(id=f"{job_id}:{seq}", event="update", data=detail_payload)
            seq += 1
        else:
            ticks_since_ping += 1
            if ticks_since_ping >= 30:
                ticks_since_ping = 0
                yield ServerSentEvent(comment="ping")


@router.post("/optimizations/jobs/{job_id}/cancel")
async def cancel_optimization_job(job_id: UUID, runtime: RuntimeDep) -> OptimizationJobDetail:
    job = await store.request_optimization_job_cancel(runtime.sessionmaker, job_id)
    if job is None:
        raise HTTPException(404, "Optimization job not found")
    # Signal monitor_loop to send a single SIGTERM (never race proc.terminate() from HTTP handler).
    if (cancel_event := runtime.optimization_cancel_events.get(job_id)) is not None:
        cancel_event.set()
    return _job_detail(runtime, job)


async def _resolve_promotion_pinning(
    runtime: Runtime,
    target: OptimizationTarget,
    job: store.OptimizationJob,
    payload: PromoteJobRequest,
) -> tuple[UUID | None, str | None]:
    if target not in {"skills", "memory"}:
        return None, None
    if not payload.pin_decision_model:
        raise HTTPException(
            422,
            "Skill Selector and MemoryGate promotion require a pinned decision model and provider",
        )
    assert job.decision_provider_id is not None
    provider = await store.get_llm_provider(runtime.sessionmaker, job.decision_provider_id)
    if provider is None:
        raise HTTPException(
            422,
            "The decision provider used for this run no longer exists. "
            "Re-run this job with an active registered provider.",
        )
    normalized = llm_registry.normalize_decision_model(
        job.resolved_decision_model,
        dialect=provider.dialect,
        api_mode=cast(llm_registry.ProviderApiMode, provider.api_mode),
    )
    if not normalized or llm_registry.is_floating_decision_model(normalized):
        raise HTTPException(
            422,
            "Promotion requires an exact decision model snapshot "
            "(floating models such as typesafe:jev-latest cannot be pinned).",
        )
    return job.decision_provider_id, normalized


@router.post("/optimizations/jobs/{job_id}/promote")
async def promote_optimization_job(
    job_id: UUID,
    payload: PromoteJobRequest,
    runtime: RuntimeDep,
) -> OptimizationPromotionView:
    job = await store.get_optimization_job(runtime.sessionmaker, job_id)
    if job is None:
        raise HTTPException(404, "Optimization job not found")
    if reason := _promotion_blocked_reason(job):
        status_code = (
            400
            if _report_only_reason(job)
            else 422
            if job.status == "completed"
            and job.artifact_object_key
            and job.artifact_sha256
            and job.artifact_size_bytes is not None
            and _reanchor_promotion_blocker(job) == reason
            else 409
        )
        raise HTTPException(status_code, reason)
    # A run without a blocked reason has a complete artifact.
    assert job.artifact_object_key is not None
    assert job.artifact_sha256 is not None
    assert job.artifact_size_bytes is not None

    rlm_incumbent = (
        IncumbentIdentity.model_validate(job.config_json["rlm_incumbent"])
        if job.target == "rlm"
        else None
    )
    report_eligible = (
        job.report_json.get("eligible") is True if isinstance(job.report_json, dict) else False
    )
    non_qualifying = (job.saved is False) or (not report_eligible)
    if non_qualifying and not payload.confirm_non_qualifying:
        raise HTTPException(
            409,
            "Candidate failed the holdout quality gate; "
            "pass confirm_non_qualifying=true to promote",
        )

    target = opt_runner.coerce_target(job.target)
    decision_provider_id, resolved_decision_model = await _resolve_promotion_pinning(
        runtime, target, job, payload
    )
    try:
        await opt_runner.validate_artifact_before_promote(
            runtime,
            target=target,
            object_key=job.artifact_object_key,
            sha256=job.artifact_sha256,
            size_bytes=job.artifact_size_bytes,
            decision_model=resolved_decision_model,
        )
    except Exception as error:
        raise HTTPException(422, f"Artifact validation failed: {error}") from error

    promo_program_kind = job.program_kind if target == "rlm" else None
    rlm_fallback = (
        (await opt_runner.fallback_rlm_incumbent(runtime)).identity
        if rlm_incumbent is not None and rlm_incumbent.promotion_id is None
        else None
    )

    try:
        promotion = await store.promote_optimization_artifact(
            runtime.sessionmaker,
            target=target,
            job_id=job.id,
            artifact_object_key=job.artifact_object_key,
            artifact_sha256=job.artifact_sha256,
            artifact_size_bytes=job.artifact_size_bytes,
            resolved_decision_model=resolved_decision_model,
            decision_provider_id=decision_provider_id,
            program_kind=promo_program_kind,
            rlm_incumbent=rlm_incumbent,
            rlm_fallback=rlm_fallback,
        )
    except store.OptimizationConflictError as error:
        raise HTTPException(409, str(error)) from error
    except LookupError as error:
        raise HTTPException(404, str(error)) from error

    provider_name: str | None = None
    if promotion.decision_provider_id is not None:
        provider = await store.get_llm_provider(
            runtime.sessionmaker, promotion.decision_provider_id
        )
        provider_name = provider.name if provider is not None else None
    return _promotion_view(promotion, job=job, provider_name=provider_name)


@router.post("/optimizations/targets/{target}/rollback")
async def rollback_optimization_target(
    target: OptimizationTarget,
    payload: RollbackTargetRequest,
    runtime: RuntimeDep,
) -> TargetStatusSummary:
    try:
        await store.rollback_optimization_target(runtime.sessionmaker, target, mode=payload.mode)
    except store.OptimizationConflictError as error:
        raise HTTPException(409, str(error)) from error
    overview = await optimization_overview(runtime)
    return next(item for item in overview.targets if item.target == target)
