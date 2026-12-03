"""Bounded, turn-local activity metadata for the chat timeline."""

import asyncio
import re
from collections.abc import Generator
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from threading import Lock
from time import monotonic
from typing import Literal, TypedDict, Unpack

import dspy
from dspy.adapters.xml_adapter import XMLAdapter
from dspy.utils.callback import BaseCallback

from .activity_evidence import (
    ROW_BYTES,
    TURN_BYTES,
    declared_fields,
    predict_inputs,
    predict_outputs,
    redact_evidence,
    request_values,
    response_values,
    signature_details,
    wire_size,
)
from .model_usage import ModelCallUsage, model_call_usage
from .tracing import model_option_secrets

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
    reused: bool
    pinned: bool
    pinned_skills: list[str]
    routing_unavailable: bool
    skills: list[str]
    tool: str
    memories: int
    procedures: int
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
            if kind in {"predict", "model", "output_parse", "skill_tool"}:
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
