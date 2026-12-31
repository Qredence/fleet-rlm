"""Offline application and explicitly gated disposable Postgres fixtures."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from importlib.metadata import version as installed_version
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import dspy
import httpx
import mlflow
import pytest
from dspy.utils.dummies import DummyLM
from pydantic import SecretStr

from fleet_rlm import api, interpreter, llm, workspace_files
from fleet_rlm import db as repo
from fleet_rlm import memory as memories_api
from fleet_rlm.config import Settings
from fleet_rlm.db import SessionFactory, create_db
from fleet_rlm.http.turn import workspace as turn_workspace
from fleet_rlm.skills import SkillRegistry

pytest.register_assert_rewrite("support")
from support.models import ModelServer  # noqa: E402
from support.workspace import AUTH, OfflineStorage, OfflineStore  # noqa: E402


@pytest.fixture(autouse=True)
def no_decision_model_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Skill routing and memory read these keys from the shell. Only live tests may spend them."""
    from fleet_rlm import llm

    llm.invalidate_gateway_cache()
    for env_key in (
        "NEON_AUTH_BASE_URL",
        "NEON_AUTH_JWKS_URL",
        "FLEET_NEON_AUTH_BASE_URL",
        "FLEET_NEON_AUTH_JWKS_URL",
        "FLEET_NEON_AUTH_REQUIRE_EMAIL_VERIFICATION",
        "FLEET_ADMIN_USER_IDS",
        "FLEET_MAX_CONCURRENT_TURNS_PER_USER",
    ):
        monkeypatch.delenv(env_key, raising=False)
    if os.getenv("FLEET_RUN_PHASE2_LIVE") != "1":
        for env_key in (
            "TYPESAFE_API_KEY",
            "NEON_AI_GATEWAY_BASE_URL",
            "NEON_AI_GATEWAY_TOKEN",
            "FLEET_NEON_AI_GATEWAY_BASE_URL",
            "FLEET_NEON_AI_GATEWAY_TOKEN",
        ):
            monkeypatch.delenv(env_key, raising=False)


@pytest.fixture(autouse=True)
def bundled_model_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    """DSPy downloads its model catalog on first use. Tests read the copy it ships with."""
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "true")


@pytest.fixture(autouse=True)
def no_terminal_color_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    """Avoid rich_toolkit's 2s /dev/tty OSC color probe timeout in non-interactive tests."""
    from rich_toolkit.styles import base as rich_base

    monkeypatch.setattr(
        rich_base,
        "get_terminal_background_color",
        lambda default_color="#000000": default_color,
    )
    monkeypatch.setattr(
        rich_base,
        "get_terminal_text_color",
        lambda default_color="#FFFFFF": default_color,
    )


_CACHE_UNSET = object()


@pytest.fixture(autouse=True)
def restore_dspy_cache() -> Iterator[None]:
    """Keep dspy.configure_cache mutations isolated without triggering lazy cache creation."""
    previous = dspy.__dict__.get("cache", _CACHE_UNSET)
    yield
    if dspy.__dict__.get("cache", _CACHE_UNSET) is not previous:
        with dspy._cache_lock:
            if previous is _CACHE_UNSET:
                dspy.__dict__.pop("cache", None)
            else:
                dspy.__dict__["cache"] = previous


@pytest.fixture
def model_server() -> Iterator[ModelServer]:
    """A local provider that answers every model list request with `reply`."""
    with ModelServer() as server:
        yield server


@pytest.fixture
def settings() -> Settings:
    """Settings that reach no real service."""
    return Settings(  # type: ignore[call-arg]
        _env_file=None,
        database_url="postgresql://localhost/unused",
        database_direct_url="postgresql://localhost/unused",
        daytona_api_key="offline",
        daytona_image="offline",
        llm_model="openai/gpt-4o-mini",
        sub_llm_model="openai/gpt-4o-mini",
        llm_api_key="offline",
        daytona_exec_timeout_seconds=20,
    )


@pytest.fixture
def isolated_settings() -> Settings:
    """Settings for a disposable, migrated Postgres branch. They never read backend/.env."""
    if os.getenv("FLEET_TEST_ISOLATED_DB") != "1":
        pytest.skip("Set FLEET_TEST_ISOLATED_DB=1 and both database URLs of a disposable branch")
    if os.getenv("PYTEST_XDIST_WORKER"):
        pytest.fail(
            "Isolated Postgres tests must run serially (pass -n 0 with FLEET_TEST_ISOLATED_DB=1)"
        )
    return Settings(  # type: ignore[call-arg]
        _env_file=None,
        daytona_api_key="offline",
        daytona_image="offline",
        llm_model="openai/gpt-4o-mini",
        sub_llm_model="openai/gpt-4o-mini",
        llm_api_key="offline",
    )


@pytest.fixture
async def postgres(isolated_settings: Settings) -> AsyncIterator[SessionFactory]:
    engine, factory = create_db(isolated_settings)
    try:
        yield factory
    finally:
        await engine.dispose()


def _split_lines(value: object) -> object:
    """Store multi-line text as a list of lines, so a prompt change reads as a line diff."""
    if isinstance(value, dict):
        return {key: _split_lines(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_split_lines(item) for item in value]
    if isinstance(value, str) and "\n" in value:
        return value.splitlines(keepends=True)
    return value


@pytest.fixture
def golden() -> Callable[[str, object], None]:
    """Compare a value with tests/golden/<name>.json. FLEET_UPDATE_GOLDEN=1 rewrites the file."""

    def check(name: str, value: object) -> None:
        path = Path(__file__).parent / "golden" / f"{name}.json"
        current = _split_lines(json.loads(json.dumps(value)))
        if os.getenv("FLEET_UPDATE_GOLDEN") == "1":
            path.parent.mkdir(exist_ok=True)
            path.write_text(json.dumps(current, indent=2, ensure_ascii=False) + "\n", "utf-8")
        assert current == json.loads(path.read_text("utf-8"))

    return check


@pytest.fixture
async def tracking_endpoint(request, monkeypatch):
    mode = getattr(request, "param", None)
    if mode is None:
        yield None
        return
    from fleet_rlm import tracing

    monkeypatch.setattr(tracing, "_SETUP_SECONDS", 0.3)
    accepted = asyncio.Event()
    release = asyncio.Event()

    async def stall(reader, writer):
        try:
            await reader.readuntil(b"\r\n\r\n")
            accepted.set()
            await release.wait()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(stall, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    if mode == "refused":
        server.close()
        await server.wait_closed()
    try:
        yield SimpleNamespace(uri=f"http://127.0.0.1:{port}", mode=mode, accepted=accepted)
    finally:
        release.set()
        server.close()
        await server.wait_closed()


@pytest.fixture
async def offline(monkeypatch, tmp_path, tracking_endpoint):
    skill = tmp_path / "table"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        "---\nname: table\ndescription: Analyze tabular data\n---\nInspect the data first.\n"
    )
    settings = Settings(
        _env_file=None,
        TAVILY_API_KEY=None,
        database_url="postgresql://localhost/unused",
        database_direct_url="postgresql://localhost/unused",
        daytona_api_key="offline",
        daytona_image="offline",
        llm_model="openai/gpt-4o-mini",
        sub_llm_model="openai/gpt-4o-mini",
        llm_api_key="offline",
        mlflow_tracking_uri=tracking_endpoint.uri if tracking_endpoint else None,
        api_bearer_token="offline-token",
        skills_dir=tmp_path,
    )
    monkeypatch.setattr(repo, "list_llm_providers", AsyncMock(return_value=[]))
    store = OfflineStore()
    engine = SimpleNamespace(dispose=AsyncMock())
    reap = AsyncMock(return_value=0)
    finish = AsyncMock(side_effect=store.finish)
    remote_files = {"artifacts/report.txt": b"report"}
    artifact = {
        "path": "/workspace/artifacts/report.txt",
        "size_bytes": 6,
        "sha256": hashlib.sha256(b"report").hexdigest(),
    }
    list_files = AsyncMock(side_effect=store.list_files)
    bind_sandbox = AsyncMock(side_effect=store.bind_sandbox)
    ui_messages = AsyncMock(side_effect=store.ui_messages)

    async def pull_artifact(_sandbox, path, destination, *, timeout, expected_size=None):
        assert store.checkouts == 0
        destination.write_bytes(remote_files[path])

    async def delete_sandbox(_sandbox, **_options):
        assert store.checkouts == 0

    sandbox = SimpleNamespace(
        id="test-sandbox",
        state="started",
        labels={"fleet-runtime": "v2", "fleet-dspy": installed_version("dspy")},
        fs=SimpleNamespace(upload_file=AsyncMock()),
    )
    daytona = SimpleNamespace(
        v2=SimpleNamespace(
            get=AsyncMock(return_value=sandbox),
            delete=AsyncMock(side_effect=delete_sandbox),
        )
    )

    @asynccontextmanager
    async def daytona_client(_settings):
        yield daytona

    model = DummyLM([{"plan": "Analyze the data", "code": "SUBMIT('Verified', [])"}])
    monkeypatch.setattr(api, "Settings", lambda: settings)
    monkeypatch.setattr(api, "make_daytona_client", daytona_client)
    monkeypatch.setattr(api, "ObjectStorage", OfflineStorage)
    monkeypatch.setattr(interpreter.sandbox, "prepare_sandbox", AsyncMock())
    monkeypatch.setattr(turn_workspace, "reset_managed_workspace", AsyncMock())
    monkeypatch.setattr(
        turn_workspace, "reconcile_managed_workspace", AsyncMock(return_value=set())
    )
    monkeypatch.setattr(turn_workspace, "verify_staged_files", AsyncMock())
    monkeypatch.setattr(workspace_files, "stage_bundled_skill_files", AsyncMock(return_value={}))
    monkeypatch.setattr(llm, "settings_lm", lambda *_args, **_kwargs: model)
    monkeypatch.setattr(repo, "create_db", lambda _settings: (engine, store))
    monkeypatch.setattr(repo, "check_schema_revision", AsyncMock())
    monkeypatch.setattr(repo, "reap_stale_runs", reap)
    monkeypatch.setattr(repo, "active_versions", AsyncMock(return_value={}))
    monkeypatch.setattr(repo, "get_session_or_raise", store.get_session)
    monkeypatch.setattr(repo, "rebind_session_sandbox", bind_sandbox)
    monkeypatch.setattr(repo, "reserve_session_sandbox", store.reserve_sandbox)
    monkeypatch.setattr(repo, "publish_files", store.publish_files)
    monkeypatch.setattr(repo, "publish_turn_inputs", store.publish_turn_inputs)
    monkeypatch.setattr(repo, "delete_unused_objects", AsyncMock(return_value=[]))
    monkeypatch.setattr(repo, "start_run", store.start_run)
    for name in (
        "get_user_account",
        "update_user_models",
        "set_tavily_key",
        "set_daytona_key",
        "save_image",
        "unlink_foreign_sandbox",
    ):
        monkeypatch.setattr(repo, name, getattr(store, name))
    monkeypatch.setattr(repo, "finish_run", finish)
    monkeypatch.setattr(repo, "list_session_files", list_files)
    monkeypatch.setattr(repo, "get_session_ui_message_page", ui_messages)
    monkeypatch.setattr(repo, "get_session_prior_turns", AsyncMock(return_value=[]))
    monkeypatch.setattr(repo, "list_unpublished_inline_documents", AsyncMock(return_value=[]))
    monkeypatch.setattr(repo, "search_memories", AsyncMock(return_value=[]))
    monkeypatch.setattr(repo, "recall_procedures", AsyncMock(return_value=[]))
    monkeypatch.setattr(repo, "list_installed_skills", store.list_installed_skills)
    monkeypatch.setattr(repo, "install_skill", store.install_skill)
    monkeypatch.setattr(repo, "delete_global_skill", store.delete_global_skill)
    pull = AsyncMock(side_effect=pull_artifact)
    monkeypatch.setattr(turn_workspace, "download_workspace_file", pull)
    monkeypatch.setattr(repo, "get_workspace_settings_overrides", store.get_workspace_overrides)
    monkeypatch.setattr(
        repo, "update_workspace_settings_overrides", store.update_workspace_overrides
    )
    monkeypatch.setattr(repo, "reset_workspace_settings_overrides", store.reset_workspace_overrides)
    monkeypatch.setattr(turn_workspace, "list_new_artifacts", AsyncMock(return_value=[artifact]))
    memory = AsyncMock(side_effect=RuntimeError("Optional memory gate failed"))
    monkeypatch.setattr(memories_api, "consolidate_memory", memory)

    async with api.lifespan(api.app):
        storage = api.app.state.runtime.storage
        storage.checkouts = lambda: store.checkouts
        storage.put = AsyncMock(wraps=storage.put)
        storage.download = AsyncMock(wraps=storage.download)
        reap.assert_awaited_once_with(store, settings.stale_run_timeout_seconds)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api.app),
            base_url="http://localhost",
            headers=AUTH,
        ) as client:
            yield SimpleNamespace(
                client=client,
                store=store,
                sandbox=sandbox,
                daytona=daytona,
                settings=settings,
                base=f"/api/sessions/{store.session_id}",
                reap=reap,
                finish=finish,
                storage=storage,
                remote_files=remote_files,
                pull=pull,
                list_files=list_files,
                bind_sandbox=bind_sandbox,
                ui_messages=ui_messages,
                memory=memory,
            )
    engine.dispose.assert_awaited_once()


@pytest.fixture(scope="session")
def trace_store(tmp_path_factory):
    # Migrate once. Each test selects only the runs or sessions it created.
    return f"sqlite:///{tmp_path_factory.mktemp('tracking') / 'traces.db'}"


@pytest.fixture
def trace_uri(trace_store, monkeypatch):
    monkeypatch.setenv("MLFLOW_ENABLE_ASYNC_TRACE_LOGGING", "false")
    uri = trace_store
    previous = mlflow.get_tracking_uri()
    mlflow.set_tracking_uri(uri)
    mlflow.set_experiment(experiment_id="0")
    mlflow.tracing.reset()
    try:
        yield uri
    finally:
        mlflow.tracing.reset()
        mlflow.set_experiment(experiment_id="0")
        mlflow.set_tracking_uri(previous)


@pytest.fixture
async def workspace_api(postgres, monkeypatch, settings):
    runtime = SimpleNamespace(
        sessionmaker=postgres,
        storage=OfflineStorage(None),
        daytona=SimpleNamespace(),
        settings=settings.model_copy(update={"api_bearer_token": SecretStr("offline-token")}),
        skills=SkillRegistry(()),
        turn_semaphore=asyncio.Semaphore(2),
        mlflow_experiment_id=None,
        auth_verifier=None,
    )
    monkeypatch.setattr(api.app.state, "runtime", runtime, raising=False)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api.app), base_url="http://localhost", headers=AUTH
    ) as client:
        yield client, runtime
