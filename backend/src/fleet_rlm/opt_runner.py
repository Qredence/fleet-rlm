"""Optimization runner, artifact/dataset caching, storage dispatch, and Neon branch lifecycle."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import sys
import weakref
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Any, Literal, Protocol, cast
from urllib.parse import quote, unquote, urlsplit, urlunsplit
from uuid import UUID

import dspy
import httpx
from pydantic import SecretStr
from sqlalchemy import or_, select, tuple_

from . import agent, interpreter, llm_registry, opt_datasets
from . import db as store
from .config import Settings
from .rlm_incumbent import RlmIncumbent, snapshot
from .skill_names import SkillLabelNames
from .skills import SkillRegistry, _bundled_skills_dir, read_skill_calibration
from .storage import ObjectStorage, StorageError, StorageIntegrityError

_LOG = logging.getLogger(__name__)

type OptimizationTarget = opt_datasets.OptimizationTarget
type OptimizationBranchMode = Literal[
    "auto_neon", "configured_branch", "custom_branch", "direct_readonly"
]
type DatasetStorageBackend = Literal["builtin", "neon", "daytona_volume"]
type RoleName = Literal["root_lm", "sub_lm", "reflection_lm", "judge_lm", "decision_lm"]

OPT_LOG_MAX_BYTES = 32 * 1024
NEON_API_BASE = "https://console.neon.tech/api/v2"
# Outlives the longest optimization stale window so Neon deletes the branch after the job.
_EPHEMERAL_BRANCH_TTL = timedelta(hours=48)
CANCEL_SIGKILL_GRACE_SECONDS = 60.0
SKILL_REVISION_BENCHMARK = "route-skill-revision"
MEMORY_EVALUATION_POOL_SIZE = 2
_MEMORY_EVALUATION_TIMEOUT_SECONDS = 30 * 60
# The worker deletes its sandboxes sequentially, with up to 30 seconds per deletion.
_MEMORY_EVALUATION_CLEANUP_GRACE_SECONDS = 30.0 * MEMORY_EVALUATION_POOL_SIZE + 15.0
_MONITOR_POLL_INTERVAL_SECONDS = 0.5

_SUBPROCESS_ENV_PASSTHROUGH: tuple[str, ...] = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "TMPDIR",
    "TEMP",
    "TMP",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TZ",
    "TERM",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "HTTPX_CA_BUNDLE",
    "NO_PROXY",
    "no_proxy",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "http_proxy",
    "https_proxy",
    "PYTHONPATH",
    "VIRTUAL_ENV",
    "UV_CACHE_DIR",
    "XDG_CACHE_HOME",
    "XDG_CONFIG_HOME",
    "DSPY_CACHEDIR",
    "LITELLM_LOCAL_MODEL_COST_MAP",
)


class OptimizationRuntimeLike(Protocol):
    @property
    def settings(self) -> Settings:
        raise NotImplementedError

    @property
    def sessionmaker(self) -> store.SessionFactory:
        raise NotImplementedError

    @property
    def daytona(self) -> Any:
        raise NotImplementedError

    @property
    def volume_daytona(self) -> Any:
        raise NotImplementedError

    @property
    def storage(self) -> ObjectStorage:
        raise NotImplementedError

    @property
    def skills(self) -> SkillRegistry:
        raise NotImplementedError

    @property
    def sub_lm(self) -> dspy.BaseLM:
        raise NotImplementedError

    @property
    def decision_lm(self) -> dspy.BaseLM:
        raise NotImplementedError

    @property
    def optimized_program_state(self) -> dict[str, Any] | None:
        raise NotImplementedError

    @property
    def mlflow_experiment_id(self) -> str | None:
        raise NotImplementedError

    @property
    def mlflow_optimization_experiment_id(self) -> str | None:
        raise NotImplementedError

    @property
    def artifact_cache_dir(self) -> Path:
        raise NotImplementedError

    @property
    def rlm_state_cache(self) -> dict[str, dict[str, Any]]:
        raise NotImplementedError

    @property
    def optimization_tasks(self) -> dict[UUID, asyncio.Task[None]]:
        raise NotImplementedError

    @property
    def optimization_procs(self) -> dict[UUID, Any]:
        raise NotImplementedError

    @property
    def optimization_cancel_events(self) -> dict[UUID, asyncio.Event]:
        raise NotImplementedError

    @property
    def shutdown_event(self) -> asyncio.Event:
        raise NotImplementedError


@dataclass(frozen=True)
class ResolvedRoleCredential:
    """Resolved per-role LM credential for an optimization run (never persisted)."""

    role: RoleName
    model: str
    dialect: llm_registry.ProviderDialect | None = None
    api_mode: llm_registry.ProviderApiMode = "auto"
    api_key: str | None = field(default=None, repr=False)
    base_url: str | None = field(default=None, repr=False)
    provider_id: UUID | None = None
    provider_name: str | None = None
    timeout: float | None = None
    reasoning_effort: str | None = None

    def to_credentials_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "api_mode": self.api_mode,
        }
        if self.reasoning_effort:
            payload["reasoning_effort"] = self.reasoning_effort
        if self.dialect is not None:
            payload["dialect"] = self.dialect
        if self.api_key is not None:
            payload["api_key"] = self.api_key
        if self.base_url is not None:
            payload["base_url"] = self.base_url
        if self.provider_name is not None:
            payload["provider_name"] = self.provider_name
        if self.timeout is not None:
            payload["timeout"] = self.timeout
        return payload

    def to_provenance(self) -> dict[str, Any]:
        """Non-secret metadata safe to persist in config_json."""
        return {
            **({"reasoning_effort": self.reasoning_effort} if self.reasoning_effort else {}),
            "provider_id": str(self.provider_id) if self.provider_id is not None else None,
            "provider_name": self.provider_name,
            "dialect": self.dialect,
            "api_mode": self.api_mode,
            "model": self.model,
        }


@dataclass(frozen=True)
class JobRunSpec:
    """Normalized launch parameters shared by job admission and the subprocess supervisor."""

    target: store.OptimizationJobTarget
    program_kind: Literal["rlm", "flex"] = "rlm"
    rlm_experiment: Literal["qualify", "baseline", "search", "compare"] = "qualify"
    gepa_component_selector: Literal["default", "action"] = "default"
    comparison_job_id: UUID | None = None
    comparison_candidate: Path | None = None
    search_report: Mapping[str, Any] | None = field(default=None, repr=False)
    train_ratio: float | None = None
    val_ratio: float | None = None
    seed: int = 0
    auto: Literal["light", "medium", "heavy"] | None = None
    max_metric_calls: int | None = None
    holdout_repeats: int = 3
    disable_cache: bool = True
    local_interpreter: bool = False
    num_threads: int | None = None
    limit: int = 200
    force: bool = False
    reflection_lm: str | None = None
    judge_lm: str | None = None
    role_credentials: Mapping[RoleName, ResolvedRoleCredential] = field(default_factory=dict)
    decision_provider_id: UUID | None = None
    memory_id: UUID | None = None
    evaluation: Mapping[str, Any] = field(default_factory=dict, repr=False)


def memory_workflow() -> Path:
    return _bundled_skills_dir() / "workflows" / "evaluate-memory"


@dataclass(frozen=True)
class ActiveArtifacts:
    """Resolved per-turn settings, RLM state, and per-target ReAnchor decision LMs."""

    settings: Settings
    rlm_state: dict[str, Any] | None
    skills_decision_lm: dspy.BaseLM | None = None
    memory_decision_lm: dspy.BaseLM | None = None


@dataclass(frozen=True)
class BuiltinDatasetSummaryData:
    id: str
    name: str
    target: OptimizationTarget
    row_count: int
    size_bytes: int
    sha256: str
    summary_json: dict[str, Any]


@dataclass(frozen=True)
class OverviewTargetData:
    target: OptimizationTarget
    active_promotion: store.OptimizationPromotion | None
    previous_promotion: store.OptimizationPromotion | None
    latest_scored_job: store.OptimizationJob | None
    latest_job: store.OptimizationJob | None
    active_job: store.OptimizationJob | None


@dataclass(frozen=True)
class OverviewData:
    workspace_overrides: dict[str, Any]
    targets: dict[OptimizationTarget, OverviewTargetData]
    jobs_by_id: dict[UUID, store.OptimizationJob]
    provider_names: dict[UUID, str]


_LOOP_SHA_LOCKS: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, weakref.WeakValueDictionary[str, asyncio.Lock]
] = weakref.WeakKeyDictionary()
_BUILTIN_SUMMARY_CACHE: dict[
    tuple[str, str, int, int, tuple[tuple[str, tuple[str, str | None]], ...]],
    BuiltinDatasetSummaryData,
] = {}


def _sha_lock(key: str) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    locks = _LOOP_SHA_LOCKS.get(loop)
    if locks is None:
        locks = weakref.WeakValueDictionary()
        _LOOP_SHA_LOCKS[loop] = locks
    lock = locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        locks[key] = lock
    return lock


def backend_root() -> Path:
    return Path(__file__).resolve().parents[2]


def resolve_eval_datasets_dir(settings: Settings) -> Path:
    configured = settings.eval_datasets_dir
    if configured.is_absolute() or configured.is_dir():
        return configured.resolve()
    candidate = backend_root() / configured
    if candidate.is_dir():
        return candidate.resolve()
    packaged = Path(__file__).with_name("eval_datasets")
    if configured == Path("eval_datasets") and packaged.is_dir():
        return packaged
    return configured


def resolve_skills_dir(settings: Settings) -> Path:
    configured = settings.skills_dir
    if configured.is_absolute() or configured.is_dir():
        return configured.resolve()
    candidate = backend_root() / configured
    return candidate.resolve() if candidate.is_dir() else configured


def coerce_target(value: str) -> OptimizationTarget:
    if value == "rlm":
        return "rlm"
    if value == "skills":
        return "skills"
    if value == "memory":
        return "memory"
    raise ValueError(f"Unsupported optimization target: {value!r}")


def env_path_for_target(settings: Settings, target: OptimizationTarget) -> str | None:
    if target == "rlm":
        return str(settings.optimized_program_path) if settings.optimized_program_path else None
    if target == "skills":
        return str(settings.skill_selector_path) if settings.skill_selector_path else None
    return str(settings.memory_gate_path) if settings.memory_gate_path else None


def daytona_volume_enabled(settings: Settings, *, daytona: object) -> bool:
    return bool(
        daytona is not None
        and (settings.daytona_service_key or settings.daytona_api_key).get_secret_value().strip()
        and settings.daytona_dataset_volume.strip()
    )


def optimization_experiment(settings: Settings) -> str:
    return f"{settings.mlflow_experiment}-optimization"


def mlflow_run_url(
    runtime: OptimizationRuntimeLike,
    experiment_name: str | None,
    run_id: str | None,
) -> str | None:
    """Return an MLflow UI run URL only when tracking URI and matching experiment ID are known."""
    tracking_uri = runtime.settings.mlflow_tracking_uri
    experiments = {
        runtime.settings.mlflow_experiment: runtime.mlflow_experiment_id,
        optimization_experiment(runtime.settings): runtime.mlflow_optimization_experiment_id,
    }
    exp_id = experiments.get(experiment_name or runtime.settings.mlflow_experiment)
    if not tracking_uri or not run_id or not exp_id:
        return None
    try:
        uri = urlsplit(tracking_uri)
        if uri.scheme not in {"http", "https"} or not uri.hostname or uri.username is not None:
            return None
    except ValueError:
        return None
    return urlunsplit(
        (
            uri.scheme,
            uri.netloc,
            uri.path.rstrip("/") + "/",
            "",
            f"/experiments/{quote(exp_id, safe='')}/runs/{quote(run_id, safe='')}",
        )
    )


# ---------------------------------------------------------------------------
# Private 0700 host SHA-256 cache (artifacts & datasets)
# ---------------------------------------------------------------------------


def ensure_private_cache_dir(cache_dir: Path) -> Path:
    cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name == "posix":
        with suppress(OSError):
            os.chmod(cache_dir, 0o700)
    return cache_dir


def _verify_cached_file(path: Path, expected_sha256: str, expected_size: int | None = None) -> bool:
    if not path.is_file():
        return False
    try:
        if expected_size is not None and path.stat().st_size != expected_size:
            return False
        with path.open("rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest() == expected_sha256
    except OSError:
        return False


def _create_temp_path_in_cache(cache_dir: Path, prefix: str) -> Path:
    ensure_private_cache_dir(cache_dir)
    with NamedTemporaryFile(dir=cache_dir, prefix=prefix, suffix=".tmp", delete=False) as tmp:
        tmp_path = Path(tmp.name)
    if os.name == "posix":
        with suppress(OSError):
            os.chmod(tmp_path, 0o600)
    return tmp_path


def _write_private_file_atomic(directory: Path, target: Path, data: bytes) -> Path:
    ensure_private_cache_dir(directory)
    tmp_path = _create_temp_path_in_cache(directory, f"{target.stem[:12]}-")
    try:
        tmp_path.write_bytes(data)
        if os.name == "posix":
            with suppress(OSError):
                os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, target)
    except BaseException:
        with suppress(OSError):
            tmp_path.unlink()
        raise
    return target


def _write_private_secret_file(path: Path, text_content: str) -> Path:
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(path, flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text_content)
    except BaseException:
        with suppress(OSError):
            path.unlink()
        raise
    if os.name == "posix":
        with suppress(OSError):
            os.chmod(path, 0o600)
    return path


async def materialize_artifact(
    runtime: OptimizationRuntimeLike,
    *,
    object_key: str,
    sha256: str,
    size_bytes: int,
) -> Path:
    """Download and SHA-256 verify an optimization artifact into the 0700 host cache."""
    async with _sha_lock(f"artifact:{sha256}"):
        cache_dir = await asyncio.to_thread(ensure_private_cache_dir, runtime.artifact_cache_dir)
        cached = cache_dir / f"{sha256}.json"
        if await asyncio.to_thread(_verify_cached_file, cached, sha256, size_bytes):
            return cached
        tmp_path = await asyncio.to_thread(_create_temp_path_in_cache, cache_dir, f"{sha256[:12]}-")
        try:
            await runtime.storage.download(object_key, tmp_path, sha256=sha256, size=size_bytes)
            if os.name == "posix":
                await asyncio.to_thread(os.chmod, tmp_path, 0o600)
            await asyncio.to_thread(os.replace, tmp_path, cached)
        except BaseException:
            with suppress(OSError):
                await asyncio.to_thread(tmp_path.unlink, True)
            raise
        return cached


async def cache_dataset_bytes(cache_dir: Path, sha256: str, raw_bytes: bytes) -> Path:
    """Store verified dataset bytes in the private 0700 host SHA-256 cache."""
    async with _sha_lock(f"dataset:{sha256}"):
        cached = cache_dir / f"{sha256}.jsonl"
        if await asyncio.to_thread(_verify_cached_file, cached, sha256, len(raw_bytes)):
            return cached
        return await asyncio.to_thread(_write_private_file_atomic, cache_dir, cached, raw_bytes)


async def evict_cached_dataset(cache_dir: Path, sha256: str) -> None:
    async with _sha_lock(f"dataset:{sha256}"):
        await asyncio.to_thread((cache_dir / f"{sha256}.jsonl").unlink, missing_ok=True)


async def materialize_dataset_bytes(
    runtime: OptimizationRuntimeLike,
    record: store.OptimizationDataset,
) -> tuple[bytes, Path]:
    """Read dataset bytes from host SHA cache, falling back to Neon S3 or Daytona Volume."""
    async with _sha_lock(f"dataset:{record.sha256}"):
        cache_dir = await asyncio.to_thread(ensure_private_cache_dir, runtime.artifact_cache_dir)
        cached = cache_dir / f"{record.sha256}.jsonl"
        if await asyncio.to_thread(_verify_cached_file, cached, record.sha256, record.size_bytes):
            raw = await asyncio.to_thread(cached.read_bytes)
            return raw, cached

        if record.storage_backend == "daytona_volume":
            raw = await interpreter.read_volume_dataset(
                runtime.settings.model_copy(
                    update={"daytona_dataset_volume": record.storage_volume}
                )
                if record.storage_volume
                else runtime.settings,
                record.object_key,
                daytona=runtime.volume_daytona or runtime.daytona,
            )
            digest = await asyncio.to_thread(lambda: hashlib.sha256(raw).hexdigest())
            if len(raw) != record.size_bytes or digest != record.sha256:
                raise StorageIntegrityError("Daytona volume dataset integrity check failed")
            await asyncio.to_thread(_write_private_file_atomic, cache_dir, cached, raw)
            return raw, cached

        tmp_path = await asyncio.to_thread(
            _create_temp_path_in_cache, cache_dir, f"ds-{record.sha256[:12]}-"
        )
        try:
            await runtime.storage.download(
                record.object_key,
                tmp_path,
                sha256=record.sha256,
                size=record.size_bytes,
            )
            if os.name == "posix":
                await asyncio.to_thread(os.chmod, tmp_path, 0o600)
            await asyncio.to_thread(os.replace, tmp_path, cached)
            raw = await asyncio.to_thread(cached.read_bytes)
        except BaseException:
            with suppress(OSError):
                await asyncio.to_thread(tmp_path.unlink, True)
            raise
        return raw, cached


# ---------------------------------------------------------------------------
# Dataset storage dispatch & built-in summary cache
# ---------------------------------------------------------------------------


def builtin_dataset_path(
    settings: Settings, dataset_id: str
) -> tuple[OptimizationTarget, Path] | None:
    builtin = opt_datasets.BUILTIN_DATASETS.get(dataset_id)
    if builtin is None:
        return None
    target, filename = builtin
    return target, resolve_eval_datasets_dir(settings) / filename


def summarize_builtin_dataset(
    target: OptimizationTarget,
    dataset_id: str,
    path: Path,
    skill_names: SkillLabelNames,
) -> BuiltinDatasetSummaryData | None:
    """Summarize a built-in dataset file, caching by (path, target, mtime_ns, size, skills)."""
    if not path.is_file():
        return None
    try:
        stat = path.stat()
    except OSError:
        return None
    skills_key = tuple(sorted(skill_names.items()))
    cache_key = (str(path.resolve()), target, stat.st_mtime_ns, stat.st_size, skills_key)
    cached = _BUILTIN_SUMMARY_CACHE.get(cache_key)
    if cached is not None:
        return cached

    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    rows, summary = opt_datasets.validate_and_summarize_jsonl(
        raw,
        target,
        skill_names,
        strict_secrets=False,
        enforce_min_rows=False,
    )
    result = BuiltinDatasetSummaryData(
        id=dataset_id,
        name=opt_datasets.CHALLENGE_DATASET_NAME
        if dataset_id == opt_datasets.CHALLENGE_DATASET_ID
        else path.name,
        target=target,
        row_count=len(rows),
        size_bytes=len(raw),
        sha256=digest,
        summary_json=summary,
    )
    if len(_BUILTIN_SUMMARY_CACHE) >= 32:
        _BUILTIN_SUMMARY_CACHE.clear()
    _BUILTIN_SUMMARY_CACHE[cache_key] = result
    return result


async def store_dataset_bytes(
    runtime: OptimizationRuntimeLike,
    *,
    dataset_id: UUID,
    raw_bytes: bytes,
    storage_backend: store.OptimizationStorageBackend,
) -> tuple[str, str | None, str, int]:
    """Write validated dataset bytes to Neon S3 or Daytona Volume and warm the host SHA cache.

    Returns ``(object_key, storage_volume, sha256, size_bytes)``.
    """
    if storage_backend == "daytona_volume":
        rel_path = f"datasets/{dataset_id}.jsonl"
        storage_volume, object_key = await interpreter.write_volume_dataset(
            runtime.settings,
            rel_path,
            raw_bytes,
            daytona=runtime.volume_daytona or runtime.daytona,
        )
        digest = await asyncio.to_thread(lambda: hashlib.sha256(raw_bytes).hexdigest())
        size_bytes = len(raw_bytes)
    else:
        object_key = runtime.storage.optimization_dataset_key(dataset_id)
        storage_volume = None

        def _stage_file(temp_dir: str) -> Path:
            local = Path(temp_dir) / "dataset.jsonl"
            local.write_bytes(raw_bytes)
            return local

        with TemporaryDirectory(prefix="fleet-opt-ds-") as temporary:
            local_path = await asyncio.to_thread(_stage_file, temporary)
            digest, size_bytes = await runtime.storage.put_object(object_key, local_path)

    with suppress(OSError):
        await cache_dataset_bytes(runtime.artifact_cache_dir, digest, raw_bytes)
    return object_key, storage_volume, digest, size_bytes


async def delete_dataset_from_backend(
    runtime: OptimizationRuntimeLike,
    *,
    storage_backend: str,
    object_key: str,
    storage_volume: str | None = None,
) -> None:
    if storage_backend == "daytona_volume":
        await interpreter.delete_volume_dataset(
            runtime.settings.model_copy(update={"daytona_dataset_volume": storage_volume})
            if storage_volume
            else runtime.settings,
            object_key,
            daytona=runtime.volume_daytona or runtime.daytona,
        )
    else:
        await runtime.storage.delete_object(object_key)


# ---------------------------------------------------------------------------
# Per-turn active artifact & per-target ReAnchor decision LM resolution
# ---------------------------------------------------------------------------


async def _promoted_rlm_state(
    runtime: OptimizationRuntimeLike, settings: Settings, promotion: store.OptimizationPromotion
) -> dict[str, Any]:
    if promotion.program_kind == "flex":
        raise ValueError("A Flex promotion cannot supply RLM state")
    digest = promotion.artifact_sha256
    cached = runtime.rlm_state_cache.get(digest)
    if cached is not None:
        return cached
    path = await materialize_artifact(
        runtime,
        object_key=promotion.artifact_object_key,
        sha256=digest,
        size_bytes=promotion.artifact_size_bytes,
    )
    state = await asyncio.to_thread(agent.read_rlm_state, path, settings, runtime.sub_lm)
    if len(runtime.rlm_state_cache) >= 8:
        runtime.rlm_state_cache.pop(next(iter(runtime.rlm_state_cache)))
    runtime.rlm_state_cache[digest] = state
    return state


async def fallback_rlm_incumbent(runtime: OptimizationRuntimeLike) -> RlmIncumbent:
    state = runtime.optimized_program_state
    canonical = await asyncio.to_thread(
        agent.canonical_rlm_state, runtime.settings, runtime.sub_lm, state
    )
    return snapshot(canonical, source="configured" if state is not None else "default")


async def _resolve_rlm_incumbent(runtime: OptimizationRuntimeLike) -> RlmIncumbent:
    promotions = await store.list_active_optimization_promotions(runtime.sessionmaker)
    if (promotion := promotions.get("rlm")) is None:
        return await fallback_rlm_incumbent(runtime)
    state = await _promoted_rlm_state(runtime, runtime.settings, promotion)
    canonical = await asyncio.to_thread(
        agent.canonical_rlm_state, runtime.settings, runtime.sub_lm, state
    )
    return snapshot(
        canonical,
        source="promotion",
        promotion_id=promotion.id,
        artifact_sha256=promotion.artifact_sha256,
    )


async def _admission_incumbent(
    runtime: OptimizationRuntimeLike, spec: JobRunSpec
) -> RlmIncumbent | None:
    if spec.target != "rlm" or spec.program_kind != "rlm":
        return None
    try:
        return await _resolve_rlm_incumbent(runtime)
    except Exception as error:
        _LOG.warning("Could not verify the serving RLM for admission (%s)", type(error).__name__)
        raise JobAdmissionError("The serving RLM could not be verified") from error


async def _comparison_candidate(
    runtime: OptimizationRuntimeLike,
    job_id: UUID | None,
    incumbent: RlmIncumbent | None,
    *,
    dataset_name: str,
    config: Mapping[str, Any],
) -> tuple[Path | None, Mapping[str, Any] | None]:
    if job_id is None:
        return None, None
    job = await store.get_optimization_job(runtime.sessionmaker, job_id)
    if job is None:
        raise JobAdmissionError("Search run not found", not_found=True)
    report = job.report_json or {}
    if (
        job.target != "rlm"
        or job.status != "completed"
        or job.dataset_name != dataset_name
        or report.get("evaluation_mode") != "search"
        or not job.artifact_object_key
        or not job.artifact_sha256
        or job.artifact_size_bytes is None
        or report.get("candidate_sha256") != job.artifact_sha256
    ):
        raise JobAdmissionError("Select a completed search with a saved candidate for this dataset")
    if incumbent is None or report.get("rlm_incumbent") != incumbent.identity.model_dump(
        mode="json"
    ):
        raise JobAdmissionError(
            "The search candidate used a different incumbent. Run a fresh search."
        )
    original = job.config_json or {}
    for key in (
        "seed",
        "num_threads",
        "holdout_repeats",
        "disable_cache",
        "local_interpreter",
        "daytona_exec_timeout_seconds",
        "llm_model",
        "sub_llm_model",
        "models",
    ):
        if original.get(key) != config.get(key):
            raise JobAdmissionError(f"Search setting {key} has changed. Run a fresh search.")
    if not (report.get("provenance") or {}).get("search_binding"):
        raise JobAdmissionError("Search lacks frozen settings. Run a fresh search.")
    try:
        candidate = await materialize_artifact(
            runtime,
            object_key=job.artifact_object_key,
            sha256=job.artifact_sha256,
            size_bytes=job.artifact_size_bytes,
        )
    except (OSError, StorageError) as error:
        _LOG.warning(
            "Could not verify the search candidate for %s (%s)", job_id, type(error).__name__
        )
        raise JobAdmissionError(
            "The search candidate could not be retrieved or verified"
        ) from error
    return candidate.absolute(), report


def _validate_artifact_sync(
    settings: Settings,
    sub_lm: dspy.BaseLM,
    target: OptimizationTarget,
    path: Path,
    decision_model: str | None,
) -> None:
    if target == "skills":
        read_skill_calibration(path).validate_decision_model(decision_model)
        return
    if target == "rlm":
        agent.read_rlm_state(path, settings, sub_lm)
    else:
        if not isinstance(json.loads(path.read_text(encoding="utf-8")), dict):
            raise ValueError("Artifact file must contain a JSON object")
        dspy.Predict(agent.MemoryGate).load(path)


async def validate_artifact_before_promote(
    runtime: OptimizationRuntimeLike,
    *,
    target: OptimizationTarget,
    object_key: str,
    sha256: str,
    size_bytes: int,
    decision_model: str | None,
) -> Path:
    """Materialize and validate an artifact off the event loop before live promotion."""
    path = await materialize_artifact(
        runtime,
        object_key=object_key,
        sha256=sha256,
        size_bytes=size_bytes,
    )
    await asyncio.to_thread(
        _validate_artifact_sync,
        runtime.settings,
        runtime.sub_lm,
        target,
        path,
        decision_model,
    )
    return path


async def _resolve_promotion_decision_lm(
    runtime: OptimizationRuntimeLike,
    promo: store.OptimizationPromotion,
    effective: Settings,
) -> dspy.BaseLM | None:
    """Resolve a ReAnchor promotion's pinned (decision_provider_id, resolved_decision_model)."""
    if promo.decision_provider_id is not None:
        provider = await store.get_llm_provider(runtime.sessionmaker, promo.decision_provider_id)
        if provider is not None:
            api_key: str | None = None
            if provider.api_key_ciphertext:
                api_key = llm_registry.decrypt_secret(provider.api_key_ciphertext, runtime.settings)
            model_id = (
                (promo.resolved_decision_model or "").strip()
                or (provider.default_model or "").strip()
                or effective.decision_model
            )
            return llm_registry.build_dspy_lm(
                cast(llm_registry.ProviderDialect, provider.dialect),
                cast(llm_registry.ProviderApiMode, provider.api_mode),
                model_id,
                api_key=api_key,
                base_url=provider.base_url,
            )
        _LOG.warning(
            "Active %s promotion %s references missing provider %s; falling back to model ID",
            promo.target,
            promo.id,
            promo.decision_provider_id,
        )

    pinned_model = (promo.resolved_decision_model or "").strip()
    if not pinned_model or pinned_model == effective.decision_model:
        return None
    if pinned_model == runtime.settings.decision_model:
        return runtime.decision_lm
    return dspy.LM(pinned_model)


async def resolve_active_artifacts(
    runtime: OptimizationRuntimeLike,
    effective: Settings,
) -> ActiveArtifacts:
    """Overlay live promoted artifacts & per-target ReAnchor LMs without blocking or crashing."""
    try:
        promotions = await store.list_active_optimization_promotions(runtime.sessionmaker)
    except Exception as error:
        _LOG.warning(
            "Could not load active optimization promotions (%s); using env/default artifacts",
            type(error).__name__,
        )
        return ActiveArtifacts(settings=effective, rlm_state=runtime.optimized_program_state)

    updated = effective
    rlm_state = runtime.optimized_program_state
    skills_decision_lm: dspy.BaseLM | None = None
    memory_decision_lm: dspy.BaseLM | None = None

    if (skills_promo := promotions.get("skills")) is not None:
        try:
            path = await materialize_artifact(
                runtime,
                object_key=skills_promo.artifact_object_key,
                sha256=skills_promo.artifact_sha256,
                size_bytes=skills_promo.artifact_size_bytes,
            )
            calibration = await asyncio.to_thread(read_skill_calibration, path)
            calibration.validate_decision_model(skills_promo.resolved_decision_model)
            skills_decision_lm = await _resolve_promotion_decision_lm(
                runtime, skills_promo, updated
            )
            updated = updated.model_copy(update={"skill_selector_path": path})
        except Exception as error:
            _LOG.warning(
                "Could not materialize promoted skills artifact %s (%s); "
                "falling back to env/default",
                skills_promo.artifact_sha256[:12],
                type(error).__name__,
            )

    if (memory_promo := promotions.get("memory")) is not None:
        try:
            path = await materialize_artifact(
                runtime,
                object_key=memory_promo.artifact_object_key,
                sha256=memory_promo.artifact_sha256,
                size_bytes=memory_promo.artifact_size_bytes,
            )
            memory_decision_lm = await _resolve_promotion_decision_lm(
                runtime, memory_promo, updated
            )
            updated = updated.model_copy(update={"memory_gate_path": path})
        except Exception as error:
            _LOG.warning(
                "Could not materialize promoted memory artifact %s (%s); "
                "falling back to env/default",
                memory_promo.artifact_sha256[:12],
                type(error).__name__,
            )

    if (rlm_promo := promotions.get("rlm")) is not None:
        if rlm_promo.program_kind == "flex":
            _LOG.warning(
                "Skipping active RLM promotion %s with unsupported program_kind='flex'",
                rlm_promo.id,
            )
        else:
            try:
                rlm_state = await _promoted_rlm_state(runtime, updated, rlm_promo)
            except Exception as error:
                _LOG.warning(
                    "Could not materialize promoted RLM artifact %s (%s); "
                    "falling back to env/default",
                    rlm_promo.artifact_sha256[:12],
                    type(error).__name__,
                )

    return ActiveArtifacts(
        settings=updated,
        rlm_state=rlm_state,
        skills_decision_lm=skills_decision_lm,
        memory_decision_lm=memory_decision_lm,
    )


# ---------------------------------------------------------------------------
# Single-session overview query (no N+1, no 100-row cutoff)
# ---------------------------------------------------------------------------


async def load_overview_data(sessionmaker: store.SessionFactory) -> OverviewData:
    """Fetch workspace overrides, active/previous promotions, latest & active jobs in 1 session."""
    async with sessionmaker() as db:
        settings_row = await db.get(store.WorkspaceSettings, 1)
        overrides = (
            dict(settings_row.overrides_json or {})
            if settings_row is not None and settings_row.overrides_json
            else {}
        )

        active_promos = list(
            await db.scalars(
                select(store.OptimizationPromotion).where(
                    store.OptimizationPromotion.active.is_(True)
                )
            )
        )
        active_by_target: dict[str, store.OptimizationPromotion] = {
            row.target: row for row in active_promos
        }

        previous_by_target: dict[str, store.OptimizationPromotion] = {}
        if active_by_target:
            prev_conditions = [
                (store.OptimizationPromotion.target == target)
                & store.OptimizationPromotion.active.is_(False)
                & (
                    tuple_(
                        store.OptimizationPromotion.promoted_at,
                        store.OptimizationPromotion.id,
                    )
                    < tuple_(promo.promoted_at, promo.id)
                )
                for target, promo in active_by_target.items()
            ]
            prev_rows = list(
                await db.scalars(
                    select(store.OptimizationPromotion)
                    .distinct(store.OptimizationPromotion.target)
                    .where(or_(*prev_conditions))
                    .order_by(
                        store.OptimizationPromotion.target,
                        store.OptimizationPromotion.promoted_at.desc(),
                        store.OptimizationPromotion.id.desc(),
                    )
                )
            )
            previous_by_target = {row.target: row for row in prev_rows}

        job = store.OptimizationJob
        latest_query = (
            select(job)
            .distinct(job.target)
            .order_by(job.target, job.created_at.desc(), job.id.desc())
        )
        latest_rows = list(await db.scalars(latest_query))
        latest_by_target = {row.target: row for row in latest_rows}
        scored_rows = await db.scalars(
            latest_query.where(job.status == "completed", job.optimized_score.is_not(None))
        )
        scored_by_target = {row.target: row for row in scored_rows}

        active_job_rows = list(
            await db.scalars(
                select(store.OptimizationJob).where(
                    store.OptimizationJob.status.in_(("queued", "running"))
                )
            )
        )
        active_job_by_target: dict[str, store.OptimizationJob] = {
            row.target: row for row in active_job_rows
        }

        jobs_by_id: dict[UUID, store.OptimizationJob] = {
            job.id: job for job in (*latest_rows, *active_job_rows)
        }
        promo_job_ids = {
            promo.job_id
            for promo in (*active_by_target.values(), *previous_by_target.values())
            if promo.job_id not in jobs_by_id
        }
        if promo_job_ids:
            extra_jobs = list(
                await db.scalars(
                    select(store.OptimizationJob).where(store.OptimizationJob.id.in_(promo_job_ids))
                )
            )
            for job in extra_jobs:
                jobs_by_id[job.id] = job

        provider_ids = {
            promo.decision_provider_id
            for promo in (*active_by_target.values(), *previous_by_target.values())
            if promo.decision_provider_id is not None
        }
        provider_names: dict[UUID, str] = {}
        if provider_ids:
            rows = (
                await db.execute(
                    select(store.LLMProvider.id, store.LLMProvider.name).where(
                        store.LLMProvider.id.in_(provider_ids)
                    )
                )
            ).all()
            provider_names = {pid: name for pid, name in rows}

    targets: dict[OptimizationTarget, OverviewTargetData] = {}
    for target in opt_datasets.VALID_OPT_TARGETS:
        targets[target] = OverviewTargetData(
            target=target,
            active_promotion=active_by_target.get(target),
            previous_promotion=previous_by_target.get(target),
            latest_job=latest_by_target.get(target),
            latest_scored_job=scored_by_target.get(target),
            active_job=active_job_by_target.get(target),
        )
    return OverviewData(
        workspace_overrides=overrides,
        targets=targets,
        jobs_by_id=jobs_by_id,
        provider_names=provider_names,
    )


# ---------------------------------------------------------------------------
# Ephemeral Neon branch lifecycle
# ---------------------------------------------------------------------------


def _neon_db_and_role(settings: Settings) -> tuple[str, str]:
    for raw_url in (settings.database_url, settings.database_direct_url):
        if not raw_url:
            continue
        try:
            parsed = urlsplit(raw_url)
        except ValueError:
            continue
        db_name = unquote(parsed.path.lstrip("/")) if parsed.path else ""
        role_name = unquote(parsed.username) if parsed.username else ""
        if db_name or role_name:
            return db_name or "neondb", role_name or "neondb_owner"
    return "neondb", "neondb_owner"


async def create_ephemeral_neon_branch(
    settings: Settings,
    target: store.OptimizationJobTarget,
    job_id: UUID,
) -> tuple[str, str]:
    """Create a temporary Neon branch and return (branch_id, connection_uri)."""
    api_key = settings.neon_api_key.get_secret_value() if settings.neon_api_key else ""
    project_id = (settings.neon_project_id or "").strip()
    if not api_key or not project_id:
        raise RuntimeError("Auto ephemeral Neon branch is not configured")
    headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}
    expires_at = (datetime.now(UTC) + _EPHEMERAL_BRANCH_TTL).strftime("%Y-%m-%dT%H:%M:%SZ")
    branch_payload: dict[str, Any] = {
        "branch": {
            "name": f"opt-ui-{target}-{job_id.hex[:8]}",
            "expires_at": expires_at,
        },
        "endpoints": [{"type": "read_write"}],
    }
    if settings.neon_parent_branch_id:
        branch_payload["branch"]["parent_id"] = settings.neon_parent_branch_id

    db_name, role_name = _neon_db_and_role(settings)
    proj_quoted = quote(project_id, safe="")

    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post(
            f"{NEON_API_BASE}/projects/{proj_quoted}/branches",
            headers=headers,
            json=branch_payload,
        )
        resp.raise_for_status()
        created = resp.json()
        branch = created.get("branch") or {}
        branch_id = str(branch.get("id") or "")
        if not branch_id:
            raise RuntimeError("Neon REST API did not return a branch ID")
        try:
            uri_resp = await client.get(
                f"{NEON_API_BASE}/projects/{proj_quoted}/connection_uri",
                headers=headers,
                params={
                    "branch_id": branch_id,
                    "database_name": db_name,
                    "role_name": role_name,
                },
            )
            uri_resp.raise_for_status()
            uri = str((uri_resp.json() or {}).get("uri") or "")
            if not uri:
                raise RuntimeError("Neon REST API did not return a connection URI")
            return branch_id, uri
        except BaseException:
            await delete_ephemeral_neon_branch(settings, branch_id)
            raise


async def delete_ephemeral_neon_branch(settings: Settings, branch_id: str) -> None:
    """Delete an ephemeral Neon branch, verifying HTTP status and logging loudly on failure."""
    api_key = settings.neon_api_key.get_secret_value() if settings.neon_api_key else ""
    project_id = (settings.neon_project_id or "").strip()
    if not api_key or not project_id or not branch_id:
        return
    headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            proj = quote(project_id, safe="")
            branch = quote(branch_id, safe="")
            resp = await client.delete(
                f"{NEON_API_BASE}/projects/{proj}/branches/{branch}",
                headers=headers,
            )
            if resp.status_code != 404:
                resp.raise_for_status()
    except httpx.HTTPStatusError as error:
        _LOG.error(
            "Failed to delete ephemeral Neon branch %s (HTTP %s)",
            branch_id,
            error.response.status_code,
        )
    except Exception as error:
        _LOG.error(
            "Failed to delete ephemeral Neon branch %s (%s)",
            branch_id,
            type(error).__name__,
        )


# ---------------------------------------------------------------------------
# Job admission
# ---------------------------------------------------------------------------


class JobAdmissionError(ValueError):
    """A job could not be admitted with the requested dataset or database."""

    def __init__(self, message: str, *, not_found: bool = False) -> None:
        super().__init__(message)
        self.not_found = not_found


@dataclass(frozen=True)
class _JobDataset:
    source: store.OptimizationDatasetSource
    name: str
    path: Path | None = None
    record: store.OptimizationDataset | None = None


def _select_builtin_job_dataset(
    target: OptimizationTarget, path: Path, *, explicit: bool
) -> _JobDataset:
    if path.is_file():
        return _JobDataset("builtin", path.name, path=path)
    if explicit:
        raise JobAdmissionError("Built-in dataset file not found", not_found=True)
    if target != "rlm":
        raise JobAdmissionError(f"Default dataset {path.name} is missing")
    return _JobDataset("db", "Past Completed Neon Runs")


async def _resolve_job_dataset(
    runtime: OptimizationRuntimeLike, target: OptimizationTarget, requested: str | None
) -> _JobDataset:
    if requested == "db":
        if target != "rlm":
            raise JobAdmissionError(f"Target '{target}' requires a labeled JSONL dataset")
        return _JobDataset("db", "Past Completed Neon Runs")

    builtin_id = f"builtin:{target}" if requested is None else requested
    if (builtin := builtin_dataset_path(runtime.settings, builtin_id)) is not None:
        ds_target, path = builtin
        if ds_target != target:
            raise JobAdmissionError(f"Dataset '{requested}' is for target '{ds_target}'")
        dataset = _select_builtin_job_dataset(target, path, explicit=requested is not None)
        if builtin_id == opt_datasets.CHALLENGE_DATASET_ID:
            return replace(dataset, name=opt_datasets.CHALLENGE_DATASET_NAME)
        return dataset

    assert requested is not None  # every target has a built-in identifier
    try:
        dataset_id = UUID(requested)
    except ValueError as error:
        raise JobAdmissionError("Dataset not found", not_found=True) from error
    dataset = await store.get_optimization_dataset(runtime.sessionmaker, dataset_id)
    if dataset is None:
        raise JobAdmissionError("Dataset not found", not_found=True)
    if dataset.target != target:
        raise JobAdmissionError(f"Dataset '{dataset.name}' is for target '{dataset.target}'")
    return _JobDataset("custom", dataset.name, record=dataset)


def _default_branch_mode(
    custom_url: str, *, auto_ready: bool, configured_url: str
) -> OptimizationBranchMode:
    if custom_url:
        return "custom_branch"
    if auto_ready:
        return "auto_neon"
    if configured_url:
        return "configured_branch"
    raise JobAdmissionError(
        "Configure FLEET_OPTIMIZATION_DATABASE_URL, Neon auto-branching, "
        "or supply a custom branch URL."
    )


async def _resolve_job_branch(
    settings: Settings,
    mode: OptimizationBranchMode | None,
    custom_url: str,
    dataset_source: store.OptimizationDatasetSource,
    *,
    allow_direct_opt_in: bool,
) -> tuple[OptimizationBranchMode, str]:
    auto_ready = bool(
        settings.neon_api_key
        and settings.neon_api_key.get_secret_value()
        and settings.neon_project_id
    )
    configured = settings.optimization_database_url
    configured_url = configured.get_secret_value() if configured is not None else ""
    mode = mode or _default_branch_mode(
        custom_url, auto_ready=auto_ready, configured_url=configured_url
    )
    if mode == "auto_neon":
        if not auto_ready:
            raise JobAdmissionError(
                "Auto ephemeral Neon branch requires FLEET_NEON_API_KEY and FLEET_NEON_PROJECT_ID"
            )
        return mode, settings.database_direct_url

    if mode == "direct_readonly":
        if not allow_direct_opt_in:
            raise JobAdmissionError(
                "Explicit allow_direct_opt_in=true confirmation is required for direct DB mode"
            )
        if dataset_source == "db":
            raise JobAdmissionError(
                "Direct DB mode is only allowed for read-only JSONL dataset evaluations"
            )
        return mode, settings.database_direct_url

    if mode == "configured_branch":
        if not configured_url:
            raise JobAdmissionError("FLEET_OPTIMIZATION_DATABASE_URL is not configured")
        url = configured_url
        primary_message = (
            "FLEET_OPTIMIZATION_DATABASE_URL points to the primary serving database; "
            "use an isolated branch"
        )
    else:
        if not custom_url:
            raise JobAdmissionError("Supply custom_database_url when branch_mode is custom_branch")
        url = await asyncio.to_thread(
            llm_registry.validate_database_url,
            custom_url,
            allow_private=settings.allow_private_llm_endpoints,
        )
        primary_message = (
            "Custom database URL matches the primary serving database; "
            "pass an isolated Neon branch URL"
        )

    if opt_datasets.same_db_endpoint(url, settings):
        raise JobAdmissionError(primary_message)
    return mode, url


def _job_config_snapshot(
    spec: JobRunSpec, effective: Settings, mode: OptimizationBranchMode | None
) -> dict[str, Any]:
    is_rlm = spec.target == "rlm"
    models = {role: credential.model for role, credential in spec.role_credentials.items()}
    snapshot: dict[str, Any] = {
        "program_kind": spec.program_kind if is_rlm else None,
        "rlm_experiment": spec.rlm_experiment if is_rlm else None,
        "gepa_component_selector": spec.gepa_component_selector if is_rlm else None,
        "comparison_job_id": str(spec.comparison_job_id) if spec.comparison_job_id else None,
        "branch_mode": mode,
        "train_ratio": spec.train_ratio,
        "val_ratio": spec.val_ratio,
        "seed": spec.seed,
        "auto": spec.auto,
        "max_metric_calls": spec.max_metric_calls if is_rlm and spec.auto is None else None,
        "num_threads": spec.num_threads if is_rlm else None,
        "daytona_exec_timeout_seconds": effective.daytona_exec_timeout_seconds,
        "holdout_repeats": spec.holdout_repeats if is_rlm else None,
        "disable_cache": spec.disable_cache if is_rlm else None,
        "local_interpreter": spec.local_interpreter if is_rlm else None,
        "force": spec.force,
        "llm_model": models.get("root_lm", effective.llm_model),
        "sub_llm_model": models.get("sub_lm", effective.sub_llm_model),
        "decision_model": models.get("decision_lm", effective.decision_model),
    }
    if spec.role_credentials:
        snapshot["models"] = {
            role: credential.to_provenance() for role, credential in spec.role_credentials.items()
        }
    return snapshot


async def admit_optimization_job(
    runtime: OptimizationRuntimeLike,
    spec: JobRunSpec,
    *,
    effective: Settings,
    dataset_id: str | None,
    branch_mode: OptimizationBranchMode | None,
    custom_database_url: SecretStr | None,
    allow_direct_opt_in: bool,
) -> store.OptimizationJob:
    """Admit one durable job before registering its local supervisor."""
    mode: OptimizationBranchMode | None = None
    url: str | None = None
    if spec.target == "skill_revision":
        dataset = _JobDataset("builtin", SKILL_REVISION_BENCHMARK)
    else:
        dataset = (
            _JobDataset("builtin", str(spec.evaluation["benchmark"]))
            if spec.target == "procedure_memory"
            else await _resolve_job_dataset(runtime, spec.target, dataset_id)
        )
        custom_url = custom_database_url.get_secret_value().strip() if custom_database_url else ""
        try:
            mode, url = await _resolve_job_branch(
                runtime.settings,
                branch_mode,
                custom_url,
                dataset.source,
                allow_direct_opt_in=allow_direct_opt_in,
            )
        except llm_registry.EndpointValidationError as error:
            raise JobAdmissionError(str(error)) from error
    config_snapshot = _job_config_snapshot(spec, effective, mode)
    incumbent = await _admission_incumbent(runtime, spec)
    candidate, search_report = await _comparison_candidate(
        runtime,
        spec.comparison_job_id,
        incumbent,
        config=config_snapshot,
        dataset_name=dataset.name,
    )
    spec = replace(spec, comparison_candidate=candidate, search_report=search_report)
    if incumbent is not None:
        config_snapshot["rlm_incumbent"] = incumbent.identity.model_dump(mode="json")
    if spec.memory_id is not None:
        config_snapshot["evaluation_fingerprint"] = spec.evaluation["fingerprint"]

    async def create_row() -> store.OptimizationJob:
        return await store.create_optimization_job(
            runtime.sessionmaker,
            target=spec.target,
            program_kind=spec.program_kind if spec.target == "rlm" else None,
            dataset_source=dataset.source,
            dataset_name=dataset.name,
            dataset_id=dataset.record.id if dataset.record is not None else None,
            decision_provider_id=spec.decision_provider_id,
            memory_id=spec.memory_id,
            expected_memory_content=spec.evaluation.get("content"),
            config_json=config_snapshot,
            mlflow_experiment=optimization_experiment(runtime.settings),
            rlm_incumbent=incumbent.identity if incumbent is not None else None,
        )

    try:
        try:
            job = await create_row()
        except store.OptimizationJobBusyError:
            reaped = await store.reap_stale_optimization_jobs(
                runtime.sessionmaker, runtime.settings.optimization_heartbeat_stale_seconds
            )
            if reaped <= 0:
                raise
            job = await create_row()
    except LookupError as error:
        raise JobAdmissionError(str(error), not_found=True) from error
    except store.MemoryEvaluationConflictError as error:
        raise JobAdmissionError(str(error)) from error

    runtime.optimization_cancel_events[job.id] = asyncio.Event()
    runtime.optimization_tasks[job.id] = asyncio.create_task(
        supervise_optimization_job(
            runtime,
            job.id,
            spec=spec,
            branch_mode=mode,
            effective=effective,
            builtin_dataset_path=dataset.path,
            custom_dataset=dataset.record,
            db_url=url,
            incumbent=incumbent,
        )
    )
    return job


# ---------------------------------------------------------------------------
# Subprocess environment, secret collection, logs, progress, supervision
# ---------------------------------------------------------------------------


def _credential_free_pg_url(raw_url: str) -> str:
    """Return a psycopg URL retaining host/port/db for guard_database_url without credentials."""
    try:
        parsed = urlsplit(opt_datasets.normalize_pg_url(raw_url))
    except ValueError:
        return "postgresql+psycopg://redacted@blocked.invalid/blocked"
    host = parsed.hostname or "blocked.invalid"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port = f":{parsed.port}" if parsed.port is not None else ""
    path = parsed.path or "/neondb"
    return f"postgresql+psycopg://redacted@{host}{port}{path}"


def build_subprocess_env(
    effective: Settings,
    *,
    target: store.OptimizationJobTarget,
    program_kind: Literal["rlm", "flex"],
    local_interpreter: bool,
    decision_credential: ResolvedRoleCredential | None = None,
) -> dict[str, str]:
    """Build an explicit allowlisted environment for the optimizer subprocess."""
    env: dict[str, str] = {}
    for key in _SUBPROCESS_ENV_PASSTHROUGH:
        value = os.environ.get(key)
        if value is not None:
            env[key] = value

    src_dir = str(backend_root() / "src")
    existing_pythonpath = env.get("PYTHONPATH", "")
    pythonpath_parts = [part for part in existing_pythonpath.split(os.pathsep) if part]
    if src_dir not in pythonpath_parts:
        pythonpath_parts.insert(0, src_dir)
    env["PYTHONPATH"] = os.pathsep.join(pythonpath_parts)
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    # Credential-free primary endpoints so Settings loads and guard_database_url remains active
    # without leaking primary Postgres credentials to the subprocess.
    env["FLEET_DATABASE_URL"] = _credential_free_pg_url(effective.database_url)
    env["FLEET_DATABASE_DIRECT_URL"] = _credential_free_pg_url(effective.database_direct_url)

    # Workspace LLM / Decision model config
    env["FLEET_LLM_MODEL"] = effective.llm_model
    env["FLEET_SUB_LLM_MODEL"] = effective.sub_llm_model
    env["FLEET_LLM_API_KEY"] = (
        effective.llm_api_key.get_secret_value() if target == "rlm" else "disabled"
    )
    if effective.llm_base_url:
        env["FLEET_LLM_BASE_URL"] = effective.llm_base_url
    env["FLEET_DECISION_MODEL"] = effective.decision_model
    if typesafe_key := os.environ.get("TYPESAFE_API_KEY"):
        if (
            target == "rlm"
            or decision_credential is None
            or decision_credential.provider_id is None
        ):
            env["TYPESAFE_API_KEY"] = typesafe_key
    if target in {"rlm", "skills", "skill_revision"} and effective.tavily_api_key:
        # Offline web tools replay fixtures. Only skill availability depends on this setting.
        if effective.tavily_api_key.get_secret_value():
            env["TAVILY_API_KEY"] = "available"

    # Workspace RLM / history / timeout tuning overrides & local paths
    env["FLEET_RLM_MAX_ITERS"] = str(effective.rlm_max_iters)
    env["FLEET_RLM_MAX_LLM_CALLS"] = str(effective.rlm_max_llm_calls)
    env["FLEET_RLM_MAX_OUTPUT_CHARS"] = str(effective.rlm_max_output_chars)
    env["FLEET_RLM_MAX_DEPTH"] = str(effective.rlm_max_depth)
    env["FLEET_HISTORY_MAX_TURNS"] = str(effective.history_max_turns)
    env["FLEET_HISTORY_MAX_CHARS"] = str(effective.history_max_chars)
    env["FLEET_DAYTONA_EXEC_TIMEOUT_SECONDS"] = str(effective.daytona_exec_timeout_seconds)
    env["FLEET_SKILLS_DIR"] = str(resolve_skills_dir(effective))
    env["FLEET_EVAL_DATASETS_DIR"] = str(resolve_eval_datasets_dir(effective))

    # MLflow tracking configuration
    if effective.mlflow_tracking_uri:
        env["FLEET_MLFLOW_TRACKING_URI"] = effective.mlflow_tracking_uri
    env["FLEET_MLFLOW_EXPERIMENT"] = optimization_experiment(effective)

    # Daytona credentials ONLY for non-local dspy.RLM runs
    needs_daytona = target in {"procedure_memory", "skill_revision"} or (
        target == "rlm" and program_kind == "rlm" and not local_interpreter
    )
    if needs_daytona:
        env["FLEET_ARTIFACT_MAX_FILES"] = str(effective.artifact_max_files)
        env["FLEET_ARTIFACT_MAX_FILE_BYTES"] = str(effective.artifact_max_file_bytes)
        env["FLEET_ARTIFACT_MAX_TOTAL_BYTES"] = str(effective.artifact_max_total_bytes)
        env["FLEET_ARTIFACT_SCAN_MAX_ENTRIES"] = str(effective.artifact_scan_max_entries)
        env["FLEET_ARTIFACT_SCAN_MAX_BYTES"] = str(effective.artifact_scan_max_bytes)
        env["FLEET_DAYTONA_API_KEY"] = effective.daytona_api_key.get_secret_value()
        env["FLEET_DAYTONA_IMAGE"] = effective.daytona_image
        if effective.daytona_region:
            env["FLEET_DAYTONA_REGION"] = effective.daytona_region
        env["FLEET_DAYTONA_IDLE_TIMEOUT_MINUTES"] = str(effective.daytona_idle_timeout_minutes)
        env["FLEET_DAYTONA_MAX_LIFETIME_MINUTES"] = str(effective.daytona_max_lifetime_minutes)
        env["FLEET_DAYTONA_NETWORK_ALLOW_DOMAINS"] = json.dumps(
            effective.daytona_network_allow_domains
        )
        env["FLEET_DAYTONA_OPTIMIZE_SPOT"] = "true" if effective.daytona_optimize_spot else "false"
        env["FLEET_DAYTONA_OTEL_ENABLED"] = "true" if effective.daytona_otel_enabled else "false"
    else:
        # Satisfy required Settings field without exposing the host Daytona key.
        env["FLEET_DAYTONA_API_KEY"] = "disabled"

    return env


def collect_extra_secrets(
    settings: Settings,
    *,
    db_urls: Sequence[str | None] = (),
    role_credentials: Mapping[RoleName, ResolvedRoleCredential] | None = None,
) -> list[str]:
    """Collect host, DB, and per-role secrets so logs/reports/errors never leak them."""
    secrets = opt_datasets.optimizer_settings_secrets(settings, *db_urls)
    if typesafe_key := os.environ.get("TYPESAFE_API_KEY"):
        secrets.append(typesafe_key)
    for cred in (role_credentials or {}).values():
        if cred.api_key:
            secrets.append(cred.api_key)
        if cred.base_url:
            with suppress(ValueError):
                parsed = urlsplit(cred.base_url)
                if parsed.password:
                    secrets.append(parsed.password)
    return list(dict.fromkeys(secret for secret in secrets if len(secret) >= 4))


def append_log_tail(current: str, chunk: str) -> str:
    merged = current + chunk
    encoded = merged.encode("utf-8", errors="replace")
    if len(encoded) <= OPT_LOG_MAX_BYTES:
        return merged
    return encoded[-OPT_LOG_MAX_BYTES:].decode("utf-8", errors="ignore")


async def _read_log_line(stream: asyncio.StreamReader) -> bytes:
    # Keep draining oversized lines to avoid blocking the child on a full pipe.
    # Drop the whole line so a partial credential cannot reach the log.
    oversized = False
    while True:
        try:
            line = await stream.readuntil(b"\n")
        except asyncio.LimitOverrunError as error:
            await stream.readexactly(error.consumed)
            oversized = True
            continue
        except asyncio.IncompleteReadError as error:
            line = error.partial
        return b"[Oversized log line omitted]\n" if oversized else line


def read_latest_progress(progress_path: Path, offset: int) -> tuple[int, dict[str, Any] | None]:
    """Read only complete newline-terminated JSONL records so partial writes are never lost."""
    try:
        with progress_path.open("rb") as stream:
            stream.seek(offset)
            raw = stream.read()
    except OSError:
        return offset, None
    last_newline = raw.rfind(b"\n")
    if last_newline < 0:
        return offset, None
    complete_bytes = raw[: last_newline + 1]
    new_offset = offset + last_newline + 1
    latest: dict[str, Any] | None = None
    for line in complete_bytes.decode("utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        with suppress(json.JSONDecodeError):
            parsed = json.loads(stripped)
            if isinstance(parsed, dict):
                latest = parsed
    return new_offset, latest


async def _terminate_and_reap_proc(
    proc: Any, *, grace_seconds: float, terminate_sent: bool = False
) -> None:
    if proc is None or proc.returncode is not None:
        return
    if not terminate_sent:
        with suppress(ProcessLookupError, OSError):
            proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), timeout=grace_seconds)
    except TimeoutError:
        with suppress(ProcessLookupError, OSError):
            proc.kill()
        with suppress(Exception):
            await proc.wait()


def _optimizer_arguments(
    spec: JobRunSpec, dataset_arg: Path | None, branch_mode: OptimizationBranchMode
) -> list[str]:
    cmd: list[str] = []
    if dataset_arg is not None:
        cmd.extend(["--dataset", str(dataset_arg)])
    if branch_mode == "direct_readonly":
        cmd.append("--allow-direct")
    if spec.train_ratio is not None:
        cmd.extend(["--train-ratio", str(spec.train_ratio)])
    if spec.force:
        cmd.append("--force")
    if spec.num_threads is not None:
        cmd.extend(["--num-threads", str(spec.num_threads)])

    if spec.target == "rlm":
        cmd.extend(_rlm_arguments(spec, dataset_arg))
    return cmd


def _rlm_arguments(spec: JobRunSpec, dataset_arg: Path | None) -> list[str]:
    cmd: list[str] = []
    cmd.extend(["--program", spec.program_kind])
    if spec.rlm_experiment == "compare" and spec.comparison_candidate is None:
        raise ValueError("Frozen comparison requires a verified candidate")
    cmd.extend(
        {
            "qualify": ["--qualify-candidate", str(spec.comparison_candidate)]
            if spec.comparison_candidate
            else [],
            "baseline": ["--baseline-only"],
            "search": ["--search-only", "--gepa-component-selector", spec.gepa_component_selector],
            "compare": ["--compare-candidate", str(spec.comparison_candidate)],
        }[spec.rlm_experiment]
    )
    if spec.val_ratio is not None:
        cmd.extend(["--val-ratio", str(spec.val_ratio)])
    if spec.auto is not None:
        cmd.extend(["--auto", spec.auto])
    elif spec.max_metric_calls is not None:
        cmd.extend(["--max-metric-calls", str(spec.max_metric_calls)])
    cmd.extend(["--holdout-repeats", str(spec.holdout_repeats)])
    if not spec.disable_cache:
        cmd.append("--no-disable-cache")
    if spec.local_interpreter:
        cmd.append("--local-interpreter")
    if spec.reflection_lm and "reflection_lm" not in spec.role_credentials:
        cmd.extend(["--reflection-lm", spec.reflection_lm])
    if spec.judge_lm and "judge_lm" not in spec.role_credentials:
        cmd.extend(["--judge-lm", spec.judge_lm])
    if dataset_arg is None:
        cmd.extend(["--limit", str(spec.limit)])
    return cmd


async def _poll_job_cancellation(
    sessionmaker: store.SessionFactory, job_id: UUID, event: asyncio.Event
) -> bool:
    if event.is_set():
        return True
    try:
        if await store.is_optimization_job_cancel_requested(sessionmaker, job_id):
            event.set()
    except Exception as error:
        _LOG.warning(
            "Transient DB error polling cancel flag for job %s (%s)", job_id, type(error).__name__
        )
    return event.is_set()


def _unsuccessful_exit(
    cancelled: bool, returncode: int | None, log_tail: str
) -> tuple[Literal["cancelled", "failed"], str] | None:
    if cancelled or returncode == 130:
        return "cancelled", "Cancelled by user"
    if returncode == 0:
        return None
    message = next(
        (line.strip() for line in reversed(log_tail.splitlines()) if line.strip()),
        f"Optimizer exited with code {returncode}",
    )
    return "failed", message[:500]


def _remove_secret_files(*paths: Path) -> None:
    for path in paths:
        with suppress(OSError):
            path.unlink(missing_ok=True)


async def _stop_monitor_task(task: asyncio.Task[None]) -> None:
    if not task.done():
        task.cancel()
    with suppress(asyncio.CancelledError, Exception):
        await task


@dataclass
class _ProcessStop:
    ownership_lost: bool = False
    terminate_at: float | None = None
    grace_seconds: float = CANCEL_SIGKILL_GRACE_SECONDS

    @property
    def terminate_sent(self) -> bool:
        return self.terminate_at is not None

    def poll(self, proc: Any, should_stop: bool) -> None:
        now = asyncio.get_running_loop().time()
        with suppress(ProcessLookupError, OSError):
            if self.terminate_at is None:
                if should_stop:
                    self.terminate_at = now
                    proc.terminate()
            elif now - self.terminate_at >= self.grace_seconds:
                proc.kill()


async def _write_worker_credentials(path: Path, spec: JobRunSpec) -> None:
    credentials = {
        role: credential.to_credentials_payload()
        for role, credential in spec.role_credentials.items()
    }
    await asyncio.to_thread(_write_private_secret_file, path, json.dumps(credentials))


async def _read_worker_report(path: Path, secrets: Sequence[str]) -> dict[str, Any] | None:
    with suppress(json.JSONDecodeError, OSError):
        report = json.loads(await asyncio.to_thread(path.read_text, encoding="utf-8"))
        if isinstance(report, dict):
            return opt_datasets.scrub_secrets(report, secrets)
    return None


async def _worker_command(
    spec: JobRunSpec,
    branch_mode: OptimizationBranchMode | None,
    work_dir: Path,
    dataset_arg: Path | None,
    incumbent: RlmIncumbent | None = None,
) -> list[str]:
    db_url_file = work_dir / "database.url"
    report_path = work_dir / "report.json"
    progress_path = work_dir / "progress.jsonl"
    artifact_path = work_dir / f"{spec.target}.json"
    log_dir = work_dir / "logs"
    credentials_file = work_dir / "credentials.json"
    if spec.target == "procedure_memory":
        await asyncio.to_thread(
            _write_private_secret_file, credentials_file, json.dumps(dict(spec.evaluation))
        )
        return [
            sys.executable,
            str(memory_workflow() / "evaluate.py"),
            str(credentials_file),
            str(db_url_file),
            str(progress_path),
            str(report_path),
        ]
    if spec.target == "skill_revision":
        await _write_worker_credentials(credentials_file, spec)
        return [
            sys.executable,
            "-m",
            "fleet_rlm.skill_revision_eval",
            str(credentials_file),
            str(progress_path),
            str(report_path),
        ]
    assert branch_mode is not None
    cmd: list[str] = [
        sys.executable,
        "-m",
        "fleet_rlm.optimize",
        "--target",
        spec.target,
        "--database-url-file",
        str(db_url_file),
        "--output",
        str(artifact_path),
        "--log-dir",
        str(log_dir),
        "--progress-file",
        str(progress_path),
        "--report-file",
        str(report_path),
        "--seed",
        str(spec.seed),
    ]
    if spec.role_credentials:
        await _write_worker_credentials(credentials_file, spec)
        cmd.extend(["--credentials-file", str(credentials_file)])
    if incumbent is not None:
        incumbent_path = work_dir / "incumbent.json"
        await asyncio.to_thread(
            _write_private_secret_file, incumbent_path, incumbent.model_dump_json()
        )
        cmd.extend(["--incumbent-file", str(incumbent_path)])
    if spec.search_report is not None:
        search_path = work_dir / "search.json"
        await asyncio.to_thread(
            _write_private_secret_file, search_path, json.dumps(spec.search_report)
        )
        cmd.extend(["--search-report", str(search_path)])
    cmd.extend(_optimizer_arguments(spec, dataset_arg, branch_mode))

    return cmd


async def _publish_worker_artifact(
    runtime: OptimizationRuntimeLike,
    job_id: UUID,
    target: store.OptimizationJobTarget,
    path: Path,
    report: Mapping[str, Any],
    report_fields: Mapping[str, Any],
    incumbent: RlmIncumbent | None,
) -> tuple[str | None, str | None, int | None] | None:
    """Verify the worker output and publish it while the job still owns its slot."""
    has_artifact = path.is_file()
    candidate_digest = report_fields.get("candidate_sha256")
    if incumbent is not None:
        if report_fields.get("rlm_incumbent") != incumbent.identity.model_dump(mode="json"):
            raise RuntimeError("Reported RLM incumbent does not match admission")
        if report.get("saved") is not has_artifact:
            raise RuntimeError("Reported RLM artifact does not match the worker output")
        evidence = report_fields.get("holdout_evidence")
        if has_artifact and (
            not isinstance(evidence, dict) or evidence.get("complete") is not True
        ):
            raise RuntimeError("RLM artifact is missing complete holdout evidence")
        if has_artifact and (
            not isinstance(candidate_digest, str)
            or not await asyncio.to_thread(_verify_cached_file, path, candidate_digest)
        ):
            raise RuntimeError("RLM artifact digest does not match qualification")
    if not has_artifact:
        return None, None, None
    if not await store.touch_optimization_job_heartbeat(runtime.sessionmaker, job_id):
        return None
    key = runtime.storage.optimization_artifact_key(job_id, target)
    digest, size = await runtime.storage.put_object(key, path)
    if incumbent is not None and candidate_digest != digest:
        await runtime.storage.delete_object(key)
        raise RuntimeError("Published RLM artifact digest does not match qualification")
    return key, digest, size


async def supervise_optimization_job(
    runtime: OptimizationRuntimeLike,
    job_id: UUID,
    *,
    spec: JobRunSpec,
    branch_mode: OptimizationBranchMode | None,
    effective: Settings,
    builtin_dataset_path: Path | None,
    custom_dataset: store.OptimizationDataset | None,
    db_url: str | None,
    incumbent: RlmIncumbent | None = None,
) -> None:
    """Supervise an isolated optimization subprocess with hardened env, files, and cleanup."""
    cancel_event = runtime.optimization_cancel_events.setdefault(job_id, asyncio.Event())
    deadline = (
        asyncio.get_running_loop().time() + _MEMORY_EVALUATION_TIMEOUT_SECONDS
        if spec.target in {"procedure_memory", "skill_revision"}
        else None
    )
    ephemeral_branch_id: str | None = None
    log_tail = ""
    extra_secrets = collect_extra_secrets(
        runtime.settings,
        db_urls=(db_url,),
        role_credentials=spec.role_credentials,
    )
    evaluation_secrets = tuple(
        model["api_key"]
        for role in ("root", "sub")
        if isinstance(model := spec.evaluation.get(role), dict) and model.get("api_key")
    )
    extra_secrets = (*extra_secrets, *evaluation_secrets)
    progress_state: dict[str, Any] = {
        "stage": "queued",
        "label": "Preparing optimization runner",
        "completed": None,
        "total": None,
    }
    stop = _ProcessStop(
        grace_seconds=(
            _MEMORY_EVALUATION_CLEANUP_GRACE_SECONDS
            if deadline is not None
            else CANCEL_SIGKILL_GRACE_SECONDS
        )
    )
    proc: Any = None

    async def stop_before_work(progress: dict[str, Any] | None = None) -> bool:
        if progress is None:
            job = await store.update_optimization_job_progress(runtime.sessionmaker, job_id)
        else:
            job = await store.update_optimization_job_progress(
                runtime.sessionmaker,
                job_id,
                status="running",
                stage=progress["stage"],
                progress_json=progress,
                started_at=datetime.now(UTC),
            )
        if job is None:
            return True
        if not (cancel_event.is_set() or job.cancel_requested):
            return False
        await store.finish_optimization_job(
            runtime.sessionmaker,
            job_id,
            status="cancelled",
            stage="cancelled",
            progress_json={**progress_state, "stage": "cancelled", "label": "Cancelled"},
            log_tail=log_tail,
            error="Cancelled by user",
        )
        return True

    try:
        if branch_mode == "auto_neon":
            provisioning = {
                "stage": "provisioning_branch",
                "label": "Provisioning ephemeral Neon branch",
            }
            if await stop_before_work(provisioning):
                return
            progress_state = provisioning
            ephemeral_branch_id, db_url = await create_ephemeral_neon_branch(
                runtime.settings, spec.target, job_id
            )
            extra_secrets = (
                *collect_extra_secrets(
                    runtime.settings,
                    db_urls=(db_url,),
                    role_credentials=spec.role_credentials,
                ),
                *evaluation_secrets,
            )

        if await stop_before_work({"stage": "starting", "label": "Launching isolated optimizer"}):
            return

        with TemporaryDirectory(prefix=f"fleet-opt-job-{job_id.hex[:8]}-") as temporary:
            work_dir = Path(temporary)
            progress_path = work_dir / "progress.jsonl"
            report_path = work_dir / "report.json"
            artifact_path = work_dir / f"{spec.target}.json"

            dataset_arg: Path | None = None
            if builtin_dataset_path is not None:
                dataset_arg = builtin_dataset_path.resolve()
            elif custom_dataset is not None:
                raw_ds, _cached = await materialize_dataset_bytes(runtime, custom_dataset)
                dataset_arg = work_dir / "dataset.jsonl"
                await asyncio.to_thread(dataset_arg.write_bytes, raw_ds)

            db_url_file = work_dir / "database.url"
            if db_url is not None:
                await asyncio.to_thread(_write_private_secret_file, db_url_file, db_url)

            credentials_file = work_dir / "credentials.json"
            cmd = await _worker_command(spec, branch_mode, work_dir, dataset_arg, incumbent)

            env = build_subprocess_env(
                effective,
                target=spec.target,
                program_kind=spec.program_kind,
                local_interpreter=spec.local_interpreter,
                decision_credential=spec.role_credentials.get("decision_lm"),
            )

            if await stop_before_work():
                return
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                cwd=str(work_dir),
                env=env,
            )
            runtime.optimization_procs[job_id] = proc

            async def drain_stdout() -> None:
                nonlocal log_tail
                if proc.stdout is None:
                    return
                while True:
                    line = await _read_log_line(proc.stdout)
                    if not line:
                        break
                    decoded = opt_datasets.scrub_secrets(
                        line.decode("utf-8", errors="replace"), extra_secrets
                    )
                    log_tail = append_log_tail(log_tail, decoded)

            async def monitor_loop() -> None:
                nonlocal progress_state
                offset = 0
                last_flushed_tail = ""
                while proc.returncode is None:
                    offset, latest = await asyncio.to_thread(
                        read_latest_progress, progress_path, offset
                    )
                    tail_snapshot = log_tail
                    changed = tail_snapshot != last_flushed_tail
                    if latest is not None:
                        progress_state = opt_datasets.scrub_secrets(latest, extra_secrets)
                        changed = True
                    try:
                        if changed:
                            updated = await store.update_optimization_job_progress(
                                runtime.sessionmaker,
                                job_id,
                                status="running",
                                stage=str(progress_state.get("stage") or "running"),
                                progress_json=progress_state,
                                log_tail=tail_snapshot,
                            )
                            stop.ownership_lost |= updated is None
                            last_flushed_tail = tail_snapshot
                        else:
                            stop.ownership_lost |= not await store.touch_optimization_job_heartbeat(
                                runtime.sessionmaker, job_id
                            )
                    except Exception as db_error:
                        _LOG.warning(
                            "Transient DB error updating optimization job %s progress (%s)",
                            job_id,
                            type(db_error).__name__,
                        )

                    should_stop = stop.ownership_lost or await _poll_job_cancellation(
                        runtime.sessionmaker, job_id, cancel_event
                    )
                    stop.poll(proc, should_stop)

                    if stop.terminate_sent:
                        # Keep heartbeating while a cancelled process exits.
                        await asyncio.sleep(_MONITOR_POLL_INTERVAL_SECONDS)
                    else:
                        with suppress(TimeoutError):
                            await asyncio.wait_for(
                                cancel_event.wait(), timeout=_MONITOR_POLL_INTERVAL_SECONDS
                            )

            drain_task = asyncio.create_task(drain_stdout())
            monitor_task = asyncio.create_task(monitor_loop())
            try:
                async with asyncio.timeout_at(deadline):
                    await proc.wait()
                    await drain_task
            finally:
                await _stop_monitor_task(monitor_task)
                await _terminate_and_reap_proc(
                    proc,
                    grace_seconds=stop.grace_seconds if deadline is not None else 5.0,
                    terminate_sent=stop.terminate_sent,
                )
                await _stop_monitor_task(drain_task)
                _remove_secret_files(db_url_file, credentials_file)

            if stop.ownership_lost:
                return

            _, final_progress = await asyncio.to_thread(read_latest_progress, progress_path, 0)
            if final_progress is not None:
                progress_state = opt_datasets.scrub_secrets(final_progress, extra_secrets)
            scrubbed_log_tail = opt_datasets.scrub_secrets(log_tail, extra_secrets)

            report_payload = await _read_worker_report(report_path, extra_secrets)

            unsuccessful = _unsuccessful_exit(
                stop.terminate_sent, proc.returncode, scrubbed_log_tail
            )
            if unsuccessful is not None:
                status, message = unsuccessful
                await store.finish_optimization_job(
                    runtime.sessionmaker,
                    job_id,
                    status=status,
                    stage=status,
                    progress_json={**progress_state, "stage": status, "label": status.capitalize()},
                    report_json=report_payload,
                    log_tail=scrubbed_log_tail,
                    error=opt_datasets.scrub_secrets(message, extra_secrets),
                )
                return

            if spec.target == "skill_revision" and report_payload is None:
                raise RuntimeError("Skill revision worker did not produce an evaluation report")
            report = report_payload or {}
            report_inner = report.get("report")
            if not isinstance(report_inner, dict):
                report_inner = report_payload
            report_fields = report_inner or {}
            published = await _publish_worker_artifact(
                runtime, job_id, spec.target, artifact_path, report, report_fields, incumbent
            )
            if published is None:
                return
            artifact_key, artifact_sha256, artifact_size = published

            mlflow_run_id = str(
                report.get("mlflow_run_id") or report_fields.get("mlflow_run_id") or ""
            )
            mlflow_run_id = mlflow_run_id or None
            resolved_decision_model = (
                str(report_fields.get("resolved_decision_model") or "") or None
            )

            completed = await store.finish_optimization_job(
                runtime.sessionmaker,
                job_id,
                status="completed",
                stage="completed",
                saved=bool(report["saved"]) if "saved" in report else None,
                baseline_score=report.get("baseline_score"),
                optimized_score=report.get("optimized_score"),
                train_size=report.get("train_size"),
                val_size=report.get("val_size"),
                holdout_size=report.get("holdout_size"),
                progress_json={**progress_state, "stage": "completed", "label": "Completed"},
                report_json=report_inner,
                log_tail=scrubbed_log_tail,
                artifact_object_key=artifact_key,
                artifact_sha256=artifact_sha256,
                artifact_size_bytes=artifact_size,
                resolved_decision_model=resolved_decision_model,
                decision_provider_id=spec.decision_provider_id,
                mlflow_run_id=mlflow_run_id,
                mlflow_experiment=optimization_experiment(effective),
            )
            if artifact_key is None:
                return
            if completed is None:
                current_job = await store.get_optimization_job(runtime.sessionmaker, job_id)
                if current_job is None or current_job.artifact_object_key != artifact_key:
                    await runtime.storage.delete_object(artifact_key)
                return
            with suppress(OSError):
                raw_artifact = await asyncio.to_thread(artifact_path.read_bytes)
                cached_art = runtime.artifact_cache_dir / f"{artifact_sha256}.json"
                await asyncio.to_thread(
                    _write_private_file_atomic, runtime.artifact_cache_dir, cached_art, raw_artifact
                )
    except asyncio.CancelledError:
        await _terminate_and_reap_proc(proc, grace_seconds=5.0, terminate_sent=stop.terminate_sent)
        with suppress(Exception):
            await store.finish_optimization_job(
                runtime.sessionmaker,
                job_id,
                status="cancelled",
                stage="cancelled",
                progress_json={**progress_state, "stage": "cancelled", "label": "Cancelled"},
                log_tail=opt_datasets.scrub_secrets(log_tail, extra_secrets),
                error="Cancelled by server shutdown",
            )
    except Exception as error:
        scrubbed_error = opt_datasets.scrub_secrets(
            str(error)
            or (
                "Evaluation timed out" if isinstance(error, TimeoutError) else type(error).__name__
            ),
            extra_secrets,
        )[:500]
        with suppress(Exception):
            await store.finish_optimization_job(
                runtime.sessionmaker,
                job_id,
                status="failed",
                stage="failed",
                progress_json={**progress_state, "stage": "failed", "label": "Failed"},
                log_tail=opt_datasets.scrub_secrets(log_tail, extra_secrets),
                error=scrubbed_error,
            )
    finally:
        runtime.optimization_procs.pop(job_id, None)
        runtime.optimization_tasks.pop(job_id, None)
        runtime.optimization_cancel_events.pop(job_id, None)
        if ephemeral_branch_id is not None:
            await delete_ephemeral_neon_branch(runtime.settings, ephemeral_branch_id)


async def shutdown_optimization_runtime(runtime: OptimizationRuntimeLike) -> None:
    """Gracefully unblock SSE streams, stop subprocesses, and close Daytona volume helpers."""
    runtime.shutdown_event.set()
    tasks = list(runtime.optimization_tasks.values())
    for task in tasks:
        task.cancel()
    if tasks:
        with suppress(Exception):
            await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=6.0)
    for proc in list(runtime.optimization_procs.values()):
        if proc is not None and proc.returncode is None:
            with suppress(ProcessLookupError, OSError):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except TimeoutError:
                with suppress(ProcessLookupError, OSError):
                    proc.kill()
                with suppress(Exception):
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
    with suppress(Exception):
        await interpreter.close_dataset_volume_helpers()
