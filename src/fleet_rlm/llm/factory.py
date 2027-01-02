"""Provider dialects and the DSPy LMs built for each role."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Iterator, Mapping
from contextlib import suppress
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

import dspy
import httpx
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator

from fleet_rlm.config import ProviderApiMode, ProviderDialect, ReasoningEffort, Settings
from fleet_rlm.llm.gateway import (
    NEON_GATEWAY_PROVIDERS,
    ensure_neon_gateway_providers,
    is_floating_jev_model,
    is_neon_jev_model,
)

# Providers without a key send this placeholder, because DSPy refuses an empty key and would
# otherwise read one from the host environment.
KEYLESS_API_KEY = "fleet-keyless"


@dataclass(frozen=True, slots=True)
class ProviderDialectSpec:
    dialect: ProviderDialect
    label: str
    default_base_url: str | None
    default_api_mode: ProviderApiMode = "auto"
    requires_api_key: bool = True
    requires_base_url: bool = False
    supports_api_mode: bool = False

    @property
    def dspy_prefix(self) -> str:
        return "openai" if self.dialect == "openai_compatible" else self.dialect


PROVIDER_DIALECTS: dict[ProviderDialect, ProviderDialectSpec] = {
    spec.dialect: spec
    for spec in (
        ProviderDialectSpec(
            "openai", "OpenAI", "https://api.openai.com/v1", supports_api_mode=True
        ),
        ProviderDialectSpec(
            "openai_compatible",
            "OpenAI-Compatible Gateway",
            None,
            default_api_mode="chat",
            requires_api_key=False,
            requires_base_url=True,
            supports_api_mode=True,
        ),
        ProviderDialectSpec("anthropic", "Anthropic", "https://api.anthropic.com/v1"),
        ProviderDialectSpec(
            "gemini", "Google Gemini", "https://generativelanguage.googleapis.com/v1beta"
        ),
        ProviderDialectSpec("openrouter", "OpenRouter", "https://openrouter.ai/api/v1"),
        ProviderDialectSpec("xai", "xAI", "https://api.x.ai/v1"),
        ProviderDialectSpec("groq", "Groq", "https://api.groq.com/openai/v1"),
        ProviderDialectSpec("deepseek", "DeepSeek", "https://api.deepseek.com"),
        ProviderDialectSpec(
            "ollama",
            "Ollama",
            "http://localhost:11434/v1",
            default_api_mode="chat",
            requires_api_key=False,
        ),
        ProviderDialectSpec(
            "vllm",
            "vLLM",
            "http://localhost:8000/v1",
            default_api_mode="chat",
            requires_api_key=False,
        ),
        ProviderDialectSpec("typesafe", "TypeSafe (Jev)", "https://api.typesafe.ai"),
        ProviderDialectSpec(
            "neon_ai_gateway",
            "Neon AI Gateway",
            None,
            default_api_mode="auto",
            requires_api_key=False,
            requires_base_url=False,
            supports_api_mode=True,
        ),
    )
}


# Prefixes that name the route, or that a provider adds in front of its own model IDs.
_OPENAI_PREFIXES = ("openai:", "openai-chat:")
_ROUTE_PREFIXES = {
    "openai": _OPENAI_PREFIXES,
    "openai-chat": _OPENAI_PREFIXES,
    "gemini": ("gemini:", "models/"),
    "typesafe": ("typesafe:", "typesafe/"),
}


def format_model_and_type(
    dialect: str | None, api_mode: ProviderApiMode, model: str
) -> tuple[str, ProviderApiMode]:
    """Name a model as DSPy's `provider:model`, which sends IDs with slashes unchanged."""
    model = model.strip()
    provider = dialect
    if dialect in {"openai", "openai_compatible"}:
        prefers_chat = dialect == "openai_compatible" or model.startswith("openai-chat:")
        if api_mode == "auto" and prefers_chat:
            api_mode = "chat"
        provider = "openai-chat" if api_mode == "chat" else "openai"
    elif dialect and api_mode == "responses":
        api_mode = "auto"
    if provider:
        for prefix in _ROUTE_PREFIXES.get(provider, (f"{provider}:",)):
            model = model.removeprefix(prefix)
    if not model:
        raise ValueError("model must include a non-empty model identifier")
    # Without a dialect, CLI credentials already name a complete DSPy route.
    return (f"{provider}:{model}" if provider else model), api_mode


_PROMPT_CACHE = dspy.lm15.CacheConfig(mode="auto", prefix="history")


class RoleModelConfig(BaseModel):
    """A resolved model choice. An empty `api_key` is passed on; a missing one is DSPy's to find."""

    model_config = ConfigDict(frozen=True, hide_input_in_errors=True, str_strip_whitespace=True)

    model: str = Field(min_length=1)
    dialect: str | None = None
    api_mode: ProviderApiMode = "auto"
    api_key: str | None = Field(default=None, repr=False)
    base_url: str | None = Field(
        default=None, repr=False, validation_alias=AliasChoices("base_url", "api_base")
    )
    provider_name: str | None = Field(
        default=None, validation_alias=AliasChoices("provider_name", "name")
    )
    reasoning_effort: ReasoningEffort | None = None

    @field_validator("dialect", "api_mode", mode="before")
    @classmethod
    def normalize_provider(cls, value, info):
        if isinstance(value, str):
            value = value.strip().lower()
        if value is None or value == "":
            return "auto" if info.field_name == "api_mode" else None
        return value

    @field_validator("base_url", "provider_name")
    @classmethod
    def empty_as_none(cls, value):
        return value or None


def optimizer_secrets[K: str](settings: Settings, roles: Mapping[K, RoleModelConfig]) -> list[str]:
    """Collect the secrets to remove from what an optimizer reports."""
    secrets = [*settings.secrets()]
    for spec in roles.values():
        if spec.api_key:
            secrets.append(spec.api_key)
        if spec.base_url:
            try:
                parsed = urlsplit(spec.base_url)
                if parsed.password or parsed.username:
                    secrets.append(spec.base_url)
                    if parsed.password:
                        secrets.append(parsed.password)
            except ValueError:
                continue
    for env_key in (
        "TYPESAFE_API_KEY",
        "NEON_AI_GATEWAY_TOKEN",
        "FLEET_NEON_AI_GATEWAY_TOKEN",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "OPENROUTER_API_KEY",
        "XAI_API_KEY",
        "GROQ_API_KEY",
        "DEEPSEEK_API_KEY",
    ):
        env_val = os.environ.get(env_key)
        if env_val:
            secrets.append(env_val)
    return list(dict.fromkeys(s for s in secrets if len(s) >= 4))


def parse_provider_model(value: object) -> tuple[UUID, str] | None:
    """Parse ``provider/<uuid>/<model>`` or return ``None`` for non-provider model strings."""
    if not isinstance(value, str) or not value.startswith("provider/"):
        return None
    try:
        _, provider_id, name = value.split("/", 2)
        if name.strip():
            return UUID(provider_id), name
    except ValueError:
        raise ValueError("Select a valid provider and model") from None
    raise ValueError("Select a valid provider and model")


_PENDING_LM_CLOSES: set[asyncio.Task[None]] = set()
_TIMEOUT_ERROR_TYPES = (
    TimeoutError,
    dspy.LMTimeoutError,
    dspy.lm15.TimeoutError,
    dspy.LMLockTimeoutError,
    dspy.lm15.LockTimeoutError,
    httpx.TimeoutException,
)


def iter_error_chain(error: BaseException) -> Iterator[BaseException]:
    """Yield every exception reachable via __cause__, __context__, or ExceptionGroup."""
    seen: set[int] = set()
    stack: list[BaseException] = [error]
    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        if isinstance(current, BaseExceptionGroup):
            stack.extend(reversed(current.exceptions))
        if current.__cause__ is not None:
            stack.append(current.__cause__)
        elif not current.__suppress_context__ and current.__context__ is not None:
            stack.append(current.__context__)


def is_timeout_error(error: BaseException) -> bool:
    """Return True if any exception in the chain or group is a timeout error."""
    return any(isinstance(item, _TIMEOUT_ERROR_TYPES) for item in iter_error_chain(error))


async def close_lm(model: dspy.BaseLM) -> None:
    """Release an owned LM's async or sync HTTP pool."""
    aclose = getattr(model, "aclose", None)
    if callable(aclose):
        await aclose()
        return
    close = getattr(model, "close", None)
    if callable(close):
        close()


async def _close_lm_quietly(model: dspy.BaseLM) -> None:
    with suppress(Exception):
        await close_lm(model)


def _schedule_lm_close(model: dspy.BaseLM) -> None:
    """Close an LM from a callback on the running event loop."""
    if callable(getattr(model, "aclose", None)):
        task = asyncio.get_running_loop().create_task(_close_lm_quietly(model))
        _PENDING_LM_CLOSES.add(task)
        task.add_done_callback(_PENDING_LM_CLOSES.discard)
        return
    close = getattr(model, "close", None)
    if callable(close):
        with suppress(Exception):
            close()


async def drain_pending_lm_closes(timeout: float) -> None:
    """Wait briefly for deferred LM close tasks scheduled by orphaned workers."""
    if timeout <= 0:
        return
    loop = asyncio.get_running_loop()
    pending = tuple(task for task in _PENDING_LM_CLOSES if task.get_loop() is loop)
    if pending:
        await asyncio.wait(pending, timeout=timeout)


class OwnedLMs:
    """Track request-owned LMs and atomically hand off closing to an orphaned worker."""

    def __init__(self) -> None:
        self._lms: list[dspy.BaseLM] = []
        self._deferred = False

    def track(self, lm: dspy.BaseLM) -> None:
        self._lms.append(lm)

    def is_deferred(self, lm: dspy.BaseLM) -> bool:
        return self._deferred and any(item is lm for item in self._lms)

    def defer_to(self, worker: asyncio.Future[Any]) -> None:
        if self._deferred or not self._lms:
            return
        self._deferred = True
        lms = tuple(self._lms)

        def _close_after_worker(_done: asyncio.Future[Any]) -> None:
            for lm in lms:
                _schedule_lm_close(lm)

        worker.add_done_callback(_close_after_worker)


is_floating_decision_model = is_floating_jev_model


def resolve_lm15_route(model: str) -> dspy.lm15.Resolution | None:
    """Resolve a DSPy model string using the public lm15 provider registry."""
    providers = tuple(provider.definition for provider in dspy.lm15.registered_providers())
    router = dspy.lm15.LMRouter(dspy.lm15.RouterConfig(env={}, providers=providers))
    try:
        return router.resolve_openai_chat(model)
    except dspy.lm15.LM15Error:
        return None


def _with_native_prompt_cache(lm: dspy.LM) -> dspy.LM:
    """Cache the history prefix on ordinary calls, where lm15 knows the route."""
    if lm.supports_decision_requests or resolve_lm15_route(lm.model) is None:
        return lm
    return lm.copy(prompt_cache=_PROMPT_CACHE)


def _is_gate_model(dialect: str | None, model: str) -> bool:
    return (
        dialect == "typesafe"
        or model.lower().startswith(("typesafe:", "typesafe/"))
        or is_neon_jev_model(model)
    )


def _lm_limit(settings: Settings | None, name: str) -> Any:
    """Read an LM limit, or its declared default for callers without settings."""
    return Settings.model_fields[name].default if settings is None else getattr(settings, name)


def default_lm_timeout(
    settings: Settings | None = None, *, gate: bool = False
) -> dspy.lm15.Timeouts:
    """Build a JSON-serializable finite 4-component lm15 Timeouts for chat or gate calls."""
    read = "gate_read_timeout_seconds" if gate else "lm_read_timeout_seconds"
    return dspy.lm15.Timeouts(
        connect=float(_lm_limit(settings, "lm_connect_timeout_seconds")),
        read=float(_lm_limit(settings, read)),
        write=float(_lm_limit(settings, "lm_write_timeout_seconds")),
        pool=float(_lm_limit(settings, "lm_pool_timeout_seconds")),
    )


def is_ambient_lm(lm: dspy.BaseLM) -> bool:
    """Whether DSPy's settings own this LM, so Fleet borrows it and must not close it."""
    return lm is getattr(dspy.settings, "lm", None)


def role_lm(
    spec: RoleModelConfig,
    *,
    settings: Settings | None = None,
    gate: bool = False,
    allow_prompt_cache: bool = True,
) -> dspy.LM:
    """Build the DSPy LM for a resolved choice. Nothing else in Fleet builds one.

    Fleet only normalizes stored model ids into DSPy's `provider:model` route.
    """
    if spec.model.partition(":")[0] in NEON_GATEWAY_PROVIDERS:
        ensure_neon_gateway_providers()
    model, model_type = format_model_and_type(spec.dialect, spec.api_mode, spec.model)
    is_gate = gate or _is_gate_model(spec.dialect, spec.model)
    options: dict[str, Any] = {
        # An empty key stops DSPy from reading provider environment keys.
        "api_key": spec.api_key,
        "api_base": spec.base_url,
        "reasoning_effort": spec.reasoning_effort,
    }
    lm = dspy.LM(
        model,
        model_type=model_type,
        timeout=default_lm_timeout(settings, gate=is_gate),
        num_retries=_lm_limit(settings, "gate_num_retries" if is_gate else "lm_num_retries"),
        **{name: value for name, value in options.items() if value is not None},
    )
    return _with_native_prompt_cache(lm) if allow_prompt_cache else lm
