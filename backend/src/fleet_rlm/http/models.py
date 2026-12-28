"""Resolve workspace model choices for chat, memory and evaluation."""

import asyncio
import os
import re
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Annotated, Any, cast
from urllib.parse import urlsplit
from uuid import UUID

import dspy
from fastapi import HTTPException
from pydantic import BaseModel, StringConstraints

from .. import db as store
from .. import llm
from ..config import (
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
from ..llm import merge_settings
from ..runtime import Runtime

ModelName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class WorkspaceSettingsFields(BaseModel):
    llm_model: ModelName
    sub_llm_model: ModelName
    decision_model: ModelName
    rlm_max_iters: RlmMaxIters
    rlm_max_llm_calls: RlmMaxLlmCalls
    rlm_max_depth: RlmMaxDepth
    rlm_max_output_chars: RlmMaxOutputChars
    history_max_turns: HistoryMaxTurns
    history_max_chars: HistoryMaxChars
    daytona_exec_timeout_seconds: ExecTimeoutSeconds


class WorkspaceSettingsPatch(BaseModel, extra="forbid"):
    """Fields to override. Null removes an override."""

    llm_model: ModelName | None = None
    sub_llm_model: ModelName | None = None
    decision_model: ModelName | None = None
    rlm_max_iters: RlmMaxIters | None = None
    rlm_max_llm_calls: RlmMaxLlmCalls | None = None
    rlm_max_depth: RlmMaxDepth | None = None
    rlm_max_output_chars: RlmMaxOutputChars | None = None
    history_max_turns: HistoryMaxTurns | None = None
    history_max_chars: HistoryMaxChars | None = None
    daytona_exec_timeout_seconds: ExecTimeoutSeconds | None = None


class CatalogModel(BaseModel):
    id: str
    label: str


class ChatModel(CatalogModel):
    efforts: tuple[str, ...] = ()
    effort: ReasoningEffort | None = None


def settings_fields(settings: Settings) -> WorkspaceSettingsFields:
    return WorkspaceSettingsFields.model_validate(settings, from_attributes=True)


async def effective_settings(runtime: Runtime, snapshot: dict | None = None) -> Settings:
    """Apply the overrides pinned at admission, or the current ones without a pin."""
    if snapshot is None:
        snapshot = await store.get_workspace_settings_overrides(runtime.sessionmaker)
    return merge_settings(runtime.settings, snapshot)


async def _fallback_deleted_override(runtime: Runtime, override: str | None) -> str | None:
    if override is None or not override.startswith("provider/"):
        return override
    parsed = llm.parse_provider_model(override)
    if parsed is None:
        return override
    provider_id, _ = parsed
    if await store.get_llm_provider(runtime.sessionmaker, provider_id) is None:
        return None
    return override


async def _resolve_chat_model(
    runtime: Runtime, effective: Settings, override: str | None, preference: dict | None = None
) -> tuple[dspy.BaseLM, str, bool]:
    override = await _fallback_deleted_override(runtime, override)
    selected = override or effective.llm_model
    effort = (
        applied_effort(await primary_chat_model(runtime, effective, override), preference)
        if preference
        else None
    )
    if selected.startswith("provider/"):
        lm, label = await _registered_chat_model(runtime, effective, selected, effort)
        return lm, label, True
    gateway_url = (
        effective.neon_ai_gateway_base_url
        if llm.uses_env_neon_gateway(effective, "llm_model")
        else None
    )
    endpoint = (
        urlsplit(effective.llm_base_url or gateway_url or "").hostname or "workspace provider"
    )
    label = f"{endpoint} · {selected}"
    if override:
        return llm.settings_lm(effective, override, reasoning_effort=effort), label, True
    if effective.llm_model != runtime.settings.llm_model:
        return llm.settings_lm(effective, effective.llm_model, reasoning_effort=effort), label, True
    # runtime.lm.copy() shallow-copies _engine_store, so its pool stays owned by runtime.
    model = runtime.lm.copy(reasoning_effort=effort) if effort is not None else runtime.lm
    return model, label, False


@asynccontextmanager
async def open_chat_model(
    runtime: Runtime, effective: Settings, override: str | None, preference: dict | None = None
) -> AsyncGenerator[tuple[dspy.BaseLM, str]]:
    lm, label, owned = await _resolve_chat_model(runtime, effective, override, preference)
    try:
        yield lm, label
    finally:
        if owned:
            await llm.close_lm(lm)


def registered_model_reference(selected: str) -> tuple[UUID, str]:
    parsed = llm.parse_provider_model(selected)
    if parsed is None:
        raise ValueError("Select a valid provider and model")
    return parsed


async def _registered_model(runtime: Runtime, selected: str) -> tuple[store.LLMProvider, str]:
    provider_id, name = registered_model_reference(selected)
    provider = await store.get_llm_provider(runtime.sessionmaker, provider_id)
    if provider is None:
        raise ValueError("Selected provider or model is unavailable")
    return provider, name


async def _provider_spec(
    effective: Settings,
    provider: store.LLMProvider,
    *,
    include_secret: bool = True,
) -> llm.ProviderSpec:
    base = provider.base_url
    if base:
        base = await asyncio.to_thread(
            llm.validate_endpoint_url,
            base,
            allow_private=effective.allow_private_llm_endpoints,
        )
    credential_source = getattr(provider, "credential_source", "explicit")
    key: str | None = None
    if include_secret and credential_source != "branch_env":
        key = (
            llm.decrypt_secret(provider.api_key_ciphertext, effective)
            if provider.api_key_ciphertext
            else llm.KEYLESS_API_KEY
        )
    return llm.ProviderSpec(
        name=provider.name,
        dialect=provider.dialect,
        credential_source=credential_source,
        api_mode=provider.api_mode,
        base_url=base,
        api_key=key,
        cached_models=tuple(cached_models(provider)),
    )


async def _registered_chat_model(
    runtime: Runtime,
    effective: Settings,
    selected: str,
    effort: ReasoningEffort | None = None,
    *,
    allow_prompt_cache: bool = True,
):
    provider, name = await _registered_model(runtime, selected)
    spec = await _provider_spec(effective, provider)
    role = llm.resolve_provider_role_config(effective, spec, name, reasoning_effort=effort)
    options: dict[str, Any] = {}
    if role.reasoning_effort is not None:
        options["reasoning_effort"] = role.reasoning_effort
    if not allow_prompt_cache:
        options["prompt_cache"] = None
    lm = llm.build_dspy_lm(
        role.dialect,
        role.api_mode,
        role.model,
        role.api_key,
        role.base_url,
        **options,
    )
    return lm, f"{provider.name} · {name}"


async def _resolve_sub_lm(runtime: Runtime, effective: Settings) -> tuple[dspy.BaseLM, bool]:
    if effective.sub_llm_model.startswith("provider/"):
        lm, _ = await _registered_chat_model(runtime, effective, effective.sub_llm_model)
        return lm, True
    if effective.sub_llm_model != runtime.settings.sub_llm_model:
        return llm.settings_lm(effective, effective.sub_llm_model), True
    return runtime.sub_lm, False


@asynccontextmanager
async def open_sub_lm(runtime: Runtime, effective: Settings) -> AsyncGenerator[dspy.BaseLM]:
    lm, owned = await _resolve_sub_lm(runtime, effective)
    try:
        yield lm
    finally:
        if owned:
            await llm.close_lm(lm)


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
    except (dspy.DSPyError, ImportError):
        return False


async def primary_chat_model(
    runtime: Runtime,
    effective: Settings,
    override: str | None,
    *,
    fallback_deleted_provider: bool = False,
) -> ChatModel:
    if fallback_deleted_provider and override is not None and override.startswith("provider/"):
        try:
            override = await _fallback_deleted_override(runtime, override)
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
    selected = override or effective.llm_model
    efforts: tuple[str, ...] = ()
    if selected.startswith("provider/"):
        try:
            provider, name = await _registered_model(runtime, selected)
            spec = await _provider_spec(effective, provider, include_secret=False)
            role = llm.resolve_provider_role_config(effective, spec, name)
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
        efforts = next((m.efforts for m in spec.cached_models if m.id == name), ())
        lm = llm.build_dspy_lm(
            role.dialect,
            role.api_mode,
            role.model,
            base_url=role.base_url,
        )
    else:
        name = re.split(r"[/:]", selected, maxsplit=1)[-1]
        lm = llm.settings_lm(effective, selected)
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


async def validate_decision_model(runtime: Runtime, selection: str) -> None:
    if selection.startswith("provider/"):
        provider, model = await _registered_model(runtime, selection)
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


async def _resolve_decision_lm(runtime: Runtime, effective: Settings) -> tuple[dspy.BaseLM, bool]:
    if effective.decision_model.startswith("provider/"):
        lm, _ = await _registered_chat_model(
            runtime, effective, effective.decision_model, allow_prompt_cache=False
        )
        return lm, True
    if effective.decision_model != runtime.settings.decision_model:
        return await asyncio.to_thread(llm.resolve_decision_lm, effective), True
    return runtime.decision_lm, False


@asynccontextmanager
async def open_decision_lm(runtime: Runtime, effective: Settings) -> AsyncGenerator[dspy.BaseLM]:
    lm, owned = await _resolve_decision_lm(runtime, effective)
    try:
        yield lm
    finally:
        if owned:
            await llm.close_lm(lm)


def cached_models(provider: store.LLMProvider) -> list[llm.ProviderModel]:
    return [
        llm.ProviderModel.model_validate(model)
        for model in getattr(provider, "cached_models_json", None) or []
    ]
