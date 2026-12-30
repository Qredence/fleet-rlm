"""Build the DSPy LMs for settings, optimization roles and decisions."""

from __future__ import annotations

import asyncio
import math
import os
from collections.abc import Iterator, Mapping
from contextlib import suppress
from typing import Any, cast
from urllib.parse import urlsplit
from uuid import UUID

import dspy
import httpx
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator

from ..config import ProviderApiMode, ReasoningEffort, Settings
from .catalog import discover_gateway_decision_model_sync
from .dialects import KEYLESS_API_KEY as KEYLESS_API_KEY
from .dialects import format_model_and_type
from .gateway import (
    NEON_GATEWAY_PROVIDERS,
    NEON_RESPONSES_PROVIDER,
    WorkspaceModelRole,
    cached_gateway_decision_model,
    compile_gateway_route,
    ensure_neon_gateway_providers,
    is_floating_jev_model,
    is_neon_jev_model,
    uses_env_neon_gateway,
)

_PROMPT_CACHE = dspy.lm15.CacheConfig(mode="auto", prefix="history")
_NON_NATIVE_LM_KWARGS = frozenset(
    {
        "headers",
        "extra_headers",
        "organization",
        "project",
        "api_version",
        "extra_query",
        "custom_llm_provider",
        "azure_ad_token_provider",
    }
)
_RESPONSES_PROVIDERS = frozenset({"openai", "azure", "moonshotai", NEON_RESPONSES_PROVIDER})


class RoleModelConfig(BaseModel):
    """A registered provider's model and credentials."""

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
    timeout: float | None = Field(default=None, strict=True, gt=0, allow_inf_nan=False)
    reasoning_effort: ReasoningEffort | None = None

    @field_validator("dialect", "api_mode", mode="before")
    @classmethod
    def normalize_provider(cls, value, info):
        if isinstance(value, str):
            value = value.strip().lower()
        if value is None or value == "":
            return "auto" if info.field_name == "api_mode" else None
        return value

    @field_validator("api_key", "base_url", "provider_name")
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


def _has_unsupported_timeout(timeout: Any) -> bool:
    return isinstance(timeout, httpx.Timeout) and any(
        getattr(timeout, part) is None for part in ("connect", "read", "write", "pool")
    )


def _is_native_lm15_route(lm: dspy.LM) -> bool:
    if not isinstance(lm.engine, str) or lm.engine == "litellm" or lm.model_type == "text":
        return False
    if any(lm.kwargs.get(key) is not None for key in _NON_NATIVE_LM_KWARGS):
        return False
    if _has_unsupported_timeout(lm.kwargs.get("timeout")):
        return False
    resolution = resolve_lm15_route(lm.model)
    if resolution is None:
        return False
    return (
        lm.model_type != "responses"
        or resolution.provider.removesuffix("-chat") in _RESPONSES_PROVIDERS
    )


def _with_native_prompt_cache(lm: dspy.LM) -> dspy.LM:
    """Attach history-prefix prompt caching only to native non-decision lm15 routes."""
    if (
        lm.kwargs.get("prompt_cache") is not None
        or lm.supports_decision_requests
        or not _is_native_lm15_route(lm)
    ):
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


def _default_retries(settings: Settings | None, *, is_gate: bool) -> int:
    return _lm_limit(settings, "gate_num_retries" if is_gate else "lm_num_retries")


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


def _positive_seconds(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(
            f"timeout must be a positive number of seconds, httpx.Timeout, or lm15.Timeouts, "
            f"not {type(value).__name__}"
        )
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise ValueError("timeout must be a positive finite number of seconds")
    return number


def _normalize_timeout(timeout: Any, default: dspy.lm15.Timeouts) -> dspy.lm15.Timeouts:
    """Fill missing parts from `default`, which default_lm_timeout always sets in full."""
    if timeout is None:
        return default
    if isinstance(timeout, (httpx.Timeout, dspy.lm15.Timeouts)):

        def part(name: str) -> float:
            value = getattr(timeout, name)
            return getattr(default, name) if value is None else _positive_seconds(value)

        return dspy.lm15.Timeouts(
            connect=part("connect"), read=part("read"), write=part("write"), pool=part("pool")
        )
    value = _positive_seconds(timeout)
    return dspy.lm15.Timeouts(
        connect=min(default.connect, value),
        read=value,
        write=min(default.write, value),
        pool=min(cast(float, default.pool), value),
    )


def _apply_lm_bounds(
    lm_kwargs: dict[str, Any], *, settings: Settings | None = None, is_gate: bool
) -> None:
    lm_kwargs["timeout"] = _normalize_timeout(
        lm_kwargs.get("timeout"), default_lm_timeout(settings, gate=is_gate)
    )
    lm_kwargs.setdefault("num_retries", _default_retries(settings, is_gate=is_gate))


def _clean_optional_str(value: str | None) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def build_dspy_lm(
    dialect: str | None,
    api_mode: ProviderApiMode,
    model: str,
    api_key: str | None = None,
    base_url: str | None = None,
    *,
    settings: Settings | None = None,
    **kwargs: Any,
) -> dspy.LM:
    """Construct a native lm15 `dspy.LM` from a Fleet provider record or role credential.

    Fleet only normalizes stored model ids into DSPy's `provider:model` route; a missing
    key is left to DSPy's provider credential chain, so registry callers pass a key.
    """
    if dialect == "neon_ai_gateway":
        if not base_url:
            raise ValueError("Neon AI Gateway requires a base_url")
        full_model, resolved_model_type, base_url = compile_gateway_route(base_url, model, api_mode)
    else:
        if model.partition(":")[0] in NEON_GATEWAY_PROVIDERS:
            ensure_neon_gateway_providers()
        full_model, resolved_model_type = format_model_and_type(dialect, api_mode, model)
    lm_kwargs = {key: value for key, value in kwargs.items() if value is not None}
    if resolved_key := _clean_optional_str(api_key):
        lm_kwargs["api_key"] = resolved_key
    if resolved_base := _clean_optional_str(base_url):
        lm_kwargs["api_base"] = resolved_base
    _apply_lm_bounds(lm_kwargs, settings=settings, is_gate=_is_gate_model(dialect, full_model))

    lm = dspy.LM(full_model, model_type=resolved_model_type, **lm_kwargs)
    return lm if "prompt_cache" in kwargs else _with_native_prompt_cache(lm)


def resolve_env_gateway_route(
    settings: Settings,
    role: WorkspaceModelRole,
    model_name: str | None = None,
    *,
    allow_floating_expansion: bool = True,
    allow_sync_discovery: bool = True,
) -> tuple[str, ProviderApiMode, str, str] | None:
    """Compile (route_model, api_mode, compiled_base, token) for an env-bound Neon Gateway role."""
    if not uses_env_neon_gateway(settings, role):
        return None
    assert settings.neon_ai_gateway_base_url is not None
    assert settings.neon_ai_gateway_token is not None
    host = settings.neon_ai_gateway_base_url
    token = settings.neon_ai_gateway_token.get_secret_value().strip()
    selected = model_name or getattr(settings, role)
    if role == "decision_model" and allow_floating_expansion and is_floating_jev_model(selected):
        resolved = cached_gateway_decision_model(host)
        if not resolved and allow_sync_discovery:
            resolved = discover_gateway_decision_model_sync(host, token)
        if resolved:
            selected = resolved
    route_model, resolved_mode, compiled_base = compile_gateway_route(host, selected)
    return route_model, resolved_mode, compiled_base, token


def is_ambient_lm(lm: dspy.BaseLM) -> bool:
    """Whether DSPy's settings own this LM, so Fleet borrows it and must not close it."""
    return lm is getattr(dspy.settings, "lm", None)


def resolve_decision_lm(
    settings: Settings,
    decision_lm: dspy.BaseLM | None = None,
    *,
    allow_sync_discovery: bool = True,
) -> dspy.BaseLM:
    if decision_lm is not None:
        return decision_lm
    current = getattr(dspy.settings, "lm", None)
    if current is not None and getattr(current, "model", None) == settings.decision_model:
        return current
    timeout = default_lm_timeout(settings, gate=True)
    if route := resolve_env_gateway_route(
        settings, "decision_model", allow_sync_discovery=allow_sync_discovery
    ):
        route_model, resolved_mode, compiled_base, token = route
        return build_dspy_lm(
            None,
            resolved_mode,
            route_model,
            api_key=token,
            base_url=compiled_base,
            settings=settings,
            prompt_cache=None,
            timeout=timeout,
            num_retries=settings.gate_num_retries,
        )
    return dspy.LM(
        settings.decision_model,
        timeout=timeout,
        num_retries=settings.gate_num_retries,
    )


def settings_lm(
    settings: Settings, name: str, *, reasoning_effort: ReasoningEffort | None = None
) -> dspy.LM:
    timeout = default_lm_timeout(settings, gate=False)
    if route := resolve_env_gateway_route(settings, "llm_model", name):
        route_model, resolved_mode, compiled_base, token = route
        return build_dspy_lm(
            None,
            resolved_mode,
            route_model,
            api_key=token,
            base_url=compiled_base,
            settings=settings,
            timeout=timeout,
            num_retries=settings.lm_num_retries,
            **({"reasoning_effort": reasoning_effort} if reasoning_effort is not None else {}),
        )
    # An explicit key, even an empty one, stops DSPy from reading provider environment keys.
    api_key = settings.llm_api_key_value
    options: dict[str, Any] = {
        "api_key": api_key,
        "timeout": timeout,
        "num_retries": settings.lm_num_retries,
    }
    if reasoning_effort is not None:
        options["reasoning_effort"] = reasoning_effort
    if settings.llm_base_url:
        options["api_base"] = settings.llm_base_url
        options["api_key"] = options["api_key"] or KEYLESS_API_KEY
        if name.lower().startswith(("openai/", "openai:")):
            # OpenAI-compatible gateways reject Responses history, so multi-step RLM turns use
            # Chat. DSPy applies the model type to the slash form only.
            name, options["model_type"] = f"openai/{name[7:]}", "chat"
    if name.startswith("vllm/"):
        name = f"vllm:{name[5:]}"  # DSPy has no slash form for vLLM.
    return _with_native_prompt_cache(dspy.LM(name, **options))


def role_lm(
    spec: RoleModelConfig,
    *,
    settings: Settings | None = None,
    gate: bool = False,
    allow_prompt_cache: bool = True,
) -> dspy.LM:
    is_gate = gate or _is_gate_model(spec.dialect, spec.model)
    default_timeout = default_lm_timeout(settings, gate=is_gate)
    retries = _default_retries(settings, is_gate=is_gate)
    extra: dict[str, Any] = {}
    if spec.reasoning_effort:
        extra["reasoning_effort"] = spec.reasoning_effort
    if not allow_prompt_cache:
        extra["prompt_cache"] = None
    return build_dspy_lm(
        spec.dialect,
        spec.api_mode,
        spec.model,
        api_key=spec.api_key,
        base_url=spec.base_url,
        settings=settings,
        timeout=_normalize_timeout(spec.timeout, default_timeout),
        num_retries=retries,
        **extra,
    )
