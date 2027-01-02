"""Installation settings and model providers."""

import asyncio
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from fleet_rlm.api.deps import (
    DisplayName,
    OptionalText,
    RuntimeDep,
    WorkspaceSettingsFields,
    can_manage_settings,
    display_endpoint_url,
    env_chat_model_label,
    env_chat_models,
    refuse_null,
    require_provider_admin,
    require_settings_access,
    settings_fields,
    skill_registry,
    validate_chat_model,
    validate_decision_model,
    validate_workspace_model,
)
from fleet_rlm.config import (
    ProviderApiMode,
    ProviderCredentialSource,
    ProviderDialect,
    Settings,
    WorkspaceSettingsPatch,
    normalize_neon_ai_gateway_base_url,
    scrub_secrets,
)
from fleet_rlm.db import models as db_models
from fleet_rlm.db import providers as db_providers
from fleet_rlm.llm import catalog, credentials, factory, gateway, resolution
from fleet_rlm.llm.access import (
    CatalogModel,
    ChatModel,
    ChatModelRole,
    chat_model_label,
    effective_settings,
    primary_chat_model,
)
from fleet_rlm.runtime import Runtime

settings_router = APIRouter(prefix="/settings", tags=["settings"])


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


class WorkspaceSettingsView(BaseModel):
    effective: WorkspaceSettingsFields
    defaults: WorkspaceSettingsFields
    overrides: dict[str, Any]
    status: WorkspaceSettingsStatus | None


class ProviderCatalogModel(CatalogModel):
    provider: str
    dialect: ProviderDialect | None
    role: catalog.ModelRoleKind = "chat"


class ModelCatalog(BaseModel):
    workspace_default: str
    models: list[ProviderCatalogModel]


def _llm_credential_source(base: Settings) -> LlmCredentialSource:
    if gateway.uses_env_neon_gateway(base, "llm_model"):
        return "neon_ai_gateway"
    if not base.llm_api_key_value.strip() and (base.llm_base_url or "").strip():
        return "keyless_gateway"
    return "workspace_env"


async def _workspace_settings_view(
    runtime: Runtime, raw_overrides: dict[str, Any], *, include_status: bool = True
) -> WorkspaceSettingsView:
    overrides = resolution.sanitize_overrides(raw_overrides)
    base = runtime.settings
    effective = resolution.merge_settings(base, overrides)
    return WorkspaceSettingsView(
        defaults=settings_fields(base),
        effective=settings_fields(effective),
        overrides=overrides,
        status=WorkspaceSettingsStatus(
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
        )
        if include_status
        else None,
    )


@settings_router.get("/models")
async def list_models(
    runtime: RuntimeDep, response: Response, role: ChatModelRole = "llm_model"
) -> ModelCatalog:
    """List configured environment models and available registered provider models."""
    effective = await effective_settings(runtime)
    response.headers["Cache-Control"] = "private, no-store"
    models = []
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
    for provider in await db_providers.list_llm_providers(runtime.sessionmaker):
        roles: dict[str, catalog.ModelRoleKind] = {
            model.id: ("decision" if provider.dialect == "typesafe" else model.role)
            for model in resolution.cached_models(provider)
        }
        if provider.default_model and provider.default_model not in roles:
            roles[provider.default_model] = (
                "decision"
                if provider.dialect == "typesafe"
                or (
                    provider.dialect == "neon_ai_gateway"
                    and gateway.is_neon_jev_model(provider.default_model)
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


@settings_router.get("/chat-model")
async def preview_chat_model(
    response: Response, runtime: RuntimeDep, model: str | None = None
) -> ChatModel:
    """Resolve supported effort choices before creating a thread."""
    response.headers["Cache-Control"] = "private, no-store"
    effective = await effective_settings(runtime)
    if model is not None:
        try:
            await validate_chat_model(runtime, model, effective=effective)
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
    return await primary_chat_model(runtime, effective, model)


@settings_router.get("")
async def get_settings(request: Request, runtime: RuntimeDep) -> WorkspaceSettingsView:
    overrides = await db_providers.get_workspace_settings_overrides(runtime.sessionmaker)
    return await _workspace_settings_view(
        runtime, overrides, include_status=can_manage_settings(request, runtime)
    )


@settings_router.patch("", dependencies=[Depends(require_settings_access)])
async def patch_settings(
    payload: WorkspaceSettingsPatch, runtime: RuntimeDep
) -> WorkspaceSettingsView:
    changes = payload.model_dump(exclude_unset=True)
    try:
        if payload.llm_model is not None:
            await validate_workspace_model(runtime, "llm_model", payload.llm_model)
        if payload.sub_llm_model is not None:
            await validate_workspace_model(runtime, "sub_llm_model", payload.sub_llm_model)
        if payload.decision_model is not None:
            await validate_decision_model(runtime, payload.decision_model)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    if changes:
        overrides = await db_providers.update_workspace_settings_overrides(
            runtime.sessionmaker, changes
        )
    else:
        overrides = await db_providers.get_workspace_settings_overrides(runtime.sessionmaker)
    return await _workspace_settings_view(runtime, overrides)


@settings_router.delete("", dependencies=[Depends(require_settings_access)])
async def reset_settings(runtime: RuntimeDep) -> WorkspaceSettingsView:
    overrides = await db_providers.reset_workspace_settings_overrides(runtime.sessionmaker)
    return await _workspace_settings_view(runtime, overrides)


router = APIRouter(
    tags=["providers"], prefix="/providers", dependencies=[Depends(require_provider_admin)]
)


class LLMProviderView(BaseModel):
    id: UUID
    name: str
    dialect: ProviderDialect
    credential_source: ProviderCredentialSource = "explicit"
    api_mode: ProviderApiMode
    base_url: str | None = None
    has_api_key: bool
    api_key_hint: str | None = None
    default_model: str | None = None
    cached_models: list[catalog.ProviderModel] = Field(default_factory=list)
    last_tested_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class ProviderDialectView(BaseModel):
    dialect: ProviderDialect
    label: str
    default_api_mode: ProviderApiMode
    default_base_url: str | None
    requires_api_key: bool
    requires_base_url: bool
    supports_api_mode: bool


class LLMProviderListResponse(BaseModel):
    dialects: list[ProviderDialectView]
    providers: list[LLMProviderView]
    encryption_configured: bool
    allow_private_endpoints: bool
    neon_ai_gateway_configured: bool = False
    neon_ai_gateway_host: str | None = None


class _ProviderEndpoint(BaseModel):
    model_config = ConfigDict(extra="forbid")

    credential_source: ProviderCredentialSource | None = None
    api_mode: ProviderApiMode | None = None
    base_url: OptionalText = None
    api_key: SecretStr | None = Field(default=None, repr=False)

    @property
    def submitted_key(self) -> str | None:
        return (self.api_key.get_secret_value().strip() or None) if self.api_key else None


class LLMProviderCreate(_ProviderEndpoint):
    name: DisplayName
    dialect: ProviderDialect
    default_model: OptionalText = None


class LLMProviderUpdate(_ProviderEndpoint):
    name: DisplayName | None = None
    dialect: ProviderDialect | None = None
    clear_api_key: bool = False
    default_model: OptionalText = None

    _not_null = field_validator("name", "dialect", "api_mode", "credential_source", mode="before")(
        refuse_null
    )

    @property
    def clears_key(self) -> bool:
        return self.clear_api_key or ("api_key" in self.model_fields_set and self.api_key is None)


class LLMProviderProbeRequest(_ProviderEndpoint):
    provider_id: UUID | None = None
    dialect: ProviderDialect | None = None


class LLMProviderProbeResponse(BaseModel):
    ok: bool
    models: list[catalog.ProviderModel] = Field(default_factory=list)
    count: int = 0
    error: str | None = None
    unavailable_reason: str | None = None
    recovery_url: str | None = None


class LLMProviderModelsResponse(BaseModel):
    provider: LLMProviderView
    models: list[catalog.ProviderModel]
    count: int


def _provider_view(provider: db_models.LLMProvider) -> LLMProviderView:
    return LLMProviderView(
        id=provider.id,
        name=provider.name,
        dialect=provider.dialect,
        credential_source=provider.credential_source,
        api_mode=provider.api_mode,
        base_url=provider.base_url,
        has_api_key=bool(provider.api_key_ciphertext) or provider.credential_source == "branch_env",
        api_key_hint=provider.api_key_hint,
        default_model=provider.default_model,
        cached_models=resolution.cached_models(provider),
        last_tested_at=provider.last_tested_at,
        created_at=provider.created_at,
        updated_at=provider.updated_at,
    )


@router.get("")
async def list_providers(runtime: RuntimeDep) -> LLMProviderListResponse:
    providers = await db_providers.list_llm_providers(runtime.sessionmaker)
    base = runtime.settings
    return LLMProviderListResponse(
        providers=[_provider_view(provider) for provider in providers],
        dialects=[
            ProviderDialectView.model_validate(spec, from_attributes=True)
            for spec in factory.PROVIDER_DIALECTS.values()
        ],
        encryption_configured=credentials.encryption_configured(base),
        allow_private_endpoints=base.allow_private_llm_endpoints,
        neon_ai_gateway_configured=base.has_neon_ai_gateway,
        neon_ai_gateway_host=display_endpoint_url(base.neon_ai_gateway_base_url),
    )


async def _get_provider(runtime: Runtime, provider_id: UUID) -> db_models.LLMProvider:
    provider = await db_providers.get_llm_provider(runtime.sessionmaker, provider_id)
    if provider is None:
        raise HTTPException(404, "LLM provider not found")
    return provider


async def _validated_base(
    runtime: Runtime, dialect: ProviderDialect, base_url: str | None
) -> str | None:
    if base_url is None:
        if factory.PROVIDER_DIALECTS[dialect].requires_base_url or dialect == "neon_ai_gateway":
            raise HTTPException(422, f"Dialect '{dialect}' requires an explicit base_url")
        return None
    if dialect == "neon_ai_gateway":
        try:
            base_url = normalize_neon_ai_gateway_base_url(base_url)
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
    try:
        return await asyncio.to_thread(
            catalog.validate_endpoint_url,
            base_url,
            allow_private=runtime.settings.allow_private_llm_endpoints,
        )
    except catalog.EndpointValidationError as error:
        raise HTTPException(422, str(error)) from error


def _default_credential_source(
    dialect: ProviderDialect, payload: _ProviderEndpoint
) -> ProviderCredentialSource:
    if dialect == "neon_ai_gateway" and payload.base_url is None and payload.submitted_key is None:
        return "branch_env"
    return "explicit"


def _check_branch_env(dialect: ProviderDialect, payload: _ProviderEndpoint) -> None:
    if dialect != "neon_ai_gateway":
        raise HTTPException(422, "Only neon_ai_gateway supports branch_env credentials")
    if payload.base_url is not None or payload.submitted_key is not None:
        raise HTTPException(422, "branch_env providers cannot specify explicit base_url or api_key")


def _resolve_create_credential_source(payload: LLMProviderCreate) -> ProviderCredentialSource:
    source = (
        payload.credential_source
        if payload.credential_source is not None
        else _default_credential_source(payload.dialect, payload)
    )
    if source == "branch_env":
        _check_branch_env(payload.dialect, payload)
    return source


def _require_gateway_key(dialect: ProviderDialect, key: str | None) -> None:
    if dialect == "neon_ai_gateway" and not key:
        raise HTTPException(422, "Explicit Neon AI Gateway credentials require an API key")


def _protected_key(runtime: Runtime, key: str | None) -> tuple[str | None, str | None]:
    """Encrypt a key and return it with the hint that Settings shows."""
    if key is None:
        return None, None
    if not credentials.encryption_configured(runtime.settings):
        raise HTTPException(
            400,
            "FLEET_CREDENTIALS_ENCRYPTION_KEY must be configured on the server to save API "
            "keys (keyless local endpoints like Ollama/vLLM work without an API key).",
        )
    try:
        ciphertext = credentials.encrypt_secret(key, runtime.settings)
    except credentials.CredentialEncryptionError as error:
        raise HTTPException(400, str(error)) from error
    return ciphertext, credentials.mask_secret_hint(key)


@router.post("", status_code=201)
async def create_provider(
    payload: LLMProviderCreate,
    runtime: RuntimeDep,
) -> LLMProviderView:
    spec = factory.PROVIDER_DIALECTS[payload.dialect]
    source = _resolve_create_credential_source(payload)
    if source == "branch_env":
        base_url, ciphertext, hint = None, None, None
    else:
        base_url = await _validated_base(runtime, payload.dialect, payload.base_url)
        _require_gateway_key(payload.dialect, payload.submitted_key)
        ciphertext, hint = _protected_key(runtime, payload.submitted_key)
    created = await db_providers.create_llm_provider(
        runtime.sessionmaker,
        name=payload.name,
        dialect=payload.dialect,
        credential_source=source,
        api_mode=payload.api_mode or spec.default_api_mode,
        base_url=base_url,
        api_key_ciphertext=ciphertext,
        api_key_hint=hint,
        default_model=payload.default_model,
    )
    return _provider_view(created)


def _provider_endpoint_changed(
    provider: db_models.LLMProvider, dialect: ProviderDialect, base_url: str | None
) -> bool:
    if provider.dialect != dialect:
        return True
    default = factory.PROVIDER_DIALECTS[dialect].default_base_url or ""
    return (provider.base_url or default).rstrip("/") != (base_url or default).rstrip("/")


def _apply_branch_env_update(
    existing: db_models.LLMProvider,
    payload: LLMProviderUpdate,
    dialect: ProviderDialect,
    changes: dict,
) -> bool:
    _check_branch_env(dialect, payload)
    endpoint_changed = existing.credential_source != "branch_env" or existing.dialect != dialect
    if endpoint_changed or existing.base_url is not None or existing.api_key_ciphertext is not None:
        changes |= {
            "credential_source": "branch_env",
            "base_url": None,
            "api_key_ciphertext": None,
            "api_key_hint": None,
        }
    return endpoint_changed


async def _apply_explicit_update(
    runtime: Runtime,
    existing: db_models.LLMProvider,
    payload: LLMProviderUpdate,
    dialect: ProviderDialect,
    changes: dict,
) -> bool:
    endpoint_changed = existing.credential_source == "branch_env"
    if endpoint_changed or (changes.keys() & {"base_url", "dialect"}):
        raw_base = changes.get("base_url", existing.base_url)
        base_url = await _validated_base(runtime, dialect, raw_base)
        endpoint_changed = endpoint_changed or _provider_endpoint_changed(
            existing, dialect, base_url
        )
        changes["base_url"] = base_url
    if payload.clears_key:
        changes |= {"api_key_ciphertext": None, "api_key_hint": None}
    elif payload.submitted_key:
        changes["api_key_ciphertext"], changes["api_key_hint"] = _protected_key(
            runtime, payload.submitted_key
        )
    elif endpoint_changed and existing.api_key_ciphertext:
        raise HTTPException(422, "Replace or clear the saved API key when changing the endpoint")
    _require_gateway_key(dialect, changes.get("api_key_ciphertext", existing.api_key_ciphertext))
    return endpoint_changed


@router.patch("/{provider_id}")
async def update_provider(
    provider_id: UUID,
    payload: LLMProviderUpdate,
    runtime: RuntimeDep,
) -> LLMProviderView:
    existing = await _get_provider(runtime, provider_id)
    changes = payload.model_dump(exclude_unset=True, exclude={"api_key", "clear_api_key"})
    dialect = payload.dialect or existing.dialect
    source = payload.credential_source or existing.credential_source
    if source == "branch_env":
        endpoint_changed = _apply_branch_env_update(existing, payload, dialect, changes)
    else:
        endpoint_changed = await _apply_explicit_update(
            runtime, existing, payload, dialect, changes
        )
    if endpoint_changed or "api_key_ciphertext" in changes:
        changes |= {"cached_models_json": [], "last_tested_at": None}
    updated = await db_providers.update_llm_provider(
        runtime.sessionmaker, provider_id, expected_updated_at=existing.updated_at, **changes
    )
    if updated is None:
        raise HTTPException(404, "LLM provider not found")
    return _provider_view(updated)


@router.delete("/{provider_id}", status_code=204)
async def delete_provider(provider_id: UUID, runtime: RuntimeDep) -> None:
    deleted = await db_providers.delete_llm_provider(runtime.sessionmaker, provider_id)
    if deleted is None:
        raise HTTPException(404, "LLM provider not found")


async def _list_models(
    runtime: Runtime, dialect: ProviderDialect, base_url: str | None, key: str | None
) -> list[catalog.ProviderModel]:
    """List a provider's models, once its address, given or default, passes the checks."""
    raw_base = base_url or factory.PROVIDER_DIALECTS[dialect].default_base_url or ""
    if dialect == "neon_ai_gateway" and raw_base:
        raw_base = normalize_neon_ai_gateway_base_url(raw_base)
    base = await asyncio.to_thread(
        catalog.validate_endpoint_url,
        raw_base,
        allow_private=runtime.settings.allow_private_llm_endpoints,
    )
    return await catalog.list_models(dialect, base, key)


def _resolve_probe_credentials(
    runtime: Runtime,
    payload: LLMProviderProbeRequest,
    stored: db_models.LLMProvider | None,
    dialect: ProviderDialect,
) -> tuple[str | None, str | None]:
    source = payload.credential_source or (
        stored.credential_source
        if stored is not None
        else _default_credential_source(dialect, payload)
    )
    if source == "branch_env":
        _check_branch_env(dialect, payload)
        return resolution.resolve_branch_gateway_credentials(runtime.settings)
    base_url = payload.base_url
    if stored and "base_url" not in payload.model_fields_set:
        base_url = stored.base_url
    key = payload.submitted_key
    if key is None and stored and stored.api_key_ciphertext:
        if _provider_endpoint_changed(stored, dialect, base_url):
            raise HTTPException(
                422, "Enter a key for the new endpoint or probe without a saved provider"
            )
        key = credentials.decrypt_secret(stored.api_key_ciphertext, runtime.settings)
    _require_gateway_key(dialect, key)
    return base_url, key


@router.post("/probe")
async def probe_provider(
    payload: LLMProviderProbeRequest,
    runtime: RuntimeDep,
) -> LLMProviderProbeResponse:
    stored = await _get_provider(runtime, payload.provider_id) if payload.provider_id else None
    dialect = payload.dialect or (stored.dialect if stored else None)
    if dialect is None:
        raise HTTPException(422, "Provide dialect or an existing provider_id to probe")
    try:
        base_url, key = _resolve_probe_credentials(runtime, payload, stored, dialect)
    except (credentials.CredentialEncryptionError, ValueError) as error:
        return LLMProviderProbeResponse(ok=False, error=str(error))
    try:
        models = await _list_models(runtime, dialect, base_url, key)
    except gateway.GatewayBillingError as error:
        return LLMProviderProbeResponse(
            ok=False,
            error=scrub_secrets(str(error), [key or ""]),
            unavailable_reason=error.reason,
            recovery_url=error.recovery_url,
        )
    except (catalog.ProviderProbeError, ValueError) as error:
        return LLMProviderProbeResponse(ok=False, error=scrub_secrets(str(error), [key or ""]))
    return LLMProviderProbeResponse(ok=True, models=models, count=len(models))


def _resolve_stored_credentials(
    runtime: Runtime, provider: db_models.LLMProvider
) -> tuple[str | None, str | None]:
    if provider.credential_source == "branch_env":
        return resolution.resolve_branch_gateway_credentials(runtime.settings)
    key: str | None = None
    if provider.api_key_ciphertext:
        key = credentials.decrypt_secret(provider.api_key_ciphertext, runtime.settings)
    return provider.base_url, key


@router.post("/{provider_id}/models")
async def refresh_provider_models(
    provider_id: UUID,
    runtime: RuntimeDep,
) -> LLMProviderModelsResponse:
    provider = await _get_provider(runtime, provider_id)
    version = provider.updated_at
    try:
        base_url, key = _resolve_stored_credentials(runtime, provider)
    except credentials.CredentialEncryptionError as error:
        raise HTTPException(400, str(error)) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    try:
        models = await _list_models(runtime, provider.dialect, base_url, key)
    except (catalog.EndpointValidationError, catalog.ProviderProbeError, ValueError) as error:
        status = 422 if isinstance(error, (catalog.EndpointValidationError, ValueError)) else 502
        raise HTTPException(status, scrub_secrets(str(error), [key or ""])) from error
    updated = await db_providers.update_llm_provider(
        runtime.sessionmaker,
        provider_id,
        expected_updated_at=version,
        cached_models_json=[model.model_dump(exclude_none=True) for model in models],
        last_tested_at=datetime.now(UTC),
    )
    if updated is None:
        raise HTTPException(404, "LLM provider not found")
    return LLMProviderModelsResponse(
        provider=_provider_view(updated),
        models=models,
        count=len(models),
    )
