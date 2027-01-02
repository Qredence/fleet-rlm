"""Resolve workspace model choices for chat, memory and evaluation."""

import asyncio
import os
import re
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Literal, cast
from urllib.parse import urlsplit
from uuid import UUID

import dspy
from pydantic import BaseModel

from fleet_rlm.config import (
    ProviderDialect,
    ReasoningEffort,
    Settings,
)
from fleet_rlm.db import models as db_models
from fleet_rlm.db import providers
from fleet_rlm.llm import catalog, factory, gateway, resolution
from fleet_rlm.llm.resolution import merge_settings
from fleet_rlm.runtime import Runtime


async def effective_settings(runtime: Runtime, snapshot: object = None) -> Settings:
    overrides = (
        await providers.get_workspace_settings_overrides(runtime.sessionmaker)
        if snapshot is None
        else resolution.settings_object(snapshot)
    )
    return merge_settings(runtime.settings, overrides)


class UnavailableThreadModelError(resolution.InvalidWorkspaceSettings):
    """A thread's saved model override is no longer available on the current route."""


type ChatModelRole = Literal["llm_model", "sub_llm_model"]
type _RegisteredModel = tuple[db_models.LLMProvider, str]


async def _gateway_chat_models(settings: Settings, role: ChatModelRole) -> tuple[str, ...] | None:
    if not gateway.uses_env_neon_gateway(settings, role):
        return None
    host, token = resolution.resolve_branch_gateway_credentials(settings)
    models = gateway.cached_gateway_chat_models(host)
    if models is not None:
        return models
    try:
        await catalog.list_models("neon_ai_gateway", host, token)
    except catalog.ProviderProbeError as error:
        raise ModelDiscoveryError("Could not load Neon AI Gateway models. Please retry.") from error
    # Successful discovery records routes, including endpoints that cannot be inferred by name.
    return gateway.cached_gateway_chat_models(host) or ()


def _listed_gateway_model(
    settings: Settings, role: ChatModelRole, name: str, models: tuple[str, ...]
) -> bool:
    if name in models:
        return True
    config = resolution.resolve_env_role_config(settings, role, name)
    route = factory.resolve_lm15_route(config.model)
    return route is not None and route.model in models


async def ensure_usable_env_override(settings: Settings, override: str) -> None:
    """Check a saved thread pin independently of the current role defaults."""
    try:
        resolution.validate_env_model(settings, "llm_model", override)
        gateway_models = await _gateway_chat_models(settings, "llm_model")
        if gateway_models is not None and not _listed_gateway_model(
            settings, "llm_model", override, gateway_models
        ):
            raise ValueError("Gateway model is no longer listed")
    except ValueError:
        raise UnavailableThreadModelError(
            "This thread's model is no longer available. "
            "Reset it to Default model or choose another model."
        ) from None


async def _usable_override(
    runtime: Runtime, override: str | None
) -> tuple[str | None, _RegisteredModel | None]:
    """Keep the saved provider row for the turn, or fall back if it was deleted."""
    if override is None:
        return None, None
    if not override.startswith("provider/"):
        await ensure_usable_env_override(runtime.settings, override)
        return override, None
    provider_id, name = registered_model_reference(override)
    if (provider := await providers.get_llm_provider(runtime.sessionmaker, provider_id)) is None:
        return None, None
    return override, (provider, name)


@asynccontextmanager
async def _closing_owned(
    lm: dspy.BaseLM, owned: bool, owned_lms: factory.OwnedLMs | None
) -> AsyncGenerator[None]:
    """Close a request-owned LM on exit unless an orphaned worker still needs it."""
    if owned and owned_lms is not None:
        owned_lms.track(lm)
    try:
        yield
    finally:
        if owned and (owned_lms is None or not owned_lms.is_deferred(lm)):
            await factory.close_lm(lm)


_SHARED = {"llm_model": "lm", "sub_llm_model": "sub_lm", "decision_model": "decision_lm"}


def registered_model_reference(selected: str) -> tuple[UUID, str]:
    parsed = factory.parse_provider_model(selected)
    if parsed is None:
        raise ValueError("Select a valid provider and model")
    return parsed


async def _registered_model(runtime: Runtime, selected: str) -> _RegisteredModel:
    provider_id, name = registered_model_reference(selected)
    provider = await providers.get_llm_provider(runtime.sessionmaker, provider_id)
    if provider is None:
        raise ValueError("Selected provider or model is unavailable")
    return provider, name


async def _provider_config(
    effective: Settings,
    provider: db_models.LLMProvider,
    name: str,
    *,
    include_secret: bool = True,
) -> factory.RoleModelConfig:
    # In a thread because checking a custom address resolves its name.
    return await asyncio.to_thread(
        resolution.resolve_provider_role_config,
        effective,
        provider,
        name,
        include_secret=include_secret,
    )


async def _role_model(
    runtime: Runtime,
    effective: Settings,
    role: gateway.WorkspaceModelRole,
    override: str | None = None,
    effort: ReasoningEffort | None = None,
    *,
    registered: _RegisteredModel | None = None,
    preference: dict | None = None,
) -> tuple[dspy.BaseLM, bool, str | None]:
    """A role's model, whether this request must close it, and its registered label."""
    selected = override or getattr(effective, role)
    gate = role == "decision_model"
    if selected.startswith("provider/"):
        try:
            provider, name = registered or await _registered_model(runtime, selected)
            config = await _provider_config(effective, provider, name)
        except ValueError as error:
            if preference:
                raise resolution.InvalidWorkspaceSettings(str(error)) from error
            raise
        if preference and preference.get("model") == selected:
            efforts = _cached_efforts(provider, name)
            if not efforts:
                _, efforts = await _chat_details(effective, config, name, efforts)
            if effort := applied_effort(selected, efforts, preference):
                config = config.model_copy(update={"reasoning_effort": effort})
        lm = factory.role_lm(config, settings=effective, gate=gate, allow_prompt_cache=not gate)
        return lm, True, f"{provider.name} · {name}"
    if override is None and selected == getattr(runtime.settings, role):
        # The model the server started with. A copy shares its pool, which stays the runtime's.
        shared = getattr(runtime, _SHARED[role])
        return (shared.copy(reasoning_effort=effort) if effort else shared), False, None
    if gate:
        # In a thread because a floating name may have to be looked up.
        lm = await asyncio.to_thread(resolution.resolve_decision_lm, effective)
        return lm, not factory.is_ambient_lm(lm), None
    return resolution.settings_lm(effective, selected, reasoning_effort=effort), True, None


@asynccontextmanager
async def open_chat_model(
    runtime: Runtime,
    effective: Settings,
    override: str | None,
    preference: dict | None = None,
    *,
    owned_lms: factory.OwnedLMs | None = None,
) -> AsyncGenerator[tuple[dspy.BaseLM, str]]:
    override, registered = await _usable_override(runtime, override)
    selected = override or effective.llm_model
    effort = None
    if preference and not selected.startswith("provider/"):
        model = await primary_chat_model(runtime, effective, override)
        effort = applied_effort(model.id, model.efforts, preference)
    lm, owned, label = await _role_model(
        runtime,
        effective,
        "llm_model",
        override,
        effort,
        registered=registered,
        preference=preference,
    )
    if label is None:
        gateway_url = (
            effective.neon_ai_gateway_base_url
            if gateway.uses_env_neon_gateway(effective, "llm_model")
            else None
        )
        host = urlsplit(effective.llm_base_url or gateway_url or "").hostname
        label = f"{host or 'workspace provider'} · {selected}"
    async with _closing_owned(lm, owned, owned_lms):
        yield lm, label


@asynccontextmanager
async def open_sub_lm(
    runtime: Runtime,
    effective: Settings,
    *,
    owned_lms: factory.OwnedLMs | None = None,
) -> AsyncGenerator[dspy.BaseLM]:
    lm, owned, _ = await _role_model(runtime, effective, "sub_llm_model")
    async with _closing_owned(lm, owned, owned_lms):
        yield lm


@asynccontextmanager
async def open_decision_lm(runtime: Runtime, effective: Settings) -> AsyncGenerator[dspy.BaseLM]:
    lm, owned, _ = await _role_model(runtime, effective, "decision_model")
    async with _closing_owned(lm, owned, None):
        yield lm


class ModelDiscoveryError(RuntimeError):
    """The configured catalog could not be reached."""


class CatalogModel(BaseModel):
    id: str
    label: str


class ChatModel(CatalogModel):
    efforts: tuple[str, ...] = ()
    effort: ReasoningEffort | None = None


def chat_model_label(name: str) -> str:
    label = "GPT-" + name[4:] if name.startswith("gpt-") else name
    return re.sub(r"-(luna|sol|astra|terra)$", lambda match: " " + match[1].title(), label)


_STANDARD_EFFORTS: tuple[str, ...] = ("low", "medium", "high")


def _provider_base_url(lm: dspy.LM, provider: str) -> str:
    explicit = lm.kwargs.get("api_base") or lm.kwargs.get("base_url")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    prefix = (
        lm.model.split("/", 1)[0].split(":", 1)[0]
        if "/" in lm.model or ":" in lm.model
        else provider
    ).upper()
    for suffix in ("_API_BASE", "_BASE_URL"):
        env_url = os.environ.get(f"{prefix}{suffix}", "").strip()
        if env_url:
            return env_url
    return ""


def _direct_route(lm: dspy.LM, fallback_name: str) -> tuple[str, bool]:
    """Return DSPy's wire model name and whether the LM targets a direct provider endpoint."""
    route = factory.resolve_lm15_route(lm.model)
    if route is None:
        return fallback_name, False
    if route.provider in gateway.NEON_GATEWAY_PROVIDERS:
        return route.model, True
    provider = route.provider.removesuffix("-chat")
    spec = factory.PROVIDER_DIALECTS.get(cast(ProviderDialect, provider))
    if spec is None or not isinstance(lm.engine, str) or lm.engine == "litellm":
        return route.model, False
    base = _provider_base_url(lm, provider)
    direct = not base or base.rstrip("/") == spec.default_base_url
    return route.model, direct


def _supports_reasoning(lm: dspy.LM) -> bool:
    try:
        return bool(lm.supports_reasoning)
    except dspy.DSPyError, ImportError:
        return False


def _cached_efforts(provider: db_models.LLMProvider, name: str) -> tuple[str, ...]:
    return next(
        (model.efforts for model in resolution.cached_models(provider) if model.id == name), ()
    )


async def _chat_details(
    effective: Settings, config: factory.RoleModelConfig, name: str, efforts: tuple[str, ...]
) -> tuple[str, tuple[str, ...]]:
    lm = factory.role_lm(config, settings=effective)
    async with _closing_owned(lm, True, None):
        name, direct = _direct_route(lm, name)
        if direct and not efforts and await asyncio.to_thread(_supports_reasoning, lm):
            efforts = _STANDARD_EFFORTS
    return name, efforts


async def primary_chat_model(
    runtime: Runtime,
    effective: Settings,
    override: str | None,
    *,
    fallback_deleted_provider: bool = False,
) -> ChatModel:
    registered = None
    if fallback_deleted_provider:
        try:
            override, registered = await _usable_override(runtime, override)
        except ValueError as error:
            raise resolution.InvalidWorkspaceSettings(str(error)) from error
    selected = override or effective.llm_model
    efforts: tuple[str, ...] = ()
    if selected.startswith("provider/"):
        try:
            provider, name = registered or await _registered_model(runtime, selected)
            config = await _provider_config(effective, provider, name, include_secret=False)
        except ValueError as error:
            raise resolution.InvalidWorkspaceSettings(str(error)) from error
        efforts = _cached_efforts(provider, name)
    else:
        name = re.split(r"[/:]", selected, maxsplit=1)[-1]
        config = resolution.resolve_env_role_config(effective, "llm_model", selected)
    name, efforts = await _chat_details(effective, config, name, efforts)
    return ChatModel(id=selected, label=chat_model_label(name), efforts=efforts)


def applied_effort(
    model_id: str, efforts: tuple[str, ...], preference: dict | None
) -> ReasoningEffort | None:
    if preference and preference.get("model") == model_id and preference.get("effort") in efforts:
        return cast(ReasoningEffort, preference["effort"])
    return None
