"""Calibration provenance signal for skill and memory gates (issue #722)."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from fleet_rlm import db
from fleet_rlm.config import Settings
from fleet_rlm.http.models import _merge_settings
from fleet_rlm.http.settings import WORKSPACE_DECISION_PROVIDER, _gate_calibration

PINNED = "typesafe:jev-1.14.0"
OTHER = "typesafe:jev-1.15.0"


@pytest.fixture
def base() -> Settings:
    return Settings(
        _env_file=None,
        TAVILY_API_KEY=None,
        database_url="postgresql://localhost/unused",
        database_direct_url="postgresql://localhost/unused",
        daytona_api_key="offline",
        llm_model="openai/gpt-4o-mini",
        sub_llm_model="openai/gpt-4o-mini",
        llm_api_key="offline",
        decision_model=PINNED,
    )


@pytest.fixture
def runtime() -> SimpleNamespace:
    return SimpleNamespace(sessionmaker=object())


def _calibration_file(tmp_path: Path, model: str) -> Path:
    path = tmp_path / "skills.json"
    path.write_text(json.dumps({"version": 2, "decision_model": model, "thresholds": {}}))
    return path


def _promotion(model: str | None, provider_id=None) -> SimpleNamespace:
    return SimpleNamespace(resolved_decision_model=model, decision_provider_id=provider_id)


async def test_no_gate_is_reported_as_none(runtime, base) -> None:
    gate = await _gate_calibration(runtime, base, "skills", None, None)
    assert gate.state == "none"


async def test_local_skill_calibration_refreshes_with_decision_model_overrides(
    runtime, base, tmp_path: Path
) -> None:
    path = _calibration_file(tmp_path, PINNED)

    matching = await _gate_calibration(runtime, base, "skills", None, path)
    # Local calibration records no provider, so a matching model is not proof.
    assert matching.state == "unknown"
    assert matching.source == "local"
    assert matching.calibrated_model == matching.active_model == PINNED
    assert matching.active_provider == WORKSPACE_DECISION_PROVIDER

    changed = _merge_settings(base, {"decision_model": OTHER})
    mismatch = await _gate_calibration(runtime, changed, "skills", None, path)
    assert mismatch.state == "mismatch"
    assert (mismatch.calibrated_model, mismatch.active_model) == (PINNED, OTHER)
    assert "not loaded by chat serving" in mismatch.detail
    assert "Using native DSPy defaults." in mismatch.detail

    floating = _merge_settings(base, {"decision_model": "typesafe:jev-latest"})
    assert (await _gate_calibration(runtime, floating, "skills", None, path)).state == "floating"


async def test_local_gates_without_metadata_are_unknown(runtime, base, tmp_path: Path) -> None:
    unreadable = tmp_path / "broken.json"
    unreadable.write_text("not json")
    skills = await _gate_calibration(runtime, base, "skills", None, unreadable)
    assert skills.state == "unknown"
    assert skills.calibrated_model is None

    memory = await _gate_calibration(runtime, base, "memory", None, tmp_path / "gate.json")
    assert memory.state == "unknown"
    assert "doesn't record" in memory.detail


async def test_promoted_gate_pinned_to_existing_provider_is_verified(
    runtime, base, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = SimpleNamespace(
        id=uuid4(), name="Decision A", dialect="typesafe", api_mode="auto", default_model=None
    )
    monkeypatch.setattr(db, "get_llm_provider", AsyncMock(return_value=provider))
    gate = await _gate_calibration(
        runtime, base, "memory", _promotion(OTHER, provider.id), Path("ignored")
    )
    assert gate.state == "verified"
    assert gate.source == "promoted"
    assert gate.calibrated_provider == gate.active_provider == "Decision A"
    # A pinned promotion runs on its own model even when the workspace model differs.
    assert gate.active_model == OTHER


async def test_promoted_gate_mirrors_runtime_fallback_and_floating_provider_refs(
    runtime, base, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = SimpleNamespace(
        id=uuid4(), name="Decision A", dialect="typesafe", api_mode="auto", default_model=OTHER
    )
    monkeypatch.setattr(db, "get_llm_provider", AsyncMock(return_value=provider))

    unpinned_with_provider = await _gate_calibration(
        runtime, base, "memory", _promotion(None, provider.id), None
    )
    assert unpinned_with_provider.state == "unknown"
    assert unpinned_with_provider.active_provider == WORKSPACE_DECISION_PROVIDER
    assert unpinned_with_provider.active_model == PINNED
    assert "Using native DSPy defaults." in unpinned_with_provider.detail

    monkeypatch.setattr(db, "get_llm_provider", AsyncMock(return_value=None))
    mismatch_workspace = await _gate_calibration(runtime, base, "skills", _promotion(OTHER), None)
    assert mismatch_workspace.state == "mismatch"
    assert mismatch_workspace.calibrated_model == OTHER
    assert mismatch_workspace.active_model == PINNED

    floating_workspace = _merge_settings(base, {"decision_model": "typesafe:jev-latest"})
    floating_legacy = await _gate_calibration(
        runtime, floating_workspace, "skills", _promotion(OTHER), None
    )
    assert floating_legacy.state == "floating"
    assert floating_legacy.active_model == "typesafe:jev-latest"

    provider_id = uuid4()
    provider_ref = _merge_settings(base, {"decision_model": f"provider/{provider_id}/jev-latest"})
    monkeypatch.setattr(
        db,
        "get_llm_provider",
        AsyncMock(
            return_value=SimpleNamespace(
                id=provider_id,
                name="TS Provider",
                dialect="typesafe",
                api_mode="auto",
                default_model=None,
            )
        ),
    )
    floating_provider = await _gate_calibration(
        runtime, provider_ref, "skills", _promotion(OTHER), None
    )
    assert floating_provider.state == "floating"
    assert floating_provider.active_model == "typesafe:jev-latest"
    assert floating_provider.active_provider == "TS Provider"


async def test_promoted_gate_states(runtime, base, monkeypatch: pytest.MonkeyPatch) -> None:
    lookup = AsyncMock(return_value=None)
    monkeypatch.setattr(db, "get_llm_provider", lookup)

    floating = await _gate_calibration(
        runtime, base, "memory", _promotion("typesafe:jev-latest"), None
    )
    assert floating.state == "floating"

    unpinned = await _gate_calibration(runtime, base, "memory", _promotion(None), None)
    assert unpinned.state == "unknown"
    assert unpinned.active_model == PINNED

    no_provider = await _gate_calibration(runtime, base, "skills", _promotion(PINNED), None)
    assert no_provider.state == "unknown"
    lookup.assert_not_awaited()

    deleted = await _gate_calibration(runtime, base, "skills", _promotion(PINNED, uuid4()), None)
    assert deleted.state == "mismatch"
    assert deleted.calibrated_provider == "a deleted provider"
    assert deleted.active_provider == WORKSPACE_DECISION_PROVIDER
