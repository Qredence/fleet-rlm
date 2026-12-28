"""Workspace settings and the models they select."""

import json
from unittest.mock import AsyncMock
from uuid import uuid4

import dspy
import pytest
from dspy.utils.dummies import DummyLM
from support.api import PAYLOAD

from fleet_rlm import agent, api, db, llm
from fleet_rlm import tools as tool_api
from fleet_rlm.config import Settings


async def test_models_come_only_from_added_providers(offline, model_server, monkeypatch):
    offline.settings.llm_base_url = model_server.url
    offline.store.workspace_overrides = {"llm_model": "openai/default"}
    url = "/api/settings/models"
    assert (await offline.client.get(url, headers={"Authorization": ""})).status_code == 401
    response = await offline.client.get(url)
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "private, no-store"
    assert response.json() == {"workspace_default": "openai/default", "models": []}

    gateway, claude = (
        db.LLMProvider(id=uuid4(), name=name, dialect=dialect, **models)
        for name, dialect, models in (
            (
                "CommandCode",
                "openai_compatible",
                {
                    "cached_models_json": [{"id": "gpt-6.2-sol"}, {"id": "deepseek/v4.1"}],
                    "default_model": "gpt-6.2-sol",
                },
            ),
            ("Anthropic", "anthropic", {"default_model": "claude-opus-5-6"}),
        )
    )
    monkeypatch.setattr(db, "list_llm_providers", AsyncMock(return_value=[gateway, claude]))
    assert (await offline.client.get(url)).json()["models"] == [
        {
            "id": f"provider/{gateway.id}/gpt-6.2-sol",
            "label": "GPT-6.2 Sol",
            "provider": "CommandCode",
            "dialect": "openai_compatible",
            "role": "chat",
        },
        {
            "id": f"provider/{gateway.id}/deepseek/v4.1",
            "label": "deepseek/v4.1",
            "provider": "CommandCode",
            "dialect": "openai_compatible",
            "role": "chat",
        },
        {
            "id": f"provider/{claude.id}/claude-opus-5-6",
            "label": "claude-opus-5-6",
            "provider": "Anthropic",
            "dialect": "anthropic",
            "role": "chat",
        },
    ]
    # The environment's gateway is not asked for its models.
    assert not model_server.requests


@pytest.mark.parametrize("model_id", ["openai/gpt-6-luna", "gpt-6-luna"])
async def test_chat_model_reports_and_persists_model_bound_effort(offline, model_id, monkeypatch):
    monkeypatch.setattr(
        llm,
        "settings_lm",
        lambda settings, model, **_kwargs: dspy.LM(model, api_base=settings.llm_base_url),
    )
    offline.settings.llm_model = model_id
    original = {"model": model_id, "effort": "high"}
    url = f"{offline.base}/chat-model"
    model = (await offline.client.get(url)).json()
    assert model["id"] == original["model"]
    assert "Luna" in model["label"]
    assert model["efforts"] == ["low", "medium", "high"]
    assert model["effort"] is None
    assert (
        await offline.client.patch(offline.base, json={"reasoning_override": original})
    ).status_code == 200
    assert (await offline.client.get(url)).json()["effort"] == "high"
    assert (
        await offline.client.patch(
            offline.base, json={"reasoning_override": {**original, "effort": "minimal"}}
        )
    ).status_code == 422
    offline.settings.llm_model = "openai/gpt-4.1"
    model = (await offline.client.get(url)).json()
    assert model["label"] == "GPT-4.1" and model["efforts"] == [] and model["effort"] is None
    assert (
        await offline.client.patch(offline.base, json={"reasoning_override": original})
    ).status_code == 409
    changed = await offline.client.patch(offline.base, json={"model_override": "openai/gpt-6-luna"})
    assert changed.json()["reasoning_override"] is None
    explicit = {"model": "openai/gpt-6-luna", "effort": "high"}
    assert (
        await offline.client.patch(offline.base, json={"reasoning_override": explicit})
    ).status_code == 200
    cleared = await offline.client.patch(offline.base, json={"reasoning_override": None})
    assert cleared.json()["reasoning_override"] is None
    assert (await offline.client.get(url)).json()["effort"] is None
    offline.settings.llm_base_url = "https://gateway.example/v1"
    assert (await offline.client.get(url)).json()["efforts"] == []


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
        "unclaimed_workspace_projects": 0,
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

    patched = await offline.client.patch(
        "/api/settings",
        json={
            "llm_model": "openai/gpt-4.1",
            "rlm_max_iters": 12,
            "rlm_max_depth": 7,
            "history_max_turns": 0,
            "daytona_exec_timeout_seconds": 45,
        },
    )
    assert patched.status_code == 200
    body = patched.json()
    assert body["overrides"] == {
        "llm_model": "openai/gpt-4.1",
        "rlm_max_iters": 12,
        "rlm_max_depth": 7,
        "history_max_turns": 0,
        "daytona_exec_timeout_seconds": 45,
    }
    assert body["effective"]["llm_model"] == "openai/gpt-4.1"
    assert body["effective"]["rlm_max_iters"] == 12
    assert body["effective"]["rlm_max_depth"] == 7
    assert body["effective"]["history_max_turns"] == 0
    assert body["effective"]["daytona_exec_timeout_seconds"] == 45
    assert body["defaults"]["llm_model"] == "openai/gpt-4o-mini"
    assert body["defaults"]["rlm_max_iters"] == 20
    assert body["defaults"]["rlm_max_depth"] == 4

    cleared = await offline.client.patch(
        "/api/settings",
        json={"rlm_max_iters": None},
    )
    assert cleared.status_code == 200
    cleared_body = cleared.json()
    assert cleared_body["overrides"] == {
        "llm_model": "openai/gpt-4.1",
        "rlm_max_depth": 7,
        "history_max_turns": 0,
        "daytona_exec_timeout_seconds": 45,
    }
    assert cleared_body["effective"]["rlm_max_iters"] == 20

    reset = await offline.client.delete("/api/settings")
    assert reset.status_code == 200
    reset_body = reset.json()
    assert reset_body["overrides"] == {}
    assert reset_body["effective"] == reset_body["defaults"]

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


@pytest.mark.parametrize("session_model", [None, "openai/provider/catalog-model"])
async def test_run_turn_and_files_apply_neon_settings_overrides(
    offline, monkeypatch, session_model
):
    runtime = api.app.state.runtime
    startup_lm = runtime.lm
    startup_sub_lm = runtime.sub_lm
    startup_decision_lm = runtime.decision_lm

    created_models: list[tuple[str, str | None]] = []
    created_decision_models: list[str] = []

    def fake_model(settings, name, **_kwargs):
        created_models.append((name, settings.llm_base_url))
        return DummyLM([{"plan": "Override", "code": "SUBMIT('Done', [])"}])

    def fake_decision_lm(name):
        created_decision_models.append(name)
        return DummyLM([])

    monkeypatch.setattr(llm, "settings_lm", fake_model)
    monkeypatch.setattr(dspy, "LM", fake_decision_lm)

    patch_resp = await offline.client.patch(
        "/api/settings",
        json={
            "llm_model": "openai/gpt-4.1",
            "sub_llm_model": "openai/gpt-4.1-mini",
            "decision_model": "typesafe:jev-2026-01",
            "rlm_max_iters": 7,
            "daytona_exec_timeout_seconds": 33,
        },
    )
    assert patch_resp.status_code == 200
    if session_model:
        saved = await offline.client.patch(offline.base, json={"model_override": session_model})
        assert saved.status_code == 200

    observed: dict[str, object] = {}

    async def capture_turn(workspace):
        settings = workspace.settings
        model_override = workspace.root_lm
        sub_lm = workspace.sub_lm
        optimized_state = workspace.optimized_state
        run_id = workspace.run_id
        emit = workspace.emit
        observed["settings"] = settings
        observed["model_override"] = model_override
        observed["sub_lm"] = sub_lm
        observed["optimized_state"] = optimized_state
        await emit(run_id, tool_api.RunStartedEvent("workspace"))
        await emit(run_id, tool_api.RunResultEvent("Overridden"))
        return dspy.Prediction(answer="Overridden", history=dspy.History(messages=[]))

    monkeypatch.setattr(agent, "run_workspace_task", capture_turn)

    response = await offline.client.post(f"{offline.base}/chat", json=PAYLOAD)
    assert response.status_code == 200
    assert "Overridden" in response.text

    effective = observed["settings"]
    assert isinstance(effective, Settings)
    assert effective.llm_model == "openai/gpt-4.1"
    assert effective.sub_llm_model == "openai/gpt-4.1-mini"
    assert effective.decision_model == "typesafe:jev-2026-01"
    assert effective.llm_base_url is None
    assert effective.rlm_max_iters == 7
    assert effective.daytona_exec_timeout_seconds == 33
    assert isinstance(observed["model_override"], DummyLM)
    assert observed["model_override"] is not startup_lm
    assert created_models == [
        (session_model or "openai/gpt-4.1", None),
        ("openai/gpt-4.1-mini", None),
        ("openai/gpt-4.1-mini", None),
    ]
    assert isinstance(offline.memory.await_args.kwargs["sub_lm"], DummyLM)
    assert offline.memory.await_args.kwargs["sub_lm"] is not startup_sub_lm
    assert offline.memory.await_args.kwargs["sub_lm"] is not observed["sub_lm"]
    assert observed["sub_lm"] is not startup_sub_lm
    assert observed["optimized_state"] is None
    assert created_decision_models == ["typesafe:jev-2026-01"]
    assert offline.memory.await_args.args[0].decision_model == "typesafe:jev-2026-01"
    assert offline.memory.await_args.kwargs["decision_lm"] is not startup_decision_lm
    # Startup runtime remains immutable across requests.
    assert runtime.settings.rlm_max_iters == 20
    assert runtime.lm is startup_lm
    assert runtime.sub_lm is startup_sub_lm
    assert runtime.decision_lm is startup_decision_lm

    file_path = "artifacts/report.txt"
    download = await offline.client.get(f"{offline.base}/files/{file_path}")
    assert download.status_code == 200
    assert download.content == b"report"
    assert offline.pull.await_args.kwargs["timeout"] == 33
