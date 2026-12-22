"""The activity record of a turn, and what it redacts."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import dspy
import mlflow
import pytest
from dspy.adapters.xml_adapter import XMLAdapter
from dspy.lm15 import Message, Request, Response, StreamAssemblyError, TextPart, ThinkingPart, Usage
from dspy.utils.dummies import DummyLM
from dspy.utils.exceptions import AdapterParseError, LMStreamAssemblyError
from mlflow.entities import SpanStatusCode
from pydantic import SecretStr
from support.sandbox import LocalSandbox

from fleet_rlm import tracing
from fleet_rlm.activity import RunActivity
from fleet_rlm.agent import Workspace, WorkspaceInputs, run_workspace_task
from fleet_rlm.interpreter import (
    make_interpreter_factory,
)


async def test_activity_reports_recovered_xml_and_usage_without_mlflow():
    class Engine:
        def complete(self, _request):
            return Response(
                id=None,
                model="fixture/model",
                finish_reason="stop",
                message=Message.assistant("<answer>ok</answer>"),
                usage=Usage(input_tokens=11, output_tokens=3, total_tokens=14),
            )

    class RecoveringXMLAdapter(XMLAdapter):
        def __call__(self, lm, lm_kwargs, signature, demos, inputs):
            with pytest.raises(AdapterParseError):
                self.parse(signature, "<bad>private-output</bad>")
            return super().__call__(lm, lm_kwargs, signature, demos, inputs)

    activity = RunActivity()
    lm = dspy.LM("fixture/model", engine=Engine(), cache=False)
    route = activity.start("skill_route")
    with (
        tracing.without_tracing(),
        dspy.context(adapter=RecoveringXMLAdapter()),
        activity.models("decision", parent_id=route),
    ):
        prediction = await asyncio.to_thread(
            dspy.Predict("question -> answer"), question="private prompt", lm=lm
        )
    assert prediction.answer == "ok"
    activity.finish(route, skills=["table"])
    pending = activity.start("worker")
    rows = activity.close(timed_out=True)
    activity.finish(pending)
    assert activity.rows() == rows
    routing, predict, failure, model, worker = rows
    assert predict["parent_id"] == routing["id"]
    assert failure["parent_id"] == model["parent_id"] == predict["id"]
    assert (failure["status"], failure["error"]) == ("recovered", "xml_output")
    assert (model["input_tokens"], model["output_tokens"]) == (11, 3)
    assert predict["evidence"]["signature"] == {
        "inputs": [{"name": "question", "type": "str"}],
        "outputs": [{"name": "answer", "type": "str"}],
    }
    assert [event for event in predict["evidence"]["events"] if ".parse " in event] == [
        "RecoveringXMLAdapter.parse failed",
        "RecoveringXMLAdapter.parse completed",
    ]
    assert "RecoveringXMLAdapter.format completed" in predict["evidence"]["events"]
    assert model["evidence"]["outputs"]["answer"] == "ok"
    assert (worker["status"], worker["error"]) == ("interrupted", "timeout")
    assert "private" not in json.dumps(rows)


async def test_activity_redacts_model_and_call_credentials_before_a_parse_failure(monkeypatch):
    model_key = "fixture-internal-model-passphrase"
    call_key = "fixture-internal-call-passphrase"

    class Engine:
        def complete(self, request):
            return Response(
                id=None,
                model=request.model,
                finish_reason="stop",
                message=Message.assistant(
                    f"<answer>Gateway echoed {model_key} and {call_key}</answer>"
                ),
                usage=Usage(),
            )

    lm = dspy.LM("openai/gpt-4.1", api_key=model_key, cache=False)
    monkeypatch.setattr("dspy.clients.execution._engine", lambda *_: (Engine(), "openai"))
    activity = RunActivity()
    with (
        tracing.without_tracing(),
        dspy.context(adapter=XMLAdapter()),
        activity.models("primary"),
        pytest.raises(AdapterParseError),
    ):
        dspy.Predict("question -> result")(
            question="Check the response", lm=lm, config={"api_key": call_key}
        )

    rows = activity.close(timed_out=False)
    model_output = next(row["evidence"]["outputs"] for row in rows if row["kind"] == "model")
    assert model_output["answer"] == "Gateway echoed [REDACTED] and [REDACTED]"
    assert model_key not in json.dumps(rows) and call_key not in json.dumps(rows)


async def test_activity_retains_lifecycle_milestones_after_diagnostic_limit():
    activity = RunActivity()
    for _ in range(103):
        activity.finish(activity.start("model"))
    activity.finish(activity.start("publish"), artifacts=2)
    rows = activity.close(timed_out=False)
    assert [row["kind"] for row in rows] == ["model"] * 100 + ["publish", "omitted"]
    assert rows[-1]["omitted"] == 3


async def test_mlflow_capture_redacts_before_export_and_counts_leaf_usage(
    settings, monkeypatch, tmp_path, request
):
    previous_uri = mlflow.get_tracking_uri()
    mlflow.set_tracking_uri(f"sqlite:///{tmp_path / 'traces.db'}")
    request.addfinalizer(lambda: mlflow.set_tracking_uri(previous_uri))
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
        "synthetic-direct%24password",
        "synthetic-direct$password",
        "synthetic-opt+password",
        "synthetic-opt password",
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
            "database_direct_url": f"postgresql://u:{db_passwords[2]}@host/fleet",
            "optimization_database_url": SecretStr(
                f"postgresql://u@opt-host/fleet?password={db_passwords[4]}"
            ),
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


async def test_activity_records_an_action(settings, tmp_path):
    """The Activity panel shows an action's signature, inputs, note, code and submission."""
    task = "Check every row of the report. " * 100
    activity = RunActivity(prompt=task)
    code = "SUBMIT('42 rows', ['artifacts/rows.csv'])"
    with tracing.without_tracing():
        await run_workspace_task(
            Workspace(
                settings,
                inputs=WorkspaceInputs(task=task, files_manifest=[], memories=[]),
                interpreter_factory=make_interpreter_factory(
                    LocalSandbox(tmp_path), settings, asyncio.get_running_loop()
                ),
                run_id="recorded",
                emit=AsyncMock(),
                activity=activity,
                root_lm=DummyLM([{"plan": "Count and submit.", "code": code}]),
                sub_lm=DummyLM([]),
            )
        )
    evidence = next(row for row in activity.rows() if row["kind"] == "predict")["evidence"]
    assert evidence["signature"]["outputs"][-1] == {"name": "code", "type": "str"}
    assert any(field["name"] == "variables_info" for field in evidence["signature"]["inputs"])
    # The model sees a preview of a long task, so the panel does too.
    shown = evidence["inputs"]["task"]
    assert shown.startswith(task[:500]) and shown.endswith(task[-500:]) and len(shown) < len(task)
    assert evidence["note"] == {"source": "Declared action note", "text": "Count and submit."}
    assert evidence["python"]["code"] == code
    assert evidence["python"]["submission"] is True
    assert evidence["python"]["result"]["artifact_paths"] == ["artifacts/rows.csv"]


def test_activity_projects_declared_output_without_native_thinking():
    from fleet_rlm.activity import redact_evidence, response_values

    response = Response(
        id=None,
        model="fixture/model",
        finish_reason="stop",
        message=Message.assistant(
            [
                ThinkingPart(text="opaque-marker"),
                TextPart(
                    text="<think>private-marker</think><code>print('host-token-marker')</code>"
                ),
            ]
        ),
        usage=Usage(),
    )
    projected = redact_evidence(response_values(response), ("host-token-marker",))
    assert projected == {"Finish reason": "stop", "code": "print('[REDACTED]')"}
