"""Turn a model choice, from settings or a saved provider, into what `role_lm` builds from."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, Protocol

import dspy
from pydantic import ValidationError

from fleet_rlm.config import (
    ProviderApiMode,
    ProviderCredentialSource,
    ProviderDialect,
    ReasoningEffort,
    Settings,
    WorkspaceSettingsPatch,
)
from fleet_rlm.llm.catalog import ProviderModel, discover_gateway_decision_model_sync
from fleet_rlm.llm.credentials import decrypt_secret
from fleet_rlm.llm.dialects import KEYLESS_API_KEY, PROVIDER_DIALECTS
from fleet_rlm.llm.endpoints import validate_endpoint_url
from fleet_rlm.llm.factory import RoleModelConfig, resolve_lm15_route, role_lm
from fleet_rlm.llm.gateway import (
    NEON_ANTHROPIC_PROVIDER,
    NEON_CHAT_PROVIDER,
    NEON_RESPONSES_PROVIDER,
    WorkspaceModelRole,
    cached_gateway_decision_model,
    compile_gateway_route,
    is_floating_jev_model,
    is_neon_jev_model,
    uses_env_neon_gateway,
)


class ProviderRow(Protocol):
    """What resolution reads from a saved provider."""

    name: str
    dialect: ProviderDialect
    credential_source: ProviderCredentialSource
    api_mode: ProviderApiMode
    base_url: str | None
    api_key_ciphertext: str | None
    cached_models_json: list[Any] | None


class InvalidWorkspaceSettings(ValueError):
    """Saved workspace overrides cannot be applied."""

    def __init__(
        self, detail: str = "Saved workspace settings are invalid. Reset Settings."
    ) -> None:
        super().__init__(detail)


def settings_object(raw: object) -> Mapping[str, Any]:
    if not isinstance(raw, Mapping):
        raise InvalidWorkspaceSettings()
    return raw


def sanitize_overrides(raw: object) -> dict[str, Any]:
    overrides = settings_object(raw)
    values = {
        key: overrides[key] for key in WorkspaceSettingsPatch.model_fields if key in overrides
    }
    try:
        return WorkspaceSettingsPatch.model_validate(values).model_dump(exclude_none=True)
    except ValidationError:
        raise InvalidWorkspaceSettings() from None


def merge_settings(base: Settings, overrides: object) -> Settings:
    clean = sanitize_overrides(overrides)
    return base.model_copy(update=clean) if clean else base


def resolve_branch_gateway_credentials(settings: Settings) -> tuple[str, str]:
    """Return (host, token) from branch env vars or raise a clear configuration error."""
    if not settings.has_neon_ai_gateway:
        raise ValueError(
            "NEON_AI_GATEWAY_BASE_URL and NEON_AI_GATEWAY_TOKEN must be configured "
            "to use a branch-environment Neon AI Gateway provider"
        )
    if settings.neon_ai_gateway_base_url is None or settings.neon_ai_gateway_token is None:
        raise RuntimeError("Neon AI Gateway environment credentials must be configured")
    return (
        settings.neon_ai_gateway_base_url,
        settings.neon_ai_gateway_token.get_secret_value().strip(),
    )


def resolve_provider_credentials(
    settings: Settings,
    dialect: ProviderDialect,
    credential_source: ProviderCredentialSource,
    base_url: str | None,
    api_key: str | None,
) -> tuple[str | None, str | None]:
    """Resolve effective (base_url, api_key) honoring branch_env vs explicit credential mode."""
    if credential_source == "branch_env":
        if dialect != "neon_ai_gateway":
            raise ValueError("Only the neon_ai_gateway dialect supports branch_env credentials")
        return resolve_branch_gateway_credentials(settings)
    return base_url, api_key


def cached_models(provider: ProviderRow) -> list[ProviderModel]:
    return [ProviderModel.model_validate(model) for model in provider.cached_models_json or []]


def resolve_provider_role_config(
    settings: Settings,
    provider: ProviderRow,
    model_name: str,
    *,
    user_owned: bool = False,
    include_secret: bool = True,
    reasoning_effort: ReasoningEffort | None = None,
) -> RoleModelConfig:
    """Resolve one of a saved provider's models.

    A custom address is checked against private networks, which resolves its name.
    """
    base_url = provider.base_url
    if user_owned:
        # Name the official address. DSPy would otherwise send the user's key wherever the
        # server's environment points, such as OPENAI_BASE_URL.
        base_url = PROVIDER_DIALECTS[provider.dialect].default_base_url
    elif base_url:
        base_url = validate_endpoint_url(
            base_url, allow_private=settings.allow_private_llm_endpoints
        )
    api_key = None
    if (
        include_secret
        and provider.api_key_ciphertext
        and provider.credential_source != "branch_env"
    ):
        api_key = decrypt_secret(provider.api_key_ciphertext, settings)
    base_url, api_key = resolve_provider_credentials(
        settings, provider.dialect, provider.credential_source, base_url, api_key
    )
    dialect, api_mode, model = provider.dialect, provider.api_mode, model_name
    if dialect == "neon_ai_gateway":
        if not base_url:
            raise ValueError("Neon AI Gateway provider requires a base URL or branch environment")
        endpoints = next(
            (item.endpoints for item in cached_models(provider) if item.id == model_name), ()
        )
        model, api_mode, base_url = compile_gateway_route(base_url, model, api_mode, endpoints)
        dialect = None
    return RoleModelConfig(
        model=model,
        dialect=dialect,
        api_mode=api_mode,
        api_key=api_key or KEYLESS_API_KEY,
        base_url=base_url,
        provider_name=provider.name,
        reasoning_effort=reasoning_effort,
    )


def resolve_env_role_config(
    settings: Settings,
    role: WorkspaceModelRole,
    model_name: str | None = None,
    *,
    reasoning_effort: ReasoningEffort | None = None,
    allow_floating_expansion: bool = True,
    allow_sync_discovery: bool = True,
) -> RoleModelConfig:
    """Resolve a model named by the server's settings or by a thread."""
    name = model_name or getattr(settings, role)
    if uses_env_neon_gateway(settings, role):
        if settings.neon_ai_gateway_base_url is None or settings.neon_ai_gateway_token is None:
            raise RuntimeError("Neon AI Gateway environment credentials must be configured")
        host = settings.neon_ai_gateway_base_url
        token = settings.neon_ai_gateway_token.get_secret_value().strip()
        if role == "decision_model" and allow_floating_expansion and is_floating_jev_model(name):
            discovered = cached_gateway_decision_model(host)
            if not discovered and allow_sync_discovery:
                discovered = discover_gateway_decision_model_sync(host, token)
            name = discovered or name
        model, api_mode, base_url = compile_gateway_route(host, name)
        return RoleModelConfig(
            model=model,
            api_mode=api_mode,
            api_key=token,
            base_url=base_url,
            provider_name="Neon AI Gateway",
            reasoning_effort=reasoning_effort,
        )
    if role == "decision_model":
        # No key: DSPy reads TYPESAFE_API_KEY itself.
        return RoleModelConfig(model=name, reasoning_effort=reasoning_effort)
    api_mode: ProviderApiMode = "auto"
    api_key, base_url = settings.llm_api_key_value, settings.llm_base_url
    if base_url:
        api_key = api_key or KEYLESS_API_KEY
        if name.lower().startswith(("openai/", "openai:")):
            # OpenAI-compatible gateways reject Responses history, so multi-step RLM turns use
            # Chat. DSPy applies the model type to the slash form only.
            name, api_mode = f"openai/{name[7:]}", "chat"
    if name.startswith("vllm/"):
        name = f"vllm:{name[5:]}"  # DSPy has no slash form for vLLM.
    return RoleModelConfig(
        model=name,
        api_mode=api_mode,
        api_key=api_key,
        base_url=base_url,
        reasoning_effort=reasoning_effort,
    )


def settings_lm(
    settings: Settings, name: str, *, reasoning_effort: ReasoningEffort | None = None
) -> dspy.LM:
    """A chat model named by the server's settings or by a thread."""
    config = resolve_env_role_config(settings, "llm_model", name, reasoning_effort=reasoning_effort)
    return role_lm(config, settings=settings)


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
    config = resolve_env_role_config(
        settings, "decision_model", allow_sync_discovery=allow_sync_discovery
    )
    return role_lm(config, settings=settings, gate=True, allow_prompt_cache=False)


def is_valid_decision_model_name(model: str, *, allow_neon_gateway: bool = False) -> bool:
    """Return True if *model* is an allowed TypeSafe Jev decision model identifier."""
    cleaned = model.strip()
    if not is_neon_jev_model(cleaned):
        return False
    if allow_neon_gateway:
        return True
    lower = cleaned.lower()
    for prefix in ("typesafe:", "typesafe/"):
        if lower.startswith(prefix):
            lower = lower[len(prefix) :]
            break
    return not lower.startswith(("typesafeai-", "openjev", "typesafe-ai/"))


_GATEWAY_ALLOWED_COLON_PREFIXES = frozenset(
    {
        NEON_ANTHROPIC_PROVIDER,
        NEON_RESPONSES_PROVIDER,
        NEON_CHAT_PROVIDER,
        "anthropic",
        "openai",
        "openai-chat",
        "gemini",
    }
)
_NON_DIRECT_DIALECTS = frozenset({"typesafe", "neon_ai_gateway", "openai_compatible"})


def _canonical_env_provider(settings: Settings, role: WorkspaceModelRole, model: str) -> str | None:
    config = resolve_env_role_config(
        settings, role, model, allow_floating_expansion=False, allow_sync_discovery=False
    )
    route = resolve_lm15_route(config.model)
    if route is None or not route.model.strip():
        return None
    return route.provider.removesuffix("-chat")


def env_model_dialect(
    settings: Settings, role: WorkspaceModelRole, model: str
) -> ProviderDialect | None:
    """Identify the provider dialect for an environment model, or None when generic."""
    if uses_env_neon_gateway(settings, role):
        return "neon_ai_gateway"
    if (settings.llm_base_url or "").strip():
        return "openai_compatible"
    cleaned = model.strip()
    if "/" in cleaned or ":" in cleaned:
        prefix = re.split(r"[/:]", cleaned, maxsplit=1)[0].lower()
        if prefix == "openai-chat":
            return "openai"
        if prefix in PROVIDER_DIALECTS and prefix not in _NON_DIRECT_DIALECTS:
            return prefix
    provider = _canonical_env_provider(settings, role, cleaned)
    if provider in PROVIDER_DIALECTS and provider not in _NON_DIRECT_DIALECTS:
        return provider
    return None


def _validate_env_decision_model(base: Settings, cleaned: str) -> None:
    uses_gateway = uses_env_neon_gateway(base, "decision_model")
    if cleaned.startswith("typesafe:") and is_valid_decision_model_name(
        cleaned, allow_neon_gateway=uses_gateway
    ):
        return
    if uses_gateway and is_valid_decision_model_name(cleaned, allow_neon_gateway=True):
        return
    raise ValueError("Select a compatible TypeSafe Jev decision model")


def _validate_gateway_chat_model(base: Settings, cleaned: str) -> None:
    if ":" in cleaned:
        prefix = cleaned.partition(":")[0].lower()
        if prefix not in _GATEWAY_ALLOWED_COLON_PREFIXES:
            raise ValueError("Select a compatible Neon AI Gateway chat model")
    if base.neon_ai_gateway_base_url is None:
        raise RuntimeError("Neon AI Gateway base URL must be configured")
    route_model, _, _ = compile_gateway_route(base.neon_ai_gateway_base_url, cleaned)
    if resolve_lm15_route(route_model) is None:
        raise ValueError("Select a compatible Neon AI Gateway chat model")


def _validate_direct_or_custom_chat_model(
    base: Settings, role: WorkspaceModelRole, cleaned: str
) -> None:
    provider = _canonical_env_provider(base, role, cleaned)
    if provider is None:
        raise ValueError("Select a supported model for the configured environment route")
    if (base.llm_base_url or "").strip():
        base_providers = {
            item
            for r in ("llm_model", "sub_llm_model")
            if (item := _canonical_env_provider(base, r, getattr(base, r))) is not None
        }
        if provider not in (base_providers | {"openai", "vllm", "ollama"}):
            raise ValueError(
                f"Model provider '{provider}' is not compatible with the configured endpoint"
            )
        return
    expected = _canonical_env_provider(base, role, getattr(base, role))
    if expected is not None and provider != expected:
        raise ValueError(
            f"Model provider '{provider}' does not match the configured '{expected}' route"
        )


def validate_env_model(base: Settings, role: WorkspaceModelRole, selection: str) -> None:
    """Validate that an environment model matches *role* and *base*'s configured route."""
    cleaned = selection.strip()
    if (
        not cleaned
        or any(ch.isspace() for ch in cleaned)
        or not cleaned.isprintable()
        or cleaned.startswith("provider/")
    ):
        raise ValueError("Select a valid model identifier")
    if role == "decision_model":
        _validate_env_decision_model(base, cleaned)
        return
    if is_neon_jev_model(cleaned) or cleaned.lower().startswith(("typesafe:", "typesafe/")):
        raise ValueError("Select a chat model. TypeSafe models only make decisions")
    if uses_env_neon_gateway(base, role):
        _validate_gateway_chat_model(base, cleaned)
        return
    _validate_direct_or_custom_chat_model(base, role, cleaned)
