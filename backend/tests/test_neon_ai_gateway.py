"""Unit tests for Neon AI Gateway routing, catalog discovery, billing errors, and optimizer."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import Mock

import dspy
import httpx
import pytest
from dspy._vendor.lm15.transports import StdlibTransport, TransportResponse
from dspy.experimental import Noul
from pydantic import SecretStr, ValidationError

from fleet_rlm import api, llm, optimize_runs
from fleet_rlm.config import (
    Settings,
    contains_secret,
    normalize_neon_ai_gateway_base_url,
    scrub_secrets,
)
from fleet_rlm.http.turn.state import turn_failure_message
from fleet_rlm.llm import catalog as llm_catalog
from fleet_rlm.llm import gateway as llm_gateway
from fleet_rlm.optimize import programs as optimize_programs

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
    ("raw", "expected"),
    [
        (GATEWAY_HOST, GATEWAY_HOST),
        ("http://localhost:8000/v1", "http://localhost:8000"),
        (f"{GATEWAY_HOST}/", GATEWAY_HOST),
        (f"{GATEWAY_HOST}/v1", GATEWAY_HOST),
        (f"{GATEWAY_HOST}/openai", GATEWAY_HOST),
        (f"{GATEWAY_HOST}/openai/v1/", GATEWAY_HOST),
        (f"{GATEWAY_HOST}/anthropic", GATEWAY_HOST),
        (f"{GATEWAY_HOST}/anthropic/v1", GATEWAY_HOST),
        (f"{GATEWAY_HOST}/gemini/v1beta", GATEWAY_HOST),
        (f"{GATEWAY_HOST}/typesafe", GATEWAY_HOST),
    ],
)
def test_normalize_neon_ai_gateway_base_url(raw: str, expected: str) -> None:
    assert normalize_neon_ai_gateway_base_url(raw) == expected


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
)
def test_normalize_neon_ai_gateway_base_url_rejects_invalid(bad: str) -> None:
    with pytest.raises(ValueError, match="Neon AI Gateway base URL"):
        normalize_neon_ai_gateway_base_url(bad)


def test_settings_optional_llm_api_key_with_neon_ai_gateway_and_secret_scrubbing() -> None:
    settings = _gateway_settings()
    assert settings.llm_api_key is None
    assert settings.has_neon_ai_gateway is True
    assert settings.neon_ai_gateway_base_url == GATEWAY_HOST
    assert GATEWAY_TOKEN in settings.secrets()
    assert contains_secret(f"Authorization: {GATEWAY_TOKEN}")
    assert GATEWAY_TOKEN not in scrub_secrets(f"failed with {GATEWAY_TOKEN}")

    # Missing both LLM key and Neon AI Gateway fails validation.
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            database_url="postgresql://host/db",
            database_direct_url="postgresql://host/db",
            daytona_api_key="offline",
            llm_model="openai/gpt-5",
            sub_llm_model="openai/gpt-5",
        )

    # Half-configured gateway fails validation.
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            database_url="postgresql://host/db",
            database_direct_url="postgresql://host/db",
            daytona_api_key="offline",
            llm_model="openai/gpt-5",
            sub_llm_model="openai/gpt-5",
            neon_ai_gateway_base_url=GATEWAY_HOST,
        )


def test_gateway_route_compilation_and_wire_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    class Captured(BaseException):
        pass

    def capture(_transport: Any, request: Any) -> None:
        raise Captured((request.method, request.url, dict(request.headers)))

    monkeypatch.setattr(StdlibTransport, "stream", capture)

    llm.record_gateway_models(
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
        lm = llm.build_dspy_lm(
            "neon_ai_gateway", api_mode, model, GATEWAY_TOKEN, GATEWAY_HOST, cache=False
        )
        assert lm.supports_function_calling is True
        assert lm.supports_reasoning is True
        with pytest.raises(Captured) as caught:
            lm("fixture")
        method, url, headers = caught.value.args[0]
        assert method == "POST"
        assert url == expected_url
        assert headers.get("Authorization") == f"Bearer {GATEWAY_TOKEN}"

    # TypeSafe System One decision route via Neon AI Gateway.
    class Sig(dspy.Signature):
        text: str = dspy.InputField()
        ok: Noul = dspy.OutputField(desc="Is it valid?")

    decision_lm = llm.resolve_decision_lm(_gateway_settings(decision_model="typesafeai-jev-1-14-0"))
    assert decision_lm.supports_decision_requests is True
    with pytest.raises(Captured) as caught, dspy.context(lm=decision_lm):
        dspy.Predict(Sig)(text="hello")
    method, url, headers = caught.value.args[0]
    assert method == "POST"
    assert url == f"{GATEWAY_HOST}/typesafe/v1/systemone"
    assert headers.get("Authorization") == f"Bearer {GATEWAY_TOKEN}"


@pytest.mark.parametrize(
    ("model", "floating"),
    [
        ("typesafe:jev-latest", True),
        ("typesafe:jev-preview", True),
        ("typesafeai-jev-latest", True),
        ("typesafe-ai/jev", True),
        ("openjev-preview", True),
        ("typesafeai-jev-1-14-0", False),
        ("typesafe:jev-1.14.0", False),
        ("typesafe-ai/jev-1.14.0", False),
    ],
)
def test_floating_decision_model_detection(model: str, floating: bool) -> None:
    assert llm.is_floating_decision_model(model) is floating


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
    models = await llm.list_models("neon_ai_gateway", GATEWAY_HOST, GATEWAY_TOKEN)
    by_id = {m.id: m for m in models}
    assert set(by_id) == {"claude-sonnet-5-5", "typesafeai-jev-1-14-0"}
    assert by_id["claude-sonnet-5-5"].role == "chat"
    assert by_id["claude-sonnet-5-5"].endpoints == (
        "/anthropic/v1/messages",
        "/v1/chat/completions",
    )
    assert by_id["typesafeai-jev-1-14-0"].role == "decision"
    assert by_id["typesafeai-jev-1-14-0"].endpoints == ("/typesafe/v1/systemone",)


async def test_gateway_catalog_raises_billing_error_when_all_models_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recovery = "https://console.neon.tech/app/org-123/billing?tab=ai-gateway"
    payload = {
        "data": [
            {
                "id": "claude-sonnet-5-5",
                "enabled": False,
                "unavailable_reason": "paid_plan_required",
                "recovery_url": recovery,
            }
        ]
    }

    async def fake_get(self: Any, _url: str, headers: dict[str, str] | None = None):
        return httpx.Response(200, json=payload)

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    with pytest.raises(llm.GatewayBillingError) as exc_info:
        await llm.list_models("neon_ai_gateway", GATEWAY_HOST, GATEWAY_TOKEN)
    assert exc_info.value.reason == "paid_plan_required"
    assert exc_info.value.recovery_url == recovery
    assert recovery in str(exc_info.value)


def test_gateway_env_alias_precedence_and_whitespace_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alt_host = "https://br-alt-456-api.ai.us-east-2.aws.neon.tech"
    alt_token = "nt_live_preferredtoken987654321"
    monkeypatch.setenv("NEON_AI_GATEWAY_BASE_URL", GATEWAY_HOST)
    monkeypatch.setenv("NEON_AI_GATEWAY_TOKEN", GATEWAY_TOKEN)

    standalone = Settings(
        _env_file=None,
        database_url="postgresql://host/db",
        database_direct_url="postgresql://host/db",
        daytona_api_key="offline",
        llm_model="claude-sonnet-4-6",
        sub_llm_model="gpt-5-4-mini",
    )
    assert standalone.neon_ai_gateway_base_url == GATEWAY_HOST
    assert standalone.neon_ai_gateway_token is not None
    assert standalone.neon_ai_gateway_token.get_secret_value() == GATEWAY_TOKEN

    monkeypatch.setenv("FLEET_NEON_AI_GATEWAY_BASE_URL", f"{alt_host}/v1")
    monkeypatch.setenv("FLEET_NEON_AI_GATEWAY_TOKEN", alt_token)
    overridden = Settings(
        _env_file=None,
        database_url="postgresql://host/db",
        database_direct_url="postgresql://host/db",
        daytona_api_key="offline",
        llm_model="claude-sonnet-4-6",
        sub_llm_model="gpt-5-4-mini",
    )
    assert overridden.neon_ai_gateway_base_url == alt_host
    assert overridden.neon_ai_gateway_token is not None
    assert overridden.neon_ai_gateway_token.get_secret_value() == alt_token

    blank_constructed = Settings.model_construct(
        neon_ai_gateway_base_url=GATEWAY_HOST,
        neon_ai_gateway_token=SecretStr("   "),
    )
    assert blank_constructed.has_neon_ai_gateway is False


def test_gateway_per_model_supports_reasoning() -> None:
    llm.ensure_neon_gateway_providers()
    for model, expected in (
        ("claude-sonnet-5-5", True),
        ("claude-sonnet-4-6", True),
        ("gpt-5-4-mini", True),
        ("gemini-3-flash", True),
        ("gpt-4.1", False),
        ("gpt-4o-mini", False),
        ("claude-3-5-haiku", False),
    ):
        lm = llm.build_dspy_lm(
            "neon_ai_gateway", "auto", model, GATEWAY_TOKEN, GATEWAY_HOST, cache=False
        )
        assert lm.supports_reasoning is expected, model


def test_gateway_route_preserves_slash_catalog_ids_and_prefix_hints() -> None:
    # Explicit endpoints preserve slash-prefixed catalog IDs without stripping "openai/".
    route, mode, base = llm.compile_gateway_route(
        GATEWAY_HOST,
        "openai/gpt-oss-120b",
        endpoints=("/v1/chat/completions",),
    )
    assert (route, mode, base) == (
        "neon-chat:openai/gpt-oss-120b",
        "chat",
        f"{GATEWAY_HOST}/v1",
    )

    # Cached slash-prefixed catalog ID is also preserved on warm cache.
    llm.record_gateway_models(
        GATEWAY_HOST,
        [("openai/gpt-oss-120b", ["/v1/chat/completions"])],
    )
    assert llm.compile_gateway_route(GATEWAY_HOST, "openai/gpt-oss-120b") == (
        "neon-chat:openai/gpt-oss-120b",
        "chat",
        f"{GATEWAY_HOST}/v1",
    )

    # Cold cache preserves slash-namespaced catalog IDs without stripping "openai/".
    llm.invalidate_gateway_cache()
    assert llm.compile_gateway_route(GATEWAY_HOST, "openai/gpt-oss-120b") == (
        "neon-chat:openai/gpt-oss-120b",
        "chat",
        f"{GATEWAY_HOST}/v1",
    )

    # Warm cache still resolves legacy slash-prefixed routes when the bare ID is cached.
    llm.record_gateway_models(
        GATEWAY_HOST,
        [("claude-sonnet-4-6", ["/anthropic/v1/messages"])],
    )
    assert llm.compile_gateway_route(GATEWAY_HOST, "anthropic/claude-sonnet-4-6") == (
        "neon-anthropic:claude-sonnet-4-6",
        "chat",
        f"{GATEWAY_HOST}/anthropic/v1",
    )

    # Explicit api_mode="responses" takes precedence over native Anthropic endpoint detection.
    assert llm.compile_gateway_route(
        GATEWAY_HOST,
        "claude-sonnet-5-5",
        api_mode="responses",
        endpoints=("/anthropic/v1/messages",),
    ) == (
        "neon-responses:claude-sonnet-5-5",
        "responses",
        f"{GATEWAY_HOST}/openai/v1",
    )

    # Cold cache honors all explicit route prefix hints.
    llm.invalidate_gateway_cache()
    assert llm.compile_gateway_route(GATEWAY_HOST, "neon-responses:gpt-4.1") == (
        "neon-responses:gpt-4.1",
        "responses",
        f"{GATEWAY_HOST}/openai/v1",
    )
    assert llm.compile_gateway_route(GATEWAY_HOST, "openai-chat:gpt-5") == (
        "neon-chat:gpt-5",
        "chat",
        f"{GATEWAY_HOST}/v1",
    )
    assert llm.compile_gateway_route(GATEWAY_HOST, "neon-anthropic:custom-model") == (
        "neon-anthropic:custom-model",
        "chat",
        f"{GATEWAY_HOST}/anthropic/v1",
    )
    assert llm.compile_gateway_route(GATEWAY_HOST, "neon-chat:claude-sonnet-5-5") == (
        "neon-chat:claude-sonnet-5-5",
        "chat",
        f"{GATEWAY_HOST}/v1",
    )


def test_gateway_routes_survive_decision_cache_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(llm_gateway.time, "monotonic", lambda: 0.0)
    llm.record_gateway_models(
        GATEWAY_HOST,
        [("claude-sonnet-4-6", ["/anthropic/v1/messages"]), ("custom", ["/openai/v1/responses"])],
    )
    models = ("anthropic/claude-sonnet-4-6", "custom")
    before = [llm.compile_gateway_route(GATEWAY_HOST, model) for model in models]
    monkeypatch.setattr(llm_gateway.time, "monotonic", lambda: llm_gateway._CACHE_TTL_SECONDS + 1)
    llm.cached_gateway_decision_model(GATEWAY_HOST)
    llm.record_gateway_models("https://other.example", [])
    assert [llm.compile_gateway_route(GATEWAY_HOST, model) for model in models] == before


def test_keyless_agent_worker_preserves_empty_key() -> None:
    settings = _gateway_settings(
        llm_api_key="",
        llm_base_url="http://localhost:8000",
        neon_ai_gateway_base_url=None,
        neon_ai_gateway_token=None,
    )
    assert optimize_runs._worker_settings(settings, "agent")["llm_api_key"] == ""
    assert optimize_runs._worker_settings(settings, "memory")["llm_api_key"] == "disabled"


def test_gateway_decision_model_ranking_and_bounded_host_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    llm.record_gateway_models(
        GATEWAY_HOST,
        [
            ("openjev-qwen35-4b", ["/typesafe/v1/systemone"]),
            ("typesafeai-jev-1-9-0", ["/typesafe/v1/systemone"]),
            ("typesafeai-jev-1-14-0", ["/typesafe/v1/systemone"]),
            ("typesafeai-jev-1-16-0", ["/typesafe/v1/systemone"]),
            ("typesafeai-jev-2-0-0", ["/typesafe/v1/systemone"]),
        ],
        expiring={"typesafeai-jev-2-0-0"},
    )
    assert llm.cached_gateway_decision_model(GATEWAY_HOST) == "typesafeai-jev-1-16-0"

    # Fallback to openjev-* when no non-expiring typesafeai-jev-* exists.
    llm.record_gateway_models(
        GATEWAY_HOST,
        [
            ("custom-systemone", ["/typesafe/v1/systemone"]),
            ("openjev-qwen35-4b", ["/typesafe/v1/systemone"]),
            ("typesafeai-jev-1-14-0", ["/typesafe/v1/systemone"]),
        ],
        expiring={"typesafeai-jev-1-14-0"},
    )
    assert llm.cached_gateway_decision_model(GATEWAY_HOST) == "openjev-qwen35-4b"

    # Bound the host count and expire floating decision model choices.
    now = [1000.0]
    monkeypatch.setattr(llm_gateway.time, "monotonic", lambda: now[0])
    llm.invalidate_gateway_cache()
    for i in range(llm_gateway._MAX_HOST_CACHE_ENTRIES + 10):
        llm.record_gateway_models(
            f"https://br-host-{i}-api.ai.us-east-2.aws.neon.tech",
            [("typesafeai-jev-1-16-0", ["/typesafe/v1/systemone"])],
        )
    last_idx = llm_gateway._MAX_HOST_CACHE_ENTRIES + 9
    last_host = f"https://br-host-{last_idx}-api.ai.us-east-2.aws.neon.tech"
    assert len(llm_gateway._HOST_CACHE) == llm_gateway._MAX_HOST_CACHE_ENTRIES
    assert (
        llm.cached_gateway_decision_model("https://br-host-0-api.ai.us-east-2.aws.neon.tech")
        is None
    )
    assert llm.cached_gateway_decision_model(last_host) == "typesafeai-jev-1-16-0"
    now[0] += llm_gateway._CACHE_TTL_SECONDS + 1.0
    assert llm.cached_gateway_decision_model(last_host) is None


async def test_auto_bind_floating_decision_model_cold_warm_and_startup_warm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    catalog_payload = {
        "data": [
            {
                "id": "openjev-qwen35-4b",
                "enabled": True,
                "endpoints": ["/typesafe/v1/systemone"],
            },
            {
                "id": "typesafeai-jev-1-14-0",
                "enabled": True,
                "endpoints": ["/typesafe/v1/systemone"],
                "expiration_date": "2026-06-01",
            },
            {
                "id": "typesafeai-jev-1-16-0",
                "enabled": True,
                "endpoints": ["/typesafe/v1/systemone"],
            },
        ]
    }
    get = Mock(return_value=httpx.Response(200, json=catalog_payload))
    monkeypatch.setattr(httpx.Client, "get", get)
    settings = _gateway_settings()  # default decision_model == "typesafe:jev-latest"

    # Cold cache discovers concrete gateway decision model synchronously.
    dlm = llm.resolve_decision_lm(settings)
    assert dlm.model == "typesafe:typesafeai-jev-1-16-0"
    assert dlm.kwargs["api_base"] == f"{GATEWAY_HOST}/typesafe"
    get.assert_called_once_with(
        f"{GATEWAY_HOST}/v1/models", headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"}
    )
    get.reset_mock()

    # Warm cache reuses discovered model without hitting network again.
    dlm_warm = llm.resolve_decision_lm(settings)
    assert dlm_warm.model == "typesafe:typesafeai-jev-1-16-0"
    get.assert_not_called()

    # Cold cache network failure safely returns None from helper.
    llm.invalidate_gateway_cache()

    def fake_sync_fail(self: Any, _url: str, headers: dict[str, str] | None = None):
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(httpx.Client, "get", fake_sync_fail)
    assert llm.discover_gateway_decision_model_sync(GATEWAY_HOST, GATEWAY_TOKEN) is None

    # Startup lifespan warmup populates cache asynchronously and ignores probe errors.
    async def fake_async_get(self: Any, url: str, headers: dict[str, str] | None = None):
        return httpx.Response(200, json=catalog_payload)

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_async_get)
    await api._warm_neon_gateway_catalog(settings)
    assert llm.cached_gateway_decision_model(GATEWAY_HOST) == "typesafeai-jev-1-16-0"

    # Startup warmup also runs when an exact (non-floating) decision model is configured.
    llm.invalidate_gateway_cache()
    await api._warm_neon_gateway_catalog(_gateway_settings(decision_model="typesafeai-jev-1-16-0"))
    assert llm.cached_gateway_decision_model(GATEWAY_HOST) == "typesafeai-jev-1-16-0"

    llm.invalidate_gateway_cache()

    async def fake_async_fail(self: Any, _url: str, headers: dict[str, str] | None = None):
        return httpx.Response(503, text="down")

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_async_fail)
    await api._warm_neon_gateway_catalog(settings)  # must not raise
    assert llm.cached_gateway_decision_model(GATEWAY_HOST) is None


def test_optimizer_floating_decision_model_guard_not_bypassed_on_warm_gateway_cache() -> None:
    llm.record_gateway_models(
        GATEWAY_HOST,
        [("typesafeai-jev-1-16-0", ["/typesafe/v1/systemone"])],
    )
    settings = _gateway_settings()  # decision_model == "typesafe:jev-latest"

    # Evaluate mode may expand floating alias to concrete gateway decision model.
    eval_role = llm.resolve_env_role_config(
        settings, "decision_model", allow_floating_expansion=True
    )
    assert eval_role is not None
    assert eval_role.model == "typesafe:typesafeai-jev-1-16-0"

    # Optimize mode NEVER silently pins a floating configured decision_model.
    opt_role = llm.resolve_env_role_config(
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


def _transport_response(status: int, payload: dict[str, Any]) -> TransportResponse:
    return TransportResponse(
        status=status,
        reason="Forbidden" if status == 403 else "Unauthorized",
        headers=[("content-type", "application/json")],
        http_version="HTTP/1.1",
        chunks=iter([json.dumps(payload).encode()]),
        release=lambda _: None,
    )


def test_turn_failure_message_surfaces_real_dspy_403_billing_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    llm.ensure_neon_gateway_providers()
    llm.record_gateway_models(
        GATEWAY_HOST,
        [
            ("claude-sonnet-4-6", ["/anthropic/v1/messages"]),
            ("gpt-5-4-mini", ["/openai/v1/responses"]),
            ("deepseek-v4-1", ["/v1/chat/completions"]),
            ("typesafeai-jev-1-16-0", ["/typesafe/v1/systemone"]),
        ],
    )

    # 1. Real StdlibTransport HTTP 403 with flat Neon payload across all three gateway chat routes.
    flat_payload = {
        "unavailable_reason": "paid_plan_required",
        "recovery_url": "https://console.neon.tech/app/billing",
    }
    monkeypatch.setattr(
        StdlibTransport, "stream", lambda _self, _req: _transport_response(403, flat_payload)
    )
    for model in ("claude-sonnet-4-6", "gpt-5-4-mini", "deepseek-v4-1"):
        lm = llm.build_dspy_lm(
            "neon_ai_gateway",
            "auto",
            model,
            GATEWAY_TOKEN,
            GATEWAY_HOST,
            cache=False,
            num_retries=0,
        )
        with pytest.raises(dspy.LMAuthError) as exc_info:
            lm("fixture")
        msg = turn_failure_message(exc_info.value, f"Neon AI Gateway · {model}")
        assert "Neon AI Gateway" in msg
        assert "403" in msg or "credits" in msg

    # 2. Real StdlibTransport HTTP 403 with provider error.code == paid_plan_required.
    coded_payload = {
        "error": {
            "type": "paid_plan_required",
            "code": "paid_plan_required",
            "message": "Upgrade required",
        }
    }
    monkeypatch.setattr(
        StdlibTransport, "stream", lambda _self, _req: _transport_response(403, coded_payload)
    )
    lm = llm.build_dspy_lm(
        "neon_ai_gateway",
        "auto",
        "claude-sonnet-4-6",
        GATEWAY_TOKEN,
        GATEWAY_HOST,
        cache=False,
        num_retries=0,
    )
    with pytest.raises(dspy.LMAuthError) as exc_info:
        lm("fixture")
    assert "prepaid AI Gateway credits" in turn_failure_message(exc_info.value, "claude-sonnet-4-6")

    # 3. Real StdlibTransport HTTP 403 on TypeSafe gateway extracts JSON reason & recovery_url.
    nested_payload = {
        "error": {
            "unavailable_reason": "paid_plan_required",
            "recovery_url": "https://console.neon.tech/app/billing",
        }
    }
    monkeypatch.setattr(
        StdlibTransport, "stream", lambda _self, _req: _transport_response(403, nested_payload)
    )

    class Sig(dspy.Signature):
        text: str = dspy.InputField()
        ok: Noul = dspy.OutputField(desc="Is it valid?")

    dlm = llm.resolve_decision_lm(_gateway_settings(decision_model="typesafeai-jev-1-16-0")).copy(
        cache=False, num_retries=0
    )
    with pytest.raises(dspy.LMAuthError) as exc_info, dspy.context(lm=dlm):
        dspy.Predict(Sig)(text="hello")
    ts_msg = turn_failure_message(exc_info.value, "typesafe:typesafeai-jev-1-16-0")
    assert "prepaid AI Gateway credits" in ts_msg
    assert "https://console.neon.tech/app/billing" in ts_msg

    # 4. HTTP 401 on Neon AI Gateway and HTTP 403 on direct OpenAI are NOT misclassified as billing.
    monkeypatch.setattr(
        StdlibTransport,
        "stream",
        lambda _self, _req: _transport_response(401, {"error": {"message": "Invalid token"}}),
    )
    with pytest.raises(dspy.LMAuthError) as exc_info:
        lm("fixture")
    assert llm.extract_gateway_billing_error(exc_info.value) is None
    assert turn_failure_message(exc_info.value, "claude-sonnet-4-6") == "Turn failed"

    monkeypatch.setattr(
        StdlibTransport,
        "stream",
        lambda _self, _req: _transport_response(403, {"error": {"message": "Forbidden"}}),
    )
    direct_lm = dspy.LM("openai/gpt-4.1", api_key="sk-test", cache=False, num_retries=0)
    with pytest.raises(dspy.LMAuthError) as exc_info:
        direct_lm("fixture")
    assert llm.extract_gateway_billing_error(exc_info.value) is None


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
        err = llm.GatewayBillingError("paid_plan_required", bad_url)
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
        err = llm.GatewayBillingError(bad_reason)
        assert err.reason == "gateway_unavailable"
        assert bad_reason not in str(err)

    secret_err = llm.GatewayBillingError(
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
    with pytest.raises(llm.ProviderProbeError, match=f"HTTP {status}") as exc_info:
        await llm.list_models("neon_ai_gateway", GATEWAY_HOST, GATEWAY_TOKEN)
    assert not isinstance(exc_info.value, llm.GatewayBillingError)


async def test_catalog_rejects_empty_whitespace_ids_and_marks_typesafe_as_decision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert llm_catalog.ListedModel(id="").answers_in_text() is False
    assert llm_catalog.ListedModel(id="   ").answers_in_text() is False
    assert llm_catalog.ListedModel(id="bad\nid").answers_in_text() is False

    payload = {
        "data": [
            {"id": "", "enabled": True, "endpoints": ["/v1/chat/completions"]},
            {"id": "   ", "enabled": True, "endpoints": ["/typesafe/v1/systemone"]},
            {"id": "bad\njev", "enabled": True, "endpoints": ["/typesafe/v1/systemone"]},
            {"id": "good-chat", "enabled": True, "endpoints": ["/v1/chat/completions"]},
            {
                "id": "typesafeai-jev-1-16-0",
                "enabled": True,
                "endpoints": ["/typesafe/v1/systemone"],
            },
        ]
    }

    async def fake_get(self: Any, _url: str, headers: dict[str, str] | None = None):
        return httpx.Response(200, json=payload)

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    models = await llm.list_models("neon_ai_gateway", GATEWAY_HOST, GATEWAY_TOKEN)
    assert [m.id for m in models] == ["good-chat", "typesafeai-jev-1-16-0"]

    async def fake_listed(_dialect: Any, _base: str | None, _key: str | None):
        return [llm_catalog.ListedModel(id="jev-1.14.0")]

    monkeypatch.setattr(llm_catalog, "listed_models", fake_listed)
    typesafe_models = await llm.list_models("typesafe", None, "ts-key")
    assert len(typesafe_models) == 1
    assert typesafe_models[0].id == "jev-1.14.0"
    assert typesafe_models[0].role == "decision"


def test_optimizer_worker_settings_accept_unset_llm_api_key() -> None:
    settings = _gateway_settings()
    worker_cfg = optimize_runs._worker_settings(settings, "agent")
    assert worker_cfg["llm_api_key"] == "disabled"
    # Verify optimize/worker.py's Settings reconstruction succeeds cleanly without host env!
    reconstructed = Settings(
        _env_file=None,
        database_url="postgresql://unused/unused",
        database_direct_url="postgresql://unused/unused",
        **worker_cfg,
    )
    assert reconstructed.llm_model == "claude-sonnet-4-6"

    env_role = llm.resolve_env_role_config(settings, "llm_model")
    assert env_role is not None
    assert env_role.base_url == f"{GATEWAY_HOST}/anthropic/v1"
    assert env_role.api_key == GATEWAY_TOKEN
    assert GATEWAY_TOKEN in llm.optimizer_secrets(settings, {"llm_model": env_role})
