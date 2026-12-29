"""API integration tests for Neon AI Gateway providers, settings, SSRF, and decision models."""

from __future__ import annotations

import json
import socket
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import SecretStr

from fleet_rlm import api, db, llm
from fleet_rlm.accounts import SERVER_ACCOUNT
from fleet_rlm.http import models as http_models

GATEWAY_HOST = "https://br-branch-123-api.ai.us-east-2.aws.neon.tech"
GATEWAY_TOKEN = "nt_live_gatewaytesttoken123456"


class _MemoryProviders:
    def __init__(self) -> None:
        self.rows: dict[UUID, db.LLMProvider] = {}
        self.overrides: dict[str, object] = {}

    async def get_overrides(self, _db) -> dict[str, object]:
        return dict(self.overrides)

    async def update_overrides(self, _db, changes) -> dict[str, object]:
        merged = self.overrides | changes
        self.overrides = {k: v for k, v in merged.items() if v is not None}
        return dict(self.overrides)

    async def list(self, _db, *, owner) -> list[db.LLMProvider]:
        return sorted(self.rows.values(), key=lambda row: (row.name, row.id))

    async def get(self, _db, provider_id: UUID, *, owner) -> db.LLMProvider | None:
        return self.rows.get(provider_id)

    async def create(self, _db, *, owner, **values: Any) -> db.LLMProvider:
        now = datetime.now(UTC)
        row = db.LLMProvider(id=uuid4(), created_at=now, updated_at=now, **values)
        self.rows[row.id] = row
        return row

    async def update(
        self, _db, provider_id: UUID, *, owner, expected_updated_at=None, **values: Any
    ):
        row = self.rows.get(provider_id)
        if row is not None:
            for key, value in values.items():
                setattr(row, key, value)
            row.updated_at = datetime.now(UTC)
        return row

    async def delete(self, _db, provider_id: UUID, *, owner):
        return self.rows.pop(provider_id, None)


def _public_address(host: str, port: int, **_kwargs: Any):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]


async def test_api_branch_env_neon_gateway_provider_crud_ssrf_and_decision_model(
    offline: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _MemoryProviders()
    for name, method in {
        "list_llm_providers": store.list,
        "get_llm_provider": store.get,
        "create_llm_provider": store.create,
        "update_llm_provider": store.update,
        "delete_llm_provider": store.delete,
        "get_workspace_settings_overrides": store.get_overrides,
        "update_workspace_settings_overrides": store.update_overrides,
    }.items():
        monkeypatch.setattr(db, name, method)
    monkeypatch.setattr(llm.endpoints.socket, "getaddrinfo", _public_address)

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
    effective = await http_models.effective_settings(api.app.state.runtime, SERVER_ACCOUNT)
    async with http_models.open_decision_lm(
        api.app.state.runtime, SERVER_ACCOUNT, effective
    ) as dlm:
        assert dlm.model == "typesafe:typesafeai-jev-1-14-0"
        assert dlm.kwargs["api_base"] == f"{GATEWAY_HOST}/typesafe"
        assert dlm.kwargs["api_key"] == GATEWAY_TOKEN


async def test_api_gateway_settings_status_validation_reasoning_and_patch_transitions(
    offline: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _MemoryProviders()
    for name, method in {
        "list_llm_providers": store.list,
        "get_llm_provider": store.get,
        "create_llm_provider": store.create,
        "update_llm_provider": store.update,
        "delete_llm_provider": store.delete,
        "get_workspace_settings_overrides": store.get_overrides,
        "update_workspace_settings_overrides": store.update_overrides,
    }.items():
        monkeypatch.setattr(db, name, method)
    monkeypatch.setattr(llm.endpoints.socket, "getaddrinfo", _public_address)

    # 1. Blank FLEET_LLM_API_KEY without Neon AI Gateway does NOT report neon_ai_gateway.
    admin = {"Authorization": "Bearer gateway-admin-token"}
    blank_settings = offline.settings.model_copy(
        update={
            "llm_api_key": SecretStr("   "),
            "llm_base_url": None,
            "neon_ai_gateway_base_url": None,
            "neon_ai_gateway_token": None,
            "provider_admin_token": SecretStr("gateway-admin-token"),
        }
    )
    api.app.state.runtime = replace(api.app.state.runtime, settings=blank_settings)
    status = (await offline.client.get("/api/settings", headers=admin)).json()["status"]
    assert status["llm_credential_source"] == "workspace_env"
    assert status["llm_api_key_configured"] is False
    assert status["neon_ai_gateway_configured"] is False

    # 2. Mixed config (FLEET_LLM_API_KEY + NEON_AI_GATEWAY_*) reports workspace_env and keeps
    # chat model label off the gateway host.
    mixed_settings = offline.settings.model_copy(
        update={
            "llm_api_key": SecretStr("sk-direct-key"),
            "llm_base_url": None,
            "neon_ai_gateway_base_url": GATEWAY_HOST,
            "neon_ai_gateway_token": SecretStr(GATEWAY_TOKEN),
            "provider_admin_token": SecretStr("gateway-admin-token"),
            "credentials_encryption_key": SecretStr("a" * 24),
        }
    )
    api.app.state.runtime = replace(api.app.state.runtime, settings=mixed_settings)
    mixed_status = (await offline.client.get("/api/settings", headers=admin)).json()["status"]
    assert mixed_status["llm_credential_source"] == "workspace_env"
    _, label, owned = await http_models._resolve_chat_model(
        api.app.state.runtime, SERVER_ACCOUNT, mixed_settings, None
    )
    assert label == f"workspace provider · {mixed_settings.llm_model}"
    assert owned is False

    # 3. With TYPESAFE_API_KEY set alongside NEON_AI_GATEWAY_*, env Neon Jev IDs are rejected.
    monkeypatch.setenv("TYPESAFE_API_KEY", "ts-direct-key")
    rejected_jev = await offline.client.patch(
        "/api/settings",
        headers=admin,
        json={"decision_model": "typesafeai-jev-1-14-0"},
    )
    assert rejected_jev.status_code == 422
    rejected_prefixed = await offline.client.patch(
        "/api/settings",
        headers=admin,
        json={"decision_model": "typesafe:typesafeai-jev-1-14-0"},
    )
    assert rejected_prefixed.status_code == 422
    direct_jev = await offline.client.patch(
        "/api/settings",
        headers=admin,
        json={"decision_model": "typesafe:jev-1.14.0"},
    )
    assert direct_jev.status_code == 200
    monkeypatch.delenv("TYPESAFE_API_KEY")

    # 4. Direct typesafe provider always exposes role="decision" even for legacy cached rows.
    ts_provider = await store.create(
        None,
        owner=None,
        name="Direct TypeSafe",
        dialect="typesafe",
        credential_source="explicit",
        api_mode="auto",
        base_url=None,
        api_key_ciphertext="cipher",
        api_key_hint="ts-...1234",
        default_model="jev-1.14.0",
        cached_models_json=[{"id": "jev-1.14.0", "role": "chat"}],
    )
    catalog = (await offline.client.get("/api/settings/models")).json()
    roles_by_id = {m["id"]: m["role"] for m in catalog["models"]}
    assert roles_by_id[f"provider/{ts_provider.id}/jev-1.14.0"] == "decision"

    # 5. branch_env <-> explicit PATCH transitions and branch_env base_url/api_key rejection.
    created = await offline.client.post(
        "/api/providers",
        headers=admin,
        json={"name": "Switchable Gateway", "dialect": "neon_ai_gateway"},
    )
    assert created.status_code == 201
    provider_id = created.json()["id"]

    # Non-reasoning model on Neon AI Gateway advertises no efforts; reasoning model does.
    non_reasoning = await offline.client.get(
        "/api/settings/chat-model",
        params={"model": f"provider/{provider_id}/gpt-4.1"},
    )
    assert non_reasoning.status_code == 200
    assert non_reasoning.json()["efforts"] == []
    reasoning = await offline.client.get(
        "/api/settings/chat-model",
        params={"model": f"provider/{provider_id}/gpt-5-4-mini"},
    )
    assert reasoning.status_code == 200
    assert reasoning.json()["efforts"] == ["low", "medium", "high"]

    for bad_patch in (
        {"base_url": "https://attacker.example"},
        {"api_key": "nt_live_override12345678"},
    ):
        resp = await offline.client.patch(
            f"/api/providers/{provider_id}", headers=admin, json=bad_patch
        )
        assert resp.status_code == 422

    missing_token = {"credential_source": "explicit", "base_url": GATEWAY_HOST}
    rejected = await offline.client.post(
        "/api/providers",
        headers=admin,
        json={"name": "Incomplete", "dialect": "neon_ai_gateway", **missing_token},
    )
    assert rejected.status_code == 422
    probe = await offline.client.post(
        "/api/providers/probe",
        headers=admin,
        json={"dialect": "neon_ai_gateway", **missing_token},
    )
    assert probe.status_code == 422
    url = f"/api/providers/{provider_id}"
    assert (await offline.client.patch(url, headers=admin, json=missing_token)).status_code == 422

    to_explicit = await offline.client.patch(
        f"/api/providers/{provider_id}",
        headers=admin,
        json={
            "credential_source": "explicit",
            "base_url": f"{GATEWAY_HOST}/openai",
            "api_key": "nt_live_explicit_key_123456",
        },
    )
    assert to_explicit.status_code == 200
    explicit_body = to_explicit.json()
    assert explicit_body["credential_source"] == "explicit"
    assert explicit_body["base_url"] == GATEWAY_HOST
    assert explicit_body["has_api_key"] is True

    for clear in ({"api_key": None}, {"clear_api_key": True}):
        assert (await offline.client.patch(url, headers=admin, json=clear)).status_code == 422
    renamed = await offline.client.patch(url, headers=admin, json={"name": "Renamed"})
    assert renamed.status_code == 200 and renamed.json()["has_api_key"]

    back_to_branch = await offline.client.patch(
        f"/api/providers/{provider_id}",
        headers=admin,
        json={"credential_source": "branch_env"},
    )
    assert back_to_branch.status_code == 200
    branch_body = back_to_branch.json()
    assert branch_body["credential_source"] == "branch_env"
    assert branch_body["base_url"] is None
    assert branch_body["api_key_hint"] is None

    # 6. Probe sanitizes unsafe recovery_url / unavailable_reason across trust boundary.
    orig_get = httpx.AsyncClient.get

    async def fake_malicious_403(self: Any, url: str, **kwargs: Any):
        if not str(url).startswith(GATEWAY_HOST):
            return await orig_get(self, url, **kwargs)
        return httpx.Response(
            403,
            json={
                "unavailable_reason": "<script>alert(1)</script>",
                "recovery_url": "javascript:alert(1)",
            },
        )

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_malicious_403)
    malicious_probe = await offline.client.post(
        "/api/providers/probe",
        headers=admin,
        json={"provider_id": provider_id, "dialect": "neon_ai_gateway"},
    )
    assert malicious_probe.status_code == 200
    malicious_body = malicious_probe.json()
    assert malicious_body["ok"] is False
    assert malicious_body["unavailable_reason"] == "gateway_unavailable"
    assert malicious_body["recovery_url"] is None
    assert "javascript:" not in json.dumps(malicious_body)
    assert "<script>" not in json.dumps(malicious_body)
