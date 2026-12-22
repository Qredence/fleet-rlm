"""Worker subprocess supervision, progress and publication."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from collections.abc import Mapping, Sequence
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import UUID

from .. import db as store
from .. import interpreter, llm_registry, opt_datasets
from ..config import ARTIFACT_LIMITS, RLM_LIMITS, Settings, database_url_secrets, scrub_secrets
from ..opt_spec import (
    JobOptions,
    ProgramKind,
    RlmIncumbent,
    WorkerSpec,
)
from ..resources import BACKEND_ROOT
from ..storage import (
    write_private_file,
)
from .cache import _verify_cached_file, materialize_dataset_bytes
from .common import (
    JobRunSpec,
    OptimizationBranchMode,
    OptimizationRuntimeLike,
    ResolvedRoleCredential,
    memory_workflow,
    optimization_experiment,
    resolve_eval_datasets_dir,
    resolve_skills_dir,
)
from .neon import create_ephemeral_neon_branch, delete_ephemeral_neon_branch

_LOG = logging.getLogger(__name__)

OPT_LOG_MAX_BYTES = 32 * 1024
CANCEL_SIGKILL_GRACE_SECONDS = 60.0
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


# Subprocess environment, secret collection, logs, progress, supervision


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
    program_kind: ProgramKind,
    local_interpreter: bool,
    decision_credential: ResolvedRoleCredential | None = None,
    database_required: bool = False,
) -> dict[str, str]:
    """Build an explicit allowlisted environment for the optimizer subprocess."""
    env = {key: os.environ[key] for key in _SUBPROCESS_ENV_PASSTHROUGH if key in os.environ}

    src_dir = str(BACKEND_ROOT / "src")
    existing_pythonpath = env.get("PYTHONPATH", "")
    pythonpath_parts = [part for part in existing_pythonpath.split(os.pathsep) if part]
    if src_dir not in pythonpath_parts:
        pythonpath_parts.insert(0, src_dir)
    env["PYTHONPATH"] = os.pathsep.join(pythonpath_parts)
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    if database_required:
        # Keep endpoint checks active without sharing the serving credentials.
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
    if (typesafe_key := os.environ.get("TYPESAFE_API_KEY")) and (
        target == "rlm" or not decision_credential or decision_credential.provider_id is None
    ):
        env["TYPESAFE_API_KEY"] = typesafe_key
    # Offline tools replay fixtures. Only skill availability depends on this key.
    if target in {"rlm", "skills", "skill_revision"} and effective.tavily_api_key:
        env["TAVILY_API_KEY"] = "available"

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
    limits = RLM_LIMITS | ARTIFACT_LIMITS if needs_daytona else RLM_LIMITS
    for key, value in effective.model_dump(include=limits).items():
        env[f"FLEET_{key.upper()}"] = str(value)
    if needs_daytona:
        env["FLEET_DAYTONA_API_KEY"] = effective.daytona_api_key.get_secret_value()
        env["FLEET_DAYTONA_IMAGE"] = effective.daytona_image
        if effective.daytona_region:
            env["FLEET_DAYTONA_REGION"] = effective.daytona_region
        env["FLEET_DAYTONA_IDLE_TIMEOUT_MINUTES"] = str(effective.daytona_idle_timeout_minutes)
        env["FLEET_DAYTONA_MAX_LIFETIME_MINUTES"] = str(effective.daytona_max_lifetime_minutes)
        env["FLEET_DAYTONA_NETWORK_ALLOW_DOMAINS"] = json.dumps(
            effective.daytona_network_allow_domains
        )
        env["FLEET_DAYTONA_OPTIMIZE_SPOT"] = json.dumps(effective.daytona_optimize_spot)
        env["FLEET_DAYTONA_OTEL_ENABLED"] = json.dumps(effective.daytona_otel_enabled)
    else:
        # Satisfy required Settings field without exposing the host Daytona key.
        env["FLEET_DAYTONA_API_KEY"] = "disabled"

    return env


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
    proc: Any,
    *,
    grace_seconds: float,
    terminate_sent: bool = False,
    kill_timeout: float | None = None,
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
            await asyncio.wait_for(proc.wait(), timeout=kill_timeout)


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


class _WorkerMonitor:
    """Track one job's ownership, worker activity and terminal publication."""

    def __init__(
        self, runtime: OptimizationRuntimeLike, job_id: UUID, spec: JobRunSpec, db_url: str | None
    ):
        self.runtime = runtime
        self.job_id = job_id
        self.cancel = runtime.optimization_cancel_events.setdefault(job_id, asyncio.Event())
        self.secrets = llm_registry.optimizer_secrets(
            runtime.settings, db_url, spec.role_credentials
        )
        for role in ("root", "sub"):
            model = spec.evaluation.get(role)
            if isinstance(model, dict) and model.get("api_key"):
                self.secrets.append(model["api_key"])
        self.deadline = None
        self.grace_seconds = CANCEL_SIGKILL_GRACE_SECONDS
        if spec.target in {"procedure_memory", "skill_revision"}:
            self.deadline = asyncio.get_running_loop().time() + _MEMORY_EVALUATION_TIMEOUT_SECONDS
            self.grace_seconds = _MEMORY_EVALUATION_CLEANUP_GRACE_SECONDS
        self.log_tail = ""
        self.progress_offset = 0
        self.ownership_lost = False
        self.terminate_at: float | None = None
        self.progress_state: dict[str, Any] = {
            "stage": "queued",
            "label": "Preparing optimization runner",
            "completed": None,
            "total": None,
        }

    async def finish(self, status: store.TerminalStatus, message=None, report=None, **outcome):
        return await store.finish_optimization_job(
            self.runtime.sessionmaker,
            self.job_id,
            status=status,
            stage=status,
            progress_json={**self.progress_state, "stage": status, "label": status.capitalize()},
            report_json=report,
            log_tail=scrub_secrets(self.log_tail, self.secrets),
            error=scrub_secrets(message, self.secrets)[:500] if message is not None else None,
            **outcome,
        )

    async def heartbeat(self, **fields) -> bool:
        cancelled = await store.update_optimization_job_progress(
            self.runtime.sessionmaker, self.job_id, **fields
        )
        self.ownership_lost |= cancelled is None
        if cancelled:
            self.cancel.set()
        return self.ownership_lost or self.cancel.is_set()

    async def stop_before_work(self, stage=None, label=None) -> bool:
        fields = {}
        if stage:
            self.progress_state = {"stage": stage, "label": label}
            fields = dict(
                status="running",
                stage=stage,
                progress_json=self.progress_state,
                started_at=datetime.now(UTC),
            )
        if not await self.heartbeat(**fields):
            return False
        if not self.ownership_lost:
            await self.finish("cancelled", "Cancelled by user")
        return True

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

    async def drain(self, proc):
        if proc.stdout is None:
            return
        while True:
            line = await _read_log_line(proc.stdout)
            if not line:
                break
            decoded = scrub_secrets(line.decode("utf-8", errors="replace"), self.secrets)
            self.log_tail = append_log_tail(self.log_tail, decoded)

    async def read_progress(self, path: Path) -> None:
        self.progress_offset, latest = await asyncio.to_thread(
            read_latest_progress, path, self.progress_offset
        )
        if latest is not None:
            self.progress_state = scrub_secrets(latest, self.secrets)

    async def poll_progress(self, proc, progress_path):
        flushed = (0, "")
        while proc.returncode is None:
            await self.read_progress(progress_path)
            current = (self.progress_offset, self.log_tail)
            try:
                if current == flushed:
                    await self.heartbeat()
                else:
                    await self.heartbeat(
                        status="running",
                        stage=str(self.progress_state.get("stage") or "running"),
                        progress_json=self.progress_state,
                        log_tail=current[1],
                    )
                    flushed = current
            except Exception as db_error:
                _LOG.warning(
                    "Transient DB error updating optimization job %s progress (%s)",
                    self.job_id,
                    type(db_error).__name__,
                )

            self.poll(proc, self.ownership_lost or self.cancel.is_set())

            if self.terminate_sent:
                # Keep heartbeating while a cancelled process exits.
                await asyncio.sleep(_MONITOR_POLL_INTERVAL_SECONDS)
            else:
                with suppress(TimeoutError):
                    await asyncio.wait_for(
                        self.cancel.wait(), timeout=_MONITOR_POLL_INTERVAL_SECONDS
                    )


async def _read_worker_report(path: Path, secrets: Sequence[str]) -> dict[str, Any] | None:
    with suppress(json.JSONDecodeError, OSError):
        report = json.loads(await asyncio.to_thread(path.read_text, encoding="utf-8"))
        if isinstance(report, dict):
            return scrub_secrets(report, secrets)
    return None


def _worker_command(
    spec: JobRunSpec,
    work_dir: Path,
    dataset_arg: Path | None,
    incumbent: RlmIncumbent | None = None,
    db_url: str | None = None,
) -> list[str]:
    def write(name: str, data: str) -> Path:
        return write_private_file(work_dir / name, data.encode())

    db_url_file = write("database.url", db_url) if db_url is not None else None
    report_path = work_dir / "report.json"
    progress_path = work_dir / "progress.jsonl"
    if spec.target == "procedure_memory":
        if db_url_file is None:
            raise ValueError("Procedure memory requires an isolated database")
        credentials = write("credentials.json", json.dumps(dict(spec.evaluation)))
        return [
            sys.executable,
            str(memory_workflow() / "evaluate.py"),
            str(credentials),
            str(db_url_file),
            str(progress_path),
            str(report_path),
        ]

    credentials_file = None
    if spec.role_credentials or spec.target == "skill_revision":
        roles = {
            role: credential.to_credentials_payload()
            for role, credential in spec.role_credentials.items()
        }
        credentials_file = write("credentials.json", json.dumps(roles))
    if spec.target == "skill_revision":
        return [
            sys.executable,
            "-m",
            "fleet_rlm.skill_revision_eval",
            str(credentials_file),
            str(progress_path),
            str(report_path),
        ]

    options = spec.model_dump(include=set(JobOptions.model_fields))
    for role in ("reflection_lm", "judge_lm"):
        if role in spec.role_credentials:
            options.pop(role)
    job = WorkerSpec(
        **options,
        target=spec.target,
        dataset=dataset_arg,
        output=work_dir / f"{spec.target}.json",
        log_dir=work_dir / "logs",
        report_file=report_path,
        progress_file=progress_path,
        credentials_file=credentials_file,
        database_url_file=db_url_file if dataset_arg is None else None,
        incumbent_file=write("incumbent.json", incumbent.model_dump_json()) if incumbent else None,
        candidate=spec.comparison_candidate,
        search_report=write("search.json", json.dumps(spec.search_report))
        if spec.search_report is not None
        else None,
    )
    path = write("job.json", job.model_dump_json(exclude_none=True))
    return [sys.executable, "-m", "fleet_rlm.optimize", "--job-file", str(path)]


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
    has_artifact = await asyncio.to_thread(path.is_file)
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
    if await store.update_optimization_job_progress(runtime.sessionmaker, job_id) is None:
        return None
    key = runtime.storage.optimization_artifact_key(job_id, target)
    digest, size = await runtime.storage.put_object(key, path)
    if incumbent is not None and candidate_digest != digest:
        await runtime.storage.delete_object(key)
        raise RuntimeError("Published RLM artifact digest does not match qualification")
    return key, digest, size


async def _complete_worker(
    monitor: _WorkerMonitor,
    spec,
    effective,
    incumbent,
    report_payload,
    artifact_path,
    installed_revisions: dict[str, str] | None = None,
):
    runtime, job_id = monitor.runtime, monitor.job_id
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

    mlflow_run_id = str(report.get("mlflow_run_id") or report_fields.get("mlflow_run_id") or "")
    mlflow_run_id = mlflow_run_id or None
    resolved_decision_model = str(report_fields.get("resolved_decision_model") or "") or None
    if installed_revisions:
        report_inner = {**(report_inner or {}), "installed_skill_revisions": installed_revisions}

    completed = await monitor.finish(
        "completed",
        report=report_inner,
        saved=bool(report["saved"]) if "saved" in report else None,
        baseline_score=report.get("baseline_score"),
        optimized_score=report.get("optimized_score"),
        train_size=report.get("train_size"),
        val_size=report.get("val_size"),
        holdout_size=report.get("holdout_size"),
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
        await asyncio.to_thread(write_private_file, cached_art, raw_artifact)


async def _installed_skills_snapshot(
    runtime: OptimizationRuntimeLike, work_dir: Path
) -> tuple[Path, dict[str, str]]:
    """Hand the worker the serving catalog's installed skills and record their revisions."""
    rows = await store.list_installed_skills(runtime.sessionmaker)
    registry = await asyncio.to_thread(
        runtime.skills.with_installed, [row.markdown.encode() for row in rows]
    )
    bundled = runtime.skills.pin_names()
    revisions = {
        skill.name: skill.revision
        for skill in registry.skills
        if skill.name not in bundled and skill.revision
    }
    documents = [row.markdown for row in rows if row.name in revisions]
    path = work_dir / "installed_skills.json"
    await asyncio.to_thread(write_private_file, path, json.dumps(documents).encode())
    return path, {name: revision for name, revision in revisions.items() if revision}


async def _installed_skills_env(
    runtime: OptimizationRuntimeLike, target: str, work_dir: Path
) -> tuple[dict[str, str], dict[str, str] | None]:
    if target not in {"rlm", "skills", "skill_revision"}:
        return {}, None
    path, revisions = await _installed_skills_snapshot(runtime, work_dir)
    return {"FLEET_INSTALLED_SKILLS_FILE": str(path)}, revisions


async def _worker_dataset(runtime, work_dir, builtin, custom) -> Path | None:
    if builtin is not None:
        return await asyncio.to_thread(builtin.resolve)
    if custom is None:
        return None
    data = await materialize_dataset_bytes(runtime, custom)
    path = work_dir / "dataset.jsonl"
    await asyncio.to_thread(path.write_bytes, data)
    return path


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
    monitor = _WorkerMonitor(runtime, job_id, spec, db_url)
    ephemeral_branch_id = None
    proc = None
    try:
        if branch_mode == "auto_neon":
            if await monitor.stop_before_work(
                "provisioning_branch", "Provisioning ephemeral Neon branch"
            ):
                return
            ephemeral_branch_id, db_url = await create_ephemeral_neon_branch(
                runtime.settings, spec.target, job_id
            )
            monitor.secrets.extend(database_url_secrets(runtime.settings, db_url))

        if await monitor.stop_before_work("starting", "Launching isolated optimizer"):
            return

        with TemporaryDirectory(prefix=f"fleet-opt-job-{job_id.hex[:8]}-") as temporary:
            work_dir = Path(temporary)
            progress_path = work_dir / "progress.jsonl"
            report_path = work_dir / "report.json"
            artifact_path = work_dir / f"{spec.target}.json"

            dataset_arg = await _worker_dataset(
                runtime, work_dir, builtin_dataset_path, custom_dataset
            )
            installed_env, installed_revisions = await _installed_skills_env(
                runtime, spec.target, work_dir
            )
            db_url_file = work_dir / "database.url"

            credentials_file = work_dir / "credentials.json"
            cmd = await asyncio.to_thread(
                _worker_command, spec, work_dir, dataset_arg, incumbent, db_url
            )

            env = (
                build_subprocess_env(
                    effective,
                    target=spec.target,
                    program_kind=spec.program_kind,
                    local_interpreter=spec.local_interpreter,
                    decision_credential=spec.role_credentials.get("decision_lm"),
                    database_required=db_url is not None,
                )
                | installed_env
            )

            if await monitor.stop_before_work():
                return
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                cwd=str(work_dir),
                env=env,
            )
            runtime.optimization_procs[job_id] = proc

            drain_task = asyncio.create_task(monitor.drain(proc))
            monitor_task = asyncio.create_task(monitor.poll_progress(proc, progress_path))
            try:
                async with asyncio.timeout_at(monitor.deadline):
                    await proc.wait()
                    await drain_task
            finally:
                await _stop_monitor_task(monitor_task)
                await _terminate_and_reap_proc(
                    proc,
                    grace_seconds=monitor.grace_seconds if monitor.deadline is not None else 5.0,
                    terminate_sent=monitor.terminate_sent,
                )
                await _stop_monitor_task(drain_task)
                _remove_secret_files(db_url_file, credentials_file)

            if monitor.ownership_lost:
                return

            await monitor.read_progress(progress_path)
            report_payload = await _read_worker_report(report_path, monitor.secrets)

            unsuccessful = _unsuccessful_exit(
                monitor.terminate_sent,
                proc.returncode,
                scrub_secrets(monitor.log_tail, monitor.secrets),
            )
            if unsuccessful is not None:
                await monitor.finish(*unsuccessful, report_payload)
                return

            await _complete_worker(
                monitor,
                spec,
                effective,
                incumbent,
                report_payload,
                artifact_path,
                installed_revisions,
            )
    except asyncio.CancelledError:
        await _terminate_and_reap_proc(
            proc, grace_seconds=5.0, terminate_sent=monitor.terminate_sent
        )
        with suppress(Exception):
            await monitor.finish("cancelled", "Cancelled by server shutdown")
    except Exception as error:
        fallback = (
            "Evaluation timed out" if isinstance(error, TimeoutError) else type(error).__name__
        )
        with suppress(Exception):
            await monitor.finish("failed", str(error) or fallback)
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
        await _terminate_and_reap_proc(proc, grace_seconds=2.0, kill_timeout=2.0)
    with suppress(Exception):
        await interpreter.close_dataset_volume_helpers()
