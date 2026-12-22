"""Registered model providers and their keys."""

import json
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr
from support.jobs import swap_runtime_settings

from fleet_rlm import api, db, llm
from fleet_rlm.http import models as http_models
from fleet_rlm.http import optimizations as optimization_routes


async def test_registered_typesafe_workspace_decision_model(opt_app):
    client = opt_app.client
    model = "jev-preview"
    created = await client.post(
        "/api/optimizations/providers",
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
        "/api/settings", json={"decision_model": f"provider/{provider_id}/other"}
    )
    assert invalid.status_code == 422
    saved = await client.patch("/api/settings", json={"decision_model": qualified})
    assert saved.status_code == 200
    loaded = await client.get("/api/settings")
    assert loaded.json()["effective"]["decision_model"] == qualified

    runtime = api.app.state.runtime
    effective = await http_models.effective_settings(runtime)
    lm = await http_models.request_decision_lm(runtime, effective)
    assert lm.model == "typesafe:jev-preview"
    assert lm.kwargs["api_key"] == "test-typesafe-key"
    roles, decision_provider_id = await optimization_routes._resolve_role_credentials(
        runtime, effective, optimization_routes.OptimizationJobCreate(target="skills")
    )
    assert decision_provider_id == UUID(provider_id)
    assert roles["decision_lm"].model == model
    assert roles["decision_lm"].api_key == "test-typesafe-key"

    route = f"/api/optimizations/providers/{provider_id}"
    blocked = await client.delete(route)
    assert blocked.status_code == 409
    assert "Decision Model" in blocked.json()["detail"]
    reassigned = await client.patch("/api/settings", json={"decision_model": None})
    assert reassigned.status_code == 200
    deleted = await client.delete(route)
    assert deleted.status_code == 204
    deleted_assignment = await client.patch("/api/settings", json={"llm_model": qualified})
    assert deleted_assignment.status_code == 409


@pytest.mark.parametrize(
    ("path", "body", "secret"),
    [
        ("providers", {"api_key": "example-provider-credential"}, "example-provider-credential"),
        ("jobs", {"custom_database_url": "example-private-url"}, "example-private-url"),
    ],
)
async def test_invalid_requests_exclude_credentials(opt_app, path, body, secret):
    response = await opt_app.client.post(f"/api/optimizations/{path}", json=body)
    assert response.status_code == 422
    assert secret not in response.text
    assert response.json()["detail"]
    assert all(set(error) == {"loc", "type", "msg"} for error in response.json()["detail"])


async def test_provider_crud_encryption_ssrf_probe_models_and_delete_guard(
    opt_app, monkeypatch
) -> None:
    client = opt_app.client
    mem_store = opt_app.store

    shared_settings = opt_app.settings.model_copy(
        update={"provider_admin_token": SecretStr("separate-admin")}
    )
    swap_runtime_settings(shared_settings)
    denied = await client.post(
        "/api/optimizations/providers", json={"name": "Denied", "dialect": "openai"}
    )
    assert denied.status_code == 403
    swap_runtime_settings(opt_app.settings)

    # 1. Overview capabilities reflect encryption & storage flags
    ov = (await client.get("/api/optimizations/overview")).json()
    caps = ov["capabilities"]
    assert caps["neon_storage_enabled"] is True
    assert caps["credentials_encryption_enabled"] is True
    assert caps["allow_private_llm_endpoints"] is False
    assert caps["allow_local_interpreter"] is False

    with monkeypatch.context() as patch:
        runtime = api.app.state.runtime
        patch.setattr(
            runtime,
            "settings",
            opt_app.settings.model_copy(
                update={
                    "mlflow_tracking_uri": (
                        "https://fixture-user:fixture-pass@mlflow.test:5001/tracking"
                        "?token=fixture#ui"
                    )
                }
            ),
        )
        overview = await client.get("/api/optimizations/overview")
        overview.raise_for_status()
        assert overview.json()["capabilities"]["mlflow_tracking_uri"] == (
            "https://mlflow.test:5001/tracking"
        )

    with monkeypatch.context() as patch:
        runtime = api.app.state.runtime
        patch.setattr(
            runtime,
            "settings",
            opt_app.settings.model_copy(
                update={
                    "mlflow_tracking_uri": (
                        "postgresql://tracking:secret@db.example/tracking?sslmode=require#frag"
                    )
                }
            ),
        )
        overview = await client.get("/api/optimizations/overview")
        overview.raise_for_status()
        assert overview.json()["capabilities"]["mlflow_tracking_uri"] == (
            "postgresql://db.example/tracking"
        )
        assert "secret" not in overview.text

    # 2. SSRF URL blocked on create (metadata + private IP when allow_private=False)
    ssrf_resp = await client.post(
        "/api/optimizations/providers",
        json={
            "name": "Bad IMDS",
            "dialect": "openai_compatible",
            "base_url": "http://169.254.169.254/latest",
        },
    )
    assert ssrf_resp.status_code == 422

    private_resp = await client.post(
        "/api/optimizations/providers",
        json={
            "name": "Local Ollama Blocked",
            "dialect": "ollama",
            "base_url": "http://127.0.0.1:11434/v1",
        },
    )
    assert private_resp.status_code == 422

    # 3. Without FLEET_CREDENTIALS_ENCRYPTION_KEY: API-keyed fails with 400; keyless succeeds!
    no_enc_settings = opt_app.settings.model_copy(
        update={"credentials_encryption_key": None, "allow_private_llm_endpoints": True}
    )
    swap_runtime_settings(no_enc_settings)

    keyed_no_enc = await client.post(
        "/api/optimizations/providers",
        json={
            "name": "OpenAI No Key",
            "dialect": "openai",
            "api_key": "sk-proj-secretvalue9a4f",
        },
    )
    assert keyed_no_enc.status_code == 400
    assert "FLEET_CREDENTIALS_ENCRYPTION_KEY" in keyed_no_enc.json()["detail"]

    keyless_local = await client.post(
        "/api/optimizations/providers",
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
    swap_runtime_settings(opt_app.settings)

    # 4. Create API-keyed provider -> encrypted at rest, masked hint returned, never plaintext!
    created_resp = await client.post(
        "/api/optimizations/providers",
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
    assert created["api_key_hint"] == "sk-proj-...9a4f"
    assert created["api_mode"] == "chat"
    assert "supersecretkey" not in json.dumps(created)
    stored_row = mem_store.providers[UUID(provider_id)]
    assert stored_row.api_key_ciphertext is not None
    assert "supersecretkey" not in stored_row.api_key_ciphertext
    assert (
        llm.decrypt_secret(stored_row.api_key_ciphertext, opt_app.settings)
        == "sk-proj-supersecretkey9a4f"
    )

    qualified = f"provider/{provider_id}/gpt-4.1"
    lm, label = await http_models.chat_model(api.app.state.runtime, opt_app.settings, qualified)
    assert label == "Primary Gateway · gpt-4.1"
    assert lm.kwargs["api_base"] == "https://gateway.example.com/v1"
    assert lm.kwargs["api_key"] == "sk-proj-supersecretkey9a4f"
    defaults = opt_app.settings.model_copy(
        update={"llm_model": qualified, "sub_llm_model": qualified}
    )
    primary, inherited_label = await http_models.chat_model(api.app.state.runtime, defaults, None)
    sub = await http_models.workspace_sub_lm(api.app.state.runtime, defaults)
    assert inherited_label == label
    assert primary.kwargs["api_base"] == sub.kwargs["api_base"] == lm.kwargs["api_base"]

    # List returns encryption_configured & allow_private_endpoints
    listed = (await client.get("/api/optimizations/providers")).json()
    dialects = {item["dialect"]: item for item in listed["dialects"]}
    assert dialects.keys() == llm.PROVIDER_DIALECTS.keys()
    assert all(
        dialects[name]["default_api_mode"] == "auto" for name in ("openrouter", "groq", "deepseek")
    )
    assert not dialects["ollama"]["requires_api_key"]
    assert listed["encryption_configured"] is True
    assert listed["allow_private_endpoints"] is False
    assert len(listed["providers"]) == 2

    # 5. Probe with stored provider_id uses decrypted key when api_key is omitted
    observed_probe: dict[str, object] = {}
    probe_url = "/api/optimizations/providers/probe"

    async def fake_list(dialect, base_url, api_key):
        observed_probe.update({"dialect": dialect, "base_url": base_url, "api_key": api_key})
        return [
            llm.ProviderModel(id="gpt-4.1", label="GPT-4.1", efforts=("low", "max")),
            llm.ProviderModel(id="gpt-4.1-mini", label="GPT-4.1 Mini"),
        ]

    monkeypatch.setattr(llm, "list_models", fake_list)
    # Ollama's default address is private, so it needs the same permission as a typed one.
    local = (await client.post(probe_url, json={"dialect": "ollama"})).json()
    assert local["ok"] is False and "Private" in local["error"]
    assert not observed_probe
    changed_endpoint = {"base_url": "https://new.example.com/v1"}
    assert (
        await client.patch(f"/api/optimizations/providers/{provider_id}", json=changed_endpoint)
    ).status_code == 422
    assert (
        await client.post(
            "/api/optimizations/providers/probe",
            json={"provider_id": provider_id, **changed_endpoint},
        )
    ).status_code == 422
    assert not observed_probe
    probe_resp = await client.post(
        "/api/optimizations/providers/probe",
        json={"provider_id": provider_id},
    )
    assert probe_resp.status_code == 200
    assert probe_resp.json()["ok"] is True
    assert probe_resp.json()["count"] == 2
    assert observed_probe["api_key"] == "sk-proj-supersecretkey9a4f"

    # 6. Refresh /models caches models & updates last_tested_at
    refresh_resp = await client.post(f"/api/optimizations/providers/{provider_id}/models")
    assert refresh_resp.status_code == 200
    refreshed = refresh_resp.json()
    assert refreshed["count"] == 2
    assert len(refreshed["provider"]["cached_models"]) == 2
    assert refreshed["provider"]["last_tested_at"] is not None
    model = await http_models.primary_chat_model(api.app.state.runtime, opt_app.settings, qualified)
    assert model.efforts == ("low", "max")

    async def rotate_during_fetch(*args, **kwargs):
        await mem_store.update_provider(None, UUID(provider_id), default_model="updated")
        return []

    with monkeypatch.context() as racing:
        racing.setattr(llm, "list_models", rotate_during_fetch)
        stale = await client.post(f"/api/optimizations/providers/{provider_id}/models")
        assert stale.status_code == 409

    # 7. PATCH updates default_model & clear_api_key
    patch_resp = await client.patch(
        f"/api/optimizations/providers/{provider_id}",
        json={"default_model": "gpt-4.1-mini", "api_mode": "responses"},
    )
    assert patch_resp.status_code == 200
    assert patch_resp.json()["default_model"] == "gpt-4.1-mini"
    assert patch_resp.json()["api_mode"] == "responses"
    assert patch_resp.json()["has_api_key"] is True
    rotated = await client.patch(
        f"/api/optimizations/providers/{provider_id}", json={"clear_api_key": True}
    )
    assert rotated.json()["cached_models"] == []
    assert rotated.json()["last_tested_at"] is None

    # 8. Delete guard: 409 when referenced by active job or active promotion
    active_job_id = uuid4()
    mem_store.jobs[active_job_id] = db.OptimizationJob(
        id=active_job_id,
        target="rlm",
        status="running",
        stage="gepa",
        dataset_source="builtin",
        dataset_name="rlm.jsonl",
        config_json={"models": {"root_lm": {"provider_id": provider_id, "model": "gpt-4.1"}}},
        created_at=datetime.now(UTC),
    )
    blocked_job_del = await client.delete(f"/api/optimizations/providers/{provider_id}")
    assert blocked_job_del.status_code == 409
    mem_store.jobs[active_job_id].status = "completed"

    mem_store.promotions.append(
        db.OptimizationPromotion(
            id=uuid4(),
            target="skills",
            job_id=active_job_id,
            artifact_object_key="k",
            artifact_sha256="a" * 64,
            artifact_size_bytes=10,
            decision_provider_id=UUID(provider_id),
            active=True,
            promoted_at=datetime.now(UTC),
        )
    )
    blocked_promo_del = await client.delete(f"/api/optimizations/providers/{provider_id}")
    assert blocked_promo_del.status_code == 409

    mem_store.promotions.clear()
    deleted_resp = await client.delete(f"/api/optimizations/providers/{provider_id}")
    assert deleted_resp.status_code == 204


async def test_provider_edits_keep_replace_or_clear_the_saved_key(opt_app) -> None:
    created = await opt_app.client.post(
        "/api/optimizations/providers",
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
    url = f"/api/optimizations/providers/{created.json()['id']}"
    row = opt_app.store.providers[UUID(created.json()["id"])]

    async def edit(**changes):
        response = await opt_app.client.patch(url, json=changes)
        key = row.api_key_ciphertext
        return response.status_code, key and llm.decrypt_secret(key, opt_app.settings)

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
