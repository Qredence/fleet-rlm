"""What the memory gate saves, updates and skips."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import dspy
import pytest

from fleet_rlm.memory import DistillMemory, MemoryGate, consolidate_memory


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
    settings, tmp_path, monkeypatch, value, action, probability, scope, saved_action, approved
):
    selected = dspy.LM("openai/selected")
    gate = dspy.Predict(MemoryGate)
    gate.fields = {"worth_saving": {"threshold": 0.6}}
    path = tmp_path / "gate.json"
    gate.save(path)
    settings = settings.model_copy(update={"memory_gate_path": path})
    called = []

    async def predict(self, **kwargs):
        called.append(self.signature)
        assert len(kwargs["existing_memories"]) == 3
        assert len(kwargs["task"]) == 2000
        if self.signature is DistillMemory:
            assert dspy.settings.lm is selected
            assert kwargs["scope"] == scope
            return SimpleNamespace(content="The CSV uses EUR.", supersedes_id="current")
        assert self.fields["worth_saving"]["threshold"] == 0.6
        assert kwargs["lm"].model == "typesafe:jev-latest"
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
        settings, "x" * 3000, "EUR", memories, on_save=save, sub_lm=selected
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
