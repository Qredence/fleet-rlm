"""Resolve workspace model choices for chat, memory and evaluation."""

import asyncio
import re
from typing import Any, Literal, cast
from urllib.parse import urlsplit
from uuid import UUID

import dspy
from dspy.clients.backend_selection import select_backend
from fastapi import HTTPException, Request
from pydantic import BaseModel, Field

from .. import chatgpt_plan, llm_registry
from .. import db as store
from ..config import Settings
from .dependencies import Runtime, _local_chatgpt

type ReasoningEffort = Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"]


class WorkspaceSettingsFields(BaseModel):
    llm_model: str = Field(min_length=1)
    sub_llm_model: str = Field(min_length=1)
    decision_model: str = Field(min_length=1)
    rlm_max_iters: int = Field(ge=1, le=100)
    rlm_max_llm_calls: int = Field(ge=1, le=500)
    rlm_max_depth: int = Field(ge=1, le=7)
    rlm_max_output_chars: int = Field(ge=500, le=200_000)
    history_max_turns: int = Field(ge=0, le=100)
    history_max_chars: int = Field(ge=1_000, le=200_000)
    daytona_exec_timeout_seconds: int = Field(ge=5, le=600)


_EDITABLE_SETTINGS_FIELDS = frozenset(WorkspaceSettingsFields.model_fields)


class CatalogModel(BaseModel):
    id: str
    label: str


class ChatModel(CatalogModel):
    efforts: tuple[str, ...] = ()
    effort: ReasoningEffort | None = None


def _sanitize_overrides(raw: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value
        for key, value in raw.items()
        if key in _EDITABLE_SETTINGS_FIELDS and value is not None
    }


def _settings_fields(settings: Settings) -> WorkspaceSettingsFields:
    return WorkspaceSettingsFields(
        **{field: getattr(settings, field) for field in _EDITABLE_SETTINGS_FIELDS}
    )


def _merge_settings(base: Settings, overrides: dict[str, Any]) -> Settings:
    clean = _sanitize_overrides(overrides)
    return base.model_copy(update=clean) if clean else base


async def _effective_settings(runtime: Runtime, snapshot: dict | None = None) -> Settings:
    """Apply the overrides pinned at admission, or the current ones without a pin."""
    if snapshot is None:
        snapshot = await store.get_workspace_settings_overrides(runtime.sessionmaker)
    return _merge_settings(runtime.settings, snapshot)


def _request_root_lm(runtime: Runtime, effective: Settings) -> dspy.BaseLM:
    if effective.llm_model != runtime.settings.llm_model:
        return llm_registry.settings_lm(effective, effective.llm_model)
    return runtime.lm


async def _chat_model(
    runtime: Runtime, effective: Settings, override: str | None, preference: dict | None = None
):
    selected = override or effective.llm_model
    effort = (
        _applied_effort(await _primary_chat_model(runtime, effective, override), preference)
        if preference
        else None
    )
    if not selected.startswith("provider/"):
        endpoint = urlsplit(effective.llm_base_url or "").hostname or "workspace provider"
        model = (
            llm_registry.settings_lm(effective, override)
            if override
            else _request_root_lm(runtime, effective)
        )
        if effort is not None:
            model = model.copy(reasoning_effort=effort)
        return model, f"{endpoint} · {selected}"
    return await _registered_chat_model(runtime, effective, selected, effort)


def _registered_model_reference(selected: str) -> tuple[UUID, str]:
    try:
        _, provider_id, name = selected.split("/", 2)
        if name.strip():
            return UUID(provider_id), name
    except ValueError:
        raise ValueError("Select a valid provider and model") from None
    raise ValueError("Select a valid provider and model")


async def _registered_model(runtime: Runtime, selected: str) -> tuple[store.LLMProvider, str]:
    provider_id, name = _registered_model_reference(selected)
    provider = await store.get_llm_provider(runtime.sessionmaker, provider_id)
    if provider is None:
        raise ValueError("Selected provider or model is unavailable")
    return provider, name


async def _registered_chat_model(
    runtime: Runtime, effective: Settings, selected: str, effort: str | None = None
):
    provider, name = await _registered_model(runtime, selected)
    base = provider.base_url
    if base:
        base = await asyncio.to_thread(
            llm_registry.validate_endpoint_url,
            base,
            allow_private=effective.allow_private_llm_endpoints,
        )
    key = (
        llm_registry.decrypt_secret(provider.api_key_ciphertext, effective)
        if provider.api_key_ciphertext
        else llm_registry.KEYLESS_API_KEY
    )
    lm = llm_registry.build_dspy_lm(
        cast(llm_registry.ProviderDialect, provider.dialect),
        cast(llm_registry.ProviderApiMode, provider.api_mode),
        name,
        key,
        base,
        **({"reasoning_effort": effort} if effort is not None else {}),
    )
    return lm, f"{provider.name} · {name}"


def _request_sub_lm(runtime: Runtime, effective: Settings) -> dspy.BaseLM:
    if effective.sub_llm_model != runtime.settings.sub_llm_model:
        return llm_registry.settings_lm(effective, effective.sub_llm_model)
    return runtime.sub_lm


async def _workspace_sub_lm(runtime: Runtime, effective: Settings) -> dspy.BaseLM:
    if effective.sub_llm_model.startswith("provider/"):
        lm, _ = await _registered_chat_model(runtime, effective, effective.sub_llm_model)
        return lm
    return _request_sub_lm(runtime, effective)


async def _chat_defaults(request: Request, runtime: Runtime):
    plan = _local_chatgpt(request, runtime)
    return plan, await asyncio.to_thread(plan.defaults) if plan else {}


def _chat_model_label(name: str) -> str:
    label = "GPT-" + name[4:] if name.startswith("gpt-") else name
    return re.sub(r"-(luna|sol|astra|terra)$", lambda match: " " + match[1].title(), label)


async def _primary_chat_model(
    runtime: Runtime, effective: Settings, override: str | None, local_primary: str | None = None
) -> ChatModel:
    selected = override or local_primary or effective.llm_model
    if chatgpt_plan.is_plan_model(selected):
        name = selected.split("/", 2)[-1]
        return ChatModel(
            id=selected,
            label=_chat_model_label(name),
            efforts=llm_registry.chat_reasoning_efforts("chatgpt", name),
        )
    if selected.startswith("provider/"):
        try:
            provider, name = await _registered_model(runtime, selected)
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
        lm = llm_registry.build_dspy_lm(
            cast(llm_registry.ProviderDialect, provider.dialect),
            cast(llm_registry.ProviderApiMode, provider.api_mode),
            name,
            base_url=provider.base_url,
        )
    else:
        name = re.split(r"[/:]", selected, maxsplit=1)[-1]
        lm = llm_registry.settings_lm(effective, selected)
    selection = select_backend(lm)
    efforts = ()
    if route := selection.resolution:
        name = route.model
        if selection.native:
            base = selection.clients.get("api_base") or selection.clients.get("base_url")
            efforts = llm_registry.chat_reasoning_efforts(
                route.provider.removesuffix("-chat"), name, base
            )
    return ChatModel(id=selected, label=_chat_model_label(name), efforts=efforts)


def _applied_effort(model: ChatModel, preference: dict | None) -> ReasoningEffort | None:
    if (
        preference
        and preference.get("model") == model.id
        and preference.get("effort") in model.efforts
    ):
        return cast(ReasoningEffort, preference["effort"])
    return None


async def _interactive_models(
    request: Request,
    runtime: Runtime,
    effective: Settings,
    override: str | None,
    reasoning_override: dict | None = None,
):
    plan, defaults = await _chat_defaults(request, runtime)
    root_selection = override or defaults.get("primary")
    if root_selection and chatgpt_plan.is_plan_model(root_selection):
        if plan is None:
            raise chatgpt_plan.PlanError(
                "This model requires local ChatGPT plan access. Choose another model."
            )
        effort = None
        if reasoning_override:
            model = await _primary_chat_model(runtime, effective, root_selection)
            effort = _applied_effort(model, reasoning_override)
        root = chatgpt_plan.build_lm(plan, root_selection, effort)
    else:
        root = await _chat_model(runtime, effective, root_selection, reasoning_override)
    if plan and (sub_reference := defaults.get("sub")):
        sub_lm, _ = chatgpt_plan.build_lm(plan, sub_reference)
    else:
        sub_lm = await _workspace_sub_lm(runtime, effective)
    return root, sub_lm


def _is_jev_model(model: str) -> bool:
    return re.fullmatch(r"(?:typesafe[:/])?jev(?:-[^\s/]+)?", model) is not None


async def _validate_decision_model(runtime: Runtime, selection: str) -> None:
    if selection.startswith("typesafe:") and _is_jev_model(selection):
        return
    if selection.startswith("provider/"):
        provider, model = await _registered_model(runtime, selection)
        if provider.dialect == "typesafe" and _is_jev_model(model):
            return
    raise ValueError("Select a compatible TypeSafe Jev decision model")


async def _request_decision_lm(runtime: Runtime, effective: Settings) -> dspy.BaseLM:
    if effective.decision_model.startswith("provider/"):
        lm, _ = await _registered_chat_model(runtime, effective, effective.decision_model)
        return lm
    if effective.decision_model != runtime.settings.decision_model:
        return dspy.LM(effective.decision_model)
    return runtime.decision_lm


class LLMProviderModelItem(BaseModel):
    id: str
    label: str | None = None
    owned_by: str | None = None


def cached_models(provider: store.LLMProvider) -> list[LLMProviderModelItem]:
    raw_models = provider.cached_models_json or []
    models: list[LLMProviderModelItem] = []
    for entry in raw_models:
        if isinstance(entry, dict) and isinstance(entry.get("id"), str) and entry["id"]:
            models.append(
                LLMProviderModelItem(
                    id=entry["id"],
                    label=entry.get("label") if isinstance(entry.get("label"), str) else None,
                    owned_by=(
                        entry.get("owned_by") if isinstance(entry.get("owned_by"), str) else None
                    ),
                )
            )
    return models
