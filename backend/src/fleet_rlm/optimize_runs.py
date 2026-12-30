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
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import undefer

from . import datasets, llm
from . import db as store
from .config import ARTIFACT_LIMITS, LM_LIMITS, RLM_LIMITS, Settings, scrub_secrets
from .resources import BACKEND_ROOT, bundled

_LOG = logging.getLogger(__name__)

type Budget = Literal["quick", "light", "medium", "heavy"]
type ModelRole = Literal["llm_model", "sub_llm_model", "decision_model"]

BUILTIN = "Built-in cases"
_ROLES: dict[store.ProgramName, tuple[ModelRole, ...]] = {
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


class Request(BaseModel):
    """What to score or improve, and with which cases."""

    program: store.ProgramName
    kind: store.OptimizationKind
    budget: Budget = "light"
    model: str | None = None  # Instead of the one chats use.
    dataset: str = BUILTIN
    rows: list[dict[str, Any]] = Field(repr=False)


class Job(Request):
    """All a worker knows. It travels over stdin, so no key reaches a file or a command line."""

    model_config = ConfigDict(hide_input_in_errors=True)

    state: dict[str, Any] | None = Field(default=None, repr=False)
    settings: dict[str, Any] = Field(repr=False)
    providers: dict[ModelRole, llm.RoleModelConfig] = {}
    installed_skills: list[bytes] = Field(default=[], repr=False)


@cache
def builtin_rows(program: store.ProgramName) -> list[dict[str, Any]]:
    """The cases that ship with Fleet."""
    return datasets.read_dataset(
        (bundled("eval_datasets") / f"{program}.jsonl").read_bytes(), program
    )


def experiment(settings: Settings) -> str:
    """The MLflow experiment that keeps optimizer runs apart from chats."""
    return f"{settings.mlflow_experiment}-optimization"


def model_role(program: store.ProgramName) -> ModelRole:
    """The setting that holds the model a program runs on."""
    return _ROLES[program][0]


async def start(db: store.SessionFactory, settings: Settings, request: Request) -> tuple[UUID, Job]:
    """Claim the single running slot. `settings` already holds the workspace's choices."""
    if request.model:
        settings = settings.model_copy(update={model_role(request.program): request.model})
    async with db() as session:
        version = await session.scalar(
            select(store.OptimizationRun)
            .where(store.OptimizationRun.active, store.OptimizationRun.program == request.program)
            .options(undefer(store.OptimizationRun.state))
        )
        installed = await store.list_installed_skills(session)
        registered = {}
        for role in _ROLES[request.program]:
            if provider_id := store.model_provider_id(getattr(settings, role)):
                # Runs spend the server's keys, never those of a user.
                registered[role] = await session.scalar(
                    select(store.LLMProvider).where(
                        store.LLMProvider.id == provider_id,
                        store.LLMProvider.owner_user_id.is_(None),
                    )
                )
        job = Job(
            **dict(request),
            state=version.state if version else None,
            settings=_worker_settings(settings, request.program),
            installed_skills=[] if request.program == "memory" else installed,
        )
    for role in _ROLES[request.program]:
        if role in registered:
            job.providers[role] = await asyncio.to_thread(
                _credential, settings, role, registered[role]
            )
        elif env_role := await asyncio.to_thread(
            llm.resolve_env_role_config,
            settings,
            role,
            allow_floating_expansion=(request.kind != "optimize"),
        ):
            job.providers[role] = env_role
    run = store.OptimizationRun(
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
        return await store.start_optimization(session, run), job


def _credential(
    settings: Settings, role: ModelRole, provider: store.LLMProvider | None
) -> llm.RoleModelConfig:
    if provider is None:
        raise ValueError("The selected provider no longer exists")
    base = provider.base_url
    if base:
        base = llm.validate_endpoint_url(base, allow_private=settings.allow_private_llm_endpoints)
    encrypted = provider.api_key_ciphertext
    parsed = llm.parse_provider_model(getattr(settings, role))
    assert parsed is not None
    spec = llm.ProviderSpec(
        name=provider.name,
        dialect=provider.dialect,
        credential_source=provider.credential_source,
        api_mode=provider.api_mode,
        base_url=base,
        api_key=None
        if provider.credential_source == "branch_env"
        else (llm.decrypt_secret(encrypted, settings) if encrypted else llm.KEYLESS_API_KEY),
        cached_models=tuple(
            llm.ProviderModel.model_validate(item) for item in provider.cached_models_json or []
        ),
    )
    return llm.resolve_provider_role_config(settings, spec, parsed[1])


def _worker_settings(settings: Settings, program: store.ProgramName) -> dict[str, Any]:
    """Only the agent's cases need the workspace model key and a sandbox."""
    agent = program == "agent"
    disabled = "disabled"
    # Preserve the empty key for local gateways so settings_lm uses the same placeholder as chat.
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
    # DSPy reads this key itself when the decision model is not a registered provider's.
    if job.program != "agent" and "decision_model" not in job.providers:
        if key := os.environ.get("TYPESAFE_API_KEY"):
            env["TYPESAFE_API_KEY"] = key
    paths = [str(BACKEND_ROOT / "src"), *filter(None, [env.get("PYTHONPATH")])]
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
    ) -> tuple[store.TerminalStatus, dict[str, Any]]:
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
    db: store.SessionFactory,
    settings: Settings,
    run_id: UUID,
    job: Job,
    watch: Callable[[dict[str, Any]], object] = lambda _: None,
) -> None:
    """Run the worker to its end. Cancelling the run, or this task, stops the worker."""
    secrets = llm.optimizer_secrets(settings, job.providers)
    report = _Report(watch)
    status: store.TerminalStatus = "cancelled"
    outcome: dict[str, Any] = {}
    try:
        code = await _work(db, run_id, job, report)
        status, outcome = report.outcome(code, secrets)
    except Exception as error:
        _LOG.warning("The optimizer could not run (%s)", type(error).__name__)
        status, outcome = "failed", {"error": scrub_secrets(str(error), secrets)[:500]}
    finally:
        async with db.begin() as session:
            await store.finish_optimization(session, run_id, status, **outcome)


async def _work(db: store.SessionFactory, run_id: UUID, job: Job, report: _Report) -> int | None:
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
        assert worker.stdin and worker.stdout and worker.stderr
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
    db: store.SessionFactory, run_id: UUID, worker: asyncio.subprocess.Process, report: _Report
) -> None:
    running = True
    while running:
        await asyncio.sleep(_HEARTBEAT_SECONDS)
        try:
            async with db.begin() as session:
                running = await store.save_optimization_progress(session, run_id, report.progress)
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


async def stop_all(tasks: set[asyncio.Task[None]]) -> None:
    """Cancel the runs this server started, and wait until their workers are gone."""
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.wait(tasks)
