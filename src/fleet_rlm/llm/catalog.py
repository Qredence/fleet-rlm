"""Check provider endpoints and list their models."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import Mapping
from typing import Annotated, Any, Literal, get_args
from urllib.parse import SplitResult, urlsplit, urlunsplit

import httpx
from dspy.lm15 import AsyncLMRouter, LM15Error, RouterConfig
from pydantic import AliasChoices, AliasPath, BaseModel, BeforeValidator, Field

from fleet_rlm.config import (
    ProviderDialect,
    ReasoningEffort,
    normalize_neon_ai_gateway_base_url,
    secure_endpoint_scheme,
)
from fleet_rlm.llm.factory import KEYLESS_API_KEY, PROVIDER_DIALECTS, format_model_and_type
from fleet_rlm.llm.gateway import (
    GatewayBillingError,
    ProviderProbeError,
    cached_gateway_decision_model,
    parse_gateway_error_payload,
    record_gateway_models,
)

_METADATA_HOSTNAMES: frozenset[str] = frozenset(
    {
        "metadata.google.internal",
        "metadata.goog",
        "metadata",
        "instance-data",
        "instance-data.ec2.internal",
    }
)
_AWS_IPV6_METADATA = ipaddress.ip_address("fd00:ec2::254")

type _IP = ipaddress.IPv4Address | ipaddress.IPv6Address


class EndpointValidationError(ValueError):
    """Raised when a provider endpoint URL fails SSRF or syntax validation."""


def _check_ip_allowed(ip: _IP, *, allow_private: bool) -> None:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if (
        ip.is_link_local  # Includes the cloud metadata address, 169.254.169.254.
        or ip.is_multicast
        or ip.is_unspecified
        or ip == _AWS_IPV6_METADATA
        or (ip.version == 4 and (ip.is_reserved or ip.packed[0] == 0))
    ):
        raise EndpointValidationError(f"Endpoint IP address {ip} is blocked by SSRF policy")
    if not allow_private and (ip.is_reserved or not ip.is_global):
        raise EndpointValidationError(
            f"Private or loopback endpoint IP {ip} is blocked "
            "(enable FLEET_ALLOW_PRIVATE_LLM_ENDPOINTS=true to allow local endpoints)"
        )


def _resolve_and_check_host(hostname: str, port: int, *, allow_private: bool) -> None:
    normalized_host = hostname.strip().rstrip(".").lower()
    if not normalized_host:
        raise EndpointValidationError("Endpoint URL must include a valid hostname")
    if normalized_host in _METADATA_HOSTNAMES:
        raise EndpointValidationError(
            f"Endpoint host {normalized_host!r} is blocked by SSRF policy"
        )

    # Check direct IP literal before DNS lookup as well.
    try:
        literal_ip = ipaddress.ip_address(normalized_host)
    except ValueError:
        literal_ip = None
    if literal_ip is not None:
        _check_ip_allowed(literal_ip, allow_private=allow_private)

    try:
        infos = socket.getaddrinfo(normalized_host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, OSError) as error:
        raise EndpointValidationError(
            f"Could not resolve endpoint host {normalized_host!r}"
        ) from error

    resolved_ips: list[_IP] = []
    for _family, _socktype, _proto, _canonname, sockaddr in infos:
        raw_ip = sockaddr[0]
        if not isinstance(raw_ip, str):
            continue
        # Strip IPv6 scope IDs like fe80::1%en0 if present.
        clean_ip = raw_ip.split("%", 1)[0]
        resolved_ips.append(ipaddress.ip_address(clean_ip))

    if not resolved_ips:
        raise EndpointValidationError(
            f"Endpoint host {normalized_host!r} resolved to no IP addresses"
        )
    for ip in resolved_ips:
        _check_ip_allowed(ip, allow_private=allow_private)


def _clean_url(url: str) -> str:
    cleaned = url.strip()
    if not cleaned:
        raise EndpointValidationError("Endpoint URL must not be empty")
    if any(ord(ch) < 32 or ch.isspace() for ch in cleaned):
        raise EndpointValidationError("Endpoint URL contains whitespace or control characters")
    return cleaned


def _split_url(url: str) -> tuple[SplitResult, str, int | None]:
    """Split a URL into its parts, host and port. The error can't quote it: it may hold a key."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as error:
        raise EndpointValidationError("Endpoint URL is malformed") from error
    if not parts.hostname:
        raise EndpointValidationError("Endpoint URL must include a hostname")
    if port == 0:
        raise EndpointValidationError("Endpoint URL port is out of range")
    return parts, parts.hostname, port


def validate_endpoint_url(url: str, *, allow_private: bool = False) -> str:
    """Validate an HTTP(S) provider endpoint URL against DNS-resolved SSRF rules."""
    parts, host, port = _split_url(_clean_url(url))
    if not secure_endpoint_scheme(parts.scheme, host):
        raise EndpointValidationError("Endpoint URL must use https, or http for a local host")
    if parts.username is not None or parts.password is not None:
        raise EndpointValidationError("Endpoint URL must not embed credentials")
    if parts.query or parts.fragment:
        raise EndpointValidationError(
            "Endpoint base URL must not contain query parameters or fragments"
        )
    default_port = 443 if parts.scheme == "https" else 80
    _resolve_and_check_host(host, port or default_port, allow_private=allow_private)
    return urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/"), "", ""))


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
