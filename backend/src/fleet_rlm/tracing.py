"""Fleet's capture policy for MLflow runtime traces."""

import asyncio
import json
import logging
import re
from collections.abc import AsyncGenerator, Callable, Generator, Mapping, Sequence
from concurrent.futures import Future
from contextlib import ExitStack, asynccontextmanager, contextmanager, suppress
from contextvars import ContextVar, Token
from dataclasses import dataclass, fields, is_dataclass
from threading import Lock, Thread
from typing import Any, Literal, Protocol, cast
from urllib.parse import quote, urlsplit, urlunsplit

import dspy
import mlflow
from dspy.experimental import Document
from dspy.utils import register_callback, unregister_callback
from mlflow.dspy.callback import MlflowCallback
from mlflow.entities import LiveSpan, SpanType
from mlflow.entities.trace_location import MlflowExperimentLocation
from mlflow.environment_variables import (
    MLFLOW_ENABLE_ASYNC_TRACE_LOGGING,
    MLFLOW_HTTP_REQUEST_MAX_RETRIES,
    MLFLOW_HTTP_REQUEST_TIMEOUT,
)
from mlflow.tracing.constant import SpanAttributeKey
from mlflow.tracing.provider import detach_span_from_context
from pydantic import BaseModel

from fleet_rlm.config import Settings, scrub_secrets


def _usage_item(source: Any, name: str) -> Any:
    if source is None:
        return None
    if isinstance(source, Mapping):
        return source.get(name)
    return getattr(source, name, None)


def _usage_value(sources: tuple[tuple[Any, str], ...]) -> int | None:
    for source, key in sources:
        value = _usage_item(source, key)
        if type(value) is int and value >= 0:
            return value
    return None


def _reported_usage(response: Any) -> dict[str, int]:
    usage = _usage_item(response, "usage")
    prompt_details = _usage_item(usage, "prompt_tokens_details")
    completion_details = _usage_item(usage, "completion_tokens_details")
    fields = {
        "input_tokens": ((usage, "input_tokens"), (usage, "prompt_tokens")),
        "output_tokens": ((usage, "output_tokens"), (usage, "completion_tokens")),
        "total_tokens": ((usage, "total_tokens"),),
        "cache_read_input_tokens": (
            (usage, "cache_read_input_tokens"),
            (usage, "cache_read_tokens"),
            (prompt_details, "cached_tokens"),
        ),
        "cache_creation_input_tokens": (
            (usage, "cache_creation_input_tokens"),
            (usage, "cache_write_tokens"),
            (prompt_details, "cache_creation_tokens"),
        ),
        "reasoning_tokens": (
            (usage, "reasoning_tokens"),
            (completion_details, "reasoning_tokens"),
        ),
    }
    totals = {
        name: value
        for name, sources in fields.items()
        if (value := _usage_value(sources)) is not None
    }
    if "total_tokens" not in totals and {"input_tokens", "output_tokens"} <= totals.keys():
        totals["total_tokens"] = totals["input_tokens"] + totals["output_tokens"]
    return totals


class ModelCallUsage:
    def __init__(self, instance: dspy.BaseLM, cache: bool | None):
        self.model = instance.model
        self._scope = dspy.track_usage()
        self.tracker: Any = None
        self.provider_called = False
        self.uses_dspy_cache = type(instance) is dspy.LM and (
            instance.cache if cache is None else cache
        )
        self._token: Token[tuple[str, ModelCallUsage] | None] | None = None

    @staticmethod
    def shared(call_id: str) -> ModelCallUsage | None:
        """Return the usage another callback already opened for this call."""
        current = model_call_usage.get()
        return current[1] if current is not None and current[0] == call_id else None

    def open(self, call_id: str) -> None:
        """Track usage and share it with later callbacks. Whoever opens it closes it."""
        tracker = self._scope.__enter__()
        self.tracker = tracker
        add_usage = tracker.add_usage

        def record_usage(lm: str, usage_entry: dict[str, Any]) -> None:
            self.provider_called = True
            add_usage(lm, usage_entry)

        tracker.add_usage = record_usage
        self._token = model_call_usage.set((call_id, self))

    def close(self) -> None:
        if self.tracker is None:
            return
        try:
            self._scope.__exit__(None, None, None)
        finally:
            self.tracker = None
            if self._token is not None:
                model_call_usage.reset(self._token)

    def result(self, outputs: Any, exception: BaseException | None) -> tuple[dict[str, int], bool]:
        response = outputs if outputs is not None else getattr(exception, "partial", None)
        recorded = self.tracker.get_total_tokens().get(self.model) if self.tracker else None
        usage = _reported_usage({"usage": recorded}) if recorded else _reported_usage(response)
        cached = getattr(response, "cache_hit", False) is True or (
            self.tracker is not None
            and self.uses_dspy_cache
            and exception is None
            and not self.provider_called
        )
        return usage, cached


model_call_usage: ContextVar[tuple[str, ModelCallUsage] | None] = ContextVar(
    "model_call_usage", default=None
)


_PAYLOAD_BYTES = 16 * 1024
_PREVIEW_BYTES = 768
_MAX_DEPTH = 20
_OMITTED = "[omitted]"
_SAFE_PROVIDER_CODES = {
    "content_filter",
    "content_policy_violation",
    "context_length_exceeded",
    "invalid_prompt",
    "invalid_request_error",
    "model_not_found",
    "rate_limit_exceeded",
    "server_error",
    "unsupported_parameter",
    "unsupported_value",
}
_SENSITIVE_KEY = re.compile(
    r"(?:api.?key|.*(?:access|refresh|auth|session|identity|id|bearer).?token|token|"
    r".*password|.*secret|.*credential.*|authorization|proxy.authorization|"
    r"cookie|set.cookie|headers|auth|api.base|base.url|private.key)",
    re.IGNORECASE,
)
_SIGNED_QUERY = re.compile(
    r"(https?://[^?\s\"'<>#]+)\?[^\s\"'<>#]*"
    r"(?:[?&]|(?<=\?))(?:x-amz-[\w-]+|x-goog-[\w-]+|sig|signature)="
    r"[^\s\"'<>#]*",
    re.IGNORECASE,
)
_DATA_URI = re.compile(r"data:[^,\s]{0,128},[^\s\"'<>]+", re.IGNORECASE)
_DATA_URI_NL = r"(?:\r?\n|(?:\\r)?\\n)"
_DATA_URI_LINE_END = rf"""(?=$|[\r\n'"\]}})>]|{_DATA_URI_NL})"""
_DATA_URI_INLINE_END = rf"""(?=$|[\s,.;:!?'"\]}})>]|{_DATA_URI_NL})"""
_DATA_URI_NON_DIVIDER = rf"(?![-_]++{_DATA_URI_INLINE_END})"
_DATA_URI_PADDED_LINE = r"(?:[a-z0-9+/_-]{4}){0,18}+(?:[a-z0-9+/_-]{2}==|[a-z0-9+/_-]{3}=)"
_DATA_URI_WRAP_LINE = (
    rf"{_DATA_URI_NL}{_DATA_URI_NON_DIVIDER}[a-z0-9+/_-]{{60,76}}+{_DATA_URI_LINE_END}"
)
_DATA_URI_FINAL_LINE = (
    rf"{_DATA_URI_NL}(?:"
    rf"{_DATA_URI_PADDED_LINE}{_DATA_URI_INLINE_END}"
    rf"|{_DATA_URI_NON_DIVIDER}[a-z0-9+/_-]{{60,76}}+{_DATA_URI_INLINE_END}"
    rf"|{_DATA_URI_NON_DIVIDER}(?!data:)"
    rf"(?:[a-z0-9+/_-]{{4}}){{1,14}}+{_DATA_URI_INLINE_END}"
    r")"
)
_DATA_URI_SHORT_WRAP = (
    rf"(?:{_DATA_URI_NL}{_DATA_URI_NON_DIVIDER}[a-z0-9+/_-]{{16,76}}+{_DATA_URI_LINE_END})*+"
    rf"{_DATA_URI_NL}{_DATA_URI_PADDED_LINE}{_DATA_URI_INLINE_END}"
)
_DATA_URI_RE = re.compile(
    r"data:([a-z0-9.+_-]+/[a-z0-9.+_-]+)?"
    r'(?:; ?(?:[^;,":\s]|"(?:\\.|[^"\\\r\n])*+")*+)*'
    r"; ?base64,"
    r"(?:"
    rf"[a-z0-9+/_-]{{60,76}}+(?={_DATA_URI_NL})"
    rf"(?:(?:{_DATA_URI_WRAP_LINE})++(?:{_DATA_URI_FINAL_LINE})?+"
    # Only infer wrapping from a second line when it doesn't start a sentence like "Describe this".
    rf"|(?!{_DATA_URI_NL}(?-i:[A-Z][a-z]{{3,11}})(?:[ \t]+[a-z]|[.!?,;:])){_DATA_URI_FINAL_LINE})"
    rf"|(?:{_DATA_URI_WRAP_LINE})++(?:{_DATA_URI_FINAL_LINE})?+"
    rf"|{_DATA_URI_SHORT_WRAP}"
    rf"|[a-z0-9+/_-]{{1,76}}+(?={_DATA_URI_NL}){_DATA_URI_SHORT_WRAP}"
    r"|[a-z0-9+/=_-]++"
    r")",
    re.IGNORECASE,
)


def redact_data_uris(text: str, *, replacement: str | None = None) -> str:
    """Replace base64 data URIs (single-line or wrapped) without swallowing following prose."""
    if replacement is not None:
        return _DATA_URI_RE.sub(replacement, text)
    return _DATA_URI_RE.sub(lambda match: f"[data:{match.group(1) or 'text/plain'}]", text)


_BINARY_KEYS = {
    "audio",
    "b64_json",
    "base64",
    "bytes",
    "file_data",
    "image_url",
    "inline_data",
    "input_audio",
    "media",
    "raw_payload",
}
_BINARY_TYPES = {
    "audio",
    "document",
    "file",
    "image",
    "image_url",
    "input_audio",
    "input_file",
    "input_image",
    "image_generation_call",
    "video",
}
_SAFE_ATTRIBUTES = {
    "model",
    "model_type",
    "cache",
    "temperature",
    "max_tokens",
    "name",
    SpanAttributeKey.MODEL,
    SpanAttributeKey.MODEL_PROVIDER,
    SpanAttributeKey.MESSAGE_FORMAT,
}
_CONTEXT: ContextVar[tuple[bool, tuple[str, ...]] | None] = ContextVar(
    "fleet_trace_capture", default=None
)
_WORKER_CAPTURE: tuple[bool, tuple[str, ...]] | None = None
_WORKER_TRACING_DISABLED = False


def _capture_state() -> tuple[bool, tuple[str, ...]]:
    if (current := _CONTEXT.get()) is not None:
        return current
    if _WORKER_CAPTURE is not None:
        return _WORKER_CAPTURE
    return (True, ())


def _tracing_enabled() -> bool:
    return _ENABLED.get() and not _WORKER_TRACING_DISABLED


_DSPY_MEDIA_TYPES = (dspy.Image, dspy.Audio, dspy.File, Document)
_LM15_MEDIA_PARTS = (
    dspy.lm15.ImagePart,
    dspy.lm15.AudioPart,
    dspy.lm15.DocumentPart,
    dspy.lm15.VideoPart,
    dspy.lm15.BinaryPart,
)
_CALLBACK_LOCK = Lock()
_REGISTERED_CALLBACK: FleetMlflowCallback | None = None
_CALLBACK_REFS = 0


@contextmanager
def _registered_callback() -> Generator[None]:
    """Hold a reference to the process-wide FleetMlflowCallback without dspy.configure."""
    global _REGISTERED_CALLBACK, _CALLBACK_REFS
    registered = False
    with telemetry_operation("create DSPy callback"), _CALLBACK_LOCK:
        if _REGISTERED_CALLBACK is None:
            callback = FleetMlflowCallback(process_wide=True)
            register_callback(callback)
            _REGISTERED_CALLBACK = callback
        _CALLBACK_REFS += 1
        registered = True
    try:
        yield
    finally:
        if registered:
            with telemetry_operation("unregister DSPy callback"), _CALLBACK_LOCK:
                _CALLBACK_REFS -= 1
                if _CALLBACK_REFS == 0 and _REGISTERED_CALLBACK is not None:
                    unregister_callback(_REGISTERED_CALLBACK)
                    _REGISTERED_CALLBACK = None


def _non_mlflow_callbacks() -> list[Any]:
    return [c for c in dspy.settings.callbacks if not isinstance(c, MlflowCallback)]


def drop_stock_callback() -> None:
    """Remove the unredacted callback that `mlflow.dspy.autolog` adds to DSPy's global settings."""
    with telemetry_operation("remove stock DSPy callback"):
        dspy.configure(callbacks=_non_mlflow_callbacks())


@contextmanager
def _worker_capture(
    callbacks: list[Any], bounded: bool, capture_secrets: tuple[str, ...]
) -> Generator[None]:
    global _WORKER_CAPTURE
    worker_callback: FleetMlflowCallback | None = None
    with telemetry_operation("create DSPy callback"):
        worker_callback = FleetMlflowCallback(
            bounded=bounded,
            secrets=capture_secrets,
        )
    scoped = [*callbacks, worker_callback] if worker_callback is not None else callbacks
    with _CALLBACK_LOCK:
        previous = _WORKER_CAPTURE
        _WORKER_CAPTURE = (bounded, capture_secrets)
    configured = False
    try:
        with telemetry_operation("configure DSPy callbacks"):
            dspy.configure(callbacks=scoped)
            configured = True
        with dspy.context(callbacks=scoped):
            yield
    finally:
        if configured:
            with telemetry_operation("restore DSPy callbacks"):
                dspy.configure(callbacks=callbacks)
        with _CALLBACK_LOCK:
            _WORKER_CAPTURE = previous


@contextmanager
def _server_capture(callbacks: list[Any]) -> Generator[None]:
    with _registered_callback(), dspy.context(callbacks=callbacks):
        yield


@contextmanager
def capture(
    settings: Settings, secrets: Sequence[str] = (), *, worker: bool = False
) -> Generator[None]:
    """Scope capture to one Fleet trace and propagate it to child workers."""
    bounded = not settings.mlflow_full_trace_capture
    capture_secrets = (*settings.secrets(), *secrets)
    token = _CONTEXT.set((bounded, capture_secrets))
    callbacks = _non_mlflow_callbacks()
    scope = (
        _worker_capture(callbacks, bounded, capture_secrets)
        if worker
        else _server_capture(callbacks)
    )
    try:
        with scope:
            yield
    finally:
        _CONTEXT.reset(token)


def bounded_capture() -> bool:
    return _capture_state()[0]


def _media_placeholder(value: Any) -> dict[str, str] | None:
    if isinstance(value, _DSPY_MEDIA_TYPES):
        return {"type": type(value).__name__.lower(), "content": _OMITTED}
    if isinstance(value, _LM15_MEDIA_PARTS):
        return {"type": type(value).__name__.removesuffix("Part").lower(), "content": _OMITTED}
    return None


def _model_fields(value: BaseModel) -> dict[str, Any]:
    items = {
        name: getattr(value, name) for name in type(value).model_fields if hasattr(value, name)
    }
    if value.model_extra:
        items.update(value.model_extra)
    return items


def _omit_custom_types(value: str) -> str:
    end_marker = "<<CUSTOM-TYPE-END-IDENTIFIER>>"
    parts = []
    cursor = 0
    while (start := value.find("<<CUSTOM-TYPE-START-IDENTIFIER>>", cursor)) != -1:
        end = value.find(end_marker, start)
        if end == -1:
            break
        parts.extend((value[cursor:start], _OMITTED))
        cursor = end + len(end_marker)
    return "".join([*parts, value[cursor:]])


def _plain(value: Any, depth: int = 0) -> Any:
    if depth >= _MAX_DEPTH:
        return _OMITTED
    if isinstance(value, str):
        cleaned = _omit_custom_types(value)
        cleaned = _DATA_URI.sub(_OMITTED, redact_data_uris(cleaned, replacement=_OMITTED))
        return _SIGNED_QUERY.sub(r"\1?[REDACTED]", cleaned)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if (media := _media_placeholder(value)) is not None:
        return media
    if isinstance(value, BaseModel):
        return _plain(_model_fields(value), depth)
    if is_dataclass(value) and not isinstance(value, type):
        return _plain({field.name: getattr(value, field.name) for field in fields(value)}, depth)
    if isinstance(value, Mapping):
        if isinstance(kind := value.get("type"), str) and kind.casefold() in _BINARY_TYPES:
            return {"type": kind, "content": _OMITTED}
        return {
            key: _plain(item, depth + 1)
            for key, item in value.items()
            if isinstance(key, str)
            and not _SENSITIVE_KEY.fullmatch(key)
            and key.casefold() not in _BINARY_KEYS
            and not key.lower().startswith(("x-amz-", "x-goog-"))
        }
    if isinstance(value, (tuple, list)):
        return [_plain(item, depth + 1) for item in value]
    return _OMITTED


def _clip(value: str, limit: int) -> str:
    data = value.encode("utf-8", errors="replace")
    if len(data) <= limit:
        return data.decode()
    return data[: limit - 3].decode("utf-8", errors="ignore") + "…"


def preview(text: str) -> str:
    return _clip(scrub_secrets(_plain(text), _capture_state()[1]), _PREVIEW_BYTES)


def payload(value: Any, extra_secrets: Sequence[str] = (), *, bounded: bool = True) -> Any:
    """Keep redacted, JSON-compatible content, clipping to the byte limit when bounded."""
    try:
        cleaned = scrub_secrets(_plain(value), (*_capture_state()[1], *extra_secrets))
        encoded = json.dumps(cleaned, ensure_ascii=False, allow_nan=False)
        if not bounded or len(encoded.encode("utf-8", errors="replace")) <= _PAYLOAD_BYTES:
            return cleaned
        # The serialized excerpt is escaped again when it becomes a JSON string.
        excerpt = _clip(encoded, _PAYLOAD_BYTES - 100)
        while len(json.dumps(excerpt, ensure_ascii=False).encode()) > _PAYLOAD_BYTES - 64:
            excerpt = _clip(excerpt, len(excerpt.encode()) * 3 // 4)
        return {"excerpt": excerpt, "truncated": True}
    except Exception:
        # A malformed observability payload must never affect execution or export raw data.
        return {"content": _OMITTED}


_ENABLED = ContextVar("fleet_tracing_enabled", default=True)


@contextmanager
def trace_context(
    *, enabled: bool | None = None, tags: dict[str, str] | None = None
) -> Generator[None]:
    stack = ExitStack()
    with telemetry_operation("enter trace context"):
        stack.enter_context(mlflow.tracing.context(enabled=enabled, tags=tags))
    try:
        yield
    finally:
        with telemetry_operation("exit trace context"):
            stack.close()


@contextmanager
def without_tracing(*, process_wide: bool = False) -> Generator[None]:
    global _WORKER_TRACING_DISABLED
    token = _ENABLED.set(False)
    previous_disabled = _WORKER_TRACING_DISABLED
    previous_callbacks = list(dspy.settings.callbacks)
    callbacks = _non_mlflow_callbacks()
    configured = False
    if process_wide:
        with _CALLBACK_LOCK:
            _WORKER_TRACING_DISABLED = True
        if any(isinstance(c, MlflowCallback) for c in previous_callbacks):
            with telemetry_operation("disable DSPy callbacks"):
                dspy.configure(callbacks=callbacks)
                configured = True
    try:
        with trace_context(enabled=False), dspy.context(callbacks=callbacks):
            yield
    finally:
        if configured:
            with telemetry_operation("restore DSPy callbacks"):
                dspy.configure(callbacks=previous_callbacks)
        if process_wide:
            with _CALLBACK_LOCK:
                _WORKER_TRACING_DISABLED = previous_disabled
        _ENABLED.reset(token)


@contextmanager
def telemetry_operation(name: str) -> Generator[None]:
    """Guard a single SDK operation. Application work belongs outside this scope."""
    try:
        yield
    except Exception as error:
        logging.getLogger(__name__).warning("MLflow %s failed (%s)", name, type(error).__name__)


def record[**P](operation: Callable[P, Any], *args: P.args, **kwargs: P.kwargs) -> None:
    with telemetry_operation(getattr(operation, "__name__", "record")):
        operation(*args, **kwargs)


def active_span() -> LiveSpan | None:
    if _tracing_enabled():
        with telemetry_operation("get active span"):
            return mlflow.get_current_active_span()
    return None


def record_trace_failure(outcome: str, error: BaseException, *, stage: str) -> None:
    """Mark the active trace as failed without recording the error's message."""
    if active := active_span():
        record(active.set_status, "ERROR")
        record(active.set_attribute, "error.type", type(error).__name__)
        record(
            mlflow.update_current_trace,
            tags={"fleet.outcome": outcome, "fleet.error.stage": stage},
        )


@contextmanager
def span(
    name: str,
    *,
    root: bool = False,
    span_type: str = SpanType.CHAIN,
    attributes: dict[str, Any] | None = None,
) -> Generator[LiveSpan | None]:
    if not _tracing_enabled() or (not root and active_span() is None):
        yield None
        return
    stack = ExitStack()
    active = None
    with telemetry_operation("start span"):
        active = stack.enter_context(
            mlflow.start_span(name, span_type=span_type, attributes=attributes)
        )
    try:
        yield active if isinstance(active, LiveSpan) else None
    except BaseException as error:
        if active is not None:
            with telemetry_operation("record span error"):
                active.set_status("ERROR")
                active.set_attribute("error.type", type(error).__name__)
        raise
    finally:
        with telemetry_operation("end span"):
            stack.close()


@contextmanager
def root_trace(
    settings: Settings,
    name: str,
    *,
    enabled: bool,
    session_id: str,
    tags: dict[str, str],
    attributes: dict[str, Any] | None = None,
    request: str | None = None,
    secrets: Sequence[str] = (),
) -> Generator[LiveSpan | None]:
    """Run work in a trace of its own, or without tracing when no trace can start.

    `secrets` are a user's own keys, removed from the trace like the server's.
    """
    if enabled:
        with capture(settings, secrets), span(name, root=True, attributes=attributes) as trace:
            if trace is not None:
                record(
                    mlflow.update_current_trace,
                    tags=tags,
                    session_id=session_id,
                    request_preview=None if request is None else preview(request),
                )
                yield trace
                return
    with without_tracing():
        yield None


def _option_secrets(options: Any, depth: int = 0) -> Generator[str]:
    if depth >= _MAX_DEPTH or not isinstance(options, Mapping):
        return
    for key, value in options.items():
        if not isinstance(key, str):
            continue
        if _SENSITIVE_KEY.fullmatch(key) and isinstance(value, str) and value:
            yield value
            scheme, _, credential = value.partition(" ")
            if scheme.casefold() == "bearer" and credential:
                yield credential
        elif isinstance(value, Mapping):
            yield from _option_secrets(value, depth + 1)


def model_option_secrets(instance: dspy.BaseLM, options: Any) -> tuple[str, ...]:
    return (*_option_secrets(instance.kwargs), *_option_secrets(options))


@dataclass
class _ModelCall:
    secrets: tuple[str, ...]
    usage: ModelCallUsage
    owns_usage: bool


def _record_provider_error(span: LiveSpan, error: BaseException | None) -> None:
    if not isinstance(error, dspy.LMProviderError):
        return
    if isinstance(error.status, int) and 100 <= error.status <= 599:
        span.set_attribute("fleet.model.http_status", error.status)
    if error.provider_code in _SAFE_PROVIDER_CODES:
        span.set_attribute("fleet.model.error_code", error.provider_code)


def _lm_span_attributes(instance: Any) -> dict[str, Any]:
    attributes: dict[str, Any] = {
        **(getattr(instance, "kwargs", None) or {}),
        "model": instance.model,
        "model_type": instance.model_type,
        "cache": instance.cache,
        SpanAttributeKey.MESSAGE_FORMAT: "dspy",
        SpanAttributeKey.MODEL: instance.model,
    }
    if isinstance(instance.model, str):
        if ":" in instance.model:
            attributes[SpanAttributeKey.MODEL_PROVIDER] = instance.model.split(":", 1)[0]
        elif "/" in instance.model:
            attributes[SpanAttributeKey.MODEL_PROVIDER] = instance.model.split("/", 1)[0]
    return attributes


def _record_model_span_end(
    active: LiveSpan,
    model: _ModelCall,
    outputs: Any | None,
    exception: BaseException | None,
    *,
    bounded: bool,
) -> Any | None:
    _record_provider_error(active, exception)
    response = outputs if outputs is not None else getattr(exception, "partial", None)
    usage, cached = model.usage.result(outputs, exception)
    if cached:
        active.set_attribute("fleet.model.cache_hit", True)
    if usage and not cached:
        active.set_attribute(SpanAttributeKey.CHAT_USAGE, usage)
    active.set_attribute("fleet.model.usage_reported", bool(usage) and not cached)
    if bounded and not isinstance(response, (str, tuple, list)) and response is not None:
        return {
            key: response.get(key)
            if isinstance(response, Mapping)
            else getattr(response, key, None)
            for key in ("message", "finish_reason", "model")
        }
    return response if response is not None else outputs


class FleetMlflowCallback(MlflowCallback):
    """Reuse the MLflow 3.18+ DSPy hierarchy without autolog() and sanitize before capture."""

    def __init__(
        self,
        *,
        bounded: bool | None = None,
        secrets: tuple[str, ...] = (),
        process_wide: bool = False,
    ):
        super().__init__()
        self._bounded = bounded
        self._secrets = secrets
        self._process_wide = process_wide
        self._model_calls: dict[str, _ModelCall] = {}

    def _is_bounded(self) -> bool:
        return self._bounded if self._bounded is not None else bounded_capture()

    def _capture_secrets(self, extras: tuple[str, ...]) -> tuple[str, ...]:
        return (*self._secrets, *extras) if self._secrets else extras

    def _trace_active(self) -> bool:
        if not _tracing_enabled():
            return False
        if self._process_wide:
            if any(
                isinstance(cb, FleetMlflowCallback) and cb is not self
                for cb in dspy.settings.callbacks
            ):
                return False
            return mlflow.get_current_active_span() is not None
        return True

    def on_evaluate_start(self, call_id: str, instance: Any, inputs: dict[str, Any]):
        if not _tracing_enabled() or self._process_wide:
            return
        super().on_evaluate_start(call_id, instance, inputs)

    def on_evaluate_end(self, call_id: str, outputs: Any, exception: Exception | None = None):
        if not _tracing_enabled() or self._process_wide:
            return
        super().on_evaluate_end(call_id, outputs, exception)

    def on_module_start(self, call_id: str, instance: Any, inputs: dict[str, Any]):
        if not self._trace_active():
            return
        cleaned = (
            {k: v for k, v in inputs.items() if k != "args"}
            if "args" in inputs and not inputs["args"]
            else inputs
        )
        self._start_span(
            call_id,
            name=f"{instance.__class__.__name__}.forward",
            span_type=self._get_span_type_for_module(instance),
            inputs=self._unpack_kwargs(cleaned),
            attributes=self._get_span_attribute_for_module(instance),
        )
        self._call_id_to_module[call_id] = instance

    def on_module_end(
        self, call_id: str, outputs: Any | None, exception: BaseException | None = None
    ):
        if call_id not in self._call_id_to_module and call_id not in self._call_id_to_span:
            return
        self._call_id_to_module.pop(call_id, None)
        if isinstance(outputs, dspy.Prediction):
            outputs = outputs.toDict()
        self._end_span(call_id, outputs, exception)

    def on_lm_start(self, call_id: str, instance: Any, inputs: dict[str, Any]):
        if not self._trace_active():
            return
        extras = model_option_secrets(instance, inputs.get("options"))
        shared = ModelCallUsage.shared(call_id)
        usage = shared or ModelCallUsage(instance, inputs.get("cache"))
        self._model_calls[call_id] = _ModelCall(extras, usage, owns_usage=shared is None)
        span_type = SpanType.LLM if instance.model_type == "text" else SpanType.CHAT_MODEL
        self._start_span(
            call_id,
            name=f"{instance.__class__.__name__}.__call__",
            span_type=span_type,
            inputs=self._unpack_kwargs(inputs),
            attributes=_lm_span_attributes(instance),
        )
        if call_id in self._call_id_to_span:
            if shared is None:
                usage.open(call_id)
        else:
            self._model_calls.pop(call_id, None)

    def on_adapter_format_start(self, call_id: str, instance: Any, inputs: dict[str, Any]):
        self._start_adapter_span(call_id, instance, inputs, "format")

    def on_adapter_parse_start(self, call_id: str, instance: Any, inputs: dict[str, Any]):
        self._start_adapter_span(call_id, instance, inputs, "parse")

    def _start_adapter_span(
        self, call_id: str, instance: Any, inputs: dict[str, Any], operation: str
    ) -> None:
        if not self._trace_active():
            return
        self._start_span(
            call_id,
            name=f"{instance.__class__.__name__}.{operation}",
            span_type=SpanType.PARSER,
            inputs=self._unpack_kwargs(inputs),
            attributes={},
        )

    def on_tool_start(self, call_id: str, instance: Any, inputs: dict[str, Any]):
        if not self._trace_active() or instance.name == "finish":
            return
        unpacked = self._unpack_kwargs(inputs)
        unpacked.pop("args", None)
        self._start_span(
            call_id,
            name=f"Tool.{instance.name}",
            span_type=SpanType.TOOL,
            inputs=unpacked,
            attributes={
                "name": instance.name,
                "description": instance.desc,
                "args": instance.args,
            },
        )

    def _end_call(self, call_id: str, outputs: Any | None, exception: BaseException | None = None):
        # _end_span ignores calls that started while tracing was inactive.
        self._end_span(call_id, outputs, exception)

    on_lm_end = _end_call
    on_adapter_format_end = _end_call
    on_adapter_parse_end = _end_call
    on_tool_end = _end_call

    def _start_span(
        self,
        call_id: str,
        name: str,
        span_type: SpanType | str,
        inputs: dict[str, Any],
        attributes: dict[str, Any],
    ):
        model = self._model_calls.get(call_id)
        extras = self._capture_secrets(model.secrets if model is not None else ())
        is_bounded = self._is_bounded()
        safe_attributes = payload(
            {key: value for key, value in attributes.items() if key in _SAFE_ATTRIBUTES},
            extras,
            bounded=is_bounded,
        )
        if model and is_bounded:
            inputs = {"prompt": inputs.get("prompt")}
        elif not model and span_type == SpanType.LLM:
            # Predict wraps the model call. Keep model facets and usage on the leaf.
            span_type = SpanType.CHAIN
        detailed = (
            not is_bounded or model is not None or span_type in {SpanType.TOOL, SpanType.RETRIEVER}
        )
        return super()._start_span(
            call_id,
            name,
            cast(SpanType, span_type),
            payload(inputs, extras, bounded=is_bounded) if detailed else {},
            safe_attributes,
        )

    @staticmethod
    def _cleanup_span(model: _ModelCall | None, token: Any) -> None:
        try:
            if model is not None and model.owns_usage:
                model.usage.close()
        finally:
            if token is not None:
                detach_span_from_context(token)

    def _end_span(
        self,
        call_id: str,
        outputs: Any | None,
        exception: BaseException | None = None,
        attributes: dict[str, Any] | None = None,
    ):
        model = self._model_calls.pop(call_id, None)
        extras = self._capture_secrets(model.secrets if model is not None else ())
        state = self._call_id_to_span.pop(call_id, None)
        if state is None or state.span is None:
            self._cleanup_span(model, state.token if state is not None else None)
            return
        active = state.span
        is_bounded = self._is_bounded()
        try:
            if exception is not None:
                active.set_attribute("error.type", type(exception).__name__)
            detailed = (
                not is_bounded
                or model is not None
                or active.span_type in {SpanType.TOOL, SpanType.RETRIEVER}
            )
            if model is not None:
                outputs = _record_model_span_end(
                    active, model, outputs, exception, bounded=is_bounded
                )
            active.end(
                outputs=payload(outputs, extras, bounded=is_bounded)
                if detailed and outputs is not None
                else None,
                status="OK" if exception is None else "ERROR",
            )
        finally:
            self._cleanup_span(model, state.token)


class TrackingRuntime(Protocol):
    @property
    def settings(self) -> Settings:
        raise NotImplementedError

    mlflow_experiment_id: str | None
    mlflow_optimization_experiment_id: str | None
    tracking_pending: bool


_LOG = logging.getLogger(__name__)
_RETRY_SECONDS = 30
_SETUP_SECONDS = 6
_FLUSH_SECONDS = 3


def daemon_call[T, **P](
    thread_name: str, operation: Callable[P, T], *args: P.args, **kwargs: P.kwargs
) -> asyncio.Future[T]:
    """Run a blocking call on a daemon thread, so a stuck one cannot delay process exit."""
    result = Future[T]()

    def run() -> None:
        if result.set_running_or_notify_cancel():
            try:
                result.set_result(operation(*args, **kwargs))
            except BaseException as error:
                # The awaiting task must see cancellation and terminal worker failures.
                result.set_exception(error)

    Thread(target=run, name=thread_name, daemon=True).start()
    return asyncio.wrap_future(result)


def _experiment_id(settings: Settings, name: str) -> str:
    client = mlflow.MlflowClient(tracking_uri=settings.mlflow_tracking_uri)
    experiment = client.get_experiment_by_name(name)
    if experiment is None:
        return client.create_experiment(name)
    if experiment.lifecycle_stage != "active":
        raise ValueError("Tracking experiment is inactive")
    return experiment.experiment_id


async def _initialize(runtime: TrackingRuntime, optimizer: str) -> None:
    uri = runtime.settings.mlflow_tracking_uri
    if not uri:
        return
    await _initialize_experiment(runtime, uri, runtime.settings.mlflow_experiment, chat=True)
    await _initialize_experiment(runtime, uri, optimizer, chat=False)


async def _initialize_experiment(
    runtime: TrackingRuntime, uri: str, name: str, *, chat: bool
) -> None:
    degraded = False
    while True:
        # The lookup is scoped to its client. Only this task can publish its result.
        attempt = daemon_call("fleet-mlflow", _experiment_id, runtime.settings, name)
        try:
            async with asyncio.timeout(_SETUP_SECONDS):
                experiment = await asyncio.shield(attempt)
            if chat:
                mlflow.set_tracking_uri(uri)
                mlflow.tracing.set_destination(MlflowExperimentLocation(experiment))
                MLFLOW_HTTP_REQUEST_MAX_RETRIES.set(1)
                runtime.mlflow_experiment_id = experiment
                runtime.tracking_pending = False
                _LOG.info("MLflow tracing ready")
            else:
                runtime.mlflow_optimization_experiment_id = experiment
            return
        except Exception as error:
            if not degraded:
                _LOG.warning(
                    "MLflow unavailable for experiment %s (%s)", name, type(error).__name__
                )
                degraded = True
            # A timeout does not kill a thread. Drain it before the next attempt.
            await asyncio.gather(attempt, return_exceptions=True)
            await asyncio.sleep(_RETRY_SECONDS)
        finally:
            if not attempt.done():
                attempt.cancel()


@asynccontextmanager
async def tracking_client(runtime: TrackingRuntime, optimizer: str) -> AsyncGenerator[None]:
    MLFLOW_HTTP_REQUEST_TIMEOUT.set(2)
    MLFLOW_HTTP_REQUEST_MAX_RETRIES.set(0)
    MLFLOW_ENABLE_ASYNC_TRACE_LOGGING.set(True)
    try:
        with _registered_callback():
            setup = asyncio.create_task(_initialize(runtime, optimizer))
            try:
                yield
            finally:
                setup.cancel()
                with suppress(asyncio.CancelledError):
                    await setup
    finally:
        if not runtime.tracking_pending:
            with telemetry_operation("flush"):
                await asyncio.wait_for(
                    daemon_call("fleet-mlflow", mlflow.flush_trace_async_logging),
                    timeout=_FLUSH_SECONDS,
                )


def experiment_link(
    tracking_uri: str | None,
    experiment: str | None,
    section: Literal["runs/", "traces?traceId="],
    identifier: str | None,
) -> str | None:
    if not tracking_uri or not experiment or identifier is None:
        return None
    try:
        uri = urlsplit(tracking_uri)
        if uri.scheme not in {"http", "https"} or not uri.hostname or uri.username is not None:
            return None
    except ValueError:
        return None
    fragment = f"/experiments/{quote(experiment, safe='')}/{section}{quote(identifier, safe='')}"
    return urlunsplit((uri.scheme, uri.netloc, uri.path.rstrip("/") + "/", "", fragment))
