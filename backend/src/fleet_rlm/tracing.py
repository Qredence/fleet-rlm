"""Fleet's capture policy for MLflow runtime traces."""

import asyncio
import json
import logging
import re
from collections.abc import AsyncGenerator, Callable, Generator, Mapping, Sequence
from concurrent.futures import Future
from contextlib import ExitStack, asynccontextmanager, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, fields, is_dataclass
from threading import Thread
from typing import Any, Literal, Protocol
from urllib.parse import quote, urlsplit, urlunsplit

import dspy
import mlflow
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

from .config import Settings, scrub_secrets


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

    def __enter__(self) -> None:
        tracker = self._scope.__enter__()
        self.tracker = tracker
        add_usage = tracker.add_usage

        def record_usage(lm: str, usage_entry: dict[str, Any]) -> None:
            self.provider_called = True
            add_usage(lm, usage_entry)

        tracker.add_usage = record_usage

    def __exit__(self, *exc: Any) -> None:
        self._scope.__exit__(*exc)

    def result(self, outputs: Any, exception: BaseException | None) -> tuple[dict[str, int], bool]:
        response = outputs if outputs is not None else getattr(exception, "partial", None)
        recorded = self.tracker.get_total_tokens().get(self.model) if self.tracker else None
        usage = _reported_usage({"usage": recorded}) if recorded else _reported_usage(response)
        cached = getattr(response, "cache_hit", False) is True or (
            self.uses_dspy_cache and exception is None and not self.provider_called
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
_CONTEXT: ContextVar[tuple[bool, tuple[str, ...]]] = ContextVar(
    "fleet_trace_capture", default=(False, ())
)


@contextmanager
def capture(settings: Settings, secrets: Sequence[str] = ()) -> Generator[None]:
    """Scope capture to one Fleet trace and propagate it to child workers."""
    token = _CONTEXT.set((not settings.mlflow_full_trace_capture, (*settings.secrets(), *secrets)))
    try:
        if settings.mlflow_full_trace_capture:
            yield
        else:
            callbacks = [c for c in dspy.settings.callbacks if not isinstance(c, MlflowCallback)]
            with telemetry_operation("create DSPy callback"):
                callbacks.append(FleetMlflowCallback())
            with dspy.context(callbacks=callbacks):
                yield
    finally:
        _CONTEXT.reset(token)


def bounded_capture() -> bool:
    return _CONTEXT.get()[0]


def _plain(value: Any, depth: int = 0) -> Any:
    if depth >= _MAX_DEPTH:
        return _OMITTED
    if isinstance(value, str):
        cleaned = _DATA_URI.sub(_OMITTED, redact_data_uris(value, replacement=_OMITTED))
        return _SIGNED_QUERY.sub(r"\1?[REDACTED]", cleaned)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, BaseModel):
        return _plain(value.model_dump(), depth + 1)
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
    return _clip(scrub_secrets(_plain(text), _CONTEXT.get()[1]), _PREVIEW_BYTES)


def payload(value: Any, extra_secrets: Sequence[str] = ()) -> Any:
    """Keep redacted, JSON-compatible content within the serialized byte limit."""
    try:
        cleaned = scrub_secrets(_plain(value), (*_CONTEXT.get()[1], *extra_secrets))
        encoded = json.dumps(cleaned, ensure_ascii=False, allow_nan=False)
        if len(encoded.encode("utf-8", errors="replace")) <= _PAYLOAD_BYTES:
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
def without_tracing() -> Generator[None]:
    token = _ENABLED.set(False)
    try:
        callbacks = [c for c in dspy.settings.callbacks if not isinstance(c, MlflowCallback)]
        with trace_context(enabled=False), dspy.context(callbacks=callbacks):
            yield
    finally:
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
    if _ENABLED.get():
        with telemetry_operation("get active span"):
            return mlflow.get_current_active_span()
    return None


@contextmanager
def span(
    name: str,
    *,
    root: bool = False,
    span_type: str = SpanType.CHAIN,
    attributes: dict[str, Any] | None = None,
) -> Generator[LiveSpan | None]:
    if not _ENABLED.get() or (not root and active_span() is None):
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


class FleetMlflowCallback(MlflowCallback):
    """Reuse the MLflow 3.18 DSPy hierarchy and sanitize values before capture."""

    def __init__(self):
        super().__init__()
        self._model_calls: dict[str, _ModelCall] = {}

    def on_lm_start(self, call_id: str, instance: Any, inputs: dict[str, Any]):
        extras = model_option_secrets(instance, inputs.get("options"))
        existing = model_call_usage.get()
        owns_usage = existing is None or existing[0] != call_id
        usage = (
            existing[1]
            if existing is not None and existing[0] == call_id
            else ModelCallUsage(instance, inputs.get("cache"))
        )
        call = _ModelCall(extras, usage, owns_usage)
        self._model_calls[call_id] = call
        super().on_lm_start(call_id, instance, inputs)
        if call_id in self._call_id_to_span:
            if owns_usage:
                usage.__enter__()
        else:
            self._model_calls.pop(call_id, None)

    def _start_span(
        self,
        call_id: str,
        name: str,
        span_type: SpanType,
        inputs: dict[str, Any],
        attributes: dict[str, Any],
    ):
        model = self._model_calls.get(call_id)
        extras = model.secrets if model is not None else ()
        safe_attributes = payload(
            {key: value for key, value in attributes.items() if key in _SAFE_ATTRIBUTES}, extras
        )
        if model:
            inputs = {"prompt": inputs.get("prompt")}
        elif span_type == SpanType.LLM:
            # Predict wraps the model call. Keep model facets and usage on the leaf.
            span_type = SpanType.CHAIN
        detailed = model or span_type in {SpanType.TOOL, SpanType.RETRIEVER}
        return super()._start_span(
            call_id,
            name,
            span_type,
            payload(inputs, extras) if detailed else {},
            safe_attributes,
        )

    def _end_span(
        self,
        call_id: str,
        outputs: Any | None,
        exception: BaseException | None = None,
        attributes: dict[str, Any] | None = None,
    ):
        model = self._model_calls.pop(call_id, None)
        extras = model.secrets if model is not None else ()
        state = self._call_id_to_span.pop(call_id, None)
        if state is None or state.span is None:
            return
        active = state.span
        try:
            if exception is not None:
                active.set_attribute("error.type", type(exception).__name__)
            detailed = model or active.span_type in {SpanType.TOOL, SpanType.RETRIEVER}
            if model:
                _record_provider_error(active, exception)
                response = outputs if outputs is not None else getattr(exception, "partial", None)
                usage, cached = model.usage.result(outputs, exception)
                if cached:
                    active.set_attribute("fleet.model.cache_hit", True)
                if usage and not cached:
                    active.set_attribute(SpanAttributeKey.CHAT_USAGE, usage)
                active.set_attribute("fleet.model.usage_reported", bool(usage) and not cached)
                if not isinstance(response, (str, tuple, list)) and response is not None:
                    fields = ("message", "finish_reason", "model")
                    outputs = {
                        key: response.get(key)
                        if isinstance(response, Mapping)
                        else getattr(response, key, None)
                        for key in fields
                    }
            active.end(
                outputs=payload(outputs, extras) if detailed and outputs is not None else None,
                status="OK" if exception is None else "ERROR",
            )
        finally:
            if model is not None and model.owns_usage:
                model.usage.__exit__(None, None, None)
            if state.token is not None:
                detach_span_from_context(state.token)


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


def _background_call[T, **P](
    operation: Callable[P, T], *args: P.args, **kwargs: P.kwargs
) -> asyncio.Future[T]:
    """A stuck optional SDK call must not delay asyncio's default executor shutdown."""
    result = Future[T]()

    def run() -> None:
        if result.set_running_or_notify_cancel():
            try:
                result.set_result(operation(*args, **kwargs))
            except BaseException as error:
                # The awaiting task must see cancellation and terminal worker failures.
                result.set_exception(error)

    Thread(target=run, name="fleet-mlflow", daemon=True).start()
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
        attempt = _background_call(_experiment_id, runtime.settings, name)
        try:
            async with asyncio.timeout(_SETUP_SECONDS):
                experiment = await asyncio.shield(attempt)
            if chat:
                mlflow.set_tracking_uri(uri)
                mlflow.tracing.set_destination(MlflowExperimentLocation(experiment))
                mlflow.dspy.autolog()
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
    setup = asyncio.create_task(_initialize(runtime, optimizer))
    try:
        yield
    finally:
        setup.cancel()
        with suppress(asyncio.CancelledError):
            await setup
        if not runtime.tracking_pending:
            with telemetry_operation("flush"):
                await asyncio.wait_for(
                    _background_call(mlflow.flush_trace_async_logging), timeout=_FLUSH_SECONDS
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
