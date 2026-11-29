"""Project execution evidence from approved fields before chat delivery."""

import json
import re
from collections.abc import Mapping
from typing import Any

from dspy.experimental import Choice, Noul, Score
from dspy.primitives.repl_types import REPLVariable
from pydantic import SecretStr

from .config import Settings
from .opt_datasets import database_url_secrets
from .tracing import payload

TURN_BYTES = 128 * 1024
ROW_BYTES = 16 * 1024
_PRIVATE_TEXT = re.compile(
    r"<(think|thinking|analysis|reasoning)\b[^>]*>.*?(?:</\1\s*>|\Z)", re.I | re.S
)
_PRIVATE_FIELDS = re.compile(
    r"(?:.*(?:credential|password|secret|api.?key|access.?token).*|authorization|headers|"
    r"continuation|encrypted_content|reasoning|reasoning_content|thinking|analysis|memories|"
    r"active_skills|history|prior_turns|variables_info|repl_entry|instructions|system)",
    re.I,
)
_OUTPUT_FIELDS = {"code", "answer", "artifact_paths", "needs_skill", "primary_skill"}
_TYPE_NAME = re.compile(r"[a-zA-Z0-9_ .|,\[\]\-]{1,120}\Z")


def evidence_secrets(settings: Settings) -> tuple[str, ...]:
    return (
        *database_url_secrets(settings),
        *(
            value.get_secret_value()
            for key in Settings.model_fields
            if isinstance(value := getattr(settings, key), SecretStr) and value.get_secret_value()
        ),
    )


def _safe(value: Any, depth: int = 0) -> Any:
    if depth >= 12:
        return {"truncated": True}
    if isinstance(value, str):
        return _PRIVATE_TEXT.sub("[Private content omitted]", value).replace("\0", "\ufffd")
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, Mapping):
        if value.get("__dspy__") == "wire" and value.keys() == {"__dspy__", "session", "value"}:
            return _safe(value["value"], depth + 1)
        return {
            k: _safe(v, depth + 1)
            for k, v in value.items()
            if isinstance(k, str) and not _PRIVATE_FIELDS.fullmatch(k)
        }
    if isinstance(value, (list, tuple)):
        return [_safe(item, depth + 1) for item in value]
    return {"unavailable": True}


def redact_evidence(value: Any, secrets: tuple[str, ...]) -> Any:
    return payload(_safe(value), secrets)


def wire_size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _field_types(fields: Mapping) -> list[dict[str, str]]:
    result = []
    for name, field in fields.items():
        annotation = getattr(field, "annotation", None)
        label = getattr(annotation, "__name__", None) or str(annotation)
        result.append(
            {"name": name, "type": label if _TYPE_NAME.fullmatch(label) else "Structured value"}
        )
    return result


def signature_details(signature: Any) -> dict[str, list[dict[str, str]]]:
    return {
        "inputs": _field_types(getattr(signature, "input_fields", {})),
        "outputs": _field_types(getattr(signature, "output_fields", {})),
    }


def predict_inputs(inputs: Mapping, task: str) -> dict:
    values: dict = {}
    for name in ("iteration", "files_manifest", "dispatch_inputs"):
        if name in inputs:
            values[name] = inputs[name]
    variables = inputs.get("variables_info", ())
    if task and isinstance(variables, (list, tuple)):
        preview = REPLVariable.from_value("task", task).preview
        if any(
            isinstance(var, str) and var.startswith("Variable: `task`") and preview in var
            for var in variables
        ):
            values["task"] = preview
    if task and isinstance(value := inputs.get("task"), str) and task in value:
        values["task"] = task
    if isinstance(history := inputs.get("history"), Mapping):
        values["Prior history entries"] = len(history.get("messages", ()))
    elif isinstance(entries := getattr(history, "messages", None), list):
        values["Prior history entries"] = len(entries)
    return values


def predict_outputs(value: Any) -> dict:
    if not (hasattr(value, "keys") and hasattr(value, "__getitem__")):
        return {}
    return {
        name: item.model_dump(mode="json") if isinstance(item, (Choice, Noul, Score)) else item
        for name in value.keys()
        if name in _OUTPUT_FIELDS
        for item in (value[name],)
    }


def _message_parts(value: Any) -> list:
    if isinstance(value, Mapping):
        return list(value.get("parts") or [])
    return list(getattr(value, "parts", ()) or ())


def _field(value: Any, name: str, default: Any = None) -> Any:
    return value.get(name, default) if isinstance(value, Mapping) else getattr(value, name, default)


def request_values(request: Any, task: str) -> dict:
    messages = _field(request, "messages", ())
    if not isinstance(messages, (tuple, list)):
        return {}
    result: dict = {"Message roles": [_field(item, "role") for item in messages[:48]]}
    preview = REPLVariable.from_value("task", task).preview if task else ""
    for message in reversed(messages):
        if _field(message, "role") != "user":
            continue
        for part in _message_parts(message):
            content = _field(part, "text", "")
            if task and isinstance(content, str):
                if task in content:
                    return {**result, "User task": task}
                if preview and (
                    preview in content or json.dumps(preview, ensure_ascii=False)[1:-1] in content
                ):
                    return {**result, "User task preview": preview}
    return result


def declared_fields(completion: Any) -> dict:
    """Extract explicitly returned fields from the adapter response body."""
    if not isinstance(completion, str) or len(completion) > 65536:
        return {}
    completion = _PRIVATE_TEXT.sub("", completion).strip()
    if match := re.fullmatch(r"```(?:json|xml)?\s*(.*?)\s*```", completion, re.S | re.I):
        completion = match[1]
    if completion.startswith("{"):
        try:
            parsed = json.loads(completion)
        except ValueError:
            return {}
        return {key: value for key, value in parsed.items() if key in _OUTPUT_FIELDS | {"plan"}}
    # Tags inside Python strings must stay source text, never become separate plan fields.
    code = re.fullmatch(
        r"(?:<plan>\s*(.*?)\s*</plan>\s*)?<code>\s*(.*?)\s*</code>", completion, re.S
    )
    answer = re.fullmatch(r"<answer>\s*(.*?)\s*</answer>", completion, re.S)
    result = {"code": code[2]} if code else {"answer": answer[1]} if answer else {}
    if code and code[1] is not None:
        result["plan"] = code[1]
    return result


def response_values(response: Any) -> dict:
    message = _field(response, "message")
    result: dict = {}
    if isinstance(reason := _field(response, "finish_reason"), str):
        result["Finish reason"] = reason
    for part in _message_parts(message):
        if _field(part, "type") == "text":
            result.update(
                {
                    name: value
                    for name, value in declared_fields(_field(part, "text")).items()
                    if name != "plan"
                }
            )
    return result


_SPAN_NAME = re.compile(r"(?:fleet|daytona|Predict|RLM|LM|\w+Adapter|Tool)\.[\w.]{1,72}\Z")
_EVENT_NAME = re.compile(r"[a-zA-Z0-9._ -]{1,80}\Z")
_SETUP_CODE = re.compile(r"_raw_active_skills|def __dspy_bootstrap|^import dspy\s*$")


def _span_sections(span: Any, task: str) -> dict:
    inputs, outputs = span.inputs or {}, span.outputs or {}
    result: dict = {}
    if span.name in {"LM.__call__", "LM.acall"}:
        result["inputs"] = request_values(_field(inputs, "prompt"), task)
        result["outputs"] = response_values(outputs)
    if span.name == "daytona.python.execute":
        code = _field(inputs, "code")
        if isinstance(code, str) and not _SETUP_CODE.search(code):
            result["python"] = {
                "code": code,
                "result": _field(outputs, "stdout", _field(outputs, "submission")),
            }
    if span.name == "fleet.memory.retrieve":
        result["outputs"] = {
            key: value
            for key in ("memories", "procedures")
            if isinstance(value := _field(outputs, key), int)
        }
    events = [event.name for event in span.events[:20] if _EVENT_NAME.fullmatch(event.name)]
    if isinstance(error := span.attributes.get("error.type"), str) and _EVENT_NAME.fullmatch(error):
        events.append(error)
    if events:
        result["events"] = events
    if _field(inputs, "truncated") is True or _field(outputs, "truncated") is True:
        result["truncated"] = True
    return result


def historical_evidence(trace: Any, task: str, secrets: tuple[str, ...]) -> list[dict]:
    """Expose the recorded hierarchy, projecting only known span payloads."""
    spans = []
    size = 0
    for span in trace.data.spans:
        if not _SPAN_NAME.fullmatch(span.name):
            continue
        evidence = redact_evidence(_span_sections(span, task), secrets)
        row = {
            "id": span.span_id,
            "parent_id": span.parent_id,
            "name": span.name,
            "status": span.status.status_code.name,
            "elapsed_ms": (span.end_time_ns - span.start_time_ns) // 1_000_000
            if span.end_time_ns is not None
            else None,
            "evidence": evidence,
        }
        size += wire_size(row)
        if len(spans) >= 100 or size > TURN_BYTES:
            spans.append(
                {
                    "id": "omitted",
                    "parent_id": None,
                    "name": "Additional spans omitted",
                    "status": "OK",
                    "elapsed_ms": None,
                    "evidence": {"truncated": True},
                }
            )
            break
        spans.append(row)
    return spans


def public_transcript(messages: list[dict]) -> list[dict]:
    """Legacy notes have no source marker and may contain native thinking text."""
    return [
        {
            **message,
            "parts": [
                _public_part(part)
                for part in message.get("parts", [])
                if part.get("type") != "reasoning"
            ],
        }
        for message in messages
    ]


def _public_part(part: dict) -> dict:
    if part.get("type") == "tool-subagent" and isinstance(output := part.get("output"), dict):
        return {**part, "output": public_transcript([output])[0]}
    return part
