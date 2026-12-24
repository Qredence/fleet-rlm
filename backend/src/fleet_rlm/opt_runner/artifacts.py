"""Promoted incumbents and the artifacts that serve chat turns."""

from __future__ import annotations

import asyncio
import json
import logging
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
