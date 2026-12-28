"""Registered model providers and their keys."""

import json
import socket
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr

from fleet_rlm import api, db, llm
from fleet_rlm.config import Settings
from fleet_rlm.http import models as http_models


class MemoryProviders:
    """The provider and settings tables, kept in memory."""

    def __init__(self) -> None:
        self.rows: dict[UUID, db.LLMProvider] = {}
        self.overrides: dict[str, object] = {}

    async def get_overrides(self, _sessionmaker) -> dict[str, object]:
        return dict(self.overrides)

    async def update_overrides(self, _sessionmaker, changes) -> dict[str, object]:
        for value in changes.values():
            provider_id = db.model_provider_id(value)
            if provider_id is not None and provider_id not in self.rows:
                raise db.ProviderConflictError("The selected provider no longer exists")
        merged = self.overrides | changes
        self.overrides = {name: value for name, value in merged.items() if value is not None}
        return dict(self.overrides)

    async def list(self, _sessionmaker) -> list[db.LLMProvider]:
        return sorted(self.rows.values(), key=lambda row: (row.name, row.id))

    async def get(self, _sessionmaker, provider_id) -> db.LLMProvider | None:
        return self.rows.get(provider_id)

    async def create(self, _sessionmaker, **values) -> db.LLMProvider:
        now = datetime.now(UTC)
        row = db.LLMProvider(id=uuid4(), created_at=now, updated_at=now, **values)
        self.rows[row.id] = row
        return row

    async def update(self, _sessionmaker, provider_id, *, expected_updated_at=None, **values):
        row = self.rows.get(provider_id)
        if row is not None:
            if expected_updated_at not in (None, row.updated_at):
                raise db.ProviderConflictError("Provider changed during the request; retry")
            for key, value in values.items():
                setattr(row, key, value)
            row.updated_at = datetime.now(UTC)
        return row

    async def delete(self, _sessionmaker, provider_id) -> db.LLMProvider | None:
        db.providers._guard_workspace_provider_removal(self.overrides, provider_id)
        return self.rows.pop(provider_id, None)


def _public_address(host: str, port: int, **_kwargs):
    """Resolve test names to a public address without a network."""
    address = "127.0.0.1" if host == "localhost" else host
    address = address if address[0].isdigit() else "93.184.216.34"
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))]


@pytest.fixture
def providers(offline, monkeypatch):
    store = MemoryProviders()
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


async def test_registered_typesafe_workspace_decision_model(providers):
    client = providers.client
    model = "jev-preview"
    created = await client.post(
        "/api/providers",
        headers=providers.admin,
        json={
            "name": "Registered TypeSafe",
            "dialect": "typesafe",
            "api_key": "test-typesafe-key",
            "default_model": model,
        },
    )
    assert created.status_code == 201
    provider_id = created.json()["id"]
    qualified = f"provider/{provider_id}/{model}"
    invalid = await client.patch(
        "/api/settings",
        headers=providers.admin,
        json={"decision_model": f"provider/{provider_id}/other"},
    )
    assert invalid.status_code == 422
    saved = await client.patch(
        "/api/settings",
        headers=providers.admin,
        json={"decision_model": qualified},
    )
    assert saved.status_code == 200
    loaded = await client.get("/api/settings", headers=providers.admin)
    assert loaded.json()["effective"]["decision_model"] == qualified

    runtime = api.app.state.runtime
    effective = await http_models.effective_settings(runtime)
    async with http_models.open_decision_lm(runtime, effective) as lm:
        assert lm.model == "typesafe:jev-preview"
        assert lm.kwargs["api_key"] == "test-typesafe-key"

    route = f"/api/providers/{provider_id}"
    blocked = await client.delete(route, headers=providers.admin)
    assert blocked.status_code == 409
    assert "Decision Model" in blocked.json()["detail"]
    reassigned = await client.patch(
        "/api/settings",
        headers=providers.admin,
        json={"decision_model": None},
    )
    assert reassigned.status_code == 200
    deleted = await client.delete(route, headers=providers.admin)
    assert deleted.status_code == 204
    deleted_assignment = await client.patch(
        "/api/settings",
        headers=providers.admin,
        json={"llm_model": qualified},
    )
    assert deleted_assignment.status_code == 409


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
        llm.decrypt_secret(stored_row.api_key_ciphertext, providers.settings)
        == "sk-proj-supersecretkey9a4f"
    )

    qualified = f"provider/{provider_id}/gpt-4.1"
    async with http_models.open_chat_model(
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
        http_models.open_chat_model(api.app.state.runtime, defaults, None) as (
            primary,
            inherited_label,
        ),
        http_models.open_sub_lm(api.app.state.runtime, defaults) as sub,
    ):
        assert inherited_label == label
        assert primary.kwargs["api_base"] == sub.kwargs["api_base"] == expected_base

    # List returns encryption_configured & allow_private_endpoints
    listed = (await client.get("/api/providers", headers=admin)).json()
    dialects = {item["dialect"]: item for item in listed["dialects"]}
    assert dialects.keys() == llm.PROVIDER_DIALECTS.keys()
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
            llm.ProviderModel(id="gpt-4.1", label="GPT-4.1", efforts=("low", "max")),
            llm.ProviderModel(id="gpt-4.1-mini", label="GPT-4.1 Mini"),
        ]

    monkeypatch.setattr(llm, "list_models", fake_list)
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
    model = await http_models.primary_chat_model(runtime, providers.settings, qualified)
    assert model.efforts == ("low", "max")

    async def rotate_during_fetch(*args, **kwargs):
        await providers.store.update(None, UUID(provider_id), default_model="updated")
        return []

    with monkeypatch.context() as racing:
        racing.setattr(llm, "list_models", rotate_during_fetch)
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
        return response.status_code, key and llm.decrypt_secret(key, providers.settings)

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


async def test_primary_chat_model_uses_dspy_model_prefix_env_base_url(
    monkeypatch, settings
) -> None:
    for var in (
        "OPENAI_API_BASE",
        "OPENAI_BASE_URL",
        "OPENAI_CHAT_API_BASE",
        "OPENAI_CHAT_BASE_URL",
    ):
        monkeypatch.delenv(var, raising=False)

    base_settings = settings.model_copy(
        update={"llm_model": "openai_chat:gpt-6-luna", "llm_base_url": None}
    )
    direct = await http_models.primary_chat_model(None, base_settings, None)  # type: ignore[arg-type]
    assert direct.efforts == ("low", "medium", "high")

    monkeypatch.setenv("OPENAI_CHAT_API_BASE", "https://gateway.example/v1")
    gateway = await http_models.primary_chat_model(None, base_settings, None)  # type: ignore[arg-type]
    assert gateway.efforts == ()

    explicit = base_settings.model_copy(update={"llm_base_url": "https://api.openai.com/v1"})
    explicit_direct = await http_models.primary_chat_model(None, explicit, None)  # type: ignore[arg-type]
    assert explicit_direct.efforts == ("low", "medium", "high")
