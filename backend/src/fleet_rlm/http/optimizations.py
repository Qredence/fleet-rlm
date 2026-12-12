"""Optimization datasets, job control, and status streams."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import suppress
from dataclasses import replace
from datetime import datetime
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
from ..interpreter import DatasetVolumeError
from ..rlm_incumbent import IncumbentIdentity
from ..storage import StorageError
from .dependencies import (
    Runtime,
    RuntimeDep,
    _clean_display_name,
    _display_endpoint_url,
    _skill_registry,
)
from .settings import _effective_settings, _merge_settings, _registered_model_reference
from .workspace import _safe_component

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


class OptimizationJobCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target: OptimizationTarget | Literal["skill_revision"]
    dataset_id: str | None = None
    program_kind: Literal["rlm", "flex"] = "rlm"
    rlm_experiment: Literal["qualify", "baseline", "search", "compare"] = "qualify"
    gepa_component_selector: Literal["default", "action"] = "default"
    comparison_job_id: UUID | None = None
    branch_mode: OptimizationBranchMode | None = None
    custom_database_url: SecretStr | None = Field(default=None, repr=False)
    allow_direct_opt_in: bool = False
    train_ratio: float | None = Field(default=None, gt=0.0, lt=1.0)
    val_ratio: float | None = Field(default=None, gt=0.0, lt=1.0)
    seed: int = Field(default=0, ge=0, le=100_000)
    auto: Literal["light", "medium", "heavy"] | None = None
    max_metric_calls: int | None = Field(default=None, ge=1, le=2000)
    holdout_repeats: int = Field(default=3, ge=1, le=20)
    disable_cache: bool = True
    local_interpreter: bool = False
    num_threads: int | None = Field(default=None, ge=1, le=32)
    limit: int = Field(default=200, ge=3, le=2000)
    force: bool = False
    reflection_lm: str | None = None
    judge_lm: str | None = None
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


def _job_detail(runtime: Runtime, job: store.OptimizationJob) -> OptimizationJobDetail:
    summary = _job_summary(runtime, job)
    return OptimizationJobDetail(
        **summary.model_dump(),
        report_json=job.report_json,
        log_tail=job.log_tail,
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
                active_promotion=(
                    _promotion_view(
                        active_promo,
                        job=data.jobs_by_id.get(active_promo.job_id),
                        provider_name=(
                            data.provider_names.get(active_promo.decision_provider_id)
                            if active_promo.decision_provider_id is not None
                            else None
                        ),
                    )
                    if active_promo is not None
                    else None
                ),
                previous_promotion=(
                    _promotion_view(
                        prev_promo,
                        job=data.jobs_by_id.get(prev_promo.job_id),
                        provider_name=(
                            data.provider_names.get(prev_promo.decision_provider_id)
                            if prev_promo.decision_provider_id is not None
                            else None
                        ),
                    )
                    if prev_promo is not None
                    else None
                ),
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
        daytona_volume_enabled=opt_runner.daytona_volume_enabled(
            runtime.settings, daytona=runtime.volume_daytona or runtime.daytona
        ),
        daytona_dataset_volume=runtime.settings.daytona_dataset_volume,
        credentials_encryption_enabled=llm_registry.encryption_configured(runtime.settings),
        allow_private_llm_endpoints=runtime.settings.allow_private_llm_endpoints,
        allow_local_interpreter=runtime.settings.allow_local_interpreter,
    )
    return OptimizationOverview(targets=targets, capabilities=capabilities)


@router.get("/optimizations/datasets")
async def list_optimization_datasets(runtime: RuntimeDep) -> list[OptimizationDatasetSummary]:
    registry = await _skill_registry(runtime)
    skill_names = registry.label_names(runtime.settings)
    eval_dir = opt_runner.resolve_eval_datasets_dir(runtime.settings)

    items: list[OptimizationDatasetSummary] = []
    for builtin_id, (target, filename) in opt_datasets.BUILTIN_DATASETS.items():
        summary = await asyncio.to_thread(
            opt_runner.summarize_builtin_dataset,
            target,
            builtin_id,
            eval_dir / filename,
            skill_names,
        )
        if summary is not None:
            items.append(
                OptimizationDatasetSummary(
                    id=summary.id,
                    name=summary.name,
                    target=summary.target,
                    source="builtin",
                    storage_backend="builtin",
                    storage_volume=None,
                    row_count=summary.row_count,
                    size_bytes=summary.size_bytes,
                    sha256=summary.sha256,
                    summary_json=summary.summary_json,
                    created_at=None,
                )
            )

    custom_rows = await store.list_optimization_datasets(runtime.sessionmaker)
    for row in custom_rows:
        items.append(_custom_dataset_summary(row))
    return items


@router.get("/optimizations/datasets/{dataset_id}/preview")
async def preview_optimization_dataset(
    dataset_id: str,
    runtime: RuntimeDep,
    limit: Annotated[int, Query(ge=1, le=50)] = 25,
) -> OptimizationDatasetPreview:
    registry = await _skill_registry(runtime)
    skill_names = registry.label_names(runtime.settings)

    if (builtin := opt_runner.builtin_dataset_path(runtime.settings, dataset_id)) is not None:
        target, path = builtin
        if not path.is_file():
            raise HTTPException(404, "Built-in dataset file not found")
        raw = await asyncio.to_thread(path.read_bytes)
        try:
            rows, _ = await asyncio.to_thread(
                opt_datasets.validate_and_summarize_jsonl,
                raw,
                target,
                skill_names,
                strict_secrets=False,
                enforce_min_rows=False,
            )
        except opt_datasets.DatasetValidationError as error:
            raise HTTPException(422, str(error)) from error
        cached = await asyncio.to_thread(
            opt_runner.summarize_builtin_dataset,
            target,
            dataset_id,
            path,
            skill_names,
        )
        assert cached is not None
        dataset_summary = OptimizationDatasetSummary(
            id=cached.id,
            name=cached.name,
            target=cached.target,
            source="builtin",
            storage_backend="builtin",
            storage_volume=None,
            row_count=cached.row_count,
            size_bytes=cached.size_bytes,
            sha256=cached.sha256,
            summary_json=cached.summary_json,
        )
        if dataset_id == opt_datasets.CHALLENGE_DATASET_ID:
            rows = [row for row in rows if row.get("split") != "holdout"]
        return OptimizationDatasetPreview(dataset=dataset_summary, rows=rows[:limit])

    try:
        parsed_id = UUID(dataset_id)
    except ValueError as error:
        raise HTTPException(404, "Dataset not found") from error

    record = await store.get_optimization_dataset(runtime.sessionmaker, parsed_id)
    if record is None:
        raise HTTPException(404, "Dataset not found")

    if record.summary_json.get("deletion_pending"):
        raise HTTPException(409, "Dataset deletion is pending; retry deletion")
    raw, _cached_path = await opt_runner.materialize_dataset_bytes(runtime, record)
    record_target = opt_runner.coerce_target(record.target)
    try:
        rows, _ = await asyncio.to_thread(
            opt_datasets.validate_and_summarize_jsonl,
            raw,
            record_target,
            skill_names,
            strict_secrets=False,
            enforce_min_rows=False,
        )
    except opt_datasets.DatasetValidationError as error:
        raise HTTPException(422, str(error)) from error
    return OptimizationDatasetPreview(dataset=_custom_dataset_summary(record), rows=rows[:limit])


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
    storage_backend: Annotated[store.OptimizationStorageBackend, Form()] = "neon",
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

    if storage_backend == "daytona_volume" and not opt_runner.daytona_volume_enabled(
        runtime.settings, daytona=runtime.volume_daytona or runtime.daytona
    ):
        raise HTTPException(
            422,
            "Daytona Volume storage requires a configured Daytona API key and dataset volume",
        )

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
    object_key, storage_volume, digest, size_bytes = await opt_runner.store_dataset_bytes(
        runtime,
        dataset_id=dataset_id,
        raw_bytes=raw_bytes,
        storage_backend=storage_backend,
    )

    try:
        record = await store.create_optimization_dataset(
            runtime.sessionmaker,
            dataset_id=dataset_id,
            name=resolved_name,
            target=target,
            storage_backend=storage_backend,
            storage_volume=storage_volume,
            object_key=object_key,
            sha256=digest,
            size_bytes=size_bytes,
            row_count=len(rows),
            summary_json=summary,
        )
    except BaseException as error:
        try:
            await opt_runner.delete_dataset_from_backend(
                runtime,
                storage_backend=storage_backend,
                storage_volume=storage_volume,
                object_key=object_key,
            )
        except (DatasetVolumeError, StorageError):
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
) -> list[tuple[opt_runner.RoleName, LMRoleSelection | None, str]]:
    if payload.target == "skill_revision":
        return [
            ("root_lm", payload.root_lm, effective.llm_model),
            ("decision_lm", None, effective.decision_model),
        ]
    if payload.target == "rlm":
        reflection_sel = payload.reflection_lm_config or (
            LMRoleSelection(model=payload.reflection_lm)
            if payload.reflection_lm and payload.reflection_lm.strip()
            else None
        )
        judge_sel = payload.judge_lm_config or (
            LMRoleSelection(model=payload.judge_lm)
            if payload.judge_lm and payload.judge_lm.strip()
            else None
        )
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
) -> tuple[dict[opt_runner.RoleName, opt_runner.ResolvedRoleCredential], UUID | None]:
    provider_cache: dict[UUID, store.LLMProvider] = {}
    resolved: dict[opt_runner.RoleName, opt_runner.ResolvedRoleCredential] = {}
    decision_provider_id: UUID | None = None

    for role, requested, fallback_model in _requested_roles(effective, payload):
        selection = _optimization_role_selection(requested, fallback_model)
        if selection is None:
            continue
        cleaned_model = (selection.model or "").strip() or None
        if selection.reasoning_effort and (selection.provider_id is None or role == "decision_lm"):
            raise HTTPException(422, "Reasoning effort requires an OpenAI provider and RLM role")
        if selection.provider_id is not None:
            provider = provider_cache.get(selection.provider_id)
            if provider is None:
                fetched = await store.get_llm_provider(runtime.sessionmaker, selection.provider_id)
                if fetched is None:
                    raise HTTPException(404, f"LLM provider {selection.provider_id} not found")
                provider = fetched
                provider_cache[selection.provider_id] = provider
            effective_model = cleaned_model or (provider.default_model or "").strip() or None
            if effective_model is None:
                raise HTTPException(
                    422,
                    f"Select a model or set a default model on provider '{provider.name}' "
                    f"for {role}",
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
                role=role,
                model=effective_model,
                dialect=cast(llm_registry.ProviderDialect, provider.dialect),
                api_mode=cast(llm_registry.ProviderApiMode, provider.api_mode),
                api_key=decrypted_key,
                base_url=provider.base_url,
                provider_id=provider.id,
                provider_name=provider.name,
            )
            if role == "decision_lm":
                decision_provider_id = provider.id
        elif cleaned_model is not None:
            if role == "decision_lm":
                resolved[role] = opt_runner.ResolvedRoleCredential(
                    role=role,
                    model=cleaned_model,
                )
            else:
                resolved[role] = opt_runner.ResolvedRoleCredential(
                    role=role,
                    model=cleaned_model,
                    api_key=effective.llm_api_key.get_secret_value(),
                    base_url=effective.llm_base_url,
                )

    if payload.target == "skill_revision":
        resolved["sub_lm"] = replace(resolved["root_lm"], role="sub_lm")
    return resolved, decision_provider_id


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
            raise HTTPException(422, "RLM experiments require a dataset and an isolated branch")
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
        program_kind=payload.program_kind,
        rlm_experiment=payload.rlm_experiment,
        gepa_component_selector=payload.gepa_component_selector,
        comparison_job_id=payload.comparison_job_id,
        train_ratio=payload.train_ratio,
        val_ratio=payload.val_ratio,
        seed=payload.seed,
        auto=payload.auto,
        max_metric_calls=payload.max_metric_calls,
        holdout_repeats=payload.holdout_repeats,
        disable_cache=payload.disable_cache,
        local_interpreter=payload.local_interpreter,
        num_threads=payload.num_threads,
        limit=payload.limit,
        force=payload.force,
        reflection_lm=payload.reflection_lm,
        judge_lm=payload.judge_lm,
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


def _report_only_reason(job: store.OptimizationJob) -> str | None:
    if job.target == "skill_revision":
        return "Skill revision evaluations cannot be promoted"
    if job.status == "completed" and job.program_kind == "flex":
        return "dspy.Flex runs are evaluation-only; chat serving requires dspy.RLM artifacts."
    return None


def _verified_promotion_incumbent(job: store.OptimizationJob) -> IncumbentIdentity:
    report = job.report_json or {}
    try:
        identity = IncumbentIdentity.model_validate(job.config_json.get("rlm_incumbent"))
    except ValidationError as error:
        raise HTTPException(
            409, "Candidate lacks an incumbent snapshot. Start a new optimization job."
        ) from error
    evidence = report.get("holdout_evidence")
    if (
        report.get("rlm_incumbent") != identity.model_dump(mode="json")
        or report.get("candidate_sha256") != job.artifact_sha256
        or job.saved is not True
        or not isinstance(evidence, dict)
        or evidence.get("complete") is not True
    ):
        raise HTTPException(
            409,
            "Candidate lacks complete evidence for this artifact. Start a new optimization job.",
        )
    if (
        report.get("verified_ground_truth") is not True
        or report.get("evaluation_mode") != "qualify"
    ):
        raise HTTPException(409, "Serving activation requires verified qualification evidence.")
    return identity


@router.post("/optimizations/jobs/{job_id}/promote")
async def promote_optimization_job(
    job_id: UUID,
    payload: PromoteJobRequest,
    runtime: RuntimeDep,
) -> OptimizationPromotionView:
    job = await store.get_optimization_job(runtime.sessionmaker, job_id)
    if job is None:
        raise HTTPException(404, "Optimization job not found")
    if reason := _report_only_reason(job):
        raise HTTPException(400, reason)
    if job.status != "completed":
        raise HTTPException(409, "Only completed optimization jobs can be promoted")
    if not job.artifact_object_key or not job.artifact_sha256 or job.artifact_size_bytes is None:
        raise HTTPException(
            409, "This run did not produce a saved artifact (gate discarded candidate)"
        )

    rlm_incumbent = _verified_promotion_incumbent(job) if job.target == "rlm" else None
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
    if target == "skills" and not payload.pin_decision_model:
        raise HTTPException(422, "Skill Selector promotion requires a pinned decision model")
    try:
        await opt_runner.validate_artifact_before_promote(
            runtime,
            target=target,
            object_key=job.artifact_object_key,
            sha256=job.artifact_sha256,
            size_bytes=job.artifact_size_bytes,
            decision_model=job.resolved_decision_model,
        )
    except Exception as error:
        raise HTTPException(422, f"Artifact validation failed: {error}") from error

    pin_reanchor = target in {"skills", "memory"} and payload.pin_decision_model
    decision_provider_id = job.decision_provider_id if pin_reanchor else None
    resolved_decision_model = job.resolved_decision_model if pin_reanchor else None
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
