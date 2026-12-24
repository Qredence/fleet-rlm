"""The application with an in-memory database, or with a real one."""

import asyncio
import hashlib
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import mlflow
import pytest
from dspy.utils.dummies import DummyLM
from pydantic import SecretStr
from support.api import AUTH, OfflineStorage, OfflineStore

from fleet_rlm import (
    api,
    db,
    interpreter,
    llm,
    workspace_files,
)
from fleet_rlm import memory as memories_api
from fleet_rlm.config import Settings
from fleet_rlm.http.turn import workspace as turn_workspace
from fleet_rlm.skills import SkillRegistry


@pytest.fixture
async def tracking_endpoint(request):
    mode = getattr(request, "param", None)
    if mode is None:
        yield None
        return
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
        cors_origins=["https://client.example"],
        skills_dir=tmp_path,
    )
    monkeypatch.setattr(db, "list_llm_providers", AsyncMock(return_value=[]))
    store = OfflineStore()
    engine = SimpleNamespace(dispose=AsyncMock())
    reap = AsyncMock(return_value=0)
    finish = AsyncMock(side_effect=store.finish)
    create_child = AsyncMock(return_value=SimpleNamespace(id=uuid4()))
    remote_files = {"artifacts/report.txt": b"report"}
    artifact = {
        "path": "/workspace/artifacts/report.txt",
        "size_bytes": 6,
        "sha256": hashlib.sha256(b"report").hexdigest(),
    }
    upsert_artifact = AsyncMock(side_effect=store.upsert_file)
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
        labels=None,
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
    monkeypatch.setattr(llm, "settings_lm", lambda *_args: model)
    monkeypatch.setattr(db, "create_db", lambda _settings: (engine, store))
    monkeypatch.setattr(db, "check_schema_revision", AsyncMock())
    monkeypatch.setattr(db, "reap_stale_optimization_jobs", AsyncMock(return_value=0))
    monkeypatch.setattr(db, "reap_stale_runs", reap)
    monkeypatch.setattr(db, "active_versions", AsyncMock(return_value={}))
    monkeypatch.setattr(db, "get_session_or_raise", store.get_session)
    monkeypatch.setattr(db, "rebind_session_sandbox", bind_sandbox)
    monkeypatch.setattr(db, "reserve_session_sandbox", store.reserve_sandbox)
    monkeypatch.setattr(db, "register_object_write", store.register_object)
    monkeypatch.setattr(db, "list_discarded_objects", store.discarded_objects)
    monkeypatch.setattr(db, "forget_discarded_objects", store.forget_objects)
    monkeypatch.setattr(db, "acquire_root_run", store.acquire_root)
    monkeypatch.setattr(db, "create_child_run", create_child)
    monkeypatch.setattr(db, "finish_run", finish)
    monkeypatch.setattr(db, "list_session_files", list_files)
    monkeypatch.setattr(db, "get_session_ui_message_page", ui_messages)
    monkeypatch.setattr(db, "get_session_prior_turns", AsyncMock(return_value=[]))
    monkeypatch.setattr(db, "list_unpublished_inline_documents", AsyncMock(return_value=[]))
    monkeypatch.setattr(db, "search_memories", AsyncMock(return_value=[]))
    monkeypatch.setattr(db, "recall_procedures", AsyncMock(return_value=[]))
    monkeypatch.setattr(db, "upsert_file_record", upsert_artifact)
    monkeypatch.setattr(db, "release_upload", store.release_upload)
    monkeypatch.setattr(db, "list_installed_skills", store.list_installed_skills)
    monkeypatch.setattr(db, "install_skill", store.install_skill)
    pull = AsyncMock(side_effect=pull_artifact)
    monkeypatch.setattr(turn_workspace, "download_workspace_file", pull)
    monkeypatch.setattr(db, "get_workspace_settings_overrides", store.get_workspace_overrides)
    monkeypatch.setattr(db, "update_workspace_settings_overrides", store.update_workspace_overrides)
    monkeypatch.setattr(db, "reset_workspace_settings_overrides", store.reset_workspace_overrides)
    monkeypatch.setattr(turn_workspace, "list_new_artifacts", AsyncMock(return_value=[artifact]))
    memory = AsyncMock(side_effect=RuntimeError("Optional memory gate failed"))
    monkeypatch.setattr(memories_api, "consolidate_memory", memory)

    async with api.lifespan(api.app):
        storage = api.app.state.runtime.storage
        storage.checkouts = lambda: store.checkouts
        storage.put = AsyncMock(wraps=storage.put)
        storage.download = AsyncMock(wraps=storage.download)
        storage.reclaim = AsyncMock(wraps=storage.reclaim)
        reap.assert_awaited_once_with(store, settings.stale_run_timeout_seconds)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api.app),
            base_url="https://test",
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
                create_child=create_child,
                storage=storage,
                remote_files=remote_files,
                pull=pull,
                list_files=list_files,
                bind_sandbox=bind_sandbox,
                ui_messages=ui_messages,
                memory=memory,
            )
    engine.dispose.assert_awaited_once()


@pytest.fixture
def trace_uri(tmp_path):
    uri = f"sqlite:///{tmp_path / 'traces.db'}"
    previous = mlflow.get_tracking_uri()
    mlflow.set_tracking_uri(uri)
    try:
        yield uri
    finally:
        mlflow.set_tracking_uri(previous)


@pytest.fixture
async def workspace_api(postgres, monkeypatch, settings):
    runtime = SimpleNamespace(
        sessionmaker=postgres,
        storage=OfflineStorage(None),
        settings=settings.model_copy(update={"api_bearer_token": SecretStr("offline-token")}),
        skills=SkillRegistry(()),
        turn_semaphore=asyncio.Semaphore(2),
        mlflow_experiment_id=None,
    )
    monkeypatch.setattr(api.app.state, "runtime", runtime, raising=False)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api.app), base_url="https://test", headers=AUTH
    ) as client:
        yield client, runtime
