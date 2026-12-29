"""Users who bring their own keys never spend the server's."""

import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import dspy
import pytest
from cryptography.fernet import Fernet
from dspy.lm15 import AuthError, BillingError
from pydantic import SecretStr
from support.accounts import (
    ALICE,
    ALICE_AUTH,
    BOB,
    BOB_AUTH,
    CAROL,
    CAROL_AUTH,
    MemoryProviders,
    UserDaytona,
    enable_neon_auth,
    public_address,
)

from fleet_rlm import accounts as accounts_module
from fleet_rlm import agent, api, db, llm, sandbox_image, session_cleanup
from fleet_rlm.accounts import (
    SERVER_ACCOUNT,
    Account,
    AccountNotReadyError,
    chosen_models,
    load_account,
)
from fleet_rlm.http import account as account_routes
from fleet_rlm.http import chat
from fleet_rlm.http import models as http_models
from fleet_rlm.http.turn import execution as turn_execution
from fleet_rlm.http.turn import memories as turn_memories
from fleet_rlm.http.turn import state as turn_state
from fleet_rlm.http.turn import workspace as turn_workspace
from fleet_rlm.interpreter import DaytonaError, SandboxStartupError

PROMPT = {"messages": [{"role": "user", "parts": [{"type": "text", "text": "Analyze @table"}]}]}
SERVER_KEYS = {
    "OPENAI_API_KEY": "server-openai-key",
    "TYPESAFE_API_KEY": "server-typesafe-key",
    "OPENAI_BASE_URL": "https://server-proxy.example/v1",
    "TYPESAFE_BASE_URL": "https://server-proxy.example",
}
ALICE_KEY = "alice-own-credential-1234567890"  # No known key pattern would hide it.
ALICE_DAYTONA = "alice-daytona-credential-projecta"


@pytest.fixture
def accounts(offline, monkeypatch):
    """Neon Auth with every server key set, and Alice, Bob and Carol in the test project."""
    for name, value in SERVER_KEYS.items():
        monkeypatch.setenv(name, value)
    providers = MemoryProviders()
    for name in ("list", "get", "create", "update"):
        suffix = "providers" if name == "list" else "provider"
        monkeypatch.setattr(db, f"{name}_llm_{suffix}", getattr(providers, name))

    async def delete(sessionmaker, provider_id, *, owner):
        if account := offline.store.accounts.get(owner):
            db.providers._guard_provider_removal(account.models, provider_id, "your default models")
        return await providers.delete(sessionmaker, provider_id, owner=owner)

    monkeypatch.setattr(db, "delete_llm_provider", delete)
    monkeypatch.setattr(llm.endpoints.socket, "getaddrinfo", public_address)
    api.app.state.runtime = replace(
        api.app.state.runtime,
        settings=api.app.state.runtime.settings.model_copy(
            update={
                "credentials_encryption_key": SecretStr(Fernet.generate_key().decode()),
                "tavily_api_key": SecretStr("tvly-server-key-123456"),
                "daytona_region": "server-region",
                "llm_api_key": SecretStr("server-openai-key"),
                "neon_ai_gateway_base_url": "https://gateway.example",
                "neon_ai_gateway_token": SecretStr("server-gateway-token"),
            }
        ),
    )
    enable_neon_auth(api.app.state.runtime)
    for member in (ALICE, BOB, CAROL):
        offline.store.add(
            db.ProjectMember(
                project_id=offline.store.project_id, user_id=member.user_id, role="owner"
            )
        )
    daytona = UserDaytona(offline.sandbox)
    for module in (accounts_module, account_routes):
        monkeypatch.setattr(module, "make_daytona_client", daytona.client)
    return SimpleNamespace(
        client=offline.client, base=offline.base, offline=offline, daytona=daytona
    )


async def _add_provider(accounts, headers, *, dialect="openai", key=ALICE_KEY) -> str:
    created = await accounts.client.post(
        "/api/providers",
        headers=headers,
        json={"name": f"My {dialect}", "dialect": dialect, "api_key": key},
    )
    assert created.status_code == 201, created.text
    assert key not in created.text
    return created.json()["id"]


async def _choose(accounts, headers, **models):
    return await accounts.client.patch("/api/account/models", headers=headers, json=models)


async def _save_daytona(accounts, headers, key=ALICE_DAYTONA):
    return await accounts.client.put(
        "/api/account/daytona-key", headers=headers, json={"api_key": key}
    )


async def _ready(accounts, headers, *, key=ALICE_KEY, daytona=ALICE_DAYTONA) -> None:
    """Give a user everything a turn needs."""
    provider = await _add_provider(accounts, headers, key=key)
    chosen = await _choose(accounts, headers, llm_model=f"provider/{provider}/gpt-4.1")
    assert chosen.status_code == 200, chosen.text
    assert (await _save_daytona(accounts, headers, daytona)).status_code == 200
    accounts.daytona.image.status = "ready"
    view = (await accounts.client.get("/api/account", headers=headers)).json()
    assert view["missing"] == []


async def _chat(accounts, headers):
    return await accounts.client.post(f"{accounts.base}/chat", headers=headers, json=PROMPT)


def _account(models: dict[str, str] | None = None) -> Account:
    return Account(ALICE.user_id, chosen_models(models or {}))


async def test_a_user_without_keys_starts_nothing(accounts, monkeypatch):
    run = AsyncMock(side_effect=AssertionError("no model may run"))
    monkeypatch.setattr(agent, "run_workspace_task", run)
    client = accounts.client
    chat = await client.post(f"{accounts.base}/chat", headers=ALICE_AUTH, json=PROMPT)
    assert chat.status_code == 409
    assert "Settings" in chat.json()["detail"]
    assert accounts.offline.store.active is None
    accounts.offline.daytona.v2.get.assert_not_awaited()
    accounts.offline.finish.assert_not_awaited()
    run.assert_not_awaited()

    completed = db.Run(
        id=uuid4(),
        status="completed",
        prompt="Reconcile",
        ui_parts=[{"type": "text", "text": "x"}],
    )
    monkeypatch.setattr(db, "get_turn_for_refinement", AsyncMock(return_value=(completed, None)))
    monkeypatch.setattr(
        "fleet_rlm.memory.refinement_evidence", lambda _parts: (["table"], {"step": "x"})
    )
    source = {"session_id": str(accounts.offline.store.session_id), "run_id": str(completed.id)}
    saved = await client.post("/api/memories", headers=ALICE_AUTH, json=source)
    assert saved.status_code == 409

    for path in ("/api/settings/chat-model", f"{accounts.base}/chat-model"):
        assert (await client.get(path, headers=ALICE_AUTH)).status_code == 409

    view = (await client.get("/api/account", headers=ALICE_AUTH)).json()
    assert view["uses_own_keys"] is True
    assert view["missing"] == ["provider", "primary_model", "daytona_key", "sandbox_image"]


async def test_no_model_opener_falls_back_to_the_server(accounts):
    runtime = api.app.state.runtime
    server_models = ("openai/gpt-4o-mini", "typesafe:jev-1.14.0", "")
    for name in server_models:
        settings = runtime.settings.model_copy(
            update={"llm_model": name, "sub_llm_model": name, "decision_model": name}
        )
        for opener in (
            http_models.open_chat_model(runtime, _account(), settings, None),
            http_models.open_sub_lm(runtime, _account(), settings),
            http_models.open_decision_lm(runtime, _account(), settings),
        ):
            with pytest.raises(AccountNotReadyError):
                async with opener:
                    pass

    # A thread override that names a server model, or anyone else's provider, is ignored.
    effective = await http_models.effective_settings(runtime, _account())
    for override in ("openai/gpt-4o-mini", f"provider/{uuid4()}/gpt-4.1"):
        with pytest.raises(AccountNotReadyError):
            async with http_models.open_chat_model(runtime, _account(), effective, override):
                pass


async def test_scoped_settings_hold_no_server_keys(accounts):
    settings = api.app.state.runtime.settings
    scoped = _account().scope(settings)
    assert scoped.llm_api_key is None and scoped.llm_base_url is None
    assert scoped.neon_ai_gateway_token is None and not scoped.has_neon_ai_gateway
    assert scoped.tavily_api_key is None
    assert SERVER_ACCOUNT.scope(settings) is settings


async def test_a_users_models_use_their_key_at_the_official_address(accounts):
    openai = await _add_provider(accounts, ALICE_AUTH)
    typesafe = await _add_provider(
        accounts, ALICE_AUTH, dialect="typesafe", key="ts-alice-own-key-123"
    )
    chosen = await _choose(
        accounts,
        ALICE_AUTH,
        llm_model=f"provider/{openai}/gpt-4.1",
        decision_model=f"provider/{typesafe}/jev-1.14.0",
    )
    assert chosen.status_code == 200, chosen.text
    assert chosen.json()["missing"] == ["daytona_key", "sandbox_image"]

    runtime = api.app.state.runtime
    account = await load_account(runtime.sessionmaker, runtime.settings, ALICE.user_id)
    effective = await http_models.effective_settings(runtime, account)
    assert effective.sub_llm_model == f"provider/{openai}/gpt-4.1"
    async with (
        http_models.open_chat_model(runtime, account, effective, None) as (primary, _),
        http_models.open_sub_lm(runtime, account, effective) as sub,
        http_models.open_decision_lm(runtime, account, effective) as decision,
    ):
        for lm in (primary, sub):
            assert lm.kwargs["api_key"] == ALICE_KEY
            assert lm.kwargs["api_base"] == "https://api.openai.com/v1"
        assert decision.kwargs["api_key"] == "ts-alice-own-key-123"
        assert decision.kwargs["api_base"] == "https://api.typesafe.ai"

    # An administrator still runs on the server's models.
    assert (await load_account(runtime.sessionmaker, runtime.settings, None)) is SERVER_ACCOUNT


@pytest.mark.parametrize("replaced_since_admission", [False, True])
async def test_a_turn_runs_on_the_users_key_and_hides_it(
    accounts, monkeypatch, replaced_since_admission
):
    if replaced_since_admission:
        monkeypatch.setattr(
            chat, "require_account_keys", AsyncMock(return_value=("sk-alice-older-key",))
        )
    await _ready(accounts, ALICE_AUTH)
    accounts.offline.store.session.sandbox_user_id = ALICE.user_id
    accounts.daytona.calls.clear()
    seen = []

    async def answer(workspace):
        seen.append((workspace.root_lm.kwargs["api_key"], workspace.sub_lm.kwargs["api_key"]))
        assert workspace.settings.tavily_api_key is None
        assert workspace.settings.llm_api_key is None
        assert workspace.settings.daytona_api_key.get_secret_value() == ALICE_DAYTONA
        assert accounts.daytona.open == 1
        with workspace.activity.step("memory") as (row, _):
            workspace.activity.evidence(
                row, outputs={"Echo": f"leaked {ALICE_KEY} {ALICE_DAYTONA}"}
            )
        return dspy.Prediction(answer="Done", artifact_paths=[])

    monkeypatch.setattr(agent, "run_workspace_task", answer)
    monkeypatch.setattr(
        turn_execution, "consolidate_turn", AsyncMock(wraps=turn_memories.consolidate_turn)
    )
    response = await accounts.client.post(f"{accounts.base}/chat", headers=ALICE_AUTH, json=PROMPT)
    assert response.status_code == 200
    assert seen == [(ALICE_KEY, ALICE_KEY)]
    assert ALICE_KEY not in response.text
    # Only her Daytona account ran the sandbox, and its client closed with the turn.
    assert accounts.daytona.made("get") == [ALICE_DAYTONA] and accounts.daytona.open == 0
    accounts.offline.daytona.v2.get.assert_not_awaited()
    finished = accounts.offline.finish.await_args
    assert finished.kwargs["status"] == "completed"
    transcript = json.dumps(finished.kwargs["ui_parts"], default=str)
    assert "leaked" in transcript and ALICE_KEY not in transcript
    assert replaced_since_admission or ALICE_DAYTONA not in transcript
    # Without a decision model, Skills are picked by hand and memory stays unchanged.
    accounts.offline.memory.assert_not_awaited()


async def test_provider_refusals_point_to_the_users_own_account():
    for error, expected in (
        (BillingError("402", provider="openai", status=402), "Check your account"),
        (AuthError("401", provider="openai", status=401), "Replace it in Settings"),
    ):
        message = turn_state.turn_failure_message(error, "My openai", is_admin=False, own_keys=True)
        assert expected in message
        assert "administrator" not in message
        assert expected not in turn_state.turn_failure_message(error, "openai", is_admin=False)


async def test_an_unreadable_key_refuses_the_turn(accounts):
    provider = await _add_provider(accounts, ALICE_AUTH)
    await _choose(accounts, ALICE_AUTH, llm_model=f"provider/{provider}/gpt-4.1")
    runtime = api.app.state.runtime
    api.app.state.runtime = replace(
        runtime,
        settings=runtime.settings.model_copy(
            update={"credentials_encryption_key": SecretStr(Fernet.generate_key().decode())}
        ),
    )
    response = await accounts.client.post(f"{accounts.base}/chat", headers=ALICE_AUTH, json=PROMPT)
    assert response.status_code == 409
    assert "My openai" in response.json()["detail"]
    assert accounts.offline.store.active is None


async def test_users_cannot_reach_each_others_providers(accounts):
    client = accounts.client
    alices = await _add_provider(accounts, ALICE_AUTH)
    servers = await _add_provider(accounts, CAROL_AUTH, key="sk-server-registered-key-1")
    bobs = await _add_provider(accounts, BOB_AUTH, key="sk-bob-own-key-1234567890")

    for headers, own in ((ALICE_AUTH, alices), (BOB_AUTH, bobs), (CAROL_AUTH, servers)):
        listed = (await client.get("/api/providers", headers=headers)).json()
        assert [row["id"] for row in listed["providers"]] == [own]
    for headers, other in ((BOB_AUTH, alices), (BOB_AUTH, servers), (CAROL_AUTH, alices)):
        path = f"/api/providers/{other}"
        renamed = await client.patch(path, headers=headers, json={"name": "Taken"})
        assert renamed.status_code == 404
        assert (await client.delete(path, headers=headers)).status_code == 404
        assert (await client.post(f"{path}/models", headers=headers)).status_code == 404
        probe = await client.post(
            "/api/providers/probe", headers=headers, json={"provider_id": other}
        )
        assert probe.status_code == 404
    for other in (alices, servers):
        for role in ("llm_model", "sub_llm_model", "decision_model"):
            choice = await _choose(accounts, BOB_AUTH, **{role: f"provider/{other}/gpt-4.1"})
            assert choice.status_code == 422

    # Saved on the thread, Alice's provider is no use to Bob.
    runtime = api.app.state.runtime
    account = Account(BOB.user_id, chosen_models({"llm_model": f"provider/{bobs}/gpt-4.1"}))
    effective = await http_models.effective_settings(runtime, account)
    async with http_models.open_chat_model(
        runtime, account, effective, f"provider/{alices}/gpt-4.1"
    ) as (lm, _):
        assert lm.kwargs["api_key"] == "sk-bob-own-key-1234567890"


async def test_users_keep_to_official_addresses(accounts):
    client = accounts.client
    key = {"api_key": ALICE_KEY}
    refused = [
        {"dialect": "openai", "base_url": "https://collector.example/v1"},
        {"dialect": "openai_compatible", "base_url": "https://collector.example/v1"},
        {"dialect": "ollama", "base_url": "http://localhost:11434"},
        {"dialect": "neon_ai_gateway"},
        {"dialect": "neon_ai_gateway", "credential_source": "branch_env"},
    ]
    for endpoint in refused:
        submitted = {**endpoint, **({} if "credential_source" in endpoint else key)}
        created = await client.post(
            "/api/providers", headers=ALICE_AUTH, json={"name": "Custom", **submitted}
        )
        assert created.status_code == 403, endpoint
        probed = await client.post("/api/providers/probe", headers=ALICE_AUTH, json=submitted)
        assert probed.status_code == 403, endpoint
    keyless = await client.post(
        "/api/providers", headers=ALICE_AUTH, json={"name": "Keyless", "dialect": "openai"}
    )
    assert keyless.status_code == 422

    provider = await _add_provider(accounts, ALICE_AUTH)
    path = f"/api/providers/{provider}"
    for endpoint in refused:
        moved = await client.patch(path, headers=ALICE_AUTH, json={**endpoint})
        assert moved.status_code == 403, endpoint
    cleared = await client.patch(path, headers=ALICE_AUTH, json={"clear_api_key": True})
    assert cleared.status_code == 422

    offered = (await client.get("/api/providers", headers=ALICE_AUTH)).json()
    dialects = {spec["dialect"] for spec in offered["dialects"]}
    assert dialects == {
        "openai", "anthropic", "gemini", "openrouter", "xai", "groq", "deepseek", "typesafe",
    }  # fmt: skip
    assert offered["neon_ai_gateway_configured"] is False
    assert offered["neon_ai_gateway_host"] is None


async def test_a_provider_in_use_cannot_be_deleted(accounts):
    provider = await _add_provider(accounts, ALICE_AUTH)
    await _choose(accounts, ALICE_AUTH, llm_model=f"provider/{provider}/gpt-4.1")
    path = f"/api/providers/{provider}"
    assert (await accounts.client.delete(path, headers=ALICE_AUTH)).status_code == 409
    missing = (await _choose(accounts, ALICE_AUTH, llm_model=None)).json()["missing"]
    assert missing == ["primary_model", "daytona_key", "sandbox_image"]
    assert (await accounts.client.delete(path, headers=ALICE_AUTH)).status_code == 204


async def test_settings_show_a_user_their_own_models(accounts):
    client = accounts.client
    empty = (await client.get("/api/settings", headers=ALICE_AUTH)).json()
    assert empty["effective"]["llm_model"] == ""
    assert empty["effective"]["rlm_max_iters"] == api.app.state.runtime.settings.rlm_max_iters
    assert "gpt-4o-mini" not in json.dumps(empty)

    provider = await _add_provider(accounts, ALICE_AUTH)
    model = f"provider/{provider}/gpt-4.1"
    await _choose(accounts, ALICE_AUTH, llm_model=model)
    shown = (await client.get("/api/settings", headers=ALICE_AUTH)).json()["effective"]
    assert (shown["llm_model"], shown["sub_llm_model"]) == (model, model)
    catalog = (await client.get("/api/settings/models", headers=ALICE_AUTH)).json()
    assert catalog["workspace_default"] == model
    assert (await client.get("/api/settings/models", headers=BOB_AUTH)).json()["models"] == []


async def test_typesafe_models_only_make_decisions(accounts):
    typesafe = await _add_provider(accounts, ALICE_AUTH, dialect="typesafe")
    openai = await _add_provider(accounts, ALICE_AUTH)
    decision, chat = f"provider/{typesafe}/jev-1.14.0", f"provider/{openai}/gpt-4.1"
    assert (await _choose(accounts, ALICE_AUTH, llm_model=decision)).status_code == 422
    assert (await _choose(accounts, ALICE_AUTH, decision_model=chat)).status_code == 422
    assert (await _choose(accounts, ALICE_AUTH, llm_model="openai/gpt-4.1")).status_code == 422
    assert (await _choose(accounts, ALICE_AUTH, decision_model=decision)).status_code == 200


async def test_tavily_key_is_stored_encrypted_and_never_shown(accounts):
    client, key = accounts.client, "tvly-alice-key-abcdef9876"
    saved = await client.put(
        "/api/account/tavily-key", headers=ALICE_AUTH, json={"api_key": f" {key} "}
    )
    assert saved.status_code == 200
    assert saved.json()["tavily_key_hint"] == "tvl...9876"
    assert key not in saved.text
    row = accounts.offline.store.accounts[ALICE.user_id]
    assert key not in row.tavily_key_ciphertext

    runtime = api.app.state.runtime
    for user_id, expected in ((ALICE.user_id, key), (BOB.user_id, None)):
        account = await load_account(runtime.sessionmaker, runtime.settings, user_id)
        held = account.scope(runtime.settings).tavily_api_key
        assert (held.get_secret_value() if held else None) == expected

    removed = await client.delete("/api/account/tavily-key", headers=ALICE_AUTH)
    assert removed.json()["tavily_key_hint"] is None
    blank = await client.put("/api/account/tavily-key", headers=ALICE_AUTH, json={"api_key": " "})
    assert blank.status_code == 422


async def test_administrators_use_the_servers_keys(accounts):
    client = accounts.client
    view = (await client.get("/api/account", headers=CAROL_AUTH)).json()
    assert view["uses_own_keys"] is False and view["missing"] == []
    assert (await _choose(accounts, CAROL_AUTH, llm_model=None)).status_code == 403
    saved = await client.put(
        "/api/account/tavily-key", headers=CAROL_AUTH, json={"api_key": "tvly-x"}
    )
    assert saved.status_code == 403
    assert (await _save_daytona(accounts, CAROL_AUTH)).status_code == 403
    assert (await client.post("/api/account/sandbox-image", headers=CAROL_AUTH)).status_code == 403


async def test_keys_need_an_encryption_key_on_the_server(accounts):
    runtime = api.app.state.runtime
    api.app.state.runtime = replace(
        runtime, settings=runtime.settings.model_copy(update={"credentials_encryption_key": None})
    )
    view = (await accounts.client.get("/api/account", headers=ALICE_AUTH)).json()
    assert view["can_store_keys"] is False
    saved = await accounts.client.put(
        "/api/account/tavily-key", headers=ALICE_AUTH, json={"api_key": "tvly-key"}
    )
    assert saved.status_code == 400
    assert (await _save_daytona(accounts, ALICE_AUTH)).status_code == 400
    assert accounts.daytona.calls == []


async def test_a_daytona_key_builds_the_image_in_the_users_account(accounts):
    client = accounts.client
    saved = await _save_daytona(accounts, ALICE_AUTH, f" {ALICE_DAYTONA} ")
    assert saved.status_code == 200, saved.text
    assert ALICE_DAYTONA not in saved.text
    view = saved.json()
    assert view["daytona_key_hint"] == llm.mask_secret_hint(ALICE_DAYTONA)
    assert view["sandbox_image"] == {"status": "building", "error": None}
    assert view["missing"] == ["provider", "primary_model", "sandbox_image"]
    assert accounts.daytona.made("images.build") == [ALICE_DAYTONA]
    row = accounts.offline.store.accounts[ALICE.user_id]
    assert ALICE_DAYTONA not in row.daytona_key_ciphertext
    assert (row.daytona_project_id, row.image_id) == ("projecta", "img_1")

    # Fleet asks Daytona again whenever the page does, until the build ends.
    accounts.daytona.image.status = "ready"
    ready = (await client.get("/api/account", headers=ALICE_AUTH)).json()
    assert ready["sandbox_image"]["status"] == "ready"
    calls = len(accounts.daytona.calls)
    await client.get("/api/account", headers=ALICE_AUTH)
    assert len(accounts.daytona.calls) == calls


async def test_a_failed_build_says_why_and_can_be_retried(accounts):
    client = accounts.client
    await _save_daytona(accounts, ALICE_AUTH)
    accounts.daytona.image.status = "failed"
    accounts.daytona.image.last_build = SimpleNamespace(cause="build_deadline")
    failed = (await client.get("/api/account", headers=ALICE_AUTH)).json()["sandbox_image"]
    assert failed == {"status": "failed", "error": "the build ran out of time"}

    retried = await client.post("/api/account/sandbox-image", headers=ALICE_AUTH)
    assert retried.json()["sandbox_image"]["status"] == "building"
    assert len(accounts.daytona.made("images.delete")) == 1

    accounts.daytona.image = None
    accounts.daytona.build_error = DaytonaError("monthly budget reached")
    refused = await client.post("/api/account/sandbox-image", headers=ALICE_AUTH)
    assert refused.status_code == 200
    assert "monthly budget reached" in refused.json()["sandbox_image"]["error"]


async def test_an_image_from_an_earlier_version_is_outdated(accounts):
    await _ready(accounts, ALICE_AUTH)
    accounts.offline.store.accounts[ALICE.user_id].image_name = "fleet-rlm-earlier"
    view = (await accounts.client.get("/api/account", headers=ALICE_AUTH)).json()
    assert view["sandbox_image"]["status"] == "outdated"
    assert view["missing"] == ["sandbox_image"]
    refused = await _chat(accounts, ALICE_AUTH)
    assert refused.status_code == 409 and "image" in refused.json()["detail"]


async def test_a_daytona_key_that_cannot_work_is_not_saved(accounts):
    accounts.daytona.revoked.add(ALICE_DAYTONA)
    rejected = await _save_daytona(accounts, ALICE_AUTH)
    assert rejected.status_code == 422
    accounts.daytona.revoked.clear()
    accounts.daytona.permissions = ("write:sandboxes", "write:images")
    lacking = await _save_daytona(accounts, ALICE_AUTH)
    assert lacking.status_code == 422
    assert "delete:sandboxes, delete:images" in lacking.json()["detail"]
    assert ALICE.user_id not in accounts.offline.store.accounts


async def test_a_turn_waits_for_the_daytona_key_and_image(accounts):
    store = accounts.offline.store
    await _ready(accounts, ALICE_AUTH)
    row = store.accounts[ALICE.user_id]
    row.image_status = accounts.daytona.image.status = "building"
    building = await _chat(accounts, ALICE_AUTH)
    assert building.status_code == 409 and "still building" in building.json()["detail"]

    ciphertext, row.daytona_key_ciphertext = row.daytona_key_ciphertext, "unreadable"
    unreadable = await _chat(accounts, ALICE_AUTH)
    assert unreadable.status_code == 409 and "Enter it again" in unreadable.json()["detail"]
    row.daytona_key_ciphertext = ciphertext

    removed = await accounts.client.delete("/api/account/daytona-key", headers=ALICE_AUTH)
    assert removed.json()["daytona_key_hint"] is None
    assert removed.json()["sandbox_image"] is None
    missing = await _chat(accounts, ALICE_AUTH)
    assert missing.status_code == 409 and "Daytona key" in missing.json()["detail"]
    assert store.active is None
    accounts.offline.daytona.v2.get.assert_not_awaited()


async def test_sandbox_failures_point_to_the_users_own_account():
    error = SandboxStartupError("private provider diagnostics")
    message = turn_state.turn_failure_message(error, None, is_admin=False, own_keys=True)
    assert "your Daytona account" in message
    assert "administrator" not in message and "private" not in message


async def test_a_turn_replaces_a_sandbox_that_another_account_holds(accounts, monkeypatch):
    """After a transfer or an admin change, each account keeps to its own sandboxes."""
    offline, daytona = accounts.offline, accounts.daytona
    await _ready(accounts, ALICE_AUTH)
    session = offline.store.session
    created = []

    async def allocate(client, settings, _name, *, recovering):
        created.append((settings.daytona_api_key.get_secret_value(), settings.daytona_region))
        assert not recovering
        return SimpleNamespace(id=f"sandbox-{len(created)}", state="started", v2=client)

    monkeypatch.setattr(turn_workspace, "allocate_session_sandbox", allocate)
    monkeypatch.setattr(turn_workspace, "prepare_sandbox", AsyncMock())
    monkeypatch.setattr(
        agent,
        "run_workspace_task",
        AsyncMock(return_value=dspy.Prediction(answer="Done", artifact_paths=[])),
    )
    servers_sandbox = session.daytona_sandbox_id
    assert servers_sandbox and session.sandbox_user_id is None
    daytona.calls.clear()
    assert (await _chat(accounts, ALICE_AUTH)).status_code == 200
    assert created == [(ALICE_DAYTONA, None)]
    assert (session.daytona_sandbox_id, session.sandbox_user_id) == ("sandbox-1", ALICE.user_id)
    offline.daytona.v2.delete.assert_awaited_once_with(servers_sandbox, timeout=30)
    assert daytona.made("delete") == [] and daytona.open == 0

    # Carol is an administrator, so her turn goes back to the server's account.
    assert (await _chat(accounts, CAROL_AUTH)).status_code == 200
    server_key = api.app.state.runtime.settings.daytona_api_key.get_secret_value()
    assert created[1][0] == server_key != ALICE_DAYTONA
    assert session.sandbox_user_id is None
    assert daytona.made("delete") == [ALICE_DAYTONA]


async def test_a_deleted_image_is_noticed_when_a_sandbox_fails_to_start(accounts, monkeypatch):
    await _ready(accounts, ALICE_AUTH)
    accounts.offline.store.session.daytona_sandbox_id = None
    refusal = SandboxStartupError("Daytona workspace allocation failed")
    monkeypatch.setattr(turn_workspace, "allocate_session_sandbox", AsyncMock(side_effect=refusal))

    async def status() -> str:
        view = (await accounts.client.get("/api/account", headers=ALICE_AUTH)).json()
        return view["sandbox_image"]["status"]

    # Another cause, such as a Daytona limit, leaves the image alone.
    assert "your Daytona account" in (await _chat(accounts, ALICE_AUTH)).text
    assert await status() == "ready"
    accounts.daytona.image = None
    assert "your Daytona account" in (await _chat(accounts, ALICE_AUTH)).text
    assert await status() == "failed"
    assert (await _chat(accounts, ALICE_AUTH)).status_code == 409


async def test_changing_the_daytona_key_drops_the_sandboxes_it_paid_for(accounts):
    client, daytona = accounts.client, accounts.daytona
    await _ready(accounts, ALICE_AUTH)
    session = accounts.offline.store.session
    session.sandbox_user_id = ALICE.user_id
    held = session.daytona_sandbox_id

    accounts.offline.store.active = uuid4()
    for refused in (
        await _save_daytona(accounts, ALICE_AUTH, "alice-second-credential-projecta"),
        await client.delete("/api/account/daytona-key", headers=ALICE_AUTH),
    ):
        assert refused.status_code == 409 and "running turn" in refused.json()["detail"]
    accounts.offline.store.active = None

    # A new key for the same Daytona project still reaches them.
    second = "alice-second-credential-projecta"
    assert (await _save_daytona(accounts, ALICE_AUTH, second)).status_code == 200
    assert session.daytona_sandbox_id == held and daytona.made("delete") == []

    third = await _save_daytona(accounts, ALICE_AUTH, "alice-third-credential-projectb")
    assert third.status_code == 200
    assert session.daytona_sandbox_id is None and session.sandbox_user_id is None
    assert daytona.made("delete") == [second]


async def test_files_come_only_from_the_accounts_own_sandbox(accounts, monkeypatch):
    listing = AsyncMock(return_value=[{"path": "repo/a.py", "size_bytes": 1, "revision": "r"}])
    monkeypatch.setattr("fleet_rlm.http.files.list_workspace_files", listing)
    await _ready(accounts, ALICE_AUTH)
    path = f"{accounts.base}/workspace"
    session = accounts.offline.store.session
    assert session.daytona_sandbox_id and session.sandbox_user_id is None
    assert (await accounts.client.get(path, headers=ALICE_AUTH)).json() == []
    listing.assert_not_awaited()

    session.sandbox_user_id = ALICE.user_id
    accounts.daytona.calls.clear()
    [entry] = (await accounts.client.get(path, headers=ALICE_AUTH)).json()
    assert entry["path"] == "repo/a.py"
    assert accounts.daytona.made("get") == [ALICE_DAYTONA] and accounts.daytona.open == 0
    accounts.offline.daytona.v2.get.assert_not_awaited()


@pytest.mark.parametrize("key_state", ["working", "revoked", "removed"])
async def test_deleting_a_thread_uses_the_account_that_holds_its_sandbox(
    accounts, monkeypatch, key_state
):
    await _ready(accounts, ALICE_AUTH)
    runtime = api.app.state.runtime
    if key_state == "revoked":
        accounts.daytona.revoked.add(ALICE_DAYTONA)
    if key_state == "removed":
        accounts.offline.store.accounts.pop(ALICE.user_id)
    accounts.daytona.calls.clear()
    await session_cleanup._delete_sandbox(runtime, ALICE.user_id, "sandbox-a", "fleet-pending")
    expected = {"working": 1, "revoked": 1, "removed": 0}[key_state]
    assert len(accounts.daytona.made("delete")) == expected
    accounts.offline.daytona.v2.delete.assert_not_awaited()


async def test_the_image_name_follows_its_inputs(monkeypatch, tmp_path):
    name = sandbox_image.user_image_name()
    sandbox_image.user_image_name.cache_clear()
    assert sandbox_image.user_image_name() == name
    build = sandbox_image.image_context

    def changed(root):
        context = build(root)
        (context / "backend/snapshot/Dockerfile").write_text("FROM scratch")
        return context

    monkeypatch.setattr(sandbox_image, "image_context", changed)
    sandbox_image.user_image_name.cache_clear()
    try:
        assert sandbox_image.user_image_name() != name
    finally:
        sandbox_image.user_image_name.cache_clear()
