"""Neon AI Gateway route compilation, DSPy lm15 bearer registration, and billing diagnostics."""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from functools import cache
from typing import Literal
from urllib.parse import unquote, urlsplit

import dspy
from dspy.lm15 import (
    AccessPolicy,
    AnthropicCompat,
    AuthError,
    ModelSupport,
    OpenAIChatCompat,
    OpenAIResponsesCompat,
    ProviderDefinition,
    register_provider,
)

from fleet_rlm.config import (
    ProviderApiMode,
    Settings,
    contains_secret,
    normalize_neon_ai_gateway_base_url,
)

type WorkspaceModelRole = Literal["llm_model", "sub_llm_model", "decision_model"]

NEON_ANTHROPIC_PROVIDER = "neon-anthropic"
NEON_RESPONSES_PROVIDER = "neon-responses"
NEON_CHAT_PROVIDER = "neon-chat"
NEON_GATEWAY_PROVIDERS = frozenset(
    {NEON_ANTHROPIC_PROVIDER, NEON_RESPONSES_PROVIDER, NEON_CHAT_PROVIDER}
)

_CACHE_TTL_SECONDS = 300.0
_MAX_HOST_CACHE_ENTRIES = 64
_MAX_RECOVERY_URL_LENGTH = 512
_COLON_ROUTE_PREFIXES = (
    f"{NEON_ANTHROPIC_PROVIDER}:",
    f"{NEON_RESPONSES_PROVIDER}:",
    f"{NEON_CHAT_PROVIDER}:",
    "anthropic:",
    "openai:",
    "openai-chat:",
    "gemini:",
    "typesafe:",
)
_SLASH_ROUTE_PREFIXES = (
    "anthropic/",
    "openai/",
    "gemini/",
    "typesafe/",
)
_RESPONSES_PREFIXES = ("gpt-5", "gpt-6", "o1", "o3", "o4", "codex")
_JEV_PATTERN = re.compile(
    r"^(?:typesafe[:/])?(?:typesafe-ai/jev(?:-[^\s/]+)?|typesafeai-jev(?:-[^\s/]+)?|"
    r"openjev(?:-[^\s/]+)?|jev(?:-[^\s/]+)?)$",
    re.IGNORECASE,
)
_FLOATING_JEV_PATTERN = re.compile(
    r"(?:^|[:/])\s*(?:(?:typesafe-ai/|typesafeai-|open)?jev(?:-(?:latest|preview))?)\s*$",
    re.IGNORECASE,
)
_SAFE_REASON_PATTERN = re.compile(r"^[a-z0-9_]{1,64}$")
_KNOWN_BILLING_REASONS = (
    "paid_plan_required",
    "billing_country_required",
    "region_restricted",
)


class ProviderProbeError(RuntimeError):
    """Raised when a provider can't list its models."""


def _sanitize_gateway_reason(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    return cleaned if _SAFE_REASON_PATTERN.fullmatch(cleaned) else "gateway_unavailable"


def _sanitize_recovery_url(raw: object, token: str | None = None) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if (
        not cleaned
        or len(cleaned) > _MAX_RECOVERY_URL_LENGTH
        or any(ch.isspace() or not ch.isprintable() for ch in cleaned)
    ):
        return None
    try:
        parts = urlsplit(cleaned)
        _ = parts.port
    except ValueError:
        return None
    if (
        parts.scheme.lower() != "https"
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
    ):
        return None
    decoded = unquote(cleaned)
    if contains_secret(decoded) or (token and (token in cleaned or token in decoded)):
        return None
    return cleaned


class GatewayBillingError(ProviderProbeError):
    """Raised when Neon AI Gateway rejects requests due to missing credits or locked billing."""

    def __init__(
        self,
        reason: str,
        recovery_url: str | None = None,
        message: str | None = None,
    ) -> None:
        self.reason = _sanitize_gateway_reason(reason) or "gateway_unavailable"
        self.recovery_url = _sanitize_recovery_url(recovery_url)
        default_msg = _format_billing_message(self.reason, self.recovery_url)
        super().__init__(message or default_msg)


def _format_billing_message(reason: str, recovery_url: str | None) -> str:
    descriptions = {
        "paid_plan_required": (
            "Neon AI Gateway requires prepaid AI Gateway credits before models can be called."
        ),
        "billing_country_required": (
            "Neon AI Gateway requires a billing address on your Neon organization."
        ),
        "region_restricted": "This Neon AI Gateway model is restricted in your project region.",
        "access_denied": (
            "Neon AI Gateway denied access to this model (HTTP 403). Check your Neon AI Gateway "
            "credits, billing settings, or branch permissions."
        ),
    }
    base = descriptions.get(reason, f"Neon AI Gateway denied access ({reason}).")
    if recovery_url:
        return f"{base} Resolve here: {recovery_url}"
    return base


@dataclass(frozen=True, slots=True)
class _HostCacheEntry:
    decision_expires_at: float
    endpoints_by_model: dict[str, tuple[str, ...]]
    default_decision_model: str | None


_CACHE_LOCK = threading.Lock()
_HOST_CACHE: dict[str, _HostCacheEntry] = {}


def uses_env_neon_gateway(settings: Settings, role: WorkspaceModelRole) -> bool:
    """Whether *role* should auto-bind to branch-env NEON_AI_GATEWAY_* credentials."""
    if not settings.has_neon_ai_gateway:
        return False
    if role == "decision_model":
        return not bool(os.environ.get("TYPESAFE_API_KEY", "").strip())
    return not bool(settings.llm_api_key_value.strip() or (settings.llm_base_url or "").strip())


@cache
def ensure_neon_gateway_providers() -> None:
    """Register public DSPy lm15 Bearer-auth provider definitions for Neon AI Gateway."""
    support = ModelSupport(function_calling=True, reasoning=None, response_schema=True)
    register_provider(
        ProviderDefinition.anthropic(
            AccessPolicy(
                provider=NEON_ANTHROPIC_PROVIDER,
                auth_scheme=("bearer",),
                env_keys=(),
                base_url="https://neon-ai-gateway.invalid/anthropic/v1",
            ),
            compat=AnthropicCompat(cache_control="anthropic", thinking_format="auto"),
        ),
        supports=support,
        metadata_namespaces=("anthropic",),
        replace=True,
    )
    register_provider(
        ProviderDefinition.responses(
            AccessPolicy(
                provider=NEON_RESPONSES_PROVIDER,
                auth_scheme=("bearer",),
                env_keys=(),
                base_url="https://neon-ai-gateway.invalid/openai/v1",
            ),
            compat=OpenAIResponsesCompat(),
        ),
        supports=support,
        metadata_namespaces=("openai",),
        replace=True,
    )
    register_provider(
        ProviderDefinition.chat(
            AccessPolicy(
                provider=NEON_CHAT_PROVIDER,
                auth_scheme=("bearer",),
                env_keys=(),
                base_url="https://neon-ai-gateway.invalid/v1",
            ),
            compat=OpenAIChatCompat(),
        ),
        supports=support,
        metadata_namespaces=("openai", "gemini", "anthropic", "deepseek", "xai"),
        replace=True,
    )


def _decision_model_rank(
    model_id: str, expiring: Collection[str]
) -> tuple[bool, bool, int, tuple[int, ...], str]:
    lower = model_id.lower()
    if lower.startswith(("typesafeai-jev", "typesafe-ai/jev")):
        family = 2
    elif lower.startswith("openjev"):
        family = 1
    else:
        family = 0
    version = tuple(int(part) for part in re.findall(r"\d+", lower))
    return (
        model_id not in expiring,
        not is_floating_jev_model(model_id),
        family,
        version,
        model_id,
    )


def _select_default_decision_model(
    by_model: Mapping[str, tuple[str, ...]], expiring: Collection[str]
) -> str | None:
    candidates = [
        model_id
        for model_id, endpoints in by_model.items()
        if "/typesafe/v1/systemone" in endpoints
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda model_id: _decision_model_rank(model_id, expiring))


def record_gateway_models(
    host: str,
    entries: Sequence[tuple[str, Sequence[str]]],
    *,
    expiring: Collection[str] = (),
) -> None:
    """Keep routes until discovery replaces them. Only the floating decision alias expires."""
    normalized = normalize_neon_ai_gateway_base_url(host)
    by_model = {model_id: tuple(endpoints) for model_id, endpoints in entries}
    default_decision = _select_default_decision_model(by_model, frozenset(expiring))
    now = time.monotonic()
    with _CACHE_LOCK:
        _HOST_CACHE.pop(normalized, None)
        _HOST_CACHE[normalized] = _HostCacheEntry(
            decision_expires_at=now + _CACHE_TTL_SECONDS,
            endpoints_by_model=by_model,
            default_decision_model=default_decision,
        )
        while len(_HOST_CACHE) > _MAX_HOST_CACHE_ENTRIES:
            _HOST_CACHE.pop(next(iter(_HOST_CACHE)), None)


def invalidate_gateway_cache(host: str | None = None) -> None:
    """Evict one host or the entire Neon AI Gateway route cache."""
    with _CACHE_LOCK:
        if host is None:
            _HOST_CACHE.clear()
        else:
            _HOST_CACHE.pop(normalize_neon_ai_gateway_base_url(host), None)


def cached_gateway_decision_model(host: str) -> str | None:
    normalized = normalize_neon_ai_gateway_base_url(host)
    with _CACHE_LOCK:
        entry = _HOST_CACHE.get(normalized)
        if entry is None or entry.decision_expires_at <= time.monotonic():
            return None
        return entry.default_decision_model


_CHAT_GATEWAY_ENDPOINTS = frozenset(
    {"/v1/chat/completions", "/openai/v1/responses", "/anthropic/v1/messages"}
)


def _is_gateway_chat_model(model: str, endpoints: Sequence[str]) -> bool:
    if is_neon_jev_model(model) or "/typesafe/v1/systemone" in endpoints:
        return False
    return not endpoints or any(ep in _CHAT_GATEWAY_ENDPOINTS for ep in endpoints)


def cached_gateway_chat_models(host: str) -> tuple[str, ...]:
    """Return cached chat-compatible gateway models until discovery replaces the host entry."""
    normalized = normalize_neon_ai_gateway_base_url(host)
    with _CACHE_LOCK:
        entry = _HOST_CACHE.get(normalized)
        if entry is None:
            return ()
        return tuple(
            model
            for model, endpoints in entry.endpoints_by_model.items()
            if _is_gateway_chat_model(model, endpoints)
        )


def is_neon_jev_model(model: str) -> bool:
    """Return True if *model* names a TypeSafe Jev decision model (direct or Neon Gateway)."""
    return bool(_JEV_PATTERN.fullmatch(model.strip()))


def is_floating_jev_model(model: str | None) -> bool:
    """Whether a decision model ID tracks a floating Jev alias rather than a pinned release."""
    return bool(_FLOATING_JEV_PATTERN.search((model or "").strip()))


def _strip_prefix(model: str, prefixes: tuple[str, ...]) -> tuple[str, str | None]:
    lower = model.lower()
    for prefix in prefixes:
        if lower.startswith(prefix):
            return model[len(prefix) :], prefix.rstrip(":/")
    return model, None


def _select_gateway_target(
    clean_model: str,
    prefix_hint: str | None,
    api_mode: ProviderApiMode,
    endpoints: Sequence[str],
) -> tuple[str, ProviderApiMode, str]:
    lower = clean_model.lower()
    if (
        "/typesafe/v1/systemone" in endpoints
        or prefix_hint == "typesafe"
        or is_neon_jev_model(clean_model)
    ):
        return f"typesafe:{clean_model}", "auto", "/typesafe"
    if api_mode == "chat" or prefix_hint in {NEON_CHAT_PROVIDER, "openai-chat"}:
        return f"{NEON_CHAT_PROVIDER}:{clean_model}", "chat", "/v1"
    if api_mode == "responses" or prefix_hint == NEON_RESPONSES_PROVIDER:
        return f"{NEON_RESPONSES_PROVIDER}:{clean_model}", "responses", "/openai/v1"
    has_anthropic = any(ep.startswith("/anthropic") for ep in endpoints)
    if (
        prefix_hint == NEON_ANTHROPIC_PROVIDER
        or has_anthropic
        or (not endpoints and (prefix_hint == "anthropic" or lower.startswith("claude-")))
    ):
        return f"{NEON_ANTHROPIC_PROVIDER}:{clean_model}", "chat", "/anthropic/v1"
    has_responses = "/openai/v1/responses" in endpoints
    if has_responses or (
        not endpoints and (prefix_hint == "openai" or lower.startswith(_RESPONSES_PREFIXES))
    ):
        return f"{NEON_RESPONSES_PROVIDER}:{clean_model}", "responses", "/openai/v1"
    return f"{NEON_CHAT_PROVIDER}:{clean_model}", "chat", "/v1"


def compile_gateway_route(
    host: str,
    model: str,
    api_mode: ProviderApiMode = "auto",
    endpoints: Sequence[str] = (),
) -> tuple[str, ProviderApiMode, str]:
    """Compile a Neon AI Gateway model into a native DSPy route, api_mode, and suffixed base URL."""
    normalized_host = normalize_neon_ai_gateway_base_url(host)
    clean_model, prefix_hint = _strip_prefix(model.strip(), _COLON_ROUTE_PREFIXES)
    with _CACHE_LOCK:
        entry = _HOST_CACHE.get(normalized_host)
    routes = entry.endpoints_by_model if entry else {}
    known_endpoints = tuple(endpoints) or routes.get(clean_model, ())
    if not known_endpoints and prefix_hint is None:
        stripped, slash_hint = _strip_prefix(clean_model, _SLASH_ROUTE_PREFIXES)
        if slash_hint is not None:
            stripped_endpoints = routes.get(stripped, ())
            if stripped_endpoints or slash_hint == "typesafe":
                clean_model, prefix_hint, known_endpoints = (
                    stripped,
                    slash_hint,
                    stripped_endpoints,
                )
    if not clean_model:
        raise ValueError("model must include a non-empty model identifier")
    route_model, resolved_mode, suffix = _select_gateway_target(
        clean_model, prefix_hint, api_mode, known_endpoints
    )
    if route_model.partition(":")[0] in NEON_GATEWAY_PROVIDERS:
        ensure_neon_gateway_providers()
    return route_model, resolved_mode, f"{normalized_host}{suffix}"


def _non_blank_str(
    source: Mapping[str, object], fallback: Mapping[str, object], key: str
) -> object:
    value = source.get(key)
    if isinstance(value, str) and value.strip():
        return value
    return fallback.get(key)


def parse_gateway_error_payload(
    payload: object, *, token: str | None = None
) -> tuple[str | None, str | None]:
    """Extract sanitized (unavailable_reason, recovery_url) from a Neon AI Gateway JSON body."""
    if not isinstance(payload, Mapping):
        return None, None
    nested = payload.get("error")
    source = nested if isinstance(nested, Mapping) else payload
    raw_reason = _non_blank_str(source, payload, "unavailable_reason")
    raw_recovery = _non_blank_str(source, payload, "recovery_url")
    reason = _sanitize_gateway_reason(raw_reason)
    if reason and token and token in reason:
        reason = "gateway_unavailable"
    return reason, _sanitize_recovery_url(raw_recovery, token)


def _payload_from_exception(exc: BaseException) -> object:
    response = getattr(exc, "response", None)
    if response is not None:
        try:
            return response.json()
        except Exception:
            return None
    return None


def _parse_json_from_message(text: str) -> tuple[str | None, str | None]:
    head = text.split("\n\n  credential came from:", 1)[0].strip()
    if not head.startswith("{"):
        return None, None
    try:
        parsed = json.loads(head)
    except ValueError:
        return None, None
    return parse_gateway_error_payload(parsed)


def _known_reason_in_text(text: str) -> str | None:
    lower = text.lower()
    for reason in _KNOWN_BILLING_REASONS:
        if reason in lower:
            return reason
    return None


def _reason_from_lm_error(exc: BaseException) -> tuple[str | None, str | None]:
    if not isinstance(exc, (dspy.LMAuthError, AuthError)):
        return None, None
    raw_message = getattr(exc, "message", None)
    message = raw_message if isinstance(raw_message, str) else str(exc)
    reason, recovery = _parse_json_from_message(message)
    if reason:
        return reason, recovery
    provider_code = getattr(exc, "provider_code", None)
    if isinstance(provider_code, str) and provider_code.strip() in _KNOWN_BILLING_REASONS:
        return provider_code.strip(), None
    if matched := _known_reason_in_text(message):
        return matched, None
    if getattr(exc, "status", None) == 403 and (
        getattr(exc, "provider", None) in NEON_GATEWAY_PROVIDERS
    ):
        return "access_denied", None
    return None, None


def extract_gateway_billing_error(error: BaseException) -> GatewayBillingError | None:
    """Return a GatewayBillingError if *error* or its cause carries Neon billing denial details."""
    for candidate in (error, error.__cause__):
        if candidate is None:
            continue
        if isinstance(candidate, GatewayBillingError):
            return candidate
        reason, recovery = parse_gateway_error_payload(_payload_from_exception(candidate))
        if reason:
            return GatewayBillingError(reason, recovery)
        reason, recovery = _reason_from_lm_error(candidate)
        if reason:
            return GatewayBillingError(reason, recovery)
    return None
