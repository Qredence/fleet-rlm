"""Provider registry routes."""

import asyncio
from datetime import UTC, datetime
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from .. import db as store
from .. import llm
from ..config import ProviderApiMode, ProviderDialect, scrub_secrets
from ..runtime import Runtime
from .access import require_provider_admin
from .dependencies import DisplayName, OptionalText, RuntimeDep, refuse_null
from .models import cached_models

router = APIRouter()


class LLMProviderView(BaseModel):
    id: UUID
    name: str
    dialect: ProviderDialect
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


class _ProviderEndpoint(BaseModel):
    model_config = ConfigDict(extra="forbid")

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

    _not_null = field_validator("name", "dialect", "api_mode", mode="before")(refuse_null)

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


class LLMProviderModelsResponse(BaseModel):
    provider: LLMProviderView
    models: list[llm.ProviderModel]
    count: int


def _provider_view(provider: store.LLMProvider) -> LLMProviderView:
    return LLMProviderView(
        id=provider.id,
        name=provider.name,
        dialect=provider.dialect,
        api_mode=provider.api_mode,
        base_url=provider.base_url,
        has_api_key=bool(provider.api_key_ciphertext),
        api_key_hint=provider.api_key_hint,
        default_model=provider.default_model,
        cached_models=cached_models(provider),
        last_tested_at=provider.last_tested_at,
        created_at=provider.created_at,
        updated_at=provider.updated_at,
    )


@router.get("/optimizations/providers")
async def list_optimization_providers(runtime: RuntimeDep) -> LLMProviderListResponse:
    providers = await store.list_llm_providers(runtime.sessionmaker)
    return LLMProviderListResponse(
        providers=[_provider_view(provider) for provider in providers],
        dialects=[
            ProviderDialectView.model_validate(spec, from_attributes=True)
            for spec in llm.PROVIDER_DIALECTS.values()
        ],
        encryption_configured=llm.encryption_configured(runtime.settings),
        allow_private_endpoints=runtime.settings.allow_private_llm_endpoints,
    )


async def _get_provider(runtime: Runtime, provider_id: UUID) -> store.LLMProvider:
    provider = await store.get_llm_provider(runtime.sessionmaker, provider_id)
    if provider is None:
        raise HTTPException(404, "LLM provider not found")
    return provider


async def _validated_base(
    runtime: Runtime, dialect: ProviderDialect, base_url: str | None
) -> str | None:
    if base_url is None:
        if llm.PROVIDER_DIALECTS[dialect].requires_base_url:
            raise HTTPException(422, f"Dialect '{dialect}' requires an explicit base_url")
        return None
    try:
        return await asyncio.to_thread(
            llm.validate_endpoint_url,
            base_url,
            allow_private=runtime.settings.allow_private_llm_endpoints,
        )
    except llm.EndpointValidationError as error:
        raise HTTPException(422, str(error)) from error


def _protected_key(runtime: Runtime, key: str | None) -> tuple[str | None, str | None]:
    """Encrypt a key and return it with the hint that Settings shows."""
    if key is None:
        return None, None
    if not llm.encryption_configured(runtime.settings):
        raise HTTPException(
            400,
            "FLEET_CREDENTIALS_ENCRYPTION_KEY must be configured on the server to save API "
            "keys (keyless local endpoints like Ollama/vLLM work without an API key).",
        )
    try:
        ciphertext = llm.encrypt_secret(key, runtime.settings)
    except llm.CredentialEncryptionError as error:
        raise HTTPException(400, str(error)) from error
    return ciphertext, llm.mask_secret_hint(key)


@router.post(
    "/optimizations/providers",
    status_code=201,
    dependencies=[Depends(require_provider_admin)],
)
async def create_optimization_provider(
    payload: LLMProviderCreate,
    runtime: RuntimeDep,
) -> LLMProviderView:
    spec = llm.PROVIDER_DIALECTS[payload.dialect]
    base_url = await _validated_base(runtime, payload.dialect, payload.base_url)
    ciphertext, hint = _protected_key(runtime, payload.submitted_key)
    created = await store.create_llm_provider(
        runtime.sessionmaker,
        name=payload.name,
        dialect=payload.dialect,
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


@router.patch(
    "/optimizations/providers/{provider_id}",
    dependencies=[Depends(require_provider_admin)],
)
async def update_optimization_provider(
    provider_id: UUID,
    payload: LLMProviderUpdate,
    runtime: RuntimeDep,
) -> LLMProviderView:
    existing = await _get_provider(runtime, provider_id)
    changes = payload.model_dump(exclude_unset=True, exclude={"api_key", "clear_api_key"})
    dialect = payload.dialect or existing.dialect
    endpoint_changed = False
    if changes.keys() & {"base_url", "dialect"}:
        base_url = await _validated_base(
            runtime, dialect, changes.get("base_url", existing.base_url)
        )
        endpoint_changed = _provider_endpoint_changed(existing, dialect, base_url)
        if "base_url" in changes:
            changes["base_url"] = base_url
    if payload.clears_key:
        changes |= {"api_key_ciphertext": None, "api_key_hint": None}
    elif payload.submitted_key:
        changes["api_key_ciphertext"], changes["api_key_hint"] = _protected_key(
            runtime, payload.submitted_key
        )
    elif endpoint_changed and existing.api_key_ciphertext:
        raise HTTPException(422, "Replace or clear the saved API key when changing the endpoint")
    if endpoint_changed or "api_key_ciphertext" in changes:
        changes |= {"cached_models_json": [], "last_tested_at": None}
    updated = await store.update_llm_provider(
        runtime.sessionmaker, provider_id, expected_updated_at=existing.updated_at, **changes
    )
    if updated is None:
        raise HTTPException(404, "LLM provider not found")
    return _provider_view(updated)


@router.delete(
    "/optimizations/providers/{provider_id}",
    status_code=204,
    dependencies=[Depends(require_provider_admin)],
)
async def delete_optimization_provider(provider_id: UUID, runtime: RuntimeDep) -> None:
    deleted = await store.delete_llm_provider(runtime.sessionmaker, provider_id)
    if deleted is None:
        raise HTTPException(404, "LLM provider not found")


async def _list_models(
    runtime: Runtime, dialect: ProviderDialect, base_url: str | None, key: str | None
) -> list[llm.ProviderModel]:
    """List a provider's models, once its address, given or default, passes the checks."""
    base = await asyncio.to_thread(
        llm.validate_endpoint_url,
        base_url or llm.PROVIDER_DIALECTS[dialect].default_base_url or "",
        allow_private=runtime.settings.allow_private_llm_endpoints,
    )
    return await llm.list_models(dialect, base, key)


@router.post(
    "/optimizations/providers/probe",
    dependencies=[Depends(require_provider_admin)],
)
async def probe_optimization_provider(
    payload: LLMProviderProbeRequest,
    runtime: RuntimeDep,
) -> LLMProviderProbeResponse:
    stored = await _get_provider(runtime, payload.provider_id) if payload.provider_id else None
    dialect = payload.dialect or (stored.dialect if stored else None)
    if dialect is None:
        raise HTTPException(422, "Provide dialect or an existing provider_id to probe")
    base_url = payload.base_url
    if stored and "base_url" not in payload.model_fields_set:
        base_url = stored.base_url
    key = payload.submitted_key
    if key is None and stored and stored.api_key_ciphertext:
        if _provider_endpoint_changed(stored, dialect, base_url):
            raise HTTPException(
                422, "Enter a key for the new endpoint or probe without a saved provider"
            )
        try:
            key = llm.decrypt_secret(stored.api_key_ciphertext, runtime.settings)
        except llm.CredentialEncryptionError as error:
            return LLMProviderProbeResponse(ok=False, error=str(error))
    try:
        models = await _list_models(runtime, dialect, base_url, key)
    except (llm.ProviderProbeError, ValueError) as error:
        return LLMProviderProbeResponse(ok=False, error=scrub_secrets(str(error), [key or ""]))
    return LLMProviderProbeResponse(ok=True, models=models, count=len(models))


@router.post(
    "/optimizations/providers/{provider_id}/models",
    dependencies=[Depends(require_provider_admin)],
)
async def refresh_optimization_provider_models(
    provider_id: UUID,
    runtime: RuntimeDep,
) -> LLMProviderModelsResponse:
    provider = await _get_provider(runtime, provider_id)
    version = provider.updated_at
    key: str | None = None
    if provider.api_key_ciphertext:
        try:
            key = llm.decrypt_secret(provider.api_key_ciphertext, runtime.settings)
        except llm.CredentialEncryptionError as error:
            raise HTTPException(400, str(error)) from error
    try:
        models = await _list_models(runtime, provider.dialect, provider.base_url, key)
    except (llm.EndpointValidationError, llm.ProviderProbeError) as error:
        status = 422 if isinstance(error, llm.EndpointValidationError) else 502
        raise HTTPException(status, scrub_secrets(str(error), [key or ""])) from error
    updated = await store.update_llm_provider(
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
