"""Inspect exported traces by run or session and verify behavior during tracking outages."""

from __future__ import annotations

import asyncio
import json
import threading
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import dspy
import mlflow
import pytest
from dspy.clients.base_lm import GLOBAL_HISTORY
from dspy.lm15 import Message, Request, Response, StreamAssemblyError, Usage
from dspy.utils.dummies import DummyLM
from dspy.utils.exceptions import AdapterParseError, LMStreamAssemblyError
from mlflow.dspy.callback import MlflowCallback
from mlflow.entities import SpanStatusCode
from pydantic import SecretStr
from support.workspace import PAYLOAD

from fleet_rlm import agent, api, db, llm, tracing
from fleet_rlm import memory as memories_api
from fleet_rlm import tools as tool_api
from fleet_rlm.activity import RunActivity, public_transcript


async def test_concurrent_chat_traces_correlate_memory_and_commit_previews(
    offline,
    monkeypatch,
    trace_uri,
):
    tracking_uri = trace_uri
    runtime = api.app.state.runtime
    api.app.state.runtime = replace(
        runtime,
        settings=offline.settings.model_copy(update={"mlflow_tracking_uri": tracking_uri}),
    )
    other = (
        await offline.client.post(
            "/api/sessions",
            json={"project_id": str(offline.store.project_id), "title": "Other"},
        )
    ).json()["id"]
    offline.store.sessions[UUID(other)].daytona_sandbox_id = "test-sandbox"
    both_running = asyncio.Event()
    arrivals = 0

    async def run(workspace):
        inputs = workspace.inputs
        task = inputs.task
        nonlocal arrivals
        arrivals += 1
        if arrivals == 2:
            both_running.set()
        await asyncio.wait_for(both_running.wait(), timeout=2)
        return dspy.Prediction(
            answer=f"Committed {task}: " + "界" * 400,
            history=dspy.History(messages=[]),
        )

    monkeypatch.setattr(agent, "run_workspace_task", run)
    offline.memory.side_effect = None
    seed = "sk-canary-only-not-real-1234567890"

    async def send_turn(session_id, marker):
        return await offline.client.post(
            f"/api/sessions/{session_id}/chat",
            json={
                "messages": [
                    {
                        "role": "user",
                        "parts": [
                            {"type": "text", "text": f"@table {marker} {seed}"},
                        ],
                    }
                ]
            },
        )

    await asyncio.gather(send_turn(offline.store.session_id, "First"), send_turn(other, "Second"))
    mlflow.flush_trace_async_logging()
    traces = mlflow.search_traces(locations=["0"], return_type="list")
    traces = [
        t
        for t in traces
        if t.info.trace_metadata.get("mlflow.trace.session")
        in {str(offline.store.session_id), other}
    ]
    turns = [t for t in traces if t.info.tags.get("fleet.trace.kind") == "turn"]
    memories = [t for t in traces if t.info.tags.get("fleet.trace.kind") == "memory"]
    assert len(turns) == len(memories) == 2
    assert {t.info.trace_metadata["mlflow.trace.session"] for t in turns} == {
        str(offline.store.session_id),
        other,
    }
    for turn in turns:
        run_id = turn.info.tags["fleet.run_id"]
        memory = next(t for t in memories if t.info.tags["fleet.run_id"] == run_id)
        assert (
            memory.info.trace_metadata["mlflow.trace.session"]
            == (turn.info.trace_metadata["mlflow.trace.session"])
        )
        assert memory.info.tags["fleet.parent_trace_id"] == turn.info.trace_id
        assert memory.data.spans[0].parent_id is None
        assert turn.info.tags["fleet.outcome"] == memory.info.tags["fleet.outcome"] == "completed"
        assert turn.info.response_preview.startswith("Committed ")
        assert len(turn.info.response_preview.encode()) <= 768
        assert "[REDACTED]" in turn.info.request_preview
        assert seed not in turn.to_json()
        root = turn.data.spans[0]
        spans = {span.name: span for span in turn.data.spans}
        assert spans["fleet.skills.route"].attributes["fleet.skills.route"] == "pinned"
        assert spans["fleet.memory.retrieve"].outputs == {"memories": 0, "procedures": 0}
        assert (
            spans["fleet.skills.route"].parent_id
            == spans["fleet.memory.retrieve"].parent_id
            == root.span_id
        )


@pytest.mark.parametrize(
    ("outcome", "stage"), [("timeout", "rlm"), ("failed", "rlm"), ("failed", "turn.finalize")]
)
async def test_turn_failure_is_searchable_in_mlflow(
    offline, monkeypatch, trace_uri, outcome, stage
):
    uri = trace_uri
    runtime = api.app.state.runtime
    api.app.state.runtime = replace(
        runtime,
        settings=runtime.settings.model_copy(update={"mlflow_tracking_uri": uri}),
    )
    error: Exception = TimeoutError("Private provider timeout")
    if outcome == "failed":
        error = AdapterParseError(
            adapter_name="XMLAdapter",
            signature=dspy.Signature("task -> code"),
            lm_response="",
            message="Invalid action format",
        )
        error.__cause__ = ValueError("Invalid field")
    if stage == "turn.finalize":

        async def fail_once(*args, **kwargs):
            offline.finish.side_effect = offline.store.finish
            raise OSError("Commit failed")

        offline.finish.side_effect = fail_once
    turn_worker = AsyncMock(side_effect=error)
    monkeypatch.setattr(agent, "run_workspace_task", turn_worker)
    response = await offline.client.post(f"{offline.base}/chat", json=PAYLOAD)
    assert response.status_code == 200
    run_id = offline.finish.await_args.args[1]
    mlflow.flush_trace_async_logging()
    traces = mlflow.MlflowClient(tracking_uri=uri).search_traces(
        locations=["0"],
        filter_string=f"tag.`fleet.run_id` = '{run_id}'",
    )
    trace = traces[0]
    assert trace.info.tags["fleet.outcome"] == outcome
    expected_error = "OSError" if stage == "turn.finalize" else type(error).__name__
    assert trace.data.spans[0].attributes["error.type"] == expected_error
    assert trace.info.tags["fleet.error.stage"] == stage
    assert trace.info.response_preview == f"{outcome} during {stage}"
    assert "Private provider timeout" not in trace.to_json()


async def _assert_chat_commits_once(offline, monkeypatch):
    async def answer(workspace):
        run_id = workspace.run_id
        emit = workspace.emit
        await emit(run_id, tool_api.RunStartedEvent("workspace"))
        await emit(run_id, tool_api.RunResultEvent("Verified"))
        return dspy.Prediction(answer="Verified", history=dspy.History(messages=[]))

    model = AsyncMock(side_effect=answer)
    monkeypatch.setattr(agent, "run_workspace_task", model)

    ready = await offline.client.get("/readyz")
    assert ready.status_code == 200 and ready.json() == {"status": "ok"}
    response = await offline.client.post(f"{offline.base}/chat", json=PAYLOAD)
    assert response.status_code == 200 and "Verified" in response.text
    assert "data: [DONE]" in response.text
    model.assert_awaited_once()
    offline.finish.assert_awaited_once()
    assert offline.finish.await_args.kwargs["status"] == "completed"


@pytest.mark.parametrize("tracking_endpoint", ["stalled", "refused"], indirect=True)
async def test_mlflow_unreachable_during_lifespan(offline, monkeypatch, tracking_endpoint, caplog):
    if tracking_endpoint.mode == "stalled":
        await asyncio.wait_for(tracking_endpoint.accepted.wait(), timeout=3)
    await _assert_chat_commits_once(offline, monkeypatch)
    # A refused connection can be logged while the app is still starting, before this test's body.
    startup = [record.getMessage() for record in caplog.get_records("setup")]
    async with asyncio.timeout(4):
        while "MLflow unavailable" not in "\n".join([*startup, caplog.text]):
            await asyncio.sleep(0.01)
    assert api.app.state.runtime.tracking_pending


@pytest.mark.parametrize("failure", ["trace_update", "span_entry", "span_exit", "callback_init"])
async def test_mlflow_failure_after_admission(offline, monkeypatch, trace_uri, failure):
    runtime = replace(
        api.app.state.runtime,
        settings=offline.settings.model_copy(update={"mlflow_tracking_uri": trace_uri}),
    )
    monkeypatch.setattr(api.app.state, "runtime", runtime)
    original_span = mlflow.start_span

    @contextmanager
    def faulty_span(*args, **kwargs):
        if failure == "span_entry":
            raise OSError("start failed")
        with original_span(*args, **kwargs) as active:
            yield active
        if failure == "span_exit":
            raise OSError("end failed")

    monkeypatch.setattr(mlflow, "start_span", faulty_span)
    if failure == "trace_update":
        monkeypatch.setattr(mlflow, "update_current_trace", Mock(side_effect=OSError("offline")))

    if failure == "callback_init":
        monkeypatch.setattr("fleet_rlm.tracing.FleetMlflowCallback", Mock(side_effect=OSError()))

    await _assert_chat_commits_once(offline, monkeypatch)


@pytest.mark.parametrize("blocked", ["setup", "flush"])
def test_mlflow_shutdown_releases_event_loop_with_blocked_sdk(monkeypatch, blocked):
    from fleet_rlm import tracing as telemetry

    entered = threading.Event()
    release = threading.Event()
    stopped = threading.Event()
    runtime = SimpleNamespace(
        settings=SimpleNamespace(
            mlflow_tracking_uri="http://127.0.0.1:1", mlflow_experiment="chat"
        ),
        tracking_pending=True,
    )

    def stuck(*_):
        entered.set()
        release.wait()
        return "0"

    monkeypatch.setattr(telemetry, "_FLUSH_SECONDS", 0.05)
    monkeypatch.setattr(
        telemetry, "_experiment_id", stuck if blocked == "setup" else lambda *_: "0"
    )
    monkeypatch.setattr(mlflow, "set_tracking_uri", lambda _: None)
    monkeypatch.setattr(mlflow.tracing, "set_destination", lambda _: None)
    monkeypatch.setattr(mlflow.dspy, "autolog", lambda: None)
    monkeypatch.setattr(mlflow, "flush_trace_async_logging", stuck)

    async def serve():
        async with telemetry.tracking_client(runtime, "optimizer"):
            while runtime.tracking_pending and not entered.is_set():
                await asyncio.sleep(0.005)

    def run_worker():
        asyncio.run(serve())
        stopped.set()

    worker = threading.Thread(target=run_worker)
    worker.start()
    try:
        assert entered.wait(2)
        assert stopped.wait(2), "loop shutdown waited for the MLflow SDK"
    finally:
        release.set()
        worker.join(3)


async def test_lifespan_disables_dspy_cache_closes_lms_and_keeps_autolog_task_safe(
    monkeypatch, settings, tmp_path
):
    from contextlib import asynccontextmanager

    from support.workspace import OfflineStorage, OfflineStore

    store = OfflineStore()
    engine = SimpleNamespace(dispose=AsyncMock())
    daytona = SimpleNamespace(v2=SimpleNamespace())

    @asynccontextmanager
    async def daytona_client(_settings):
        yield daytona

    closed: list[str] = []

    def fake_async_lm(label: str):
        async def aclose():
            closed.append(f"aclose:{label}")

        return SimpleNamespace(model=label, aclose=aclose)

    def fake_sync_lm(label: str):
        return SimpleNamespace(model=label, close=lambda: closed.append(f"close:{label}"))

    created = iter([fake_async_lm("root"), fake_sync_lm("sub")])
    lifespan_settings = settings.model_copy(
        update={"mlflow_tracking_uri": None, "skills_dir": tmp_path}
    )
    monkeypatch.setattr(api, "Settings", lambda: lifespan_settings)
    monkeypatch.setattr(db, "create_db", lambda _settings: (engine, store))
    monkeypatch.setattr(db, "check_schema_revision", AsyncMock())
    monkeypatch.setattr(db, "reap_stale_runs", AsyncMock(return_value=0))
    monkeypatch.setattr(db, "delete_unused_objects", AsyncMock(return_value=[]))
    monkeypatch.setattr(api, "ObjectStorage", OfflineStorage)
    monkeypatch.setattr(api, "make_daytona_client", daytona_client)
    monkeypatch.setattr(llm, "settings_lm", lambda *_args, **_kwargs: next(created))
    monkeypatch.setattr(dspy, "LM", lambda *_args, **_kwargs: fake_async_lm("decision"))

    import sys

    settings_mod = sys.modules["dspy.dsp.utils.settings"]
    original_owner = settings_mod.config_owner_async_task
    configure = Mock(side_effect=AssertionError("lifespan must not call dspy.configure"))
    monkeypatch.setattr(dspy, "configure", configure)
    async with api.lifespan(api.app):
        assert dspy.cache.enable_disk_cache is False
        assert dspy.cache.enable_memory_cache is False
        # lifespan must not call dspy.configure(...), which would lock the async task owner.
        assert settings_mod.config_owner_async_task is original_owner
        assert dspy.settings.disable_history is False
        assert closed == []

    configure.assert_not_called()
    assert set(closed) == {"aclose:root", "close:sub", "aclose:decision"}
    engine.dispose.assert_awaited_once()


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

    async def save(_db, sid, source_id, *, user_id, **fields):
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
    traces = mlflow.search_traces(
        locations=["0"], return_type="list", filter_string=f"tag.`fleet.run_id` = '{run_id}'"
    )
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
    assert (
        len(
            mlflow.search_traces(
                locations=["0"],
                return_type="list",
                filter_string=f"tag.`fleet.run_id` = '{run_id}'",
            )
        )
        == 1
    )
    assert sub_lm.history == []
    assert decision_lm.history == []
    assert len(GLOBAL_HISTORY) == before_global_history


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
    traces = mlflow.search_traces(
        locations=["0"], return_type="list", filter_string=f"tag.`fleet.run_id` = '{run_id}'"
    )
    assert len(traces) == 1
    trace = traces[0]
    assert trace.info.tags["fleet.trace.kind"] == "memory_refine"
    assert trace.info.tags["fleet.outcome"] == "cancelled"
    assert trace.info.tags["fleet.error.stage"] == "memory_refine"
    root = trace.data.spans[0]
    assert root.name == "fleet.memory.refine"
    assert root.status.status_code.value == "ERROR"
    assert root.attributes["error.type"] == "CancelledError"


async def test_mlflow_capture_redacts_before_export_and_counts_leaf_usage(
    settings, monkeypatch, trace_uri
):
    monkeypatch.setattr(
        "mlflow.dspy.callback.get_autologging_config",
        lambda _flavor, key: key == "log_traces",
    )
    fixture_key = "synthetic-option-key-for-traces"
    options = {"headers": {"Authorization": f"Bearer {fixture_key}"}}
    options["nested"] = options
    assert set(tracing._option_secrets(options)) == {f"Bearer {fixture_key}", fixture_key}
    fixture_body = "raw error body marker"
    inline_media = "base64-attachment-marker"
    signed_url = "https://example.test/object?X-Amz-Signature=signature-marker&download=yes"
    db_passwords = (
        "synthetic-pool%40password",
        "synthetic-pool@password",
        "synthetic-direct+password",
        "synthetic-direct password",
    )
    credentials = " / ".join(db_passwords)

    class Engine:
        def complete(self, request):
            label = request.messages[0].parts[0].text
            if label in {"invalid", "invalid_private_code"}:
                raise dspy.lm15.InvalidRequestError(
                    fixture_body,
                    status=400,
                    provider_code="invalid_prompt" if label == "invalid" else fixture_key,
                )
            if label == "unreported":
                usage = Usage()
            elif label == "partial":
                usage = Usage(input_tokens=4, output_tokens=2, total_tokens=6)
            else:
                usage = Usage(input_tokens=20, output_tokens=10, total_tokens=30)
            response = Response(
                id=None,
                model="fixture/model",
                finish_reason="stop",
                message=Message.assistant(fixture_key + " " + "界" * 8000),
                usage=usage,
            )
            if label == "partial":
                raise StreamAssemblyError(fixture_body, partial=response)
            return response

    calls = {}
    monkeypatch.setattr(
        dspy,
        "cache",
        SimpleNamespace(
            get=lambda key, _ignored: calls.get(str(key)),
            put=lambda key, result, _ignored: calls.__setitem__(str(key), result),
        ),
    )
    settings = settings.model_copy(
        update={
            "llm_api_key": SecretStr(fixture_key),
            "database_url": f"postgresql://u:{db_passwords[0]}@host/fleet",
            "database_direct_url": f"postgresql://u@host/fleet?password={db_passwords[2]}",
        }
    )
    lm = dspy.LM("openai/gpt-4o-mini", engine=Engine())
    prompt = Request(
        model="openai/gpt-4o-mini",
        messages=(
            Message.user(
                f"Inspect {signed_url}; media data:image/png;base64,{inline_media} {credentials}"
            ),
        ),
    )

    def failure(token: str) -> None:
        """Run the failing fixture."""
        raise ValueError(fixture_body)

    tool = dspy.Tool(failure)
    activity = RunActivity()
    with (
        tracing.capture(settings),
        tracing.span("fleet.capture.test", root=True) as root,
        activity.models("primary"),
    ):
        mlflow.update_current_trace(request_preview=tracing.preview(credentials))
        assert lm(prompt).usage.total_tokens == 30
        assert lm(prompt).usage.total_tokens == 30  # Same request, served from the DSPy cache.
        with pytest.raises(LMStreamAssemblyError):
            lm(Request(lm.model, (Message.user("partial"),)), cache=False)
        assert (
            lm(Request(lm.model, (Message.user("unreported"),)), cache=False).usage.total_tokens
            is None
        )
        with pytest.raises(ValueError, match=fixture_body):
            tool(token=f"{fixture_key} {credentials}")
        for label in ("invalid", "invalid_private_code"):
            with pytest.raises(dspy.LMInvalidRequestError):
                lm(Request(lm.model, (Message.user(label),)), cache=False)

    mlflow.flush_trace_async_logging()
    trace = mlflow.get_trace(root.trace_id)
    assert trace is not None
    assert trace.info.request_preview == " / ".join("[REDACTED]" for _ in db_passwords)
    first, cached, partial, unreported, invalid, invalid_private_code = [
        span for span in trace.data.spans if span.name == "LM.__call__"
    ]
    assert invalid.attributes["fleet.model.http_status"] == 400
    assert invalid.attributes["fleet.model.error_code"] == "invalid_prompt"
    assert "fleet.model.error_code" not in invalid_private_code.attributes
    assert first.parent_id == cached.parent_id == root.span_id
    assert first.attributes["mlflow.chat.tokenUsage"] == {
        "input_tokens": 20,
        "output_tokens": 10,
        "total_tokens": 30,
    }
    assert cached.attributes["fleet.model.cache_hit"] is True
    assert "mlflow.chat.tokenUsage" not in cached.attributes
    assert partial.attributes["mlflow.chat.tokenUsage"]["total_tokens"] == 6
    assert partial.status.status_code == SpanStatusCode.ERROR
    assert unreported.attributes["fleet.model.usage_reported"] is False
    assert "mlflow.chat.tokenUsage" not in unreported.attributes
    assert trace.info.token_usage == {"input_tokens": 24, "output_tokens": 12, "total_tokens": 36}
    rows = activity.close(timed_out=False)
    assert [row["kind"] for row in rows] == ["model"] * 6
    assert rows[0]["input_tokens"] == 20 and rows[0]["output_tokens"] == 10
    assert rows[1]["cached"] is True and "input_tokens" not in rows[1]
    assert rows[2]["status"] == "failed" and rows[2]["output_tokens"] == 2
    assert "input_tokens" not in rows[3] and "output_tokens" not in rows[3]
    assert fixture_key not in json.dumps(rows) and fixture_body not in json.dumps(rows)
    assert first.outputs["truncated"] is True
    assert len(json.dumps(first.outputs, ensure_ascii=False).encode()) <= 16 * 1024
    failed = next(s for s in trace.data.spans if s.name == "Tool.failure")
    assert failed.status.status_code == SpanStatusCode.ERROR
    assert failed.attributes["error.type"] == "ValueError"
    assert not failed.events
    assert not any(
        marker in trace.to_json()
        for marker in (
            fixture_key,
            fixture_body,
            inline_media,
            "signature-marker",
            "mlflow-attachment://",
            *db_passwords,
        )
    )


def test_saved_turns_hide_trace_links_and_the_threads_of_global_memories():
    def details(url):
        return {"type": "data-turn-details", "data": {"elapsed_ms": 5, "trace_url": url}}

    def memory(*sources):
        evidence = {"outputs": {"Supplied sources": list(sources), "Matched memories": 2}}
        return {"type": "data-run-activity", "data": {"kind": "memory", "evidence": evidence}}

    shared = {"memory_id": "g", "scope": "global"}
    local = {"memory_id": "p", "scope": "project", "origin_session_id": "own-thread"}
    saved = [details("https://trace"), memory({**shared, "origin_session_id": "other"}, local)]
    child = {"type": "tool-subagent", "output": {"id": "child", "parts": [details("https://t")]}}
    message = {"role": "assistant", "parts": [*saved, child]}

    member = public_transcript([message], is_admin=False)[0]["parts"]
    assert member[:2] == [details(None), memory(shared, local)]
    assert member[2]["output"]["parts"] == [details(None)]
    admin = public_transcript([message], is_admin=True)[0]["parts"]
    assert admin == [details("https://trace"), memory(shared, local), child]
    # The stored parts stay as they were.
    assert saved[1]["data"]["evidence"]["outputs"]["Supplied sources"][0]["origin_session_id"]
