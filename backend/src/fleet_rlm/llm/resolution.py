"""Pure model and workspace-settings resolution shared across API, CLI, and optimizer."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ..config import (
    ProviderApiMode,
    ProviderCredentialSource,
    ProviderDialect,
    ReasoningEffort,
    Settings,
)
from .catalog import ProviderModel
from .factory import KEYLESS_API_KEY, RoleModelConfig, resolve_env_gateway_route
from .gateway import (
    WorkspaceModelRole,
    compile_gateway_route,
    is_neon_jev_model,
)

EDITABLE_SETTINGS_FIELDS = frozenset(
    {
        "llm_model",
        "sub_llm_model",
        "decision_model",
        "rlm_max_iters",
        "rlm_max_llm_calls",
        "rlm_max_depth",
        "rlm_max_output_chars",
        "history_max_turns",
        "history_max_chars",
        "daytona_exec_timeout_seconds",
    }
)


@dataclass(frozen=True, slots=True)
class ProviderSpec:
    """Pure, DB-free projection of a registered provider row."""

    name: str
    dialect: ProviderDialect
    credential_source: ProviderCredentialSource = "explicit"
    api_mode: ProviderApiMode = "auto"
    base_url: str | None = None
    api_key: str | None = None
    cached_models: tuple[ProviderModel, ...] = ()


def sanitize_overrides(raw: Mapping[str, Any]) -> dict[str, Any]:
    return {
        key: value
        for key, value in raw.items()
        if key in EDITABLE_SETTINGS_FIELDS and value is not None
    }


def merge_settings(base: Settings, overrides: Mapping[str, Any]) -> Settings:
    clean = sanitize_overrides(overrides)
    return base.model_copy(update=clean) if clean else base


def resolve_branch_gateway_credentials(settings: Settings) -> tuple[str, str]:
    """Return (host, token) from branch env vars or raise a clear configuration error."""
    if not settings.has_neon_ai_gateway:
        raise ValueError(
            "NEON_AI_GATEWAY_BASE_URL and NEON_AI_GATEWAY_TOKEN must be configured "
            "to use a branch-environment Neon AI Gateway provider"
        )
    assert settings.neon_ai_gateway_base_url is not None
    assert settings.neon_ai_gateway_token is not None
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


def _cached_endpoints(models: tuple[ProviderModel, ...], model_name: str) -> tuple[str, ...]:
    for item in models:
        if item.id == model_name:
            return item.endpoints
    return ()


def resolve_provider_role_config(
    settings: Settings,
    provider: ProviderSpec,
    model_name: str,
    *,
    reasoning_effort: ReasoningEffort | None = None,
    timeout: float | None = None,
) -> RoleModelConfig:
    """Resolve a registered provider + model into a concrete RoleModelConfig for build_dspy_lm."""
    base_url, api_key = resolve_provider_credentials(
        settings,
        provider.dialect,
        provider.credential_source,
        provider.base_url,
        provider.api_key,
    )
    if provider.dialect == "neon_ai_gateway":
        if not base_url:
            raise ValueError("Neon AI Gateway provider requires a base URL or branch environment")
        endpoints = _cached_endpoints(provider.cached_models, model_name)
        route_model, resolved_mode, compiled_base = compile_gateway_route(
            base_url, model_name, provider.api_mode, endpoints
        )
        return RoleModelConfig(
            model=route_model,
            dialect=None,
            api_mode=resolved_mode,
            api_key=api_key or KEYLESS_API_KEY,
            base_url=compiled_base,
            provider_name=provider.name,
            timeout=timeout,
            reasoning_effort=reasoning_effort,
        )
    return RoleModelConfig(
        model=model_name,
        dialect=provider.dialect,
        api_mode=provider.api_mode,
        api_key=api_key or KEYLESS_API_KEY,
        base_url=base_url,
        provider_name=provider.name,
        timeout=timeout,
        reasoning_effort=reasoning_effort,
    )


def resolve_env_role_config(
    settings: Settings,
    role: WorkspaceModelRole,
    model_name: str | None = None,
    *,
    reasoning_effort: ReasoningEffort | None = None,
    allow_floating_expansion: bool = True,
) -> RoleModelConfig | None:
    """Compile an env-bound Neon AI Gateway RoleModelConfig, or return None for standard env LMs."""
    route = resolve_env_gateway_route(
        settings, role, model_name, allow_floating_expansion=allow_floating_expansion
    )
    if route is None:
        return None
    route_model, resolved_mode, compiled_base, token = route
    return RoleModelConfig(
        model=route_model,
        dialect=None,
        api_mode=resolved_mode,
        api_key=token,
        base_url=compiled_base,
        provider_name="Neon AI Gateway",
        reasoning_effort=reasoning_effort,
    )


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
