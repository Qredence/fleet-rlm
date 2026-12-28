"""Build the DSPy LMs for settings, optimization roles and decisions."""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any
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


async def close_lm(model: dspy.BaseLM) -> None:
    """Release an owned LM's async or sync HTTP pool."""
    aclose = getattr(model, "aclose", None)
    if callable(aclose):
        await aclose()
        return
    close = getattr(model, "close", None)
    if callable(close):
        close()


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


def build_dspy_lm(
    dialect: str | None,
    api_mode: ProviderApiMode,
    model: str,
    api_key: str | None = None,
    base_url: str | None = None,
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

    resolved_key = api_key.strip() if isinstance(api_key, str) and api_key.strip() else None
    if resolved_key is not None:
        lm_kwargs["api_key"] = resolved_key

    resolved_base = base_url.strip() if isinstance(base_url, str) and base_url.strip() else None
    if resolved_base is not None:
        lm_kwargs["api_base"] = resolved_base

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
            prompt_cache=None,
        )
    return dspy.LM(settings.decision_model)


def settings_lm(
    settings: Settings, name: str, *, reasoning_effort: ReasoningEffort | None = None
) -> dspy.LM:
    if route := resolve_env_gateway_route(settings, "llm_model", name):
        route_model, resolved_mode, compiled_base, token = route
        return build_dspy_lm(
            None,
            resolved_mode,
            route_model,
            api_key=token,
            base_url=compiled_base,
            **({"reasoning_effort": reasoning_effort} if reasoning_effort is not None else {}),
        )
    # An explicit key, even an empty one, stops DSPy from reading provider environment keys.
    api_key = settings.llm_api_key_value
    options: dict[str, Any] = {"api_key": api_key}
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


def role_lm(spec: RoleModelConfig) -> dspy.LM:
    return build_dspy_lm(
        spec.dialect,
        spec.api_mode,
        spec.model,
        api_key=spec.api_key,
        base_url=spec.base_url,
        timeout=spec.timeout,
        **({"reasoning_effort": spec.reasoning_effort} if spec.reasoning_effort else {}),
    )
