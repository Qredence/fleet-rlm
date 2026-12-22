"""Tests for migration 0009, LLMProvider CRUD, heartbeat reaping, rollback stepping, and locking."""

from __future__ import annotations

import asyncio
import importlib
import importlib.util
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from pydantic import ValidationError
from sqlalchemy import create_engine, delete, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from fleet_rlm import db
from fleet_rlm.config import Settings
from fleet_rlm.opt_spec import IncumbentIdentity, snapshot


def _base_settings(**overrides: Any) -> Settings:
    kwargs: dict[str, Any] = {
        "_env_file": None,
        "database_url": "postgresql://primary-host/neondb",
        "database_direct_url": "postgresql://primary-host/neondb",
        "daytona_api_key": "offline",
        "daytona_image": "offline",
        "llm_model": "openai/gpt-4o-mini",
        "sub_llm_model": "openai/gpt-4o-mini",
        "llm_api_key": "offline",
    }
    kwargs.update(overrides)
    return Settings(**kwargs)


def _compile_pg(stmt: Any) -> str:
    return str(stmt.compile(dialect=postgresql.dialect()))


def _make_integrity_error(constraint_name: str) -> IntegrityError:
    orig = SimpleNamespace(diag=SimpleNamespace(constraint_name=constraint_name))
    return IntegrityError("INSERT ...", {}, orig)  # type: ignore[arg-type]


def test_new_config_settings_defaults_and_validation() -> None:
    settings = _base_settings()
    assert settings.credentials_encryption_key is None
    assert settings.allow_private_llm_endpoints is False
    assert settings.allow_local_interpreter is False
    assert settings.optimization_heartbeat_stale_seconds == 300

    normalized = _base_settings(credentials_encryption_key="   ")
    assert normalized.credentials_encryption_key is None

    with pytest.raises(ValidationError):
        _base_settings(optimization_heartbeat_stale_seconds=5)

    for field in ("database_url", "database_direct_url", "optimization_database_url"):
        with pytest.raises(ValidationError, match="must start with postgresql://"):
            _base_settings(**{field: "mysql://host/neondb"})
    padded = _base_settings(
        database_url=" postgresql://host/neondb ",
        optimization_database_url=" postgresql://host/branch ",
    )
    assert padded.database_url == "postgresql+psycopg://host/neondb"
    branch = padded.optimization_database_url
    assert branch is not None
    assert branch.get_secret_value() == "postgresql+psycopg://host/branch"
    assert _base_settings(optimization_database_url="   ").optimization_database_url is None


async def test_schema_revision_check():
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    scripts = ScriptDirectory.from_config(config)
    (head,) = scripts.get_heads()
    previous = scripts.get_revision(head).down_revision
    database = create_engine("sqlite://")

    @asynccontextmanager
    async def connect():
        with database.connect() as connection:
            yield SimpleNamespace(run_sync=AsyncMock(side_effect=lambda fn: fn(connection)))

    engine = SimpleNamespace(connect=connect)
    try:
        with pytest.raises(RuntimeError, match="current: none"):
            await db.check_schema_revision(engine)
        with database.begin() as connection:
            connection.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32))"))
            connection.execute(
                text("INSERT INTO alembic_version VALUES (:revision)"), {"revision": previous}
            )
        with pytest.raises(RuntimeError, match=f"current: {previous}; expected: {head}"):
            await db.check_schema_revision(engine)
        with database.begin() as connection:
            connection.execute(
                text("UPDATE alembic_version SET version_num = :revision"), {"revision": head}
            )
        await db.check_schema_revision(engine)
    finally:
        database.dispose()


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


def test_alembic_0009_migration_structure_and_orm_metadata() -> None:
    migration_path = (
        Path(__file__).resolve().parents[1]
        / "alembic"
        / "versions"
        / "0009_optimization_extensions.py"
    )
    spec = importlib.util.spec_from_file_location("m0009", migration_path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.revision == "0009_optimization_extensions"
    assert module.down_revision == "0008_optimization_jobs"
    assert callable(module.upgrade)
    assert callable(module.downgrade)

    # Verify ORM metadata contains all new tables, columns, FKs, and constraints
    tables = db.Base.metadata.tables
    assert "llm_providers" in tables
    lp_cols = set(tables["llm_providers"].columns.keys())
    assert lp_cols == {
        "id",
        "name",
        "dialect",
        "api_mode",
        "base_url",
        "api_key_ciphertext",
        "api_key_hint",
        "default_model",
        "cached_models_json",
        "last_tested_at",
        "created_at",
        "updated_at",
    }

    job_cols = set(tables["optimization_jobs"].columns.keys())
    assert {"heartbeat_at", "decision_provider_id"} <= job_cols
    job_fks = {
        (fk.column.table.name, fk.ondelete)
        for fk in tables["optimization_jobs"].foreign_keys
        if fk.parent.name == "decision_provider_id"
    }
    assert job_fks == {("llm_providers", "SET NULL")}

    promo_cols = set(tables["optimization_promotions"].columns.keys())
    assert "decision_provider_id" in promo_cols
    promo_fks = {
        (fk.column.table.name, fk.ondelete)
        for fk in tables["optimization_promotions"].foreign_keys
        if fk.parent.name == "decision_provider_id"
    }
    assert promo_fks == {("llm_providers", "SET NULL")}


class _FakeAsyncSessionFactory:
    def __init__(self, conn: Any) -> None:
        self._conn = conn

    def __call__(self):
        return self._ctx()

    def begin(self):
        return self._ctx()

    @asynccontextmanager
    async def _ctx(self):
        yield self._conn


async def test_reap_stale_optimization_jobs_uses_db_now_and_heartbeat_coalesce() -> None:
    executed_sql: list[str] = []

    class Conn:
        async def execute(self, stmt: Any):
            executed_sql.append(_compile_pg(stmt))
            return SimpleNamespace(rowcount=2)

    factory = _FakeAsyncSessionFactory(Conn())
    reaped = await db.reap_stale_optimization_jobs(factory, 300)  # type: ignore[arg-type]
    assert reaped == 2
    assert len(executed_sql) == 1
    sql = executed_sql[0].lower()
    expected_coalesce = (
        "coalesce(optimization_jobs.heartbeat_at, "
        "optimization_jobs.started_at, optimization_jobs.created_at)"
    )
    assert expected_coalesce in sql
    assert "now() -" in sql


async def test_touch_heartbeat_and_progress_update_refresh_heartbeat_at() -> None:
    executed_sql: list[str] = []

    class Conn:
        async def scalar(self, stmt: Any):
            executed_sql.append(_compile_pg(stmt))
            return True

    factory = _FakeAsyncSessionFactory(Conn())
    for stage in (None, "eval"):
        cancelled = await db.update_optimization_job_progress(factory, uuid4(), stage=stage)  # type: ignore[arg-type]
        assert cancelled is True
        sql = executed_sql[-1].lower()
        assert "heartbeat_at=now()" in sql
        assert "returning optimization_jobs.cancel_requested" in sql
    assert len(executed_sql) == 2


async def test_create_optimization_job_locks_dataset_and_provider_for_key_share() -> None:
    ds_id = uuid4()
    dataset = SimpleNamespace(id=ds_id, summary_json={})
    prov_id = uuid4()
    get_calls: list[tuple[Any, UUID, Any]] = []
    added: list[Any] = []

    class Conn:
        async def get(self, model: Any, identity: UUID, *, with_for_update: Any = None):
            get_calls.append((model, identity, with_for_update))
            if model is db.OptimizationDataset and identity == ds_id:
                return dataset
            if model is db.LLMProvider and identity == prov_id:
                return SimpleNamespace(id=prov_id)
            return None

        def add(self, obj: Any) -> None:
            added.append(obj)

    factory = _FakeAsyncSessionFactory(Conn())
    job = await db.create_optimization_job(
        factory,  # type: ignore[arg-type]
        target="skills",
        dataset_source="custom",
        dataset_name="custom.jsonl",
        dataset_id=ds_id,
        config_json={},
        mlflow_experiment="exp",
        decision_provider_id=prov_id,
    )
    assert job.dataset_id == ds_id
    assert job.decision_provider_id == prov_id
    assert get_calls == [
        (db.OptimizationDataset, ds_id, {"key_share": True}),
        (db.LLMProvider, prov_id, {"read": True, "key_share": True}),
    ]

    dataset.summary_json["deletion_pending"] = True
    with pytest.raises(db.OptimizationConflictError, match="deletion is pending"):
        await db.create_optimization_job(
            factory,  # type: ignore[arg-type]
            target="skills",
            dataset_source="custom",
            dataset_name="custom.jsonl",
            dataset_id=ds_id,
            config_json={},
            mlflow_experiment="exp",
        )
    assert added == [job]

    # Missing dataset raises LookupError
    with pytest.raises(LookupError, match="dataset"):
        await db.create_optimization_job(
            factory,  # type: ignore[arg-type]
            target="skills",
            dataset_source="custom",
            dataset_name="missing.jsonl",
            dataset_id=uuid4(),
            config_json={},
            mlflow_experiment="exp",
        )


async def test_rollback_steps_strictly_backward_and_promote_maps_conflict() -> None:
    t1 = datetime(2026, 1, 1, tzinfo=UTC)
    t2 = t1 + timedelta(minutes=5)
    t3 = t2 + timedelta(minutes=5)
    t4 = t3 + timedelta(minutes=5)
    provider = db.LLMProvider(
        id=uuid4(), name="TS", dialect="typesafe", api_mode="auto", default_model="jev-1.14.0"
    )
    p1 = db.OptimizationPromotion(
        id=UUID("01900000-0000-7000-8000-000000000001"),
        target="skills",
        job_id=uuid4(),
        decision_provider_id=provider.id,
        resolved_decision_model="typesafe:jev-1.14.0",
        artifact_object_key="k1",
        artifact_sha256="a" * 64,
        artifact_size_bytes=10,
        active=False,
        promoted_at=t1,
    )
    p2_ineligible = db.OptimizationPromotion(
        id=UUID("01900000-0000-7000-8000-000000000002"),
        target="skills",
        job_id=uuid4(),
        decision_provider_id=None,
        resolved_decision_model="typesafe:jev-latest",
        artifact_object_key="k2",
        artifact_sha256="b" * 64,
        artifact_size_bytes=10,
        active=False,
        promoted_at=t2,
    )
    p3 = db.OptimizationPromotion(
        id=UUID("01900000-0000-7000-8000-000000000003"),
        target="skills",
        job_id=uuid4(),
        decision_provider_id=provider.id,
        resolved_decision_model="typesafe:jev-1.14.0",
        artifact_object_key="k3",
        artifact_sha256="c" * 64,
        artifact_size_bytes=10,
        active=False,
        promoted_at=t3,
    )
    p4 = db.OptimizationPromotion(
        id=UUID("01900000-0000-7000-8000-000000000004"),
        target="skills",
        job_id=uuid4(),
        decision_provider_id=provider.id,
        resolved_decision_model="typesafe:jev-1.14.0",
        artifact_object_key="k4",
        artifact_sha256="d" * 64,
        artifact_size_bytes=10,
        active=True,
        promoted_at=t4,
    )
    promos = [p1, p2_ineligible, p3, p4]
    providers = {provider.id: provider}
    seen_rollback_sql: list[str] = []
    lock_events: list[str] = []

    class RollbackConn:
        def __init__(self) -> None:
            self._current: db.OptimizationPromotion | None = None

        async def flush(self) -> None:
            return None

        async def get(
            self,
            model: Any,
            pk: Any,
            *,
            with_for_update: Any = None,
            populate_existing: bool = False,
        ) -> Any:
            if model is db.LLMProvider:
                assert with_for_update == {"read": True, "key_share": True}
                lock_events.append("provider")
                return providers.get(pk)
            if model is db.OptimizationPromotion:
                assert with_for_update is True and populate_existing is True
                lock_events.append("previous")
                return next((p for p in promos if p.id == pk), None)
            return None

        async def scalar(self, stmt: Any):
            sql = _compile_pg(stmt)
            seen_rollback_sql.append(sql)
            if "active IS true" in sql or "active = true" in sql:
                if "FOR UPDATE" in sql:
                    lock_events.append("active")
                self._current = next((p for p in promos if p.active), None)
                return self._current
            assert "(optimization_promotions.promoted_at, optimization_promotions.id) <" in sql
            assert (
                "ORDER BY optimization_promotions.promoted_at DESC, optimization_promotions.id DESC"
            ) in sql
            assert "EXISTS (SELECT llm_providers.id" in sql
            assert "regexp_replace(" in sql
            assert self._current is not None
            earlier = [
                p
                for p in promos
                if not p.active
                and (p.promoted_at, p.id) < (self._current.promoted_at, self._current.id)
                and p.decision_provider_id in providers
                and p.resolved_decision_model == "typesafe:jev-1.14.0"
            ]
            earlier.sort(key=lambda p: (p.promoted_at, p.id), reverse=True)
            return earlier[0] if earlier else None

    factory = _FakeAsyncSessionFactory(RollbackConn())
    # P4 -> P3 -> P1 -> None (skips ineligible P2 and never toggles back!)
    first = await db.rollback_optimization_target(factory, "skills")  # type: ignore[arg-type]
    assert first is p3 and p3.active and not p4.active
    assert lock_events == ["provider", "active", "previous"]
    lock_events.clear()
    second = await db.rollback_optimization_target(factory, "skills")  # type: ignore[arg-type]
    assert second is p1 and p1.active and not p2_ineligible.active and not p3.active
    assert lock_events == ["provider", "active", "previous"]
    third = await db.rollback_optimization_target(factory, "skills")  # type: ignore[arg-type]
    assert third is None and all(not p.active for p in promos)

    # Concurrent promotion race maps IntegrityError on active unique index -> ConflictError
    class RaceConn:
        async def scalar(self, stmt: Any):
            assert "FOR UPDATE" in _compile_pg(stmt)
            return None

        async def flush(self) -> None:
            return None

        def add(self, _obj: Any) -> None:
            raise _make_integrity_error("uq_optimization_promotions_one_active_per_target")

    race_factory = _FakeAsyncSessionFactory(RaceConn())
    with pytest.raises(db.OptimizationConflictError, match="concurrent promotion"):
        await db.promote_optimization_artifact(
            race_factory,  # type: ignore[arg-type]
            target="skills",
            job_id=uuid4(),
            artifact_object_key="k",
            artifact_sha256="d" * 64,
            artifact_size_bytes=5,
            resolved_decision_model=None,
        )


async def test_overview_reads_the_newest_rows_for_each_target(postgres) -> None:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    provider = db.LLMProvider(id=uuid4(), name=str(uuid4()), dialect="typesafe", api_mode="auto")

    def job(target, minute: int, status="completed", score: float | None = None):
        return db.OptimizationJob(
            id=uuid4(),
            target=target,
            status=status,
            dataset_source="builtin",
            optimized_score=score,
            created_at=start + timedelta(minutes=minute),
        )

    def promotion(job, minute: int, *, active=False, model: str | None = "typesafe:jev-1.14.0"):
        return db.OptimizationPromotion(
            id=uuid4(),
            target=job.target,
            job_id=job.id,
            artifact_object_key="key",
            artifact_sha256="a" * 64,
            artifact_size_bytes=1,
            resolved_decision_model=model,
            decision_provider_id=provider.id if model else None,
            active=active,
            promoted_at=start + timedelta(minutes=minute),
        )

    scored, latest, running = job("skills", 1, score=80), job("skills", 2), job("memory", 3)
    running.status = "running"
    program = job("rlm", 1, score=70)
    jobs = [scored, latest, running, program, job("skill_revision", 9, score=99)]
    previous = promotion(scored, 2)
    active = promotion(latest, 4, active=True)
    # An older promotion, a floating model and a later promotion are not the one to roll back to.
    skipped = [
        promotion(scored, 1),
        promotion(scored, 3, model="typesafe:jev-latest"),
        promotion(scored, 5),
    ]
    old_program = promotion(program, 1, model=None)
    new_program = promotion(program, 2, active=True, model=None)

    # Everything happens in one transaction that is rolled back, so other rows are untouched.
    async with postgres.kw["bind"].connect() as connection:
        await connection.begin()
        factory = async_sessionmaker(
            connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
        )
        async with factory.begin() as session:
            for model in (db.OptimizationPromotion, db.OptimizationJob, db.WorkspaceSettings):
                await session.execute(delete(model))
            session.add_all([provider, db.WorkspaceSettings(id=1, overrides_json={"a": 1})])
            await session.flush()
            session.add_all(jobs)
            await session.flush()
            session.add_all([previous, active, *skipped, old_program, new_program])
        overview = await db.load_overview_data(factory)
        await connection.rollback()

    def ids(target) -> list[UUID | None]:
        found = overview.targets[target]
        rows = (
            found.active_promotion,
            found.previous_promotion,
            found.latest_scored_job,
            found.latest_job,
            found.active_job,
        )
        return [row and row.id for row in rows]

    assert ids("skills") == [active.id, previous.id, scored.id, latest.id, None]
    assert ids("memory") == [None, None, None, running.id, running.id]
    assert ids("rlm") == [new_program.id, old_program.id, program.id, program.id, None]
    assert overview.jobs_by_id.keys() == {row.id for row in jobs}
    assert overview.provider_names == {provider.id: provider.name}
    assert overview.workspace_overrides == {"a": 1}


def _isolated_db():
    url = os.environ.get("FLEET_TEST_OPTIMIZATION_DATABASE_URL")
    if not url:
        pytest.skip("Requires a disposable, migrated PostgreSQL 18 fleet_incumbent_test DB")
    parsed = urlsplit(url)
    assert parsed.path == "/fleet_incumbent_test"
    host = parsed.hostname or ""
    if host not in {"127.0.0.1", "localhost"}:
        endpoint = os.environ["FLEET_TEST_NEON_ENDPOINT"]
        assert endpoint.startswith("ep-") and host.endswith(".neon.tech")
        assert host.split(".")[0] in {endpoint, f"{endpoint}-pooler"}
        assert parsed.query in {"sslmode=require", "sslmode=require&channel_binding=require"}
    return db.create_db(_base_settings(database_url=url, database_direct_url=url))


async def test_partial_provider_update_preserves_credentials_and_fences_old_versions():
    engine, factory = _isolated_db()
    provider = await db.create_llm_provider(
        factory,
        name=str(uuid4()),
        dialect="openai",
        api_key_ciphertext="stored",
        default_model="previous",
    )
    try:
        updated = await db.update_llm_provider(
            factory, provider.id, expected_updated_at=provider.updated_at, default_model=None
        )
        assert updated is not None and updated.default_model is None
        assert updated.api_key_ciphertext == "stored"
        with pytest.raises(db.OptimizationConflictError, match="Provider changed"):
            await db.update_llm_provider(
                factory,
                provider.id,
                expected_updated_at=provider.updated_at,
                api_key_ciphertext=None,
            )
    finally:
        await db.delete_llm_provider(factory, provider.id)
        await engine.dispose()


async def test_rlm_promotion_serializes_first_activation_replacement_and_rollback() -> None:
    engine, factory = _isolated_db()
    fallback = snapshot({"test": "default"}, source="default").identity
    job_ids = []

    async def completed(incumbent: IncumbentIdentity) -> UUID:
        job = await db.create_optimization_job(
            factory,
            target="rlm",
            dataset_source="builtin",
            dataset_name="rlm.jsonl",
            dataset_id=None,
            mlflow_experiment=None,
            config_json={"rlm_incumbent": incumbent.model_dump(mode="json")},
            rlm_incumbent=incumbent,
        )
        job_ids.append(job.id)
        await db.finish_optimization_job(factory, job.id, status="completed", stage="completed")
        return job.id

    def promote(job_id: UUID, incumbent: IncumbentIdentity):
        return db.promote_optimization_artifact(
            factory,
            target="rlm",
            job_id=job_id,
            artifact_object_key=str(job_id),
            artifact_sha256="b" * 64,
            artifact_size_bytes=100,
            resolved_decision_model=None,
            rlm_incumbent=incumbent,
            rlm_fallback=fallback if incumbent.promotion_id is None else None,
        )

    async def race(incumbent: IncumbentIdentity) -> db.OptimizationPromotion:
        first, second = await completed(incumbent), await completed(incumbent)
        results = await asyncio.gather(
            promote(first, incumbent), promote(second, incumbent), return_exceptions=True
        )
        winners = [item for item in results if isinstance(item, db.OptimizationPromotion)]
        assert len(winners) == 1
        assert sum(isinstance(item, db.StaleRlmIncumbentError) for item in results) == 1
        assert (await db.list_active_optimization_promotions(factory))["rlm"].id == winners[0].id
        return winners[0]

    def identity(promotion: db.OptimizationPromotion) -> IncumbentIdentity:
        return snapshot(
            {"test": str(promotion.id)},
            source="promotion",
            promotion_id=promotion.id,
            artifact_sha256=promotion.artifact_sha256,
        ).identity

    try:
        assert "rlm" not in await db.list_active_optimization_promotions(factory)
        first = await race(fallback)
        with pytest.raises(db.StaleRlmIncumbentError, match="serving RLM changed"):
            await completed(fallback)
        second = await race(identity(first))
        next_incumbent = identity(second)
        candidate = await completed(next_incumbent)
        promoted, rolled_back = await asyncio.gather(
            promote(candidate, next_incumbent),
            db.rollback_optimization_target(factory, "rlm"),
            return_exceptions=True,
        )
        assert isinstance(rolled_back, db.OptimizationPromotion)
        if isinstance(promoted, db.StaleRlmIncumbentError):
            assert rolled_back.id == first.id
        else:
            assert isinstance(promoted, db.OptimizationPromotion)
            assert rolled_back.id == second.id
        assert (await db.list_active_optimization_promotions(factory))["rlm"].id == rolled_back.id
        assert await db.rollback_optimization_target(factory, "rlm", mode="env") is None
        assert "rlm" not in await db.list_active_optimization_promotions(factory)

        # A restarted worker with different configured state also fences a first promotion.
        candidate = await completed(fallback)
        changed = snapshot({"test": "updated"}, source="configured").identity
        with pytest.raises(db.StaleRlmIncumbentError, match="serving RLM changed"):
            await db.promote_optimization_artifact(
                factory,
                target="rlm",
                job_id=candidate,
                artifact_object_key=str(candidate),
                artifact_sha256="c" * 64,
                artifact_size_bytes=100,
                resolved_decision_model=None,
                rlm_incumbent=fallback,
                rlm_fallback=changed,
            )
    finally:
        async with factory.begin() as connection:
            await connection.execute(
                delete(db.OptimizationPromotion).where(db.OptimizationPromotion.job_id.in_(job_ids))
            )
            await connection.execute(
                delete(db.OptimizationJob).where(db.OptimizationJob.id.in_(job_ids))
            )
        await engine.dispose()


async def test_llm_provider_delete_conflict_checks_and_crud() -> None:
    provider_id = uuid4()
    provider = db.LLMProvider(id=provider_id, name="OpenAI Prod", dialect="openai", api_mode="auto")

    # 1. Blocked by active promotion
    class PromoRefConn:
        async def get(self, model: Any, identity: UUID, *, with_for_update: Any = None):
            if model is db.LLMProvider:
                assert with_for_update is True
            return provider if model is db.LLMProvider and identity == provider_id else None

        async def scalar(self, _stmt: Any):
            return uuid4()

        delete = AsyncMock()

    with pytest.raises(db.OptimizationConflictError, match="active optimization promotion"):
        await db.delete_llm_provider(_FakeAsyncSessionFactory(PromoRefConn()), provider_id)  # type: ignore[arg-type]

    # 2. Blocked by active job (via config_json role binding)
    active_job = SimpleNamespace(
        id=uuid4(),
        decision_provider_id=None,
        config_json={"root_lm": {"provider_id": str(provider_id), "model": "gpt-4o"}},
    )

    class JobRefConn:
        async def get(self, model: Any, identity: UUID, *, with_for_update: Any = None):
            return provider if model is db.LLMProvider and identity == provider_id else None

        async def scalar(self, _stmt: Any):
            return None

        async def scalars(self, _stmt: Any):
            return SimpleNamespace(all=lambda: [active_job])

        delete = AsyncMock()

    with pytest.raises(db.OptimizationConflictError, match="active optimization job"):
        await db.delete_llm_provider(_FakeAsyncSessionFactory(JobRefConn()), provider_id)  # type: ignore[arg-type]

    # 3. Succeeds when unreferenced
    delete_mock = AsyncMock()

    class FreeConn:
        async def get(self, model: Any, identity: UUID, *, with_for_update: Any = None):
            return provider if model is db.LLMProvider and identity == provider_id else None

        async def scalar(self, _stmt: Any):
            return None

        async def scalars(self, _stmt: Any):
            return SimpleNamespace(all=lambda: [])

        delete = delete_mock

    deleted = await db.delete_llm_provider(_FakeAsyncSessionFactory(FreeConn()), provider_id)  # type: ignore[arg-type]
    assert deleted is provider
    delete_mock.assert_awaited_once_with(provider)

    # 4. Duplicate provider name maps to OptimizationConflictError
    class DupConn:
        def add(self, _obj: Any) -> None:
            raise _make_integrity_error("uq_llm_providers_name")

    with pytest.raises(db.OptimizationConflictError, match="already exists"):
        await db.create_llm_provider(
            _FakeAsyncSessionFactory(DupConn()),  # type: ignore[arg-type]
            name="OpenAI Prod",
            dialect="openai",
        )
