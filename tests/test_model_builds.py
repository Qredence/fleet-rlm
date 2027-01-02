"""Which DSPy model each source of a choice builds, for chats and for optimizer runs."""

import os
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import dspy
import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr
from support.workspace import MemoryProviders, public_address

from fleet_rlm.config import Settings
from fleet_rlm.db import knowledge, optimize, providers
from fleet_rlm.llm import access as model_access
from fleet_rlm.llm import catalog, credentials, factory, resolution
from fleet_rlm.optimize import jobs as optimize_runs
from fleet_rlm.optimize import programs

GATEWAY = "https://br-branch-123-api.ai.us-east-2.aws.neon.tech"

NOWHERE = "postgresql://primary-host/neondb"
CIPHER = SecretStr(Fernet.generate_key().decode("ascii"))
ROLES = ("llm_model", "sub_llm_model", "decision_model")


def _settings(**values) -> Settings:
    return Settings(
        _env_file=None,
        database_url=NOWHERE,
        database_direct_url=NOWHERE,
        daytona_api_key="offline",
        daytona_image="offline",
        credentials_encryption_key=CIPHER,
        **values,
    )


def _built(lm) -> str:
    """One line per model: name, mode, retries, timeouts, caching and everything else passed."""
    options = {name: value for name, value in sorted(lm.kwargs.items()) if value is not None}
    limits = options.pop("timeout")
    cached = "cached" if options.pop("prompt_cache", None) else "uncached"
    timeout = f"{limits.connect:g}/{limits.read:g}/{limits.write:g}/{limits.pool:g}"
    head = f"{lm.model} {lm.model_type} retries={lm.num_retries} timeout={timeout} {cached}"
    return " ".join([head, *(f"{name}={value!r}" for name, value in options.items())])


ENV = {
    "llm_model": "openai/gpt-4.1",
    "sub_llm_model": "anthropic/claude-sonnet-4-6",
    "decision_model": "typesafe:jev-1.14.0",
}
SOURCES = {
    "env": {**ENV, "llm_api_key": "env-key"},
    "env-without-key": {**ENV, "llm_api_key": "env-key"},  # The key is taken away below.
    "env-custom-address": {
        **ENV,
        "llm_base_url": "https://models.example/v1",
        "sub_llm_model": "vllm/qwen3",
    },
    "gateway": {
        "llm_model": "claude-sonnet-4-6",
        "sub_llm_model": "gpt-5-4-mini",
        "decision_model": "typesafe:jev-1.14.0",
        "neon_ai_gateway_base_url": GATEWAY,
        "neon_ai_gateway_token": "gateway-token",
    },
}
# (dialect, model, saved key, credential source)
SAVED = {
    "openai": ("openai", "gpt-5", "saved-key", "explicit"),
    "compatible-without-key": ("openai_compatible", "org/model", None, "explicit"),
    "anthropic": ("anthropic", "claude-sonnet-4-6", "saved-key", "explicit"),
    "branch-gateway": ("neon_ai_gateway", "claude-sonnet-4-6", None, "branch_env"),
    "typesafe": ("typesafe", "jev-1.14.0", "saved-key", "explicit"),
}


@pytest.fixture
def saved(monkeypatch):
    store = MemoryProviders()

    async def none_installed(_session, _project_id=None):
        return []

    async def claimed(_session, _run):
        return uuid4()

    monkeypatch.setattr(providers, "get_llm_provider", store.get)
    monkeypatch.setattr(knowledge, "list_installed_skills", none_installed)
    monkeypatch.setattr(optimize, "start_optimization", claimed)
    monkeypatch.setattr(catalog.socket, "getaddrinfo", public_address)
    return store


async def _save(store, settings, name) -> str:
    dialect, model, key, source = SAVED[name]
    row = await store.create(
        None,
        name=name,
        dialect=dialect,
        api_mode="auto",
        base_url="https://models.example/v1" if dialect == "openai_compatible" else None,
        api_key_ciphertext=credentials.encrypt_secret(key, settings) if key else None,
        credential_source=source,
        cached_models_json=[],
    )
    del store.rows[row.id]
    row.id = UUID(int=len(store.rows) + 1)  # The golden file records nothing random.
    store.rows[row.id] = row
    return f"provider/{row.id}/{model}"


def _database(rows):
    """Enough of a session factory for `optimize_runs.start`."""

    class Session:
        async def scalar(self, query):
            return None  # No optimized version selected.

        async def get(self, model, provider_id):
            return rows.get(provider_id)

    class Factory:
        @asynccontextmanager
        async def __call__(self):
            yield Session()

        @asynccontextmanager
        async def begin(self):
            yield Session()

    return Factory()


async def _chat_models(settings, startup) -> dict:
    """What chats build, with settings that differ from the ones the server started on."""
    runtime = SimpleNamespace(
        settings=startup, sessionmaker=None, lm=None, sub_lm=None, decision_lm=None
    )
    effective = settings
    async with model_access.open_chat_model(runtime, effective, None) as (lm, label):
        chat = [label, _built(lm)]
    async with model_access.open_sub_lm(runtime, effective) as sub_lm:
        sub = _built(sub_lm)
    async with model_access.open_decision_lm(runtime, effective) as decision_lm:
        decision = _built(decision_lm)
    listed = await model_access.primary_chat_model(runtime, effective, None)
    preference = {"model": listed.id, "effort": "low"}
    async with model_access.open_chat_model(runtime, effective, None, preference) as (
        lm,
        _,
    ):
        effort = lm.kwargs.get("reasoning_effort")
    return {
        "chat": chat,
        "sub": sub,
        "decision": decision,
        "listed": {"label": listed.label, "efforts": list(listed.efforts), "effort": effort},
    }


async def _optimizer_models(settings, store) -> dict:
    """What an optimizer worker builds from the job it receives."""
    built = {}
    for program, roles in (("agent", ROLES[:2]), ("memory", ROLES[2:])):
        request = optimize_runs.Request(program=program, kind="evaluate", rows=[])
        _, job = await optimize_runs.start(_database(store.rows), settings, request)
        worker = Settings(
            _env_file=None, database_url=NOWHERE, database_direct_url=NOWHERE, **job.settings
        )
        for role in roles:
            built[role] = _built(programs._lm(job, worker, role))
    return built


@pytest.mark.parametrize("program", ["memory", "skills", "agent"])
async def test_optimizer_reads_installed_skills_only_when_used(program, saved, monkeypatch):
    installed = AsyncMock(return_value=[b"skill"])
    monkeypatch.setattr(knowledge, "list_installed_skills", installed)
    request = optimize_runs.Request(program=program, kind="evaluate", rows=[])
    settings = _settings(**SOURCES["env"])
    _, job = await optimize_runs.start(_database(saved.rows), settings, request)
    if program == "memory":
        installed.assert_not_awaited()
        assert job.installed_skills == []
    else:
        installed.assert_awaited_once()
        assert job.installed_skills == [b"skill"]


def _startup_models(settings) -> dict:
    return {
        "chat": _built(resolution.settings_lm(settings, settings.llm_model)),
        "sub": _built(resolution.settings_lm(settings, settings.sub_llm_model)),
        "decision": _built(resolution.resolve_decision_lm(settings, allow_sync_discovery=False)),
    }


async def test_every_source_builds_the_same_models(saved, golden, monkeypatch):
    # DSPy reads provider addresses and keys from the host, which must not change the record.
    for variable in list(os.environ):
        if variable.endswith(("_BASE_URL", "_API_BASE", "_API_KEY", "_AUTH_TOKEN")):
            monkeypatch.delenv(variable)
    other = _settings(llm_model="openai/other", sub_llm_model="openai/other", llm_api_key="other")
    other = other.model_copy(update={"decision_model": "typesafe:jev-1.0.0"})
    built = {}
    with dspy.context(lm=None):
        for name, values in SOURCES.items():
            settings = _settings(**values)
            if name == "env-without-key":
                # An empty key must stay explicit, or DSPy would read the host's environment.
                settings = settings.model_copy(update={"llm_api_key": None})
            built[name] = {
                "startup": _startup_models(settings),
                "changed": await _chat_models(settings, other),
            }
            # Optimizer runs spend the server's keys, so they never meet an empty one.
            if name != "env-without-key":
                built[name]["optimizer"] = await _optimizer_models(settings, saved)

        base = _settings(**SOURCES["gateway"])
        for name in SAVED:
            if name == "typesafe":
                continue
            chosen = await _save(saved, base, name)
            gate = await _save(saved, base, "typesafe")
            settings = base.model_copy(
                update={"llm_model": chosen, "sub_llm_model": chosen, "decision_model": gate}
            )
            built[f"saved-{name}"] = {
                "chats": await _chat_models(settings, base),
                "optimizer": await _optimizer_models(settings, saved),
            }

    golden("model_builds", built)


async def test_environment_model_builds_cover_keyless_ambient_keys_stale_effort_and_route_limits(
    saved, monkeypatch
):
    # Keyless local custom endpoint must never pick up ambient OPENAI_API_KEY from the host.
    monkeypatch.setenv("OPENAI_API_KEY", "sk-ambient-host-secret-must-not-leak")
    keyless = _settings(
        llm_model="openai/deepseek/deepseek-v4.1-flash",
        sub_llm_model="vllm/qwen3",
        llm_base_url="http://127.0.0.1:8000/v1",
        llm_api_key=None,
        decision_model="typesafe:jev-1.14.0",
        lm_connect_timeout_seconds=7.0,
        lm_read_timeout_seconds=85.0,
        lm_write_timeout_seconds=15.0,
        lm_pool_timeout_seconds=6.0,
        lm_num_retries=2,
        gate_read_timeout_seconds=12.0,
        gate_num_retries=1,
    )
    runtime = SimpleNamespace(
        settings=keyless, sessionmaker=None, lm=None, sub_lm=None, decision_lm=None
    )
    # Chat and evaluation must build identical wire model, host, key, timeout, cache, and retries.
    async with model_access.open_chat_model(
        runtime,
        keyless,
        "openai/deepseek/deepseek-v4.1-flash",
        preference={"model": "openai/other-stale-model", "effort": "high"},
    ) as (chat_lm, label):
        assert label == "127.0.0.1 · openai/deepseek/deepseek-v4.1-flash"
        assert chat_lm.kwargs["api_key"] == factory.KEYLESS_API_KEY
        assert "sk-ambient-host-secret-must-not-leak" not in repr(chat_lm.kwargs)
        assert chat_lm.kwargs["api_base"] == "http://127.0.0.1:8000/v1"
        assert chat_lm.kwargs.get("reasoning_effort") is None  # Stale preference ignored.
        chat_spec = _built(chat_lm)

    _, job = await optimize_runs.start(
        _database(saved.rows),
        keyless,
        optimize_runs.Request(
            program="agent",
            kind="evaluate",
            rows=[],
            model="openai/deepseek/deepseek-v4.1-flash",
        ),
        base_settings=keyless,
    )
    worker = Settings(
        _env_file=None, database_url=NOWHERE, database_direct_url=NOWHERE, **job.settings
    )
    eval_lm = programs._lm(job, worker, "llm_model")
    assert _built(eval_lm) == chat_spec
    assert eval_lm.kwargs["api_key"] == factory.KEYLESS_API_KEY

    # Direct provider route rejects cross-provider redirection, bad roles, and unknown prefixes.
    direct_openai = _settings(
        llm_model="openai/gpt-5-mini",
        sub_llm_model="openai/gpt-5-nano",
        llm_api_key="sk-openai-only",
        decision_model="typesafe:jev-1.14.0",
    )
    resolution.validate_env_model(direct_openai, "llm_model", "openai/gpt-4.1")
    for role, bad_model in (
        ("llm_model", "anthropic/claude-sonnet-4-6"),
        ("sub_llm_model", "gemini/gemini-2.5-pro"),
        ("llm_model", "typesafe:jev-1.14.0"),
        ("llm_model", "bogus/model"),
        ("decision_model", "openai/gpt-5-mini"),
    ):
        with pytest.raises(ValueError, match=r"Select|does not match"):
            resolution.validate_env_model(direct_openai, role, bad_model)

    for program, bad_model in (
        ("agent", "typesafe:jev-1.14.0"),
        ("agent", "anthropic/claude-sonnet-4-6"),
        ("skills", "openai/gpt-5-mini"),
        ("memory", "openai/gpt-5-mini"),
    ):
        with pytest.raises(ValueError, match=r"Select|does not match"):
            await optimize_runs.start(
                _database(saved.rows),
                direct_openai,
                optimize_runs.Request(program=program, kind="evaluate", rows=[], model=bad_model),
                base_settings=direct_openai,
            )
