"""The activity record of a turn, and what it redacts."""

import asyncio
import json
from types import SimpleNamespace

import dspy
import mlflow
import pytest
from dspy.adapters.xml_adapter import XMLAdapter
from dspy.lm15 import Message, Request, Response, StreamAssemblyError, Usage
from dspy.utils.exceptions import AdapterParseError, LMStreamAssemblyError
from mlflow.entities import SpanStatusCode
from pydantic import SecretStr

from fleet_rlm import tracing
from fleet_rlm.activity import RunActivity, public_transcript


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
    assert (worker["status"], worker["error"]) == ("interrupted", "timeout")
    assert "private" not in json.dumps(rows)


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


async def test_evidence_is_redacted_and_added_to_its_row():
    activity = RunActivity(secrets=("host-token-marker",))
    row = activity.start("publish")
    activity.evidence(row, outputs={"Note": "Saved with host-token-marker"})
    activity.evidence(row, artifacts=["artifacts/rows.csv"])
    activity.finish(row, artifacts=1)
    assert activity.rows()[0]["evidence"] == {
        "outputs": {"Note": "Saved with [REDACTED]"},
        "artifacts": ["artifacts/rows.csv"],
    }


def test_older_turns_are_read_without_thinking_text_or_copies():
    def row(kind: str, **data):
        return {"type": "data-run-activity", "data": {"id": kind, "kind": kind, **data}}

    published = row("publish", evidence={"artifacts": ["artifacts/rows.csv"]})
    thinking = {"type": "reasoning", "text": "private"}
    answer = {"type": "text", "text": "Done"}
    message = {
        "role": "assistant",
        "parts": [
            thinking,
            row("predict", evidence={"python": {"code": "copied()"}}),
            row("model", model="m", evidence={"outputs": {"code": "copied()"}}),
            {"type": "data-web-call", "data": {"tool": "web_search"}},
            row("skill_tool", tool="web_search"),
            published,
            {"type": "tool-subagent", "output": {"id": "child", "parts": [thinking, answer]}},
        ],
    }
    assert public_transcript([message], is_admin=True)[0]["parts"] == [
        row("predict"),
        row("model", model="m"),
        {"type": "data-web-call", "data": {"tool": "web_search"}},
        published,
        {"type": "tool-subagent", "output": {"id": "child", "parts": [answer]}},
    ]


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
