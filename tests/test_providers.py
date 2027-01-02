"""Provider administration and outbound model request contracts."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import dspy
import httpx
import pytest
from cryptography.fernet import Fernet
from dspy._vendor.lm15.transports import StdlibTransport, TransportResponse
from dspy.experimental import Noul
from pydantic import SecretStr
from support.workspace import MemoryProviders, public_address

from fleet_rlm import api
from fleet_rlm.config import Settings, normalize_neon_ai_gateway_base_url
from fleet_rlm.db import core
from fleet_rlm.db import providers as db_providers
from fleet_rlm.llm import access as model_access
from fleet_rlm.llm import catalog as llm_catalog
from fleet_rlm.llm import credentials, factory, gateway, resolution
from fleet_rlm.llm import gateway as llm_gateway
from fleet_rlm.llm.catalog import (
    EndpointValidationError,
    ProviderModel,
    ProviderProbeError,
    list_models,
    validate_endpoint_url,
)
from fleet_rlm.llm.credentials import (
    CredentialEncryptionError,
    decrypt_secret,
    encrypt_secret,
    encryption_configured,
)
from fleet_rlm.llm.factory import KEYLESS_API_KEY, PROVIDER_DIALECTS
from fleet_rlm.llm.resolution import settings_lm
from fleet_rlm.optimize import jobs as optimize_runs
from fleet_rlm.optimize import programs as optimize_programs
from fleet_rlm.turn.state import is_timeout_error, turn_failure_message


def build_lm(dialect, api_mode, model, api_key=None, base_url=None, *, settings=None, **choice):
    """Build as a resolver would: a gateway model is compiled to its route first."""
    if dialect == "neon_ai_gateway":
        model, api_mode, base_url = gateway.compile_gateway_route(base_url, model, api_mode)
        dialect = None
    config = factory.RoleModelConfig(
        model=model,
        dialect=dialect,
        api_mode=api_mode,
        api_key=api_key,
        base_url=base_url,
        **choice,
    )
    return factory.role_lm(config, settings=settings)


class _Sent(BaseException):
    """Stop at the transport before DSPy can retry or send the request."""


@pytest.fixture
def sent_by(monkeypatch):
    def capture(_transport, request):
        raise _Sent(request)

    monkeypatch.setattr(StdlibTransport, "stream", capture)

    def send(call):
        with pytest.raises(_Sent) as sent:
            call("fixture")
        return sent.value.args[0]

    return send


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
def test_chat_effort_uses_the_provider_wire_format(sent_by, dialect, model, effort, path):
    for selection in (None, effort):
        options = {"reasoning_effort": selection} if selection is not None else {}
        lm = build_lm(dialect, "auto", model, "stub", **options).copy(cache=False)
        value = json.loads(sent_by(lm).body)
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
    ids=["empty", "no-host", "user", "path", "zero-port", "large-port", "bracket"],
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


@pytest.mark.parametrize("dialect", PROVIDER_DIALECTS)
@pytest.mark.parametrize("key", ["test-key", None], ids=["configured", "absent"])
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
    lm = build_lm(dialect, "auto", model, "test-key", "https://gateway.invalid/v1")
    assert json.loads(sent_by(lm.copy(cache=False)).body)["model"] == model


GATEWAY_HOST = "https://br-branch-123-api.ai.us-east-2.aws.neon.tech"

GATEWAY_TOKEN = "nt_live_gatewaytesttoken123456"


def _gateway_settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "_env_file": None,
        "database_url": "postgresql://primary-host/neondb",
        "database_direct_url": "postgresql://primary-host/neondb",
        "daytona_api_key": "offline",
        "daytona_image": "offline",
        "llm_model": "claude-sonnet-4-6",
        "sub_llm_model": "gpt-5-4-mini",
        "neon_ai_gateway_base_url": GATEWAY_HOST,
        "neon_ai_gateway_token": SecretStr(GATEWAY_TOKEN),
    }
    base.update(overrides)
    return Settings(**base)


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "not-a-url",
        "http://gateway.example/v1",
        "https://:443",
        "https://user:secret@br-branch-123-api.ai.us-east-2.aws.neon.tech/v1",
        "https://user@br-branch-123-api.ai.us-east-2.aws.neon.tech",
        f"{GATEWAY_HOST}/v1\n",
        "https://host with spaces.neon.tech/v1",
        "https://br-branch-123-api.ai.us-east-2.aws.neon.tech:notaport/v1",
        "https://br-branch-123-api.ai.us-east-2.aws.neon.tech:99999/v1",
        f"{GATEWAY_HOST}/unexpected/path",
        f"{GATEWAY_HOST}/v1?token=abc",
    ],
    ids=[
        "empty",
        "invalid",
        "http",
        "no-host",
        "credentials",
        "user",
        "newline",
        "space",
        "port",
        "large-port",
        "path",
        "query",
    ],
)
def test_normalize_neon_ai_gateway_base_url_rejects_invalid(bad: str) -> None:
    with pytest.raises(ValueError, match="Neon AI Gateway base URL"):
        normalize_neon_ai_gateway_base_url(bad)


class GatewayDecision(dspy.Signature):
    text: str = dspy.InputField()
    ok: Noul = dspy.OutputField(desc="Is it valid?")


def _decision(text):
    return dspy.Predict(GatewayDecision)(text=text)


def test_gateway_route_compilation_and_wire_requests(sent_by):
    gateway.record_gateway_models(
        GATEWAY_HOST,
        [
            ("claude-sonnet-5-5", ["/anthropic/v1/messages", "/v1/chat/completions"]),
            ("gpt-5-4-mini", ["/openai/v1/responses"]),
            ("gemini-3-flash", ["/v1/chat/completions", "/gemini/v1beta/models"]),
            ("typesafeai-jev-1-14-0", ["/typesafe/v1/systemone"]),
        ],
    )

    cases = [
        ("claude-sonnet-5-5", "auto", f"{GATEWAY_HOST}/anthropic/v1/messages"),
        ("gpt-5-4-mini", "auto", f"{GATEWAY_HOST}/openai/v1/responses"),
        ("gemini-3-flash", "auto", f"{GATEWAY_HOST}/v1/chat/completions"),
        ("claude-sonnet-5-5", "chat", f"{GATEWAY_HOST}/v1/chat/completions"),
    ]
    for model, api_mode, expected_url in cases:
        lm = build_lm("neon_ai_gateway", api_mode, model, GATEWAY_TOKEN, GATEWAY_HOST).copy(
            cache=False
        )
        assert lm.supports_function_calling is True
        assert lm.supports_reasoning is True
        request = sent_by(lm)
        assert request.method == "POST"
        assert request.url == expected_url
        assert dict(request.headers)["Authorization"] == f"Bearer {GATEWAY_TOKEN}"

    decision_lm = resolution.resolve_decision_lm(
        _gateway_settings(decision_model="typesafeai-jev-1-14-0")
    )
    assert decision_lm.supports_decision_requests is True
    with dspy.context(lm=decision_lm):
        request = sent_by(_decision)
    assert request.method == "POST"
    assert request.url == f"{GATEWAY_HOST}/typesafe/v1/systemone"
    assert dict(request.headers)["Authorization"] == f"Bearer {GATEWAY_TOKEN}"


@pytest.mark.parametrize(
    ("route", "status"),
    [("decision", 403), ("chat", 403), ("chat", 401), ("direct", 403)],
)
def test_gateway_billing_through_dspy(monkeypatch, route, status):
    url = "https://console.neon.tech/app/billing"
    error = {"unavailable_reason": "paid_plan_required", "recovery_url": url}
    if route == "chat":
        error = {
            "type": "paid_plan_required",
            "code": "paid_plan_required",
            "message": "Upgrade required",
        }
    if status == 401 or route == "direct":
        error = {"message": "Invalid token"}

    def denied(_transport, request):
        return TransportResponse(
            status=status,
            reason="Forbidden" if status == 403 else "Unauthorized",
            headers=[("content-type", "application/json")],
            http_version="HTTP/1.1",
            chunks=iter([json.dumps({"error": error}).encode()]),
            release=lambda _: None,
        )

    monkeypatch.setattr(StdlibTransport, "stream", denied)
    gateway.record_gateway_models(
        GATEWAY_HOST,
        [
            ("claude-sonnet-4-6", ["/anthropic/v1/messages"]),
            ("typesafeai-jev-1-16-0", ["/typesafe/v1/systemone"]),
        ],
    )
    if route == "decision":
        lm = resolution.resolve_decision_lm(
            _gateway_settings(decision_model="typesafeai-jev-1-16-0")
        )
    elif route == "chat":
        lm = build_lm("neon_ai_gateway", "auto", "claude-sonnet-4-6", GATEWAY_TOKEN, GATEWAY_HOST)
    else:
        lm = dspy.LM("openai/gpt-4.1", api_key="sk-test")
    lm = lm.copy(cache=False, num_retries=0)
    predict = _decision if route == "decision" else lm
    with pytest.raises(dspy.LMAuthError) as caught, dspy.context(lm=lm):
        predict("fixture")
    message = turn_failure_message(caught.value, lm.model)
    if status == 403 and route != "direct":
        assert "prepaid AI Gateway credits" in message
        if route == "decision":
            assert url in message
    else:
        assert gateway.extract_gateway_billing_error(caught.value) is None
        assert message == "Workspace model authentication failed. Check provider credentials."


async def test_gateway_catalog_filters_disabled_embeddings_and_classifies_roles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {
        "data": [
            {
                "id": "claude-sonnet-5-5",
                "owned_by": "anthropic",
                "enabled": True,
                "endpoints": ["/anthropic/v1/messages", "/v1/chat/completions"],
                "features": {"chat": True, "tool_call": True},
            },
            {
                "id": "typesafeai-jev-1-14-0",
                "owned_by": "typesafe",
                "enabled": True,
                "endpoints": ["/typesafe/v1/systemone"],
            },
            {
                "id": "text-embedding-3-large",
                "owned_by": "openai",
                "enabled": True,
                "endpoints": ["/v1/embeddings"],
                "features": {"embeddings": True},
            },
            {
                "id": "locked-model",
                "owned_by": "openai",
                "enabled": False,
                "unavailable_reason": "paid_plan_required",
                "recovery_url": "https://console.neon.tech/app/billing",
            },
        ]
    }

    async def fake_get(self: Any, url: str, headers: dict[str, str] | None = None):
        assert url == f"{GATEWAY_HOST}/v1/models"
        assert headers == {"Authorization": f"Bearer {GATEWAY_TOKEN}"}
        return httpx.Response(200, json=payload)

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    models = await llm_catalog.list_models("neon_ai_gateway", GATEWAY_HOST, GATEWAY_TOKEN)
    by_id = {m.id: m for m in models}
    assert set(by_id) == {"claude-sonnet-5-5", "typesafeai-jev-1-14-0"}
    assert by_id["claude-sonnet-5-5"].role == "chat"
    assert by_id["claude-sonnet-5-5"].endpoints == (
        "/anthropic/v1/messages",
        "/v1/chat/completions",
    )
    assert by_id["typesafeai-jev-1-14-0"].role == "decision"
    assert by_id["typesafeai-jev-1-14-0"].endpoints == ("/typesafe/v1/systemone",)


def test_optimizer_floating_decision_model_guard_not_bypassed_on_warm_gateway_cache() -> None:
    gateway.record_gateway_models(
        GATEWAY_HOST,
        [("typesafeai-jev-1-16-0", ["/typesafe/v1/systemone"])],
    )
    settings = _gateway_settings()  # decision_model == "typesafe:jev-latest"

    # Evaluate mode may expand floating alias to concrete gateway decision model.
    eval_role = resolution.resolve_env_role_config(
        settings, "decision_model", allow_floating_expansion=True
    )
    assert eval_role is not None
    assert eval_role.model == "typesafe:typesafeai-jev-1-16-0"

    # Optimize mode NEVER silently pins a floating configured decision_model.
    opt_role = resolution.resolve_env_role_config(
        settings, "decision_model", allow_floating_expansion=False
    )
    assert opt_role is not None
    assert opt_role.model == "typesafe:jev-latest"

    job = optimize_runs.Job(
        program="memory",
        kind="optimize",
        rows=[
            {
                "task": "Remember I prefer metric units.",
                "answer": "Noted.",
                "worth_saving": True,
                "action": "insert",
                "split": "train",
            }
        ],
        settings=optimize_runs._worker_settings(settings, "memory"),
        providers={"decision_model": opt_role},
    )
    with (
        pytest.raises(ValueError, match="Choose an exact decision model"),
        optimize_programs.prepare(job, settings, lambda: None),
    ):
        pass


def test_gateway_billing_payload_trust_boundary_validation_and_scrubbing() -> None:
    for bad_url in (
        "javascript:alert(1)",
        "http://console.neon.tech/billing",
        "https://console.neon.tech/billing?token=hidden",
        f"https://console.neon.tech/billing?next={GATEWAY_TOKEN}",
        "https://user:pass@console.neon.tech/billing",
        "https://:443/billing",
        "https://console.neon.tech/billing\nInjected",
        "https://console.neon.tech/billing with spaces",
        "https://console.neon.tech/" + ("a" * 600),
    ):
        reason, recovery = llm_gateway.parse_gateway_error_payload(
            {"unavailable_reason": "paid_plan_required", "recovery_url": bad_url}
        )
        assert reason == "paid_plan_required"
        assert recovery is None, bad_url
        err = gateway.GatewayBillingError("paid_plan_required", bad_url)
        assert err.recovery_url is None
        assert bad_url not in str(err)

    for bad_reason in (
        "<script>alert(1)</script>",
        "Arbitrary upstream prose with nt_live_secret1234567890",
        "a" * 65,
        "UPPER_CASE",
    ):
        reason, _ = llm_gateway.parse_gateway_error_payload({"unavailable_reason": bad_reason})
        assert reason == "gateway_unavailable", bad_reason
        err = gateway.GatewayBillingError(bad_reason)
        assert err.reason == "gateway_unavailable"
        assert bad_reason not in str(err)

    secret_err = gateway.GatewayBillingError(
        "paid_plan_required", message=f"Failed with {GATEWAY_TOKEN}"
    )
    assert GATEWAY_TOKEN not in turn_failure_message(secret_err, "claude-sonnet-4-6")


@pytest.mark.parametrize("status", [301, 302, 307, 502])
async def test_gateway_catalog_rejects_redirects_and_server_errors(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    async def fake_get(self: Any, _url: str, headers: dict[str, str] | None = None):
        return httpx.Response(
            status,
            json={
                "data": [{"id": "claude-sonnet-5-5", "enabled": True}],
                "unavailable_reason": "paid_plan_required",
            },
        )

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    with pytest.raises(llm_catalog.ProviderProbeError, match=f"HTTP {status}") as exc_info:
        await llm_catalog.list_models("neon_ai_gateway", GATEWAY_HOST, GATEWAY_TOKEN)
    assert not isinstance(exc_info.value, gateway.GatewayBillingError)


@pytest.fixture
def providers(offline, monkeypatch):
    store = MemoryProviders()
    monkeypatch.setattr(db_providers, "list_llm_providers", store.list)
    monkeypatch.setattr(db_providers, "get_llm_provider", store.get)
    monkeypatch.setattr(db_providers, "create_llm_provider", store.create)
    monkeypatch.setattr(db_providers, "update_llm_provider", store.update)
    monkeypatch.setattr(db_providers, "delete_llm_provider", store.delete)
    monkeypatch.setattr(db_providers, "get_workspace_settings_overrides", store.get_overrides)
    monkeypatch.setattr(db_providers, "update_workspace_settings_overrides", store.update_overrides)
    monkeypatch.setattr(llm_catalog.socket, "getaddrinfo", public_address)
    key = SecretStr(Fernet.generate_key().decode("ascii"))
    settings = offline.settings.model_copy(
        update={
            "credentials_encryption_key": key,
            "provider_admin_token": SecretStr("separate-admin"),
        }
    )
    _use(settings)
    admin_headers = {"Authorization": "Bearer separate-admin"}
    return SimpleNamespace(
        client=offline.client,
        admin=admin_headers,
        rows=store.rows,
        store=store,
        settings=settings,
    )


def _use(settings: Settings) -> None:
    api.app.state.runtime = replace(api.app.state.runtime, settings=settings)


async def test_invalid_requests_exclude_credentials(providers):
    secret = "example-provider-credential"
    response = await providers.client.post(
        "/api/providers",
        headers=providers.admin,
        json={"api_key": secret},
    )
    assert response.status_code == 422
    assert secret not in response.text
    assert response.json()["detail"]
    assert all(set(error) == {"loc", "type", "msg"} for error in response.json()["detail"])


async def test_provider_crud_encryption_ssrf_probe_models_and_delete_guard(
    providers, monkeypatch
) -> None:
    client = providers.client
    admin = providers.admin

    # Non-admin workspace bearer is rejected on both reads and writes.
    assert (await client.get("/api/providers")).status_code == 403
    denied = await client.post("/api/providers", json={"name": "Denied", "dialect": "openai"})
    assert denied.status_code == 403

    # SSRF URL blocked on create (metadata + private IP when allow_private=False)
    ssrf_resp = await client.post(
        "/api/providers",
        headers=admin,
        json={
            "name": "Bad IMDS",
            "dialect": "openai_compatible",
            "base_url": "http://169.254.169.254/latest",
        },
    )
    assert ssrf_resp.status_code == 422

    private_resp = await client.post(
        "/api/providers",
        headers=admin,
        json={
            "name": "Local Ollama Blocked",
            "dialect": "ollama",
            "base_url": "http://127.0.0.1:11434/v1",
        },
    )
    assert private_resp.status_code == 422

    # Without FLEET_CREDENTIALS_ENCRYPTION_KEY: API-keyed fails with 400; keyless succeeds!
    no_enc_settings = providers.settings.model_copy(
        update={"credentials_encryption_key": None, "allow_private_llm_endpoints": True}
    )
    _use(no_enc_settings)

    keyed_no_enc = await client.post(
        "/api/providers",
        headers=admin,
        json={
            "name": "OpenAI No Key",
            "dialect": "openai",
            "api_key": "sk-proj-secretvalue9a4f",
        },
    )
    assert keyed_no_enc.status_code == 400
    assert "FLEET_CREDENTIALS_ENCRYPTION_KEY" in keyed_no_enc.json()["detail"]

    keyless_local = await client.post(
        "/api/providers",
        headers=admin,
        json={
            "name": "Local Ollama",
            "dialect": "ollama",
            "base_url": "http://127.0.0.1:11434/v1",
        },
    )
    assert keyless_local.status_code == 201, keyless_local.text
    assert keyless_local.json()["has_api_key"] is False
    assert keyless_local.json()["api_key_hint"] is None

    # Restore encryption-enabled settings
    _use(providers.settings)

    # Create API-keyed provider -> encrypted at rest, masked hint returned, never plaintext!
    created_resp = await client.post(
        "/api/providers",
        headers=admin,
        json={
            "name": "Primary Gateway",
            "dialect": "openai_compatible",
            "base_url": "https://gateway.example.com/v1",
            "api_key": "sk-proj-supersecretkey9a4f",
            "default_model": "gpt-4.1",
        },
    )
    assert created_resp.status_code == 201, created_resp.text
    created = created_resp.json()
    provider_id = created["id"]
    assert created["has_api_key"] is True
    assert created["api_key_hint"] == "sk-...9a4f"
    assert created["api_mode"] == "chat"
    assert "supersecretkey" not in json.dumps(created)
    stored_row = providers.rows[UUID(provider_id)]
    assert stored_row.api_key_ciphertext is not None
    assert "supersecretkey" not in stored_row.api_key_ciphertext
    assert (
        credentials.decrypt_secret(stored_row.api_key_ciphertext, providers.settings)
        == "sk-proj-supersecretkey9a4f"
    )

    qualified = f"provider/{provider_id}/gpt-4.1"
    async with model_access.open_chat_model(
        api.app.state.runtime, providers.settings, qualified
    ) as (lm, label):
        assert label == "Primary Gateway · gpt-4.1"
        assert lm.kwargs["api_base"] == "https://gateway.example.com/v1"
        assert lm.kwargs["api_key"] == "sk-proj-supersecretkey9a4f"
        expected_base = lm.kwargs["api_base"]
    defaults = providers.settings.model_copy(
        update={"llm_model": qualified, "sub_llm_model": qualified}
    )
    async with (
        model_access.open_chat_model(api.app.state.runtime, defaults, None) as (
            primary,
            inherited_label,
        ),
        model_access.open_sub_lm(api.app.state.runtime, defaults) as sub,
    ):
        assert inherited_label == label
        assert primary.kwargs["api_base"] == sub.kwargs["api_base"] == expected_base

    # List returns encryption_configured & allow_private_endpoints
    listed = (await client.get("/api/providers", headers=admin)).json()
    dialects = {item["dialect"]: item for item in listed["dialects"]}
    assert dialects.keys() == factory.PROVIDER_DIALECTS.keys()
    assert all(
        dialects[name]["default_api_mode"] == "auto" for name in ("openrouter", "groq", "deepseek")
    )
    assert not dialects["ollama"]["requires_api_key"]
    assert listed["encryption_configured"] is True
    assert listed["allow_private_endpoints"] is False
    assert len(listed["providers"]) == 2

    # Probe with stored provider_id uses decrypted key when api_key is omitted
    observed_probe: dict[str, object] = {}
    probe_url = "/api/providers/probe"

    async def fake_list(dialect, base_url, api_key):
        observed_probe.update({"dialect": dialect, "base_url": base_url, "api_key": api_key})
        return [
            llm_catalog.ProviderModel(id="gpt-4.1", label="GPT-4.1", efforts=("low", "max")),
            llm_catalog.ProviderModel(id="gpt-4.1-mini", label="GPT-4.1 Mini"),
        ]

    monkeypatch.setattr(llm_catalog, "list_models", fake_list)
    # Ollama's default address is private, so it needs the same permission as a typed one.
    local = (await client.post(probe_url, headers=admin, json={"dialect": "ollama"})).json()
    assert local["ok"] is False and "Private" in local["error"]
    assert not observed_probe
    changed_endpoint = {"base_url": "https://new.example.com/v1"}
    assert (
        await client.patch(f"/api/providers/{provider_id}", headers=admin, json=changed_endpoint)
    ).status_code == 422
    assert (
        await client.post(
            "/api/providers/probe",
            headers=admin,
            json={"provider_id": provider_id, **changed_endpoint},
        )
    ).status_code == 422
    assert not observed_probe
    probe_resp = await client.post(
        "/api/providers/probe",
        headers=admin,
        json={"provider_id": provider_id},
    )
    assert probe_resp.status_code == 200
    assert probe_resp.json()["ok"] is True
    assert probe_resp.json()["count"] == 2
    assert observed_probe["api_key"] == "sk-proj-supersecretkey9a4f"

    # Refresh /models caches models & updates last_tested_at
    refresh_resp = await client.post(f"/api/providers/{provider_id}/models", headers=admin)
    assert refresh_resp.status_code == 200
    refreshed = refresh_resp.json()
    assert refreshed["count"] == 2
    assert len(refreshed["provider"]["cached_models"]) == 2
    assert refreshed["provider"]["last_tested_at"] is not None
    runtime = api.app.state.runtime
    model = await model_access.primary_chat_model(runtime, providers.settings, qualified)
    assert model.efforts == ("low", "max")

    async def rotate_during_fetch(*args, **kwargs):
        await providers.store.update(None, UUID(provider_id), default_model="updated")
        return []

    with monkeypatch.context() as racing:
        racing.setattr(llm_catalog, "list_models", rotate_during_fetch)
        stale = await client.post(f"/api/providers/{provider_id}/models", headers=admin)
        assert stale.status_code == 409

    # PATCH updates default_model & clear_api_key
    patch_resp = await client.patch(
        f"/api/providers/{provider_id}",
        headers=admin,
        json={"default_model": "gpt-4.1-mini", "api_mode": "responses"},
    )
    assert patch_resp.status_code == 200
    assert patch_resp.json()["default_model"] == "gpt-4.1-mini"
    assert patch_resp.json()["api_mode"] == "responses"
    assert patch_resp.json()["has_api_key"] is True
    rotated = await client.patch(
        f"/api/providers/{provider_id}",
        headers=admin,
        json={"clear_api_key": True},
    )
    assert rotated.json()["cached_models"] == []
    assert rotated.json()["last_tested_at"] is None

    deleted_resp = await client.delete(f"/api/providers/{provider_id}", headers=admin)
    assert deleted_resp.status_code == 204


async def test_provider_edits_keep_replace_or_clear_the_saved_key(providers) -> None:
    created = await providers.client.post(
        "/api/providers",
        headers=providers.admin,
        json={
            "name": "  Gateway  ",
            "dialect": "openai_compatible",
            "base_url": "https://one.example/v1",
            "api_key": "sk-proj-first-key-1111",
            "default_model": "  ",
        },
    )
    assert created.status_code == 201, created.text
    assert created.json()["name"] == "Gateway"
    assert created.json()["default_model"] is None
    url = f"/api/providers/{created.json()['id']}"
    row = providers.rows[UUID(created.json()["id"])]

    async def edit(**changes):
        response = await providers.client.patch(url, headers=providers.admin, json=changes)
        key = row.api_key_ciphertext
        return response.status_code, key and credentials.decrypt_secret(key, providers.settings)

    first = "sk-proj-first-key-1111"
    for changes in (
        {"name": None},
        {"dialect": None},
        {"api_mode": None},
        {"name": " "},
        {"name": "bell\x07"},
        {"name": "x" * 121},
        {"base_url": ""},
        {"base_url": "https://two.example/v1"},
        {"base_url": "https://two.example/v1", "api_key": " "},
        {"unknown": 1},
    ):
        assert await edit(**changes) == (422, first), changes
    assert await edit(api_key=" ", default_model="gpt-4.1") == (200, first)
    assert await edit(base_url="https://one.example/v1") == (200, first)
    second = "sk-proj-second-key-2222"
    assert await edit(base_url="https://two.example/v1", api_key=f" {second} ") == (200, second)
    assert row.base_url == "https://two.example/v1"
    assert await edit(clear_api_key=True, api_key=first) == (200, None)
    assert await edit(api_key=first) == (200, first)
    assert await edit(base_url="https://three.example/v1", api_key=None) == (200, None)


async def test_gateway_credentials_and_billing(offline, providers, monkeypatch):
    # Note: credentials_encryption_key is intentionally None — branch_env does not need Fernet!
    admin = {"Authorization": "Bearer gateway-admin-token"}
    gw_settings = offline.settings.model_copy(
        update={
            "credentials_encryption_key": None,
            "provider_admin_token": SecretStr("gateway-admin-token"),
            "neon_ai_gateway_base_url": GATEWAY_HOST,
            "neon_ai_gateway_token": SecretStr(GATEWAY_TOKEN),
            "llm_api_key": None,
        }
    )
    api.app.state.runtime = replace(api.app.state.runtime, settings=gw_settings)

    # 1. Settings status reports Neon AI Gateway (branch env) for admins, null for non-admins.
    non_admin_settings = await offline.client.get("/api/settings")
    assert non_admin_settings.status_code == 200
    assert non_admin_settings.json()["status"] is None
    settings_resp = await offline.client.get("/api/settings", headers=admin)
    assert settings_resp.status_code == 200
    status = settings_resp.json()["status"]
    assert status["llm_credential_source"] == "neon_ai_gateway"
    assert status["neon_ai_gateway_configured"] is True
    assert status["neon_ai_gateway_host"] == GATEWAY_HOST

    # 2. Create branch_env neon_ai_gateway provider without Fernet key.
    created = await offline.client.post(
        "/api/providers",
        headers=admin,
        json={"name": "Branch Neon Gateway", "dialect": "neon_ai_gateway"},
    )
    assert created.status_code == 201
    body = created.json()
    provider_id = body["id"]
    assert body["credential_source"] == "branch_env"
    assert body["base_url"] is None
    assert body["has_api_key"] is True

    # 3. SSRF guard: branch_env rejects explicit base_url on create, update, AND probe!
    bad_create = await offline.client.post(
        "/api/providers",
        headers=admin,
        json={
            "name": "Bad Branch",
            "dialect": "neon_ai_gateway",
            "credential_source": "branch_env",
            "base_url": "https://attacker.example",
        },
    )
    assert bad_create.status_code == 422

    bad_probe = await offline.client.post(
        "/api/providers/probe",
        headers=admin,
        json={
            "provider_id": provider_id,
            "dialect": "neon_ai_gateway",
            "base_url": "https://attacker.example",
        },
    )
    assert bad_probe.status_code == 422

    bad_dialect_patch = await offline.client.patch(
        f"/api/providers/{provider_id}",
        headers=admin,
        json={"dialect": "openai"},
    )
    assert bad_dialect_patch.status_code == 422

    # 4. Probe & refresh models via branch_env credentials.
    orig_get = httpx.AsyncClient.get

    async def fake_get(self: Any, url: str, **kwargs: Any):
        if not str(url).startswith(GATEWAY_HOST):
            return await orig_get(self, url, **kwargs)
        assert url == f"{GATEWAY_HOST}/v1/models"
        assert kwargs.get("headers") == {"Authorization": f"Bearer {GATEWAY_TOKEN}"}
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "claude-sonnet-5-5",
                        "enabled": True,
                        "endpoints": ["/anthropic/v1/messages"],
                        "features": {"chat": True},
                    },
                    {
                        "id": "typesafeai-jev-1-14-0",
                        "enabled": True,
                        "endpoints": ["/typesafe/v1/systemone"],
                    },
                ]
            },
        )

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    refreshed = await offline.client.post(f"/api/providers/{provider_id}/models", headers=admin)
    assert refreshed.status_code == 200
    assert refreshed.json()["count"] == 2

    # Metadata-only PATCH on a branch_env provider preserves cached models and last_tested_at.
    renamed = await offline.client.patch(
        f"/api/providers/{provider_id}",
        headers=admin,
        json={"name": "Branch Neon Gateway Renamed"},
    )
    assert renamed.status_code == 200
    assert renamed.json()["name"] == "Branch Neon Gateway Renamed"
    assert len(renamed.json()["cached_models"]) == 2
    assert renamed.json()["last_tested_at"] is not None

    # 5. Catalog exposes distinct chat vs decision roles, and settings accepts gateway Jev!
    catalog = (await offline.client.get("/api/settings/models")).json()
    roles_by_id = {m["id"]: m["role"] for m in catalog["models"]}
    assert roles_by_id[f"provider/{provider_id}/claude-sonnet-5-5"] == "chat"
    assert roles_by_id[f"provider/{provider_id}/typesafeai-jev-1-14-0"] == "decision"

    decision_ok = await offline.client.patch(
        "/api/settings",
        headers=admin,
        json={"decision_model": f"provider/{provider_id}/typesafeai-jev-1-14-0"},
    )
    assert decision_ok.status_code == 200

    decision_bad = await offline.client.patch(
        "/api/settings",
        headers=admin,
        json={"decision_model": f"provider/{provider_id}/claude-sonnet-5-5"},
    )
    assert decision_bad.status_code == 422

    # 6. primary_chat_model resolves branch_env neon_ai_gateway cleanly with reasoning efforts!
    chat_model_resp = await offline.client.get(
        "/api/settings/chat-model",
        params={"model": f"provider/{provider_id}/claude-sonnet-5-5"},
    )
    assert chat_model_resp.status_code == 200
    assert chat_model_resp.json()["efforts"] == ["low", "medium", "high"]

    # 7. Probe surfaces GatewayBillingError recovery_url cleanly.
    recovery_url = "https://console.neon.tech/app/billing"

    async def fake_billing_403(self: Any, url: str, **kwargs: Any):
        if not str(url).startswith(GATEWAY_HOST):
            return await orig_get(self, url, **kwargs)
        return httpx.Response(
            403,
            json={
                "unavailable_reason": "paid_plan_required",
                "recovery_url": recovery_url,
            },
        )

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_billing_403)
    probe_denied = await offline.client.post(
        "/api/providers/probe",
        headers=admin,
        json={"provider_id": provider_id, "dialect": "neon_ai_gateway"},
    )
    assert probe_denied.status_code == 200
    probe_data = probe_denied.json()
    assert probe_data["ok"] is False
    assert probe_data["unavailable_reason"] == "paid_plan_required"
    assert probe_data["recovery_url"] == "https://console.neon.tech/app/billing"
    assert GATEWAY_TOKEN not in json.dumps(probe_data)

    recovery_url += f"?next={GATEWAY_TOKEN}"
    echoed = await offline.client.post(
        "/api/providers/probe",
        headers=admin,
        json={"provider_id": provider_id},
    )
    assert echoed.status_code == 200
    assert echoed.json()["recovery_url"] is None
    assert GATEWAY_TOKEN not in echoed.text

    # 8. Open decision LM resolves compiled TypeSafe route over gateway host.
    effective = await model_access.effective_settings(api.app.state.runtime)
    async with model_access.open_decision_lm(api.app.state.runtime, effective) as dlm:
        assert dlm.model == "typesafe:typesafeai-jev-1-14-0"
        assert dlm.kwargs["api_base"] == f"{GATEWAY_HOST}/typesafe"
        assert dlm.kwargs["api_key"] == GATEWAY_TOKEN


@pytest.mark.parametrize(
    "invalid", [{"rlm_max_iters": "private invalid value"}, ["private invalid value"]]
)
async def test_invalid_stored_workspace_settings_can_be_reset(offline, invalid):
    offline.store.workspace_overrides = invalid
    response = await offline.client.get("/api/settings")
    assert response.status_code == 409
    assert "Reset Settings" in response.json()["detail"]
    assert "private invalid value" not in response.text

    rejected = await offline.client.patch("/api/settings", json={"history_max_turns": 6})
    assert rejected.status_code == 409
    assert offline.store.workspace_overrides == invalid

    reset = await offline.client.delete("/api/settings")
    assert reset.status_code == 200
    assert reset.json()["overrides"] == {}


async def test_workspace_settings_upsert_validates_before_committing():
    transaction = AsyncMock()
    execute = AsyncMock(
        return_value=SimpleNamespace(
            scalar_one=lambda: {"rlm_max_iters": "invalid", "history_max_turns": 6}
        )
    )
    transaction.__aenter__.return_value = SimpleNamespace(execute=execute)

    with pytest.raises(resolution.InvalidWorkspaceSettings, match="Reset Settings"):
        await db_providers.update_workspace_settings_overrides(
            SimpleNamespace(begin=lambda: transaction), {"history_max_turns": 6}
        )

    execute.assert_awaited_once()
    assert transaction.__aexit__.await_args.args[0] is resolution.InvalidWorkspaceSettings


async def test_sanitize_overrides_and_cli_reject_invalid_values_without_leaking_secrets(
    settings, monkeypatch
):
    from fleet_rlm.cli import main as cli
    from fleet_rlm.optimize import jobs as optimize_runs

    assert resolution.sanitize_overrides(
        {
            "rlm_max_iters": 12,
            "unknown_legacy_key": "ignored",
            "llm_api_key": "sk-secret-never-applied",
        }
    ) == {"rlm_max_iters": 12}

    secret = "sk-secret-invalid-override-999"
    for invalid in (
        {"rlm_max_iters": 0},
        {"rlm_max_iters": 101},
        {"rlm_max_iters": True},
        {"history_max_turns": False},
        {"daytona_exec_timeout_seconds": 4},
        {"llm_model": "   "},
        {"rlm_max_iters": secret},
    ):
        with pytest.raises(resolution.InvalidWorkspaceSettings, match="Reset Settings") as caught:
            resolution.sanitize_overrides(invalid)
        assert secret not in str(caught.value)
        with pytest.raises(resolution.InvalidWorkspaceSettings, match="Reset Settings") as merged:
            resolution.merge_settings(settings, invalid)
        assert secret not in str(merged.value)

    engine = SimpleNamespace(dispose=AsyncMock())
    start_opt = AsyncMock()
    monkeypatch.setattr(core, "create_db", lambda _settings: (engine, object()))
    monkeypatch.setattr(core, "check_schema_revision", AsyncMock())
    monkeypatch.setattr(
        db_providers,
        "get_workspace_settings_overrides",
        AsyncMock(return_value={"rlm_max_iters": secret}),
    )
    monkeypatch.setattr(optimize_runs, "start", start_opt)

    request = optimize_runs.Request(program="memory", kind="evaluate", rows=[])
    with pytest.raises(resolution.InvalidWorkspaceSettings, match="Reset Settings") as cli_error:
        await cli._optimize(settings, request, lambda _line: None)
    assert secret not in str(cli_error.value)
    start_opt.assert_not_awaited()
    engine.dispose.assert_awaited_once()


async def test_workspace_settings_crud_validation_and_secret_safety(offline, monkeypatch):
    for method in ("GET", "PATCH", "DELETE"):
        kwargs = {"json": {"rlm_max_iters": 12}} if method == "PATCH" else {}
        response = await offline.client.request(
            method, "/api/settings", headers={"Authorization": ""}, **kwargs
        )
        assert response.status_code == 401

    initial = await offline.client.get("/api/settings")
    assert initial.status_code == 200
    data = initial.json()
    raw_text = json.dumps(data)
    for forbidden_value in ("offline-token", "postgresql://"):
        assert forbidden_value not in raw_text
    for forbidden_key in (
        "database_url",
        "database_direct_url",
        "daytona_api_key",
        "llm_api_key",
        "api_bearer_token",
    ):
        assert f'"{forbidden_key}"' not in raw_text
    assert data["overrides"] == {}
    assert data["effective"] == data["defaults"]
    assert data["status"] == {
        "database_configured": True,
        "daytona_configured": True,
        "daytona_image": "offline",
        "daytona_region": None,
        "daytona_idle_timeout_minutes": 15,
        "daytona_max_lifetime_minutes": 480,
        "storage_bucket": "fleet-workspaces",
        "llm_api_key_configured": True,
        "llm_base_url": None,
        "llm_credential_source": "workspace_env",
        "neon_ai_gateway_configured": False,
        "neon_ai_gateway_host": None,
        "bearer_auth_enabled": True,
        "max_concurrent_turns_per_worker": 16,
        "mlflow_tracking_uri": None,
        "mlflow_experiment": "fleet-rlm",
        "skills_count": 1,
    }
    assert set(data["effective"]) == {
        "llm_model",
        "sub_llm_model",
        "decision_model",
        "rlm_max_iters",
        "rlm_max_llm_calls",
        "rlm_max_depth",
        "rlm_max_output_chars",
        "history_max_turns",
        "history_max_chars",
        "daytona_exec_timeout_seconds",
    }

    for invalid_payload in (
        {"llm_api_key": "injected"},
        {"daytona_api_key": "injected"},
        {"database_url": "postgresql://attacker/db"},
        {"api_bearer_token": "override"},
        {"llm_base_url": "https://attacker.example/v1"},
        {"daytona_image": "custom-image"},
        {"mlflow_experiment": "other-experiment"},
        {"max_concurrent_turns_per_worker": 4},
        {"rlm_max_iters": 0},
        {"rlm_max_iters": 101},
        {"rlm_max_iters": True},
        {"history_max_turns": False},
        {"rlm_max_llm_calls": 0},
        {"rlm_max_llm_calls": 501},
        {"rlm_max_depth": 0},
        {"rlm_max_depth": 8},
        {"rlm_max_output_chars": 499},
        {"rlm_max_output_chars": 200_001},
        {"history_max_turns": -1},
        {"history_max_turns": 101},
        {"history_max_chars": 999},
        {"history_max_chars": 200_001},
        {"daytona_idle_timeout_minutes": 60},
        {"s3_secret_access_key": "injected"},
        {"daytona_exec_timeout_seconds": 4},
        {"daytona_exec_timeout_seconds": 601},
        {"llm_model": "   "},
        {"sub_llm_model": ""},
        {"decision_model": "   "},
    ):
        rejected = await offline.client.patch("/api/settings", json=invalid_payload)
        assert rejected.status_code == 422, invalid_payload

    # Legacy persisted read-only overrides in Neon are ignored cleanly.
    offline.store.workspace_overrides.update(
        {
            "llm_base_url": "https://legacy.example/v1",
            "daytona_image": "injected-image",
            "mlflow_experiment": "legacy-experiment",
        }
    )
    sanitized = await offline.client.get("/api/settings")
    assert sanitized.status_code == 200
    assert sanitized.json()["overrides"] == {}
    assert sanitized.json()["status"]["llm_base_url"] is None
    assert sanitized.json()["status"]["daytona_image"] == "offline"
    assert sanitized.json()["status"]["mlflow_experiment"] == "fleet-rlm"

    changes = {
        "llm_model": "openai/gpt-4.1",
        "rlm_max_iters": 12,
        "rlm_max_depth": 7,
        "history_max_turns": 0,
        "daytona_exec_timeout_seconds": 45,
    }
    client = offline.client
    for patch in (changes, {"rlm_max_iters": None}):
        response = await client.patch("/api/settings", json=patch)
        assert response.status_code == 200
        body = response.json()
        expected = {key: value for key, value in (changes | patch).items() if value is not None}
        assert body["overrides"] == expected
        assert body["defaults"] == data["defaults"]
        assert body["effective"] == data["defaults"] | expected
    reset = await client.delete("/api/settings")
    assert reset.status_code == 200
    assert reset.json()["overrides"] == {}
    assert reset.json()["effective"] == data["defaults"]

    runtime = api.app.state.runtime
    monkeypatch.setattr(
        runtime,
        "settings",
        runtime.settings.model_copy(
            update={
                "llm_base_url": "https://fixture-user:fixture-pass@llm.test:8443/v1?key=fixture#path",
                "mlflow_tracking_uri": "http://fixture-user@[::1]:5001/tracking?token=fixture#ui",
            }
        ),
    )
    for method in ("GET", "PATCH", "DELETE"):
        kwargs = {"json": {"rlm_max_iters": 12}} if method == "PATCH" else {}
        response = await offline.client.request(method, "/api/settings", **kwargs)
        response.raise_for_status()
        status = response.json()["status"]
        assert status["llm_base_url"] == "https://llm.test:8443/v1"
        assert status["mlflow_tracking_uri"] == "http://[::1]:5001/tracking"

    monkeypatch.setattr(
        runtime,
        "settings",
        runtime.settings.model_copy(
            update={
                "llm_base_url": "https://fixture-user:fixture-pass@[::1/v1",
                "mlflow_tracking_uri": "file:./mlruns",
            }
        ),
    )
    malformed = await offline.client.get("/api/settings")
    malformed.raise_for_status()
    malformed_status = malformed.json()["status"]
    assert malformed_status["llm_base_url"] is None
    assert malformed_status["mlflow_tracking_uri"] == "file:./mlruns"

    monkeypatch.setattr(
        runtime,
        "settings",
        runtime.settings.model_copy(
            update={
                "llm_base_url": (
                    "postgresql://fixture-user:fixture-pass@db.example:5432/llm"
                    "?sslmode=require#frag"
                ),
                "mlflow_tracking_uri": (
                    "postgresql://tracking:secret@db.example/tracking?sslmode=require#frag"
                ),
            }
        ),
    )
    database_urls = await offline.client.get("/api/settings")
    database_urls.raise_for_status()
    database_status = database_urls.json()["status"]
    assert database_status["llm_base_url"] == "postgresql://db.example:5432/llm"
    assert database_status["mlflow_tracking_uri"] == "postgresql://db.example/tracking"
    rendered = database_urls.text
    assert "fixture-pass" not in rendered
    assert "secret" not in rendered


@pytest.mark.parametrize(
    ("dialect", "model", "base_url", "expected_read", "expected_retries"),
    [
        ("openai", "gpt-4.1", None, 180.0, 1),
        ("anthropic", "claude-sonnet-4-6", None, 180.0, 1),
        ("gemini", "gemini-2.5-flash", None, 180.0, 1),
        ("openai_compatible", "gpt-4.1", "https://gateway.invalid/v1", 180.0, 1),
        ("neon_ai_gateway", "claude-sonnet-4-6", GATEWAY_HOST, 180.0, 1),
        ("typesafe", "jev-1.14.0", None, 30.0, 0),
        (None, "typesafe/jev-1.14.0", None, 30.0, 0),
    ],
)
def test_lm_builders_attach_finite_lm15_timeouts_retry_bounds_and_cache(
    dialect: str | None,
    model: str,
    base_url: str | None,
    expected_read: float,
    expected_retries: int,
) -> None:
    if dialect == "neon_ai_gateway":
        gateway.record_gateway_models(
            GATEWAY_HOST, [("claude-sonnet-4-6", ["/anthropic/v1/messages"])]
        )
    lm = build_lm(dialect, "auto", model, "stub-key", base_url)
    timeout = lm.kwargs["timeout"]
    assert isinstance(timeout, dspy.lm15.Timeouts)
    assert (timeout.connect, timeout.read, timeout.write, timeout.pool) == (
        10.0,
        expected_read,
        30.0,
        10.0,
    )
    assert lm.num_retries == expected_retries

    custom_settings = _make_settings(
        lm_connect_timeout_seconds=7.0,
        lm_read_timeout_seconds=95.0,
        lm_write_timeout_seconds=20.0,
        lm_pool_timeout_seconds=8.0,
        lm_num_retries=2,
        gate_read_timeout_seconds=15.0,
        gate_num_retries=1,
    )
    chat_lm = settings_lm(custom_settings, custom_settings.llm_model)
    assert chat_lm.kwargs["timeout"] == dspy.lm15.Timeouts(
        connect=7.0, read=95.0, write=20.0, pool=8.0
    )
    assert chat_lm.num_retries == 2
    gate_lm = resolution.resolve_decision_lm(custom_settings)
    assert gate_lm.kwargs["timeout"] == dspy.lm15.Timeouts(
        connect=7.0, read=15.0, write=20.0, pool=8.0
    )
    assert gate_lm.num_retries == 1

    # role_lm applies chat and gate bounds.
    chat_role_lm = factory.role_lm(
        factory.RoleModelConfig(model="gpt-4.1", dialect="openai", api_key="stub-key"),
        settings=custom_settings,
    )
    assert chat_role_lm.kwargs["timeout"] == chat_lm.kwargs["timeout"]
    assert chat_role_lm.num_retries == 2
    gate_role_lm = factory.role_lm(
        factory.RoleModelConfig(model="typesafe/jev-1.14.0", api_key="stub-key"),
        settings=custom_settings,
        allow_prompt_cache=False,
    )
    assert gate_role_lm.kwargs["timeout"] == dspy.lm15.Timeouts(
        connect=7.0, read=15.0, write=20.0, pool=8.0
    )
    assert gate_role_lm.num_retries == 1
    assert gate_role_lm.kwargs.get("prompt_cache") is None

    # lm15.Timeouts must serialize in dspy.cache keys so optimizer memory caching hits.
    dspy.configure_cache(enable_disk_cache=False, enable_memory_cache=True)
    cache_key = dspy.cache.cache_key(
        {"model": chat_lm.model, "timeout": chat_lm.kwargs["timeout"], "messages": ["ping"]}
    )
    assert isinstance(cache_key, str) and len(cache_key) == 64
    dspy.cache.put(
        {"model": chat_lm.model, "timeout": chat_lm.kwargs["timeout"], "messages": ["ping"]},
        {"answer": "pong"},
    )
    assert dspy.cache.get(
        {"model": chat_lm.model, "timeout": chat_lm.kwargs["timeout"], "messages": ["ping"]}
    ) == {"answer": "pong"}


async def test_http_models_open_helpers_attach_bounds_and_honor_deferred_close(
    monkeypatch,
) -> None:
    import asyncio
    from unittest.mock import AsyncMock

    custom_settings = _make_settings(
        lm_connect_timeout_seconds=6.0,
        lm_read_timeout_seconds=88.0,
        lm_write_timeout_seconds=19.0,
        lm_pool_timeout_seconds=7.0,
        lm_num_retries=2,
        gate_read_timeout_seconds=14.0,
        gate_num_retries=1,
    )
    store = MemoryProviders()
    chat_provider, gate_provider = [
        await store.create(
            None,
            name=name,
            dialect=dialect,
            api_mode="auto",
            base_url=None,
            api_key_ciphertext=None,
            credential_source="explicit",
            cached_models_json=(
                [{"id": "gpt-4.1", "efforts": ["low", "medium", "high"]}]
                if dialect == "openai"
                else []
            ),
        )
        for name, dialect in (("Registered OpenAI", "openai"), ("Registered Jev", "typesafe"))
    ]
    get_provider = AsyncMock(side_effect=store.get)
    monkeypatch.setattr(db_providers, "get_llm_provider", get_provider)

    closed: list[dspy.BaseLM] = []

    async def track_close(model: dspy.BaseLM) -> None:
        closed.append(model)

    monkeypatch.setattr(factory, "close_lm", track_close)
    monkeypatch.setattr(factory, "close_lm", track_close)

    runtime = SimpleNamespace(
        settings=custom_settings,
        sessionmaker=AsyncMock(),
        lm=dspy.LM("openai/gpt-4o-mini"),
        sub_lm=dspy.LM("openai/gpt-4o-mini"),
        decision_lm=dspy.LM("typesafe:jev-1.14.0"),
    )
    effective = custom_settings.model_copy(
        update={
            "sub_llm_model": f"provider/{chat_provider.id}/gpt-4.1",
            "decision_model": f"provider/{gate_provider.id}/jev-1.14.0",
        }
    )

    # Normal exit closes owned chat, sub, and decision LMs with expected bounds.
    owned_lms = factory.OwnedLMs()
    pinned_model = f"provider/{chat_provider.id}/gpt-4.1"
    async with model_access.open_chat_model(
        runtime,  # type: ignore[arg-type]
        effective,
        pinned_model,
        {"model": pinned_model, "effort": "medium"},
        owned_lms=owned_lms,
    ) as (chat_lm, label):
        assert label == "Registered OpenAI · gpt-4.1"
        assert chat_lm.kwargs["reasoning_effort"] == "medium"
        assert chat_lm.kwargs["timeout"] == dspy.lm15.Timeouts(
            connect=6.0, read=88.0, write=19.0, pool=7.0
        )
        assert chat_lm.num_retries == 2
        assert owned_lms.is_deferred(chat_lm) is False
    get_provider.assert_awaited_once_with(runtime.sessionmaker, chat_provider.id)
    assert closed == [chat_lm]

    chat_provider.cached_models_json = []
    get_provider.reset_mock()
    async with model_access.open_chat_model(
        runtime,  # type: ignore[arg-type]
        effective,
        pinned_model,
        {"model": "openai/gpt-4o-mini", "effort": "medium"},
    ) as (chat_with_stale_preference, _):
        assert chat_with_stale_preference.kwargs.get("reasoning_effort") is None
    get_provider.assert_awaited_once_with(runtime.sessionmaker, chat_provider.id)
    assert closed == [chat_lm, chat_with_stale_preference]

    async with model_access.open_sub_lm(
        runtime,  # type: ignore[arg-type]
        effective,
    ) as sub_lm:
        assert sub_lm.kwargs["timeout"] == dspy.lm15.Timeouts(
            connect=6.0, read=88.0, write=19.0, pool=7.0
        )
        assert sub_lm.num_retries == 2
    assert closed[-1] is sub_lm

    async with model_access.open_decision_lm(
        runtime,  # type: ignore[arg-type]
        effective,
    ) as decision_lm:
        assert decision_lm.kwargs["timeout"] == dspy.lm15.Timeouts(
            connect=6.0, read=14.0, write=19.0, pool=7.0
        )
        assert decision_lm.num_retries == 1
        assert decision_lm.kwargs.get("prompt_cache") is None
    assert closed[-1] is decision_lm

    # Deferred close skips premature close_lm on exit and closes once the worker future finishes.
    closed.clear()
    deferred_owned = factory.OwnedLMs()
    worker_future: asyncio.Future[object] = asyncio.get_running_loop().create_future()
    async with (
        model_access.open_chat_model(
            runtime,  # type: ignore[arg-type]
            effective,
            f"provider/{chat_provider.id}/gpt-4.1",
            owned_lms=deferred_owned,
        ) as (deferred_chat, _),
        model_access.open_sub_lm(
            runtime,  # type: ignore[arg-type]
            effective,
            owned_lms=deferred_owned,
        ) as deferred_sub,
    ):
        deferred_owned.defer_to(worker_future)
        assert deferred_owned.is_deferred(deferred_chat)
        assert deferred_owned.is_deferred(deferred_sub)
    assert closed == []
    worker_future.set_result(None)
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert closed == [deferred_chat, deferred_sub]


def test_turn_failure_message_classifies_all_dspy_lm_errors_and_chains() -> None:
    def with_arbitrary_cause(err: Exception) -> Exception:
        err.__cause__ = RuntimeError("underlying transport error")
        return err

    def wrapped_outer(err: Exception) -> Exception:
        outer = RuntimeError("outer wrapper")
        outer.__cause__ = err
        return outer

    # Billing errors survive wrapped causes for workspace models.
    for bill in (
        dspy.LMBillingError("402"),
        with_arbitrary_cause(dspy.LMBillingError("402")),
        wrapped_outer(dspy.LMBillingError("402")),
    ):
        assert "Billing failed while using m." in turn_failure_message(bill, "m")

    for auth in (
        dspy.LMAuthError("401 sk-secret-token-1234567890"),
        with_arbitrary_cause(dspy.LMAuthError("401")),
    ):
        assert (
            turn_failure_message(auth, "m")
            == "Workspace model authentication failed. Check provider credentials."
        )

    # Rate limit with and without retry_after.
    assert (
        turn_failure_message(
            with_arbitrary_cause(dspy.LMRateLimitError("429", retry_after=12.1)), "m"
        )
        == "Model rate limit reached. Retry in 13s."
    )
    assert (
        turn_failure_message(dspy.LMRateLimitError("429"), "m")
        == "Model rate limit reached. Please retry shortly."
    )

    # Context window, unsupported model, unsupported feature, timeout, server/stream errors.
    assert (
        turn_failure_message(
            with_arbitrary_cause(dspy.ContextWindowExceededError(message="full")), "m"
        )
        == "The conversation or input exceeded this model's context window. "
        "Start a new thread or reduce selected files."
    )
    assert (
        turn_failure_message(with_arbitrary_cause(dspy.LMUnsupportedModelError("404")), "m")
        == "The selected model is unavailable on this provider. Choose another model."
    )
    assert (
        turn_failure_message(with_arbitrary_cause(dspy.LMUnsupportedFeatureError("no audio")), "m")
        == "The selected model does not support a feature required for this turn. "
        "Choose another model."
    )
    lm_timeout = with_arbitrary_cause(dspy.LMTimeoutError("timed out"))
    assert is_timeout_error(lm_timeout) is True
    assert is_timeout_error(wrapped_outer(lm_timeout)) is True
    assert is_timeout_error(httpx.ReadTimeout("socket timed out")) is True
    assert is_timeout_error(dspy.LMLockTimeoutError("lock timeout")) is True
    assert is_timeout_error(ExceptionGroup("batch", [lm_timeout])) is True
    assert turn_failure_message(lm_timeout, "m") == "Turn timed out"
    for temp in (
        with_arbitrary_cause(dspy.LMServerError("503")),
        with_arbitrary_cause(dspy.LMStreamAssemblyError("truncated")),
        with_arbitrary_cause(dspy.LMTransportError("connection reset")),
    ):
        assert (
            turn_failure_message(temp, "m")
            == "The model provider encountered a temporary error. Please retry."
        )

    # SandboxStartupError chained with TimeoutError must preserve Daytona guidance, not timeout.
    from fleet_rlm.config import WORKSPACE_STARTUP_HELP
    from fleet_rlm.sandbox.daytona import SandboxStartupError

    startup_timeout = SandboxStartupError("Daytona startup timed out")
    startup_timeout.__cause__ = TimeoutError("create timed out")
    assert turn_failure_message(startup_timeout, "m") == WORKSPACE_STARTUP_HELP

    # Secret scrubbing protects primary_model if it ever contained a token.
    scrubbed = turn_failure_message(dspy.LMBillingError("402"), "sk-live-secret-1234567890abcdef")
    assert "sk-live-secret" not in scrubbed and "[REDACTED]" in scrubbed


async def test_open_decision_lm_never_closes_borrowed_ambient_lm(monkeypatch) -> None:
    closed: list[dspy.BaseLM] = []

    async def track_close(model: dspy.BaseLM) -> None:
        closed.append(model)

    monkeypatch.setattr(factory, "close_lm", track_close)

    base_settings = _make_settings(decision_model="typesafe:jev-1.14.0")
    effective = base_settings.model_copy(update={"decision_model": "typesafe:jev-1.15.0"})
    runtime = SimpleNamespace(
        settings=base_settings,
        sessionmaker=AsyncMock(),
        lm=dspy.LM("openai/gpt-4o-mini"),
        sub_lm=dspy.LM("openai/gpt-4o-mini"),
        decision_lm=dspy.LM("typesafe:jev-1.14.0"),
    )

    ambient = dspy.LM("typesafe:jev-1.15.0")
    with dspy.context(lm=ambient):
        async with model_access.open_decision_lm(
            runtime,  # type: ignore[arg-type]
            effective,
        ) as lm:
            assert lm is ambient
    assert closed == []

    # Without a matching ambient LM, open_decision_lm owns and closes the new LM.
    async with model_access.open_decision_lm(
        runtime,  # type: ignore[arg-type]
        effective,
    ) as owned_lm:
        assert owned_lm is not ambient
    assert closed == [owned_lm]


def test_turn_budget_reserves_execution_time():
    with pytest.raises(ValueError, match="5 seconds for execution"):
        _make_settings(stale_run_timeout_seconds=30, turn_cancel_grace_seconds=28)
    _make_settings(stale_run_timeout_seconds=30, turn_cancel_grace_seconds=23)


def test_build_dspy_lm_accepts_settings_and_detects_neon_jev_gate_models() -> None:
    custom_settings = _make_settings(
        lm_connect_timeout_seconds=6.0,
        lm_read_timeout_seconds=90.0,
        lm_write_timeout_seconds=18.0,
        lm_pool_timeout_seconds=7.0,
        lm_num_retries=2,
        gate_read_timeout_seconds=13.0,
        gate_num_retries=1,
    )

    chat_lm = build_lm("openai", "auto", "gpt-4.1", "stub-key", settings=custom_settings)
    assert "settings" not in chat_lm.kwargs
    assert chat_lm.kwargs["timeout"] == dspy.lm15.Timeouts(
        connect=6.0, read=90.0, write=18.0, pool=7.0
    )
    assert chat_lm.num_retries == 2

    gate_lm = build_lm(None, "auto", "typesafeai-jev-1-14-0", "stub-key", settings=custom_settings)
    assert "settings" not in gate_lm.kwargs
    assert gate_lm.kwargs["timeout"] == dspy.lm15.Timeouts(
        connect=6.0, read=13.0, write=18.0, pool=7.0
    )
    assert gate_lm.num_retries == 1

    gateway_jev_role = factory.role_lm(
        factory.RoleModelConfig(
            model="typesafeai-jev-1-14-0",
            dialect="neon_ai_gateway",
            api_key="stub-key",
            base_url="https://gateway.invalid",
        ),
        settings=custom_settings,
    )
    assert gateway_jev_role.kwargs["timeout"] == dspy.lm15.Timeouts(
        connect=6.0, read=13.0, write=18.0, pool=7.0
    )
    assert gateway_jev_role.num_retries == 1


async def test_environment_model_catalog_route_validation_and_thread_override_lifecycle(
    offline, monkeypatch
):
    from fleet_rlm.cli import main as cli

    runtime = api.app.state.runtime
    gateway_host = "https://br-env-catalog-api.ai.us-east-2.aws.neon.tech"

    # 1. Gateway cache filters out decision & non-chat endpoints and enforces TTL.
    gateway.record_gateway_models(
        gateway_host,
        [
            ("claude-sonnet-5-5", ("/anthropic/v1/messages",)),
            ("gpt-5-mini", ("/openai/v1/responses",)),
            ("typesafeai-jev-1-14-0", ("/typesafe/v1/systemone",)),
            ("text-embedding-3-large", ("/v1/embeddings",)),
        ],
    )
    assert gateway.cached_gateway_chat_models(gateway_host) == ("claude-sonnet-5-5", "gpt-5-mini")

    # 2. GET /api/settings/models populates Neon AI Gateway cached chat models + normalized labels.
    gateway_settings = runtime.settings.model_copy(
        update={
            "llm_model": "openai/gpt-5-mini",
            "sub_llm_model": "gpt-5-mini",
            "llm_api_key": None,
            "llm_base_url": None,
            "neon_ai_gateway_base_url": gateway_host,
            "neon_ai_gateway_token": SecretStr("gw-env-token"),
        }
    )
    monkeypatch.setattr(runtime, "settings", gateway_settings)
    gw_catalog = (await offline.client.get("/api/settings/models")).json()
    by_id = {item["id"]: item for item in gw_catalog["models"]}
    assert by_id["openai/gpt-5-mini"]["label"] == "GPT-5-mini"
    assert by_id["openai/gpt-5-mini"]["dialect"] == "neon_ai_gateway"
    assert by_id["openai/gpt-5-mini"]["provider"] == "Neon AI Gateway"
    assert by_id["claude-sonnet-5-5"]["dialect"] == "neon_ai_gateway"
    assert "typesafeai-jev-1-14-0" not in by_id
    assert "text-embedding-3-large" not in by_id

    # Decision alias expires on TTL, while cached gateway chat routes stay until discovery replaces.
    future = llm_gateway.time.monotonic() + llm_gateway._CACHE_TTL_SECONDS + 10.0
    monkeypatch.setattr(llm_gateway.time, "monotonic", lambda: future)
    assert gateway.cached_gateway_decision_model(gateway_host) is None
    assert gateway.cached_gateway_chat_models(gateway_host) == ("claude-sonnet-5-5", "gpt-5-mini")

    # Warm gateway cache rejects a retired gateway model, while cold cache after restart keeps
    # valid saved gateway overrides usable and still blocks invalid/decision overrides with 409.
    session = offline.store.session
    session.model_override = "claude-retired"
    assert (await offline.client.get(f"{offline.base}/chat-model")).status_code == 409

    gateway.invalidate_gateway_cache(gateway_host)
    session.model_override = "vendor/reasoning-1"
    discover = AsyncMock(side_effect=ProviderProbeError("Temporarily unavailable"))
    monkeypatch.setattr(llm_catalog, "list_models", discover)
    assert (await offline.client.get(f"{offline.base}/chat-model")).status_code == 503
    discover.assert_awaited_once_with("neon_ai_gateway", gateway_host, "gw-env-token")

    async def discover_responses_model(*_args):
        gateway.record_gateway_models(
            gateway_host, [("vendor/reasoning-1", ("/openai/v1/responses",))]
        )
        return []

    discover.side_effect = discover_responses_model
    cold_ok = await offline.client.get(f"{offline.base}/chat-model")
    assert cold_ok.status_code == 200
    assert cold_ok.json()["id"] == "vendor/reasoning-1"
    # Use the actual model factory for this assertion instead of the offline fixture's LM.
    with monkeypatch.context() as routing:
        routing.setattr(resolution, "settings_lm", settings_lm)
        async with model_access.open_chat_model(
            runtime, gateway_settings, session.model_override
        ) as (model, _):
            assert model.kwargs["api_base"] == f"{gateway_host}/openai/v1"
    assert discover.await_count == 2

    gateway.invalidate_gateway_cache(gateway_host)
    session.model_override = "typesafeai-jev-1-14-0"
    cold_bad = await offline.client.get(f"{offline.base}/chat-model")
    assert cold_bad.status_code == 409
    assert (
        await offline.client.post(
            f"{offline.base}/chat",
            json={"messages": [{"role": "user", "parts": [{"type": "text", "text": "Hi"}]}]},
        )
    ).status_code == 409
    session.model_override = None

    # 3. Direct OpenAI route: dialect and route/role checks on Settings, preview, session, chat, CLI
    direct_settings = runtime.settings.model_copy(
        update={
            "llm_model": "openai/gpt-5-mini",
            "sub_llm_model": "openai/gpt-5-nano",
            "llm_api_key": SecretStr("sk-openai-direct"),
            "llm_base_url": None,
            "neon_ai_gateway_base_url": None,
            "neon_ai_gateway_token": None,
        }
    )
    monkeypatch.setattr(runtime, "settings", direct_settings)
    direct_catalog = (await offline.client.get("/api/settings/models")).json()
    direct_by_id = {item["id"]: item for item in direct_catalog["models"]}
    assert direct_by_id["openai/gpt-5-mini"] == {
        "id": "openai/gpt-5-mini",
        "label": "GPT-5-mini",
        "provider": "Environment",
        "dialect": "openai",
        "role": "chat",
    }
    assert direct_by_id["openai/gpt-5-nano"]["dialect"] == "openai"

    # Mismatched direct sub_llm_model provider is omitted from chat options so picker stays valid.
    mixed_direct = direct_settings.model_copy(
        update={"sub_llm_model": "anthropic/claude-haiku-4-5"}
    )
    monkeypatch.setattr(runtime, "settings", mixed_direct)
    mixed_catalog = (await offline.client.get("/api/settings/models")).json()
    assert [item["id"] for item in mixed_catalog["models"]] == ["openai/gpt-5-mini"]
    sub_catalog = (
        await offline.client.get("/api/settings/models", params={"role": "sub_llm_model"})
    ).json()
    assert sub_catalog["workspace_default"] == "anthropic/claude-haiku-4-5"
    assert [item["id"] for item in sub_catalog["models"]] == ["anthropic/claude-haiku-4-5"]
    monkeypatch.setattr(runtime, "settings", direct_settings)

    # Generic prefixes map dialect to None; custom llm_base_url maps to openai_compatible.
    assert resolution.env_model_dialect(direct_settings, "llm_model", "custom/model") is None
    custom_settings = direct_settings.model_copy(
        update={
            "llm_model": "openai/deepseek/deepseek-v4.1-flash",
            "llm_base_url": "http://127.0.0.1:8000/v1",
            "llm_api_key": None,
        }
    )
    assert (
        resolution.env_model_dialect(
            custom_settings, "llm_model", "openai/deepseek/deepseek-v4.1-flash"
        )
        == "openai_compatible"
    )
    monkeypatch.setattr(runtime, "settings", custom_settings)
    assert (
        await offline.client.patch(
            "/api/settings", json={"llm_model": "openai/deepseek/deepseek-v4.1-flash"}
        )
    ).status_code == 200
    await offline.client.delete("/api/settings")

    # Restore direct OpenAI route and verify 422 rejections on Settings PATCH and preview.
    monkeypatch.setattr(runtime, "settings", direct_settings)
    for bad_patch in (
        {"llm_model": "typesafe:jev-1.14.0"},
        {"sub_llm_model": "typesafe:jev-1.14.0"},
        {"llm_model": "anthropic/claude-sonnet-4-6"},
        {"sub_llm_model": "gemini/gemini-2.5-pro"},
        {"llm_model": "bogus/model"},
        {"decision_model": "openai/gpt-5-mini"},
    ):
        resp = await offline.client.patch("/api/settings", json=bad_patch)
        assert resp.status_code == 422, bad_patch

    preview_ok = await offline.client.get(
        "/api/settings/chat-model", params={"model": "openai/gpt-5-nano"}
    )
    assert preview_ok.status_code == 200
    assert preview_ok.json()["label"] == "GPT-5-nano"

    for bad_preview in (
        "typesafe:jev-1.14.0",
        "anthropic/claude-sonnet-4-6",
        "openai/gpt-4.1-unlisted",
        "bogus/model",
    ):
        resp = await offline.client.get("/api/settings/chat-model", params={"model": bad_preview})
        assert resp.status_code == 422, bad_preview

    # 4. Session PATCH restricts picks to listed chat options; unavailable override returns 409.
    session = offline.store.session
    for bad_override in ("typesafe:jev-1.14.0", "anthropic/claude-sonnet-4-6", "openai/unlisted"):
        resp = await offline.client.patch(offline.base, json={"model_override": bad_override})
        assert resp.status_code == 422, bad_override

    session.model_override = "anthropic/claude-sonnet-4-6"
    chat_model_409 = await offline.client.get(f"{offline.base}/chat-model")
    assert chat_model_409.status_code == 409
    assert "Reset it to Default model" in chat_model_409.json()["detail"]

    chat_409 = await offline.client.post(
        f"{offline.base}/chat",
        json={"messages": [{"role": "user", "parts": [{"type": "text", "text": "Hi"}]}]},
    )
    assert chat_409.status_code == 409
    assert "Reset it to Default model" in chat_409.json()["detail"]
    assert session.model_override == "anthropic/claude-sonnet-4-6"  # Preserved for UI reset.
    offline.finish.assert_not_awaited()

    # A model selected while it was an effective sub-model remains a valid thread pin.
    prior_model = "openai/gpt-4.1-mini"
    assert (
        await offline.client.patch("/api/settings", json={"sub_llm_model": prior_model})
    ).status_code == 200
    assert (
        await offline.client.get("/api/settings/chat-model", params={"model": prior_model})
    ).status_code == 200
    session.model_override = prior_model
    assert (
        await offline.client.patch("/api/settings", json={"sub_llm_model": None})
    ).status_code == 200
    metadata = await offline.client.get(f"{offline.base}/chat-model")
    assert metadata.json()["id"] == prior_model
    assert (
        await offline.client.post(
            f"{offline.base}/chat",
            json={"messages": [{"role": "user", "parts": [{"type": "text", "text": "Hi"}]}]},
        )
    ).status_code == 200

    # 5. CLI optimization rejects incompatible model/role combinations before touching DB slots.
    engine = SimpleNamespace(dispose=AsyncMock())
    monkeypatch.setattr(core, "create_db", lambda _s: (engine, object()))
    monkeypatch.setattr(core, "check_schema_revision", AsyncMock())
    monkeypatch.setattr(
        db_providers, "get_workspace_settings_overrides", AsyncMock(return_value={})
    )
    for program, bad_model in (
        ("agent", "typesafe:jev-1.14.0"),
        ("agent", "anthropic/claude-sonnet-4-6"),
        ("skills", "openai/gpt-5-mini"),
    ):
        req = optimize_runs.Request(program=program, kind="evaluate", rows=[], model=bad_model)
        with pytest.raises(ValueError, match=r"Select|does not match"):
            await cli._optimize(direct_settings, req, lambda _line: None)
