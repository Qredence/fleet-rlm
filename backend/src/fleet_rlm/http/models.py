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
from fastapi import HTTPException
from pydantic import BaseModel

from fleet_rlm import db as store
from fleet_rlm import llm
from fleet_rlm.accounts import Account
from fleet_rlm.config import (
    ExecTimeoutSeconds,
    HistoryMaxChars,
    HistoryMaxTurns,
    ProviderDialect,
    ReasoningEffort,
    RlmMaxDepth,
    RlmMaxIters,
    RlmMaxLlmCalls,
    RlmMaxOutputChars,
    Settings,
)
from fleet_rlm.llm import merge_settings
from fleet_rlm.runtime import Runtime


class WorkspaceSettingsFields(BaseModel):
    # Empty for a user who has not chosen one yet.
    llm_model: str
    sub_llm_model: str
    decision_model: str
    rlm_max_iters: RlmMaxIters
    rlm_max_llm_calls: RlmMaxLlmCalls
    rlm_max_depth: RlmMaxDepth
    rlm_max_output_chars: RlmMaxOutputChars
    history_max_turns: HistoryMaxTurns
    history_max_chars: HistoryMaxChars
    daytona_exec_timeout_seconds: ExecTimeoutSeconds


class CatalogModel(BaseModel):
    id: str
    label: str


class ChatModel(CatalogModel):
    efforts: tuple[str, ...] = ()
    effort: ReasoningEffort | None = None


def settings_fields(settings: Settings) -> WorkspaceSettingsFields:
    return WorkspaceSettingsFields.model_validate(settings, from_attributes=True)


async def effective_settings(
    runtime: Runtime, account: Account, snapshot: object = None
) -> Settings:
    """Apply the overrides pinned at admission, or the current ones without a pin.

    A user with their own keys gets their own models and none of the server's keys.
    """
    if snapshot is None:
        overrides = await store.get_workspace_settings_overrides(runtime.sessionmaker)
        effective = merge_settings(runtime.settings, overrides)
        return account.scope(effective.model_copy(update=account.models))
    overrides = llm.settings_object(snapshot)
    empty_models = {
        role: ""
        for role in account.models
        if account.owner is not None and overrides.get(role) == ""
    }
    effective = merge_settings(
        runtime.settings, {k: v for k, v in overrides.items() if k not in empty_models}
    )
    return account.scope(effective.model_copy(update=empty_models))


class UnavailableThreadModelError(llm.InvalidWorkspaceSettings):
    """A thread's saved model override is no longer available on the current route."""


def env_chat_model_label(selected: str) -> str:
    return chat_model_label(re.split(r"[/:]", selected, maxsplit=1)[-1])


type ChatModelRole = Literal["llm_model", "sub_llm_model"]


async def _gateway_chat_models(settings: Settings, role: ChatModelRole) -> tuple[str, ...] | None:
    if not llm.uses_env_neon_gateway(settings, role):
        return None
    host, token = llm.resolve_branch_gateway_credentials(settings)
    models = llm.cached_gateway_chat_models(host)
    if models is not None:
        return models
    try:
        await llm.list_models("neon_ai_gateway", host, token)
    except llm.ProviderProbeError as error:
        raise HTTPException(503, "Could not load Neon AI Gateway models. Please retry.") from error
    # Successful discovery records routes, including endpoints that cannot be inferred by name.
    return llm.cached_gateway_chat_models(host) or ()


def _listed_gateway_model(
    settings: Settings, role: ChatModelRole, name: str, models: tuple[str, ...]
) -> bool:
    if name in models:
        return True
    config = llm.resolve_env_role_config(settings, role, name)
    route = llm.resolve_lm15_route(config.model)
    return route is not None and route.model in models


async def env_chat_models(
    base: Settings, effective: Settings, role: ChatModelRole
) -> list[tuple[str, str, ProviderDialect | None]]:
    """List configured and discovered environment models compatible with the selected role."""
    gateway_models = await _gateway_chat_models(effective, role)
    candidates = dict.fromkeys(
        (
            effective.llm_model,
            effective.sub_llm_model,
            base.llm_model,
            base.sub_llm_model,
            *(gateway_models or ()),
        )
    )
    provider = "Environment" if gateway_models is None else "Neon AI Gateway"
    entries: list[tuple[str, str, ProviderDialect | None]] = []
    for name in candidates:
        try:
            llm.validate_env_model(base, role, name)
        except ValueError:
            continue
        if gateway_models is None or _listed_gateway_model(effective, role, name, gateway_models):
            entries.append((name, provider, llm.env_model_dialect(effective, role, name)))
    return entries


async def ensure_usable_env_override(settings: Settings, override: str) -> None:
    """Check a saved thread pin independently of the current role defaults."""
    try:
        llm.validate_env_model(settings, "llm_model", override)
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


async def _usable_override(runtime: Runtime, account: Account, override: str | None) -> str | None:
    """Drop a deleted provider override, or reject an unavailable environment override."""
    if override is None:
        return None
    if not override.startswith("provider/"):
        if account.owner is not None:
            return None
        await ensure_usable_env_override(runtime.settings, override)
        return override
    provider_id, _ = registered_model_reference(override)
    if await store.get_llm_provider(runtime.sessionmaker, provider_id, owner=account.owner) is None:
        return None
    return override


@asynccontextmanager
async def _closing_owned(
    lm: dspy.BaseLM, owned: bool, owned_lms: llm.OwnedLMs | None
) -> AsyncGenerator[None]:
    """Close a request-owned LM on exit unless an orphaned worker still needs it."""
    if owned and owned_lms is not None:
        owned_lms.track(lm)
    try:
        yield
    finally:
        if owned and (owned_lms is None or not owned_lms.is_deferred(lm)):
            await llm.close_lm(lm)


_SHARED = {"llm_model": "lm", "sub_llm_model": "sub_lm", "decision_model": "decision_lm"}


def registered_model_reference(selected: str) -> tuple[UUID, str]:
    parsed = llm.parse_provider_model(selected)
    if parsed is None:
        raise ValueError("Select a valid provider and model")
    return parsed


async def _registered_model(
    runtime: Runtime, account: Account, selected: str
) -> tuple[store.LLMProvider, str]:
    provider_id, name = registered_model_reference(selected)
    provider = await store.get_llm_provider(runtime.sessionmaker, provider_id, owner=account.owner)
    if provider is None:
        raise ValueError("Selected provider or model is unavailable")
    return provider, name


async def _provider_config(
    account: Account,
    effective: Settings,
    provider: store.LLMProvider,
    name: str,
    *,
    include_secret: bool = True,
    reasoning_effort: ReasoningEffort | None = None,
) -> llm.RoleModelConfig:
    # In a thread because checking a custom address resolves its name.
    return await asyncio.to_thread(
        llm.resolve_provider_role_config,
        effective,
        provider,
        name,
        user_owned=account.owner is not None,
        include_secret=include_secret,
        reasoning_effort=reasoning_effort,
    )


async def _role_model(
    runtime: Runtime,
    account: Account,
    effective: Settings,
    role: llm.WorkspaceModelRole,
    override: str | None = None,
    effort: ReasoningEffort | None = None,
) -> tuple[dspy.BaseLM, bool, str | None]:
    """A role's model, whether this request must close it, and its saved provider's name."""
    selected = override or getattr(effective, role)
    account.require_own_model(selected)
    gate = role == "decision_model"
    if selected.startswith("provider/"):
        provider, name = await _registered_model(runtime, account, selected)
        config = await _provider_config(account, effective, provider, name, reasoning_effort=effort)
        lm = llm.role_lm(config, settings=effective, gate=gate, allow_prompt_cache=not gate)
        return lm, True, provider.name
    if override is None and selected == getattr(runtime.settings, role):
        # The model the server started with. A copy shares its pool, which stays the runtime's.
        shared = getattr(runtime, _SHARED[role])
        return (shared.copy(reasoning_effort=effort) if effort else shared), False, None
    if gate:
        # In a thread because a floating name may have to be looked up.
        lm = await asyncio.to_thread(llm.resolve_decision_lm, effective)
        return lm, not llm.is_ambient_lm(lm), None
    return llm.settings_lm(effective, selected, reasoning_effort=effort), True, None


@asynccontextmanager
async def open_chat_model(
    runtime: Runtime,
    account: Account,
    effective: Settings,
    override: str | None,
    preference: dict | None = None,
    *,
    owned_lms: llm.OwnedLMs | None = None,
) -> AsyncGenerator[tuple[dspy.BaseLM, str]]:
    override = await _usable_override(runtime, account, override)
    selected = override or effective.llm_model
    effort = (
        applied_effort(await primary_chat_model(runtime, account, effective, override), preference)
        if preference
        else None
    )
    lm, owned, provider = await _role_model(
        runtime, account, effective, "llm_model", override, effort
    )
    if provider:
        label = f"{provider} · {registered_model_reference(selected)[1]}"
    else:
        gateway_url = (
            effective.neon_ai_gateway_base_url
            if llm.uses_env_neon_gateway(effective, "llm_model")
            else None
        )
        host = urlsplit(effective.llm_base_url or gateway_url or "").hostname
        label = f"{host or 'workspace provider'} · {selected}"
    async with _closing_owned(lm, owned, owned_lms):
        yield lm, label


@asynccontextmanager
async def open_sub_lm(
    runtime: Runtime,
    account: Account,
    effective: Settings,
    *,
    owned_lms: llm.OwnedLMs | None = None,
) -> AsyncGenerator[dspy.BaseLM]:
    lm, owned, _ = await _role_model(runtime, account, effective, "sub_llm_model")
    async with _closing_owned(lm, owned, owned_lms):
        yield lm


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
    route = llm.resolve_lm15_route(lm.model)
    if route is None:
        return fallback_name, False
    if route.provider in llm.NEON_GATEWAY_PROVIDERS:
        return route.model, True
    provider = route.provider.removesuffix("-chat")
    spec = llm.PROVIDER_DIALECTS.get(cast(ProviderDialect, provider))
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


async def primary_chat_model(
    runtime: Runtime,
    account: Account,
    effective: Settings,
    override: str | None,
    *,
    fallback_deleted_provider: bool = False,
) -> ChatModel:
    if fallback_deleted_provider:
        try:
            override = await _usable_override(runtime, account, override)
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
    selected = override or effective.llm_model
    account.require_own_model(selected)
    efforts: tuple[str, ...] = ()
    if selected.startswith("provider/"):
        try:
            provider, name = await _registered_model(runtime, account, selected)
            config = await _provider_config(
                account, effective, provider, name, include_secret=False
            )
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
        efforts = next((m.efforts for m in llm.cached_models(provider) if m.id == name), ())
    else:
        name = re.split(r"[/:]", selected, maxsplit=1)[-1]
        config = llm.resolve_env_role_config(effective, "llm_model", selected)
    lm = llm.role_lm(config, settings=effective)
    try:
        name, direct = _direct_route(lm, name)
        if direct and not efforts and await asyncio.to_thread(_supports_reasoning, lm):
            efforts = _STANDARD_EFFORTS
    finally:
        await llm.close_lm(lm)
    return ChatModel(id=selected, label=chat_model_label(name), efforts=efforts)


def applied_effort(model: ChatModel, preference: dict | None) -> ReasoningEffort | None:
    if (
        preference
        and preference.get("model") == model.id
        and preference.get("effort") in model.efforts
    ):
        return cast(ReasoningEffort, preference["effort"])
    return None


def _ensure_provider_chat_model(provider: store.LLMProvider, name: str) -> None:
    if provider.dialect == "typesafe":
        raise ValueError("Select a chat model. TypeSafe models only make decisions")
    if provider.dialect == "neon_ai_gateway":
        cached_role = next(
            (item.role for item in llm.cached_models(provider) if item.id == name), None
        )
        if cached_role == "decision" or llm.is_neon_jev_model(name):
            raise ValueError("Select a chat model. TypeSafe models only make decisions")


async def validate_workspace_model(
    runtime: Runtime, account: Account, role: llm.WorkspaceModelRole, selection: str
) -> None:
    """Validate a workspace Settings model override for *role*."""
    account.require_own_model(selection)
    if role == "decision_model":
        await validate_decision_model(runtime, account, selection)
        return
    if selection.startswith("provider/"):
        provider, name = await _registered_model(runtime, account, selection)
        _ensure_provider_chat_model(provider, name)
        return
    llm.validate_env_model(runtime.settings, role, selection)


async def validate_chat_model(
    runtime: Runtime,
    account: Account,
    selection: str,
    *,
    effective: Settings | None = None,
) -> None:
    """Validate a thread chat model pick against registered providers or listed env chat models."""
    account.require_own_model(selection)
    if selection.startswith("provider/"):
        provider, name = await _registered_model(runtime, account, selection)
        _ensure_provider_chat_model(provider, name)
        return
    llm.validate_env_model(runtime.settings, "llm_model", selection)
    resolved = effective if effective is not None else await effective_settings(runtime, account)
    entries = await env_chat_models(runtime.settings, resolved, "llm_model")
    if all(selection != name for name, _, _ in entries):
        raise ValueError("Select a chat model from the available model list")


async def validate_decision_model(runtime: Runtime, account: Account, selection: str) -> None:
    account.require_own_model(selection)
    if selection.startswith("provider/"):
        provider, model = await _registered_model(runtime, account, selection)
        if provider.dialect == "typesafe" and llm.is_valid_decision_model_name(model):
            return
        if provider.dialect == "neon_ai_gateway" and llm.is_valid_decision_model_name(
            model, allow_neon_gateway=True
        ):
            return
        raise ValueError("Select a compatible TypeSafe Jev decision model")
    uses_gateway = llm.uses_env_neon_gateway(runtime.settings, "decision_model")
    if selection.startswith("typesafe:") and llm.is_valid_decision_model_name(
        selection, allow_neon_gateway=uses_gateway
    ):
        return
    if uses_gateway and llm.is_valid_decision_model_name(selection, allow_neon_gateway=True):
        return
    raise ValueError("Select a compatible TypeSafe Jev decision model")


@asynccontextmanager
async def open_decision_lm(
    runtime: Runtime, account: Account, effective: Settings
) -> AsyncGenerator[dspy.BaseLM]:
    lm, owned, _ = await _role_model(runtime, account, effective, "decision_model")
    async with _closing_owned(lm, owned, None):
        yield lm
