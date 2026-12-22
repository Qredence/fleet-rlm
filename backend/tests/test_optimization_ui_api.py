"""Tests for the Optimization Control Plane REST, SSE, provider registry, and runner."""

import asyncio
import hashlib
import importlib
import json
import logging
import os
import socket
from contextlib import asynccontextmanager, nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import dspy
import httpx
import mlflow
import pytest
import uvicorn
from cryptography.fernet import Fernet
from pydantic import SecretStr, ValidationError

from fleet_rlm import api, datasets, db, llm, opt_runner, optimize
from fleet_rlm import memory as memories_api
from fleet_rlm import rlm as workspace_rlm
from fleet_rlm.config import Settings
from fleet_rlm.http import models as http_models
from fleet_rlm.http import optimizations as optimization_routes
from fleet_rlm.opt_spec import OPTIMIZATION_TARGETS, OptimizationTarget
from fleet_rlm.optimize.datasets import load_rlm_dataset, load_skills_dataset
from fleet_rlm.runtime import Runtime
from fleet_rlm.skills import SkillRegistry, build_skill_selector
from fleet_rlm.storage import ObjectStorage, StorageError

_AUTH = {"Authorization": "Bearer opt-token"}
_FERNET_KEY = Fernet.generate_key().decode("ascii")


def _valid_memory_jsonl() -> bytes:
    rows = [
        {
            "task": "Remember timezone UTC",
            "worth_saving": True,
            "action": "insert",
            "scope": "global",
            "lineage": "tz-1",
            "split": "train",
        },
        {
            "task": "Hello there",
            "worth_saving": False,
            "action": "skip",
            "scope": "session",
            "lineage": "greet-1",
            "split": "holdout",
        },
    ]
    return ("\n".join(json.dumps(r) for r in rows) + "\n").encode("utf-8")


class MemoryOptStore:
    """In-memory DB adapter mimicking Postgres optimization & LLM provider tables."""

    def __init__(self) -> None:
        self.datasets: dict[UUID, db.OptimizationDataset] = {}
        self.jobs: dict[UUID, db.OptimizationJob] = {}
        self.promotions: list[db.OptimizationPromotion] = []
        self.providers: dict[UUID, db.LLMProvider] = {}
        self.overrides: dict[str, object] = {}
        self._promo_seq = 0

    async def get_overrides(self, _sessionmaker) -> dict[str, object]:
        return dict(self.overrides)

    async def update_overrides(
        self, _sessionmaker, changes: dict[str, object]
    ) -> dict[str, object]:
        for field, value in changes.items():
            if field in db.providers._WORKSPACE_MODEL_ROLES:
                provider_id = db.model_provider_id(value)
                if provider_id is not None and provider_id not in self.providers:
                    raise db.OptimizationConflictError("The selected provider no longer exists")
        for k, v in changes.items():
            if v is None:
                self.overrides.pop(k, None)
            else:
                self.overrides[k] = v
        return dict(self.overrides)

    async def reset_overrides(self, _sessionmaker) -> dict[str, object]:
        self.overrides.clear()
        return {}

    # --- LLM Providers ---

    async def list_providers(self, _sessionmaker) -> list[db.LLMProvider]:
        return sorted(self.providers.values(), key=lambda p: (p.name, p.id))

    async def get_provider(self, _sessionmaker, provider_id: UUID) -> db.LLMProvider | None:
        return self.providers.get(provider_id)

    async def create_provider(self, _sessionmaker, **kwargs) -> db.LLMProvider:
        if any(p.name == kwargs["name"] for p in self.providers.values()):
            raise db.OptimizationConflictError(
                f"An LLM provider named '{kwargs['name']}' already exists"
            )
        now = datetime.now(UTC)
        provider = db.LLMProvider(
            id=uuid4(),
            name=kwargs["name"],
            dialect=kwargs["dialect"],
            api_mode=kwargs.get("api_mode", "auto"),
            base_url=kwargs.get("base_url"),
            api_key_ciphertext=kwargs.get("api_key_ciphertext"),
            api_key_hint=kwargs.get("api_key_hint"),
            default_model=kwargs.get("default_model"),
            cached_models_json=kwargs.get("cached_models_json"),
            last_tested_at=kwargs.get("last_tested_at"),
            created_at=now,
            updated_at=now,
        )
        self.providers[provider.id] = provider
        return provider

    async def update_provider(
        self, _sessionmaker, provider_id: UUID, **kwargs
    ) -> db.LLMProvider | None:
        provider = self.providers.get(provider_id)
        if provider is None:
            return None
        expected = kwargs.pop("expected_updated_at", None)
        if expected is not None and expected != provider.updated_at:
            raise db.OptimizationConflictError("Provider changed during the request; retry")
        new_name = kwargs.get("name")
        if "name" in kwargs and any(
            p.id != provider_id and p.name == new_name for p in self.providers.values()
        ):
            raise db.OptimizationConflictError(f"An LLM provider named '{new_name}' already exists")
        for key, value in kwargs.items():
            setattr(provider, key, value)
        provider.updated_at = datetime.now(UTC)
        return provider

    async def delete_provider(self, _sessionmaker, provider_id: UUID) -> db.LLMProvider | None:
        provider = self.providers.get(provider_id)
        if provider is None:
            return None
        db.providers._guard_workspace_provider_removal(self.overrides, provider_id)
        if any(p.active and p.decision_provider_id == provider_id for p in self.promotions):
            raise db.OptimizationConflictError(
                "LLM provider is currently referenced by an active optimization promotion"
            )
        pid_str = str(provider_id)
        for job in self.jobs.values():
            if job.status in {"queued", "running"} and (
                job.decision_provider_id == provider_id
                or db.providers._config_references_provider(job.config_json, pid_str)
            ):
                raise db.OptimizationConflictError(
                    "LLM provider is currently in use by an active optimization job"
                )
        return self.providers.pop(provider_id)

    # --- Datasets ---

    async def create_dataset(self, _sessionmaker, **kwargs) -> db.OptimizationDataset:
        for existing in self.datasets.values():
            if existing.name == kwargs["name"]:
                raise RuntimeError("duplicate")
        ds = db.OptimizationDataset(
            id=kwargs.get("dataset_id") or uuid4(),
            name=kwargs["name"],
            target=kwargs["target"],
            object_key=kwargs["object_key"],
            sha256=kwargs["sha256"],
            size_bytes=kwargs["size_bytes"],
            row_count=kwargs["row_count"],
            summary_json=kwargs["summary_json"],
            created_at=datetime.now(UTC),
        )
        self.datasets[ds.id] = ds
        return ds

    async def list_datasets(self, _sessionmaker) -> list[db.OptimizationDataset]:
        return sorted(self.datasets.values(), key=lambda d: d.created_at, reverse=True)

    async def get_dataset(self, _sessionmaker, dataset_id: UUID) -> db.OptimizationDataset | None:
        return self.datasets.get(dataset_id)

    async def get_dataset_by_name(self, _sessionmaker, name: str) -> db.OptimizationDataset | None:
        return next((d for d in self.datasets.values() if d.name == name), None)

    async def delete_dataset(
        self, _sessionmaker, dataset_id: UUID
    ) -> db.OptimizationDataset | None:
        ds = self.datasets.get(dataset_id)
        if ds is None:
            return None
        for job in self.jobs.values():
            if job.dataset_id == dataset_id and job.status in {"queued", "running"}:
                raise db.OptimizationConflictError("Dataset is currently in use by an active job")
        ds.summary_json = {**ds.summary_json, "deletion_pending": True}
        return ds

    async def finish_delete_dataset(self, _sessionmaker, dataset_id):
        self.datasets.pop(dataset_id, None)

    # --- Jobs ---

    async def create_job(self, _sessionmaker, **kwargs) -> db.OptimizationJob:
        for existing in self.jobs.values():
            if existing.target == kwargs["target"] and existing.status in {"queued", "running"}:
                raise db.OptimizationJobBusyError(
                    f"Target '{kwargs['target']}' already has an active optimization job"
                )
        now = datetime.now(UTC)
        job = db.OptimizationJob(
            id=uuid4(),
            target=kwargs["target"],
            status="queued",
            stage="queued",
            dataset_source=kwargs["dataset_source"],
            dataset_name=kwargs["dataset_name"],
            dataset_id=kwargs["dataset_id"],
            decision_provider_id=kwargs.get("decision_provider_id"),
            config_json=kwargs["config_json"],
            progress_json={},
            log_tail="",
            cancel_requested=False,
            mlflow_experiment=kwargs["mlflow_experiment"],
            created_at=now,
            heartbeat_at=now,
        )
        self.jobs[job.id] = job
        return job

    async def update_progress(self, _sessionmaker, job_id: UUID, **kwargs) -> bool | None:
        job = self.jobs.get(job_id)
        if job is None or job.status not in {"queued", "running"}:
            return None
        for k, v in kwargs.items():
            if v is not None:
                setattr(job, k, v)
        job.heartbeat_at = datetime.now(UTC)
        return job.cancel_requested

    async def finish_job(self, _sessionmaker, job_id: UUID, **kwargs) -> db.OptimizationJob | None:
        job = self.jobs.get(job_id)
        if job is None or job.status not in {"queued", "running"}:
            return None
        for k, v in kwargs.items():
            if v is not None:
                setattr(job, k, v)
        now = datetime.now(UTC)
        job.heartbeat_at = now
        job.finished_at = now
        return job

    async def request_cancel(self, _sessionmaker, job_id: UUID) -> db.OptimizationJob | None:
        job = self.jobs.get(job_id)
        if job is None:
            return None
        if job.status in {"queued", "running"}:
            job.cancel_requested = True
            if job.status == "queued":
                job.stage = "cancelling"
        return job

    async def reap_stale(self, _sessionmaker, timeout_seconds: int) -> int:
        cutoff = datetime.now(UTC) - timedelta(seconds=timeout_seconds)
        count = 0
        for job in self.jobs.values():
            ref = job.heartbeat_at or job.started_at or job.created_at
            if job.status in {"queued", "running"} and ref < cutoff:
                job.status = "failed"
                job.stage = "failed"
                job.error = "Optimization job timed out or worker restarted"
                job.finished_at = datetime.now(UTC)
                count += 1
        return count

    async def list_jobs(self, _sessionmaker, *, target=None, status=None, limit=50):
        rows = [
            j
            for j in self.jobs.values()
            if (target is None or j.target == target) and (status is None or j.status == status)
        ]
        rows.sort(key=lambda j: (j.created_at, j.id), reverse=True)
        return rows[:limit]

    async def get_job(self, _sessionmaker, job_id: UUID) -> db.OptimizationJob | None:
        return self.jobs.get(job_id)

    # --- Promotions & Overview ---

    async def promote(self, _sessionmaker, **kwargs) -> db.OptimizationPromotion:
        if kwargs["target"] == "rlm":
            incumbent = kwargs["rlm_incumbent"]
            active = next((p for p in self.promotions if p.target == "rlm" and p.active), None)
            db.optimization._check_rlm_promotion_identity(active, incumbent)
            if active is None and incumbent != kwargs["rlm_fallback"]:
                raise db.StaleRlmIncumbentError("The serving RLM changed")
        for p in self.promotions:
            if p.target == kwargs["target"] and p.active:
                p.active = False
                p.rolled_back_at = datetime.now(UTC)
        self._promo_seq += 1
        promo = db.OptimizationPromotion(
            id=uuid4(),
            target=kwargs["target"],
            job_id=kwargs["job_id"],
            artifact_object_key=kwargs["artifact_object_key"],
            artifact_sha256=kwargs["artifact_sha256"],
            artifact_size_bytes=kwargs["artifact_size_bytes"],
            resolved_decision_model=kwargs.get("resolved_decision_model"),
            decision_provider_id=kwargs.get("decision_provider_id"),
            active=True,
            promoted_at=datetime.now(UTC) + timedelta(seconds=self._promo_seq),
        )
        self.promotions.append(promo)
        return promo

    def _eligible_promotion(self, promo: db.OptimizationPromotion) -> bool:
        if promo.target not in {"skills", "memory"}:
            return True
        provider = (
            self.providers.get(promo.decision_provider_id) if promo.decision_provider_id else None
        )
        return (
            provider is not None
            and bool(
                llm.normalize_decision_model(
                    promo.resolved_decision_model, dialect=provider.dialect
                )
            )
            and not llm.is_floating_decision_model(
                promo.resolved_decision_model, dialect=provider.dialect
            )
        )

    async def rollback(
        self, _sessionmaker, target: str, *, mode: str = "previous"
    ) -> db.OptimizationPromotion | None:
        active = next((p for p in self.promotions if p.target == target and p.active), None)
        if active is None:
            return None
        active.active = False
        active.rolled_back_at = datetime.now(UTC)
        if mode != "previous":
            return None
        older = [
            p
            for p in self.promotions
            if p.target == target
            and not p.active
            and (p.promoted_at, p.id) < (active.promoted_at, active.id)
            and self._eligible_promotion(p)
        ]
        if not older:
            return None
        older.sort(key=lambda p: (p.promoted_at, p.id), reverse=True)
        prev = older[0]
        prev.active = True
        prev.rolled_back_at = None
        return prev

    async def list_active_promotions(self, _sessionmaker) -> dict[str, db.OptimizationPromotion]:
        return {p.target: p for p in self.promotions if p.active}

    async def load_overview(self, _sessionmaker) -> db.OverviewData:
        targets: dict[OptimizationTarget, db.OverviewTargetData] = {}
        active_map = {p.target: p for p in self.promotions if p.active}
        for target in OPTIMIZATION_TARGETS:
            active_promo = active_map.get(target)
            prev_promo: db.OptimizationPromotion | None = None
            if active_promo is not None:
                older = [
                    p
                    for p in self.promotions
                    if p.target == target
                    and not p.active
                    and (p.promoted_at, p.id) < (active_promo.promoted_at, active_promo.id)
                    and self._eligible_promotion(p)
                ]
                older.sort(key=lambda p: (p.promoted_at, p.id), reverse=True)
                prev_promo = older[0] if older else None
            t_jobs = sorted(
                (j for j in self.jobs.values() if j.target == target),
                key=lambda j: (j.created_at, j.id),
                reverse=True,
            )
            active_job = next((j for j in t_jobs if j.status in {"queued", "running"}), None)
            latest_job = t_jobs[0] if t_jobs else None
            targets[target] = db.OverviewTargetData(
                target=target,
                active_promotion=active_promo,
                previous_promotion=prev_promo,
                latest_job=latest_job,
                latest_scored_job=next(
                    (
                        j
                        for j in t_jobs
                        if j.status == "completed" and j.optimized_score is not None
                    ),
                    None,
                ),
                active_job=active_job,
            )
        provider_names = {p.id: p.name for p in self.providers.values()}
        return db.OverviewData(
            workspace_overrides=dict(self.overrides),
            targets=targets,
            jobs_by_id=dict(self.jobs),
            provider_names=provider_names,
        )


class FakeStorage:
    optimization_artifact_key = staticmethod(ObjectStorage.optimization_artifact_key)
    optimization_dataset_key = staticmethod(ObjectStorage.optimization_dataset_key)

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.put_calls: int = 0
        self.download_calls: int = 0
        self.delete_calls: int = 0

    def close(self) -> None:
        pass

    async def put_object(self, key: str, path: Path) -> tuple[str, int]:
        self.put_calls += 1
        raw = path.read_bytes()
        self.objects[key] = raw
        return hashlib.sha256(raw).hexdigest(), len(raw)

    async def download(self, key: str, path: Path, *, sha256: str, size: int) -> None:
        self.download_calls += 1
        raw = self.objects[key]
        assert hashlib.sha256(raw).hexdigest() == sha256
        assert len(raw) == size
        path.write_bytes(raw)

    async def delete_object(self, key: str) -> None:
        self.delete_calls += 1
        self.objects.pop(key, None)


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
        credentials_encryption_key=_FERNET_KEY,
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
            transport=transport, base_url="https://test", headers=_AUTH
        ) as client:
            yield SimpleNamespace(
                client=client,
                store=mem_store,
                storage=storage,
                settings=settings,
            )


def _swap_runtime_settings(new_settings: Settings, **extra: str | None) -> Runtime:
    current: Runtime = api.app.state.runtime
    replacement = replace(current, settings=new_settings, **extra)
    api.app.state.runtime = replacement
    return replacement


def test_alembic_0008_migration_structure() -> None:
    mod = importlib.import_module("fleet_rlm")
    alembic_path = (
        Path(mod.__file__).resolve().parents[2]
        / "alembic"
        / "versions"
        / "0008_optimization_jobs.py"
    )
    spec = importlib.util.spec_from_file_location("m0008", alembic_path)
    assert spec and spec.loader
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    assert m.revision == "0008_optimization_jobs"
    assert m.down_revision == "0007_turn_lessons"


@pytest.mark.parametrize(
    ("override", "message"),
    [
        (
            {"input_files": {"note.txt": {"encoding": "base64", "data": "bad!"}}},
            "input_files.note.txt: Only base64 data",
        ),
        ({"input_files": {"note.txt": 123}}, "input_files.note.txt: must be text"),
        ({"input_files": {"note.txt": "\ud800"}}, "input_files.note.txt: 'utf-8' codec"),
        ({"max_expected_actions": True}, "max_expected_actions: Input should be a valid integer"),
        ({"verifier": {"type": []}}, "verifier: Input tag"),
        ({"answer": None}, "nonempty string"),
        ({"answer": 123, "verifier": {"type": "exact"}}, "must be a string"),
        ({"prior_turns": 0}, "prior_turns: Input should be a valid list"),
        ({"split": "test"}, "split: Input should be 'train', 'val' or 'holdout'"),
        ({"lineage": " "}, "nonempty string"),
    ],
)
async def test_rlm_dataset_upload_and_cli_reject_the_same_row(
    opt_app, tmp_path: Path, override: dict, message: str
) -> None:
    payload = (
        "\n"
        + "\n".join(json.dumps({"task": "Read", "answer": "Done", **override}) for _ in range(3))
    ).encode()
    path = tmp_path / "invalid.jsonl"
    path.write_bytes(payload)

    result = await opt_app.client.post(
        "/api/optimizations/datasets",
        data={"target": "rlm"},
        files={"file": (path.name, payload, "application/x-ndjson")},
    )

    assert result.status_code == 422
    assert result.json()["detail"].startswith("Line 2:")
    assert message in result.json()["detail"]
    assert opt_app.storage.put_calls == 0
    assert not opt_app.store.datasets
    with pytest.raises(datasets.DatasetValidationError, match=rf":2:.*{message}"):
        load_rlm_dataset(path)


async def test_rlm_dataset_upload_and_cli_preserve_valid_fixtures_and_splits(
    opt_app, tmp_path: Path
) -> None:
    payload = (
        "\n"
        + "\n".join(
            json.dumps(
                {
                    "task": "Read",
                    "answer": "Done",
                    "split": f" {split} ",
                    "lineage": f" family-{split} ",
                    "input_files": {
                        "note.txt": "héllo",
                        "binary.bin": {"encoding": "base64", "data": "AP8="},
                    },
                }
            )
            for split in ("train", "val", "holdout")
        )
    ).encode()
    path = tmp_path / "valid.jsonl"
    path.write_bytes(payload)
    result = await opt_app.client.post(
        "/api/optimizations/datasets",
        data={"target": "rlm"},
        files={"file": (path.name, payload, "application/x-ndjson")},
    )
    assert result.status_code == 201, result.text
    assert opt_app.storage.put_calls == 1
    examples = load_rlm_dataset(path)
    assert [(ex.case_id, ex.split, ex.lineage) for ex in examples] == [
        (f"row-{index}", split, f"family-{split}")
        for index, split in enumerate(("train", "val", "holdout"), 1)
    ]
    assert all(
        ex.input_files == {"note.txt": "héllo".encode(), "binary.bin": bytes((0, 255))}
        for ex in examples
    )


async def test_malformed_verifier_uploads_but_stops_a_run(opt_app, tmp_path: Path) -> None:
    row = {"task": "Read", "verifier": {"type": "rubric", "required_facts": "one fact"}}
    payload = "\n".join([json.dumps(row)] * 3).encode()
    path = tmp_path / "rubric.jsonl"
    path.write_bytes(payload)
    result = await opt_app.client.post(
        "/api/optimizations/datasets",
        data={"target": "rlm"},
        files={"file": (path.name, payload, "application/x-ndjson")},
    )
    assert result.status_code == 201, result.text
    problem = ":1: verifier: rubric.required_facts: Input should be a valid list"
    with pytest.raises(datasets.DatasetValidationError, match=problem):
        load_rlm_dataset(path)


def test_verifiers_read_loosely_typed_checks() -> None:
    verifier = datasets.parse_verifier(
        {
            "type": "artifact",
            "artifacts": {"report.md": True, "total.json": {"text_contains": [42], "typo": 1}},
            "answer_verifier": {
                "type": "fact_checklist",
                "required_patterns": ["EUR", ["Q1", 2026]],
                "max_words": "50",
            },
        }
    )
    assert verifier == datasets.ArtifactVerifier(
        type="artifact",
        artifacts={
            "report.md": datasets.ArtifactCheck(),
            "total.json": datasets.ArtifactCheck(text_contains=["42"]),
        },
        answer_verifier=datasets.FactChecklistVerifier(
            type="fact_checklist", required_patterns=[["EUR"], ["Q1", "2026"]], max_words=50
        ),
    )


def test_skill_dataset_primary_type_and_unavailable_exclusions():
    catalog = {"table": ("table", None), "web-research": ("web-research", "disabled")}
    row = {
        "task": "Read",
        "expected_skill": " @table ",
        "forbidden_skills": [" @web-research "],
    }
    labels = datasets.SkillRow.model_validate(row).labels(catalog, location="Line 1")
    assert labels == ("table", [], [], ["web-research"])
    row["expected_skill"] = ["table"]
    with pytest.raises(ValidationError, match="must be a nonempty string"):
        datasets.SkillRow.model_validate(row)


async def test_skill_dataset_upload_and_cli_agree_on_leading_pins(opt_app, tmp_path: Path):
    runtime = api.app.state.runtime
    bundled = SkillRegistry.load(Path(__file__).resolve().parents[1] / "skills")
    registry = SkillRegistry((*runtime.skills.skills, bundled.pin_names()["xlsx"]))
    api.app.state.runtime = replace(runtime, skills=registry)
    path = tmp_path / "leading-pins.jsonl"
    row = {"task": "@xlsx Inspect the workbook"}
    unpinned = {"task": "Describe what @xlsx can do"}

    async def upload(first_row):
        payload = "\n".join(map(json.dumps, (first_row, unpinned))).encode()
        path.write_bytes(payload)
        return await opt_app.client.post(
            "/api/optimizations/datasets",
            data={"target": "skills"},
            files={"file": (path.name, payload, "application/x-ndjson")},
        )

    rejected = await upload({**row, "forbidden_skills": ["xlsx"]})
    assert rejected.status_code == 422
    assert rejected.json()["detail"] == "Line 1: expected and forbidden skills overlap"
    assert opt_app.storage.put_calls == 0
    with pytest.raises(datasets.DatasetValidationError, match="expected and forbidden"):
        load_skills_dataset(path, registry, settings=opt_app.settings)

    accepted = await upload(row)
    assert accepted.status_code == 201, accepted.text
    metadata = accepted.json()
    assert metadata["summary_json"]["positive_count"] == 1
    assert metadata["summary_json"]["negative_count"] == 1
    preview = await opt_app.client.get(f"/api/optimizations/datasets/{metadata['id']}/preview")
    assert preview.status_code == 200 and preview.json()["rows"] == [row, unpinned]
    examples = load_skills_dataset(path, registry, settings=opt_app.settings)
    assert [example.expected_skills for example in examples] == [["xlsx"], []]
    assert examples[0].pinned_skills == ["xlsx"]

    updated_labels = registry.label_names(opt_app.settings)
    assert "spreadsheet-audit" not in updated_labels
    without_xlsx = dict(updated_labels)
    del without_xlsx["xlsx"]
    for labels, count in ((without_xlsx, 0), (updated_labels, 1)):
        summary = optimization_routes._summarize_builtin("skills", "builtin:skills", path, labels)
        assert summary is not None and summary.summary_json["positive_count"] == count


def test_builtin_dataset_summary_skips_non_regular_files(tmp_path: Path) -> None:
    fifo = tmp_path / "skills.jsonl"
    os.mkfifo(fifo)
    # Reading a FIFO would block the dataset list, so it is treated as missing.
    with pytest.raises(FileNotFoundError):
        optimization_routes._summarize_builtin("skills", "builtin:skills", fifo, {})


async def test_verifier_only_rlm_answers_match_upload_and_cli(opt_app, tmp_path: Path) -> None:
    common = {"task": " Return OK ", "verifier": {"type": "exact", "expected": "OK"}}
    rows = [
        {**common, "answer": None},
        {**common},
        {**common, "answer": "OK", "prior_turns": [{"user": "before", "assistant": "after"}]},
    ]
    payload = "\n".join(map(json.dumps, rows)).encode()
    path = tmp_path / "verifier.jsonl"
    path.write_bytes(payload)
    result = await opt_app.client.post(
        "/api/optimizations/datasets",
        data={"target": "rlm"},
        files={"file": (path.name, payload, "application/x-ndjson")},
    )
    assert result.status_code == 201, result.text
    examples = load_rlm_dataset(path)
    assert [ex.answer for ex in examples] == ["", "", "OK"]
    assert all(ex.task == "Return OK" and ex.verifier == common["verifier"] for ex in examples)
    assert examples[-1].prior_turns == rows[-1]["prior_turns"]


async def test_dataset_storage_caching_and_guards(opt_app, monkeypatch) -> None:
    client = opt_app.client
    storage = opt_app.storage

    # Built-in discovery includes storage_backend='builtin' and caches by mtime+size
    listed = (await client.get("/api/optimizations/datasets")).json()
    assert [item["id"] for item in listed] == ["builtin:skills", "builtin:memory", "builtin:rlm"]
    assert all(item["storage_backend"] == "builtin" for item in listed)

    with monkeypatch.context() as unavailable:
        summarize = optimization_routes._summarize_builtin

        def without_web(target, *args):
            if target == "skills":
                raise datasets.DatasetValidationError("Web skill is unavailable")
            return summarize(target, *args)

        unavailable.setattr(optimization_routes, "_summarize_builtin", without_web)
        remaining = await client.get("/api/optimizations/datasets")
        assert [item["target"] for item in remaining.json()] == ["memory", "rlm"]

    with monkeypatch.context() as cache_patch:
        cache_patch.setattr(
            datasets,
            "validate_and_summarize_jsonl",
            lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should hit mtime+size cache")),
        )
        cached_list = (await client.get("/api/optimizations/datasets")).json()
        assert [item["id"] for item in cached_list] == [
            "builtin:skills",
            "builtin:memory",
            "builtin:rlm",
        ]

    preview = await client.get("/api/optimizations/datasets/builtin:skills/preview?limit=1")
    assert preview.status_code == 200
    assert preview.json()["dataset"]["storage_backend"] == "builtin"
    assert len(preview.json()["rows"]) == 1

    # Secret pattern rejection
    bad_secret = await client.post(
        "/api/optimizations/datasets",
        data={"target": "skills"},
        files={
            "file": (
                "leak.jsonl",
                b'{"task": "sk-secretsecretsecret12345", "needs_skill": false}\n'
                b'{"task": "hello", "needs_skill": false}\n',
                "text/plain",
            )
        },
    )
    assert bad_secret.status_code == 422

    conflicting_labels = await client.post(
        "/api/optimizations/datasets",
        data={"target": "skills"},
        files={
            "file": (
                "conflicting-skills.jsonl",
                b'{"task":"Work with the table","pinned_skills":["table"],'
                b'"forbidden_skills":["table"]}\n',
                "text/plain",
            )
        },
    )
    assert conflicting_labels.status_code == 422
    assert "expected and forbidden skills overlap" in conflicting_labels.json()["detail"]

    # Control characters in name rejected
    bad_name = await client.post(
        "/api/optimizations/datasets",
        data={"target": "memory", "name": "bad\x00name"},
        files={"file": ("mem.jsonl", _valid_memory_jsonl(), "application/x-ndjson")},
    )
    assert bad_name.status_code == 422

    # Unknown skill rejection
    bad_skill = await client.post(
        "/api/optimizations/datasets",
        data={"target": "skills"},
        files={
            "file": (
                "unknown.jsonl",
                b'{"task": "Run", "needs_skill": true, "expected_skill": "missing"}\n'
                b'{"task": "Hi", "needs_skill": false}\n',
                "text/plain",
            )
        },
    )
    assert bad_skill.status_code == 422

    # Valid Neon S3 upload + duplicate-before-write check + SHA cache hit + delete
    neon_resp = await client.post(
        "/api/optimizations/datasets",
        data={"target": "memory", "name": "custom-mem.jsonl", "storage_backend": "neon"},
        files={"file": ("custom-mem.jsonl", _valid_memory_jsonl(), "application/x-ndjson")},
    )
    assert neon_resp.status_code == 201, neon_resp.text
    neon_body = neon_resp.json()
    assert neon_body["storage_backend"] == "neon"
    assert storage.put_calls == 1
    assert len(storage.objects) == 1

    # Duplicate name fails with 409 BEFORE touching S3!
    dup_resp = await client.post(
        "/api/optimizations/datasets",
        data={"target": "memory", "name": "custom-mem.jsonl", "storage_backend": "neon"},
        files={"file": ("custom-mem.jsonl", _valid_memory_jsonl(), "application/x-ndjson")},
    )
    assert dup_resp.status_code == 409
    assert storage.put_calls == 1

    # Preview hits host SHA-256 cache warmed on upload (0 S3 downloads)
    ds_preview = await client.get(f"/api/optimizations/datasets/{neon_body['id']}/preview")
    assert ds_preview.status_code == 200
    assert ds_preview.json()["rows"][0]["task"] == "Remember timezone UTC"
    assert storage.download_calls == 0

    # Delete custom Neon dataset cleans S3
    deleted = await client.delete(f"/api/optimizations/datasets/{neon_body['id']}")
    assert deleted.status_code == 204
    assert len(storage.objects) == 0

    # Uploads take no other storage backend
    rejected = await client.post(
        "/api/optimizations/datasets",
        data={"target": "memory", "name": "other.jsonl", "storage_backend": "daytona_volume"},
        files={"file": ("other.jsonl", _valid_memory_jsonl(), "application/x-ndjson")},
    )
    assert rejected.status_code == 422
    assert storage.put_calls == 1

    # A cache miss downloads once, and the next preview reads the private host cache
    created = await client.post(
        "/api/optimizations/datasets",
        data={"target": "memory", "name": "evicted.jsonl"},
        files={"file": ("evicted.jsonl", _valid_memory_jsonl(), "application/x-ndjson")},
    )
    dataset_id, digest = created.json()["id"], created.json()["sha256"]
    cached_file = opt_app.settings.artifact_cache_dir / f"{digest}.jsonl"
    cached_file.unlink()
    for _ in range(2):
        preview = await client.get(f"/api/optimizations/datasets/{dataset_id}/preview")
        assert preview.status_code == 200
        assert storage.download_calls == 1
    assert cached_file.is_file()
    assert (opt_app.settings.artifact_cache_dir.stat().st_mode & 0o777) == 0o700

    # A failed delete stays pending, and retrying it cleans the object and its row
    with monkeypatch.context() as offline:
        offline.setattr(storage, "delete_object", AsyncMock(side_effect=StorageError("offline")))
        failed = await client.delete(f"/api/optimizations/datasets/{dataset_id}")
        assert failed.status_code == 503
        assert opt_app.store.datasets[UUID(dataset_id)].summary_json["deletion_pending"]
        preview = await client.get(f"/api/optimizations/datasets/{dataset_id}/preview")
        assert preview.status_code == 409
    retried = await client.delete(f"/api/optimizations/datasets/{dataset_id}")
    assert retried.status_code == 204
    assert not cached_file.exists()
    assert storage.objects == {}
    assert opt_app.store.datasets == {}

    # Cannot delete builtin
    del_builtin = await client.delete("/api/optimizations/datasets/builtin:skills")
    assert del_builtin.status_code == 400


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
    ("role", "status", "message"),
    [
        ({"model": "provider/invalid/model"}, 422, "Select a valid provider and model"),
        ({"model": "gpt-4.1", "reasoning_effort": "high"}, 422, "OpenAI provider and RLM role"),
        ({"provider": "missing"}, 404, "not found"),
        ({"provider": "openai", "model": " "}, 422, "model on provider 'openai' for sub_lm"),
        ({"provider": "broken", "model": "gpt-4.1"}, 400, "FLEET_CREDENTIALS_ENCRYPTION_KEY"),
        (
            {"provider": "gateway", "model": "gpt-4.1", "reasoning_effort": "high"},
            422,
            "requires an OpenAI provider",
        ),
    ],
)
async def test_job_refuses_an_unusable_role_model(opt_app, role, status, message) -> None:
    ids = {"missing": uuid4()}
    for name, dialect, ciphertext in (
        ("openai", "openai", None),
        ("broken", "openai", "not-a-token"),
        ("gateway", "openai_compatible", None),
    ):
        provider = await opt_app.store.create_provider(
            None, name=name, dialect=dialect, api_key_ciphertext=ciphertext
        )
        ids[name] = provider.id
    selection = {key: value for key, value in role.items() if key != "provider"}
    if "provider" in role:
        selection["provider_id"] = str(ids[role["provider"]])

    refused = await opt_app.client.post(
        "/api/optimizations/jobs",
        json={"target": "rlm", "dataset_id": "builtin:rlm", "sub_lm": selection},
    )

    assert refused.status_code == status, refused.text
    assert refused.json()["detail"].endswith(message)
    assert not opt_app.store.jobs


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
    _swap_runtime_settings(shared_settings)
    denied = await client.post(
        "/api/optimizations/providers", json={"name": "Denied", "dialect": "openai"}
    )
    assert denied.status_code == 403
    _swap_runtime_settings(opt_app.settings)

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
    _swap_runtime_settings(no_enc_settings)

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
    _swap_runtime_settings(opt_app.settings)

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

    async def fake_fetch(dialect, base_url, api_key=None, *, allow_private=False, timeout=8.0):
        observed_probe.update({"dialect": dialect, "base_url": base_url, "api_key": api_key})
        return [
            llm.ProviderModel(id="gpt-4.1", label="GPT-4.1", owned_by="openai"),
            llm.ProviderModel(id="gpt-4.1-mini", label="GPT-4.1 Mini"),
        ]

    monkeypatch.setattr(llm, "fetch_provider_models", fake_fetch)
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

    async def rotate_during_fetch(*args, **kwargs):
        await mem_store.update_provider(None, UUID(provider_id), default_model="updated")
        return []

    with monkeypatch.context() as racing:
        racing.setattr(llm, "fetch_provider_models", rotate_during_fetch)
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


@pytest.mark.parametrize(
    ("target", "dataset_id", "mode", "missing_builtin", "status", "source"),
    [
        ("rlm", None, None, False, 201, "builtin"),
        ("rlm", None, None, True, 201, "db"),
        ("rlm", "builtin:rlm", None, True, 404, None),
        ("skills", None, None, True, 422, None),
        ("rlm", "db", "direct_readonly", False, 422, None),
        ("skills", "", None, False, 404, None),
    ],
)
async def test_job_admission_selects_dataset_before_scheduling(
    opt_app, monkeypatch, target, dataset_id, mode, missing_builtin, status, source
) -> None:
    runtime = api.app.state.runtime
    builtin = opt_runner.builtin_dataset_path(runtime.settings, f"builtin:{target}")
    assert builtin is not None
    _, path = builtin
    if missing_builtin:
        path.unlink()
    supervise = AsyncMock()
    monkeypatch.setattr(opt_runner.admission, "supervise_optimization_job", supervise)

    result = await opt_app.client.post(
        "/api/optimizations/jobs",
        json={
            "target": target,
            "dataset_id": dataset_id,
            "branch_mode": mode,
            "allow_direct_opt_in": True,
            "max_metric_calls": 13,
        },
    )
    assert result.status_code == status, result.text
    if status != 201:
        assert not opt_app.store.jobs
        assert not runtime.optimization_tasks
        assert not runtime.optimization_cancel_events
        supervise.assert_not_called()
        return

    body = result.json()
    job_id = UUID(body["id"])
    await runtime.optimization_tasks[job_id]
    assert body["dataset_source"] == source
    assert body["config_json"]["max_metric_calls"] == 13
    assert body["config_json"]["branch_mode"] == ("configured_branch" if source == "db" else None)
    assert job_id in runtime.optimization_cancel_events
    assert supervise.call_args.args == (runtime, job_id)
    launch = supervise.call_args.kwargs
    assert launch["builtin_dataset_path"] == (path if source == "builtin" else None)
    assert launch["spec"].max_metric_calls == body["config_json"]["max_metric_calls"]
    assert launch["branch_mode"] == body["config_json"]["branch_mode"]


@pytest.mark.parametrize(
    ("phase", "selector"),
    [
        ("baseline", "default"),
        ("search", "default"),
        ("search", "action"),
    ],
)
async def test_challenge_development_jobs_preserve_holdout(
    opt_app, monkeypatch, tmp_path, phase, selector
) -> None:
    runtime = api.app.state.runtime
    dataset_id = "builtin:rlm:challenge-v1"
    builtin = opt_runner.builtin_dataset_path(runtime.settings, dataset_id)
    assert builtin is not None
    _, path = builtin
    path.parent.mkdir(parents=True, exist_ok=True)
    fixture = Path(__file__).resolve().parents[1] / "eval_datasets/challenge-v1/cases.jsonl"
    path.write_bytes(fixture.read_bytes())
    supervise = AsyncMock()
    monkeypatch.setattr(opt_runner.admission, "supervise_optimization_job", supervise)

    preview = await opt_app.client.get(f"/api/optimizations/datasets/{dataset_id}/preview")
    assert preview.status_code == 200
    assert preview.json()["dataset"]["row_count"] == 18
    assert len(preview.json()["rows"]) == 12
    assert {row["split"] for row in preview.json()["rows"]} == {"train", "val"}

    payload = {
        "target": "rlm",
        "dataset_id": dataset_id,
        "rlm_experiment": phase,
        "gepa_component_selector": selector,
        "num_threads": 8,
    }
    if phase == "search":
        payload["max_metric_calls"] = 6
    result = await opt_app.client.post("/api/optimizations/jobs", json=payload)
    assert result.status_code == 201, result.text
    job = result.json()
    await runtime.optimization_tasks[UUID(job["id"])]
    assert job["dataset_name"] == "Fleet Challenge v1"
    assert job["config_json"]["rlm_experiment"] == phase
    assert job["config_json"]["num_threads"] == 8
    assert (
        job["config_json"]["daytona_exec_timeout_seconds"]
        == runtime.settings.daytona_exec_timeout_seconds
    )
    launch = supervise.call_args.kwargs
    cmd = opt_runner.supervisor._worker_command(
        launch["spec"], tmp_path, launch["builtin_dataset_path"]
    )
    worker = optimize.cli._parse_optimization_args(cmd[3:])
    assert worker.rlm_experiment == phase
    assert worker.candidate is None
    assert worker.gepa_component_selector == selector
    assert worker.max_metric_calls == payload.get("max_metric_calls")
    assert worker.num_threads == 8


async def test_challenge_search_rejects_metric_budget_below_validation_size(
    opt_app, monkeypatch
) -> None:
    runtime = api.app.state.runtime
    supervise = AsyncMock()
    monkeypatch.setattr(opt_runner.admission, "supervise_optimization_job", supervise)

    response = await opt_app.client.post(
        "/api/optimizations/jobs",
        json={
            "target": "rlm",
            "dataset_id": datasets.CHALLENGE_DATASET_ID,
            "rlm_experiment": "search",
            "max_metric_calls": 5,
        },
    )

    assert response.status_code == 422
    assert "at least 6 metric calls" in response.json()["detail"]
    assert not opt_app.store.jobs
    assert not runtime.optimization_tasks
    supervise.assert_not_called()


async def test_comparison_worker_can_read_candidate_from_relative_cache(
    opt_app, monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    runtime = api.app.state.runtime
    runtime.artifact_cache_dir = Path("cache")
    digest = hashlib.sha256(b"{}").hexdigest()
    candidate = runtime.artifact_cache_dir / f"{digest}.json"
    candidate.parent.mkdir()
    candidate.write_text("{}", encoding="utf-8")
    incumbent = await opt_runner.artifacts.resolve_rlm_incumbent(runtime)
    config = opt_runner.admission._job_config_snapshot(
        opt_runner.JobRunSpec(target="rlm", rlm_experiment="search"),
        runtime.settings,
        "configured_branch",
    )
    search = SimpleNamespace(
        target="rlm",
        status="completed",
        dataset_name=datasets.CHALLENGE_DATASET_NAME,
        artifact_object_key="candidate.json",
        artifact_sha256=digest,
        artifact_size_bytes=2,
        config_json=config,
        report_json={
            "rlm_incumbent": incumbent.identity.model_dump(mode="json"),
            "evaluation_mode": "search",
            "provenance": {"search_binding": "a" * 64},
            "candidate_sha256": digest,
        },
    )
    monkeypatch.setattr(db, "get_optimization_job", AsyncMock(return_value=search))
    comparison_candidate, report = await opt_runner.admission._comparison_candidate(
        runtime,
        uuid4(),
        incumbent,
        config=config,
        dataset_name=search.dataset_name,
    )
    work_dir = tmp_path / "worker"
    work_dir.mkdir()
    cmd = opt_runner.supervisor._worker_command(
        opt_runner.JobRunSpec(
            target="rlm",
            rlm_experiment="compare",
            comparison_candidate=comparison_candidate,
            search_report=report,
        ),
        work_dir,
        dataset_arg=tmp_path / "cases.jsonl",
    )

    worker = optimize.cli._parse_optimization_args(cmd[3:])
    assert worker.rlm_experiment == "compare"
    worker_candidate = work_dir / worker.candidate
    assert worker_candidate.read_text(encoding="utf-8") == "{}"
    monkeypatch.setattr(
        opt_runner.admission, "materialize_artifact", AsyncMock(side_effect=StorageError)
    )
    with pytest.raises(opt_runner.JobAdmissionError, match="could not be retrieved or verified"):
        await opt_runner.admission._comparison_candidate(
            runtime,
            uuid4(),
            incumbent,
            config=config,
            dataset_name=search.dataset_name,
        )
    for field, changed in (
        ("daytona_exec_timeout_seconds", 999),
        ("disable_cache", False),
        ("models", {}),
        ("holdout_repeats", 99),
    ):
        with pytest.raises(opt_runner.JobAdmissionError, match=field):
            await opt_runner.admission._comparison_candidate(
                runtime,
                uuid4(),
                incumbent,
                config={**config, field: changed},
                dataset_name=search.dataset_name,
            )
    assert json.loads(worker.search_report.read_text()) == report


async def test_launch_security_guards_local_interpreter_primary_db_port_and_ssrf(opt_app) -> None:
    client = opt_app.client

    # local_interpreter=True rejected with 403 by default
    local_blocked = await client.post(
        "/api/optimizations/jobs",
        json={
            "target": "rlm",
            "branch_mode": "configured_branch",
            "local_interpreter": True,
        },
    )
    assert local_blocked.status_code == 403

    # Custom URL matching primary with explicit :5432 and trailing DNS dot is blocked!
    for primary_variant in (
        "postgresql://primary-host/neondb",
        "postgresql://primary-host:5432/neondb",
        "postgresql://PRIMARY-HOST.:5432/neondb/",
    ):
        resp = await client.post(
            "/api/optimizations/jobs",
            json={
                "target": "skills",
                "branch_mode": "custom_branch",
                "custom_database_url": primary_variant,
            },
        )
        assert resp.status_code == 422, primary_variant

    # Custom DB URL SSRF (cloud metadata / loopback when allow_private=False) rejected with 422
    for ssrf_db in (
        "postgresql://user:pass@169.254.169.254/neondb",
        "postgresql://user:pass@127.0.0.1:5432/neondb",
    ):
        resp = await client.post(
            "/api/optimizations/jobs",
            json={
                "target": "skills",
                "branch_mode": "custom_branch",
                "custom_database_url": ssrf_db,
            },
        )
        assert resp.status_code == 422, ssrf_db

    # Direct mode without opt-in fails
    resp2 = await client.post(
        "/api/optimizations/jobs",
        json={"target": "skills", "branch_mode": "direct_readonly", "allow_direct_opt_in": False},
    )
    assert resp2.status_code == 422


async def test_credentials_file_allowlisted_env_scrubbing_and_stale_reap_before_409(
    opt_app, monkeypatch, tmp_path
) -> None:
    client = opt_app.client
    mem_store = opt_app.store

    # Put sensitive host vars in os.environ to prove subprocess env allowlist NEVER leaks them!
    monkeypatch.setenv("FLEET_API_BEARER_TOKEN", "host-bearer-super-secret")
    monkeypatch.setenv("FLEET_NEON_API_KEY", "napi_host_neon_super_secret")
    monkeypatch.setenv("FLEET_S3_ACCESS_KEY_ID", "host-s3-key-secret")
    monkeypatch.setenv("FLEET_S3_SECRET_ACCESS_KEY", "host-s3-secret-value")
    monkeypatch.setenv("FLEET_CREDENTIALS_ENCRYPTION_KEY", _FERNET_KEY)
    monkeypatch.setenv("DAYTONA_V2_API_URL", "https://legacy-v2.daytona.invalid")
    monkeypatch.setenv("DAYTONA_API_KEY", "dtn_ambient_secret_key")

    runtime = api.app.state.runtime
    monkeypatch.setattr(
        api.app.state,
        "runtime",
        replace(
            runtime,
            settings=runtime.settings.model_copy(
                update={"artifact_scan_max_entries": 123, "artifact_scan_max_bytes": 456}
            ),
        ),
    )
    # Configure workspace tuning overrides to verify propagation into subprocess env
    await client.patch(
        "/api/settings",
        json={"rlm_max_iters": 11, "history_max_turns": 4, "daytona_exec_timeout_seconds": 77},
    )

    # Create a custom LLM provider for reflection_lm
    prov_resp = await client.post(
        "/api/optimizations/providers",
        json={
            "name": "Reflection OpenAI",
            "dialect": "openai_compatible",
            "base_url": "https://reflect.example.com/v1",
            "api_key": "sk-proj-reflectkey9876543210",
            "default_model": "gpt-4.1",
        },
    )
    assert prov_resp.status_code == 201
    prov_id = prov_resp.json()["id"]
    workspace_models = await client.patch(
        "/api/settings",
        json={
            "llm_model": f"provider/{prov_id}/gpt-4.1-mini",
            "sub_llm_model": f"provider/{prov_id}/gpt-4.1-nano",
        },
    )
    assert workspace_models.status_code == 200

    # Seed a STALE active RLM job (heartbeat 20m ago) -> must be reaped before 409!
    stale_id = uuid4()
    old_ts = datetime.now(UTC) - timedelta(minutes=20)
    mem_store.jobs[stale_id] = db.OptimizationJob(
        id=stale_id,
        target="rlm",
        status="running",
        stage="gepa",
        dataset_source="builtin",
        dataset_name="rlm.jsonl",
        created_at=old_ts,
        started_at=old_ts,
        heartbeat_at=old_ts,
    )

    captured: dict[str, object] = {}

    async def fake_exec(*cmd, **kwargs):
        assert cmd[3] == "--job-file" and len(cmd) == 5
        job_file = Path(cmd[4])
        assert job_file.stat().st_mode & 0o777 == 0o600
        assert "test-provider-key" not in job_file.read_text()
        worker = optimize.cli._parse_optimization_args(cmd[3:])
        assert worker.database_url is None and worker.database_url_file is None
        assert not (Path(kwargs["cwd"]) / "database.url").exists()
        cred_file, incumbent_path = worker.credentials_file, worker.incumbent_file
        out_path, prog_path, rep_path = worker.output, worker.progress_file, worker.report_file

        captured["cred_file"] = cred_file
        captured["cred_file_mode"] = cred_file.stat().st_mode & 0o777
        captured["incumbent_file_mode"] = incumbent_path.stat().st_mode & 0o777
        incumbent = json.loads(incumbent_path.read_text(encoding="utf-8"))
        captured["incumbent_identity"] = incumbent["identity"]
        captured["cred_file_json"] = json.loads(cred_file.read_text(encoding="utf-8"))
        captured["env"] = dict(kwargs["env"])

        prog_path.write_text(
            json.dumps(
                {
                    "stage": "gepa",
                    "label": "Running with sk-proj-reflectkey9876543210",
                    "completed": 1,
                    "total": 4,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        out_path.write_text('{"stub": true}', encoding="utf-8")
        rep_path.write_text(
            json.dumps(
                {
                    "target": "rlm",
                    "saved": True,
                    "baseline_score": 60.0,
                    "optimized_score": 82.5,
                    "train_size": 10,
                    "val_size": 5,
                    "holdout_size": 5,
                    "mlflow_run_id": "run-rlm-1",
                    "report": {
                        "eligible": True,
                        "saved": True,
                        "rlm_incumbent": incumbent["identity"],
                        "candidate_sha256": hashlib.sha256(out_path.read_bytes()).hexdigest(),
                        "holdout_evidence": {"complete": True},
                        "debug_note": "leaked sk-proj-reflectkey9876543210 and primarysecret",
                    },
                }
            ),
            encoding="utf-8",
        )

        class FakeProc:
            returncode = None

            def __init__(self):
                self.stdout = asyncio.StreamReader(limit=1024)
                self.stdout.feed_data(b"x" * 5000 + b"sk-proj-reflectkey9876543210\n")
                self.stdout.feed_data(
                    b"connecting postgresql://optuser:optsecret@opt-branch-host/neondb\n"
                )
                self.stdout.feed_data(b"provider key sk-proj-reflectkey9876543210\n")
                self.stdout.feed_eof()

            async def wait(self):
                await asyncio.sleep(0.6)
                self.returncode = 0
                return 0

            def terminate(self):
                self.returncode = 130

            def kill(self):
                self.returncode = -9

        return FakeProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    started = await client.post(
        "/api/optimizations/jobs",
        json={
            "target": "rlm",
            "dataset_id": "builtin:rlm",
            "branch_mode": "configured_branch",
            "reflection_lm_config": {"provider_id": prov_id, "model": "gpt-4.1"},
        },
    )
    assert started.status_code == 201, started.text
    job_id = started.json()["id"]

    # Stale job was reaped automatically!
    assert mem_store.jobs[stale_id].status == "failed"

    # Non-secret provenance in config_json (no api_key!)
    cfg = started.json()["config_json"]
    expected_roles = {
        "root_lm": "gpt-4.1-mini",
        "sub_lm": "gpt-4.1-nano",
        "reflection_lm": "gpt-4.1",
        "judge_lm": "gpt-4.1-mini",
    }
    assert {role: entry["model"] for role, entry in cfg["models"].items()} == expected_roles
    assert all(entry["provider_id"] == prov_id for entry in cfg["models"].values())
    assert "api_key" not in json.dumps(cfg)
    assert "reflectkey" not in json.dumps(cfg)

    # Consume SSE until completion
    sse = await client.get(f"/api/optimizations/jobs/{job_id}/events")
    assert sse.status_code == 200
    events = [
        line.removeprefix("event: ") for line in sse.text.splitlines() if line.startswith("event: ")
    ]
    assert events[0] == "snapshot" and events[-1] == "done"
    assert set(events[1:-1]) <= {"update"}
    assert "[DONE]" not in sse.text

    # Verify 0600 private files & deletion in finally:
    assert captured["cred_file_mode"] == 0o600
    assert captured["incumbent_file_mode"] == 0o600
    assert captured["incumbent_identity"] == cfg["rlm_incumbent"]
    assert cfg["rlm_incumbent"]["source"] == "default"
    creds = captured["cred_file_json"]
    assert isinstance(creds, dict)
    assert {role: entry["model"] for role, entry in creds.items()} == expected_roles
    assert all(entry["api_key"] == "sk-proj-reflectkey9876543210" for entry in creds.values())
    assert all(entry["base_url"] == "https://reflect.example.com/v1" for entry in creds.values())
    assert creds["reflection_lm"]["api_key"] == "sk-proj-reflectkey9876543210"
    assert creds["reflection_lm"]["base_url"] == "https://reflect.example.com/v1"
    assert creds["reflection_lm"]["dialect"] == "openai_compatible"
    assert creds["reflection_lm"]["api_mode"] == "chat"
    assert not Path(captured["cred_file"]).exists()  # type: ignore[arg-type]

    # Verify allowlisted subprocess env
    env = captured["env"]
    assert isinstance(env, dict)
    for forbidden in (
        "FLEET_API_BEARER_TOKEN",
        "FLEET_NEON_API_KEY",
        "FLEET_S3_ACCESS_KEY_ID",
        "FLEET_S3_SECRET_ACCESS_KEY",
        "FLEET_CREDENTIALS_ENCRYPTION_KEY",
        "DAYTONA_API_SERVICE_KEY",
        "DAYTONA_V2_API_URL",
        "DAYTONA_API_KEY",
    ):
        assert forbidden not in env
    assert "FLEET_DATABASE_URL" not in env
    assert "FLEET_DATABASE_DIRECT_URL" not in env
    # RLM non-local run receives real FLEET_DAYTONA_API_KEY + workspace tuning overrides
    assert env["FLEET_DAYTONA_API_KEY"] == "dtn_host_secret_key_1234"
    assert env["FLEET_RLM_MAX_ITERS"] == "11"
    assert env["FLEET_HISTORY_MAX_TURNS"] == "4"
    assert env["FLEET_DAYTONA_EXEC_TIMEOUT_SECONDS"] == "77"
    assert env["FLEET_ARTIFACT_MAX_FILES"] == str(runtime.settings.artifact_max_files)
    assert env["FLEET_ARTIFACT_SCAN_MAX_ENTRIES"] == "123"
    assert env["FLEET_ARTIFACT_SCAN_MAX_BYTES"] == "456"

    # Verify recursive scrubbing of progress_json, report_json, and log_tail
    detail = (await client.get(f"/api/optimizations/jobs/{job_id}")).json()
    dumped = json.dumps(detail)
    assert "reflectkey" not in dumped
    assert "optsecret" not in dumped
    assert "primarysecret" not in dumped
    assert "[Oversized log line omitted]" in detail["log_tail"]
    assert "[REDACTED]" in detail["log_tail"]
    assert "[REDACTED]" in detail["report_json"]["debug_note"]


async def test_single_sigterm_cancel_and_pre_spawn_cancel(opt_app, monkeypatch) -> None:
    client = opt_app.client
    mem_store = opt_app.store

    # 1. Running job: cancel endpoint sets flag+event; ONLY monitor_loop sends SIGTERM once!
    terminate_calls = 0
    proc_started = asyncio.Event()
    term_sent = asyncio.Event()
    heartbeat_after_term = asyncio.Event()
    wait_for_graceful_exit = True

    async def heartbeat(sessionmaker, job_id, **kwargs):
        cancelled = await mem_store.update_progress(sessionmaker, job_id, **kwargs)
        if cancelled is not None and wait_for_graceful_exit and term_sent.is_set():
            heartbeat_after_term.set()
        return cancelled

    monkeypatch.setattr(db, "update_optimization_job_progress", heartbeat)

    async def fake_long_exec(*_cmd, **_kwargs):
        class SlowProc:
            def __init__(self):
                self.returncode: int | None = None
                self.stdout = self
                self._done = asyncio.Event()

            async def readuntil(self, separator):
                await self._done.wait()
                raise asyncio.IncompleteReadError(b"", None)

            async def wait(self):
                await self._done.wait()
                return self.returncode

            def terminate(self):
                nonlocal terminate_calls
                terminate_calls += 1
                term_sent.set()
                if not wait_for_graceful_exit:
                    self.exit(130)

            def exit(self, returncode):
                self.returncode = returncode
                self._done.set()

            def kill(self):
                self.exit(-9)

        proc_started.set()
        return SlowProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_long_exec)

    launched = await client.post(
        "/api/optimizations/jobs",
        json={"target": "skills", "branch_mode": "configured_branch"},
    )
    assert launched.status_code == 201
    job_id = launched.json()["id"]
    await asyncio.wait_for(proc_started.wait(), timeout=2.0)

    # Call cancel twice rapidly -> still single SIGTERM!
    cancel1 = await client.post(f"/api/optimizations/jobs/{job_id}/cancel")
    cancel2 = await client.post(f"/api/optimizations/jobs/{job_id}/cancel")
    assert cancel1.status_code == 200
    assert cancel2.status_code == 200
    assert cancel1.json()["cancel_requested"] is True

    runtime = api.app.state.runtime
    await asyncio.wait_for(heartbeat_after_term.wait(), timeout=2.0)
    runtime.optimization_procs[UUID(job_id)].exit(130)
    wait_for_graceful_exit = False
    task = runtime.optimization_tasks.get(UUID(job_id))
    if task is not None:
        await asyncio.wait_for(task, timeout=2.0)

    assert terminate_calls == 1
    assert mem_store.jobs[UUID(job_id)].status == "cancelled"

    proc_started.clear()
    reaped = await client.post(
        "/api/optimizations/jobs",
        json={"target": "skills", "branch_mode": "configured_branch"},
    )
    reaped.raise_for_status()
    await asyncio.wait_for(proc_started.wait(), timeout=2.0)
    reaped_id = UUID(reaped.json()["id"])
    runtime = api.app.state.runtime
    reaped_task = runtime.optimization_tasks[reaped_id]
    reaped_job = mem_store.jobs[reaped_id]
    reaped_job.heartbeat_at = datetime.now(UTC) - timedelta(hours=1)
    assert await mem_store.reap_stale(runtime.sessionmaker, 300) == 1
    await asyncio.wait_for(reaped_task, timeout=2.0)
    assert terminate_calls == 2
    assert reaped_job.status == "failed"
    assert reaped_job.error == "Optimization job timed out or worker restarted"

    proc_started.clear()
    shutdown_job = await client.post(
        "/api/optimizations/jobs",
        json={"target": "skills", "branch_mode": "configured_branch"},
    )
    shutdown_job.raise_for_status()
    shutdown_id = UUID(shutdown_job.json()["id"])
    await asyncio.wait_for(proc_started.wait(), timeout=2.0)
    runtime = api.app.state.runtime

    async def serve_app(scope, receive, send):
        if scope["type"] != "lifespan":
            await api.app(scope, receive, send)
            return
        # The fixture owns startup. Exercise the production cleanup from Uvicorn's shutdown phase.
        assert (await receive())["type"] == "lifespan.startup"
        await send({"type": "lifespan.startup.complete"})
        assert (await receive())["type"] == "lifespan.shutdown"
        await opt_runner.shutdown_optimization_runtime(runtime)
        await send({"type": "lifespan.shutdown.complete"})

    server = uvicorn.Server(
        uvicorn.Config(
            serve_app, lifespan="on", timeout_graceful_shutdown=1, log_config=None, access_log=False
        )
    )
    monkeypatch.setattr(server, "capture_signals", nullcontext)
    with socket.create_server(("127.0.0.1", 0)) as listener:
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(4):
                while not server.started:
                    await asyncio.sleep(0.01)
                async with (
                    httpx.AsyncClient(base_url=origin, trust_env=False, headers=_AUTH) as network,
                    network.stream(
                        "GET", f"/api/optimizations/jobs/{shutdown_id}/events"
                    ) as stream,
                ):
                    stream.raise_for_status()
                    async for line in stream.aiter_lines():
                        if line == "event: snapshot":
                            break
                    assert not runtime.shutdown_event.is_set()
                    server.should_exit = True
                    await asyncio.shield(serving)
        finally:
            server.should_exit = True
            await asyncio.wait_for(serving, timeout=4)
    assert runtime.shutdown_event.is_set()
    assert mem_store.jobs[shutdown_id].status == "cancelled"
    assert terminate_calls == 3
    assert not runtime.optimization_tasks and not runtime.optimization_procs
    assert not runtime.optimization_cancel_events

    # 2. Pre-spawn cancellation: cancel requested BEFORE supervisor starts -> no branch/subprocess!
    branch_spy = AsyncMock(return_value=("br-should-not-run", "postgresql://u:p@h/db"))
    exec_spy = AsyncMock()
    monkeypatch.setattr(opt_runner.supervisor, "create_ephemeral_neon_branch", branch_spy)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", exec_spy)

    pre_job_id = uuid4()
    mem_store.jobs[pre_job_id] = db.OptimizationJob(
        id=pre_job_id,
        target="memory",
        status="queued",
        stage="cancelling",
        dataset_source="builtin",
        dataset_name="memory.jsonl",
        cancel_requested=True,
        created_at=datetime.now(UTC),
    )
    await opt_runner.supervise_optimization_job(
        api.app.state.runtime,
        pre_job_id,
        spec=opt_runner.JobRunSpec(target="memory"),
        branch_mode="auto_neon",
        effective=opt_app.settings,
        builtin_dataset_path=opt_app.settings.eval_datasets_dir / "memory.jsonl",
        custom_dataset=None,
        db_url=opt_app.settings.database_direct_url,
    )
    branch_spy.assert_not_awaited()
    exec_spy.assert_not_awaited()
    assert mem_store.jobs[pre_job_id].status == "cancelled"


@pytest.mark.parametrize("reap_at", ["provision", "spawn", "upload", "commit", "already_committed"])
async def test_optimization_ownership_checks_around_artifact_publication(
    opt_app, monkeypatch, reap_at
) -> None:
    mem_store = opt_app.store
    storage = opt_app.storage
    runtime = api.app.state.runtime
    branch = AsyncMock()
    monkeypatch.setattr(opt_runner.supervisor, "create_ephemeral_neon_branch", branch)

    async def reap(job):
        job.heartbeat_at = datetime.now(UTC) - timedelta(hours=1)
        assert await mem_store.reap_stale(runtime.sessionmaker, 300) == 1

    async def update_progress(sessionmaker, job_id, **progress):
        job = mem_store.jobs[job_id]
        if (reap_at == "provision" and progress.get("stage") == "provisioning_branch") or (
            reap_at == "spawn" and progress.get("stage") is None and job.stage == "starting"
        ):
            await reap(job)
        return await mem_store.update_progress(sessionmaker, job_id, **progress)

    class FinishedProc:
        stdout = None
        returncode = 0

        async def wait(self):
            return self.returncode

    async def spawn(*cmd, **_kwargs):
        output = optimize.cli._parse_optimization_args(cmd[3:]).output
        output.write_bytes(b'{"saved": true}')
        if reap_at == "upload":
            await reap(next(iter(mem_store.jobs.values())))
        return FinishedProc()

    store_object = storage.put_object

    async def put_object(key, path):
        digest, size = await store_object(key, path)
        job = next(iter(mem_store.jobs.values()))
        if reap_at == "already_committed":
            await mem_store.finish_job(
                runtime.sessionmaker, job.id, status="completed", artifact_object_key=key
            )
        else:
            assert reap_at == "commit"
            await reap(job)
        return digest, size

    monkeypatch.setattr(db, "update_optimization_job_progress", update_progress)
    spawn_spy = AsyncMock(side_effect=spawn)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn_spy)
    monkeypatch.setattr(storage, "put_object", put_object)

    if reap_at == "provision":
        job = await mem_store.create_job(
            runtime.sessionmaker,
            target="memory",
            dataset_source="builtin",
            dataset_name="memory.jsonl",
            dataset_id=None,
            config_json={},
            mlflow_experiment="fixture",
        )
        await opt_runner.supervise_optimization_job(
            runtime,
            job.id,
            spec=opt_runner.JobRunSpec(target="memory"),
            branch_mode="auto_neon",
            effective=opt_app.settings,
            builtin_dataset_path=opt_app.settings.eval_datasets_dir / "memory.jsonl",
            custom_dataset=None,
            db_url=opt_app.settings.database_direct_url,
        )
    else:
        launched = await opt_app.client.post(
            "/api/optimizations/jobs",
            json={"target": "memory", "branch_mode": "configured_branch"},
        )
        launched.raise_for_status()
        job_id = UUID(launched.json()["id"])
        job = mem_store.jobs[job_id]
        if task := runtime.optimization_tasks.get(job_id):
            await asyncio.wait_for(task, timeout=2.0)

    branch.assert_not_awaited()
    assert spawn_spy.await_count == int(reap_at not in {"provision", "spawn"})
    assert storage.put_calls == int(reap_at in {"commit", "already_committed"})
    assert storage.delete_calls == int(reap_at == "commit")
    if reap_at == "already_committed":
        assert job.status == "completed"
        assert list(storage.objects) == [job.artifact_object_key]
    else:
        assert job.status == "failed"
        assert job.error == "Optimization job timed out or worker restarted"
        assert job.artifact_object_key is None
        assert not storage.objects


async def test_rlm_api_promotes_only_with_current_complete_incumbent_evidence(
    opt_app, monkeypatch, tmp_path
) -> None:
    store = opt_app.store
    runtime = api.app.state.runtime
    admitted = {}

    async def record_admission(_runtime, job_id, *, incumbent, **_kwargs):
        admitted[job_id] = incumbent

    monkeypatch.setattr(opt_runner.admission, "supervise_optimization_job", record_admission)

    async def complete(instruction: str, *, eligible: bool = True):
        response = await opt_app.client.post(
            "/api/optimizations/jobs",
            json={"target": "rlm", "branch_mode": "configured_branch", "force": not eligible},
        )
        assert response.status_code == 201, response.text
        job_id = UUID(response.json()["id"])
        await runtime.optimization_tasks[job_id]
        incumbent = admitted[job_id]
        program = workspace_rlm.build_program(
            runtime.settings, [], sub_lm=runtime.sub_lm, optimized_state=incumbent.state
        )
        signature = program.generate_action.signature
        program.generate_action.signature = signature.append_instructions(instruction)
        path = tmp_path / f"{job_id}.json"
        program.save(path)
        key = opt_app.storage.optimization_artifact_key(job_id, "rlm")
        digest, size = await opt_app.storage.put_object(key, path)
        await store.finish_job(
            runtime.sessionmaker,
            job_id,
            status="completed",
            stage="completed",
            saved=True,
            artifact_object_key=key,
            artifact_sha256=digest,
            artifact_size_bytes=size,
            report_json={
                "rlm_incumbent": incumbent.identity.model_dump(mode="json"),
                "eligible": eligible,
                "verified_ground_truth": True,
                "evaluation_mode": "qualify",
                "holdout_evidence": {"complete": True},
                "candidate_sha256": digest,
            },
        )
        return store.jobs[job_id]

    async def promote(job, *, confirm=False):
        return await opt_app.client.post(
            f"/api/optimizations/jobs/{job.id}/promote",
            json={"confirm_non_qualifying": confirm},
        )

    first = await complete("First incumbent improvement")
    competing = await complete("Earlier experiment", eligible=False)
    assert first.config_json["rlm_incumbent"]["source"] == "default"
    assert first.config_json["rlm_incumbent"] == competing.config_json["rlm_incumbent"]

    async def blocked_reason(job):
        detail = await opt_app.client.get(f"/api/optimizations/jobs/{job.id}")
        assert detail.status_code == 200, detail.text
        return detail.json()["promotion_blocked_reason"]

    complete_row = (first.config_json, first.report_json)
    incumbent = first.config_json["rlm_incumbent"]
    for config, report, saved, message in (
        ({"rlm_incumbent": None}, {}, True, "lacks an incumbent snapshot"),
        ({}, {"rlm_incumbent": {**incumbent, "state_sha256": "0" * 64}}, True, "complete evidence"),
        ({}, {"holdout_evidence": {"complete": False}}, True, "complete evidence"),
        ({}, {"holdout_evidence": None}, True, "complete evidence"),
        ({}, {"candidate_sha256": "0" * 64}, True, "complete evidence"),
        ({}, {}, False, "complete evidence"),
        ({}, {"verified_ground_truth": False}, True, "verified qualification evidence"),
        ({}, {"evaluation_mode": "search"}, True, "verified qualification evidence"),
    ):
        first.config_json = {**complete_row[0], **config}
        first.report_json = {**complete_row[1], **report}
        first.saved = saved
        rejected = await promote(first, confirm=True)
        assert rejected.status_code == 409 and message in rejected.json()["detail"]
        assert await blocked_reason(first) == rejected.json()["detail"]
    first.config_json, first.report_json = complete_row
    first.saved = True
    assert await blocked_reason(first) is None
    # Failing the quality gate needs confirmation. It does not block promotion.
    assert await blocked_reason(competing) is None

    unconfirmed = await promote(competing)
    assert unconfirmed.status_code == 409 and "confirm_non_qualifying" in unconfirmed.text
    promoted = await promote(first)
    assert promoted.status_code == 200 and promoted.json()["activation_mode"] == "qualified"
    stale = await promote(competing, confirm=True)
    assert stale.status_code == 409 and "serving RLM changed" in stale.text

    next_job = await complete("Fresh experiment", eligible=False)
    assert next_job.config_json["rlm_incumbent"]["promotion_id"] == promoted.json()["id"]
    snapshot = admitted[next_job.id]
    assert (
        "First incumbent improvement"
        in snapshot.state["generate_action"]["signature"]["instructions"]
    )
    experimental = await promote(next_job, confirm=True)
    assert experimental.status_code == 200, experimental.text
    assert experimental.json()["activation_mode"] == "experimental"


@pytest.mark.parametrize(
    ("changes", "status_code", "message"),
    [
        ({"target": "skill_revision"}, 400, "cannot be promoted"),
        ({"target": "skill_revision", "status": "running"}, 400, "cannot be promoted"),
        ({"status": "queued"}, 409, "Wait for the run"),
        ({"status": "running"}, 409, "Wait for the run"),
        ({"status": "failed"}, 409, "Re-run this evaluation"),
        ({"status": "cancelled"}, 409, "Re-run this evaluation"),
        ({"artifact_object_key": None}, 409, "No artifact was saved"),
        ({"artifact_sha256": None}, 409, "No artifact was saved"),
        ({"artifact_size_bytes": None}, 409, "No artifact was saved"),
        ({"decision_provider_id": None}, 422, "registered decision provider"),
        (
            {"decision_provider_id": uuid4(), "resolved_decision_model": None},
            422,
            "exact decision",
        ),
        (
            {"decision_provider_id": uuid4(), "resolved_decision_model": "   "},
            422,
            "exact decision",
        ),
        (
            {"decision_provider_id": uuid4(), "resolved_decision_model": "jev-latest"},
            422,
            "exact decision",
        ),
        (
            {"decision_provider_id": uuid4(), "resolved_decision_model": "typesafe:jev-preview"},
            422,
            "exact decision",
        ),
    ],
)
async def test_job_detail_reports_the_reason_promotion_rejects(
    opt_app, changes, status_code, message
) -> None:
    job = db.OptimizationJob(
        **{
            "id": uuid4(),
            "target": "memory",
            "config_json": {},
            "progress_json": {},
            "cancel_requested": False,
            "status": "completed",
            "stage": "completed",
            "dataset_source": "builtin",
            "saved": True,
            "artifact_object_key": "optimizations/artifacts/blocked/memory.json",
            "artifact_sha256": "0" * 64,
            "artifact_size_bytes": 2,
            "report_json": {"eligible": True},
            "log_tail": "",
            "created_at": datetime.now(UTC),
            **changes,
        }
    )
    opt_app.store.jobs[job.id] = job
    url = f"/api/optimizations/jobs/{job.id}"
    rejected = await opt_app.client.post(f"{url}/promote", json={"confirm_non_qualifying": True})
    assert rejected.status_code == status_code, rejected.text
    reason = rejected.json()["detail"]
    assert message in reason
    assert (await opt_app.client.get(url)).json()["promotion_blocked_reason"] == reason


async def test_promote_force_guard_per_target_reanchor_pinning_and_rollback(
    opt_app, monkeypatch, tmp_path, caplog
) -> None:
    client = opt_app.client
    mem_store = opt_app.store
    storage = opt_app.storage

    # Build valid MemoryGate and SkillSelector artifacts
    gate = dspy.Predict(memories_api.MemoryGate)
    gate_tmp = tmp_path / "gate_seed.json"
    gate.save(gate_tmp)
    gate_bytes = gate_tmp.read_bytes()
    gate_sha = hashlib.sha256(gate_bytes).hexdigest()

    selector = SkillRegistry.load(opt_app.settings.skills_dir).available_skills(opt_app.settings)
    skills_model = "typesafe:jev-1.14.0"
    calibration = build_skill_selector(selector).calibration(skills_model)
    calibration.thresholds["table"].threshold = 0.83
    sel_tmp = tmp_path / "sel_seed.json"
    sel_tmp.write_text(calibration.model_dump_json())
    sel_bytes = sel_tmp.read_bytes()
    sel_sha = hashlib.sha256(sel_bytes).hexdigest()

    # 1. --force ReAnchor run with eligible=False requires confirm_non_qualifying=True
    forced_id = uuid4()
    forced_key = "optimizations/artifacts/forced/memory.json"
    storage.objects[forced_key] = gate_bytes
    mem_store.jobs[forced_id] = db.OptimizationJob(
        id=forced_id,
        target="memory",
        config_json={},
        progress_json={},
        cancel_requested=False,
        status="completed",
        stage="completed",
        dataset_source="builtin",
        dataset_name="memory.jsonl",
        saved=True,
        baseline_score=0.70,
        optimized_score=0.71,
        artifact_object_key=forced_key,
        artifact_sha256=gate_sha,
        artifact_size_bytes=len(gate_bytes),
        report_json={"eligible": False, "saved": True},
        created_at=datetime.now(UTC),
    )
    unpinned_blocked = await client.post(
        f"/api/optimizations/jobs/{forced_id}/promote",
        json={"confirm_non_qualifying": True, "pin_decision_model": False},
    )
    assert unpinned_blocked.status_code == 422
    assert "registered decision provider" in unpinned_blocked.json()["detail"]

    # 2. Per-target ReAnchor pinning: skills uses Provider A, memory uses Provider B,
    #    and NEITHER clobbers workspace_settings.decision_model!
    prov_a = (
        await client.post(
            "/api/optimizations/providers",
            json={
                "name": "Skills Provider A",
                "dialect": "typesafe",
                "base_url": "https://skills-a.example.com/v1",
                "api_key": "ts_providerakey1111111111",
                "default_model": "jev-1.14.0",
            },
        )
    ).json()
    prov_b = (
        await client.post(
            "/api/optimizations/providers",
            json={
                "name": "Memory Provider B",
                "dialect": "typesafe",
                "base_url": "https://api.typesafe.ai",
                "api_key": "ts_providerbkey2222222222",
                "default_model": "jev-1.15.0",
            },
        )
    ).json()

    skills_job_id = uuid4()
    skills_key = "optimizations/artifacts/skills-a/skills.json"
    storage.objects[skills_key] = sel_bytes
    skills_job = mem_store.jobs[skills_job_id] = db.OptimizationJob(
        id=skills_job_id,
        target="skills",
        config_json={},
        progress_json={},
        cancel_requested=False,
        status="completed",
        stage="completed",
        dataset_source="builtin",
        dataset_name="skills.jsonl",
        saved=True,
        baseline_score=0.72,
        optimized_score=0.91,
        artifact_object_key=skills_key,
        artifact_sha256=sel_sha,
        artifact_size_bytes=len(sel_bytes),
        decision_provider_id=UUID(prov_a["id"]),
        resolved_decision_model=skills_model,
        report_json={"eligible": True, "saved": True},
        created_at=datetime.now(UTC),
    )

    mem_job_id = uuid4()
    mem_key = "optimizations/artifacts/mem-b/memory.json"
    storage.objects[mem_key] = gate_bytes
    mem_store.jobs[mem_job_id] = db.OptimizationJob(
        id=mem_job_id,
        target="memory",
        config_json={},
        progress_json={},
        cancel_requested=False,
        status="completed",
        stage="completed",
        dataset_source="builtin",
        dataset_name="memory.jsonl",
        saved=True,
        baseline_score=0.75,
        optimized_score=0.93,
        artifact_object_key=mem_key,
        artifact_sha256=gate_sha,
        artifact_size_bytes=len(gate_bytes),
        decision_provider_id=UUID(prov_b["id"]),
        resolved_decision_model="typesafe:jev-1.15.0",
        report_json={"eligible": True, "saved": True},
        created_at=datetime.now(UTC),
    )

    forced = mem_store.jobs[forced_id]
    forced.decision_provider_id = UUID(prov_b["id"])
    forced.resolved_decision_model = "typesafe:jev-1.15.0"
    blocked = await client.post(
        f"/api/optimizations/jobs/{forced_id}/promote",
        json={"confirm_non_qualifying": False},
    )
    assert blocked.status_code == 409
    unpinned_memory = await client.post(
        f"/api/optimizations/jobs/{forced_id}/promote",
        json={"confirm_non_qualifying": True, "pin_decision_model": False},
    )
    assert unpinned_memory.status_code == 422
    assert "pinned decision model and provider" in unpinned_memory.json()["detail"]
    allowed = await client.post(
        f"/api/optimizations/jobs/{forced_id}/promote",
        json={"confirm_non_qualifying": True},
    )
    assert allowed.status_code == 200
    skills_promotion_url = f"/api/optimizations/jobs/{skills_job_id}/promote"
    downloads = storage.download_calls
    unpinned = await client.post(skills_promotion_url, json={"pin_decision_model": False})
    assert unpinned.status_code == 422
    assert "pinned decision model" in unpinned.json()["detail"]
    assert storage.download_calls == downloads

    for model, error in (
        (None, "exact decision model snapshot"),
        ("typesafe:jev-latest", "exact decision model snapshot"),
        ("typesafe:jev-1.15.0", "does not match the evaluated model"),
    ):
        skills_job.resolved_decision_model = model
        incompatible = await client.post(skills_promotion_url, json={})
        assert incompatible.status_code == 422
        assert error in incompatible.json()["detail"]
    assert all(promotion.target != "skills" for promotion in mem_store.promotions)
    skills_job.resolved_decision_model = skills_model

    p_skills = await client.post(skills_promotion_url, json={})
    assert p_skills.status_code == 200, p_skills.text
    assert p_skills.json()["resolved_decision_model"] == skills_model
    assert p_skills.json()["decision_provider_id"] == prov_a["id"]
    assert p_skills.json()["decision_provider_name"] == "Skills Provider A"
    assert p_skills.json()["optimized_score"] == 0.91
    assert p_skills.json()["baseline_score"] == 0.72

    p_mem = await client.post(f"/api/optimizations/jobs/{mem_job_id}/promote", json={})
    assert p_mem.status_code == 200, p_mem.text
    assert p_mem.json()["decision_provider_id"] == prov_b["id"]
    assert p_mem.json()["decision_provider_name"] == "Memory Provider B"

    # Global workspace_settings.decision_model was NEVER mutated!
    assert "decision_model" not in mem_store.overrides

    # resolve_active_artifacts builds distinct LMs for skills and memory independently!
    built_calls: list[tuple[str, str, str, str | None, str | None]] = []
    real_build_lm = llm.build_dspy_lm

    def spy_build_lm(dialect, api_mode, model, api_key=None, base_url=None, **kwargs):
        built_calls.append((dialect, api_mode, model, api_key, base_url))
        return real_build_lm(dialect, api_mode, model, api_key, base_url, **kwargs)

    monkeypatch.setattr(llm, "build_dspy_lm", spy_build_lm)
    active = await opt_runner.resolve_active_artifacts(api.app.state.runtime, opt_app.settings)
    assert active.settings.skill_selector_path is not None
    assert active.settings.memory_gate_path is not None
    assert active.skills_decision_lm is not None
    assert active.memory_decision_lm is not None
    assert active.skills_decision_lm is not active.memory_decision_lm
    router = build_skill_selector(
        selector, active.settings.skill_selector_path, decision_model=skills_model
    )
    assert active.skills_decision_lm.model == skills_model
    assert router.threshold_parameters()["table"]["threshold"] == 0.83
    assert (
        "typesafe",
        "auto",
        skills_model,
        "ts_providerakey1111111111",
        "https://skills-a.example.com/v1",
    ) in built_calls
    assert (
        "typesafe",
        "auto",
        "typesafe:jev-1.15.0",
        "ts_providerbkey2222222222",
        "https://api.typesafe.ai",
    ) in built_calls

    # 3. Rollback history stepping cleanly backward across P3 -> P2 -> P1 -> default!
    mem_job_3 = uuid4()
    mem_key_3 = "optimizations/artifacts/mem-3/memory.json"
    storage.objects[mem_key_3] = gate_bytes
    mem_store.jobs[mem_job_3] = db.OptimizationJob(
        id=mem_job_3,
        target="memory",
        config_json={},
        progress_json={},
        cancel_requested=False,
        status="completed",
        stage="completed",
        dataset_source="builtin",
        dataset_name="memory.jsonl",
        saved=True,
        baseline_score=0.80,
        optimized_score=0.95,
        decision_provider_id=UUID(prov_b["id"]),
        resolved_decision_model="typesafe:jev-1.15.0",
        artifact_object_key=mem_key_3,
        artifact_sha256=gate_sha,
        artifact_size_bytes=len(gate_bytes),
        report_json={"eligible": True, "saved": True},
        created_at=datetime.now(UTC),
    )
    p3 = await client.post(f"/api/optimizations/jobs/{mem_job_3}/promote", json={})
    assert p3.status_code == 200
    p3_id = p3.json()["id"]
    p2_id = p_mem.json()["id"]
    p1_id = allowed.json()["id"]

    # Overview exposes previous_promotion = P2 while active = P3
    ov_before = (await client.get("/api/optimizations/overview")).json()
    mem_target = next(t for t in ov_before["targets"] if t["target"] == "memory")
    assert mem_target["active_promotion"]["id"] == p3_id
    assert mem_target["previous_promotion"]["id"] == p2_id
    assert mem_target["previous_promotion"]["decision_provider_name"] == "Memory Provider B"

    # Rollback 1: P3 -> P2
    rb1 = (
        await client.post("/api/optimizations/targets/memory/rollback", json={"mode": "previous"})
    ).json()
    assert rb1["active_promotion"]["id"] == p2_id
    assert rb1["previous_promotion"]["id"] == p1_id

    # Rollback 2: P2 -> P1 (does NOT toggle back to P3!)
    rb2 = (
        await client.post("/api/optimizations/targets/memory/rollback", json={"mode": "previous"})
    ).json()
    assert rb2["active_promotion"]["id"] == p1_id
    assert rb2["previous_promotion"] is None
    assert rb2["can_rollback_previous"] is False

    # Rollback 3: P1 -> default
    rb3 = (
        await client.post("/api/optimizations/targets/memory/rollback", json={"mode": "previous"})
    ).json()
    assert rb3["source"] == "default"
    assert rb3["active_promotion"] is None
    assert "decision_model" not in mem_store.overrides

    # Unpromoted local gate paths are ignored by chat, overview, and settings status.
    await client.post("/api/optimizations/targets/skills/rollback", json={"mode": "env"})
    local_settings = opt_app.settings.model_copy(
        update={
            "skill_selector_path": sel_tmp,
            "memory_gate_path": gate_tmp,
        }
    )
    _swap_runtime_settings(local_settings)
    ov_local = (await client.get("/api/optimizations/overview")).json()
    for t_name in ("skills", "memory"):
        t_view = next(t for t in ov_local["targets"] if t["target"] == t_name)
        assert t_view["source"] == "default"
        assert t_view["env_path"] is None
    settings_view = (await client.get("/api/settings")).json()["status"]
    assert settings_view["skill_selector_path"] is None
    assert settings_view["memory_gate_path"] is None
    assert "not loaded by chat serving" in settings_view["skill_selector_calibration"]["detail"]
    assert "not loaded by chat serving" in settings_view["memory_gate_calibration"]["detail"]

    # Deleted provider produces a distinct 422 on promote.
    skills_job.decision_provider_id = uuid4()
    missing_prov = await client.post(skills_promotion_url, json={})
    assert missing_prov.status_code == 422
    assert "no longer exists" in missing_prov.json()["detail"]

    # resolve_active_artifacts strips local paths, honors targets=, and validates decision.model.
    local_stripped = await opt_runner.resolve_active_artifacts(
        api.app.state.runtime, local_settings, targets=("rlm",)
    )
    assert local_stripped.settings.skill_selector_path is None
    assert local_stripped.settings.memory_gate_path is None
    assert local_stripped.skills_decision_lm is None
    assert local_stripped.memory_decision_lm is None

    mismatch_promo = db.OptimizationPromotion(
        id=uuid4(),
        target="skills",
        job_id=skills_job_id,
        decision_provider_id=UUID(prov_a["id"]),
        resolved_decision_model="jev-1.15.0",
        artifact_object_key=skills_key,
        artifact_sha256=sel_sha,
        artifact_size_bytes=len(sel_bytes),
        active=True,
        promoted_at=datetime.now(UTC) + timedelta(minutes=1),
    )
    mem_store.promotions.append(mismatch_promo)
    with caplog.at_level(logging.WARNING, logger="fleet_rlm.opt_runner"):
        active_mismatch = await opt_runner.resolve_active_artifacts(
            api.app.state.runtime, local_settings, targets=("skills",)
        )
    assert active_mismatch.settings.skill_selector_path is None
    assert active_mismatch.skills_decision_lm is None
    mem_store.promotions.remove(mismatch_promo)

    # Restore original settings for subsequent tests.
    _swap_runtime_settings(opt_app.settings)


async def test_neon_branch_cleanup_progress_partial_lines_mlflow_url_and_s3_fallback(
    opt_app, monkeypatch, tmp_path, caplog
) -> None:
    # 1. read_latest_progress does not advance past incomplete trailing line
    prog = tmp_path / "progress.jsonl"
    prog.write_bytes(b'{"stage": "s1"}\n{"stage": "s2"')
    offset, latest = opt_runner.read_latest_progress(prog, 0)
    assert latest == {"stage": "s1"}
    assert offset == len(b'{"stage": "s1"}\n')
    with prog.open("ab") as fh:
        fh.write(b', "completed": 3}\n')
    offset2, latest2 = opt_runner.read_latest_progress(prog, offset)
    assert latest2 == {"stage": "s2", "completed": 3}
    assert offset2 == prog.stat().st_size

    # 2. mlflow_run_url returns None instead of broken experiment '0' when experiment ID unknown
    runtime = api.app.state.runtime
    historical = opt_runner.mlflow_run_url(runtime, "fleet-rlm", "run-1")
    assert "#/experiments/7/runs/run-1" in historical
    separated = replace(runtime, mlflow_optimization_experiment_id="8")
    new = opt_runner.mlflow_run_url(separated, "fleet-rlm-optimization", "run-2")
    assert "#/experiments/8/runs/run-2" in new
    assert opt_runner.mlflow_run_url(runtime, "other-exp", "run-1") is None
    _swap_runtime_settings(opt_app.settings, mlflow_experiment_id=None)
    assert opt_runner.mlflow_run_url(api.app.state.runtime, "fleet-rlm", "run-1") is None
    _swap_runtime_settings(opt_app.settings, mlflow_experiment_id="7")

    # 3. Neon branch reads custom db/role from database_url, deletes branch on URI fetch failure,
    #    and logs loudly if DELETE returns HTTP 500
    neon_settings = opt_app.settings.model_copy(
        update={
            "database_url": "postgresql://custom_role:pw@ep-main.neon.tech/custom_db",
            "neon_api_key": SecretStr("napi_test_secret_1234"),
            "neon_project_id": "proj-xyz",
        }
    )
    requests_seen: list[tuple[str, str, dict[str, str]]] = []
    bodies: list[bytes] = []

    def neon_handler(request: httpx.Request) -> httpx.Response:
        bodies.append(request.content)
        requests_seen.append((request.method, request.url.path, dict(request.url.params)))
        if request.method == "POST":
            return httpx.Response(201, json={"branch": {"id": "br-leaked-1"}})
        if request.method == "GET":
            return httpx.Response(503, text="uri timeout")
        if request.method == "DELETE":
            return httpx.Response(500, text="delete failed")
        return httpx.Response(404)

    client_class = httpx.AsyncClient
    transport = httpx.MockTransport(neon_handler)
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: client_class(transport=transport, **kw),
    )
    with (
        caplog.at_level(logging.ERROR, logger="fleet_rlm.opt_runner"),
        pytest.raises(httpx.HTTPStatusError),
    ):
        await opt_runner.create_ephemeral_neon_branch(neon_settings, "skills", uuid4())

    assert requests_seen[0][0] == "POST"
    created = json.loads(bodies[0])
    expires_at = datetime.fromisoformat(created["branch"]["expires_at"])
    assert timedelta(hours=47) < expires_at - datetime.now(UTC) < timedelta(hours=49)
    assert requests_seen[1][0] == "GET"
    assert requests_seen[1][2]["database_name"] == "custom_db"
    assert requests_seen[1][2]["role_name"] == "custom_role"
    assert requests_seen[2][0] == "DELETE"
    assert requests_seen[2][1].endswith("/branches/br-leaked-1")
    assert any("HTTP 500" in rec.message for rec in caplog.records)

    # 4. Resilient S3 fallback in resolve_active_artifacts (logs warning, does not crash turns)
    opt_app.store.promotions.append(
        db.OptimizationPromotion(
            id=uuid4(),
            target="memory",
            job_id=uuid4(),
            decision_provider_id=uuid4(),
            resolved_decision_model="jev-1.14.0",
            artifact_object_key="optimizations/artifacts/missing/memory.json",
            artifact_sha256="f" * 64,
            artifact_size_bytes=99,
            active=True,
            promoted_at=datetime.now(UTC),
        )
    )
    monkeypatch.setattr(
        opt_runner.artifacts, "_resolve_promotion_decision_lm", AsyncMock(return_value=object())
    )
    download = AsyncMock(side_effect=StorageError("S3 down"))
    monkeypatch.setattr(opt_app.storage, "download", download)
    with caplog.at_level(logging.WARNING, logger="fleet_rlm.opt_runner"):
        active = await opt_runner.resolve_active_artifacts(api.app.state.runtime, opt_app.settings)
    download.assert_awaited_once()
    assert active.settings.memory_gate_path is None
    assert any("falling back to defaults" in rec.message for rec in caplog.records)


async def test_auto_neon_memory_evaluation_redacts_model_and_branch_keys(opt_app, monkeypatch):
    root_key = "evaluation-root-key-sentinel"
    sub_key = "evaluation-sub-key-sentinel"
    branch_key = "evaluation-branch-password-sentinel"
    diagnostic = f"Worker diagnostic: {root_key} {sub_key} {branch_key}"
    job = db.OptimizationJob(
        id=uuid4(), target="procedure_memory", status="queued", cancel_requested=False
    )
    opt_app.store.jobs[job.id] = job
    provision = AsyncMock(
        return_value=("br-evaluation", f"postgresql://role:{branch_key}@branch.invalid/db")
    )
    monkeypatch.setattr(opt_runner.supervisor, "create_ephemeral_neon_branch", provision)
    delete_branch = AsyncMock()
    monkeypatch.setattr(opt_runner.supervisor, "delete_ephemeral_neon_branch", delete_branch)

    class FinishedProc:
        returncode = 0

        def __init__(self):
            self.stdout = asyncio.StreamReader()
            self.stdout.feed_data((diagnostic + "\n").encode())
            self.stdout.feed_eof()

        async def wait(self):
            return self.returncode

    async def spawn(*cmd, **_kwargs):
        progress, report = map(Path, cmd[-2:])
        progress.write_text(json.dumps({"stage": "evaluating", "detail": diagnostic}) + "\n")
        report.write_text(json.dumps({"report": {"detail": diagnostic}}))
        return FinishedProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    runtime = api.app.state.runtime
    await opt_runner.supervise_optimization_job(
        runtime,
        job.id,
        spec=opt_runner.JobRunSpec(
            target="procedure_memory",
            evaluation={"root": {"api_key": root_key}, "sub": {"api_key": sub_key}},
        ),
        branch_mode="auto_neon",
        effective=opt_app.settings,
        builtin_dataset_path=None,
        custom_dataset=None,
        db_url=opt_app.settings.database_direct_url,
    )

    stored = opt_app.store.jobs[job.id]
    assert stored.status == "completed"
    for field in (stored.log_tail, stored.progress_json["detail"], stored.report_json["detail"]):
        assert "Worker diagnostic" in field
        assert all(key not in field for key in (root_key, sub_key, branch_key))
    delete_branch.assert_awaited_once_with(runtime.settings, "br-evaluation")


async def test_memory_evaluation_timeout_allows_pool_cleanup(opt_app, monkeypatch):
    job = db.OptimizationJob(
        id=uuid4(), target="procedure_memory", status="queued", cancel_requested=False
    )
    opt_app.store.jobs[job.id] = job
    proc = SimpleNamespace(stdout=None, wait=asyncio.Event().wait)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=proc))
    monkeypatch.setattr(opt_runner.supervisor, "_MEMORY_EVALUATION_TIMEOUT_SECONDS", 0)
    reap = AsyncMock()
    monkeypatch.setattr(opt_runner.supervisor, "_terminate_and_reap_proc", reap)

    await opt_runner.supervise_optimization_job(
        api.app.state.runtime,
        job.id,
        spec=opt_runner.JobRunSpec(target="procedure_memory"),
        branch_mode="configured_branch",
        effective=opt_app.settings,
        builtin_dataset_path=None,
        custom_dataset=None,
        db_url=opt_app.settings.database_direct_url,
    )

    reap.assert_awaited_once()
    assert reap.call_args.args == (proc,)
    assert reap.call_args.kwargs["grace_seconds"] > 30 * opt_runner.MEMORY_EVALUATION_POOL_SIZE
    assert opt_app.store.jobs[job.id].status == "failed"
    assert opt_app.store.jobs[job.id].error == "Evaluation timed out"


async def test_job_stream_sends_updates_and_a_terminal_event(opt_app, monkeypatch):
    job = await opt_app.store.create_job(
        None,
        target="memory",
        dataset_source="builtin",
        dataset_name="memory.jsonl",
        dataset_id=None,
        config_json={},
        mlflow_experiment="offline",
    )
    ticks = 0

    async def tick():
        nonlocal ticks
        ticks += 1
        if ticks == 2:  # The first check finds nothing new and sends nothing.
            job.stage = "evaluating"
        elif ticks == 3:
            job.status = "completed"

    monkeypatch.setattr(api.app.state.runtime.shutdown_event, "wait", tick)
    response = await opt_app.client.get(f"/api/optimizations/jobs/{job.id}/events")
    response.raise_for_status()
    lines = response.text.splitlines()
    assert [line for line in lines if line.startswith("event: ")] == [
        "event: snapshot",
        "event: update",
        "event: done",
    ]
    assert [line for line in lines if line.startswith("id: ")] == [
        f"id: {job.id}:{index}" for index in range(3)
    ]
    frames = [json.loads(line[6:]) for line in lines if line.startswith("data: ")]
    assert ["Wait for the run" in frame["promotion_blocked_reason"] for frame in frames] == [
        True,
        True,
        False,
    ]
    assert "No artifact was saved" in frames[-1]["promotion_blocked_reason"]


async def test_skill_revision_is_report_only_and_runs_without_a_branch(
    opt_app, monkeypatch, tmp_path
) -> None:
    route = "/api/optimizations/jobs"
    client = opt_app.client
    provider = await client.post(
        "/api/optimizations/providers",
        json={"name": "Eval provider", "dialect": "openai", "api_key": "test-provider-key"},
    )
    assert provider.status_code == 201
    root = {"provider_id": provider.json()["id"], "model": "gpt-6-luna"}
    payload = {"target": "skill_revision", "root_lm": root}
    supervise = AsyncMock()
    monkeypatch.setattr(opt_runner.admission, "supervise_optimization_job", supervise)
    monkeypatch.setattr(
        opt_runner.admission, "_resolve_job_branch", AsyncMock(side_effect=AssertionError)
    )

    assert (await client.post(route, json={"target": "skill_revision"})).status_code == 422
    assert (await client.post(route, json={**payload, "force": True})).status_code == 422
    response = await client.post(route, json=payload)
    assert response.status_code == 201, response.text
    job = response.json()
    job_id = UUID(job["id"])
    await api.app.state.runtime.optimization_tasks[job_id]
    assert job["dataset_name"] == "route-skill-revision"
    assert job["config_json"]["models"]["root_lm"] == job["config_json"]["models"]["sub_lm"]
    assert job["config_json"]["models"]["root_lm"]["model"] == "gpt-6-luna"
    assert "test-provider-key" not in response.text
    launch = supervise.call_args.kwargs
    assert launch["db_url"] is None and launch["branch_mode"] is None
    cmd = opt_runner.supervisor._worker_command(launch["spec"], tmp_path, None)
    assert "fleet_rlm.skill_revision_eval" in cmd
    assert "test-provider-key" not in " ".join(cmd)
    assert not (tmp_path / "database.url").exists()
    assert (tmp_path / "credentials.json").stat().st_mode & 0o777 == 0o600

    history = await client.get(route, params={"target": "skill_revision"})
    assert [entry["id"] for entry in history.json()] == [job["id"]]
    result = await client.post(f"{route}/{job_id}/promote", json={})
    assert result.status_code == 400
    assert "cannot be promoted" in result.json()["detail"]
