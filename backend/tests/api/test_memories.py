"""Memories: reviewing, refining, searching and saving after a turn."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import dspy
import mlflow
import pytest
from dspy.clients.base_lm import GLOBAL_HISTORY
from dspy.utils.dummies import DummyLM
from mlflow.dspy.callback import MlflowCallback
from pydantic import SecretStr
from support.api import PAYLOAD
from support.models import PromptCapture

from fleet_rlm import agent, api, db, skills
from fleet_rlm import memory as memories_api
from fleet_rlm.http import models as http_models


@pytest.mark.parametrize("decision_available", [True, False])
async def test_refine_saved_turn_creates_one_reviewable_memory(
    offline, monkeypatch, caplog, decision_available
):
    run_id = uuid4()
    session_id = offline.store.session_id
    run = db.Run(id=run_id, status="failed", prompt="x" * 2001, ui_parts=[])
    lookup = AsyncMock(return_value=None)
    monkeypatch.setattr(db, "get_turn_for_refinement", lookup)
    content = "When an extract is truncated, search for a narrower source before opening it."
    draft = {"content": content, "evidence_ref": "web_open.truncated", "skill_name": "table"}
    malformed = {"memory": {"content": content}}
    model = DummyLM(
        [
            {"memory": None},
            {"memory": {**draft, "content": " "}},
            {"memory": {**draft, "evidence_ref": "nonexistent"}},
            {"memory": {**draft, "skill_name": "unselected"}},
            {"memory": {"content": " ", "evidence_ref": "nonexistent", "skill_name": "unselected"}},
            malformed,
            malformed,
            malformed,
            {"memory": draft},
        ]
    )
    global_scope = {"probabilities": {"global": 0.9, "session": 0.1}, "confidence": 0.9}
    scope_model = DummyLM([{"scope": global_scope}] if decision_available else [])
    model_capture = PromptCapture()
    scope_capture = PromptCapture()
    model.callbacks.append(model_capture)
    scope_model.callbacks.append(scope_capture)
    before_global_history = len(GLOBAL_HISTORY)
    api.app.state.runtime.sub_lm = model
    api.app.state.runtime.decision_lm = scope_model
    refine = memories_api.refine_turn

    async def predict(*args, **kwargs):
        assert offline.store.checkouts == 0
        return await refine(*args, **kwargs)

    monkeypatch.setattr(memories_api, "refine_turn", predict)

    async def save(_db, sid, source_id, **fields):
        assert (sid, source_id) == (session_id, run_id)
        record = db.Memory(
            kind="procedure",
            scope="session",
            session_id=sid,
            origin_session_id=sid,
            origin_run_id=source_id,
            approved=False,
            **fields,
        )
        offline.store.add(record)
        lookup.return_value = run, record
        return record

    save_memory = AsyncMock(side_effect=save)
    monkeypatch.setattr(db, "save_turn_memory", save_memory)
    source = {"session_id": str(session_id), "run_id": str(run_id)}

    async def save_procedure(**options):
        return await offline.client.post("/api/memories", json=source, **options)

    assert (await save_procedure(headers={"Authorization": ""})).status_code == 401
    assert (await save_procedure()).status_code == 404
    lookup.assert_awaited_once_with(offline.store, session_id, run_id)
    lookup.return_value = run, None
    assert (await save_procedure()).status_code == 409
    run.status = "completed"
    assert (await save_procedure()).status_code == 409
    assert model_capture.requests == []
    assert model.history == []

    opened = {"tool": "web_open", "outcome": "truncated", "target": "PRIVATE_TARGET"}
    run.ui_parts = [
        {"type": "data-skills", "data": {"skills": [{"name": "table", "score": 1}]}},
        {"type": "data-web-call", "data": {"tool": "web_search", "outcome": "results"}},
        {"type": "data-web-call", "data": {**opened, "id": "first"}},
        {"type": "data-web-call", "data": {**opened, "id": "second"}},
        {"type": "reasoning", "text": "PRIVATE_NOTES"},
        {"type": "tool-python_exec", "state": "output-error", "input": "PRIVATE_CODE"},
        {
            "type": "data-turn-details",
            "data": {
                "runtime": "dspy.RLM",
                "completion": "submit",
                "root_actions": 5,
            },
        },
    ]
    assert (await save_procedure()).json() == {"memory": None}
    assert not caplog.records
    for reasons in (
        "empty_memory_content",
        "unknown_evidence_ref",
        "unselected_skill",
        "empty_memory_content, unknown_evidence_ref, unselected_skill",
    ):
        caplog.clear()
        response = await save_procedure()
        assert response.status_code == 200
        assert response.json() == {"memory": None}
        assert caplog.messages == [f"Refinement rejected for {run_id} ({reasons})"]

    with monkeypatch.context() as patch:
        patch.setattr(memories_api, "refine_turn", AsyncMock(side_effect=TimeoutError()))
        assert (await save_procedure()).status_code == 504
    assert (await save_procedure()).status_code == 502
    save_memory.assert_not_awaited()
    assert scope_capture.requests == []
    assert scope_model.history == []
    result = await save_procedure()
    assert result.status_code == 200
    memory = result.json()["memory"]
    assert memory["content"] == content
    assert memory["approved"] is False
    assert memory["scope"] == "session"
    assert memory["suggested_scope"] == ("global" if decision_available else "session")
    assert memory["skill_name"] == "table"
    assert memory["origin_run_id"] == str(run_id)
    asked = len(scope_capture.requests)
    assert asked > 0
    assert (await save_procedure()).json() == result.json()
    save_memory.assert_awaited_once()
    assert len(scope_capture.requests) == asked
    if decision_available:
        decision_input = scope_capture.last_user_text()
        assert content in decision_input and "table" in decision_input
        assert "PRIVATE_" not in decision_input and "x" * 2000 not in decision_input

    user_input = model_capture.last_user_text()
    assert "Respond with a JSON object" in user_input
    assert '"web_open.truncated": 2' in user_input
    assert '"web_open.repeated_displayed_targets": 1' in user_input
    assert '"python.root_errors": 1' in user_input
    assert '"rlm.completion": "submit"' in user_input
    assert "x" * 2001 not in user_input and "x" * 2000 in user_input
    assert "PRIVATE_" not in user_input
    assert model.history == []
    assert scope_model.history == []
    assert len(GLOBAL_HISTORY) == before_global_history
    scoped = await offline.client.get(
        "/api/memories", params={"session_id": str(session_id), "memory_id": memory["id"]}
    )
    assert scoped.json() == [memory]

    memory_path = f"/api/memories/{memory['id']}"
    assert (await offline.client.patch(memory_path, json={"scope": "global"})).status_code == 422
    assert (
        await offline.client.patch(memory_path, json={"approved": True, "scope": "global"})
    ).status_code == 422
    approved = await offline.client.patch(memory_path, json={"approved": True})
    assert approved.json() == {**memory, "approved": True}
    promoted = await offline.client.patch(
        memory_path,
        json={
            "approved": True,
            "scope": "global",
            "expected_content": memory["content"],
            "expected_scope": "session",
        },
    )
    assert promoted.json() == {**memory, "approved": True, "scope": "global"}
    assert (await save_procedure()).json() == {"memory": promoted.json()}
    revoked = await offline.client.patch(memory_path, json={"approved": False})
    assert revoked.json() == {**memory, "scope": "global"}


async def test_approving_legacy_memory_displays_only_the_fact_and_promotes_globally(offline):
    record = db.Memory(
        id=uuid4(),
        kind="fact",
        scope="project",
        project_id=offline.store.project_id,
        origin_session_id=offline.store.session_id,
        content="Memory candidate (pending approval): Use code FIR-42 for the handoff.",
        approved=False,
    )
    offline.store.add(record)
    unapproved_scope = await offline.client.patch(
        f"/api/memories/{record.id}", json={"scope": "global"}
    )
    assert unapproved_scope.status_code == 422 and record.approved is False
    invalid_session_scope = await offline.client.patch(
        f"/api/memories/{record.id}", json={"approved": True, "scope": "session"}
    )
    assert invalid_session_scope.status_code == 422 and record.approved is False
    response = await offline.client.patch(f"/api/memories/{record.id}", json={"approved": True})
    assert response.status_code == 200
    assert response.json()["approved"] is True
    assert response.json()["scope"] == "project"
    assert response.json()["content"] == "Use code FIR-42 for the handoff."

    # Global promotion requires expected_content (when content is omitted) and rejects stale text.
    missing_expected = await offline.client.patch(
        f"/api/memories/{record.id}", json={"approved": True, "scope": "global"}
    )
    assert missing_expected.status_code == 422 and record.scope == "project"
    stale_content = await offline.client.patch(
        f"/api/memories/{record.id}",
        json={
            "approved": True,
            "scope": "global",
            "expected_content": "Some older fact text the user saw before consolidation.",
            "expected_scope": "project",
        },
    )
    assert stale_content.status_code == 409 and record.scope == "project"
    stale_scope = await offline.client.patch(
        f"/api/memories/{record.id}",
        json={
            "approved": True,
            "scope": "global",
            "expected_content": "Use code FIR-42 for the handoff.",
            "expected_scope": "global",
        },
    )
    assert stale_scope.status_code == 409 and record.scope == "project"

    promoted = await offline.client.patch(
        f"/api/memories/{record.id}",
        json={
            "approved": True,
            "scope": "global",
            "expected_content": "Use code FIR-42 for the handoff.",
            "expected_scope": "project",
        },
    )
    assert promoted.status_code == 200
    assert promoted.json()["scope"] == "global"
    assert promoted.json()["project_id"] == str(offline.store.project_id)
    assert record.project_id is None and record.session_id is None
    assert record.origin_project_id == offline.store.project_id

    # Deleting the source thread keeps origin_project_id so the global fact can still return
    # to its source project.
    record.origin_session_id = None
    demoted = await offline.client.patch(
        f"/api/memories/{record.id}",
        json={
            "approved": True,
            "scope": "project",
            "expected_content": "Use code FIR-42 for the handoff.",
            "expected_scope": "global",
        },
    )
    assert demoted.status_code == 200
    assert demoted.json()["scope"] == "project"
    assert record.project_id == offline.store.project_id

    # Archiving the project still permits approving, revoking, or promoting facts globally,
    # while blocking re-scoping back into the archived project.
    offline.store.project.archived_at = datetime.now(UTC)
    revoked = await offline.client.patch(f"/api/memories/{record.id}", json={"approved": False})
    assert revoked.status_code == 200 and revoked.json()["approved"] is False
    promoted_archived = await offline.client.patch(
        f"/api/memories/{record.id}",
        json={
            "approved": True,
            "scope": "global",
            "expected_content": "Use code FIR-42 for the handoff.",
            "expected_scope": "project",
        },
    )
    assert promoted_archived.status_code == 200
    assert promoted_archived.json()["scope"] == "global"
    blocked_project_scope = await offline.client.patch(
        f"/api/memories/{record.id}", json={"approved": True, "scope": "project"}
    )
    assert blocked_project_scope.status_code == 409


async def test_consolidate_searches_prompt_and_answer_including_unapproved_memories(
    offline, monkeypatch
):
    decision = SimpleNamespace(skill_scores={}, selected_skills=[])
    router = SimpleNamespace(acall=AsyncMock(return_value=decision))
    monkeypatch.setattr(skills.route, "build_skill_selector", lambda *_args, **_kwargs: router)
    pending_id = uuid4()
    approved_id = uuid4()
    pending_memory = db.Memory(
        id=pending_id,
        kind="fact",
        scope="project",
        project_id=offline.store.project_id,
        origin_session_id=offline.store.session_id,
        content="The user's name is Zachary.",
        approved=False,
    )
    approved_memory = db.Memory(
        id=approved_id,
        kind="fact",
        scope="global",
        content="Prefix summaries with COBALT-QA.",
        approved=True,
    )
    search_calls: list[dict] = []

    async def fake_search(_db, query, **kwargs):
        search_calls.append({"query": query, "kwargs": kwargs})
        if kwargs.get("include_unapproved"):
            return [pending_memory]
        return [approved_memory]

    monkeypatch.setattr(db, "search_memories", fake_search)
    turn = AsyncMock(
        return_value=dspy.Prediction(
            answer="Remembered Zachary.", history=dspy.History(messages=[])
        )
    )
    monkeypatch.setattr(agent, "run_workspace_task", turn)

    response = await offline.client.post(
        f"{offline.base}/chat",
        json={"messages": [{"role": "user", "parts": [{"type": "text", "text": "remember it"}]}]},
    )

    assert response.status_code == 200
    assert router.acall.await_count == 1
    # Turn execution still receives approved memories only.
    assert turn.await_args.args[0].inputs.memories == [approved_memory.content]
    assert len(search_calls) == 2
    assert search_calls[0]["query"] == "remember it"
    assert search_calls[0]["kwargs"] == {
        "project_id": offline.store.project_id,
        "include_global": True,
    }
    # Consolidation searches project facts (including unapproved), then appends retrieved globals.
    assert search_calls[1]["query"] == "remember it\nRemembered Zachary."
    assert search_calls[1]["kwargs"] == {
        "project_id": offline.store.project_id,
        "limit": 3,
        "include_unapproved": True,
        "include_global": False,
    }
    assert offline.memory.await_args.args[3] == [
        {
            "id": str(pending_id),
            "content": "The user's name is Zachary.",
            "scope": "project",
            "approved": False,
        },
        {
            "id": str(approved_id),
            "content": "Prefix summaries with COBALT-QA.",
            "scope": "global",
            "approved": True,
        },
    ]


async def test_memories_crud_filters_and_limit(offline):
    assert (
        await offline.client.get("/api/memories", headers={"Authorization": ""})
    ).status_code == 401

    other_session = uuid4()
    m1 = db.Memory(
        id=UUID("00000000-0000-0000-0000-000000000001"),
        kind="fact",
        scope="project",
        project_id=offline.store.project_id,
        origin_session_id=offline.store.session_id,
        content="Project unapproved fact",
        approved=False,
    )
    m2 = db.Memory(
        id=UUID("00000000-0000-0000-0000-000000000002"),
        kind="fact",
        scope="project",
        project_id=offline.store.project_id,
        origin_session_id=offline.store.session_id,
        content="Project approved fact",
        approved=True,
    )
    m3 = db.Memory(
        id=UUID("00000000-0000-0000-0000-000000000003"),
        kind="fact",
        scope="global",
        content="Global approved fact",
        approved=True,
    )
    m4 = db.Memory(
        id=UUID("00000000-0000-0000-0000-000000000004"),
        kind="fact",
        scope="project",
        project_id=offline.store.project_id,
        origin_session_id=other_session,
        content="Other thread fact",
        approved=False,
    )
    for memory in (m1, m2, m3, m4):
        offline.store.add(memory)

    all_resp = await offline.client.get("/api/memories")
    assert all_resp.status_code == 200
    assert [item["id"] for item in all_resp.json()] == [
        str(m4.id),
        str(m3.id),
        str(m2.id),
        str(m1.id),
    ]

    limited = await offline.client.get("/api/memories", params={"limit": 2})
    assert limited.status_code == 200
    assert [item["id"] for item in limited.json()] == [str(m4.id), str(m3.id)]
    assert (await offline.client.get("/api/memories", params={"limit": 0})).status_code == 422
    assert (await offline.client.get("/api/memories", params={"limit": 501})).status_code == 422

    by_session = await offline.client.get(
        "/api/memories", params={"session_id": str(offline.store.session_id)}
    )
    assert by_session.status_code == 200
    assert [item["id"] for item in by_session.json()] == [str(m2.id), str(m1.id)]

    only_approved = await offline.client.get("/api/memories", params={"approved": "true"})
    assert only_approved.status_code == 200
    assert [item["id"] for item in only_approved.json()] == [str(m3.id), str(m2.id)]

    combined = await offline.client.get(
        "/api/memories",
        params={"session_id": str(offline.store.session_id), "approved": "false"},
    )
    assert combined.status_code == 200
    assert [item["id"] for item in combined.json()] == [str(m1.id)]

    for params in (
        {"kind": "unknown"},
        {"scope": "unknown"},
        {"q": "x" * 201},
        {"before_id": "not-a-uuid"},
        {"q": "solar", "before_id": str(m3.id)},
    ):
        assert (await offline.client.get("/api/memories", params=params)).status_code == 422

    # PATCH /api/memories/{id}
    assert (await offline.client.patch(f"/api/memories/{m1.id}", json={})).status_code == 422
    assert (
        await offline.client.patch(f"/api/memories/{uuid4()}", json={"approved": True})
    ).status_code == 404
    patched = await offline.client.patch(
        f"/api/memories/{m1.id}",
        json={"content": "Updated fact", "approved": True},
    )
    assert patched.status_code == 200
    assert patched.json()["content"] == "Updated fact"
    assert patched.json()["approved"] is True

    # DELETE /api/memories/{id}
    missing_memory = await offline.client.delete(f"/api/memories/{uuid4()}")
    assert missing_memory.status_code == 404
    deleted = await offline.client.delete(f"/api/memories/{m1.id}")
    assert deleted.status_code == 204
    assert m1.id not in offline.store.memories


async def test_memories_bounds_ranked_search_without_affecting_browse(offline, monkeypatch):
    query = AsyncMock(return_value=[])
    monkeypatch.setattr(db, "list_memories", query)

    for params, term, limit in (
        ({"q": " solar ", "limit": 500}, "solar", 100),
        ({"q": "solar", "limit": 7}, "solar", 7),
        ({"q": " ", "limit": 500}, "", 500),
        ({"limit": 101}, "", 101),
    ):
        response = await offline.client.get("/api/memories", params=params)
        assert response.status_code == 200 and response.json() == []
        assert query.await_args.kwargs["q"] == term
        assert query.await_args.kwargs["limit"] == limit


@pytest.mark.parametrize("selection", ["environment", "registered"])
async def test_distillation_uses_turn_submodel(offline, monkeypatch, selection):
    runtime = api.app.state.runtime
    selected = DummyLM([])
    if selection == "registered":
        offline.store.workspace_overrides["sub_llm_model"] = f"provider/{uuid4()}/model"
        monkeypatch.setattr(
            http_models, "_registered_chat_model", AsyncMock(return_value=(selected, "registered"))
        )
    else:
        runtime.sub_lm = selected
    observed = []

    async def predict(self, **kwargs):
        if self.signature is memories_api.MemoryGate:
            return SimpleNamespace(
                worth_saving=SimpleNamespace(value=True, probability=1),
                action=SimpleNamespace(value="insert"),
            )
        if self.signature is memories_api.DistillMemory:
            observed.append(dspy.settings.lm)
            return SimpleNamespace(content="Retain currency", supersedes_id=None)
        raise AssertionError(self.signature)

    async def solve(workspace):
        assert workspace.sub_lm is selected
        return dspy.Prediction(answer="EUR", history=dspy.History(messages=[]))

    monkeypatch.setattr(agent, "run_workspace_task", solve)
    monkeypatch.setattr(dspy.Predict, "aforward", predict)
    monkeypatch.setattr(db, "save_or_update_memory", AsyncMock())
    offline.memory.side_effect = _real_consolidate
    before_global_history = len(GLOBAL_HISTORY)
    response = await offline.client.post(f"{offline.base}/chat", json=PAYLOAD)
    assert response.status_code == 200
    assert observed == [selected]
    assert selected.history == []
    assert len(GLOBAL_HISTORY) == before_global_history


_real_consolidate = memories_api.consolidate_memory


async def test_refine_turn_uses_redacted_mlflow_trace_and_disables_history(
    offline, monkeypatch, trace_uri
):
    monkeypatch.setattr(
        "mlflow.dspy.callback.get_autologging_config",
        lambda _flavor, key: key == "log_traces",
    )
    canary = "sk-canary-memory-refine-9876543210"
    inline_media = "inline-refine-base64-marker"
    run_id = uuid4()
    session_id = offline.store.session_id
    run = db.Run(
        id=run_id,
        status="completed",
        prompt=f"Inspect {canary} data:image/png;base64,{inline_media}",
        ui_parts=[
            {"type": "data-skills", "data": {"skills": [{"name": "table", "score": 1}]}},
            {"type": "data-web-call", "data": {"tool": "web_open", "outcome": "truncated"}},
            {
                "type": "data-turn-details",
                "data": {"runtime": "dspy.RLM", "completion": "submit", "root_actions": 2},
            },
        ],
    )
    lookup = AsyncMock(return_value=(run, None))
    monkeypatch.setattr(db, "get_turn_for_refinement", lookup)

    async def save(_db, sid, source_id, **fields):
        record = db.Memory(
            id=uuid4(),
            kind="procedure",
            scope="session",
            session_id=sid,
            origin_session_id=sid,
            origin_run_id=source_id,
            approved=False,
            **fields,
        )
        offline.store.add(record)
        return record

    monkeypatch.setattr(db, "save_turn_memory", AsyncMock(side_effect=save))
    sub_lm = DummyLM(
        [
            {
                "memory": {
                    "content": f"Check table schema first ({canary}).",
                    "evidence_ref": "web_open.truncated",
                    "skill_name": "table",
                }
            },
            {
                "memory": {
                    "content": "Check table schema first.",
                    "evidence_ref": "web_open.truncated",
                    "skill_name": "table",
                }
            },
        ]
    )
    decision_lm = DummyLM(
        [
            {"scope": {"probabilities": {"global": 0.9, "session": 0.1}, "confidence": 0.9}},
            {"scope": {"probabilities": {"global": 0.2, "session": 0.8}, "confidence": 0.8}},
        ]
    )
    runtime = replace(
        api.app.state.runtime,
        sub_lm=sub_lm,
        decision_lm=decision_lm,
        settings=offline.settings.model_copy(
            update={
                "mlflow_tracking_uri": trace_uri,
                "llm_api_key": SecretStr(canary),
            }
        ),
    )
    api.app.state.runtime = runtime
    before_global_history = len(GLOBAL_HISTORY)

    # Simulate global mlflow.dspy.autolog() having registered raw MlflowCallback.
    with dspy.context(callbacks=[*dspy.settings.callbacks, MlflowCallback()]):
        response = await offline.client.post(
            "/api/memories", json={"session_id": str(session_id), "run_id": str(run_id)}
        )

    assert response.status_code == 200
    assert response.json()["memory"]["suggested_scope"] == "global"
    assert sub_lm.history == []
    assert decision_lm.history == []
    assert len(GLOBAL_HISTORY) == before_global_history

    mlflow.flush_trace_async_logging()
    traces = mlflow.search_traces(locations=["0"], return_type="list")
    assert len(traces) == 1
    trace = traces[0]
    assert trace.info.trace_metadata["mlflow.trace.session"] == str(session_id)
    assert trace.info.tags["fleet.run_id"] == str(run_id)
    assert trace.info.tags["fleet.trace.kind"] == "memory_refine"
    assert trace.info.tags["fleet.outcome"] == "completed"
    root = trace.data.spans[0]
    assert root.name == "fleet.memory.refine"
    lm_spans = [span for span in trace.data.spans if span.span_type == "CHAT_MODEL"]
    assert len(lm_spans) == 2
    assert all(span.parent_id is not None for span in lm_spans)
    serialized = trace.to_json()
    assert canary not in serialized
    assert inline_media not in serialized
    assert "[REDACTED]" in serialized

    # With tracing disabled, even an active global MlflowCallback exports no trace.
    disabled_runtime = replace(
        runtime,
        settings=runtime.settings.model_copy(update={"mlflow_tracking_uri": None}),
    )
    api.app.state.runtime = disabled_runtime
    with dspy.context(callbacks=[*dspy.settings.callbacks, MlflowCallback()]):
        untraced = await offline.client.post(
            "/api/memories", json={"session_id": str(session_id), "run_id": str(run_id)}
        )
    assert untraced.status_code == 200
    mlflow.flush_trace_async_logging()
    assert len(mlflow.search_traces(locations=["0"], return_type="list")) == 1
    assert sub_lm.history == []
    assert decision_lm.history == []
    assert len(GLOBAL_HISTORY) == before_global_history


async def test_consolidate_turn_disables_history_on_real_lm_calls(offline, monkeypatch):
    decision_lm = DummyLM(
        [
            {
                "worth_saving": {"noul": 0.95},
                "action": {
                    "probabilities": {"insert": 0.9, "update": 0.05, "skip": 0.05},
                    "confidence": 0.9,
                },
            }
        ]
    )
    sub_lm = DummyLM([{"content": "Always report figures in EUR.", "supersedes_id": None}])
    decision_capture = PromptCapture()
    sub_capture = PromptCapture()
    decision_lm.callbacks.append(decision_capture)
    sub_lm.callbacks.append(sub_capture)
    runtime = api.app.state.runtime
    runtime.sub_lm = sub_lm
    runtime.decision_lm = decision_lm

    async def solve(_workspace):
        return dspy.Prediction(answer="Reported in EUR.", history=dspy.History(messages=[]))

    save_memory = AsyncMock()
    monkeypatch.setattr(agent, "run_workspace_task", solve)
    monkeypatch.setattr(db, "save_or_update_memory", save_memory)
    offline.memory.side_effect = _real_consolidate
    before_global_history = len(GLOBAL_HISTORY)

    response = await offline.client.post(f"{offline.base}/chat", json=PAYLOAD)
    assert response.status_code == 200
    save_memory.assert_awaited_once()
    assert len(decision_capture.requests) == 1
    assert len(sub_capture.requests) == 1
    assert decision_lm.history == []
    assert sub_lm.history == []
    assert len(GLOBAL_HISTORY) == before_global_history


@pytest.mark.parametrize(
    ("error", "status_code", "expected_outcome"),
    [
        (TimeoutError("refine timed out"), 504, "timeout"),
        (RuntimeError("provider error"), 502, "failed"),
    ],
)
async def test_refine_turn_records_timeout_and_failure_trace_outcomes(
    offline, monkeypatch, trace_uri, error, status_code, expected_outcome
):
    run_id = uuid4()
    session_id = offline.store.session_id
    run = db.Run(
        id=run_id,
        status="completed",
        prompt="Summarize CSV",
        ui_parts=[
            {"type": "data-skills", "data": {"skills": [{"name": "table", "score": 1}]}},
            {"type": "data-web-call", "data": {"tool": "web_open", "outcome": "truncated"}},
            {
                "type": "data-turn-details",
                "data": {"runtime": "dspy.RLM", "completion": "submit", "root_actions": 1},
            },
        ],
    )
    monkeypatch.setattr(db, "get_turn_for_refinement", AsyncMock(return_value=(run, None)))
    monkeypatch.setattr(memories_api, "refine_turn", AsyncMock(side_effect=error))
    api.app.state.runtime = replace(
        api.app.state.runtime,
        settings=offline.settings.model_copy(update={"mlflow_tracking_uri": trace_uri}),
    )

    response = await offline.client.post(
        "/api/memories", json={"session_id": str(session_id), "run_id": str(run_id)}
    )
    assert response.status_code == status_code

    mlflow.flush_trace_async_logging()
    traces = mlflow.search_traces(locations=["0"], return_type="list")
    assert len(traces) == 1
    trace = traces[0]
    assert trace.info.tags["fleet.trace.kind"] == "memory_refine"
    assert trace.info.tags["fleet.outcome"] == expected_outcome
    assert trace.info.tags["fleet.error.stage"] == "memory_refine"
    root = trace.data.spans[0]
    assert root.name == "fleet.memory.refine"
    assert root.status.status_code.value == "ERROR"
    assert root.attributes["error.type"] == type(error).__name__


async def test_refine_turn_records_cancelled_trace_outcome_and_propagates(
    offline, monkeypatch, trace_uri
):
    run_id = uuid4()
    session_id = offline.store.session_id
    run = db.Run(
        id=run_id,
        status="completed",
        prompt="Summarize CSV",
        ui_parts=[
            {"type": "data-skills", "data": {"skills": [{"name": "table", "score": 1}]}},
            {"type": "data-web-call", "data": {"tool": "web_open", "outcome": "truncated"}},
            {
                "type": "data-turn-details",
                "data": {"runtime": "dspy.RLM", "completion": "submit", "root_actions": 1},
            },
        ],
    )
    monkeypatch.setattr(db, "get_turn_for_refinement", AsyncMock(return_value=(run, None)))
    monkeypatch.setattr(
        memories_api, "refine_turn", AsyncMock(side_effect=asyncio.CancelledError())
    )
    api.app.state.runtime = replace(
        api.app.state.runtime,
        settings=offline.settings.model_copy(update={"mlflow_tracking_uri": trace_uri}),
    )

    with pytest.raises(asyncio.CancelledError):
        await offline.client.post(
            "/api/memories", json={"session_id": str(session_id), "run_id": str(run_id)}
        )

    mlflow.flush_trace_async_logging()
    traces = mlflow.search_traces(locations=["0"], return_type="list")
    assert len(traces) == 1
    trace = traces[0]
    assert trace.info.tags["fleet.trace.kind"] == "memory_refine"
    assert trace.info.tags["fleet.outcome"] == "cancelled"
    assert trace.info.tags["fleet.error.stage"] == "memory_refine"
    root = trace.data.spans[0]
    assert root.name == "fleet.memory.refine"
    assert root.status.status_code.value == "ERROR"
    assert root.attributes["error.type"] == "CancelledError"


async def test_refine_turn_bounds_model_resolution_and_skips_decision_lm_without_draft(
    offline, monkeypatch, trace_uri
):
    from fleet_rlm.http import memories as memories_router

    run_id = uuid4()
    session_id = offline.store.session_id
    run = db.Run(
        id=run_id,
        status="completed",
        prompt="Summarize CSV",
        ui_parts=[
            {"type": "data-skills", "data": {"skills": [{"name": "table", "score": 1}]}},
            {"type": "data-web-call", "data": {"tool": "web_open", "outcome": "truncated"}},
            {
                "type": "data-turn-details",
                "data": {"runtime": "dspy.RLM", "completion": "submit", "root_actions": 1},
            },
        ],
    )
    monkeypatch.setattr(db, "get_turn_for_refinement", AsyncMock(return_value=(run, None)))
    api.app.state.runtime = replace(
        api.app.state.runtime,
        settings=offline.settings.model_copy(update={"mlflow_tracking_uri": trace_uri}),
    )

    real_timeout = asyncio.timeout

    def short_timeout(_delay):
        return real_timeout(0.02)

    monkeypatch.setattr(memories_router.asyncio, "timeout", short_timeout)

    # (a) Slow open_sub_lm resolution hits the 60s refinement deadline -> 504 + timeout trace.
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def stalled_sub_lm(*_args, **_kwargs):
        await asyncio.sleep(5)
        yield DummyLM([])

    decision_calls = 0

    @asynccontextmanager
    async def counting_decision_lm(*_args, **_kwargs):
        nonlocal decision_calls
        decision_calls += 1
        yield DummyLM([])

    monkeypatch.setattr(memories_router, "open_sub_lm", stalled_sub_lm)
    monkeypatch.setattr(memories_router, "open_decision_lm", counting_decision_lm)

    resp_timeout = await offline.client.post(
        "/api/memories", json={"session_id": str(session_id), "run_id": str(run_id)}
    )
    assert resp_timeout.status_code == 504
    assert decision_calls == 0

    mlflow.flush_trace_async_logging()
    traces = mlflow.search_traces(locations=["0"], return_type="list")
    assert len(traces) == 1
    assert traces[0].info.tags["fleet.outcome"] == "timeout"

    # (b) When refine_turn returns None, open_decision_lm is never entered.
    @asynccontextmanager
    async def dummy_sub_lm(*_args, **_kwargs):
        yield DummyLM([])

    monkeypatch.setattr(memories_router, "open_sub_lm", dummy_sub_lm)
    monkeypatch.setattr(memories_api, "refine_turn", AsyncMock(return_value=None))
    resp_empty = await offline.client.post(
        "/api/memories", json={"session_id": str(session_id), "run_id": str(run_id)}
    )
    assert resp_empty.status_code == 200
    assert resp_empty.json() == {"memory": None}
    assert decision_calls == 0

    # (c) Slow open_decision_lm hits the 5s scope deadline -> falls back to "session" (HTTP 200).
    draft = memories_api.ProcedureDraft(
        content="Filter rows before summing.", evidence_ref="web_open.truncated", skill_name="table"
    )
    monkeypatch.setattr(memories_api, "refine_turn", AsyncMock(return_value=draft))

    @asynccontextmanager
    async def stalled_decision_lm(*_args, **_kwargs):
        await asyncio.sleep(5)
        yield DummyLM([])

    monkeypatch.setattr(memories_router, "open_decision_lm", stalled_decision_lm)
    saved = db.Memory(
        id=uuid4(),
        kind="procedure",
        scope="session",
        suggested_scope="session",
        origin_session_id=session_id,
        origin_run_id=run_id,
        skill_name="table",
        content=draft.content,
        approved=False,
        created_at=datetime.now(UTC),
    )
    save_mock = AsyncMock(return_value=saved)
    monkeypatch.setattr(db, "save_turn_memory", save_mock)

    resp_fallback = await offline.client.post(
        "/api/memories", json={"session_id": str(session_id), "run_id": str(run_id)}
    )
    assert resp_fallback.status_code == 200
    assert save_mock.await_args.kwargs["suggested_scope"] == "session"
