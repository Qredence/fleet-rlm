"""Unit tests for fleet_rlm.llm: Fernet crypto, SSRF guards, model lists, and DSPy 3.5 LM."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from typing import Any
from urllib.parse import urlsplit

import dspy
import httpx
import pytest
from cryptography.fernet import Fernet
from dspy._vendor.lm15.transports import StdlibTransport
from pydantic import SecretStr

from fleet_rlm.accounts import SERVER_ACCOUNT
from fleet_rlm.config import Settings
from fleet_rlm.llm import (
    KEYLESS_API_KEY,
    PROVIDER_DIALECTS,
    CredentialEncryptionError,
    EndpointValidationError,
    ProviderModel,
    ProviderProbeError,
    RoleModelConfig,
    build_dspy_lm,
    decrypt_secret,
    encrypt_secret,
    encryption_configured,
    list_models,
    mask_secret_hint,
    resolve_decision_lm,
    resolve_lm15_route,
    role_lm,
    settings_lm,
    validate_endpoint_url,
)
from fleet_rlm.llm.factory import _is_native_lm15_route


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
    for url in (rest and f"https:{rest}", "https://h/a b", "https://h/a\nb"):
        with pytest.raises(EndpointValidationError) as error:
            validate_endpoint_url(url)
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
        "neon_ai_gateway",
    }
    assert set(PROVIDER_DIALECTS) == expected
    assert PROVIDER_DIALECTS["openai_compatible"].default_api_mode == "chat"


@pytest.mark.parametrize("dialect", PROVIDER_DIALECTS)
@pytest.mark.parametrize("key", ["test-key", None])
async def test_model_list_request(monkeypatch, model_server, dialect, key) -> None:
    for name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "TYPESAFE_API_KEY"):
        monkeypatch.setenv(name, "host-key")
    entry = {"id": "a", "name": "a"}
    model_server.reply = {"data": [entry]}
    if dialect in {"gemini", "typesafe"}:
        model_server.reply = {"models": [entry]}

    expected_role: Any = "decision" if dialect == "typesafe" else "chat"
    assert await list_models(dialect, model_server.url, key) == [
        ProviderModel(id="a", label="a", role=expected_role)
    ]

    [(path, headers)] = model_server.requests
    query = {"anthropic": "?limit=1000", "gemini": "?pageSize=1000"}.get(dialect, "")
    assert path == f"/v1/models{query}"
    header = {"anthropic": "x-api-key", "gemini": "x-goog-api-key"}.get(dialect, "authorization")
    assert headers[header].removeprefix("Bearer ") == (key or KEYLESS_API_KEY)
    assert "host-key" not in str(headers)


@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        ({"id": "a", "name": "A"}, ProviderModel(id="a", label="A")),
        ({"id": "a", "display_name": "A", "name": "b"}, ProviderModel(id="a", label="A")),
        ({"id": "a", "owned_by": " acme "}, ProviderModel(id="a", label="a", owned_by="acme")),
        ({"id": "a", "type": 3, "architecture": "x"}, ProviderModel(id="a", label="a")),
        ({"id": "a", "type": "language"}, ProviderModel(id="a", label="a")),
        ({"id": "a", "type": "model"}, ProviderModel(id="a", label="a")),
        ({"id": "two words"}, None),
        ({"id": "a\u200b"}, None),
        ({"id": "a", "type": "image"}, None),
        ({"id": "a", "architecture": {"output_modalities": ["image"]}}, None),
        ({"id": 1}, None),
        ("a", None),
    ],
)
async def test_model_list_keeps_models_that_answer_in_text(model_server, entry, expected) -> None:
    kept = ProviderModel(id="kept", label="kept")
    model_server.reply = {"data": [{"id": "kept"}, entry, entry]}
    found = await list_models("openai_compatible", model_server.url, "k")
    assert found == [expected, kept] if expected else [kept]


async def test_gemini_model_list(model_server) -> None:
    model_server.reply = {
        "models": [
            {
                "name": "models/gemini-3.8-flash",
                "displayName": "Gemini 3.8 Flash",
                "supportedGenerationMethods": ["generateContent"],
            },
            {"name": "models/embed", "supportedGenerationMethods": ["embedContent"]},
        ]
    }
    assert await list_models("gemini", model_server.url, "k") == [
        ProviderModel(id="gemini-3.8-flash", label="Gemini 3.8 Flash")
    ]


@pytest.mark.parametrize(
    ("dialect", "entry", "efforts"),
    [
        (
            "anthropic",
            {
                "capabilities": {
                    "effort": {
                        "supported": True,
                        "max": {"supported": True},
                        "low": {"supported": True},
                        "xhigh": {"supported": False},
                    }
                }
            },
            ("low", "max"),
        ),
        (
            "openrouter",
            {"reasoning": {"supported_efforts": ["high", "none"]}},
            ("none", "high"),
        ),
        ("xai", {"capabilities": {"reasoning_effort": ["none", "low", "high"]}}, ("low", "high")),
        (
            "deepseek",
            {"effort": {"supported_levels": ["low", "high", "max"]}},
            ("low", "high", "max"),
        ),
        ("openai", {}, ()),
        ("openai", {"reasoning": {"supported_efforts": ["new-level", "low", 3]}}, ("low",)),
        ("openai", {"reasoning": {"supported_efforts": "low"}}, ()),
        ("openai", {"reasoning": None, "capabilities": ["effort"]}, ()),
    ],
)
async def test_model_list_reads_effort_levels(model_server, dialect, entry, efforts) -> None:
    model_server.reply = {"data": [{"id": "a", **entry}]}
    [model] = await list_models(dialect, model_server.url, "k")
    assert model.efforts == efforts
    assert ProviderModel.model_validate(json.loads(model.model_dump_json())) == model


@pytest.mark.parametrize("dialect", ["openai", "openai_compatible"])
@pytest.mark.parametrize(
    ("status", "reply", "reason"),
    [
        (302, {}, None),
        (401, {"error": {"message": "private upstream error"}}, "HTTP 401"),
        (200, b"private upstream error", None),
        (200, {"private upstream error": True}, None),
        (200, {"data": []}, "listed no models"),
    ],
)
async def test_model_list_failures_hide_the_reply(
    model_server, dialect, status, reply, reason
) -> None:
    model_server.status, model_server.reply = status, reply
    with pytest.raises(ProviderProbeError, match=reason) as error:
        await list_models(dialect, model_server.url, "test-key")
    assert "private" not in str(error.value) and "test-key" not in str(error.value)
    assert len(model_server.requests) == 1


async def test_model_list_stops_waiting(monkeypatch, model_server) -> None:
    monkeypatch.setattr("fleet_rlm.llm.catalog._TIMEOUT_SECONDS", 0.1)
    model_server.before_reply = lambda: time.sleep(0.5)
    with pytest.raises(ProviderProbeError, match="Timeout"):
        await list_models("openai", model_server.url, "k")


def test_resolve_lm15_route_and_native_route_detection() -> None:
    assert resolve_lm15_route("openai/gpt-6-luna").model == "gpt-6-luna"
    assert resolve_lm15_route("gpt-6-luna").provider == "openai-chat"
    assert resolve_lm15_route("openai:gpt-5.4").provider == "openai"
    assert resolve_lm15_route("ollama_chat/qwen3").provider == "ollama"
    assert resolve_lm15_route("hosted_vllm/local").provider == "vllm"
    assert resolve_lm15_route("typesafe:jev-latest").provider == "typesafe"
    assert resolve_lm15_route("bedrock/anthropic.claude-3-5-sonnet-20241022-v2:0") is None

    assert _is_native_lm15_route(dspy.LM("openai/gpt-5.4", api_key="k")) is True
    assert _is_native_lm15_route(dspy.LM("bedrock/anthropic.claude", api_key="k")) is False
    assert _is_native_lm15_route(dspy.LM("openai/gpt-5.4", engine="litellm")) is False
    assert _is_native_lm15_route(dspy.LM("openai/gpt-5.4", model_type="text")) is False
    assert _is_native_lm15_route(dspy.LM("openai/gpt-5.4", extra_headers={"x": "1"})) is False
    assert _is_native_lm15_route(dspy.LM("openai/gpt-5.4", organization="org")) is False
    assert (
        _is_native_lm15_route(dspy.LM("openai/gpt-5.4", timeout=httpx.Timeout(10.0, read=None)))
        is False
    )
    assert (
        _is_native_lm15_route(dspy.LM("anthropic/claude-sonnet-4-6", model_type="responses"))
        is False
    )

    assert dspy.LM("openai/gpt-6-luna").supports_reasoning is True
    assert dspy.LM("anthropic/claude-opus-4-8").supports_reasoning is True
    assert dspy.LM("openai/gpt-4.1").supports_reasoning is False
    assert dspy.LM("openai/unknown").supports_reasoning is False


@pytest.mark.parametrize(
    ("dialect", "api_mode", "model", "base_url", "expected_provider", "expected_model_type"),
    [
        ("openai", "auto", "gpt-4o-mini", None, "openai", "auto"),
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
        ("anthropic", "auto", "claude-sonnet-4-5", None, "anthropic", "auto"),
        ("gemini", "auto", "models/gemini-2.5-pro", None, "gemini", "auto"),
        ("openrouter", "auto", "openai/gpt-4o-mini", None, "openrouter", "auto"),
        ("xai", "auto", "grok-3", None, "xai", "auto"),
        ("groq", "auto", "llama-3.3-70b-versatile", None, "groq", "auto"),
        ("deepseek", "auto", "deepseek-chat", None, "deepseek", "auto"),
        ("ollama", "chat", "llama3.2", "http://127.0.0.1:11434/v1", "ollama", "chat"),
        ("vllm", "chat", "Qwen/Qwen2.5-7B", "http://127.0.0.1:8000/v1", "vllm", "chat"),
        ("typesafe", "auto", "jev-latest", None, "typesafe", "auto"),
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
    assert _is_native_lm15_route(lm) is True
    route = resolve_lm15_route(lm.model)
    assert route is not None
    assert route.provider == expected_provider
    assert lm.model_type == expected_model_type
    assert lm.kwargs["api_key"] == "test-key"
    assert lm.kwargs["timeout"] == 30


@pytest.mark.parametrize(
    ("base_url", "key"), [("", ""), ("https://gateway.invalid/v1", KEYLESS_API_KEY)]
)
def test_settings_lm_without_a_key_ignores_the_host_environment(
    monkeypatch: pytest.MonkeyPatch, base_url: str, key: str
) -> None:
    monkeypatch.setenv("XAI_API_KEY", "ambient-test-key")
    settings = _make_settings(llm_model="xai/grok-4.3", llm_api_key="", llm_base_url=base_url)

    lm = settings_lm(settings, settings.llm_model)

    assert lm.kwargs.get("api_base", "") == base_url
    assert lm.kwargs["api_key"] == key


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


def test_decision_lm_preserves_injection_and_matching_context():
    settings = Settings.model_construct(decision_model="openai/decision")
    active = dspy.LM(settings.decision_model)
    explicit = dspy.LM("openai/explicit")
    with dspy.context(lm=active):
        assert resolve_decision_lm(settings, explicit) is explicit
        assert resolve_decision_lm(settings) is active
    with dspy.context(lm=explicit):
        assert resolve_decision_lm(settings).model == settings.decision_model


def test_floating_decision_models() -> None:
    from uuid import uuid4

    from fleet_rlm.llm import is_floating_decision_model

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


def test_configure_cache_disabled_skips_memory_and_disk_storage(tmp_path) -> None:
    script = """
import pathlib
import dspy

dspy.configure_cache(enable_disk_cache=False, enable_memory_cache=False)
assert dspy.cache.enable_disk_cache is False
assert dspy.cache.enable_memory_cache is False
key = {"prompt": "unredacted serving content"}
dspy.cache.put(key, {"output": "secret"})
assert dspy.cache.get(key) is None
assert list(pathlib.Path(dspy.cache.disk_cache_dir).iterdir()) == []
"""
    subprocess.run(
        [sys.executable, "-c", script],
        env={**os.environ, "DSPY_CACHEDIR": str(tmp_path)},
        check=True,
        timeout=30,
    )


def test_native_prompt_cache_gated_to_non_decision_lm15_routes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected = dspy.lm15.CacheConfig(mode="auto", prefix="history")
    for dialect, api_mode, model, base_url in (
        ("openai", "auto", "gpt-5.4", None),
        ("openai_compatible", "chat", "meta-llama/Llama-3.3-70B", "https://gw.example.test/v1"),
        ("anthropic", "auto", "claude-sonnet-4-6", None),
        ("gemini", "auto", "gemini-2.5-pro", None),
        ("openrouter", "auto", "openai/gpt-4o-mini", None),
        ("xai", "auto", "grok-3", None),
        ("groq", "auto", "llama-3.3-70b-versatile", None),
        ("deepseek", "auto", "deepseek-chat", None),
        ("ollama", "chat", "llama3.2", "http://127.0.0.1:11434/v1"),
        ("vllm", "chat", "Qwen/Qwen2.5-7B", "http://127.0.0.1:8000/v1"),
    ):
        lm = build_dspy_lm(dialect, api_mode, model, api_key="test-key", base_url=base_url)
        assert lm.kwargs.get("prompt_cache") == expected, dialect

    # Explicit opt-out and typesafe decision LMs never receive prompt_cache.
    assert "prompt_cache" not in build_dspy_lm("typesafe", "auto", "jev-latest", "test-key").kwargs
    opted_out = build_dspy_lm(
        "anthropic", "auto", "claude-sonnet-4-6", "test-key", prompt_cache=None
    )
    assert "prompt_cache" not in opted_out.kwargs

    # settings_lm attaches prompt_cache to native routes and preserves it across effort copy.
    settings = _make_settings(llm_model="anthropic/claude-sonnet-4-6")
    anthropic_lm = settings_lm(settings, settings.llm_model)
    assert anthropic_lm.kwargs.get("prompt_cache") == expected
    assert anthropic_lm.copy(reasoning_effort="high").kwargs.get("prompt_cache") == expected
    assert "prompt_cache" not in settings_lm(settings, "typesafe:jev-latest").kwargs

    # Verify Anthropic wire payload actually emits cache_control breakpoint.
    class _Captured(BaseException):
        pass

    def capture(_transport, request):
        raise _Captured(json.loads(request.body))

    with monkeypatch.context() as scoped:
        scoped.setattr(StdlibTransport, "stream", capture)
        with pytest.raises(_Captured) as sent:
            anthropic_lm.copy(cache=False, num_retries=0)("cacheable prompt")
    body = sent.value.args[0]
    assert body["messages"][-1]["content"][-1]["cache_control"] == {"type": "ephemeral"}

    # LiteLLM routes (e.g. bedrock/...) must omit prompt_cache so engine="auto" fallback works.
    bedrock_model = "bedrock/anthropic.claude-3-5-sonnet-20241022-v2:0"
    bedrock_from_settings = settings_lm(settings, bedrock_model)
    bedrock_from_builder = build_dspy_lm(None, "auto", bedrock_model, api_key="test-key")
    for candidate in (bedrock_from_settings, bedrock_from_builder):
        assert _is_native_lm15_route(candidate) is False
        assert "prompt_cache" not in candidate.kwargs

    from dspy.clients.engines.litellm_engine import LiteLLMEngine

    stub_response = dspy.lm15.Response(
        id=None,
        model=bedrock_model,
        finish_reason="stop",
        message=dspy.lm15.Message.assistant("ok"),
        usage=dspy.lm15.Usage(input_tokens=3, output_tokens=1, total_tokens=4),
    )
    monkeypatch.setattr(LiteLLMEngine, "complete", lambda _self, _req: stub_response)
    assert bedrock_from_settings.copy(cache=False, num_retries=0)("hello") == ["ok"]
    with pytest.raises(dspy.LMUnsupportedFeatureError, match="prompt caching"):
        bedrock_from_settings.copy(cache=False, num_retries=0, prompt_cache=expected)("hello")


async def test_open_decision_lm_never_attaches_prompt_cache_and_closes_owned_lms(
    monkeypatch: pytest.MonkeyPatch,
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from fleet_rlm import db, llm
    from fleet_rlm.http import models as http_models

    closed: list[dspy.BaseLM] = []
    real_close = llm.close_lm

    async def record_close(model: dspy.BaseLM) -> None:
        closed.append(model)
        await real_close(model)

    monkeypatch.setattr(llm, "close_lm", record_close)

    settings = _make_settings(decision_model="typesafe:jev-1.14.0")
    shared_root = dspy.LM("openai/gpt-6-luna", api_key="test")
    shared_decision = dspy.LM(settings.decision_model)
    runtime = SimpleNamespace(
        settings=settings,
        sessionmaker=object(),
        lm=shared_root,
        sub_lm=shared_root,
        decision_lm=shared_decision,
    )
    async with http_models.open_decision_lm(runtime, SERVER_ACCOUNT, settings) as lm:
        assert lm is shared_decision
        assert "prompt_cache" not in lm.kwargs
    assert closed == []

    overridden = settings.model_copy(update={"decision_model": "typesafe:jev-1.15.0"})
    async with http_models.open_decision_lm(runtime, SERVER_ACCOUNT, overridden) as lm:
        assert "prompt_cache" not in lm.kwargs
        overridden_lm = lm
    assert closed == [overridden_lm]
    closed.clear()

    provider_id = uuid4()
    provider = SimpleNamespace(
        id=provider_id,
        name="TypeSafe",
        dialect="typesafe",
        api_mode="auto",
        base_url=None,
        api_key_ciphertext=None,
    )
    monkeypatch.setattr(db, "get_llm_provider", AsyncMock(return_value=provider))
    registered = settings.model_copy(
        update={"decision_model": f"provider/{provider_id}/jev-1.15.0"}
    )
    async with http_models.open_decision_lm(runtime, SERVER_ACCOUNT, registered) as decision_lm:
        assert decision_lm.model == "typesafe:jev-1.15.0"
        assert "prompt_cache" not in decision_lm.kwargs
        owned_decision = decision_lm
    assert closed == [owned_decision]
    closed.clear()

    # runtime.lm.copy(reasoning_effort=...) shares _engine_store and must NOT be closed.
    luna_settings = _make_settings(llm_model="openai/gpt-6-luna")
    luna_runtime = SimpleNamespace(
        settings=luna_settings,
        sessionmaker=object(),
        lm=shared_root,
        sub_lm=shared_root,
        decision_lm=shared_decision,
    )
    async with http_models.open_chat_model(
        luna_runtime,
        SERVER_ACCOUNT,
        luna_settings,
        None,
        {"model": "openai/gpt-6-luna", "effort": "high"},
    ) as (copied, _label):
        assert copied is not shared_root
        assert copied.kwargs["reasoning_effort"] == "high"
    # Only the transient LM inside primary_chat_model() is closed, never runtime.lm or its copy.
    assert shared_root not in closed and copied not in closed

    # parse_provider_model accepts valid provider/<uuid>/<model> and rejects malformed ones.
    assert llm.parse_provider_model("openai/gpt-4o") is None
    assert llm.parse_provider_model(f"provider/{provider_id}/gpt-5") == (provider_id, "gpt-5")
    for invalid in ("provider/not-a-uuid/gpt-5", f"provider/{provider_id}/   ", "provider/only"):
        with pytest.raises(ValueError, match="Select a valid provider and model"):
            llm.parse_provider_model(invalid)


@pytest.mark.parametrize(
    "effort",
    [None, "none", "minimal", "low", "medium", "high", "xhigh", "max"],
)
def test_role_model_config_accepts_all_reasoning_effort_levels(effort: Any) -> None:
    spec = RoleModelConfig(
        model="gpt-5.4",
        dialect="openai",
        api_key="test-key",
        reasoning_effort=effort,
    )
    assert spec.reasoning_effort == effort
    lm = role_lm(spec)
    assert lm.kwargs.get("reasoning_effort") == effort
    assert lm.kwargs.get("prompt_cache") == dspy.lm15.CacheConfig(mode="auto", prefix="history")


def test_role_model_config_rejects_unknown_reasoning_effort() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        RoleModelConfig(model="gpt-5.4", dialect="openai", reasoning_effort="ultra")
