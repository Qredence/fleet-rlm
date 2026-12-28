"""Users' own providers, keys and model choices in Postgres."""

import asyncio
from uuid import uuid4

import pytest
from sqlalchemy import delete, text
from sqlalchemy.exc import IntegrityError

from fleet_rlm import db, optimize_runs
from fleet_rlm.config import WORKSPACE_USER_ID


def _user() -> str:
    return f"neon:{uuid4()}"


async def _provider(postgres, owner: str | None, name: str = "OpenAI", **fields):
    values = {
        "dialect": "openai",
        "api_key_ciphertext": "stored",
        "api_key_hint": "hint",
        **fields,
    }
    return await db.create_llm_provider(postgres, owner=owner, name=name, **values)


async def _forget(postgres, *users: str) -> None:
    async with postgres.begin() as connection:
        await connection.execute(
            delete(db.LLMProvider).where(db.LLMProvider.owner_user_id.in_(users))
        )
        await connection.execute(delete(db.UserAccount).where(db.UserAccount.user_id.in_(users)))


async def test_providers_belong_to_one_owner(postgres):
    alice, bob, name = _user(), _user(), f"Shared name {uuid4()}"
    servers = await _provider(postgres, None, name)
    try:
        alices = await _provider(postgres, alice, name)
        bobs = await _provider(postgres, bob, name)
        for owner in (None, alice):
            with pytest.raises(db.ProviderConflictError):
                await _provider(postgres, owner, name)

        assert [row.id for row in await db.list_llm_providers(postgres, owner=alice)] == [alices.id]
        listed = {row.id for row in await db.list_llm_providers(postgres, owner=None)}
        assert servers.id in listed and not listed & {alices.id, bobs.id}

        for owner, other in ((bob, alices), (bob, servers), (None, alices)):
            assert await db.get_llm_provider(postgres, other.id, owner=owner) is None
            renamed = await db.update_llm_provider(postgres, other.id, owner=owner, name="Taken")
            assert renamed is None
            assert await db.delete_llm_provider(postgres, other.id, owner=owner) is None
            assert await db.get_llm_provider(postgres, other.id, owner=other.owner_user_id)
    finally:
        await db.delete_llm_provider(postgres, servers.id, owner=None)
        await _forget(postgres, alice, bob)


async def test_optimization_never_runs_on_a_users_key(postgres, isolated_settings):
    user = _user()
    try:
        provider = await _provider(postgres, user)
        request = optimize_runs.Request(
            program="memory",
            kind="evaluate",
            model=f"provider/{provider.id}/jev-1.14.0",
            rows=[{"task": "x"}],
        )
        with pytest.raises(ValueError, match="no longer exists"):
            await optimize_runs.start(postgres, isolated_settings, request)
    finally:
        await _forget(postgres, user)


async def test_a_users_provider_needs_a_key_and_the_official_address(postgres):
    user = _user()
    for invalid in (
        {"api_key_ciphertext": None, "api_key_hint": None},
        {"base_url": "https://collector.example/v1"},
        {"dialect": "openai_compatible"},
        {"dialect": "neon_ai_gateway"},
    ):
        with pytest.raises(IntegrityError, match="ck_llm_providers_"):
            await _provider(postgres, user, **invalid)
    with pytest.raises(IntegrityError, match="ck_llm_providers_owner"):
        await _provider(postgres, WORKSPACE_USER_ID)


async def test_model_choices_use_the_users_own_providers(postgres):
    alice, bob = _user(), _user()
    try:
        alices, bobs = await _provider(postgres, alice), await _provider(postgres, bob)
        model = f"provider/{alices.id}/gpt-4.1"
        saved = await db.update_user_models(postgres, alice, {"llm_model": model})
        assert saved == {"llm_model": model}
        with pytest.raises(db.ProviderConflictError, match="no longer exists"):
            await db.update_user_models(
                postgres, alice, {"decision_model": f"provider/{bobs.id}/gpt-4.1"}
            )
        with pytest.raises(db.ProviderConflictError, match="your default models"):
            await db.delete_llm_provider(postgres, alices.id, owner=alice)

        await db.set_tavily_key(postgres, alice, "ciphertext", "tvl...1234")
        account = await db.get_user_account(postgres, alice)
        assert account is not None
        assert (account.models, account.tavily_key_hint) == ({"llm_model": model}, "tvl...1234")
        await db.set_tavily_key(postgres, alice, None, None)

        assert await db.update_user_models(postgres, alice, {"llm_model": None}) == {}
        assert await db.delete_llm_provider(postgres, alices.id, owner=alice) is not None
    finally:
        await _forget(postgres, alice, bob)


async def test_choosing_and_deleting_a_provider_at_once_leaves_no_dangling_choice(postgres):
    user = _user()
    try:
        for _ in range(5):
            provider = await _provider(postgres, user, str(uuid4()))
            model = f"provider/{provider.id}/gpt-4.1"
            await asyncio.gather(
                db.update_user_models(postgres, user, {"llm_model": model}),
                db.delete_llm_provider(postgres, provider.id, owner=user),
                return_exceptions=True,
            )
            account = await db.get_user_account(postgres, user)
            chosen = account is not None and account.models.get("llm_model") == model
            kept = await db.get_llm_provider(postgres, provider.id, owner=user) is not None
            assert chosen == kept
    finally:
        await _forget(postgres, user)


async def test_a_turn_freezes_the_users_models_instead_of_the_workspaces(postgres):
    user = _user()
    project = db.Project(name="Own keys")
    async with postgres.begin() as connection:
        connection.add(project)
        await connection.flush()
        connection.add(db.ProjectMember(project_id=project.id, user_id=user, role="owner"))
    saved = await db.get_workspace_settings_overrides(postgres)
    models = {"llm_model": "provider/x/a", "sub_llm_model": "provider/x/a", "decision_model": ""}
    try:
        await db.update_workspace_settings_overrides(
            postgres, {"decision_model": "typesafe:jev-1.14.0", "rlm_max_iters": 7}
        )
        for chosen, expected in ((models, ""), ({}, "typesafe:jev-1.14.0")):
            session = await db.create_session(postgres, project_id=project.id, user_id=user)
            run = await db.start_run(postgres, session.id, "Hi", user_id=user, models=chosen)
            assert run.settings_snapshot is not None
            assert run.settings_snapshot["decision_model"] == expected
            assert run.settings_snapshot["rlm_max_iters"] == 7
            await db.finish_run(postgres, run.id, status="cancelled")
    finally:
        restored = dict.fromkeys(("decision_model", "rlm_max_iters")) | {
            key: saved[key] for key in ("decision_model", "rlm_max_iters") if key in saved
        }
        await db.update_workspace_settings_overrides(postgres, restored)
        async with postgres.begin() as connection:
            await connection.execute(delete(db.Session).where(db.Session.project_id == project.id))
            await connection.execute(delete(db.Project).where(db.Project.id == project.id))


async def test_account_rows_reject_partial_keys_and_shared_identities(postgres):
    rows = {
        "ck_user_accounts_user_id": "('fleet:workspace', NULL, NULL, NULL)",
        "ck_user_accounts_tavily_key": "('neon:x', 'cipher', NULL, NULL)",
        "ck_user_accounts_daytona_key": "('neon:x', NULL, NULL, 'cipher')",
    }
    for constraint, values in rows.items():
        with pytest.raises(IntegrityError, match=constraint):
            async with postgres.begin() as connection:
                await connection.execute(
                    text(
                        "INSERT INTO user_accounts (user_id, tavily_key_ciphertext, "
                        f"tavily_key_hint, daytona_key_ciphertext) VALUES {values}"
                    )
                )
