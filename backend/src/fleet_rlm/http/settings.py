"""Workspace settings and interactive model selection."""

from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel

from fleet_rlm import db as store
from fleet_rlm import llm
from fleet_rlm.accounts import SERVER_ACCOUNT, Account
from fleet_rlm.config import ProviderDialect, Settings, WorkspaceSettingsPatch
from fleet_rlm.http.access import AccountDep, AdminDep, PrincipalDep
from fleet_rlm.http.dependencies import RuntimeDep, display_endpoint_url, skill_registry
from fleet_rlm.http.models import (
    CatalogModel,
    ChatModel,
    ChatModelRole,
    WorkspaceSettingsFields,
    chat_model_label,
    effective_settings,
    env_chat_model_label,
    env_chat_models,
    primary_chat_model,
    settings_fields,
    validate_chat_model,
    validate_decision_model,
    validate_workspace_model,
)
from fleet_rlm.runtime import Runtime

router = APIRouter(prefix="/settings", tags=["settings"])


type LlmCredentialSource = Literal["workspace_env", "neon_ai_gateway", "keyless_gateway"]


class WorkspaceSettingsStatus(BaseModel):
    database_configured: bool
    daytona_configured: bool
    daytona_image: str
    daytona_region: str | None
    daytona_idle_timeout_minutes: int
    daytona_max_lifetime_minutes: int
    storage_bucket: str
    llm_api_key_configured: bool
    llm_base_url: str | None
    llm_credential_source: LlmCredentialSource
    neon_ai_gateway_configured: bool
    neon_ai_gateway_host: str | None
    bearer_auth_enabled: bool
    max_concurrent_turns_per_worker: int
    mlflow_tracking_uri: str | None
    mlflow_experiment: str
    skills_count: int
    unclaimed_workspace_projects: int = 0


class WorkspaceSettingsView(BaseModel):
    effective: WorkspaceSettingsFields
    defaults: WorkspaceSettingsFields
    overrides: dict[str, Any]
    status: WorkspaceSettingsStatus | None = None


class ProviderCatalogModel(CatalogModel):
    provider: str
    dialect: ProviderDialect | None
    role: llm.ModelRoleKind = "chat"


class ModelCatalog(BaseModel):
    workspace_default: str
    models: list[ProviderCatalogModel]


def _llm_credential_source(base: Settings) -> LlmCredentialSource:
    if llm.uses_env_neon_gateway(base, "llm_model"):
        return "neon_ai_gateway"
    if not base.llm_api_key_value.strip() and (base.llm_base_url or "").strip():
        return "keyless_gateway"
    return "workspace_env"


async def _workspace_settings_view(
    runtime: Runtime, account: Account, raw_overrides: dict[str, Any], *, include_status: bool
) -> WorkspaceSettingsView:
    overrides = llm.sanitize_overrides(raw_overrides)
    base = runtime.settings
    if account.owner is not None:
        # A user sees the workspace's limits with their own models.
        base = account.scope(base).model_copy(update=dict.fromkeys(account.models, ""))
    effective = base.model_copy(update=overrides)
    if account.owner is not None:
        effective = effective.model_copy(update=account.models)
        overrides |= account.models
    status = None
    if include_status:
        unclaimed = (
            await store.count_unclaimed_workspace_projects(runtime.sessionmaker)
            if base.auth_mode == "neon_auth"
            else 0
        )
        status = WorkspaceSettingsStatus(
            database_configured=bool(base.database_url),
            daytona_configured=bool(base.daytona_api_key.get_secret_value()),
            daytona_image=base.daytona_image,
            daytona_region=base.daytona_region,
            daytona_idle_timeout_minutes=base.daytona_idle_timeout_minutes,
            daytona_max_lifetime_minutes=base.daytona_max_lifetime_minutes,
            storage_bucket=base.s3_bucket,
            llm_api_key_configured=bool(base.llm_api_key_value.strip()) or base.has_neon_ai_gateway,
            llm_base_url=display_endpoint_url(base.llm_base_url),
            llm_credential_source=_llm_credential_source(base),
            neon_ai_gateway_configured=base.has_neon_ai_gateway,
            neon_ai_gateway_host=display_endpoint_url(base.neon_ai_gateway_base_url),
            bearer_auth_enabled=base.api_bearer_token is not None
            and bool(base.api_bearer_token.get_secret_value()),
            max_concurrent_turns_per_worker=base.max_concurrent_turns_per_worker,
            mlflow_tracking_uri=display_endpoint_url(base.mlflow_tracking_uri),
            mlflow_experiment=base.mlflow_experiment,
            skills_count=len((await skill_registry(runtime)).available_skills(base)),
            unclaimed_workspace_projects=unclaimed,
        )
    return WorkspaceSettingsView(
        effective=settings_fields(effective),
        defaults=settings_fields(base),
        overrides=overrides,
        status=status,
    )


@router.get("/models")
async def list_models(
    runtime: RuntimeDep, response: Response, account: AccountDep, role: ChatModelRole = "llm_model"
) -> ModelCatalog:
    """List configured environment models and available registered provider models."""
    effective = await effective_settings(runtime, account)
    response.headers["Cache-Control"] = "private, no-store"
    models = []
    if account.owner is None:
        models.extend(
            ProviderCatalogModel(
                id=name,
                label=env_chat_model_label(name),
                provider=provider_label,
                dialect=dialect,
            )
            for name, provider_label, dialect in await env_chat_models(
                runtime.settings, effective, role
            )
        )
    for provider in await store.list_llm_providers(runtime.sessionmaker, owner=account.owner):
        roles: dict[str, llm.ModelRoleKind] = {
            model.id: ("decision" if provider.dialect == "typesafe" else model.role)
            for model in llm.cached_models(provider)
        }
        if provider.default_model and provider.default_model not in roles:
            roles[provider.default_model] = (
                "decision"
                if provider.dialect == "typesafe"
                or (
                    provider.dialect == "neon_ai_gateway"
                    and llm.is_neon_jev_model(provider.default_model)
                )
                else "chat"
            )
        models.extend(
            ProviderCatalogModel(
                id=f"provider/{provider.id}/{name}",
                label=chat_model_label(name),
                provider=provider.name,
                dialect=provider.dialect,
                role=role,
            )
            for name, role in roles.items()
        )
    return ModelCatalog(workspace_default=getattr(effective, role), models=models)


@router.get("/chat-model")
async def preview_chat_model(
    response: Response, runtime: RuntimeDep, account: AccountDep, model: str | None = None
) -> ChatModel:
    """Resolve supported effort choices before creating a thread."""
    response.headers["Cache-Control"] = "private, no-store"
    effective = await effective_settings(runtime, account)
    if model is not None:
        try:
            await validate_chat_model(runtime, account, model, effective=effective)
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
    return await primary_chat_model(runtime, account, effective, model)


@router.get("")
async def get_settings(
    runtime: RuntimeDep, principal: PrincipalDep, account: AccountDep
) -> WorkspaceSettingsView:
    overrides = await store.get_workspace_settings_overrides(runtime.sessionmaker)
    return await _workspace_settings_view(
        runtime, account, overrides, include_status=principal.is_admin
    )


@router.patch("")
async def patch_settings(
    payload: WorkspaceSettingsPatch, runtime: RuntimeDep, _admin: AdminDep
) -> WorkspaceSettingsView:
    changes = payload.model_dump(exclude_unset=True)
    try:
        if payload.llm_model is not None:
            await validate_workspace_model(runtime, SERVER_ACCOUNT, "llm_model", payload.llm_model)
        if payload.sub_llm_model is not None:
            await validate_workspace_model(
                runtime, SERVER_ACCOUNT, "sub_llm_model", payload.sub_llm_model
            )
        if payload.decision_model is not None:
            await validate_decision_model(runtime, SERVER_ACCOUNT, payload.decision_model)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    if changes:
        overrides = await store.update_workspace_settings_overrides(runtime.sessionmaker, changes)
    else:
        overrides = await store.get_workspace_settings_overrides(runtime.sessionmaker)
    return await _workspace_settings_view(runtime, SERVER_ACCOUNT, overrides, include_status=True)


@router.delete("")
async def reset_settings(runtime: RuntimeDep, _admin: AdminDep) -> WorkspaceSettingsView:
    overrides = await store.reset_workspace_settings_overrides(runtime.sessionmaker)
    return await _workspace_settings_view(runtime, SERVER_ACCOUNT, overrides, include_status=True)
