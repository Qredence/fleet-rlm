"""Bounded, turn-local activity metadata for the chat timeline."""

import asyncio
import re
from collections.abc import Generator, Iterator
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from threading import Lock
from time import monotonic
from typing import Literal, TypedDict, Unpack

import dspy
from dspy.utils import BaseCallback

from .llm import is_timeout_error
from .tracing import ModelCallUsage, model_call_usage, payload


def public_transcript(messages: list[dict], *, is_admin: bool) -> list[dict]:
    return [
        {**message, "parts": list(_public_parts(message.get("parts", []), is_admin=is_admin))}
        for message in messages
    ]


def _without_global_origins(evidence: dict) -> dict:
    """Older turns saved the source thread of global memories, which can be in another project."""
    outputs = evidence.get("outputs")
    if not isinstance(outputs, dict):
        return evidence
    sources = outputs.get("Supplied sources")
    if not isinstance(sources, list):
        return evidence
    kept = [
        {k: v for k, v in item.items() if k != "origin_session_id"}
        if isinstance(item, dict) and item.get("scope") == "global"
        else item
        for item in sources
    ]
    return {**evidence, "outputs": {**outputs, "Supplied sources": kept}}


def _public_parts(parts: list[dict], *, is_admin: bool) -> Iterator[dict]:
    """Leave out what older turns saved: thinking text, and copies of what other parts show.

    Trace links are for current administrators, whoever ran the turn.
    """
    for part in parts:
        kind = part["data"].get("kind") if part.get("type") == "data-run-activity" else None
        if part.get("type") == "reasoning" or kind == "skill_tool":
            continue
        if kind in ("predict", "model"):
            part = {**part, "data": {k: v for k, v in part["data"].items() if k != "evidence"}}
        elif kind == "memory" and isinstance(evidence := part["data"].get("evidence"), dict):
            part = {**part, "data": {**part["data"], "evidence": _without_global_origins(evidence)}}
        elif part.get("type") == "data-turn-details" and not is_admin:
            part = {**part, "data": {**part["data"], "trace_url": None}}
        elif part.get("type") == "tool-subagent" and isinstance(output := part.get("output"), dict):
            part = {**part, "output": public_transcript([output], is_admin=is_admin)[0]}
        yield part


_DIAGNOSTIC_LIMIT = 100
_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,95}\Z")
_SECRET = re.compile(r"(?:^|/)(?:sk[-_]|eyJ[a-zA-Z0-9_-]{8})", re.IGNORECASE)

Kind = Literal[
    "sandbox",
    "worker",
    "skill_route",
    "skill_context",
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
    def __init__(self, *, secrets: tuple[str, ...] = ()) -> None:
        self._loop = asyncio.get_running_loop()
        self.ready = asyncio.Event()
        self._lock = Lock()
        self._rows: dict[str, _Entry] = {}
        self._pending: dict[str, Row] = {}
        self._closed = False
        self._secrets = secrets
        self._diagnostic_count = 0
        self._omitted = 0
        self._role: ContextVar[Role | None] = ContextVar("activity_model_role", default=None)

    def protect(self, *secrets: str) -> None:
        """Also remove these from what later rows show."""
        self._secrets = (*self._secrets, *secrets)

    def evidence(self, row_id: str | None, **sections: object) -> None:
        if row_id is None:
            return
        safe = payload(sections, self._secrets)
        with self._lock:
            if self._closed:
                return
            row = self._rows[row_id].row
            row["evidence"] = {**row.get("evidence", {}), **safe}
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
        except Exception as error:
            self.finish(
                row_id,
                "failed",
                error="timeout" if is_timeout_error(error) else "operation_failed",
            )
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
        with self.step("worker") if self._role.get() == "primary" else nullcontext():
            yield


@dataclass
class _Predict:
    row_id: str | None
    errors: list[str] = field(default_factory=list)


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
        self._calls: dict[
            str,
            tuple[
                str | None, ModelCallUsage, bool, Token[tuple[str, ModelCallUsage] | None] | None
            ],
        ] = {}
        self._parses: dict[str, bool] = {}

    def _parent(self) -> str | None:
        predict = self._predict.get()
        return predict.row_id if predict is not None and predict.row_id else self._parent_id

    def on_module_start(self, call_id, instance, inputs):
        if isinstance(instance, dspy.Predict):
            predict = _Predict(
                self._activity.start("predict", parent_id=self._parent(), role=self._role)
            )
            self._predicts[call_id] = predict, self._predict.set(predict)

    def on_module_end(self, call_id, outputs, exception=None):
        if (state := self._predicts.pop(call_id, None)) is None:
            return
        predict, token = state
        self._predict.reset(token)
        self._end(predict.row_id, exception)
        if exception is None:
            for row_id in predict.errors:
                self._activity.finish(row_id, "recovered")

    def on_lm_start(self, call_id, instance, inputs):
        if (
            self._submodel is not None
            and instance is self._submodel
            and self._predict.get() is None
        ):
            return
        role = "submodel" if instance is self._submodel else self._role
        model = _display_name(instance.model) if isinstance(instance.model, str) else ""
        row_id = self._activity.start("model", parent_id=self._parent(), role=role, model=model)
        if row_id is not None:
            existing = model_call_usage.get()
            if existing is not None and existing[0] == call_id:
                self._calls[call_id] = row_id, existing[1], False, None
            else:
                usage = ModelCallUsage(instance, inputs.get("cache"))
                self._calls[call_id] = row_id, usage, False, None
                usage.__enter__()
                token = model_call_usage.set((call_id, usage))
                self._calls[call_id] = row_id, usage, True, token

    def on_lm_end(self, call_id, outputs, exception=None):
        if (call := self._calls.pop(call_id, None)) is None:
            return
        row_id, usage, owns_usage, token = call
        try:
            tokens, cached = usage.result(outputs, exception)
            fields: Fields = {"cached": cached}
            if not cached:
                if "input_tokens" in tokens:
                    fields["input_tokens"] = tokens["input_tokens"]
                if "output_tokens" in tokens:
                    fields["output_tokens"] = tokens["output_tokens"]
            self._end(row_id, exception, **fields)
        finally:
            if owns_usage:
                try:
                    usage.__exit__(None, None, None)
                finally:
                    if token is not None:
                        model_call_usage.reset(token)

    def on_adapter_parse_start(self, call_id, instance, inputs):
        self._parses[call_id] = isinstance(instance, dspy.XMLAdapter)

    def on_adapter_parse_end(self, call_id, outputs, exception=None):
        xml = self._parses.pop(call_id, False)
        if not isinstance(exception, Exception):
            return
        row_id = self._activity.start("output_parse", parent_id=self._parent())
        self._activity.finish(row_id, "failed", error="xml_output" if xml else "structured_output")
        predict = self._predict.get()
        if row_id is not None and predict is not None:
            predict.errors.append(row_id)

    def _end(
        self, row_id: str | None, exception: BaseException | None, **fields: Unpack[Fields]
    ) -> None:
        if isinstance(exception, asyncio.CancelledError):
            return
        if exception is not None:
            fields["error"] = "timeout" if is_timeout_error(exception) else "operation_failed"
        self._activity.finish(row_id, "completed" if exception is None else "failed", **fields)
