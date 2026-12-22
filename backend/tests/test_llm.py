"""Unit tests for fleet_rlm.llm: Fernet crypto, SSRF guards, /models probing, and DSPy 3.5 LM."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
from typing import Any
from urllib.parse import urlsplit

import dspy
import httpx
import pytest
from cryptography.fernet import Fernet
from dspy._vendor.lm15.transports import StdlibTransport
from dspy.clients.backend_selection import select_backend
from pydantic import SecretStr

from fleet_rlm.config import Settings
from fleet_rlm.llm import (
    KEYLESS_API_KEY,
    PROVIDER_DIALECTS,
    CredentialEncryptionError,
    EndpointValidationError,
    ProviderModel,
    ProviderProbeError,
    build_dspy_lm,
    chat_reasoning_efforts,
    decrypt_secret,
    encrypt_secret,
    encryption_configured,
    fetch_provider_models,
    mask_secret_hint,
    parse_models,
    resolve_decision_lm,
    settings_lm,
    validate_database_url,
    validate_endpoint_url,
)


@pytest.mark.parametrize(
    ("dialect", "model", "effort", "path"),
    [
        ("openai", "gpt-6-luna", "xhigh", ("reasoning", "effort")),
        ("anthropic", "claude-sonnet-4-6", "high", ("output_config", "effort")),
        (
            "gemini",
            "gemini-3-flash-preview",
            "minimal",
            ("generationConfig", "thinkingConfig", "thinkingLevel"),
        ),
        ("xai", "grok-4.3", "medium", ("reasoning_effort",)),
        ("deepseek", "deepseek-v4-pro", "max", ("reasoning_effort",)),
        ("openrouter", "openai/gpt-5.4", "high", ("reasoning", "effort")),
    ],
)
def test_chat_effort_uses_the_provider_wire_format(monkeypatch, dialect, model, effort, path):
    class Captured(BaseException):
        pass

    def capture(_transport, request):
        raise Captured(json.loads(request.body))

    monkeypatch.setattr(StdlibTransport, "stream", capture)
    assert effort in chat_reasoning_efforts(dialect, model)
    assert chat_reasoning_efforts(dialect, model, "https://unknown.test/v1") == ()
    for selection in (None, effort):
        options = {"reasoning_effort": selection} if selection is not None else {}
        lm = build_dspy_lm(dialect, "auto", model, "stub", cache=False, **options)
        with pytest.raises(Captured) as sent:
            lm("fixture")
        value = sent.value.args[0]
        for key in path:
            value = value.get(key) if isinstance(value, dict) else None
        assert value == selection


def test_default_dspy_disk_cache_only_reads_supported_types(tmp_path):
    # A fresh process exercises DSPy's lazy default without mutating other tests' global cache.
    script = """
from datetime import date

import dspy

cache = dspy.cache
assert cache.enable_disk_cache
try:
    valid = {"prompt": "normal response"}
    unsupported = {"prompt": "unregistered cached type"}
    cache.put(valid, {"output": "ok"})
    cache.put(unsupported, date(2000, 1, 1))
    cache.reset_memory_cache()
    assert cache.get(valid) == {"output": "ok"}
    assert cache.get(unsupported) is None
finally:
    cache.disk_cache.close()
"""
    subprocess.run(
        [sys.executable, "-c", script],
        env={**os.environ, "DSPY_CACHEDIR": str(tmp_path)},
        check=True,
        timeout=30,
    )


def _make_settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "_env_file": None,
        "database_url": "postgresql://primary-host/neondb",
        "database_direct_url": "postgresql://primary-host/neondb",
        "daytona_api_key": "offline",
        "daytona_image": "offline",
        "llm_model": "openai/gpt-4o-mini",
        "sub_llm_model": "openai/gpt-4o-mini",
        "llm_api_key": "offline",
    }
    base.update(overrides)
    return Settings(**base)


def _mock_dns(monkeypatch: pytest.MonkeyPatch, ips: list[str]) -> None:
    def fake_getaddrinfo(host: str, port: int, *args: Any, **kwargs: Any):
        result = []
        for ip in ips:
            family = socket.AF_INET6 if ":" in ip else socket.AF_INET
            sockaddr = (ip, port, 0, 0) if family == socket.AF_INET6 else (ip, port)
            result.append((family, socket.SOCK_STREAM, 6, "", sockaddr))
        return result

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)


def test_fernet_encryption_roundtrip_and_errors() -> None:
    fernet_key = Fernet.generate_key().decode("ascii")
    settings_none = _make_settings()
    settings_key = _make_settings(credentials_encryption_key=SecretStr(fernet_key))
    settings_passphrase = _make_settings(
        credentials_encryption_key=SecretStr("super-strong-passphrase-123456")
    )

    assert not encryption_configured(settings_none)
    assert not encryption_configured(_make_settings(credentials_encryption_key="   "))
    assert encryption_configured(settings_key)

    ct = encrypt_secret("sk-proj-secret-value-9876", settings_key)
    assert ct != "sk-proj-secret-value-9876"
    assert decrypt_secret(ct, settings_key) == "sk-proj-secret-value-9876"

    legacy = Fernet(fernet_key.encode()).encrypt(b"existing").decode()
    assert decrypt_secret(legacy, settings_key) == "existing"

    stored = (
        "v1.bddc12222ab175b029799931da31f6ee.gAAAAABrKsYwQXkmkoiZrJFvxI6hmRpBw86VS_vXcLZd"
        "e61vrlV4SAVdZZ2qvXInIzqE_iGO3Ydh_Mrwtya1SXeKQu2O4sqYrQ=="
    )
    assert decrypt_secret(stored, settings_passphrase) == "saved-test-key"

    ct2 = encrypt_secret("sk-ant-another-key-1234", settings_passphrase)
    assert decrypt_secret(ct2, settings_passphrase) == "sk-ant-another-key-1234"

    assert ct2.split(".")[1] != encrypt_secret("same key", settings_passphrase).split(".")[1]
    with pytest.raises(CredentialEncryptionError):
        decrypt_secret("v1.00.invalid", settings_passphrase)

    with pytest.raises(CredentialEncryptionError):
        encrypt_secret("sk-test-1234567890", settings_none)
    with pytest.raises(CredentialEncryptionError):
        encrypt_secret("   ", settings_key)
    with pytest.raises(CredentialEncryptionError):
        encrypt_secret("sk-test-1234567890", _make_settings(credentials_encryption_key="too-short"))
    with pytest.raises(CredentialEncryptionError):
        decrypt_secret(ct, settings_passphrase)
    with pytest.raises(CredentialEncryptionError):
        decrypt_secret("not-valid-fernet-token", settings_key)


@pytest.mark.parametrize(
    ("secret", "expected"),
    [
        ("abcd", "****"),
        ("12345678", "****"),
        ("sk-proj-1234567890abcdef9a4f", "sk-...9a4f"),
        ("custom-provider-key-xyz9", "cus...xyz9"),
    ],
)
def test_mask_secret_hint(secret: str, expected: str) -> None:
    assert mask_secret_hint(secret) == expected


@pytest.mark.parametrize(
    "blocked_ip",
    [
        "169.254.169.254",
        "169.254.0.1",
        "169.254.255.255",
        "fe80::1",
        "febf::1",
        "fd00:ec2::254",
        "::ffff:169.254.169.254",
        "0.0.0.0",
        "0.255.255.255",
        "::",
        "224.0.0.1",
        "239.255.255.255",
        "240.0.0.1",
        "255.255.255.255",
        "ff02::1",
    ],
)
def test_ssrf_always_blocks_metadata_link_local_and_multicast(
    monkeypatch: pytest.MonkeyPatch, blocked_ip: str
) -> None:
    _mock_dns(monkeypatch, [blocked_ip])
    with pytest.raises(EndpointValidationError):
        validate_endpoint_url("https://evil.example.test/v1", allow_private=False)
    with pytest.raises(EndpointValidationError):
        validate_endpoint_url("https://evil.example.test/v1", allow_private=True)
    with pytest.raises(EndpointValidationError):
        validate_database_url("postgresql://user:pass@evil.example.test/neondb", allow_private=True)


@pytest.mark.parametrize(
    "private_ip",
    [
        "127.0.0.1",
        "127.255.255.254",
        "::1",
        "10.0.0.5",
        "10.255.255.255",
        "172.16.1.2",
        "172.31.255.255",
        "192.168.1.9",
        "192.168.255.255",
        "100.64.0.1",
        "100.127.255.255",
        "192.0.2.1",
        "198.18.0.1",
        "fc00::1",
        "fdff::1",
        "2001:db8::1",
        "64:ff9b::a00:5",
        "::ffff:10.0.0.5",
    ],
)
def test_ssrf_private_and_loopback_respects_allow_private(
    monkeypatch: pytest.MonkeyPatch, private_ip: str
) -> None:
    _mock_dns(monkeypatch, [private_ip])
    with pytest.raises(EndpointValidationError):
        validate_endpoint_url("https://local-llm.internal:11434/v1", allow_private=False)
    assert (
        validate_endpoint_url("https://local-llm.internal:11434/v1/", allow_private=True)
        == "https://local-llm.internal:11434/v1"
    )
    with pytest.raises(EndpointValidationError):
        validate_database_url("postgresql://u:p@local-db.internal/neondb", allow_private=False)
    assert (
        validate_database_url(
            "postgresql://u:p@local-db.internal/neondb?sslmode=disable", allow_private=True
        )
        == "postgresql+psycopg://u:p@local-db.internal/neondb?sslmode=disable"
    )


@pytest.mark.parametrize(
    "public_ip",
    [
        "1.0.0.1",
        "9.255.255.255",
        "11.0.0.1",
        "100.63.255.255",
        "100.128.0.1",
        "126.255.255.255",
        "169.253.255.255",
        "172.15.255.255",
        "172.32.0.1",
        "192.167.255.255",
        "223.255.255.254",
        "2606:4700::1111",
        "::ffff:8.8.8.8",
    ],
)
def test_ssrf_allows_public_addresses(monkeypatch: pytest.MonkeyPatch, public_ip: str) -> None:
    _mock_dns(monkeypatch, [public_ip])
    assert validate_endpoint_url("https://llm.example/v1") == "https://llm.example/v1"


@pytest.mark.parametrize("last", ["10.0.0.5", "169.254.169.254"])
def test_ssrf_checks_every_resolved_address(monkeypatch: pytest.MonkeyPatch, last: str) -> None:
    _mock_dns(monkeypatch, ["93.184.216.34", last])
    with pytest.raises(EndpointValidationError):
        validate_endpoint_url("https://llm.example/v1")


@pytest.mark.parametrize(
    "rest",
    ["", "//", "//u:hunter2@/db", "//u:hunter2/x@h/db", "//h:0/db", "//h:99999/db", "//[h/db"],
)
def test_bad_urls_are_refused_without_quoting_them(
    monkeypatch: pytest.MonkeyPatch, rest: str
) -> None:
    _mock_dns(monkeypatch, ["93.184.216.34"])
    for check, url in (
        (validate_endpoint_url, rest and f"https:{rest}"),
        (validate_database_url, rest and f"postgresql:{rest}"),
        (validate_endpoint_url, "https://h/a b"),
        (validate_database_url, "postgresql://h/a\nb"),
    ):
        with pytest.raises(EndpointValidationError) as error:
            check(url)
        assert "hunter2" not in str(error.value)


def test_ssrf_blocks_metadata_hostnames_credentials_queries_and_dns_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock_dns(monkeypatch, ["93.184.216.34"])
    assert (
        validate_endpoint_url("https://api.openai.com/v1/", allow_private=False)
        == "https://api.openai.com/v1"
    )
    with pytest.raises(EndpointValidationError):
        validate_endpoint_url(
            "https://metadata.google.internal/computeMetadata/v1", allow_private=True
        )
    with pytest.raises(EndpointValidationError):
        validate_endpoint_url("https://user:pass@api.openai.com/v1", allow_private=False)
    with pytest.raises(EndpointValidationError):
        validate_endpoint_url("https://api.openai.com/v1?foo=bar", allow_private=False)
    with pytest.raises(EndpointValidationError):
        validate_endpoint_url("file:///etc/passwd", allow_private=True)

    def fail_dns(*_args: Any, **_kwargs: Any):
        raise socket.gaierror("Name or service not known")

    monkeypatch.setattr(socket, "getaddrinfo", fail_dns)
    with pytest.raises(EndpointValidationError):
        validate_endpoint_url("https://nonexistent.invalid/v1", allow_private=False)


def test_provider_dialects_registry_complete() -> None:
    expected = {
        "openai",
        "openai_compatible",
        "anthropic",
        "gemini",
        "openrouter",
        "xai",
        "groq",
        "deepseek",
        "ollama",
        "vllm",
        "typesafe",
    }
    assert set(PROVIDER_DIALECTS) == expected
    assert PROVIDER_DIALECTS["openai_compatible"].default_api_mode == "chat"


async def test_fetch_provider_models_all_auth_dialects(monkeypatch: pytest.MonkeyPatch) -> None:
    _mock_dns(monkeypatch, ["93.184.216.34"])
    seen_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        if request.url.host == "api.anthropic.com":
            assert request.headers["x-api-key"] == "ant-key"
            assert request.headers["anthropic-version"] == "2023-06-01"
            assert request.url.params["limit"] == "1000"
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": "claude-sonnet-4-5", "display_name": "Claude Sonnet 4.5"},
                        {"id": "claude-haiku-4-5", "display_name": "Claude Haiku 4.5"},
                    ]
                },
            )
        if request.url.host == "generativelanguage.googleapis.com":
            assert request.headers["x-goog-api-key"] == "gem-key"
            assert request.url.params["pageSize"] == "1000"
            return httpx.Response(
                200,
                json={
                    "models": [
                        {
                            "name": "models/gemini-2.5-pro",
                            "displayName": "Gemini 2.5 Pro",
                            "supportedGenerationMethods": ["generateContent"],
                        },
                        {
                            "name": "models/text-embedding-004",
                            "displayName": "Embedding",
                            "supportedGenerationMethods": ["embedContent"],
                        },
                    ]
                },
            )
        if request.url.host == "api.typesafe.ai":
            assert request.headers["authorization"] == "Bearer ts-key"
            assert request.url.path == "/v1/models"
            return httpx.Response(200, json={"data": [{"id": "jev-latest"}]})
        if request.url.host == "gw.example.test":
            assert request.headers["authorization"] == "Bearer gw-key"
            assert request.url.path == "/v1/models"
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": "gpt-4o-mini", "type": "language"},
                        {"id": "text-embedding-3-small", "type": "embedding"},
                        {"id": "dall-e-3", "architecture": {"output_modalities": ["image"]}},
                    ]
                },
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    original_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: original_client(transport=transport, **kw),
    )

    ant_models = await fetch_provider_models("anthropic", None, "ant-key")
    assert [model.id for model in ant_models] == ["claude-haiku-4-5", "claude-sonnet-4-5"]

    gem_models = await fetch_provider_models("gemini", None, "gem-key")
    assert gem_models == [ProviderModel(id="gemini-2.5-pro", label="Gemini 2.5 Pro")]

    ts_models = await fetch_provider_models("typesafe", None, "ts-key")
    assert ts_models == [ProviderModel(id="jev-latest", label="jev-latest")]

    # TypeSafe with /v1 already on base_url must not double /v1/v1/models
    ts_models_v1 = await fetch_provider_models("typesafe", "https://api.typesafe.ai/v1", "ts-key")
    assert ts_models_v1 == ts_models

    gw_models = await fetch_provider_models(
        "openai_compatible", "https://gw.example.test/v1", "gw-key"
    )
    assert gw_models == [ProviderModel(id="gpt-4o-mini", label="gpt-4o-mini")]


@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        ({"id": "a", "name": "A"}, ProviderModel(id="a", label="A")),
        ({"id": "a", "display_name": "A", "name": "b"}, ProviderModel(id="a", label="A")),
        ({"id": "a", "owned_by": " acme "}, ProviderModel(id="a", label="a", owned_by="acme")),
        ({"name": "models/a"}, ProviderModel(id="a", label="a")),
        ({"id": "a", "type": 3, "architecture": "x"}, ProviderModel(id="a", label="a")),
        ({"id": "two words"}, None),
        ({"id": "a\u200b"}, None),
        ({"id": "a", "type": "image"}, None),
        ({}, None),
        ("a", None),
    ],
)
def test_parse_models_reads_what_providers_send(entry, expected) -> None:
    found = [expected] if expected else []
    assert parse_models({"data": [entry]}) == found
    assert parse_models({"models": [entry]}) == found


@pytest.mark.parametrize("payload", [[], None, {}, {"data": {}}, {"data": None}, {"models": "a"}])
def test_parse_models_refuses_a_payload_without_a_list(payload) -> None:
    with pytest.raises(ProviderProbeError):
        parse_models(payload)


async def test_fetch_provider_models_blocks_redirects_and_oversized_responses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock_dns(monkeypatch, ["93.184.216.34"])

    def redirect_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/meta-data"})

    original_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: original_client(transport=httpx.MockTransport(redirect_handler), **kw),
    )
    with pytest.raises(ProviderProbeError, match="redirect"):
        await fetch_provider_models("openai", "https://api.openai.com/v1", "sk-test-secret-12345")

    big_payload = json.dumps({"data": [{"id": "m" * 1024} for _ in range(2500)]}).encode("utf-8")
    assert len(big_payload) > 2 * 1024 * 1024

    def oversized_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=big_payload)

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: original_client(transport=httpx.MockTransport(oversized_handler), **kw),
    )
    with pytest.raises(ProviderProbeError, match="2 MiB"):
        await fetch_provider_models("openai", "https://api.openai.com/v1", "sk-test-secret-12345")


@pytest.mark.parametrize(
    ("dialect", "api_mode", "model", "base_url", "expected_provider", "expected_model_type"),
    [
        ("openai", "auto", "gpt-4o-mini", None, "openai", "responses"),
        ("openai", "chat", "gpt-4o-mini", None, "openai-chat", "chat"),
        ("openai", "responses", "gpt-4o-mini", None, "openai", "responses"),
        (
            "openai_compatible",
            "chat",
            "meta-llama/Llama-3.3-70B",
            "https://gw.example.test/v1",
            "openai-chat",
            "chat",
        ),
        (
            "openai_compatible",
            "responses",
            "custom-resp-model",
            "https://gw.example.test/v1",
            "openai",
            "responses",
        ),
        ("anthropic", "auto", "claude-sonnet-4-5", None, "anthropic", "chat"),
        ("gemini", "auto", "models/gemini-2.5-pro", None, "gemini", "chat"),
        ("openrouter", "auto", "openai/gpt-4o-mini", None, "openrouter", "chat"),
        ("xai", "auto", "grok-3", None, "xai", "chat"),
        ("groq", "auto", "llama-3.3-70b-versatile", None, "groq", "chat"),
        ("deepseek", "auto", "deepseek-chat", None, "deepseek", "chat"),
        ("ollama", "chat", "llama3.2", "http://127.0.0.1:11434/v1", "ollama", "chat"),
        ("vllm", "chat", "Qwen/Qwen2.5-7B", "http://127.0.0.1:8000/v1", "vllm", "chat"),
        ("typesafe", "auto", "jev-latest", None, "typesafe", "chat"),
    ],
)
def test_build_dspy_lm_routes_every_dialect_natively(
    dialect: Any,
    api_mode: Any,
    model: str,
    base_url: str | None,
    expected_provider: str,
    expected_model_type: str,
) -> None:
    lm = build_dspy_lm(
        dialect,
        api_mode,
        model,
        api_key="test-key",
        base_url=base_url,
        timeout=30,
    )
    selection = select_backend(lm)
    assert selection.native is True
    assert selection.resolution is not None
    assert selection.resolution.provider == expected_provider
    assert selection.model_type == expected_model_type
    assert selection.clients["api_key"] == "test-key"
    assert lm.kwargs["timeout"] == 30


@pytest.mark.parametrize(
    ("base_url", "key"), [("", ""), ("https://gateway.invalid/v1", KEYLESS_API_KEY)]
)
def test_settings_lm_without_a_key_ignores_the_host_environment(
    monkeypatch: pytest.MonkeyPatch, base_url: str, key: str
) -> None:
    monkeypatch.setenv("XAI_API_KEY", "ambient-test-key")
    settings = _make_settings(llm_model="xai/grok-4.3", llm_api_key="", llm_base_url=base_url)

    selection = select_backend(settings_lm(settings, settings.llm_model))

    assert selection.clients.get("api_base", "") == base_url
    assert selection.clients["api_key"] == key


def test_settings_lm_uses_chat_for_openai_compatible_gateways() -> None:
    settings = _make_settings(
        llm_model="openai/deepseek/deepseek-v4.1-flash",
        llm_api_key="test-key",
        llm_base_url="https://gateway.invalid/v1",
    )

    assert settings_lm(settings, settings.llm_model).model_type == "chat"
    assert settings_lm(settings, "xai/grok-4.3").model_type == "auto"
    hosted = _make_settings(llm_model="openai/gpt-5.4", llm_api_key="test-key", llm_base_url="")
    assert settings_lm(hosted, hosted.llm_model).model_type == "auto"


class _Sent(BaseException):
    """Carries the request that would have left the process."""


@pytest.fixture
def sent_by(monkeypatch: pytest.MonkeyPatch):
    def capture(_transport, request):
        raise _Sent(urlsplit(request.url).path, json.loads(request.body)["model"])

    monkeypatch.setattr(StdlibTransport, "stream", capture)

    def send(lm: dspy.LM) -> tuple[str, str]:
        with pytest.raises(_Sent) as sent:
            lm.copy(cache=False, num_retries=0)("fixture")
        return sent.value.args

    return send


@pytest.mark.parametrize("name", ["openai/org/model", "openai:org/model"])
def test_workspace_gateway_always_uses_chat(sent_by, name: str) -> None:
    settings = _make_settings(
        llm_model=name, llm_api_key="test-key", llm_base_url="https://gateway.invalid/v1"
    )
    assert sent_by(settings_lm(settings, name)) == ("/v1/chat/completions", "org/model")


def test_workspace_vllm_model_from_setup_is_routed(sent_by) -> None:
    settings = _make_settings(
        llm_model="vllm/org/model", llm_api_key="", llm_base_url="http://localhost:8000/v1"
    )
    sent = sent_by(settings_lm(settings, settings.llm_model))
    assert sent == ("/v1/chat/completions", "org/model")


@pytest.mark.parametrize(
    ("dialect", "model"),
    [
        ("openai_compatible", "openai/gpt-oss-120b"),
        ("openrouter", "openrouter/auto"),
        ("groq", "groq/compound"),
    ],
)
def test_registered_models_are_sent_as_the_provider_lists_them(
    sent_by, dialect: str, model: str
) -> None:
    lm = build_dspy_lm(dialect, "auto", model, "test-key", "https://gateway.invalid/v1")
    assert sent_by(lm)[1] == model


async def test_keyless_promotion_provider_does_not_use_host_env_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from uuid import uuid4

    from fleet_rlm import opt_runner

    monkeypatch.setenv("OPENAI_API_KEY", "ambient-test-key")
    provider = SimpleNamespace(
        dialect="openai_compatible",
        api_mode="chat",
        api_key_ciphertext=None,
        base_url="https://gateway.invalid/v1",
        default_model="gateway-model",
    )

    async def get_provider(_sessionmaker, _provider_id):
        return provider

    monkeypatch.setattr(opt_runner.artifacts.store, "get_llm_provider", get_provider)
    settings = _make_settings()
    runtime = SimpleNamespace(sessionmaker=None, settings=settings)
    promo = SimpleNamespace(decision_provider_id=uuid4(), resolved_decision_model="gateway-model")

    lm = await opt_runner.artifacts._resolve_promotion_decision_lm(runtime, promo)

    assert lm is not None
    assert select_backend(lm).clients["api_key"] == KEYLESS_API_KEY


def test_decision_lm_preserves_injection_and_matching_context():
    settings = Settings.model_construct(decision_model="openai/decision")
    active = dspy.LM(settings.decision_model)
    explicit = dspy.LM("openai/explicit")
    with dspy.context(lm=active):
        assert resolve_decision_lm(settings, explicit) is explicit
        assert resolve_decision_lm(settings) is active
    with dspy.context(lm=explicit):
        assert resolve_decision_lm(settings).model == settings.decision_model


def test_normalize_and_floating_decision_models() -> None:
    from uuid import uuid4

    from fleet_rlm.llm import is_floating_decision_model, normalize_decision_model

    assert normalize_decision_model(None) is None
    assert normalize_decision_model("   ") is None
    assert normalize_decision_model("typesafe:", dialect="typesafe") is None
    assert normalize_decision_model(" typesafe/jev-1.14.0 ") == "typesafe:jev-1.14.0"
    for saved in ("jev-1.14.0", "typesafe:jev-1.14.0", "typesafe/jev-1.14.0"):
        assert normalize_decision_model(saved, dialect="typesafe") == "typesafe:jev-1.14.0"
    for saved in ("gateway-model", "openai-chat:gateway-model"):
        gateway = normalize_decision_model(saved, dialect="openai_compatible")
        assert gateway == "openai-chat:gateway-model"
    for model in (
        "typesafe:jev-latest",
        "  typesafe:jev-latest  ",
        "typesafe/jev-preview",
        "TypeSafe:Jev-Latest",
        "jev-latest",
        "openai-chat:jev-latest",
        f"provider/{uuid4()}/jev-latest",
        f"provider/{uuid4()}/typesafe/jev-preview",
    ):
        assert is_floating_decision_model(model), model
    for model in (
        "typesafe:jev-1.14.0",
        "jev-1.14.0",
        "typesafe:",
        f"provider/{uuid4()}/jev-1.14.0",
        "my-jev-latest",
        None,
        "   ",
    ):
        assert not is_floating_decision_model(model), model


@pytest.mark.parametrize("bad_model", ["   ", "jev-latest", "typesafe/jev-preview"])
async def test_promotion_decision_lm_rejects_floating_and_blank_models(
    monkeypatch: pytest.MonkeyPatch, bad_model: str
) -> None:
    from types import SimpleNamespace
    from uuid import uuid4

    from fleet_rlm import opt_runner

    provider = SimpleNamespace(
        dialect="typesafe",
        api_mode="auto",
        api_key_ciphertext=None,
        base_url="https://api.typesafe.ai",
        default_model="jev-1.14.0",
    )

    async def get_provider(_sessionmaker, _provider_id):
        return provider

    monkeypatch.setattr(opt_runner.artifacts.store, "get_llm_provider", get_provider)
    runtime = SimpleNamespace(sessionmaker=None, settings=_make_settings())
    promo = SimpleNamespace(decision_provider_id=uuid4(), resolved_decision_model=bad_model)

    with pytest.raises(ValueError, match="exact decision model snapshot|pinned provider"):
        await opt_runner.artifacts._resolve_promotion_decision_lm(runtime, promo)
