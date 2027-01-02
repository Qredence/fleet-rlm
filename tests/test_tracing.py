"""Inspect exported traces by run or session and verify behavior during tracking outages."""

from __future__ import annotations

import asyncio
import json
import threading
from contextlib import asynccontextmanager, contextmanager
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
from support.workspace import PAYLOAD, OfflineStorage, OfflineStore

from fleet_rlm import tracing
from fleet_rlm.api import application as api
from fleet_rlm.db import core, knowledge, models, sessions
from fleet_rlm.llm import factory, resolution
from fleet_rlm.memory import module as memories_api
from fleet_rlm.rlm import agent
from fleet_rlm.rlm import tools as tool_api
from fleet_rlm.runtime import Runtime
from fleet_rlm.turn.callbacks import RunActivity, public_transcript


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
    ("outcome", "stage", "kind"),
    [
        ("timeout", "rlm", "timeout"),
        ("timeout", "rlm", "lm_timeout"),
        ("failed", "rlm", "parse"),
        ("failed", "turn.finalize", "finalize"),
    ],
)
async def test_turn_failure_is_searchable_in_mlflow(
    offline, monkeypatch, trace_uri, outcome, stage, kind
):
    uri = trace_uri
    runtime = api.app.state.runtime
    api.app.state.runtime = replace(
        runtime,
        settings=runtime.settings.model_copy(update={"mlflow_tracking_uri": uri}),
    )
    error: Exception = TimeoutError("Private provider timeout")
    if kind == "lm_timeout":
        error = dspy.LMTimeoutError("Private provider stalled")
        error.__cause__ = RuntimeError("socket timeout")
    elif outcome == "failed":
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
    if outcome == "timeout":
        assert offline.finish.await_args.kwargs["retire_sandbox_id"] == "test-sandbox"
        assert "Turn timed out" in response.text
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
    assert "Private provider" not in trace.to_json()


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


def patch_lifespan(monkeypatch, lifespan_settings) -> SimpleNamespace:
    """Let api.lifespan start without external services and return its database engine."""
    engine = SimpleNamespace(dispose=AsyncMock())

    @asynccontextmanager
    async def daytona_client(_settings):
        yield SimpleNamespace(v2=SimpleNamespace())

    monkeypatch.setattr(api, "Settings", lambda: lifespan_settings)
    monkeypatch.setattr(core, "create_db", lambda _settings: (engine, OfflineStore()))
    monkeypatch.setattr(core, "check_schema_revision", AsyncMock())
    monkeypatch.setattr(sessions, "reap_stale_runs", AsyncMock(return_value=0))
    monkeypatch.setattr(sessions, "delete_unused_objects", AsyncMock(return_value=[]))
    monkeypatch.setattr(api, "ObjectStorage", OfflineStorage)
    monkeypatch.setattr(api, "make_daytona_client", daytona_client)
    return engine


async def test_lifespan_disables_dspy_cache_and_closes_lms_without_configure(
    monkeypatch, settings, tmp_path
):
    closed: list[str] = []

    def fake_async_lm(label: str):
        async def aclose():
            closed.append(f"aclose:{label}")

        return SimpleNamespace(model=label, aclose=aclose)

    def fake_sync_lm(label: str):
        return SimpleNamespace(model=label, close=lambda: closed.append(f"close:{label}"))

    created = iter([fake_async_lm("root"), fake_sync_lm("sub")])
    engine = patch_lifespan(
        monkeypatch,
        settings.model_copy(update={"mlflow_tracking_uri": None, "skills_dir": tmp_path}),
    )
    monkeypatch.setattr(resolution, "settings_lm", lambda *_args, **_kwargs: next(created))
    monkeypatch.setattr(dspy, "LM", lambda *_args, **_kwargs: fake_async_lm("decision"))

    async with api.lifespan(api.app):
        assert dspy.cache.enable_disk_cache is False
        assert dspy.cache.enable_memory_cache is False
        assert dspy.settings.disable_history is True
        assert closed == []

    assert set(closed) == {"aclose:root", "close:sub", "aclose:decision"}
    engine.dispose.assert_awaited_once()


async def test_the_startup_sweep_runs_behind_the_server_and_stops_before_storage_closes(
    monkeypatch, settings, tmp_path
):
    order: list[str] = []
    sweeping = asyncio.Event()

    async def blocked_sweep(_runtime):
        sweeping.set()
        try:
            await asyncio.Event().wait()
        finally:
            order.append("sweep stopped")

    patch_lifespan(
        monkeypatch,
        settings.model_copy(update={"mlflow_tracking_uri": None, "skills_dir": tmp_path}),
    )
    monkeypatch.setattr(resolution, "settings_lm", lambda *_args, **_kwargs: DummyLM([]))
    monkeypatch.setattr(dspy, "LM", lambda *_args, **_kwargs: DummyLM([]))
    monkeypatch.setattr(api, "sweep_objects", blocked_sweep)

    async with asyncio.timeout(5):
        async with api.lifespan(api.app):
            monkeypatch.setattr(
                api.app.state.runtime.storage, "close", lambda: order.append("storage closed")
            )
            await sweeping.wait()

    assert order == ["sweep stopped", "storage closed"]


async def test_sequential_lifespans_initialize_mlflow_without_configure_owner_error(
    monkeypatch, settings, tmp_path, trace_uri, caplog
):
    lifespan_settings = settings.model_copy(
        update={
            "mlflow_tracking_uri": trace_uri,
            "mlflow_experiment": f"seq-lifespan-{uuid4().hex[:8]}",
            "skills_dir": tmp_path,
        }
    )
    patch_lifespan(monkeypatch, lifespan_settings)
    monkeypatch.setattr(
        resolution, "settings_lm", lambda *_args, **_kwargs: DummyLM([{"answer": "ok"}])
    )
    monkeypatch.setattr(dspy, "LM", lambda *_args, **_kwargs: DummyLM([]))

    def forbid_configure(*_args, **_kwargs):
        raise AssertionError("lifespan must not call dspy.configure inside an async task")

    monkeypatch.setattr(dspy, "configure", forbid_configure)

    async def run_one_lifespan() -> tuple[str, str]:
        async with api.lifespan(api.app):
            runtime = api.app.state.runtime
            async with asyncio.timeout(5):
                while runtime.tracking_pending:
                    await asyncio.sleep(0.01)
            assert runtime.tracking_pending is False
            assert runtime.mlflow_experiment_id is not None
            with tracing.span("fleet.lifespan.probe", root=True) as probe:
                assert probe is not None
                trace_id = probe.trace_id
            return runtime.mlflow_experiment_id, trace_id

    caplog.clear()
    exp1, trace1 = await asyncio.create_task(run_one_lifespan())
    exp2, trace2 = await asyncio.create_task(run_one_lifespan())
    assert exp1 == exp2
    assert trace1 != trace2
    assert tracing._CALLBACK_REFS == 0
    assert tracing._REGISTERED_CALLBACK is None
    assert "MLflow unavailable" not in caplog.text
    assert "RuntimeError" not in caplog.text


async def test_drain_orphaned_workers_drains_pending_lm_closes(settings):
    loop = asyncio.get_running_loop()
    close_started = asyncio.Event()
    allow_close = asyncio.Event()
    close_finished = asyncio.Event()

    class SlowAsyncLM(dspy.BaseLM):
        async def aclose(self) -> None:
            close_started.set()
            await allow_close.wait()
            close_finished.set()

    runtime = Runtime(
        settings=settings,
        sessionmaker=SimpleNamespace(),  # type: ignore[arg-type]
        daytona=SimpleNamespace(),  # type: ignore[arg-type]
        storage=SimpleNamespace(),  # type: ignore[arg-type]
        skills=SimpleNamespace(),  # type: ignore[arg-type]
        lm=DummyLM([]),
        sub_lm=DummyLM([]),
        decision_lm=DummyLM([]),
        turn_semaphore=asyncio.Semaphore(1),
    )

    lm = SlowAsyncLM(model="openai/gpt-4o-mini")
    owned = factory.OwnedLMs()
    owned.track(lm)
    worker: asyncio.Future[object] = loop.create_future()
    owned.defer_to(worker)
    runtime.track_orphaned_worker(worker)

    drain_task = asyncio.create_task(runtime.drain_orphaned_workers(timeout=2.0))
    await asyncio.sleep(0)
    worker.set_result("done")
    await asyncio.wait_for(close_started.wait(), timeout=2.0)
    assert not drain_task.done()
    allow_close.set()
    await asyncio.wait_for(drain_task, timeout=2.0)
    assert close_finished.is_set()
    assert not any(task.get_loop() is loop for task in factory._PENDING_LM_CLOSES)


async def test_lifespan_shutdown_drains_orphaned_workers_before_tracking_and_lms(
    monkeypatch, settings, tmp_path, trace_uri
):
    events: list[str] = []
    lifespan_settings = settings.model_copy(
        update={
            "mlflow_tracking_uri": trace_uri,
            "mlflow_experiment": f"lifo-order-{uuid4().hex[:8]}",
            "skills_dir": tmp_path,
        }
    )
    patch_lifespan(monkeypatch, lifespan_settings)

    def make_lm(name: str):
        async def aclose() -> None:
            events.append(f"close_lm:{name}")

        return SimpleNamespace(model=name, aclose=aclose)

    lms = iter([make_lm("root"), make_lm("sub")])
    monkeypatch.setattr(resolution, "settings_lm", lambda *_args, **_kwargs: next(lms))
    monkeypatch.setattr(
        resolution, "resolve_decision_lm", lambda *_args, **_kwargs: make_lm("decision")
    )

    @asynccontextmanager
    async def spy_tracking(runtime, _experiment):
        runtime.tracking_pending = False
        events.append("tracking:enter")
        try:
            yield
        finally:
            events.append("tracking:exit")

    monkeypatch.setattr(api, "tracking_client", spy_tracking)

    original_drain = Runtime.drain_orphaned_workers

    async def spy_drain(self: Runtime, timeout: float) -> None:
        events.append("drain_orphaned_workers")
        await original_drain(self, timeout)

    monkeypatch.setattr(Runtime, "drain_orphaned_workers", spy_drain)

    async with api.lifespan(api.app):
        assert api.app.state.runtime is not None

    drain_idx = events.index("drain_orphaned_workers")
    tracking_exit_idx = events.index("tracking:exit")
    close_indices = [idx for idx, item in enumerate(events) if item.startswith("close_lm:")]
    assert drain_idx < tracking_exit_idx
    assert all(tracking_exit_idx < idx for idx in close_indices)


async def test_media_types_and_lm15_parts_redact_without_base64_leakage():
    from dspy.experimental import Document
    from dspy.lm15 import AudioPart, DocumentPart, ImagePart
    from pydantic import BaseModel

    img_secret = "A" * 50_000
    aud_secret = "B" * 50_000
    doc_secret = "C" * 50_000
    part_secret = "D" * 50_000
    exp_doc_secret = "E" * 50_000

    img = dspy.Image(f"data:image/png;base64,{img_secret}")
    aud = dspy.Audio(data=aud_secret, audio_format="wav")
    pdf = dspy.File(file_data=f"data:application/pdf;base64,{doc_secret}", filename="doc.pdf")
    exp_doc = Document(data=exp_doc_secret, media_type="application/pdf")

    samples = [
        (img, "image", img_secret),
        (aud, "audio", aud_secret),
        (pdf, "file", doc_secret),
        (exp_doc, "document", exp_doc_secret),
        (ImagePart(data=part_secret, media_type="image/png"), "image", part_secret),
        (AudioPart(data=part_secret, media_type="audio/wav"), "audio", part_secret),
        (DocumentPart(data=part_secret, media_type="application/pdf"), "document", part_secret),
    ]
    activity = RunActivity()
    row_id = activity.start("memory")
    for obj, expected_type, marker in samples:
        plain = tracing._plain(obj)
        assert plain == {"type": expected_type, "content": "[omitted]"}
        bounded = tracing.payload({"item": obj})
        assert bounded == {"item": {"type": expected_type, "content": "[omitted]"}}
        assert marker[:32] not in json.dumps(bounded)
        activity.evidence(row_id, sample=obj)
        serialized = json.dumps(activity.rows())
        assert marker[:32] not in serialized

    # Nested media inside BaseModel and dspy.History (including invalid File) must never leak
    # raw base64 or collapse unrelated payload fields via PydanticSerializationError.
    class AttachmentBox(BaseModel):
        note: str
        photo: dspy.Image
        clip: dspy.Audio
        doc: Document

    bad_file = dspy.File.model_construct(file_data=f"RAW-{doc_secret}", filename="bad.bin")
    nested = {
        "box": AttachmentBox(note="keep-me", photo=img, clip=aud, doc=exp_doc),
        "history": dspy.History(
            messages=[{"note": "turn-1", "img": img, "aud": aud, "bad_file": bad_file}]
        ),
        "custom_str": (
            "before <<CUSTOM-TYPE-START-IDENTIFIER>>"
            f'[{{"type": "input_audio", "data": "{aud_secret}"}}]'
            "<<CUSTOM-TYPE-END-IDENTIFIER>> after"
        ),
    }
    nested_payload = tracing.payload(nested)
    assert nested_payload["box"] == {
        "note": "keep-me",
        "photo": {"type": "image", "content": "[omitted]"},
        "clip": {"type": "audio", "content": "[omitted]"},
        "doc": {"type": "document", "content": "[omitted]"},
    }
    assert nested_payload["history"] == {
        "messages": [
            {
                "note": "turn-1",
                "img": {"type": "image", "content": "[omitted]"},
                "aud": {"type": "audio", "content": "[omitted]"},
                "bad_file": {"type": "file", "content": "[omitted]"},
            }
        ]
    }
    assert nested_payload["custom_str"] == "before [omitted] after"
    rendered_nested = json.dumps(nested_payload)
    for marker in (img_secret, aud_secret, doc_secret, exp_doc_secret):
        assert marker[:32] not in rendered_nested

    # Verify activity records error="timeout" for dspy.LMTimeoutError.
    timeout_activity = RunActivity()
    with pytest.raises(dspy.LMTimeoutError), timeout_activity.step("skill_route"):
        raise dspy.LMTimeoutError("provider stalled")
    assert timeout_activity.rows()[0]["error"] == "timeout"

    class TimeoutEngine:
        def complete(self, _request):
            raise dspy.LMTimeoutError("provider stalled")

    lm_activity = RunActivity()
    failing_lm = dspy.BaseLM(
        model="openai/gpt-4o-mini",
        model_type="chat",
        cache=False,
        num_retries=0,
        engine=TimeoutEngine(),
    )
    with pytest.raises(dspy.LMTimeoutError), lm_activity.models("primary"):
        failing_lm("hi")
    closed_rows = lm_activity.close(timed_out=False)
    assert closed_rows[0]["error"] == "timeout"


async def test_refine_turn_uses_redacted_mlflow_trace_and_disables_history(
    offline, monkeypatch, trace_uri
):
    canary = "sk-canary-memory-refine-9876543210"
    inline_media = "inline-refine-base64-marker"
    run_id = uuid4()
    session_id = offline.store.session_id
    run = models.Run(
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
    monkeypatch.setattr(knowledge, "get_turn_for_refinement", lookup)

    async def save(_db, sid, source_id, **fields):
        record = models.Memory(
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

    monkeypatch.setattr(knowledge, "save_turn_memory", AsyncMock(side_effect=save))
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
    def trace_ids():
        mlflow.flush_trace_async_logging()
        return {t.info.trace_id for t in mlflow.search_traces(locations=["0"], return_type="list")}

    before_disabled = trace_ids()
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
    assert trace_ids() == before_disabled
    assert sub_lm.history == []
    assert decision_lm.history == []
    assert len(GLOBAL_HISTORY) == before_global_history


async def test_refine_turn_records_cancelled_trace_outcome_and_propagates(
    offline, monkeypatch, trace_uri
):
    run_id = uuid4()
    session_id = offline.store.session_id
    run = models.Run(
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
    monkeypatch.setattr(knowledge, "get_turn_for_refinement", AsyncMock(return_value=(run, None)))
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

    visible = public_transcript([message])[0]["parts"]
    assert visible == [details("https://trace"), memory(shared, local), child]
    # The stored parts stay as they were.
    assert saved[1]["data"]["evidence"]["outputs"]["Supplied sources"][0]["origin_session_id"]


async def test_full_trace_capture_preserves_unbounded_payloads_and_redacts_secrets(
    settings, trace_uri
):
    canary = "sk-full-capture-canary-9876543210"
    inline_media = "M" * 4000
    large_text = "x" * 20_000

    class FullEngine:
        def complete(self, request):
            return Response(
                id="resp-full-1",
                model="fixture/full-model",
                finish_reason="stop",
                message=Message.assistant(f"{canary} {large_text}"),
                usage=Usage(input_tokens=12, output_tokens=8, total_tokens=20),
            )

    full_settings = settings.model_copy(
        update={
            "mlflow_tracking_uri": trace_uri,
            "mlflow_experiment": f"fixture-full-{uuid4().hex[:8]}",
            "mlflow_full_trace_capture": True,
            "llm_api_key": SecretStr(canary),
        }
    )
    lm = dspy.LM("openai/gpt-4o-mini", cache=False, engine=FullEngine())
    prompt_text = f"Prompt {canary} data:image/png;base64,{inline_media} {large_text}"
    prompt = Request(
        model="openai/gpt-4o-mini",
        messages=(Message.user(prompt_text),),
        config=dspy.lm15.Config(temperature=0.2),
    )

    with (
        tracing.capture(full_settings),
        tracing.span("fleet.full.capture.test", root=True) as root,
    ):
        assert root is not None
        lm(prompt, rollout_id=7)

    mlflow.flush_trace_async_logging()
    trace = mlflow.get_trace(root.trace_id)
    assert trace is not None
    [lm_span] = [span for span in trace.data.spans if span.name == "LM.__call__"]
    assert lm_span.inputs["rollout_id"] == 7
    assert lm_span.inputs["prompt"]["config"]["temperature"] == 0.2
    assert isinstance(lm_span.outputs, dict)
    assert lm_span.outputs.get("truncated") is not True
    assert lm_span.outputs["id"] == "resp-full-1"
    assert lm_span.outputs["usage"]["total_tokens"] == 20
    assert len(json.dumps(lm_span.outputs, ensure_ascii=False).encode()) > 16 * 1024
    serialized = trace.to_json()
    assert canary not in serialized
    assert inline_media[:32] not in serialized


async def test_without_tracing_suppresses_evaluate_callbacks_and_model_call_usage_errors(
    settings, monkeypatch, trace_uri
):
    eval_calls: list[str] = []
    monkeypatch.setattr(
        MlflowCallback,
        "on_evaluate_start",
        lambda self, call_id, instance, inputs: eval_calls.append(f"start:{call_id}"),
    )
    monkeypatch.setattr(
        MlflowCallback,
        "on_evaluate_end",
        lambda self, call_id, outputs, exception=None: eval_calls.append(f"end:{call_id}"),
    )

    process_cb = tracing.FleetMlflowCallback(process_wide=True)
    worker_cb = tracing.FleetMlflowCallback()

    # Process-wide server callback never runs MlflowCallback evaluate hooks.
    process_cb.on_evaluate_start("c1", object(), {})
    process_cb.on_evaluate_end("c1", 1.0)
    assert eval_calls == []

    # Worker callback honors without_tracing().
    with tracing.without_tracing():
        worker_cb.on_evaluate_start("c2", object(), {})
        worker_cb.on_evaluate_end("c2", 1.0)
    assert eval_calls == []

    worker_cb.on_evaluate_start("c3", object(), {})
    worker_cb.on_evaluate_end("c3", 1.0)
    assert eval_calls == ["start:c3", "end:c3"]

    # Failing ModelCallUsage.open must not report false cache_hit=True, drop fallback usage,
    # leak model_call_usage, or leave MLflow's active span stuck on the ended LM span.
    class UsageEngine:
        def complete(self, request):
            return Response(
                id="resp-usage",
                model="fixture/model",
                finish_reason="stop",
                message=Message.assistant("hello"),
                usage=Usage(input_tokens=11, output_tokens=7, total_tokens=18),
            )

    @contextmanager
    def broken_track_usage():
        raise RuntimeError("track_usage unavailable")
        yield  # pragma: no cover

    monkeypatch.setattr(dspy, "track_usage", broken_track_usage)
    lm = dspy.LM("openai/gpt-4o-mini", cache=True, engine=UsageEngine())
    monkeypatch.setattr(dspy, "cache", SimpleNamespace(get=lambda *_: None, put=lambda *_: None))

    activity = RunActivity()
    with (
        tracing.capture(settings),
        tracing.span("fleet.usage.failure", root=True) as root,
        activity.models("primary"),
    ):
        assert root is not None
        lm(Request(lm.model, (Message.user("hi"),)))
        assert mlflow.get_current_active_span().span_id == root.span_id

    assert mlflow.get_current_active_span() is None
    assert tracing.model_call_usage.get() is None
    mlflow.flush_trace_async_logging()
    trace = mlflow.get_trace(root.trace_id)
    assert trace is not None
    [lm_span] = [span for span in trace.data.spans if span.name == "LM.__call__"]
    assert lm_span.attributes.get("fleet.model.cache_hit") is not True
    assert lm_span.attributes["mlflow.chat.tokenUsage"] == {
        "input_tokens": 11,
        "output_tokens": 7,
        "total_tokens": 18,
    }
    rows = activity.close(timed_out=False)
    assert len(rows) == 1
    assert rows[0]["status"] == "completed"
    assert rows[0]["cached"] is False
    assert rows[0]["input_tokens"] == 11 and rows[0]["output_tokens"] == 7


async def test_tracing_defaults_bounded_parses_colon_providers_and_tags_memory_timeout(
    settings, trace_uri, monkeypatch
):
    from mlflow.tracing.constant import SpanAttributeKey
    from pydantic import BaseModel

    from fleet_rlm.memory import service as turn_memories
    from fleet_rlm.skills.registry import SkillRegistry
    from fleet_rlm.turn.state import Turn, TurnPermit

    # Capture defaults closed (bounded=True) outside capture().
    assert tracing.bounded_capture() is True

    # Colon-delimited DSPy 3.5.1 routes extract the exact provider prefix.
    for model_name, expected_provider in (
        ("openai:gpt-5-mini", "openai"),
        ("openrouter:openai/gpt-4o", "openrouter"),
        ("neon-chat:meta-llama/llama-3.3-70b-instruct", "neon-chat"),
        ("openai/gpt-4o-mini", "openai"),
    ):
        attrs = tracing._lm_span_attributes(
            SimpleNamespace(model=model_name, model_type="chat", cache=False, kwargs={})
        )
        assert attrs[SpanAttributeKey.MODEL_PROVIDER] == expected_provider

    # Partially constructed Pydantic models do not crash payload redaction.
    class PartialModel(BaseModel):
        present: str
        missing_required: str

    partial = PartialModel.model_construct(present="hello")
    assert tracing.payload(partial) == {"present": "hello"}

    # Consolidation execution timeout inside root_trace tags fleet.outcome=timeout.
    experiment_name = f"memory-timeout-{uuid4().hex[:8]}"
    exp_id = mlflow.MlflowClient(tracking_uri=trace_uri).create_experiment(experiment_name)
    mlflow.tracing.set_destination(mlflow.entities.trace_location.MlflowExperimentLocation(exp_id))
    mem_settings = settings.model_copy(
        update={"mlflow_tracking_uri": trace_uri, "mlflow_experiment": experiment_name}
    )

    async def stall(*_args, **_kwargs):
        await asyncio.sleep(5)

    monkeypatch.setattr(turn_memories, "_MEMORY_EXECUTION_SECONDS", 0.05)
    monkeypatch.setattr(turn_memories, "effective_settings", stall)
    runtime = SimpleNamespace(
        settings=mem_settings,
        tracing_enabled=True,
        memory_semaphore=asyncio.Semaphore(1),
    )
    turn = Turn(
        run_id=uuid4(),
        session_id=uuid4(),
        prompt="remember",
        pinned_skills=[],
        skills=SkillRegistry([]),
        deadline=0.0,
        permit=TurnPermit(asyncio.Semaphore(1)),
        project_id=uuid4(),
        project_revision=0,
        project_policy={},
    )
    await turn_memories.consolidate_turn(runtime, turn, "done", [], trace_id=None)  # type: ignore[arg-type]
    mlflow.flush_trace_async_logging()
    traces = mlflow.search_traces(locations=[exp_id], return_type="list")
    assert len(traces) == 1
    assert traces[0].info.tags["fleet.outcome"] == "timeout"
    assert traces[0].info.tags["fleet.error.stage"] == "memory"
