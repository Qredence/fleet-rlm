"""Start an optimization in a process of its own, follow it and save what it reports.

The Optimization page and `fleet-rlm optimize` both use this module.
"""

import asyncio
import json
import logging
import os
import sys
from collections import deque
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from functools import cache
from tempfile import TemporaryDirectory
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import undefer

from fleet_rlm.config import ARTIFACT_LIMITS, LM_LIMITS, RLM_LIMITS, Settings, scrub_secrets
from fleet_rlm.db import knowledge, models, optimize, providers
from fleet_rlm.llm import factory, gateway, resolution
from fleet_rlm.optimize import datasets as optimize_datasets
from fleet_rlm.optimize.specs import BUILTIN as BUILTIN
from fleet_rlm.optimize.specs import Budget as Budget
from fleet_rlm.optimize.specs import Job, ModelRole, ProgramName, Request
from fleet_rlm.resources import PROJECT_ROOT, bundled

_LOG = logging.getLogger(__name__)

_ROLES: dict[ProgramName, tuple[ModelRole, ...]] = {
    "agent": ("llm_model", "sub_llm_model"),
    "skills": ("decision_model",),
    "memory": ("decision_model",),
}
_WORKER_SETTINGS = {
    *RLM_LIMITS,
    *ARTIFACT_LIMITS,
    *LM_LIMITS,
    "llm_model",
    "sub_llm_model",
    "llm_base_url",
    "decision_model",
    "daytona_image",
    "daytona_region",
    "daytona_cpu",
    "daytona_memory_gib",
    "daytona_disk_gib",
    "daytona_idle_timeout_minutes",
    "daytona_max_lifetime_minutes",
    "daytona_network_allow_domains",
    "daytona_optimize_spot",
    "daytona_otel_enabled",
    "mlflow_tracking_uri",
}
_WORKER_ENVIRONMENT = (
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
    "DAYTONA_V2_API_URL",
)
_LINE_BYTES = 32 * 1024 * 1024
_HEARTBEAT_SECONDS = 2.0
_STOP_SECONDS = 60.0


@cache
def builtin_rows(program: ProgramName) -> list[dict[str, Any]]:
    """The cases that ship with Fleet."""
    return optimize_datasets.read_dataset(
        (bundled("eval_datasets") / f"{program}.jsonl").read_bytes(), program
    )


def experiment(settings: Settings) -> str:
    """The MLflow experiment that keeps optimizer runs apart from chats."""
    return f"{settings.mlflow_experiment}-optimization"


def model_role(program: ProgramName) -> ModelRole:
    """The setting that holds the model a program runs on."""
    return _ROLES[program][0]


def _validate_provider_role(provider: models.LLMProvider, role: ModelRole, model_name: str) -> None:
    if role == "decision_model":
        if provider.dialect == "typesafe" and resolution.is_valid_decision_model_name(model_name):
            return
        if provider.dialect == "neon_ai_gateway" and resolution.is_valid_decision_model_name(
            model_name, allow_neon_gateway=True
        ):
            return
        raise ValueError("Select a compatible TypeSafe Jev decision model")
    if provider.dialect == "typesafe":
        raise ValueError("Select a chat model. TypeSafe models only make decisions")
    if provider.dialect == "neon_ai_gateway":
        cached_role = next(
            (item.role for item in resolution.cached_models(provider) if item.id == model_name),
            None,
        )
        if cached_role == "decision" or gateway.is_neon_jev_model(model_name):
            raise ValueError("Select a chat model. TypeSafe models only make decisions")


async def start(
    db: models.SessionFactory,
    settings: Settings,
    request: Request,
    *,
    base_settings: Settings | None = None,
) -> tuple[UUID, Job]:
    """Claim the single running slot. `settings` already holds the workspace's choices."""
    primary_role = model_role(request.program)
    if request.model:
        if not request.model.startswith("provider/"):
            resolution.validate_env_model(base_settings or settings, primary_role, request.model)
        settings = settings.model_copy(update={primary_role: request.model})
    async with db() as session:
        version = await session.scalar(
            select(models.OptimizationRun)
            .where(models.OptimizationRun.active, models.OptimizationRun.program == request.program)
            .options(undefer(models.OptimizationRun.state))
        )
        installed = (
            [] if request.program == "memory" else await knowledge.list_installed_skills(session)
        )
        registered = {}
        for role in _ROLES[request.program]:
            if provider_id := providers.model_provider_id(getattr(settings, role)):
                registered[role] = await session.get(models.LLMProvider, provider_id)
        job = Job(
            **dict(request),
            state=version.state if version else None,
            settings=_worker_settings(settings, request.program),
            installed_skills=installed,
        )
    for role in _ROLES[request.program]:
        if role in registered:
            if (provider := registered[role]) is None:
                raise ValueError("The selected provider no longer exists")
            chosen = factory.parse_provider_model(getattr(settings, role))
            if chosen is None:  # `registered` holds only provider choices.
                raise RuntimeError(f"Expected provider model reference for role {role}")
            if request.model and role == primary_role:
                _validate_provider_role(provider, role, chosen[1])
            job.providers[role] = await asyncio.to_thread(
                resolution.resolve_provider_role_config, settings, provider, chosen[1]
            )
        else:
            job.providers[role] = await asyncio.to_thread(
                resolution.resolve_env_role_config,
                settings,
                role,
                allow_floating_expansion=(request.kind != "optimize"),
            )
    run = models.OptimizationRun(
        program=request.program,
        kind=request.kind,
        dataset=request.dataset,
        settings={
            "model": getattr(settings, model_role(request.program)),
            "version": str(version.id) if version else None,  # What the run started from.
        }
        | ({"budget": request.budget} if request.kind == "optimize" else {}),
    )
    async with db.begin() as session:
        return await optimize.start_optimization(session, run), job


def _worker_settings(settings: Settings, program: ProgramName) -> dict[str, Any]:
    """Only the agent's cases need the workspace model key and a sandbox."""
    agent = program == "agent"
    disabled = "disabled"
    # The job's providers carry the keys its models use. The worker still needs the workspace key
    # to remove it from traces, and an empty key is valid only beside a custom address.
    use_workspace_key = agent and (settings.llm_api_key_value or settings.llm_base_url)
    return settings.model_dump(mode="json", include=_WORKER_SETTINGS) | {
        "mlflow_experiment": experiment(settings),
        "skills_dir": str(settings.skills_dir.resolve()),
        "llm_api_key": settings.llm_api_key_value if use_workspace_key else disabled,
        "daytona_api_key": settings.daytona_api_key.get_secret_value() if agent else disabled,
        # Cases replay recorded pages. Only a skill's availability depends on this key.
        "TAVILY_API_KEY": "available" if settings.tavily_api_key else None,
    }


def _worker_env(job: Job) -> dict[str, str]:
    env = {key: os.environ[key] for key in _WORKER_ENVIRONMENT if key in os.environ}
    # A `.env` decision model has no key of its own. DSPy reads this one for it.
    decision = job.providers.get("decision_model")
    if decision and decision.api_key is None and (key := os.environ.get("TYPESAFE_API_KEY")):
        env["TYPESAFE_API_KEY"] = key
    paths = [str(PROJECT_ROOT / "src"), *filter(None, [env.get("PYTHONPATH")])]
    return env | {"PYTHONPATH": os.pathsep.join(paths), "PYTHONUNBUFFERED": "1"}


@dataclass
class _Report:
    """What a worker has said so far."""

    watch: Callable[[dict[str, Any]], object]
    progress: dict[str, Any] = field(default_factory=dict)
    result: dict[str, Any] | None = None
    error: str | None = None
    log: deque[str] = field(default_factory=lambda: deque(maxlen=200))

    def read(self, line: bytes) -> None:
        match json.loads(line):
            case {"result": dict(result)}:
                self.result = result
            case {"error": str(error)}:
                self.error = error
            case {"progress": dict(progress)}:
                self.progress = progress
                self.watch(progress)

    def outcome(
        self, code: int | None, secrets: Sequence[str]
    ) -> tuple[models.TerminalStatus, dict[str, Any]]:
        if code == 130:
            return "cancelled", {}
        if code == 0 and self.result is not None:
            state = self.result.pop("state", None)
            return "completed", scrub_secrets(self.result, secrets) | {"state": state}
        log = scrub_secrets("".join(self.log), secrets)
        _LOG.warning("The optimizer stopped with code %s\n%s", code, log)
        error = self.error or f"The optimizer stopped with code {code}"
        return "failed", {"error": scrub_secrets(error, secrets)[:500]}


async def supervise(
    db: models.SessionFactory,
    settings: Settings,
    run_id: UUID,
    job: Job,
    watch: Callable[[dict[str, Any]], object] = lambda _: None,
) -> None:
    """Run the worker to its end. Cancelling the run, or this task, stops the worker."""
    secrets = factory.optimizer_secrets(settings, job.providers)
    report = _Report(watch)
    status: models.TerminalStatus = "cancelled"
    outcome: dict[str, Any] = {}
    try:
        code = await _work(db, run_id, job, report)
        status, outcome = report.outcome(code, secrets)
    except Exception as error:
        _LOG.warning("The optimizer could not run (%s)", type(error).__name__)
        status, outcome = "failed", {"error": scrub_secrets(str(error), secrets)[:500]}
    finally:
        async with db.begin() as session:
            await optimize.finish_optimization(session, run_id, status, **outcome)


async def _work(db: models.SessionFactory, run_id: UUID, job: Job, report: _Report) -> int | None:
    # The worker starts in an empty folder, so it cannot read the server's .env file.
    with TemporaryDirectory(prefix="fleet-optimize-") as folder:
        worker = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "fleet_rlm.optimize.worker",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=_LINE_BYTES,
            cwd=folder,
            env=_worker_env(job),
            start_new_session=True,  # Ctrl+C reaches this process, which then stops the worker.
        )
        if worker.stdin is None or worker.stdout is None or worker.stderr is None:
            raise RuntimeError("Optimization worker subprocess pipes were not created")
        heartbeat = asyncio.create_task(_heartbeat(db, run_id, worker, report))
        try:
            await asyncio.gather(
                _send(worker.stdin, job.model_dump_json().encode()),
                _each_line(worker.stdout, report.read),
                _each_line(
                    worker.stderr, lambda line: report.log.append(line.decode("utf-8", "replace"))
                ),
            )
            return await worker.wait()
        finally:
            heartbeat.cancel()
            await _stop(worker)


async def _send(stream: asyncio.StreamWriter, data: bytes) -> None:
    with suppress(BrokenPipeError, ConnectionResetError):  # Its exit code tells why it left.
        stream.write(data)
        await stream.drain()
    stream.close()


async def _each_line(stream: asyncio.StreamReader, use: Callable[[bytes], object]) -> None:
    while line := await stream.readline():
        use(line)


async def _heartbeat(
    db: models.SessionFactory, run_id: UUID, worker: asyncio.subprocess.Process, report: _Report
) -> None:
    running = True
    while running:
        await asyncio.sleep(_HEARTBEAT_SECONDS)
        try:
            async with db.begin() as session:
                running = await optimize.save_optimization_progress(
                    session, run_id, report.progress
                )
        except SQLAlchemyError as error:
            _LOG.warning("Could not save optimizer progress (%s)", type(error).__name__)
    await _stop(worker)


async def _stop(worker: asyncio.subprocess.Process) -> None:
    """Ask first, so the worker can delete its sandboxes."""
    if worker.returncode is not None:
        return
    with suppress(ProcessLookupError):
        worker.terminate()
        try:
            async with asyncio.timeout(_STOP_SECONDS):
                await worker.wait()
        except TimeoutError:
            worker.kill()
            await worker.wait()


async def stop_all(tasks: set[asyncio.Task[Any]]) -> None:
    """Cancel the runs this server started, and wait until their workers are gone."""
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.wait(tasks)
