"""Settings for optimizer runs, and the application with an in-memory job store."""

import asyncio
import json
import socket
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import mlflow
import pytest
from support.jobs import AUTH, FERNET_KEY, FakeStorage, MemoryOptStore

from fleet_rlm import (
    api,
    db,
    llm,
)
from fleet_rlm.config import Settings
from fleet_rlm.http import optimizations as optimization_routes


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    for name, desc in (
        ("data-analysis", "Analyze tabular CSV data"),
        ("charts", "Render matplotlib visualizations"),
    ):
        skill_dir = skills_dir / name
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: {desc}\n---\nUse {name}.\n",
            encoding="utf-8",
        )
    return Settings(
        _env_file=None,
        database_url=(
            "postgresql+psycopg://user:password@ep-prod-pooler.region.aws.neon.tech/fleet"
            "?sslmode=require"
        ),
        database_direct_url=(
            "postgresql+psycopg://user:password@ep-prod.region.aws.neon.tech/fleet?sslmode=require"
        ),
        daytona_api_key="offline",
        daytona_image="offline",
        llm_model="openai/gpt-4o-mini",
        sub_llm_model="openai/gpt-4o-mini",
        llm_api_key="offline",
        mlflow_tracking_uri=None,
        skills_dir=skills_dir,
    )


def _fake_dns_public(host: str, port: int, **_kwargs):
    """Deterministic DNS stub returning public IPs for test hostnames without network."""
    lower = host.lower().rstrip(".")
    if lower in {"127.0.0.1", "localhost"}:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]
    if lower == "169.254.169.254":
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", port))]
    if lower.startswith("10.") or lower.startswith("192.168."):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (lower, port))]
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]


@pytest.fixture
async def opt_app(monkeypatch, tmp_path):
    eval_dir = tmp_path / "eval_datasets"
    eval_dir.mkdir()
    (eval_dir / "skills.jsonl").write_text(
        json.dumps(
            {
                "task": "Analyze the CSV file",
                "needs_skill": True,
                "expected_skill": "table",
                "split": "train",
                "lineage": "csv-1",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (eval_dir / "memory.jsonl").write_text(
        json.dumps(
            {
                "task": "Remember currency EUR",
                "answer": "Noted",
                "worth_saving": True,
                "action": "insert",
                "scope": "global",
                "split": "train",
                "lineage": "cur-1",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (eval_dir / "rlm.jsonl").write_text(
        json.dumps(
            {
                "task": "Count rows",
                "answer": "42",
                "verifier": {"type": "exact", "expected": "42"},
                "split": "train",
                "lineage": "cnt-1",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    skills_dir = tmp_path / "skills"
    (skills_dir / "table").mkdir(parents=True)
    (skills_dir / "table" / "SKILL.md").write_text(
        "---\nname: table\ndescription: Analyze CSV tables\n---\nUse pandas.\n",
        encoding="utf-8",
    )

    cache_dir = tmp_path / "artifact_cache"
    settings = Settings(
        _env_file=None,
        database_url="postgresql://primaryuser:primarysecret@primary-host/neondb",
        database_direct_url="postgresql://primaryuser:primarysecret@primary-host/neondb",
        optimization_database_url="postgresql://optuser:optsecret@opt-branch-host/neondb",
        daytona_api_key="dtn_host_secret_key_1234",
        daytona_image="offline",
        s3_access_key_id="s3-key-secret",
        s3_secret_access_key="s3-secret-secret",
        llm_model="openai/gpt-4o-mini",
        sub_llm_model="openai/gpt-4o-mini",
        llm_api_key="sk-workspace-secret-1234567890",
        credentials_encryption_key=FERNET_KEY,
        mlflow_tracking_uri="http://127.0.0.1:5001",
        api_bearer_token="opt-token",
        provider_admin_token="opt-token",
        skills_dir=skills_dir,
        eval_datasets_dir=eval_dir,
        artifact_cache_dir=cache_dir,
    )

    mem_store = MemoryOptStore()
    storage = FakeStorage()
    optimization_routes._cached_summary.cache_clear()

    @asynccontextmanager
    async def get_db_session():
        class MiniDb:
            async def get(self, model, identity):
                if model is db.OptimizationJob:
                    return mem_store.jobs.get(identity)
                return None

        yield MiniDb()

    session_factory = lambda: get_db_session()  # noqa: E731

    @asynccontextmanager
    async def daytona_ctx(_settings):
        yield SimpleNamespace(v2=SimpleNamespace())

    monkeypatch.setattr(llm.endpoints.socket, "getaddrinfo", _fake_dns_public)
    monkeypatch.setattr(api, "Settings", lambda: settings)
    monkeypatch.setattr(api, "ObjectStorage", lambda _s: storage)
    monkeypatch.setattr(api, "make_daytona_client", daytona_ctx)
    monkeypatch.setattr(db, "load_overview_data", mem_store.load_overview)
    monkeypatch.setattr(
        db, "create_db", lambda _s: (SimpleNamespace(dispose=AsyncMock()), session_factory)
    )
    monkeypatch.setattr(db, "check_schema_revision", AsyncMock())
    monkeypatch.setattr(db, "reap_stale_runs", AsyncMock(return_value=0))
    monkeypatch.setattr(db, "get_workspace_settings_overrides", mem_store.get_overrides)
    monkeypatch.setattr(db, "update_workspace_settings_overrides", mem_store.update_overrides)
    monkeypatch.setattr(db, "reset_workspace_settings_overrides", mem_store.reset_overrides)
    monkeypatch.setattr(db, "list_llm_providers", mem_store.list_providers)
    monkeypatch.setattr(db, "list_installed_skills", AsyncMock(return_value=[]))
    monkeypatch.setattr(db, "get_llm_provider", mem_store.get_provider)
    monkeypatch.setattr(db, "create_llm_provider", mem_store.create_provider)
    monkeypatch.setattr(db, "update_llm_provider", mem_store.update_provider)
    monkeypatch.setattr(db, "delete_llm_provider", mem_store.delete_provider)
    monkeypatch.setattr(db, "create_optimization_dataset", mem_store.create_dataset)
    monkeypatch.setattr(db, "list_optimization_datasets", mem_store.list_datasets)
    monkeypatch.setattr(db, "get_optimization_dataset", mem_store.get_dataset)
    monkeypatch.setattr(db, "get_optimization_dataset_by_name", mem_store.get_dataset_by_name)
    monkeypatch.setattr(db, "finish_optimization_dataset_deletion", mem_store.finish_delete_dataset)
    monkeypatch.setattr(db, "begin_optimization_dataset_deletion", mem_store.delete_dataset)
    monkeypatch.setattr(db, "create_optimization_job", mem_store.create_job)
    monkeypatch.setattr(db, "update_optimization_job_progress", mem_store.update_progress)
    monkeypatch.setattr(db, "finish_optimization_job", mem_store.finish_job)
    monkeypatch.setattr(db, "request_optimization_job_cancel", mem_store.request_cancel)
    monkeypatch.setattr(db, "reap_stale_optimization_jobs", mem_store.reap_stale)
    monkeypatch.setattr(db, "list_optimization_jobs", mem_store.list_jobs)
    monkeypatch.setattr(db, "get_optimization_job", mem_store.get_job)
    monkeypatch.setattr(db, "promote_optimization_artifact", mem_store.promote)
    monkeypatch.setattr(db, "rollback_optimization_target", mem_store.rollback)
    monkeypatch.setattr(db, "list_active_optimization_promotions", mem_store.list_active_promotions)
    monkeypatch.setattr(mlflow, "set_tracking_uri", lambda _u: None)
    monkeypatch.setattr("fleet_rlm.tracing._experiment_id", lambda *_: "7")
    monkeypatch.setattr(mlflow.tracing, "set_destination", lambda *_: None)
    monkeypatch.setattr(mlflow.dspy, "autolog", lambda *_a, **_k: None)

    async with api.lifespan(api.app):
        async with asyncio.timeout(2):
            while api.app.state.runtime.mlflow_optimization_experiment_id is None:
                await asyncio.sleep(0.001)
        transport = httpx.ASGITransport(app=api.app)
        async with httpx.AsyncClient(
            transport=transport, base_url="https://test", headers=AUTH
        ) as client:
            yield SimpleNamespace(
                client=client,
                store=mem_store,
                storage=storage,
                settings=settings,
            )
