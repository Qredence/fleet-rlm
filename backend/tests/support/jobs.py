"""An in-memory database and object store behind the optimization API."""

import hashlib
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

from cryptography.fernet import Fernet

from fleet_rlm import api, db, llm
from fleet_rlm.config import Settings
from fleet_rlm.opt_spec import OPTIMIZATION_TARGETS, OptimizationTarget
from fleet_rlm.runtime import Runtime
from fleet_rlm.storage import ObjectStorage

AUTH = {"Authorization": "Bearer opt-token"}

FERNET_KEY = Fernet.generate_key().decode("ascii")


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


def swap_runtime_settings(new_settings: Settings, **extra: str | None) -> Runtime:
    current: Runtime = api.app.state.runtime
    replacement = replace(current, settings=new_settings, **extra)
    api.app.state.runtime = replacement
    return replacement
