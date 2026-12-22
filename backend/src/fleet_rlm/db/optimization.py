"""Optimization datasets, jobs and promotions."""

from datetime import datetime, timedelta
from typing import Literal, TypedDict, Unpack
from uuid import UUID

from sqlalchemy import (
    delete,
    func,
    select,
    tuple_,
    update,
)
from sqlalchemy.ext.asyncio import (
    AsyncSession,
)

from fleet_rlm import llm_registry
from fleet_rlm.opt_spec import IncumbentIdentity, OptimizationTarget

from .core import _on_conflict
from .models import (
    _OPT_JOB_LOCK_INDEX,
    _OPT_PROMOTION_LOCK_INDEX,
    ACTIVE_JOBS,
    JsonObject,
    LLMProvider,
    Memory,
    MemoryEvaluationConflictError,
    OptimizationConflictError,
    OptimizationDataset,
    OptimizationDatasetSource,
    OptimizationJob,
    OptimizationJobBusyError,
    OptimizationJobStatus,
    OptimizationJobTarget,
    OptimizationPromotion,
    OptimizationStorageBackend,
    SessionFactory,
    StaleRlmIncumbentError,
    TerminalStatus,
)

_RLM_PROMOTION_LOCK = (0x464C4545, 1)


async def create_optimization_dataset(
    db: SessionFactory,
    *,
    name: str,
    target: OptimizationTarget,
    object_key: str,
    sha256: str,
    size_bytes: int,
    row_count: int,
    summary_json: JsonObject,
    storage_backend: OptimizationStorageBackend = "neon",
    storage_volume: str | None = None,
    dataset_id: UUID | None = None,
) -> OptimizationDataset:
    async with db.begin() as connection:
        record = OptimizationDataset(
            **({"id": dataset_id} if dataset_id is not None else {}),
            name=name,
            target=target,
            storage_backend=storage_backend,
            storage_volume=storage_volume,
            object_key=object_key,
            sha256=sha256,
            size_bytes=size_bytes,
            row_count=row_count,
            summary_json=summary_json,
        )
        connection.add(record)
    return record


async def list_optimization_datasets(db: SessionFactory) -> list[OptimizationDataset]:
    async with db() as connection:
        rows = await connection.scalars(
            select(OptimizationDataset).order_by(
                OptimizationDataset.created_at.desc(), OptimizationDataset.id.desc()
            )
        )
        return list(rows)


async def get_optimization_dataset(
    db: SessionFactory, dataset_id: UUID
) -> OptimizationDataset | None:
    async with db() as connection:
        return await connection.get(OptimizationDataset, dataset_id)


async def get_optimization_dataset_by_name(
    db: SessionFactory, name: str
) -> OptimizationDataset | None:
    async with db() as connection:
        return await connection.scalar(
            select(OptimizationDataset).where(OptimizationDataset.name == name)
        )


async def begin_optimization_dataset_deletion(
    db: SessionFactory, dataset_id: UUID
) -> OptimizationDataset | None:
    async with db.begin() as connection:
        record = await connection.get(OptimizationDataset, dataset_id, with_for_update=True)
        if record is None:
            return None
        active_ref = await connection.scalar(
            select(OptimizationJob.id).where(
                OptimizationJob.dataset_id == dataset_id,
                ACTIVE_JOBS,
            )
        )
        if active_ref is not None:
            raise OptimizationConflictError("Dataset is currently in use by an active job")
        record.summary_json = {**record.summary_json, "deletion_pending": True}
        return record


async def finish_optimization_dataset_deletion(db: SessionFactory, dataset_id: UUID) -> None:
    async with db.begin() as connection:
        await connection.execute(
            delete(OptimizationDataset).where(OptimizationDataset.id == dataset_id)
        )


async def _lock_pending_evaluation_memory(
    connection: AsyncSession, memory_id: UUID, expected_content: str | None
) -> None:
    memory = await connection.get(Memory, memory_id, with_for_update=True)
    if memory is None:
        raise LookupError("Memory not found")
    if memory.approved or memory.content != expected_content:
        raise MemoryEvaluationConflictError("Memory changed while evaluation was starting")


async def _lock_active_promotion(
    connection: AsyncSession, target: OptimizationTarget
) -> OptimizationPromotion | None:
    if target == "rlm":
        # Serialize transitions even when there is no active row to lock.
        await connection.execute(select(func.pg_advisory_xact_lock(*_RLM_PROMOTION_LOCK)))
    return await connection.scalar(
        select(OptimizationPromotion)
        .where(OptimizationPromotion.target == target, OptimizationPromotion.active.is_(True))
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def _check_rlm_promotion_identity(
    active: OptimizationPromotion | None, expected: IncumbentIdentity
) -> None:
    if (active.id if active else None) != expected.promotion_id or (
        active.artifact_sha256 if active else None
    ) != expected.artifact_sha256:
        raise StaleRlmIncumbentError("The serving RLM changed. Start a new optimization job.")


async def _check_rlm_admission(
    connection: AsyncSession,
    target: OptimizationJobTarget,
    program_kind: str | None,
    incumbent: IncumbentIdentity | None,
) -> None:
    if target != "rlm" or program_kind == "flex":
        return
    if incumbent is None:
        raise ValueError("RLM job admission requires an incumbent snapshot")
    _check_rlm_promotion_identity(await _lock_active_promotion(connection, target), incumbent)


async def _lock_decision_provider(connection: AsyncSession, provider_id: UUID | None):
    if provider_id is None:
        return None
    provider = await connection.get(
        LLMProvider, provider_id, with_for_update={"read": True, "key_share": True}
    )
    if provider is None:
        raise LookupError(f"LLM provider {provider_id} does not exist")
    return provider


async def create_optimization_job(
    db: SessionFactory,
    *,
    target: OptimizationJobTarget,
    program_kind: str | None,
    dataset_source: OptimizationDatasetSource,
    dataset_name: str | None,
    dataset_id: UUID | None,
    config_json: JsonObject,
    mlflow_experiment: str | None,
    decision_provider_id: UUID | None = None,
    memory_id: UUID | None = None,
    expected_memory_content: str | None = None,
    rlm_incumbent: IncumbentIdentity | None = None,
) -> OptimizationJob:
    with _on_conflict(
        _OPT_JOB_LOCK_INDEX,
        OptimizationJobBusyError(f"Target '{target}' already has an active optimization job"),
    ):
        async with db.begin() as connection:
            await _check_rlm_admission(connection, target, program_kind, rlm_incumbent)
            if dataset_id is not None:
                dataset = await connection.get(
                    OptimizationDataset,
                    dataset_id,
                    with_for_update={"key_share": True},
                )
                if dataset is None:
                    raise LookupError(f"Optimization dataset {dataset_id} does not exist")
                if dataset.summary_json.get("deletion_pending"):
                    raise OptimizationConflictError("Dataset deletion is pending")
            await _lock_decision_provider(connection, decision_provider_id)
            if memory_id is not None:
                await _lock_pending_evaluation_memory(
                    connection, memory_id, expected_memory_content
                )
            job = OptimizationJob(
                target=target,
                memory_id=memory_id,
                program_kind=program_kind,
                status="queued",
                stage="queued",
                dataset_source=dataset_source,
                dataset_name=dataset_name,
                dataset_id=dataset_id,
                decision_provider_id=decision_provider_id,
                config_json=config_json,
                progress_json={},
                mlflow_experiment=mlflow_experiment,
            )
            connection.add(job)
        return job


class _JobProgress(TypedDict, total=False):
    status: Literal["queued", "running"] | None
    stage: str | None
    progress_json: JsonObject | None
    log_tail: str | None
    started_at: datetime | None


async def _update_active_job(db: SessionFactory, job_id: UUID, returning, **fields):
    values = {key: value for key, value in fields.items() if value is not None}
    query = (
        update(OptimizationJob)
        .where(OptimizationJob.id == job_id, ACTIVE_JOBS)
        .values(heartbeat_at=func.now(), **values)
        .returning(returning)
    )
    async with db.begin() as connection:
        return await connection.scalar(query)


async def update_optimization_job_progress(
    db: SessionFactory, job_id: UUID, **progress: Unpack[_JobProgress]
) -> bool | None:
    """Heartbeat and read cancellation atomically. None means ownership was lost."""
    if progress.keys() - _JobProgress.__annotations__.keys():
        raise TypeError("Unknown job progress field")
    return await _update_active_job(db, job_id, OptimizationJob.cancel_requested, **progress)


class _JobOutcome(TypedDict, total=False):
    saved: bool | None
    baseline_score: float | None
    optimized_score: float | None
    train_size: int | None
    val_size: int | None
    holdout_size: int | None
    progress_json: JsonObject | None
    report_json: JsonObject | None
    log_tail: str | None
    artifact_object_key: str | None
    artifact_sha256: str | None
    artifact_size_bytes: int | None
    resolved_decision_model: str | None
    decision_provider_id: UUID | None
    mlflow_run_id: str | None
    mlflow_experiment: str | None
    error: str | None


async def finish_optimization_job(
    db: SessionFactory,
    job_id: UUID,
    *,
    status: TerminalStatus,
    stage: str,
    **outcome: Unpack[_JobOutcome],
) -> OptimizationJob | None:
    if outcome.keys() - _JobOutcome.__annotations__.keys():
        raise TypeError("Unknown job outcome field")
    return await _update_active_job(
        db, job_id, OptimizationJob, status=status, stage=stage, finished_at=func.now(), **outcome
    )


async def request_optimization_job_cancel(
    db: SessionFactory, job_id: UUID
) -> OptimizationJob | None:
    async with db.begin() as connection:
        job = await connection.get(OptimizationJob, job_id, with_for_update=True)
        if job is None:
            return None
        if job.status in ("queued", "running"):
            job.cancel_requested = True
            if job.status == "queued":
                job.stage = "cancelling"
        return job


async def reap_stale_optimization_jobs(db: SessionFactory, timeout_seconds: int) -> int:
    cutoff = func.now() - timedelta(seconds=timeout_seconds)
    last_activity = func.coalesce(
        OptimizationJob.heartbeat_at,
        OptimizationJob.started_at,
        OptimizationJob.created_at,
    )
    async with db.begin() as connection:
        result = await connection.execute(
            update(OptimizationJob)
            .where(
                ACTIVE_JOBS,
                last_activity < cutoff,
            )
            .values(
                status="failed",
                stage="failed",
                error="Optimization job timed out or worker restarted",
                finished_at=func.now(),
            )
        )
        return max(getattr(result, "rowcount", 0) or 0, 0)


async def list_optimization_jobs(
    db: SessionFactory,
    *,
    target: OptimizationJobTarget | None = None,
    status: OptimizationJobStatus | None = None,
    limit: int = 50,
) -> list[OptimizationJob]:
    async with db() as connection:
        query = select(OptimizationJob).where(OptimizationJob.memory_id.is_(None))
        if target is not None:
            query = query.where(OptimizationJob.target == target)
        if status is not None:
            query = query.where(OptimizationJob.status == status)
        rows = await connection.scalars(
            query.order_by(OptimizationJob.created_at.desc(), OptimizationJob.id.desc()).limit(
                limit
            )
        )
        return list(rows)


async def get_optimization_job(db: SessionFactory, job_id: UUID) -> OptimizationJob | None:
    async with db() as connection:
        return await connection.get(OptimizationJob, job_id)


async def promote_optimization_artifact(
    db: SessionFactory,
    *,
    target: OptimizationTarget,
    job_id: UUID,
    artifact_object_key: str,
    artifact_sha256: str,
    artifact_size_bytes: int,
    resolved_decision_model: str | None,
    decision_provider_id: UUID | None = None,
    program_kind: str | None = None,
    rlm_incumbent: IncumbentIdentity | None = None,
    rlm_fallback: IncumbentIdentity | None = None,
) -> OptimizationPromotion:
    with _on_conflict(
        _OPT_PROMOTION_LOCK_INDEX,
        OptimizationConflictError(f"Target '{target}' has a concurrent promotion in progress"),
    ):
        async with db.begin() as connection:
            await _lock_decision_provider(connection, decision_provider_id)
            active = await _lock_active_promotion(connection, target)
            if target == "rlm":
                if rlm_incumbent is None:
                    raise StaleRlmIncumbentError(
                        "This candidate lacks an incumbent snapshot. Start a new optimization job."
                    )
                _check_rlm_promotion_identity(active, rlm_incumbent)
                if active is None and rlm_incumbent != rlm_fallback:
                    raise StaleRlmIncumbentError(
                        "The serving RLM changed. Start a new optimization job."
                    )
            if active is not None:
                active.active = False
                active.rolled_back_at = func.now()
            await connection.flush()
            effective_program_kind = (
                program_kind if program_kind is not None else ("rlm" if target == "rlm" else None)
            )
            promotion = OptimizationPromotion(
                target=target,
                job_id=job_id,
                artifact_object_key=artifact_object_key,
                artifact_sha256=artifact_sha256,
                artifact_size_bytes=artifact_size_bytes,
                resolved_decision_model=resolved_decision_model,
                decision_provider_id=decision_provider_id,
                program_kind=effective_program_kind,
                active=True,
            )
            connection.add(promotion)
            return promotion


_FLOATING_SQL_VALUES = tuple(
    sorted(
        llm_registry.FLOATING_DECISION_MODELS
        | {"jev-latest", "jev-preview", "typesafe/jev-latest", "typesafe/jev-preview"}
    )
)


def eligible_reanchor_promotion_clause():
    """SQL predicate matching ReAnchor promotions pinned to an existing exact model snapshot."""
    trimmed = func.lower(func.btrim(OptimizationPromotion.resolved_decision_model, " \t\r\n"))
    tail = func.btrim(func.regexp_replace(trimmed, r"^.*[:/]", ""), " \t\r\n")
    return (
        OptimizationPromotion.decision_provider_id.is_not(None)
        & OptimizationPromotion.resolved_decision_model.is_not(None)
        & (trimmed != "")
        & trimmed.not_in(_FLOATING_SQL_VALUES)
        & tail.not_in(("jev-latest", "jev-preview"))
        & select(LLMProvider.id)
        .where(LLMProvider.id == OptimizationPromotion.decision_provider_id)
        .exists()
    )


def _previous_promotion_query(target: OptimizationTarget, current: OptimizationPromotion):
    query = (
        select(OptimizationPromotion)
        .where(
            OptimizationPromotion.target == target,
            OptimizationPromotion.active.is_(False),
            tuple_(OptimizationPromotion.promoted_at, OptimizationPromotion.id)
            < tuple_(current.promoted_at, current.id),
        )
        .order_by(OptimizationPromotion.promoted_at.desc(), OptimizationPromotion.id.desc())
        .limit(1)
    )
    if target in {"skills", "memory"}:
        query = query.where(eligible_reanchor_promotion_clause())
    return query


async def _peek_rollback_provider(
    connection: AsyncSession, target: OptimizationTarget
) -> UUID | None:
    if target not in {"skills", "memory"}:
        return None
    active = await connection.scalar(
        select(OptimizationPromotion).where(
            OptimizationPromotion.target == target, OptimizationPromotion.active.is_(True)
        )
    )
    if active is None:
        return None
    candidate = await connection.scalar(_previous_promotion_query(target, active))
    return candidate.decision_provider_id if candidate is not None else None


async def _activate_reanchor_previous(
    connection: AsyncSession,
    target: OptimizationTarget,
    current: OptimizationPromotion,
    provider: LLMProvider | None,
) -> OptimizationPromotion | None:
    candidate = await connection.scalar(_previous_promotion_query(target, current))
    if candidate is None:
        return None
    if (
        provider is None
        or candidate.decision_provider_id != provider.id
        or llm_registry.is_floating_decision_model(
            candidate.resolved_decision_model, dialect=provider.dialect
        )
    ):
        raise OptimizationConflictError("Previous promotion changed during rollback; retry")
    previous = await connection.get(
        OptimizationPromotion,
        candidate.id,
        with_for_update=True,
        populate_existing=True,
    )
    if (
        previous is None
        or previous.active
        or previous.decision_provider_id != provider.id
        or llm_registry.is_floating_decision_model(
            previous.resolved_decision_model, dialect=provider.dialect
        )
    ):
        raise OptimizationConflictError("Previous promotion changed during rollback; retry")
    previous.active = True
    previous.rolled_back_at = None
    return previous


async def rollback_optimization_target(
    db: SessionFactory,
    target: OptimizationTarget,
    *,
    mode: Literal["previous", "env"] = "previous",
) -> OptimizationPromotion | None:
    with _on_conflict(
        _OPT_PROMOTION_LOCK_INDEX,
        OptimizationConflictError(
            f"Target '{target}' has a concurrent promotion or rollback in progress"
        ),
    ):
        async with db.begin() as connection:
            provider: LLMProvider | None = None
            if mode == "previous" and target in {"skills", "memory"}:
                # Lock provider before active promotion to match promote and delete lock order.
                peeked_provider_id = await _peek_rollback_provider(connection, target)
                if peeked_provider_id is not None:
                    provider = await connection.get(
                        LLMProvider,
                        peeked_provider_id,
                        with_for_update={"read": True, "key_share": True},
                    )
            current = await _lock_active_promotion(connection, target)
            if current is None:
                return None
            current.active = False
            current.rolled_back_at = func.now()
            await connection.flush()
            if mode != "previous":
                return None
            if target in {"skills", "memory"}:
                return await _activate_reanchor_previous(connection, target, current, provider)
            previous = await connection.scalar(
                _previous_promotion_query(target, current).with_for_update()
            )
            if previous is None:
                return None
            previous.active = True
            previous.rolled_back_at = None
            return previous


async def list_active_optimization_promotions(
    db: SessionFactory,
) -> dict[str, OptimizationPromotion]:
    async with db() as connection:
        rows = await connection.scalars(
            select(OptimizationPromotion).where(OptimizationPromotion.active.is_(True))
        )
        return {row.target: row for row in rows}
