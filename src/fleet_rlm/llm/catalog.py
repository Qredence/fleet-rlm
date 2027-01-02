"""Ask a provider which models it offers and how hard each can think."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Annotated, Any, Literal, get_args

import httpx
from dspy.lm15 import AsyncLMRouter, LM15Error, RouterConfig
from pydantic import AliasChoices, AliasPath, BaseModel, BeforeValidator, Field

from fleet_rlm.config import ProviderDialect, ReasoningEffort, normalize_neon_ai_gateway_base_url
from fleet_rlm.llm.dialects import KEYLESS_API_KEY, PROVIDER_DIALECTS, format_model_and_type
from fleet_rlm.llm.gateway import (
    GatewayBillingError,
    ProviderProbeError,
    cached_gateway_decision_model,
    parse_gateway_error_payload,
    record_gateway_models,
)

_EFFORTS: tuple[str, ...] = get_args(ReasoningEffort.__value__)
_TIMEOUT_SECONDS = 8.0
_DISCOVERY_TIMEOUT_SECONDS = 5.0
type ModelRoleKind = Literal["chat", "decision"]


def _read_efforts(value: Any) -> tuple[str, ...]:
    if isinstance(value, dict):  # Anthropic says for each level whether it is supported.
        value = [k for k, v in value.items() if isinstance(v, dict) and v.get("supported") is True]
    return tuple(level for level in _EFFORTS if isinstance(value, list | tuple) and level in value)


# Providers disagree on optional fields, so an unexpected type counts as missing.
_Text = Annotated[
    str | None, BeforeValidator(lambda v: v.strip() or None if isinstance(v, str) else None)
]
_List = Annotated[list[Any], BeforeValidator(lambda v: v if isinstance(v, list) else [])]
_Efforts = Annotated[tuple[str, ...], BeforeValidator(_read_efforts)]


class ProviderModel(BaseModel):
    """A chat or decision model, as Fleet saves it."""

    id: str
    label: str | None = None
    owned_by: str | None = None
    efforts: _Efforts = ()
    endpoints: tuple[str, ...] = ()
    role: ModelRoleKind = "chat"
    expiration_date: str | None = None


def _is_valid_model_id(model_id: str) -> bool:
    return bool(model_id) and not any(ch.isspace() for ch in model_id) and model_id.isprintable()


class ListedModel(BaseModel):
    """What Fleet reads from one entry of a provider's model list."""

    id: str
    name: _Text = None
    display_name: _Text = Field(None, validation_alias=AliasChoices("display_name", "displayName"))
    owned_by: _Text = None
    type: _Text = None
    outputs: _List = Field([], validation_alias=AliasPath("architecture", "output_modalities"))
    methods: _List = Field([], validation_alias="supportedGenerationMethods")
    release_date: _Text = None
    efforts: _Efforts = Field(
        (),
        validation_alias=AliasChoices(
            AliasPath("capabilities", "effort"),  # Anthropic
            AliasPath("capabilities", "reasoning_effort"),  # xAI
            AliasPath("reasoning", "supported_efforts"),  # OpenRouter
            AliasPath("effort", "supported_levels"),  # DeepSeek
        ),
    )

    def answers_in_text(self) -> bool:
        return (
            _is_valid_model_id(self.id)
            and self.type in {None, "model", "language", "chat", "text"}
            and (not self.outputs or "text" in self.outputs)
            and (not self.methods or "generateContent" in self.methods)
        )


async def listed_models(
    dialect: ProviderDialect, base_url: str | None, api_key: str | None
) -> list[ListedModel]:
    """Read a provider's model list. The caller checks an address it doesn't trust first."""
    route, _ = format_model_and_type(dialect, "auto", "_")
    provider = route.partition(":")[0]
    base = (base_url or PROVIDER_DIALECTS[dialect].default_base_url or "").rstrip("/")
    if dialect == "typesafe":
        base = base.removesuffix("/v1")
    # An empty environment and a key of our own keep host keys away from the provider.
    router = AsyncLMRouter(
        RouterConfig(
            api_keys={provider: api_key or KEYLESS_API_KEY}, base_urls={provider: base}, env={}
        )
    )
    try:
        async with asyncio.timeout(_TIMEOUT_SECONDS):
            models = await router.lm(route).list_models()
    except (LM15Error, TimeoutError, ValueError) as error:
        # The message can quote the provider's reply, so name only the kind and status.
        status = getattr(error, "status", None)
        reason = f"HTTP {status}" if status else type(error).__name__
        raise ProviderProbeError(f"Could not list the provider's models ({reason})") from error
    finally:
        await router.aclose()
    if not models:
        raise ProviderProbeError("The provider listed no models")
    return [ListedModel.model_validate(m.origin.provider_data | {"id": m.id}) for m in models]


async def _list_neon_gateway_models(base_url: str, api_key: str | None) -> list[ProviderModel]:
    host = normalize_neon_ai_gateway_base_url(base_url)
    headers = {"Authorization": f"Bearer {api_key or KEYLESS_API_KEY}"}
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS, follow_redirects=False) as client:
            response = await client.get(f"{host}/v1/models", headers=headers)
    except (httpx.HTTPError, TimeoutError) as error:
        raise ProviderProbeError(
            f"Could not list the provider's models ({type(error).__name__})"
        ) from error
    payload: Any = None
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if not response.is_success:
        if 400 <= response.status_code < 500:
            reason, recovery = parse_gateway_error_payload(payload, token=api_key)
            if reason:
                raise GatewayBillingError(reason, recovery)
        raise ProviderProbeError(
            f"Could not list the provider's models (HTTP {response.status_code})"
        )
    raw_items = payload.get("data") if isinstance(payload, Mapping) else None
    if not isinstance(raw_items, list) or not raw_items:
        raise ProviderProbeError("The provider listed no models")
    return _parse_neon_gateway_items(host, raw_items, api_key)


def _gateway_item_role(item: Mapping[str, Any], endpoints: tuple[str, ...]) -> ModelRoleKind | None:
    if "/typesafe/v1/systemone" in endpoints:
        return "decision"
    features = item.get("features")
    if isinstance(features, Mapping):
        if features.get("embeddings") and not (features.get("chat") or features.get("responses")):
            return None
        if features.get("chat") or features.get("responses") or features.get("tool_call"):
            return "chat"
    if any(
        ep in endpoints
        for ep in ("/v1/chat/completions", "/openai/v1/responses", "/anthropic/v1/messages")
    ):
        return "chat"
    return "chat" if not endpoints else None


def _build_gateway_model(item: Mapping[str, Any]) -> ProviderModel | None:
    raw_id = item.get("id")
    if not isinstance(raw_id, str) or not _is_valid_model_id(raw_id):
        return None
    raw_endpoints = item.get("endpoints")
    endpoints = (
        tuple(ep for ep in raw_endpoints if isinstance(ep, str))
        if isinstance(raw_endpoints, list)
        else ()
    )
    role = _gateway_item_role(item, endpoints)
    if role is None:
        return None
    entry = ListedModel.model_validate(item)
    if role == "chat" and not entry.answers_in_text():
        return None
    raw_expiration = item.get("expiration_date")
    expiration = (
        raw_expiration.strip()
        if isinstance(raw_expiration, str) and raw_expiration.strip()
        else None
    )
    return ProviderModel(
        id=entry.id,
        label=entry.display_name or entry.name or entry.id,
        owned_by=entry.owned_by,
        efforts=entry.efforts,
        endpoints=endpoints,
        role=role,
        expiration_date=expiration,
    )


def _parse_neon_gateway_items(
    host: str, raw_items: list[Any], token: str | None
) -> list[ProviderModel]:
    models: dict[str, ProviderModel] = {}
    cache_entries: list[tuple[str, tuple[str, ...]]] = []
    expiring_ids: set[str] = set()
    first_disabled: tuple[str, str | None] | None = None
    for item in raw_items:
        if not isinstance(item, Mapping):
            continue
        if "enabled" in item and item.get("enabled") is not True:
            if first_disabled is None:
                reason, recovery = parse_gateway_error_payload(item, token=token)
                if reason:
                    first_disabled = (reason, recovery)
            continue
        parsed = _build_gateway_model(item)
        if parsed is None:
            continue
        cache_entries.append((parsed.id, parsed.endpoints))
        if parsed.expiration_date:
            expiring_ids.add(parsed.id)
        models[parsed.id] = parsed
    if not models:
        if first_disabled is not None:
            raise GatewayBillingError(first_disabled[0], first_disabled[1])
        raise ProviderProbeError("The provider listed no enabled models")
    record_gateway_models(host, cache_entries, expiring=expiring_ids)
    return sorted(models.values(), key=lambda model: (model.id.casefold(), model.id))


def discover_gateway_decision_model_sync(host: str, token: str) -> str | None:
    """Synchronously warm the gateway catalog on cold cache and return its default Jev model."""
    try:
        normalized = normalize_neon_ai_gateway_base_url(host)
    except ValueError:
        return None
    headers = {"Authorization": f"Bearer {token}"}
    try:
        with httpx.Client(timeout=_DISCOVERY_TIMEOUT_SECONDS, follow_redirects=False) as client:
            response = client.get(f"{normalized}/v1/models", headers=headers)
        if not response.is_success:
            return None
        payload = response.json()
        raw_items = payload.get("data") if isinstance(payload, Mapping) else None
        if not isinstance(raw_items, list) or not raw_items:
            return None
        _parse_neon_gateway_items(normalized, raw_items, token)
    except httpx.HTTPError, TimeoutError, ValueError, ProviderProbeError:
        return None
    return cached_gateway_decision_model(normalized)


async def list_models(
    dialect: ProviderDialect, base_url: str | None, api_key: str | None
) -> list[ProviderModel]:
    """Read a provider's chat and decision models, sorted by ID."""
    if dialect == "neon_ai_gateway":
        if not base_url:
            raise ProviderProbeError("Neon AI Gateway requires a base URL")
        return await _list_neon_gateway_models(base_url, api_key)
    role: ModelRoleKind = "decision" if dialect == "typesafe" else "chat"
    models = {
        entry.id: ProviderModel(
            id=entry.id,
            label=entry.display_name or entry.name or entry.id,
            owned_by=entry.owned_by,
            # DSPy can't turn Grok's thinking off: it sends "none" as "low".
            efforts=tuple(e for e in entry.efforts if dialect != "xai" or e != "none"),
            role=role,
        )
        for entry in await listed_models(dialect, base_url, api_key)
        if entry.answers_in_text()
    }
    return sorted(models.values(), key=lambda model: (model.id.casefold(), model.id))
