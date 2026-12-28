"""MLflow traces of a turn, and chat without MLflow."""

import asyncio
import threading
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import dspy
import mlflow
import pytest
from dspy.utils.exceptions import AdapterParseError
from support.api import PAYLOAD

from fleet_rlm import (
    agent,
    api,
    db,
    llm,
    tracing,
)
from fleet_rlm import tools as tool_api
from fleet_rlm.http.turn import state as turn_state
from fleet_rlm.storage import (
    StorageError,
)


async def test_hydration_failure_preserves_cause_in_mlflow(offline, monkeypatch, caplog, trace_uri):
    runtime = api.app.state.runtime
    monkeypatch.setattr(
        api.app.state,
        "runtime",
        replace(
            runtime, settings=offline.settings.model_copy(update={"mlflow_tracking_uri": trace_uri})
        ),
    )
    offline.storage.seed(offline.store, "files/input.csv", b"input")

    async def fail_download(*_args, **_kwargs):
        try:
            raise OSError("private storage diagnostics")
        except OSError as cause:
            raise StorageError("Could not download workspace file") from cause

    offline.storage.download.side_effect = fail_download
    caplog.set_level("INFO", logger="fleet_rlm.http")
    response = await offline.client.post(
        f"{offline.base}/chat",
        json={"messages": [{"role": "user", "parts": [{"type": "text", "text": "Hello"}]}]},
    )

    assert response.status_code == 200
    assert response.text.endswith("data: [DONE]\n\n")
    assert any(
        record.args[-1] == "OSError"
        for record in caplog.records
        if record.msg == "Turn %s failed (%s)"
    )
    trace_id = next(
        record.args[1] for record in caplog.records if record.msg == "Turn %s MLflow trace %s"
    )
    mlflow.flush_trace_async_logging()
    trace = mlflow.get_trace(trace_id)
    assert trace is not None
    root = next(span for span in trace.data.spans if span.name == "fleet.turn")
    assert root.attributes["fleet.error.stage"] == "workspace.hydrate"
    assert root.attributes["error.type"] == "OSError"
    assert trace.info.tags["fleet.outcome"] == "failed"
    assert "private storage diagnostics" not in trace.to_json()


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


def test_turn_details_link_targets_the_mlflow_trace(offline):
    runtime = api.app.state.runtime
    runtime = replace(
        runtime,
        mlflow_experiment_id="1",
        settings=runtime.settings.model_copy(
            update={"mlflow_tracking_uri": "http://localhost:5001/metrics?token=excluded"}
        ),
    )
    assert turn_state.trace_link(runtime, "tr-test") == (
        "http://localhost:5001/metrics/#/experiments/1/traces?traceId=tr-test"
    )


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


async def test_mlflow_setup_discards_late_result_and_recovers(offline, monkeypatch, trace_uri):
    from fleet_rlm import tracing as telemetry

    runtime = replace(
        api.app.state.runtime,
        settings=offline.settings.model_copy(update={"mlflow_tracking_uri": trace_uri}),
        tracking_pending=True,
    )
    release = threading.Event()
    entered = threading.Event()
    attempts = 0

    def lookup(*_):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            entered.set()
            assert release.wait(5)
            return "late"
        return "0"

    monkeypatch.setattr(telemetry, "_experiment_id", lookup)
    monkeypatch.setattr(telemetry, "_SETUP_SECONDS", 0.05)
    monkeypatch.setattr(telemetry, "_RETRY_SECONDS", 0.01)
    monkeypatch.setattr(mlflow.dspy, "autolog", lambda: None)
    destination = Mock()
    monkeypatch.setattr(mlflow.tracing, "set_destination", destination)
    try:
        async with telemetry.tracking_client(runtime, "optimizer"):
            assert await asyncio.to_thread(entered.wait, 2)
            await asyncio.sleep(0.12)
            assert runtime.tracking_pending and attempts == 1
            release.set()
            async with asyncio.timeout(2):
                while runtime.tracking_pending:
                    await asyncio.sleep(0.005)
            assert runtime.mlflow_experiment_id == "0"
            destination.assert_called_once()
            assert destination.call_args.args[0].experiment_id == "0"
    finally:
        release.set()


@pytest.mark.parametrize("failure", ["entry", "exit"])
def test_mlflow_context_preserves_turn_cancellation(monkeypatch, failure):
    from fleet_rlm.tracing import without_tracing

    @contextmanager
    def faulty_context(**_):
        if failure == "entry":
            raise OSError("context entry failed")
        yield
        raise OSError("context exit failed")

    monkeypatch.setattr(mlflow.tracing, "context", faulty_context)
    cancellation = asyncio.CancelledError()

    def cancel_turn():
        with without_tracing():
            raise cancellation

    with pytest.raises(asyncio.CancelledError) as raised:
        cancel_turn()
    assert raised.value is cancellation


async def test_mlflow_worker_relays_cancellation():
    from fleet_rlm import tracing as telemetry

    cancellation = asyncio.CancelledError()

    def cancel_sdk_call():
        raise cancellation

    with pytest.raises(asyncio.CancelledError) as raised:
        await asyncio.wait_for(telemetry._background_call(cancel_sdk_call), timeout=1)
    assert raised.value is cancellation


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


async def test_optimizer_lookup_retries_after_chat_is_ready(offline, monkeypatch, trace_uri):
    from fleet_rlm import tracing as telemetry

    runtime = replace(
        api.app.state.runtime,
        settings=offline.settings.model_copy(update={"mlflow_tracking_uri": trace_uri}),
        tracking_pending=True,
    )
    calls = []

    def lookup(_settings, name):
        calls.append(name)
        if name == "optimizer":
            assert not runtime.tracking_pending and runtime.mlflow_experiment_id == "0"
            if calls.count(name) == 1:
                raise OSError("tracker unavailable")
            return "1"
        return "0"

    monkeypatch.setattr(telemetry, "_experiment_id", lookup)
    monkeypatch.setattr(telemetry, "_RETRY_SECONDS", 0.01)
    monkeypatch.setattr(mlflow.tracing, "set_destination", Mock())
    monkeypatch.setattr(mlflow.dspy, "autolog", lambda: None)
    async with asyncio.timeout(2):
        await telemetry._initialize(runtime, "optimizer")
    assert calls == [runtime.settings.mlflow_experiment, "optimizer", "optimizer"]
    assert runtime.mlflow_optimization_experiment_id == "1"


def test_reported_usage_reads_nested_cache_and_reasoning_details():
    nested_dict = {
        "usage": {
            "prompt_tokens": 120,
            "completion_tokens": 45,
            "total_tokens": 165,
            "prompt_tokens_details": {
                "cached_tokens": 80,
                "cache_creation_tokens": 20,
            },
            "completion_tokens_details": {
                "reasoning_tokens": 15,
            },
        }
    }
    assert tracing._reported_usage(nested_dict) == {
        "input_tokens": 120,
        "output_tokens": 45,
        "total_tokens": 165,
        "cache_read_input_tokens": 80,
        "cache_creation_input_tokens": 20,
        "reasoning_tokens": 15,
    }

    object_usage = SimpleNamespace(
        usage=SimpleNamespace(
            input_tokens=50,
            output_tokens=10,
            prompt_tokens_details=SimpleNamespace(cached_tokens=0, cache_creation_tokens=12),
            completion_tokens_details=SimpleNamespace(reasoning_tokens=4),
        )
    )
    assert tracing._reported_usage(object_usage) == {
        "input_tokens": 50,
        "output_tokens": 10,
        "total_tokens": 60,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 12,
        "reasoning_tokens": 4,
    }

    # Top-level keys/aliases take precedence and invalid values (bool/negative/None) are ignored.
    precedence = {
        "usage": {
            "input_tokens": 10,
            "output_tokens": 5,
            "cache_read_tokens": 7,
            "cache_write_tokens": 3,
            "reasoning_tokens": True,
            "prompt_tokens_details": {"cached_tokens": 99, "cache_creation_tokens": -1},
            "completion_tokens_details": {"reasoning_tokens": 2},
        }
    }
    assert tracing._reported_usage(precedence) == {
        "input_tokens": 10,
        "output_tokens": 5,
        "total_tokens": 15,
        "cache_read_input_tokens": 7,
        "cache_creation_input_tokens": 3,
        "reasoning_tokens": 2,
    }

    assert tracing._reported_usage(
        {
            "usage": {
                "prompt_tokens": 10,
                "completion_tokens": 5,
                "prompt_tokens_details": None,
                "completion_tokens_details": None,
            }
        }
    ) == {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}


async def test_mlflow_capture_exports_nested_cache_and_reasoning_tokens(
    settings, monkeypatch, trace_uri
):
    monkeypatch.setattr(
        "mlflow.dspy.callback.get_autologging_config",
        lambda _flavor, key: key == "log_traces",
    )

    class Engine:
        def complete(self, request):
            label = request.messages[0].parts[0].text
            if label == "cached":
                usage = dspy.lm15.Usage(
                    input_tokens=120,
                    output_tokens=45,
                    total_tokens=165,
                    cache_read_tokens=80,
                    cache_write_tokens=20,
                    reasoning_tokens=15,
                )
            else:
                usage = dspy.lm15.Usage(input_tokens=10, output_tokens=5, total_tokens=15)
            return dspy.lm15.Response(
                id=None,
                model="anthropic/claude-sonnet-4-6",
                finish_reason="stop",
                message=dspy.lm15.Message.assistant("ok"),
                usage=usage,
            )

    lm = dspy.LM("anthropic/claude-sonnet-4-6", engine=Engine(), cache=False)
    with tracing.capture(settings), tracing.span("fleet.usage.test", root=True) as root:
        lm(dspy.lm15.Request(lm.model, (dspy.lm15.Message.user("cached"),)))
        lm(dspy.lm15.Request(lm.model, (dspy.lm15.Message.user("plain"),)))

    mlflow.flush_trace_async_logging()
    trace = mlflow.get_trace(root.trace_id)
    assert trace is not None
    cached_span, plain_span = [span for span in trace.data.spans if span.name == "LM.__call__"]
    assert cached_span.attributes["mlflow.chat.tokenUsage"] == {
        "input_tokens": 120,
        "output_tokens": 45,
        "total_tokens": 165,
        "cache_read_input_tokens": 80,
        "cache_creation_input_tokens": 20,
        "reasoning_tokens": 15,
    }
    assert plain_span.attributes["mlflow.chat.tokenUsage"] == {
        "input_tokens": 10,
        "output_tokens": 5,
        "total_tokens": 15,
    }


async def test_lifespan_disables_dspy_cache_closes_lms_and_keeps_autolog_task_safe(
    monkeypatch, settings, tmp_path
):
    from contextlib import asynccontextmanager

    from support.api import OfflineStorage, OfflineStore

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


def test_dspy_cache_is_restored_without_lazy_initialization():
    # Runs immediately after test_lifespan_* which mutates dspy.cache via dspy.configure_cache.
    assert "cache" not in dspy.__dict__


def test_dspy_cache_fixture_preserves_explicit_none(request: pytest.FixtureRequest):
    (fixture_def,) = request._fixturemanager.getfixturedefs("restore_dspy_cache", request.node)
    # Outer autouse fixture snapshots unset before this test and restores it afterward.
    dspy.cache = None
    gen = fixture_def.func()
    next(gen)
    dspy.configure_cache(enable_disk_cache=False, enable_memory_cache=True)
    with pytest.raises(StopIteration):
        next(gen)
    assert "cache" in dspy.__dict__
    assert dspy.__dict__["cache"] is None
