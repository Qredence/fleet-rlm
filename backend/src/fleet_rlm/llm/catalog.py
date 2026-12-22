"""Ask a provider which models it offers."""

from __future__ import annotations

import asyncio
import json
from typing import Annotated, Any

import httpx
from pydantic import AliasChoices, AliasPath, BaseModel, BeforeValidator, Field

from ..config import ProviderDialect
from .dialects import PROVIDER_DIALECTS, ProviderDialectSpec
from .endpoints import EndpointValidationError, validate_endpoint_url

_MAX_MODELS_RESPONSE_BYTES = 2 * 1024 * 1024
_ANTHROPIC_VERSION = "2023-06-01"


class ProviderProbeError(RuntimeError):
    """Raised when probing a provider /models endpoint fails."""


def _build_models_request(
    spec: ProviderDialectSpec,
    validated_base: str,
    api_key: str | None,
) -> tuple[str, dict[str, str], dict[str, str]]:
    base = validated_base.rstrip("/")
    headers: dict[str, str] = {"Accept": "application/json"}
    params: dict[str, str] = {}

    if spec.dialect == "anthropic":
        headers["anthropic-version"] = _ANTHROPIC_VERSION
        if api_key:
            headers["x-api-key"] = api_key
        params["limit"] = "1000"
        url = f"{base}/models"
    elif spec.dialect == "gemini":
        if api_key:
            headers["x-goog-api-key"] = api_key
        params["pageSize"] = "1000"
        url = f"{base}/models"
    elif spec.dialect == "typesafe":
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        url = f"{base}/models" if base.endswith("/v1") else f"{base}/v1/models"
    else:
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        url = f"{base}/models"
    return url, params, headers


class ProviderModel(BaseModel):
    id: str
    label: str | None = None
    owned_by: str | None = None


def _text_or_none(value: Any) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def _list_or_empty(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


# Providers disagree on optional fields, so an unexpected type counts as missing.
_LooseText = Annotated[str | None, BeforeValidator(_text_or_none)]
_LooseList = Annotated[list[Any], BeforeValidator(_list_or_empty)]


class ListedModel(BaseModel):
    """What Fleet reads from one entry of a provider's /models response."""

    id: _LooseText = None
    name: _LooseText = None
    display_name: _LooseText = Field(
        None, validation_alias=AliasChoices("display_name", "displayName")
    )
    owned_by: _LooseText = None
    type: _LooseText = None
    outputs: _LooseList = Field([], validation_alias=AliasPath("architecture", "output_modalities"))
    methods: _LooseList = Field([], validation_alias="supportedGenerationMethods")
    release_date: _LooseText = None

    def chat_model(self) -> ProviderModel | None:
        """Return the model, or None if its ID is unusable or it can't answer in text."""
        model_id = self.id or (self.name or "").removeprefix("models/")
        if (
            not model_id
            or " " in model_id
            or not model_id.isprintable()
            or self.type not in {None, "model", "language", "chat", "text"}
            or (self.outputs and "text" not in self.outputs)
            or (self.methods and "generateContent" not in self.methods)
        ):
            return None
        label = self.display_name or (self.id and self.name) or model_id
        return ProviderModel(id=model_id, label=label, owned_by=self.owned_by)


def listed_models(payload: Any) -> list[ListedModel]:
    """Read every entry of a provider's /models response."""
    if not isinstance(payload, dict):
        raise ProviderProbeError("Provider /models response must be a JSON object")
    entries = payload.get("data")
    if entries is None:
        entries = payload.get("models")
    if not isinstance(entries, list):
        raise ProviderProbeError("Provider /models response did not include a model list")
    return [ListedModel.model_validate(entry) for entry in entries if isinstance(entry, dict)]


def parse_models(payload: Any) -> list[ProviderModel]:
    """Read the chat models from a provider's /models response, sorted by ID."""
    models = {model.id: model for entry in listed_models(payload) if (model := entry.chat_model())}
    return sorted(models.values(), key=lambda model: (model.id.casefold(), model.id))


async def _read_models(
    url: str, params: dict[str, str], headers: dict[str, str], timeout: float
) -> bytes:
    async with (
        httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client,
        client.stream("GET", url, params=params, headers=headers) as response,
    ):
        if 300 <= response.status_code < 400:
            raise ProviderProbeError(
                f"Provider endpoint attempted an HTTP redirect ({response.status_code}), "
                "which is disallowed"
            )
        if response.status_code >= 400:
            raise ProviderProbeError(f"Provider /models returned HTTP {response.status_code}")
        body = bytearray()
        async for chunk in response.aiter_bytes():
            body.extend(chunk)
            if len(body) > _MAX_MODELS_RESPONSE_BYTES:
                raise ProviderProbeError("Provider /models response exceeded the 2 MiB size limit")
    return bytes(body)


async def fetch_provider_models(
    dialect: ProviderDialect,
    base_url: str | None,
    api_key: str | None = None,
    *,
    allow_private: bool = False,
    timeout: float = 8.0,
) -> list[ProviderModel]:
    """Probe a provider's /models endpoint safely (SSRF-checked, no redirects, 2 MiB cap)."""
    spec = PROVIDER_DIALECTS[dialect]
    effective_base = (base_url or "").strip() or spec.default_base_url
    if not effective_base:
        raise EndpointValidationError(f"Dialect {dialect!r} requires an explicit base_url")
    validated_base = await asyncio.to_thread(
        validate_endpoint_url, effective_base, allow_private=allow_private
    )
    url, params, headers = _build_models_request(
        spec, validated_base, (api_key or "").strip() or None
    )
    try:
        async with asyncio.timeout(timeout + 1.0):
            body = await _read_models(url, params, headers, timeout)
    except TimeoutError as error:
        raise ProviderProbeError(f"Timed out probing provider after {timeout:.1f}s") from error
    except httpx.HTTPError as error:
        raise ProviderProbeError(
            f"Could not connect to provider endpoint ({type(error).__name__})"
        ) from error
    try:
        return parse_models(json.loads(body))
    except ValueError as error:
        raise ProviderProbeError("Provider /models returned invalid JSON") from error
