"""Provider registry routes: the server's for administrators, their own for other users."""

import asyncio
from datetime import UTC, datetime
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from fleet_rlm import db as store
from fleet_rlm import llm
from fleet_rlm.config import (
    ProviderApiMode,
    ProviderCredentialSource,
    ProviderDialect,
    normalize_neon_ai_gateway_base_url,
    scrub_secrets,
)
from fleet_rlm.http.access import PrincipalDep, require_key_manager
from fleet_rlm.http.dependencies import (
    DisplayName,
    OptionalText,
    RuntimeDep,
    display_endpoint_url,
    protect_key,
    refuse_null,
)
from fleet_rlm.runtime import Runtime

router = APIRouter(
    prefix="/providers", tags=["providers"], dependencies=[Depends(require_key_manager)]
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
    cached_models: list[llm.ProviderModel] = Field(default_factory=list)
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
    models: list[llm.ProviderModel] = Field(default_factory=list)
    count: int = 0
    error: str | None = None
    unavailable_reason: str | None = None
    recovery_url: str | None = None


class LLMProviderModelsResponse(BaseModel):
    provider: LLMProviderView
    models: list[llm.ProviderModel]
    count: int


def _provider_view(provider: store.LLMProvider) -> LLMProviderView:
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
        cached_models=llm.cached_models(provider),
        last_tested_at=provider.last_tested_at,
        created_at=provider.created_at,
        updated_at=provider.updated_at,
    )


@router.get("")
async def list_providers(runtime: RuntimeDep, principal: PrincipalDep) -> LLMProviderListResponse:
    owner = principal.key_owner
    providers = await store.list_llm_providers(runtime.sessionmaker, owner=owner)
    base = runtime.settings
    uses_server = owner is None
    return LLMProviderListResponse(
        providers=[_provider_view(provider) for provider in providers],
        dialects=[
            ProviderDialectView.model_validate(spec, from_attributes=True)
            for spec in llm.PROVIDER_DIALECTS.values()
            if uses_server or spec.hosted
        ],
        encryption_configured=llm.encryption_configured(base),
        allow_private_endpoints=uses_server and base.allow_private_llm_endpoints,
        neon_ai_gateway_configured=uses_server and base.has_neon_ai_gateway,
        neon_ai_gateway_host=(
            display_endpoint_url(base.neon_ai_gateway_base_url) if uses_server else None
        ),
    )


async def _get_provider(
    runtime: Runtime, provider_id: UUID, owner: str | None
) -> store.LLMProvider:
    provider = await store.get_llm_provider(runtime.sessionmaker, provider_id, owner=owner)
    if provider is None:
        raise HTTPException(404, "LLM provider not found")
    return provider


def _check_user_endpoint(dialect: ProviderDialect, payload: _ProviderEndpoint) -> None:
    """Keep users to official addresses, so nobody can point the server at a host of theirs."""
    if not llm.PROVIDER_DIALECTS[dialect].hosted:
        raise HTTPException(403, "Only an administrator can add this kind of provider")
    if payload.base_url is not None or payload.credential_source == "branch_env":
        raise HTTPException(403, "Only an administrator can set a custom provider address")


async def _validated_base(
    runtime: Runtime, dialect: ProviderDialect, base_url: str | None
) -> str | None:
    if base_url is None:
        if llm.PROVIDER_DIALECTS[dialect].requires_base_url or dialect == "neon_ai_gateway":
            raise HTTPException(422, f"Dialect '{dialect}' requires an explicit base_url")
        return None
    if dialect == "neon_ai_gateway":
        try:
            base_url = normalize_neon_ai_gateway_base_url(base_url)
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
    try:
        return await asyncio.to_thread(
            llm.validate_endpoint_url,
            base_url,
            allow_private=runtime.settings.allow_private_llm_endpoints,
        )
    except llm.EndpointValidationError as error:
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


@router.post("", status_code=201)
async def create_provider(
    payload: LLMProviderCreate, runtime: RuntimeDep, principal: PrincipalDep
) -> LLMProviderView:
    spec = llm.PROVIDER_DIALECTS[payload.dialect]
    if principal.key_owner is not None:
        _check_user_endpoint(payload.dialect, payload)
        if payload.submitted_key is None:
            raise HTTPException(422, "Enter an API key for this provider")
    source = _resolve_create_credential_source(payload)
    if source == "branch_env":
        base_url, ciphertext, hint = None, None, None
    else:
        base_url = await _validated_base(runtime, payload.dialect, payload.base_url)
        _require_gateway_key(payload.dialect, payload.submitted_key)
        ciphertext, hint = (
            protect_key(runtime.settings, payload.submitted_key)
            if payload.submitted_key
            else (None, None)
        )
    created = await store.create_llm_provider(
        runtime.sessionmaker,
        owner=principal.key_owner,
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
    provider: store.LLMProvider, dialect: ProviderDialect, base_url: str | None
) -> bool:
    if provider.dialect != dialect:
        return True
    default = llm.PROVIDER_DIALECTS[dialect].default_base_url or ""
    return (provider.base_url or default).rstrip("/") != (base_url or default).rstrip("/")


def _apply_branch_env_update(
    existing: store.LLMProvider,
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
    existing: store.LLMProvider,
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
        changes["api_key_ciphertext"], changes["api_key_hint"] = protect_key(
            runtime.settings, payload.submitted_key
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
    principal: PrincipalDep,
) -> LLMProviderView:
    owner = principal.key_owner
    existing = await _get_provider(runtime, provider_id, owner)
    changes = payload.model_dump(exclude_unset=True, exclude={"api_key", "clear_api_key"})
    dialect = payload.dialect or existing.dialect
    if owner is not None:
        _check_user_endpoint(dialect, payload)
        if payload.clears_key:
            raise HTTPException(422, "Replace the API key, or delete the provider")
    source = payload.credential_source or existing.credential_source
    if source == "branch_env":
        endpoint_changed = _apply_branch_env_update(existing, payload, dialect, changes)
    else:
        endpoint_changed = await _apply_explicit_update(
            runtime, existing, payload, dialect, changes
        )
    if endpoint_changed or "api_key_ciphertext" in changes:
        changes |= {"cached_models_json": [], "last_tested_at": None}
    updated = await store.update_llm_provider(
        runtime.sessionmaker,
        provider_id,
        owner=owner,
        expected_updated_at=existing.updated_at,
        **changes,
    )
    if updated is None:
        raise HTTPException(404, "LLM provider not found")
    return _provider_view(updated)


@router.delete("/{provider_id}", status_code=204)
async def delete_provider(provider_id: UUID, runtime: RuntimeDep, principal: PrincipalDep) -> None:
    deleted = await store.delete_llm_provider(
        runtime.sessionmaker, provider_id, owner=principal.key_owner
    )
    if deleted is None:
        raise HTTPException(404, "LLM provider not found")


async def _list_models(
    runtime: Runtime, dialect: ProviderDialect, base_url: str | None, key: str | None
) -> list[llm.ProviderModel]:
    """List a provider's models, once its address, given or default, passes the checks."""
    raw_base = base_url or llm.PROVIDER_DIALECTS[dialect].default_base_url or ""
    if dialect == "neon_ai_gateway" and raw_base:
        raw_base = normalize_neon_ai_gateway_base_url(raw_base)
    base = await asyncio.to_thread(
        llm.validate_endpoint_url,
        raw_base,
        allow_private=runtime.settings.allow_private_llm_endpoints,
    )
    return await llm.list_models(dialect, base, key)


def _resolve_probe_credentials(
    runtime: Runtime,
    payload: LLMProviderProbeRequest,
    stored: store.LLMProvider | None,
    dialect: ProviderDialect,
) -> tuple[str | None, str | None]:
    source = payload.credential_source or (
        stored.credential_source
        if stored is not None
        else _default_credential_source(dialect, payload)
    )
    if source == "branch_env":
        _check_branch_env(dialect, payload)
        return llm.resolve_branch_gateway_credentials(runtime.settings)
    base_url = payload.base_url
    if stored and "base_url" not in payload.model_fields_set:
        base_url = stored.base_url
    key = payload.submitted_key
    if key is None and stored and stored.api_key_ciphertext:
        if _provider_endpoint_changed(stored, dialect, base_url):
            raise HTTPException(
                422, "Enter a key for the new endpoint or probe without a saved provider"
            )
        key = llm.decrypt_secret(stored.api_key_ciphertext, runtime.settings)
    _require_gateway_key(dialect, key)
    return base_url, key


@router.post("/probe")
async def probe_provider(
    payload: LLMProviderProbeRequest, runtime: RuntimeDep, principal: PrincipalDep
) -> LLMProviderProbeResponse:
    owner = principal.key_owner
    stored = (
        await _get_provider(runtime, payload.provider_id, owner) if payload.provider_id else None
    )
    dialect = payload.dialect or (stored.dialect if stored else None)
    if dialect is None:
        raise HTTPException(422, "Provide dialect or an existing provider_id to probe")
    if owner is not None:
        _check_user_endpoint(dialect, payload)
    try:
        base_url, key = _resolve_probe_credentials(runtime, payload, stored, dialect)
    except (llm.CredentialEncryptionError, ValueError) as error:
        return LLMProviderProbeResponse(ok=False, error=str(error))
    try:
        models = await _list_models(runtime, dialect, base_url, key)
    except llm.GatewayBillingError as error:
        return LLMProviderProbeResponse(
            ok=False,
            error=scrub_secrets(str(error), [key or ""]),
            unavailable_reason=error.reason,
            recovery_url=error.recovery_url,
        )
    except (llm.ProviderProbeError, ValueError) as error:
        return LLMProviderProbeResponse(ok=False, error=scrub_secrets(str(error), [key or ""]))
    return LLMProviderProbeResponse(ok=True, models=models, count=len(models))


def _resolve_stored_credentials(
    runtime: Runtime, provider: store.LLMProvider
) -> tuple[str | None, str | None]:
    if provider.credential_source == "branch_env":
        return llm.resolve_branch_gateway_credentials(runtime.settings)
    key: str | None = None
    if provider.api_key_ciphertext:
        key = llm.decrypt_secret(provider.api_key_ciphertext, runtime.settings)
    return provider.base_url, key


@router.post("/{provider_id}/models")
async def refresh_provider_models(
    provider_id: UUID,
    runtime: RuntimeDep,
    principal: PrincipalDep,
) -> LLMProviderModelsResponse:
    provider = await _get_provider(runtime, provider_id, principal.key_owner)
    version = provider.updated_at
    try:
        base_url, key = _resolve_stored_credentials(runtime, provider)
    except llm.CredentialEncryptionError as error:
        raise HTTPException(400, str(error)) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    try:
        models = await _list_models(runtime, provider.dialect, base_url, key)
    except (llm.EndpointValidationError, llm.ProviderProbeError, ValueError) as error:
        status = 422 if isinstance(error, (llm.EndpointValidationError, ValueError)) else 502
        raise HTTPException(status, scrub_secrets(str(error), [key or ""])) from error
    updated = await store.update_llm_provider(
        runtime.sessionmaker,
        provider_id,
        owner=principal.key_owner,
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
