"""Workspace settings and interactive model selection."""

from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, Field

from .. import db as store
from .. import llm
from ..runtime import Runtime
from .dependencies import RuntimeDep, display_endpoint_url, skill_registry
from .models import (
    CatalogModel,
    ChatModel,
    WorkspaceSettingsFields,
    WorkspaceSettingsPatch,
    cached_models,
    effective_settings,
    merge_settings,
    primary_chat_model,
    sanitize_overrides,
    settings_fields,
    validate_decision_model,
)

router = APIRouter(prefix="/settings", tags=["settings"])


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
    bearer_auth_enabled: bool
    max_concurrent_turns_per_worker: int
    mlflow_tracking_uri: str | None
    mlflow_experiment: str
    skills_count: int


class WorkspaceSettingsView(BaseModel):
    effective: WorkspaceSettingsFields
    defaults: WorkspaceSettingsFields
    overrides: dict[str, Any]
    status: WorkspaceSettingsStatus


class ModelCatalog(BaseModel):
    workspace_default: str
    catalog_status: Literal["ready", "unavailable", "unconfigured"]
    models: list[CatalogModel] = Field(default_factory=list)


async def _workspace_settings_view(
    runtime: Runtime, raw_overrides: dict[str, Any]
) -> WorkspaceSettingsView:
    overrides = sanitize_overrides(raw_overrides)
    base = runtime.settings
    effective = merge_settings(base, overrides)
    return WorkspaceSettingsView(
        effective=settings_fields(effective),
        defaults=settings_fields(base),
        overrides=overrides,
        status=WorkspaceSettingsStatus(
            database_configured=bool(base.database_url),
            daytona_configured=bool(base.daytona_api_key.get_secret_value()),
            daytona_image=base.daytona_image,
            daytona_region=base.daytona_region,
            daytona_idle_timeout_minutes=base.daytona_idle_timeout_minutes,
            daytona_max_lifetime_minutes=base.daytona_max_lifetime_minutes,
            storage_bucket=base.s3_bucket,
            llm_api_key_configured=bool(base.llm_api_key.get_secret_value()),
            llm_base_url=display_endpoint_url(base.llm_base_url),
            bearer_auth_enabled=base.api_bearer_token is not None
            and bool(base.api_bearer_token.get_secret_value()),
            max_concurrent_turns_per_worker=base.max_concurrent_turns_per_worker,
            mlflow_tracking_uri=display_endpoint_url(base.mlflow_tracking_uri),
            mlflow_experiment=base.mlflow_experiment,
            skills_count=len((await skill_registry(runtime)).available_skills(base)),
        ),
    )


@router.get("/models")
async def list_models(runtime: RuntimeDep, response: Response) -> ModelCatalog:
    effective = await effective_settings(runtime)
    response.headers["Cache-Control"] = "private, no-store"
    models = []
    for provider in await store.list_llm_providers(runtime.sessionmaker):
        names = [model.id for model in cached_models(provider)]
        if provider.default_model:
            names.append(provider.default_model)
        for name in dict.fromkeys(names):
            models.append(
                CatalogModel(id=f"provider/{provider.id}/{name}", label=f"{provider.name} · {name}")
            )
    status: Literal["ready", "unavailable", "unconfigured"] = "unconfigured"
    if effective.llm_base_url:
        try:
            found = await llm.list_models(
                "openai_compatible",
                effective.llm_base_url,
                effective.llm_api_key.get_secret_value(),
            )
            models.extend(CatalogModel(id=f"openai/{model.id}", label=model.id) for model in found)
            status = "ready"
        except llm.ProviderProbeError:
            status = "unavailable"
    return ModelCatalog(
        workspace_default=effective.llm_model,
        catalog_status="ready" if models else status,
        models=models,
    )


@router.get("/chat-model")
async def preview_chat_model(
    response: Response, runtime: RuntimeDep, model: str | None = None
) -> ChatModel:
    """Resolve supported effort choices before creating a thread."""
    response.headers["Cache-Control"] = "private, no-store"
    return await primary_chat_model(runtime, await effective_settings(runtime), model)


@router.get("")
async def get_settings(runtime: RuntimeDep) -> WorkspaceSettingsView:
    overrides = await store.get_workspace_settings_overrides(runtime.sessionmaker)
    return await _workspace_settings_view(runtime, overrides)


@router.patch("")
async def patch_settings(
    payload: WorkspaceSettingsPatch, runtime: RuntimeDep
) -> WorkspaceSettingsView:
    changes = payload.model_dump(exclude_unset=True)
    if payload.decision_model is not None:
        try:
            await validate_decision_model(runtime, payload.decision_model)
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
    if changes:
        overrides = await store.update_workspace_settings_overrides(runtime.sessionmaker, changes)
    else:
        overrides = await store.get_workspace_settings_overrides(runtime.sessionmaker)
    return await _workspace_settings_view(runtime, overrides)


@router.delete("")
async def reset_settings(runtime: RuntimeDep) -> WorkspaceSettingsView:
    overrides = await store.reset_workspace_settings_overrides(runtime.sessionmaker)
    return await _workspace_settings_view(runtime, overrides)
