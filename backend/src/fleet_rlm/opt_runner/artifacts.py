"""Promoted incumbents and the artifacts that serve chat turns."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import dspy

from .. import db as store
from .. import llm, memory, rlm
from ..config import Settings
from ..opt_spec import (
    OptimizationTarget,
    RlmIncumbent,
    snapshot,
)
from ..runtime import Runtime
from ..skills import read_skill_calibration
from .cache import materialize_artifact

_LOG = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ActiveArtifacts:
    """Resolved per-turn settings, RLM state, and per-target ReAnchor decision LMs."""

    settings: Settings
    rlm_state: dict[str, Any] | None
    skills_decision_lm: dspy.BaseLM | None = None
    memory_decision_lm: dspy.BaseLM | None = None


async def _promoted_rlm_state(
    runtime: Runtime, settings: Settings, promotion: store.OptimizationPromotion
) -> dict[str, Any]:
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


async def fallback_rlm_incumbent(runtime: Runtime) -> RlmIncumbent:
    state = runtime.optimized_program_state
    canonical = await asyncio.to_thread(
        rlm.canonical_rlm_state, runtime.settings, runtime.sub_lm, state
    )
    return snapshot(canonical, source="configured" if state is not None else "default")


async def resolve_rlm_incumbent(runtime: Runtime) -> RlmIncumbent:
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
            or llm.is_floating_decision_model(decision_model)
        ):
            raise ValueError("Memory gate calibration requires an exact decision model snapshot")
        if not isinstance(json.loads(path.read_text(encoding="utf-8")), dict):
            raise ValueError("Artifact file must contain a JSON object")
        dspy.Predict(memory.MemoryGate).load(path)


async def validate_artifact_before_promote(
    runtime: Runtime,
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
    runtime: Runtime,
    promo: store.OptimizationPromotion,
) -> dspy.BaseLM:
    """Resolve a ReAnchor promotion's pinned (decision_provider_id, resolved_decision_model)."""
    model = llm.normalize_decision_model(promo.resolved_decision_model)
    if not promo.decision_provider_id or not model or llm.is_floating_decision_model(model):
        raise ValueError("Calibration requires a pinned provider and model")
    provider = await store.get_llm_provider(runtime.sessionmaker, promo.decision_provider_id)
    if provider is None:
        raise ValueError("Missing calibration provider")
    lm = llm.build_dspy_lm(
        provider.dialect,
        provider.api_mode,
        model,
        api_key=llm.decrypt_secret(provider.api_key_ciphertext, runtime.settings)
        if provider.api_key_ciphertext
        else llm.KEYLESS_API_KEY,
        base_url=provider.base_url,
    )
    if llm.is_floating_decision_model(lm.model):
        raise ValueError("Calibration requires an exact decision model snapshot")
    return lm


async def resolve_active_artifacts(
    runtime: Runtime,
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
