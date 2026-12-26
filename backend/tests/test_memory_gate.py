"""What the memory gate saves, updates and skips."""

from importlib.metadata import version
from types import SimpleNamespace
from typing import Literal
from unittest.mock import AsyncMock

import dspy
import pytest
from dspy import AdapterParseError
from pydantic import ValidationError

from fleet_rlm.memory import (
    DistillMemory,
    MemoryCalibration,
    MemoryGate,
    consolidate_memory,
    memory_calibration,
    memory_calibration_applies,
    memory_criteria_sha256,
    memory_gate,
)

EXACT_MODEL = "typesafe:jev-1.14.0"


@pytest.mark.parametrize(
    ("value", "action", "probability", "scope", "saved_action", "approved"),
    [
        (False, "insert", 0.4, "global", "skip", False),
        (True, "skip", 0.99, "global", "skip", False),
        (True, "update", 0.899, "session", "insert", False),
        (True, "update", 0.90, "session", "update", True),
        (True, "update", 0.99, "global", "insert", True),
        (True, "insert", None, "global", "insert", False),
    ],
)
async def test_memory_gate(
    settings, monkeypatch, value, action, probability, scope, saved_action, approved
):
    selected = dspy.LM("openai/selected")
    gate = dspy.Predict(MemoryGate)
    gate.fields = {"worth_saving": {"threshold": 0.6}}
    state = memory_calibration(gate, EXACT_MODEL).model_dump(mode="json")
    called = []

    async def predict(self, **kwargs):
        called.append(self.signature)
        assert len(kwargs["existing_memories"]) == 3
        assert len(kwargs["task"]) == 2000
        if self.signature is DistillMemory:
            assert dspy.settings.lm is selected
            assert isinstance(dspy.settings.adapter, dspy.JSONAdapter)
            assert kwargs["config"] == {"cache": False}
            assert kwargs["scope"] == scope
            return SimpleNamespace(content="The CSV uses EUR.", supersedes_id="current")
        assert self.fields["worth_saving"]["threshold"] == 0.6
        assert kwargs["lm"].model == EXACT_MODEL
        return SimpleNamespace(
            worth_saving=SimpleNamespace(value=value, probability=probability),
            action=SimpleNamespace(value=action),
            scope=SimpleNamespace(value=scope),
        )

    monkeypatch.setattr(dspy.Predict, "aforward", predict)
    save = AsyncMock()
    memories = [
        {"id": item, "content": "Uses USD", "scope": "session"}
        for item in ["current", "two", "three", "four"]
    ]
    candidate = await consolidate_memory(
        settings,
        "x" * 3000,
        "EUR",
        memories,
        on_save=save,
        sub_lm=selected,
        decision_lm=dspy.LM(EXACT_MODEL),
        state=state,
    )
    assert (candidate.action, candidate.scope, candidate.approved) == (
        saved_action,
        scope,
        approved,
    )
    assert candidate.worth_saving == value and candidate.probability == probability
    if saved_action == "skip":
        save.assert_not_awaited()
        assert len(called) == 1
    else:
        save.assert_awaited_once_with(candidate)
        assert len(called) == 2 and called[-1] is DistillMemory
        assert candidate.content == "The CSV uses EUR."
        assert candidate.supersedes_id == ("current" if saved_action == "update" else None)


async def test_memory_gate_updates_pending_in_place_without_touching_approved(
    settings, monkeypatch
):
    seen_statuses: list[list[str]] = []

    async def predict(self, **kwargs):
        if self.signature is DistillMemory:
            target_id = kwargs["existing_memories"][0]["id"]
            return SimpleNamespace(content="Refined memory fact.", supersedes_id=target_id)
        seen_statuses.append([item["status"] for item in kwargs["existing_memories"]])
        return SimpleNamespace(
            worth_saving=SimpleNamespace(value=True, probability=0.75),
            action=SimpleNamespace(value="update"),
            scope=SimpleNamespace(value="global"),
        )

    monkeypatch.setattr(dspy.Predict, "aforward", predict)
    pending_candidate = await consolidate_memory(
        settings,
        "remember it",
        "Remembered.",
        [{"id": "pending-1", "content": "Old pending.", "scope": "global", "approved": False}],
        decision_lm=dspy.LM("typesafe:jev-latest"),
    )
    assert pending_candidate.action == "update"
    assert pending_candidate.supersedes_id == "pending-1"
    assert pending_candidate.approved is False

    approved_candidate = await consolidate_memory(
        settings,
        "remember it",
        "Remembered.",
        [{"id": "approved-1", "content": "Approved rule.", "scope": "global", "approved": True}],
        decision_lm=dspy.LM("typesafe:jev-latest"),
    )
    assert approved_candidate.action == "insert"
    assert approved_candidate.supersedes_id is None
    assert approved_candidate.approved is False
    assert seen_statuses == [["pending"], ["approved"]]


def test_memory_calibration_v2_validation_and_fallbacks():
    tuned = dspy.Predict(MemoryGate)
    tuned.fields = {
        "worth_saving": {"threshold": 0.35},
        "action": {"weights": {"insert": 1.2, "update": 0.8, "skip": 1.0}},
        "scope": {"weights": {"global": 1.1, "session": 0.9}},
    }
    calibration = memory_calibration(tuned, EXACT_MODEL)
    assert calibration.version == 2
    assert calibration.dspy_version == version("dspy")
    assert calibration.criteria_sha256 == memory_criteria_sha256()

    dumped = calibration.model_dump(mode="json")
    restored = memory_gate(dumped, EXACT_MODEL)
    assert restored.fields == tuned.fields
    assert restored.signature.instructions == MemoryGate.instructions

    # Legacy v1 state (including stale instructions) silently falls back without altering signature.
    legacy_gate_state = tuned.dump_state()
    legacy_gate_state["signature"]["instructions"] = "Stale instructions from v1."
    legacy_v1 = {"decision_model": EXACT_MODEL, "gate": legacy_gate_state}
    fallback = memory_gate(legacy_v1, EXACT_MODEL)
    assert fallback.fields == {}
    assert fallback.signature.instructions == MemoryGate.instructions

    # Wrong model, blank/None model, floating model, or stale criteria digest all fall back.
    for model in ("typesafe:jev-1.15.0", f"  {EXACT_MODEL}  ", "", None):
        assert memory_gate(dumped, model).fields == {}
    for floating in ("typesafe:jev-latest", "typesafe/jev-preview"):
        floating_state = dumped | {"decision_model": floating}
        assert memory_gate(floating_state, floating).fields == {}
    stale_digest = dumped | {"criteria_sha256": "0" * 64}
    assert memory_gate(stale_digest, EXACT_MODEL).fields == {}

    # Tampered field overrides (including instructions/criteria injection) fail validation.
    for bad_fields in (
        {"worth_saving": {"threshold": 0.6, "instructions": "Injected"}},
        {"worth_saving": {"threshold": 0.6, "criteria": {"true": "Injected"}}},
        {"worth_saving": {"threshold": 1.5}},
        {"worth_saving": {"threshold": True}},
        {"action": {"weights": {"insert": 0.0, "update": 0.0, "skip": 0.0}}},
        {"action": {"weights": {"unknown": 1.0}}},
        {"unknown_field": {"threshold": 0.5}},
    ):
        tampered = dumped | {"fields": bad_fields}
        with pytest.raises(ValidationError):
            MemoryCalibration.model_validate(tampered)
        assert memory_gate(tampered, EXACT_MODEL).fields == {}


def test_memory_calibration_applies():
    tuned = dspy.Predict(MemoryGate)
    tuned.fields = {"worth_saving": {"threshold": 0.42}}
    valid = memory_calibration(tuned, EXACT_MODEL).model_dump(mode="json")

    assert memory_calibration_applies(valid, EXACT_MODEL) is True
    assert memory_calibration_applies(None, EXACT_MODEL) is False
    for model in ("typesafe:jev-1.15.0", f"  {EXACT_MODEL}  ", "", None):
        assert memory_calibration_applies(valid, model) is False
    for floating in ("typesafe:jev-latest", "typesafe/jev-preview"):
        assert memory_calibration_applies(valid | {"decision_model": floating}, floating) is False
    assert memory_calibration_applies(valid | {"criteria_sha256": "0" * 64}, EXACT_MODEL) is False
    legacy_v1 = {"decision_model": EXACT_MODEL, "gate": tuned.dump_state()}
    assert memory_calibration_applies(legacy_v1, EXACT_MODEL) is False
    tampered = valid | {"fields": {"worth_saving": {"threshold": 2.0}}}
    assert memory_calibration_applies(tampered, EXACT_MODEL) is False


@pytest.mark.parametrize(
    "decision",
    [
        SimpleNamespace(
            worth_saving=SimpleNamespace(value="yes", probability=0.8),
            action=SimpleNamespace(value="insert"),
            scope=SimpleNamespace(value="global"),
        ),
        SimpleNamespace(
            worth_saving=SimpleNamespace(value=True, probability=-0.1),
            action=SimpleNamespace(value="insert"),
            scope=SimpleNamespace(value="global"),
        ),
        SimpleNamespace(
            worth_saving=SimpleNamespace(value=True, probability=1.1),
            action=SimpleNamespace(value="insert"),
            scope=SimpleNamespace(value="global"),
        ),
        SimpleNamespace(
            worth_saving=SimpleNamespace(value=True, probability=float("nan")),
            action=SimpleNamespace(value="insert"),
            scope=SimpleNamespace(value="global"),
        ),
        SimpleNamespace(
            worth_saving=SimpleNamespace(value=True, probability=True),
            action=SimpleNamespace(value="insert"),
            scope=SimpleNamespace(value="global"),
        ),
        SimpleNamespace(
            worth_saving=SimpleNamespace(value=True, probability=0.8),
            action=SimpleNamespace(value="delete"),
            scope=SimpleNamespace(value="global"),
        ),
        SimpleNamespace(
            worth_saving=SimpleNamespace(value=True, probability=0.8),
            action=SimpleNamespace(value="insert"),
            scope=SimpleNamespace(value="organization"),
        ),
    ],
)
async def test_consolidate_memory_rejects_invalid_decision_evidence(
    settings, monkeypatch, decision
):
    async def predict(self, **kwargs):
        return decision

    monkeypatch.setattr(dspy.Predict, "aforward", predict)
    with pytest.raises(ValueError, match="Invalid memory gate decision"):
        await consolidate_memory(settings, "task", "answer", [], decision_lm=dspy.LM(EXACT_MODEL))


async def test_memory_approval_stays_independent_of_reanchor_threshold(settings, monkeypatch):
    tuned = dspy.Predict(MemoryGate)
    tuned.fields = {"worth_saving": {"threshold": 0.40}}
    state = memory_calibration(tuned, EXACT_MODEL).model_dump(mode="json")
    probabilities = iter([0.80, 0.90])

    async def predict(self, **kwargs):
        if self.signature is DistillMemory:
            return SimpleNamespace(content="Remember EUR currency.", supersedes_id=None)
        assert self.fields["worth_saving"]["threshold"] == 0.40
        return SimpleNamespace(
            worth_saving=SimpleNamespace(value=True, probability=next(probabilities)),
            action=SimpleNamespace(value="insert"),
            scope=SimpleNamespace(value="global"),
        )

    monkeypatch.setattr(dspy.Predict, "aforward", predict)
    below = await consolidate_memory(
        settings,
        "remember",
        "done",
        [],
        sub_lm=dspy.LM("openai/sub"),
        decision_lm=dspy.LM(EXACT_MODEL),
        state=state,
    )
    at_threshold = await consolidate_memory(
        settings,
        "remember",
        "done",
        [],
        sub_lm=dspy.LM("openai/sub"),
        decision_lm=dspy.LM(EXACT_MODEL),
        state=state,
    )
    assert below.action == "insert" and below.approved is False
    assert at_threshold.action == "insert" and at_threshold.approved is True


async def test_distill_memory_literal_inputs_and_bounded_parse_retry(settings, monkeypatch):
    assert DistillMemory.input_fields["action"].annotation == Literal["insert", "update", "skip"]
    assert DistillMemory.input_fields["scope"].annotation == Literal["global", "session"]

    attempts = 0
    observed: list[tuple[type[dspy.Adapter], dict]] = []

    async def fail_once(self, **kwargs):
        nonlocal attempts
        if self.signature is MemoryGate:
            return SimpleNamespace(
                worth_saving=SimpleNamespace(value=True, probability=0.95),
                action=SimpleNamespace(value="insert"),
                scope=SimpleNamespace(value="global"),
            )
        attempts += 1
        observed.append((type(dspy.settings.adapter), kwargs["config"]))
        if attempts == 1:
            raise AdapterParseError("JSONAdapter", DistillMemory, "bad json")
        return SimpleNamespace(content="Recovered durable fact.", supersedes_id=None)

    monkeypatch.setattr(dspy.Predict, "aforward", fail_once)
    candidate = await consolidate_memory(
        settings,
        "remember",
        "done",
        [],
        sub_lm=dspy.LM("openai/sub"),
        decision_lm=dspy.LM(EXACT_MODEL),
    )
    assert attempts == 2
    assert candidate.content == "Recovered durable fact."
    assert observed == [
        (dspy.JSONAdapter, {"cache": False}),
        (dspy.JSONAdapter, {"cache": False}),
    ]

    # A second consecutive AdapterParseError stops retrying and propagates.
    double_attempts = 0

    async def fail_always(self, **kwargs):
        nonlocal double_attempts
        if self.signature is MemoryGate:
            return SimpleNamespace(
                worth_saving=SimpleNamespace(value=True, probability=0.95),
                action=SimpleNamespace(value="insert"),
                scope=SimpleNamespace(value="global"),
            )
        double_attempts += 1
        raise AdapterParseError("JSONAdapter", DistillMemory, "still bad json")

    monkeypatch.setattr(dspy.Predict, "aforward", fail_always)
    with pytest.raises(AdapterParseError):
        await consolidate_memory(
            settings,
            "remember",
            "done",
            [],
            sub_lm=dspy.LM("openai/sub"),
            decision_lm=dspy.LM(EXACT_MODEL),
        )
    assert double_attempts == 2
