"""Promoted incumbents, active artifacts and the optimization overview."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import dspy
from sqlalchemy import or_, select, tuple_

from .. import db as store
from .. import llm_registry, memory, opt_datasets, rlm
from ..config import Settings
from ..opt_spec import (
    OptimizationTarget,
    RlmIncumbent,
    snapshot,
)
from ..skills import read_skill_calibration
from .cache import materialize_artifact
from .common import OptimizationRuntimeLike

_LOG = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ActiveArtifacts:
    """Resolved per-turn settings, RLM state, and per-target ReAnchor decision LMs."""

    settings: Settings
    rlm_state: dict[str, Any] | None
    skills_decision_lm: dspy.BaseLM | None = None
    memory_decision_lm: dspy.BaseLM | None = None


@dataclass(frozen=True, slots=True)
class OverviewTargetData:
    target: OptimizationTarget
    active_promotion: store.OptimizationPromotion | None
    previous_promotion: store.OptimizationPromotion | None
    latest_scored_job: store.OptimizationJob | None
    latest_job: store.OptimizationJob | None
    active_job: store.OptimizationJob | None


@dataclass(frozen=True, slots=True)
class OverviewData:
    workspace_overrides: dict[str, Any]
    targets: dict[OptimizationTarget, OverviewTargetData]
    jobs_by_id: dict[UUID, store.OptimizationJob]
    provider_names: dict[UUID, str]


# Per-turn active artifact & per-target ReAnchor decision LM resolution


async def _promoted_rlm_state(
    runtime: OptimizationRuntimeLike, settings: Settings, promotion: store.OptimizationPromotion
) -> dict[str, Any]:
    if promotion.program_kind == "flex":
        raise ValueError("A Flex promotion cannot supply RLM state")
    digest = promotion.artifact_sha256
    cached = runtime.rlm_state_cache.get(digest)
    if cached is not None:
        return cached
    path = await materialize_artifact(
        runtime,
        object_key=promotion.artifact_object_key,
        sha256=digest,
        size_bytes=promotion.artifact_size_bytes,
    )
    state = await asyncio.to_thread(rlm.read_rlm_state, path, settings, runtime.sub_lm)
    if len(runtime.rlm_state_cache) >= 8:
        runtime.rlm_state_cache.pop(next(iter(runtime.rlm_state_cache)))
    runtime.rlm_state_cache[digest] = state
    return state


async def fallback_rlm_incumbent(runtime: OptimizationRuntimeLike) -> RlmIncumbent:
    state = runtime.optimized_program_state
    canonical = await asyncio.to_thread(
        rlm.canonical_rlm_state, runtime.settings, runtime.sub_lm, state
    )
    return snapshot(canonical, source="configured" if state is not None else "default")


async def _resolve_rlm_incumbent(runtime: OptimizationRuntimeLike) -> RlmIncumbent:
    promotions = await store.list_active_optimization_promotions(runtime.sessionmaker)
    if (promotion := promotions.get("rlm")) is None:
        return await fallback_rlm_incumbent(runtime)
    state = await _promoted_rlm_state(runtime, runtime.settings, promotion)
    canonical = await asyncio.to_thread(
        rlm.canonical_rlm_state, runtime.settings, runtime.sub_lm, state
    )
    return snapshot(
        canonical,
        source="promotion",
        promotion_id=promotion.id,
        artifact_sha256=promotion.artifact_sha256,
    )


def _validate_artifact_sync(
    settings: Settings,
    sub_lm: dspy.BaseLM,
    target: OptimizationTarget,
    path: Path,
    decision_model: str | None,
) -> None:
    if target == "skills":
        read_skill_calibration(path).validate_decision_model(decision_model)
        return
    if target == "rlm":
        rlm.read_rlm_state(path, settings, sub_lm)
    else:
        if (
            not decision_model
            or decision_model != decision_model.strip()
            or llm_registry.is_floating_decision_model(decision_model)
        ):
            raise ValueError("Memory gate calibration requires an exact decision model snapshot")
        if not isinstance(json.loads(path.read_text(encoding="utf-8")), dict):
            raise ValueError("Artifact file must contain a JSON object")
        dspy.Predict(memory.MemoryGate).load(path)


async def validate_artifact_before_promote(
    runtime: OptimizationRuntimeLike,
    *,
    target: OptimizationTarget,
    object_key: str,
    sha256: str,
    size_bytes: int,
    decision_model: str | None,
) -> Path:
    """Materialize and validate an artifact off the event loop before live promotion."""
    path = await materialize_artifact(
        runtime,
        object_key=object_key,
        sha256=sha256,
        size_bytes=size_bytes,
    )
    await asyncio.to_thread(
        _validate_artifact_sync,
        runtime.settings,
        runtime.sub_lm,
        target,
        path,
        decision_model,
    )
    return path


async def _resolve_promotion_decision_lm(
    runtime: OptimizationRuntimeLike,
    promo: store.OptimizationPromotion,
) -> dspy.BaseLM:
    """Resolve a ReAnchor promotion's pinned (decision_provider_id, resolved_decision_model)."""
    model = llm_registry.normalize_decision_model(promo.resolved_decision_model)
    if (
        not promo.decision_provider_id
        or not model
        or llm_registry.is_floating_decision_model(model)
    ):
        raise ValueError("Calibration requires a pinned provider and model")
    provider = await store.get_llm_provider(runtime.sessionmaker, promo.decision_provider_id)
    if provider is None:
        raise ValueError("Missing calibration provider")
    lm = llm_registry.build_dspy_lm(
        cast(llm_registry.ProviderDialect, provider.dialect),
        cast(llm_registry.ProviderApiMode, provider.api_mode),
        model,
        api_key=llm_registry.decrypt_secret(provider.api_key_ciphertext, runtime.settings)
        if provider.api_key_ciphertext
        else llm_registry.KEYLESS_API_KEY,
        base_url=provider.base_url,
    )
    if llm_registry.is_floating_decision_model(lm.model):
        raise ValueError("Calibration requires an exact decision model snapshot")
    return lm


async def resolve_active_artifacts(
    runtime: OptimizationRuntimeLike,
    effective: Settings,
    *,
    targets: tuple[OptimizationTarget, ...] = ("skills", "memory", "rlm"),
) -> ActiveArtifacts:
    """Overlay live promoted artifacts & per-target ReAnchor LMs without blocking or crashing."""
    # Local gate files lack verified provider provenance.
    effective = effective.model_copy(update={"skill_selector_path": None, "memory_gate_path": None})
    try:
        promotions = await store.list_active_optimization_promotions(runtime.sessionmaker)
    except Exception as error:
        _LOG.warning(
            "Could not load active optimization promotions (%s); using fallback artifacts",
            type(error).__name__,
        )
        return ActiveArtifacts(settings=effective, rlm_state=runtime.optimized_program_state)

    updated = effective
    rlm_state = runtime.optimized_program_state
    decisions: dict[str, dspy.BaseLM | None] = {}
    for target in targets:
        promo = promotions.get(target)
        if promo is None:
            continue
        try:
            if target == "rlm":
                if promo.program_kind == "flex":
                    _LOG.warning("Skipping unsupported Flex promotion %s", promo.id)
                else:
                    rlm_state = await _promoted_rlm_state(runtime, updated, promo)
                continue

            decision = await _resolve_promotion_decision_lm(runtime, promo)
            path = await materialize_artifact(
                runtime,
                object_key=promo.artifact_object_key,
                sha256=promo.artifact_sha256,
                size_bytes=promo.artifact_size_bytes,
            )
            if target == "skills":
                calibration = await asyncio.to_thread(read_skill_calibration, path)
                calibration.validate_decision_model(decision.model)
            field = "skill_selector_path" if target == "skills" else "memory_gate_path"
            updated = updated.model_copy(update={field: path})
            decisions[target] = decision
        except Exception as error:
            _LOG.warning(
                "Could not materialize promoted %s artifact %s (%s); falling back to defaults",
                target,
                promo.artifact_sha256[:12],
                type(error).__name__,
            )

    return ActiveArtifacts(
        settings=updated,
        rlm_state=rlm_state,
        skills_decision_lm=decisions.get("skills"),
        memory_decision_lm=decisions.get("memory"),
    )


# Single-session overview query (no N+1, no 100-row cutoff)


async def load_overview_data(sessionmaker: store.SessionFactory) -> OverviewData:
    """Fetch workspace overrides, active/previous promotions, latest & active jobs in 1 session."""
    async with sessionmaker() as db:
        settings_row = await db.get(store.WorkspaceSettings, 1)
        overrides = dict(settings_row.overrides_json or {}) if settings_row else {}

        async def by_target(query):
            return {row.target: row for row in await db.scalars(query)}

        promo = store.OptimizationPromotion
        active_by_target = await by_target(select(promo).where(promo.active.is_(True)))
        previous_by_target = {}
        if active_by_target:
            earlier = [
                (promo.target == target)
                & (tuple_(promo.promoted_at, promo.id) < tuple_(active.promoted_at, active.id))
                for target, active in active_by_target.items()
            ]
            previous_by_target = await by_target(
                select(promo)
                .distinct(promo.target)
                .where(
                    promo.active.is_(False),
                    or_(*earlier),
                    (promo.target == "rlm") | store.eligible_reanchor_promotion_clause(),
                )
                .order_by(promo.target, promo.promoted_at.desc(), promo.id.desc())
            )

        job = store.OptimizationJob
        latest_query = (
            select(job)
            .distinct(job.target)
            .order_by(job.target, job.created_at.desc(), job.id.desc())
        )
        latest_by_target = await by_target(latest_query)
        scored_by_target = await by_target(
            latest_query.where(job.status == "completed", job.optimized_score.is_not(None))
        )
        active_job_by_target = await by_target(select(job).where(store.ACTIVE_JOBS))
        jobs_by_id = {
            row.id: row for row in (*latest_by_target.values(), *active_job_by_target.values())
        }
        promotions = (*active_by_target.values(), *previous_by_target.values())
        missing = {row.job_id for row in promotions} - jobs_by_id.keys()
        if missing:
            for row in await db.scalars(select(job).where(job.id.in_(missing))):
                jobs_by_id[row.id] = row

        provider = store.LLMProvider
        provider_ids = {row.decision_provider_id for row in promotions} - {None}
        provider_names = {}
        if provider_ids:
            rows = await db.execute(
                select(provider.id, provider.name).where(provider.id.in_(provider_ids))
            )
            provider_names = dict(rows.all())

    targets: dict[OptimizationTarget, OverviewTargetData] = {}
    for target in opt_datasets.VALID_OPT_TARGETS:
        targets[target] = OverviewTargetData(
            target=target,
            active_promotion=active_by_target.get(target),
            previous_promotion=previous_by_target.get(target),
            latest_job=latest_by_target.get(target),
            latest_scored_job=scored_by_target.get(target),
            active_job=active_job_by_target.get(target),
        )
    return OverviewData(
        workspace_overrides=overrides,
        targets=targets,
        jobs_by_id=jobs_by_id,
        provider_names=provider_names,
    )
