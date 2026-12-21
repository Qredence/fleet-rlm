"""Encrypted LLM provider registry, SSRF guard, /models discovery, and DSPy LM factory."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import json
import os
import secrets
import socket
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, cast
from urllib.parse import urlsplit, urlunsplit

import dspy
import httpx
from cryptography.fernet import Fernet, InvalidToken
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, SecretStr, field_validator

from .config import ProviderApiMode, ProviderDialect, Settings, optimizer_settings_secrets


class RoleModelConfig(BaseModel):
    """Host-only credentials shared by the worker and job supervisor."""

    model_config = ConfigDict(frozen=True, hide_input_in_errors=True, str_strip_whitespace=True)

    model: str = Field(min_length=1)
    dialect: str | None = None
    api_mode: ProviderApiMode = "auto"
    api_key: str | None = Field(default=None, repr=False)
    base_url: str | None = Field(
        default=None, repr=False, validation_alias=AliasChoices("base_url", "api_base")
    )
    provider_name: str | None = Field(
        default=None, validation_alias=AliasChoices("provider_name", "name")
    )
    timeout: float | None = Field(default=None, strict=True, gt=0, allow_inf_nan=False)
    reasoning_effort: Literal["low", "medium", "high", "xhigh"] | None = None

    @field_validator("dialect", "api_mode", mode="before")
    @classmethod
    def normalize_provider(cls, value, info):
        if isinstance(value, str):
            value = value.strip().lower()
        if value is None or value == "":
            return "auto" if info.field_name == "api_mode" else None
        return value

    @field_validator("api_key", "base_url", "provider_name")
    @classmethod
    def empty_as_none(cls, value):
        return value or None


def optimizer_secrets[K: str](
    settings: Settings,
    database_url: str | None = None,
    roles: Mapping[K, RoleModelConfig] | None = None,
) -> list[str]:
    """Collect provider secrets for redaction in both supervisor and worker outputs."""
    secrets = optimizer_settings_secrets(settings, database_url)
    for spec in (roles or {}).values():
        if spec.api_key:
            secrets.append(spec.api_key)
        if spec.base_url:
            try:
                parsed = urlsplit(spec.base_url)
                if parsed.password or parsed.username:
                    secrets.append(spec.base_url)
                    if parsed.password:
                        secrets.append(parsed.password)
            except ValueError:
                continue
    for env_key in (
        "TYPESAFE_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "OPENROUTER_API_KEY",
        "XAI_API_KEY",
        "GROQ_API_KEY",
        "DEEPSEEK_API_KEY",
    ):
        env_val = os.environ.get(env_key)
        if env_val:
            secrets.append(env_val)
    return list(dict.fromkeys(s for s in secrets if len(s) >= 4))


# Registered providers without a stored key send this placeholder so DSPy never falls
# back to a host provider environment key.
KEYLESS_API_KEY = "fleet-keyless"
_MAX_MODELS_RESPONSE_BYTES = 2 * 1024 * 1024
_ANTHROPIC_VERSION = "2023-06-01"
_METADATA_HOSTNAMES: frozenset[str] = frozenset(
    {
        "metadata.google.internal",
        "metadata.goog",
        "metadata",
        "instance-data",
        "instance-data.ec2.internal",
    }
)
_ALWAYS_BLOCKED_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    ipaddress.ip_network("169.254.0.0/16"),  # IPv4 link-local / cloud IMDS
    ipaddress.ip_network("0.0.0.0/8"),  # Unspecified / current network
    ipaddress.ip_network("224.0.0.0/4"),  # IPv4 multicast
    ipaddress.ip_network("240.0.0.0/4"),  # IPv4 reserved / broadcast
    ipaddress.ip_network("fe80::/10"),  # IPv6 link-local
    ipaddress.ip_network("fd00:ec2::254/128"),  # AWS IPv6 IMDS
    ipaddress.ip_network("ff00::/8"),  # IPv6 multicast
    ipaddress.ip_network("::/128"),  # IPv6 unspecified
)
_PRIVATE_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    ipaddress.ip_network("127.0.0.0/8"),  # IPv4 loopback
    ipaddress.ip_network("10.0.0.0/8"),  # RFC1918
    ipaddress.ip_network("172.16.0.0/12"),  # RFC1918
    ipaddress.ip_network("192.168.0.0/16"),  # RFC1918
    ipaddress.ip_network("100.64.0.0/10"),  # CGNAT
    ipaddress.ip_network("::1/128"),  # IPv6 loopback
    ipaddress.ip_network("fc00::/7"),  # IPv6 unique local
)
_KNOWN_KEY_PREFIXES: tuple[str, ...] = (
    "sk-proj-",
    "sk-ant-",
    "sk-or-v1-",
    "sk-or-",
    "sk-",
    "gsk_",
    "xai-",
    "AIza",
    "ts_",
    "napi_",
    "dtn_",
    "tvly-",
)


class CredentialEncryptionError(RuntimeError):
    """Raised when provider credentials cannot be encrypted or decrypted."""


class EndpointValidationError(ValueError):
    """Raised when a provider or database endpoint URL fails SSRF or syntax validation."""


class ProviderProbeError(RuntimeError):
    """Raised when probing a provider /models endpoint fails."""


@dataclass(frozen=True, slots=True)
class ProviderDialectSpec:
    dialect: ProviderDialect
    label: str
    default_base_url: str | None
    default_api_mode: ProviderApiMode = "auto"
    auth_scheme: Literal["bearer", "x-api-key", "x-goog-api-key"] = "bearer"
    requires_api_key: bool = True
    requires_base_url: bool = False
    models_path: str = "/models"
    supports_api_mode: bool = False

    @property
    def dspy_prefix(self) -> str:
        return "openai" if self.dialect == "openai_compatible" else self.dialect


PROVIDER_DIALECTS: dict[ProviderDialect, ProviderDialectSpec] = {
    spec.dialect: spec
    for spec in (
        ProviderDialectSpec(
            "openai", "OpenAI", "https://api.openai.com/v1", supports_api_mode=True
        ),
        ProviderDialectSpec(
            "openai_compatible",
            "OpenAI-Compatible Gateway",
            None,
            default_api_mode="chat",
            requires_api_key=False,
            requires_base_url=True,
            supports_api_mode=True,
        ),
        ProviderDialectSpec(
            "anthropic", "Anthropic", "https://api.anthropic.com/v1", auth_scheme="x-api-key"
        ),
        ProviderDialectSpec(
            "gemini",
            "Google Gemini",
            "https://generativelanguage.googleapis.com/v1beta",
            auth_scheme="x-goog-api-key",
        ),
        ProviderDialectSpec("openrouter", "OpenRouter", "https://openrouter.ai/api/v1"),
        ProviderDialectSpec("xai", "xAI", "https://api.x.ai/v1"),
        ProviderDialectSpec("groq", "Groq", "https://api.groq.com/openai/v1"),
        ProviderDialectSpec("deepseek", "DeepSeek", "https://api.deepseek.com"),
        ProviderDialectSpec(
            "ollama",
            "Ollama",
            "http://localhost:11434/v1",
            default_api_mode="chat",
            requires_api_key=False,
        ),
        ProviderDialectSpec(
            "vllm",
            "vLLM",
            "http://localhost:8000/v1",
            default_api_mode="chat",
            requires_api_key=False,
        ),
        ProviderDialectSpec(
            "typesafe",
            "TypeSafe (Jev)",
            "https://api.typesafe.ai",
            models_path="/v1/models",
        ),
    )
}


def _extract_raw_key(source: Settings | SecretStr | str | None) -> str | None:
    if source is None:
        return None
    if isinstance(source, Settings):
        if source.credentials_encryption_key is None:
            return None
        raw = source.credentials_encryption_key.get_secret_value().strip()
        return raw or None
    if isinstance(source, SecretStr):
        raw = source.get_secret_value().strip()
        return raw or None
    raw = source.strip()
    return raw or None


def encryption_configured(settings: Settings | SecretStr | str | None) -> bool:
    """Return True if a non-empty credentials encryption key is configured."""
    return _extract_raw_key(settings) is not None


def _build_fernet(source: Settings | SecretStr | str | None, salt: bytes) -> Fernet:
    raw = _extract_raw_key(source)
    if not raw:
        raise CredentialEncryptionError(
            "FLEET_CREDENTIALS_ENCRYPTION_KEY must be configured to store encrypted API keys"
        )
    try:
        return Fernet(raw.encode("ascii"))
    except (ValueError, UnicodeEncodeError):
        if not salt or len(raw) < 16:
            raise CredentialEncryptionError(
                "FLEET_CREDENTIALS_ENCRYPTION_KEY must be a valid Fernet key "
                "or a passphrase of at least 16 characters"
            ) from None
        key = hashlib.pbkdf2_hmac("sha256", raw.encode("utf-8"), salt, 600_000, dklen=32)
        derived = base64.urlsafe_b64encode(key)
        return Fernet(derived)


def encrypt_secret(plaintext: str, key_source: Settings | SecretStr | str | None) -> str:
    """Encrypt a plaintext API key using Fernet authenticated encryption."""
    cleaned = plaintext.strip()
    if not cleaned:
        raise CredentialEncryptionError("Cannot encrypt an empty secret")
    salt = secrets.token_bytes(16)
    fernet = _build_fernet(key_source, salt)
    token = fernet.encrypt(cleaned.encode("utf-8")).decode("ascii")
    return f"v1.{salt.hex()}.{token}"


def decrypt_secret(ciphertext: str, key_source: Settings | SecretStr | str | None) -> str:
    """Decrypt a stored Fernet ciphertext back to its plaintext API key."""
    cleaned = ciphertext.strip()
    if not cleaned:
        raise CredentialEncryptionError("Stored ciphertext is empty")
    try:
        salt = b""
        if cleaned.startswith("v1."):
            _, salt_hex, cleaned = cleaned.split(".", 2)
            salt = bytes.fromhex(salt_hex)
            if len(salt) != 16:
                raise ValueError("Invalid credential salt")
        fernet = _build_fernet(key_source, salt)
        return fernet.decrypt(cleaned.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, UnicodeDecodeError) as error:
        raise CredentialEncryptionError(
            "Could not decrypt stored provider credential; verify FLEET_CREDENTIALS_ENCRYPTION_KEY"
        ) from error


def mask_secret_hint(secret: str | None) -> str | None:
    """Return a safe write-only hint (e.g. 'sk-...9a4f') without leaking the raw secret."""
    if secret is None:
        return None
    cleaned = secret.strip()
    if not cleaned:
        return None
    if len(cleaned) <= 4:
        return "****"
    if len(cleaned) <= 8:
        return f"***{cleaned[-2:]}"
    for prefix in _KNOWN_KEY_PREFIXES:
        if cleaned.startswith(prefix) and len(cleaned) > len(prefix) + 4:
            return f"{prefix}...{cleaned[-4:]}"
    return f"{cleaned[:3]}...{cleaned[-4:]}"


def _unwrap_ip(
    addr: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def _check_ip_allowed(
    addr: ipaddress.IPv4Address | ipaddress.IPv6Address, *, allow_private: bool
) -> None:
    ip = _unwrap_ip(addr)
    if (
        ip.is_link_local
        or ip.is_unspecified
        or ip.is_multicast
        or any(ip in net for net in _ALWAYS_BLOCKED_NETWORKS)
    ):
        raise EndpointValidationError(f"Endpoint IP address {ip} is blocked by SSRF policy")
    if not allow_private and (
        ip.is_loopback
        or ip.is_private
        or ip.is_reserved
        or any(ip in net for net in _PRIVATE_NETWORKS)
    ):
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

    resolved_ips: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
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


def _endpoint_scheme(raw_scheme: str, hostname: str | None, schemes: Sequence[str]) -> str:
    allowed_schemes = {scheme.lower() for scheme in schemes}
    if hostname not in {"localhost", "127.0.0.1", "::1"}:
        allowed_schemes.discard("http")
    scheme = raw_scheme.lower()
    if scheme not in allowed_schemes:
        allowed_text = ", ".join(sorted(allowed_schemes))
        raise EndpointValidationError(
            f"Unsupported URL scheme {raw_scheme!r} (allowed: {allowed_text})"
        )
    return scheme


def validate_endpoint_url(
    url: str,
    *,
    allow_private: bool = False,
    schemes: Sequence[str] = ("https", "http"),
) -> str:
    """Validate an HTTP(S) provider endpoint URL against DNS-resolved SSRF rules."""
    cleaned = url.strip()
    if not cleaned:
        raise EndpointValidationError("Endpoint URL must not be empty")
    if any(ord(ch) < 32 or ch.isspace() for ch in cleaned):
        raise EndpointValidationError(
            "Endpoint URL contains invalid whitespace or control characters"
        )
    try:
        parsed = urlsplit(cleaned)
    except ValueError as error:
        raise EndpointValidationError(f"Malformed endpoint URL: {error}") from error

    scheme = _endpoint_scheme(parsed.scheme, parsed.hostname, schemes)
    if parsed.username is not None or parsed.password is not None:
        raise EndpointValidationError("Endpoint URL must not embed credentials")
    if parsed.query or parsed.fragment:
        raise EndpointValidationError(
            "Endpoint base URL must not contain query parameters or fragments"
        )
    if not parsed.hostname:
        raise EndpointValidationError("Endpoint URL must include a hostname")
    try:
        port = parsed.port
    except ValueError as error:
        raise EndpointValidationError("Endpoint URL contains an invalid port") from error
    if port == 0:
        raise EndpointValidationError("Endpoint URL port is out of range")

    effective_port = port if port is not None else (443 if scheme == "https" else 80)
    _resolve_and_check_host(parsed.hostname, effective_port, allow_private=allow_private)
    path = parsed.path.rstrip("/")
    return urlunsplit((scheme, parsed.netloc, path, "", ""))


def validate_database_url(url: str, *, allow_private: bool = False) -> str:
    """Validate and normalize a PostgreSQL URL against DNS-resolved SSRF rules."""
    raw = url.strip()
    if not raw:
        raise EndpointValidationError("Database URL must not be empty")
    if any(ord(ch) < 32 or ch.isspace() for ch in raw):
        raise EndpointValidationError(
            "Database URL contains invalid whitespace or control characters"
        )
    if raw.startswith("postgresql://"):
        normalized = raw.replace("postgresql://", "postgresql+psycopg://", 1)
    elif raw.startswith("postgresql+psycopg://"):
        normalized = raw
    else:
        raise EndpointValidationError(
            "Database URL must start with postgresql:// or postgresql+psycopg://"
        )
    try:
        parsed = urlsplit(normalized)
    except ValueError as error:
        raise EndpointValidationError(f"Malformed database URL: {error}") from error
    if not parsed.hostname:
        raise EndpointValidationError("Database URL must include a hostname")
    try:
        port = parsed.port
    except ValueError as error:
        raise EndpointValidationError("Database URL contains an invalid port") from error
    if port == 0:
        raise EndpointValidationError("Database URL port is out of range")

    effective_port = port if port is not None else 5432
    _resolve_and_check_host(parsed.hostname, effective_port, allow_private=allow_private)
    return normalized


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


def _is_valid_model_id(value: Any) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and not any(ch.isspace() or not ch.isprintable() for ch in value)
    )


def _normalize_models_payload(dialect: ProviderDialect, payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        raise ProviderProbeError("Provider /models response must be a JSON object")

    raw_items: Any
    if dialect == "gemini":
        raw_items = payload.get("models")
    else:
        raw_items = payload.get("data")
        if raw_items is None and isinstance(payload.get("models"), list):
            raw_items = payload.get("models")

    if not isinstance(raw_items, list):
        raise ProviderProbeError("Provider /models response did not include a model list")

    by_id: dict[str, dict[str, Any]] = {}
    for entry in raw_items:
        if not isinstance(entry, dict):
            continue
        if dialect == "gemini":
            raw_name = entry.get("name")
            if not isinstance(raw_name, str) or not raw_name.strip():
                continue
            model_id = raw_name.strip().removeprefix("models/")
            if not _is_valid_model_id(model_id):
                continue
            methods = entry.get("supportedGenerationMethods")
            if isinstance(methods, list) and methods and "generateContent" not in methods:
                continue
            label = entry.get("displayName")
            item: dict[str, Any] = {
                "id": model_id,
                "label": label.strip() if isinstance(label, str) and label.strip() else model_id,
            }
            by_id[model_id] = item
            continue

        raw_id = entry.get("id") or entry.get("name")
        if not _is_valid_model_id(raw_id):
            continue
        assert isinstance(raw_id, str)
        model_type = entry.get("type")
        if (
            isinstance(model_type, str)
            and model_type
            and model_type not in {"model", "language", "chat", "text"}
        ):
            continue
        architecture = entry.get("architecture")
        output = architecture.get("output_modalities") if isinstance(architecture, dict) else None
        if isinstance(output, list) and output and "text" not in output:
            continue

        display_name = entry.get("display_name") or entry.get("name")
        label = (
            display_name.strip()
            if isinstance(display_name, str) and display_name.strip()
            else raw_id
        )
        normalized: dict[str, Any] = {"id": raw_id, "label": label}
        owned_by = entry.get("owned_by")
        if isinstance(owned_by, str) and owned_by.strip():
            normalized["owned_by"] = owned_by.strip()
        by_id[raw_id] = normalized

    return sorted(by_id.values(), key=lambda item: (item["id"].casefold(), item["id"]))


async def fetch_provider_models(
    dialect: ProviderDialect,
    base_url: str | None,
    api_key: str | None = None,
    *,
    allow_private: bool = False,
    timeout: float = 8.0,
) -> list[dict[str, Any]]:
    """Probe a provider's /models endpoint safely (SSRF-checked, no redirects, 2 MiB cap)."""
    spec = PROVIDER_DIALECTS.get(dialect)
    if spec is None:
        raise ValueError(f"Unsupported provider dialect: {dialect!r}")

    effective_base = (base_url or "").strip() or spec.default_base_url
    if not effective_base:
        raise EndpointValidationError(f"Dialect {dialect!r} requires an explicit base_url")
    validated_base = await asyncio.to_thread(
        validate_endpoint_url, effective_base, allow_private=allow_private
    )

    cleaned_key = api_key.strip() if isinstance(api_key, str) and api_key.strip() else None
    url, params, headers = _build_models_request(spec, validated_base, cleaned_key)

    try:
        async with (
            asyncio.timeout(timeout + 1.0),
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
            chunks = bytearray()
            async for chunk in response.aiter_bytes():
                chunks.extend(chunk)
                if len(chunks) > _MAX_MODELS_RESPONSE_BYTES:
                    raise ProviderProbeError(
                        "Provider /models response exceeded the 2 MiB size limit"
                    )
    except ProviderProbeError:
        raise
    except TimeoutError as error:
        raise ProviderProbeError(f"Timed out probing provider after {timeout:.1f}s") from error
    except httpx.HTTPError as error:
        raise ProviderProbeError(
            f"Could not connect to provider endpoint ({type(error).__name__})"
        ) from error

    try:
        payload = json.loads(chunks.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ProviderProbeError("Provider /models returned invalid JSON") from error

    return _normalize_models_payload(dialect, payload)


_OPENAI_COMPAT_DIALECTS = frozenset({"openai_compatible", "openai-compatible", "openai-chat"})
_OPENAI_MODEL_PREFIXES = ("openai-chat:", "openai-chat/", "openai:", "openai/")


def _model_id_without_prefix(model: str, prefixes: Sequence[str]) -> str:
    for prefix in prefixes:
        if model.lower().startswith(prefix):
            model = model[len(prefix) :]
            break
    if not model:
        raise ValueError("model must include a non-empty model identifier")
    return model


def _openai_model_and_type(
    model: str, api_mode: ProviderApiMode, *, compatible: bool
) -> tuple[str, ProviderApiMode]:
    bare = _model_id_without_prefix(model, _OPENAI_MODEL_PREFIXES)
    chat_prefix = model.lower().startswith(("openai-chat:", "openai-chat/"))
    if api_mode == "chat" or (api_mode == "auto" and (compatible or chat_prefix)):
        return f"openai-chat:{bare}", "chat"
    # Colon-qualified routing keeps a namespaced model ID intact for native Responses.
    separator = ":" if "/" in bare else "/"
    return f"openai{separator}{bare}", api_mode


def _format_model_and_type(
    dialect: str | None, api_mode: ProviderApiMode, model: str
) -> tuple[str, ProviderApiMode]:
    cleaned = model.strip()
    if not cleaned:
        raise ValueError("model must be a non-empty string")

    normalized = (dialect or "").strip().lower()
    if not normalized:
        # CLI credentials may already identify a native or configured DSPy route.
        return cleaned, api_mode
    if normalized == "openai" or normalized in _OPENAI_COMPAT_DIALECTS:
        return _openai_model_and_type(cleaned, api_mode, compatible=normalized != "openai")

    if normalized == "sglang":
        # DSPy requires the colon form for this CLI-only dialect.
        bare = _model_id_without_prefix(cleaned, ("sglang:", "sglang/"))
        return f"sglang:{bare}", api_mode

    if normalized not in PROVIDER_DIALECTS:
        # The standalone CLI also accepts lm15/custom provider aliases outside the registry.
        if cleaned.lower().startswith((f"{normalized}:", f"{normalized}/")):
            return cleaned, api_mode
        return f"{normalized}/{cleaned}", api_mode

    spec = PROVIDER_DIALECTS[cast(ProviderDialect, normalized)]
    prefix = spec.dspy_prefix
    bare = _model_id_without_prefix(cleaned, (f"{prefix}:", f"{prefix}/"))
    if normalized == "gemini":
        bare = _model_id_without_prefix(bare, ("models/",))
    mode = "auto" if api_mode == "responses" and not spec.supports_api_mode else api_mode
    # lm15 resolves `provider:model` for every built-in provider; vLLM, SGLang and
    # TypeSafe do not resolve the slash form natively.
    return f"{prefix}:{bare}", mode


FLOATING_DECISION_MODELS: frozenset[str] = frozenset(
    {"typesafe:jev-latest", "typesafe:jev-preview"}
)
_FLOATING_JEV_ALIASES: frozenset[str] = frozenset({"jev-latest", "jev-preview"})


def normalize_decision_model(
    model: str | None,
    *,
    dialect: str | None = None,
    api_mode: ProviderApiMode = "auto",
) -> str | None:
    if not isinstance(model, str):
        return None
    cleaned = model.strip()
    if not cleaned:
        return None
    if dialect:
        try:
            normalized, _ = _format_model_and_type(dialect, api_mode, cleaned)
        except ValueError:
            return None
        return normalized
    lower = cleaned.lower()
    if lower.startswith(("typesafe:", "typesafe/")):
        bare = cleaned[9:].strip()
        return f"typesafe:{bare}" if bare else None
    return cleaned


def is_floating_decision_model(model: str | None, *, dialect: str | None = None) -> bool:
    cleaned = normalize_decision_model(model, dialect=dialect)
    if cleaned is None:
        return False
    lower = cleaned.lower()
    if lower.startswith("provider/"):
        parts = cleaned.split("/", 2)
        return len(parts) == 3 and is_floating_decision_model(parts[2])
    if lower in FLOATING_DECISION_MODELS or lower in _FLOATING_JEV_ALIASES:
        return True
    tail = lower.rsplit(":", 1)[-1].rsplit("/", 1)[-1]
    return tail in _FLOATING_JEV_ALIASES


def build_dspy_lm(
    dialect: str | None,
    api_mode: ProviderApiMode,
    model: str,
    api_key: str | None = None,
    base_url: str | None = None,
    **kwargs: Any,
) -> dspy.LM:
    """Construct a native lm15 `dspy.LM` from a Fleet provider record or role credential.

    Fleet only normalizes stored model ids into DSPy's `provider:model` route; a missing
    key is left to DSPy's provider credential chain, so registry callers pass a key.
    """
    full_model, resolved_model_type = _format_model_and_type(dialect, api_mode, model)
    lm_kwargs = {key: value for key, value in kwargs.items() if value is not None}

    resolved_key = api_key.strip() if isinstance(api_key, str) and api_key.strip() else None
    if resolved_key is not None:
        lm_kwargs["api_key"] = resolved_key

    resolved_base = base_url.strip() if isinstance(base_url, str) and base_url.strip() else None
    if resolved_base is not None:
        lm_kwargs["api_base"] = resolved_base

    return dspy.LM(full_model, model_type=resolved_model_type, **lm_kwargs)


_STANDARD_EFFORTS = ("low", "medium", "high")
_EXTENDED_EFFORTS = (*_STANDARD_EFFORTS, "xhigh", "max")
_OPENAI_EFFORTS = {
    "gpt-6-luna": ("none", *_EXTENDED_EFFORTS),
    "gpt-6-sol": ("none", *_EXTENDED_EFFORTS),
    "gpt-6-astra": _EXTENDED_EFFORTS,
    "gpt-6.1-terra": ("none", *_EXTENDED_EFFORTS),
    "gpt-6.1-sol": _EXTENDED_EFFORTS,
    "gpt-6.2-sol": _EXTENDED_EFFORTS,
    "gpt-6.2-astra": _EXTENDED_EFFORTS,
    "gpt-5.4": ("none", *_STANDARD_EFFORTS, "xhigh"),
    "gpt-5.4-mini": ("none", *_STANDARD_EFFORTS, "xhigh"),
    "gpt-5.4-nano": ("none", *_STANDARD_EFFORTS, "xhigh"),
}
# Exact model levels, intersected with the wire formats supported by DSPy 3.5.
_REASONING_EFFORTS = {
    "openai": _OPENAI_EFFORTS,
    "anthropic": {
        "claude-sonnet-4-6": (*_STANDARD_EFFORTS, "max"),
        "claude-opus-4-6": (*_STANDARD_EFFORTS, "max"),
        "claude-opus-4-7": _EXTENDED_EFFORTS,
        "claude-opus-4-8": _EXTENDED_EFFORTS,
    },
    "gemini": {
        "gemini-3-flash-preview": ("minimal", *_STANDARD_EFFORTS),
        "gemini-3-pro-preview": ("low", "high"),
        "gemini-3.1-pro-preview": _STANDARD_EFFORTS,
        "gemini-3.1-flash-lite": ("minimal", *_STANDARD_EFFORTS),
    },
    "xai": {
        # The installed adapter rewrites "none" to "low" for Grok 4.3.
        "grok-4.3": ("low", "medium"),
        "grok-4.5": _STANDARD_EFFORTS,
        "grok-4.6": (*_STANDARD_EFFORTS, "xhigh"),
        "grok-4.7": (*_STANDARD_EFFORTS, "xhigh"),
    },
    "deepseek": {
        "deepseek-flash": ("none", "low", "high", "max"),
        "deepseek-v4-pro": ("none", "low", "high", "max"),
        "deepseek-v4-flash": ("none", "low", "high", "max"),
        "deepseek-v4.1-flash": ("none", "low", "high", "max"),
    },
    "openrouter": {
        "openai/gpt-5.4": ("none", *_STANDARD_EFFORTS, "xhigh"),
    },
}


def chat_reasoning_efforts(
    dialect: str, model: str, base_url: str | None = None
) -> tuple[str, ...]:
    if dialect == "chatgpt":
        return _OPENAI_EFFORTS.get(model, ())
    if dialect not in _REASONING_EFFORTS:
        return ()
    default_url = PROVIDER_DIALECTS[cast(ProviderDialect, dialect)].default_base_url or ""
    if base_url and base_url.rstrip("/") != default_url.rstrip("/"):
        return ()
    bare = model.removeprefix(f"{dialect}/").removeprefix("models/")
    if dialect == "openai":
        bare = bare.removeprefix("openai-chat:")
    return _REASONING_EFFORTS[dialect].get(bare, ())


def resolve_decision_lm(
    settings: Settings,
    decision_lm: dspy.BaseLM | None = None,
) -> dspy.BaseLM:
    if decision_lm is not None:
        return decision_lm
    current = getattr(dspy.settings, "lm", None)
    if current is not None and getattr(current, "model", None) == settings.decision_model:
        return current
    return dspy.LM(settings.decision_model)


def settings_lm(settings: Settings, name: str) -> dspy.LM:
    # An explicit empty key prevents DSPy from falling back to provider environment keys.
    api_key = settings.llm_api_key.get_secret_value()
    if settings.llm_base_url:
        # OpenAI-compatible gateways reject Responses history, so multi-step RLM turns use Chat.
        model_type = "chat" if name.lower().startswith(("openai/", "openai:")) else "auto"
        return dspy.LM(name, api_key=api_key, api_base=settings.llm_base_url, model_type=model_type)
    return dspy.LM(name, api_key=api_key)


def role_lm(spec: RoleModelConfig) -> dspy.LM:
    return build_dspy_lm(
        spec.dialect,
        spec.api_mode,
        spec.model,
        api_key=spec.api_key,
        base_url=spec.base_url,
        timeout=spec.timeout,
        **({"reasoning_effort": spec.reasoning_effort} if spec.reasoning_effort else {}),
    )
