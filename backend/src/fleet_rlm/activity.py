"""Bounded, turn-local activity metadata for the chat timeline."""

import asyncio
import json
import re
from collections.abc import Generator, Mapping
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from threading import Lock
from time import monotonic
from typing import Any, Literal, TypedDict, Unpack

import dspy
from dspy.adapters.xml_adapter import XMLAdapter
from dspy.experimental import Choice, Noul, Score
from dspy.primitives.repl_types import REPLVariable
from dspy.utils.callback import BaseCallback
from pydantic import SecretStr

from .config import Settings, database_url_secrets
from .tracing import ModelCallUsage, model_call_usage, model_option_secrets, payload

TURN_BYTES = 128 * 1024
ROW_BYTES = 16 * 1024
_PRIVATE_TEXT = re.compile(
    r"<(think|thinking|analysis|reasoning)\b[^>]*>.*?(?:</\1\s*>|\Z)", re.IGNORECASE | re.DOTALL
)
_PRIVATE_FIELDS = re.compile(
    r"(?:.*(?:credential|password|secret|api.?key|access.?token).*|authorization|headers|"
    r"continuation|encrypted_content|reasoning|reasoning_content|thinking|analysis|memories|"
    r"active_skills|history|prior_turns|variables_info|repl_entry|instructions|system)",
    re.IGNORECASE,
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
    for name, spec in fields.items():
        annotation = getattr(spec, "annotation", None)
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
    if match := re.fullmatch(
        r"```(?:json|xml)?\s*(.*?)\s*```", completion, re.DOTALL | re.IGNORECASE
    ):
        completion = match[1]
    if completion.startswith("{"):
        try:
            parsed = json.loads(completion)
        except ValueError:
            return {}
        return {key: value for key, value in parsed.items() if key in _OUTPUT_FIELDS | {"plan"}}
    # Tags inside Python strings must stay source text, never become separate plan fields.
    code = re.fullmatch(
        r"(?:<plan>\s*(.*?)\s*</plan>\s*)?<code>\s*(.*?)\s*</code>", completion, re.DOTALL
    )
    answer = re.fullmatch(r"<answer>\s*(.*?)\s*</answer>", completion, re.DOTALL)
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


def historical_evidence(
    trace: Any, task: str, secrets: tuple[str, ...], offset: int = 0
) -> list[dict]:
    """Expose the recorded hierarchy, projecting only known span payloads."""
    spans = []
    size = 0
    for span in trace.data.spans:
        if not _SPAN_NAME.fullmatch(span.name):
            continue
        if offset:
            offset -= 1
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
        # Always keep a page's first span, so paging past an oversized one still advances.
        if len(spans) >= 100 or (spans and size > TURN_BYTES):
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


_DIAGNOSTIC_LIMIT = 100
_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,95}\Z")
_SECRET = re.compile(r"(?:^|/)(?:sk[-_]|eyJ[a-zA-Z0-9_-]{8})", re.IGNORECASE)

Kind = Literal[
    "sandbox",
    "worker",
    "skill_route",
    "skill_context",
    "skill_tool",
    "memory",
    "project_file",
    "project_search",
    "project_catalog",
    "project_excerpt",
    "predict",
    "model",
    "output_parse",
    "publish",
    "omitted",
]
Status = Literal["running", "completed", "failed", "interrupted", "skipped", "recovered"]
Role = Literal["decision", "primary", "submodel"]


class Fields(TypedDict, total=False):
    evidence: dict
    file_id: str
    project_id: str
    thread_id: str
    exchange_id: str
    count: int
    freshness: str
    reused: bool
    pinned: bool
    preview: bool
    pinned_skills: list[str]
    routing_unavailable: bool
    skills: list[str]
    tool: str
    memories: int
    procedures: int
    path: str
    revision: int
    historical: bool
    selected: bool
    artifacts: int
    omitted: int
    role: Role
    model: str
    input_tokens: int
    output_tokens: int
    cached: bool
    error: Literal["structured_output", "xml_output", "operation_failed", "timeout"]


class Row(Fields):
    id: str
    kind: Kind
    status: Status
    parent_id: str | None
    elapsed_ms: int | None


def _display_name(name: str) -> str:
    return name if _NAME.fullmatch(name) and not _SECRET.search(name) and "://" not in name else ""


@dataclass
class _Entry:
    row: Row
    started: float = field(default_factory=monotonic)


class RunActivity:
    def __init__(self, *, prompt: str = "", secrets: tuple[str, ...] = ()) -> None:
        self._loop = asyncio.get_running_loop()
        self.ready = asyncio.Event()
        self._lock = Lock()
        self._rows: dict[str, _Entry] = {}
        self._pending: dict[str, Row] = {}
        self._closed = False
        self.prompt = prompt
        self.workspace_inputs: dict = {}
        self._secrets = secrets
        self._detail_bytes = 0
        self._predict_rows: dict[str, str] = {}
        self._diagnostic_count = 0
        self._omitted = 0
        self._role: ContextVar[Role | None] = ContextVar("activity_model_role", default=None)

    def protect_secrets(self, *secrets: str) -> None:
        if not secrets:
            return
        with self._lock:
            self._secrets = tuple(dict.fromkeys((*self._secrets, *secrets)))

    def protect_text(self, text: str) -> None:
        self.protect_secrets(*(line for line in text.splitlines() if len(line.strip()) >= 8))

    def bind_prediction(self, call_id: str, row_id: str | None) -> None:
        if row_id is not None:
            with self._lock:
                self._predict_rows[call_id] = row_id

    def prediction_row(self, call_id: str) -> str | None:
        with self._lock:
            return self._predict_rows.pop(call_id, None)

    def evidence(self, row_id: str | None, **sections: object) -> None:
        if row_id is None or not sections:
            return
        safe = redact_evidence(sections, self._secrets)
        with self._lock:
            if self._closed:
                return
            row = self._rows[row_id].row
            previous = row.get("evidence", {})
            updated = {**previous, **safe}
            previous_size = wire_size(previous)
            updated_size = wire_size(updated)
            if (
                updated_size > ROW_BYTES - 32
                or self._detail_bytes + updated_size - previous_size > TURN_BYTES - 4096
            ):
                updated = {**previous, "truncated": True}
                updated_size = wire_size(updated)
            self._detail_bytes += updated_size - previous_size
            row["evidence"] = updated
            self._queue(row)

    def _queue(self, row: Row) -> None:
        wake = not self._pending
        self._pending[row["id"]] = row.copy()
        if wake:
            self._loop.call_soon_threadsafe(self.ready.set)

    def take(self) -> list[Row]:
        with self._lock:
            rows = list(self._pending.values())
            self._pending.clear()
            self.ready.clear()
            return rows

    def start(
        self, kind: Kind, *, parent_id: str | None = None, **fields: Unpack[Fields]
    ) -> str | None:
        with self._lock:
            if self._closed:
                return None
            if (
                fields.get("reused")
                or (kind == "skill_context" and fields.get("tool") is not None)
                or kind
                in {
                    "project_search",
                    "project_catalog",
                    "project_excerpt",
                    "predict",
                    "model",
                    "output_parse",
                    "skill_tool",
                }
            ):
                if self._diagnostic_count == _DIAGNOSTIC_LIMIT:
                    self._omitted += 1
                    self._queue(
                        Row(
                            id="omitted",
                            kind="omitted",
                            status="completed",
                            parent_id=None,
                            elapsed_ms=None,
                            omitted=self._omitted,
                        )
                    )
                    return None
                self._diagnostic_count += 1
            row_id = str(len(self._rows) + 1)
            row = Row(
                id=row_id,
                kind=kind,
                status="running",
                parent_id=parent_id,
                elapsed_ms=None,
                **fields,
            )
            self._rows[row_id] = _Entry(row)
            self._queue(row)
            return row_id

    def finish(
        self, row_id: str | None, status: Status = "completed", **fields: Unpack[Fields]
    ) -> None:
        with self._lock:
            if self._closed or row_id is None:
                return
            self._finish(self._rows[row_id], status, fields)

    def _finish(self, entry: _Entry, status: Status, fields: Fields) -> None:
        row = entry.row
        if row["status"] == "running" and status != "skipped":
            row["elapsed_ms"] = round((monotonic() - entry.started) * 1000)
        row["status"] = status
        entry.row = {**row, **fields}
        self._queue(entry.row)

    @contextmanager
    def step(self, kind: Kind, **fields: Unpack[Fields]) -> Generator[tuple[str | None, Fields]]:
        row_id = self.start(kind, **fields)
        result: Fields = {}
        try:
            yield row_id, result
        except asyncio.CancelledError:
            # The turn owns the final interrupted outcome and distinguishes a timeout.
            raise
        except TimeoutError:
            self.finish(row_id, "failed", error="timeout")
            raise
        except Exception:
            self.finish(row_id, "failed", error="operation_failed")
            raise
        else:
            self.finish(row_id, **result)

    def rows(self) -> list[Row]:
        with self._lock:
            rows = [entry.row.copy() for entry in self._rows.values()]
            if self._omitted:
                rows.append(
                    Row(
                        id="omitted",
                        kind="omitted",
                        status="completed",
                        parent_id=None,
                        elapsed_ms=None,
                        omitted=self._omitted,
                    )
                )
            return rows

    def close(self, *, timed_out: bool) -> list[Row]:
        with self._lock:
            self._closed = True
            for entry in self._rows.values():
                if entry.row["status"] == "running":
                    self._finish(entry, "interrupted", {"error": "timeout"} if timed_out else {})
        return self.rows()

    @contextmanager
    def models(
        self, role: Role, *, parent_id: str | None = None, submodel: dspy.BaseLM | None = None
    ) -> Generator[None]:
        token = self._role.set(role)
        callback = _ModelActivity(self, role, parent_id, submodel)
        try:
            # MLflow reads the same call-local tracker when it is enabled.
            with dspy.context(callbacks=[callback, *dspy.settings.callbacks]):
                yield
        finally:
            self._role.reset(token)

    @contextmanager
    def worker_startup(self) -> Generator[None]:
        with (
            self.step("worker") if self._role.get() == "primary" else nullcontext((None, {})) as (
                row_id,
                _,
            )
        ):
            yield
            self.evidence(row_id, outputs={"Process": "Python", "State": "Started"})

    @contextmanager
    def without_models(self) -> Generator[None]:
        token = self._role.set(None)
        try:
            callbacks = [c for c in dspy.settings.callbacks if not isinstance(c, _ModelActivity)]
            with dspy.context(callbacks=callbacks):
                yield
        finally:
            self._role.reset(token)


@dataclass
class _Predict:
    row_id: str | None
    errors: list[str] = field(default_factory=list)
    events: list[str] = field(default_factory=list)


class _ModelActivity(BaseCallback):
    def __init__(
        self, activity: RunActivity, role: Role, parent_id: str | None, submodel: dspy.BaseLM | None
    ):
        self._activity = activity
        self._role = role
        self._parent_id = parent_id
        self._submodel = submodel
        self._predict: ContextVar[_Predict | None] = ContextVar("activity_predict", default=None)
        self._predicts: dict[str, tuple[_Predict, Token]] = {}
        self._calls: dict[str, tuple[str | None, ModelCallUsage, Token]] = {}
        self._parses: dict[str, tuple[str, bool, object]] = {}
        self._formats: dict[str, str] = {}

    def _parent(self) -> str | None:
        predict = self._predict.get()
        return predict.row_id if predict is not None and predict.row_id else self._parent_id

    def on_module_start(self, call_id, instance, inputs):
        if isinstance(instance, dspy.Predict):
            predict = _Predict(
                self._activity.start("predict", parent_id=self._parent(), role=self._role)
            )
            self._predicts[call_id] = predict, self._predict.set(predict)
            self._activity.bind_prediction(call_id, predict.row_id)
            values = inputs.get("kwargs", inputs)
            self._activity.evidence(
                predict.row_id,
                signature=signature_details(values.get("signature") or instance.signature),
                inputs=predict_inputs(values, self._activity.prompt),
                workspace=self._activity.workspace_inputs,
            )

    def on_module_end(self, call_id, outputs, exception=None):
        if (state := self._predicts.pop(call_id, None)) is None:
            return
        predict, token = state
        self._predict.reset(token)
        if projected := predict_outputs(outputs):
            self._activity.evidence(predict.row_id, outputs=projected)
        self._end(predict.row_id, exception)
        if exception is None:
            for row_id in predict.errors:
                self._activity.finish(row_id, "recovered")

    def on_lm_start(self, call_id, instance, inputs):
        self._activity.protect_secrets(*model_option_secrets(instance, inputs.get("options")))
        role = "submodel" if instance is self._submodel else self._role
        model = _display_name(instance.model) if isinstance(instance.model, str) else ""
        row_id = self._activity.start("model", parent_id=self._parent(), role=role, model=model)
        if row_id is not None:
            usage = ModelCallUsage(instance, inputs.get("cache"))
            self._calls[call_id] = row_id, usage, model_call_usage.set((call_id, usage))
            usage.context.__enter__()
            self._activity.evidence(
                row_id, inputs=request_values(inputs.get("prompt"), self._activity.prompt)
            )

    def on_lm_end(self, call_id, outputs, exception=None):
        if (call := self._calls.pop(call_id, None)) is None:
            return
        row_id, usage, token = call
        try:
            tokens, cached = usage.result(outputs, exception)
            if projected := response_values(outputs):
                self._activity.evidence(row_id, outputs=projected)
            fields: Fields = {"cached": cached}
            if not cached:
                if "input_tokens" in tokens:
                    fields["input_tokens"] = tokens["input_tokens"]
                if "output_tokens" in tokens:
                    fields["output_tokens"] = tokens["output_tokens"]
            self._end(row_id, exception, **fields)
        finally:
            usage.context.__exit__(None, None, None)
            model_call_usage.reset(token)

    def on_adapter_parse_start(self, call_id, instance, inputs):
        self._parses[call_id] = (
            type(instance).__name__,
            isinstance(instance, XMLAdapter),
            inputs.get("completion"),
        )

    def _adapter_event(self, adapter: str, phase: str, exception: BaseException | None) -> None:
        predict = self._predict.get()
        if predict is not None and len(predict.events) < 20:
            event = f"{adapter}.{phase} {'failed' if exception else 'completed'}"
            predict.events.append(event)
            self._activity.evidence(predict.row_id, events=list(predict.events))

    def on_adapter_format_start(self, call_id, instance, inputs):
        self._formats[call_id] = type(instance).__name__

    def on_adapter_format_end(self, call_id, outputs, exception=None):
        self._adapter_event(self._formats.pop(call_id, "Adapter"), "format", exception)

    def on_adapter_parse_end(self, call_id, outputs, exception=None):
        adapter, xml, completion = self._parses.pop(call_id, ("Adapter", False, None))
        predict = self._predict.get()
        self._adapter_event(adapter, "parse", exception)
        if (
            predict is not None
            and exception is None
            and isinstance(note := declared_fields(completion).get("plan"), str)
        ):
            self._activity.evidence(
                predict.row_id, note={"source": "Declared action note", "text": note}
            )
        if isinstance(exception, Exception):
            row_id = self._activity.start("output_parse", parent_id=self._parent())
            self._activity.evidence(
                row_id, events=[f"{adapter}.parse · {type(exception).__name__}"]
            )
            self._activity.finish(
                row_id, "failed", error="xml_output" if xml else "structured_output"
            )
            if row_id is not None and predict is not None:
                predict.errors.append(row_id)

    def _end(
        self, row_id: str | None, exception: BaseException | None, **fields: Unpack[Fields]
    ) -> None:
        if isinstance(exception, asyncio.CancelledError):
            return
        if exception is not None:
            fields["error"] = "operation_failed"
        self._activity.finish(row_id, "completed" if exception is None else "failed", **fields)
