"""Resolve workspace model choices for chat, memory and evaluation."""

import re

from pydantic import BaseModel

from fleet_rlm import db as store
from fleet_rlm import llm
from fleet_rlm.config import (
    ExecTimeoutSeconds,
    HistoryMaxChars,
    HistoryMaxTurns,
    ProviderDialect,
    RlmMaxDepth,
    RlmMaxIters,
    RlmMaxLlmCalls,
    RlmMaxOutputChars,
    Settings,
)
from fleet_rlm.model_access import CatalogModel as CatalogModel
from fleet_rlm.model_access import ChatModel as ChatModel
from fleet_rlm.model_access import ChatModelRole as ChatModelRole
from fleet_rlm.model_access import UnavailableThreadModelError as UnavailableThreadModelError
from fleet_rlm.model_access import (
    _gateway_chat_models,
    _listed_gateway_model,
    _registered_model,
)
from fleet_rlm.model_access import applied_effort as applied_effort
from fleet_rlm.model_access import chat_model_label as chat_model_label
from fleet_rlm.model_access import effective_settings as effective_settings
from fleet_rlm.model_access import ensure_usable_env_override as ensure_usable_env_override
from fleet_rlm.model_access import open_chat_model as open_chat_model
from fleet_rlm.model_access import open_decision_lm as open_decision_lm
from fleet_rlm.model_access import open_sub_lm as open_sub_lm
from fleet_rlm.model_access import primary_chat_model as primary_chat_model
from fleet_rlm.model_access import registered_model_reference as registered_model_reference
from fleet_rlm.runtime import Runtime


class WorkspaceSettingsFields(BaseModel):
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


def settings_fields(settings: Settings) -> WorkspaceSettingsFields:
    return WorkspaceSettingsFields.model_validate(settings, from_attributes=True)


def env_chat_model_label(selected: str) -> str:
    return chat_model_label(re.split(r"[/:]", selected, maxsplit=1)[-1])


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
    runtime: Runtime, role: llm.WorkspaceModelRole, selection: str
) -> None:
    """Validate a workspace Settings model override for *role*."""
    if role == "decision_model":
        await validate_decision_model(runtime, selection)
        return
    if selection.startswith("provider/"):
        provider, name = await _registered_model(runtime, selection)
        _ensure_provider_chat_model(provider, name)
        return
    llm.validate_env_model(runtime.settings, role, selection)


async def validate_chat_model(
    runtime: Runtime,
    selection: str,
    *,
    effective: Settings | None = None,
) -> None:
    """Validate a thread chat model pick against registered providers or listed env chat models."""
    if selection.startswith("provider/"):
        provider, name = await _registered_model(runtime, selection)
        _ensure_provider_chat_model(provider, name)
        return
    llm.validate_env_model(runtime.settings, "llm_model", selection)
    resolved = effective if effective is not None else await effective_settings(runtime)
    entries = await env_chat_models(runtime.settings, resolved, "llm_model")
    if all(selection != name for name, _, _ in entries):
        raise ValueError("Select a chat model from the available model list")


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
