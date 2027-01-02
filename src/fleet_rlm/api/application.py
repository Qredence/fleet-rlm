"""FastAPI application assembly, startup, and health probes."""

import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager, closing
from pathlib import Path

import dspy
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from fleet_rlm.api import chat, files, knowledge, optimize, projects, providers, sessions
from fleet_rlm.api.deps import DbDep, RuntimeDep, WorkspaceAccess, require_auth
from fleet_rlm.config import WORKSPACE_STARTUP_HELP, Settings
from fleet_rlm.db import core, models
from fleet_rlm.db import sessions as db_sessions
from fleet_rlm.db.projects import ProjectError
from fleet_rlm.llm import catalog, factory, gateway, resolution
from fleet_rlm.llm.access import ModelDiscoveryError
from fleet_rlm.optimize import jobs as optimize_runs
from fleet_rlm.resources import bundled
from fleet_rlm.runtime import Runtime
from fleet_rlm.sandbox.daytona import DaytonaError, SandboxStartupError, make_daytona_client
from fleet_rlm.skills.registry import SkillRegistry
from fleet_rlm.storage import ObjectStorage, StorageError, StorageObjectMissing
from fleet_rlm.tracing import tracking_client
from fleet_rlm.turn.cleanup import sweep_objects

_LOG = logging.getLogger(__name__)


async def _warm_neon_gateway_catalog(settings: Settings) -> None:
    if not any(
        gateway.uses_env_neon_gateway(settings, role)
        for role in ("llm_model", "sub_llm_model", "decision_model")
    ):
        return
    host, token = resolution.resolve_branch_gateway_credentials(settings)
    try:
        await catalog.list_models("neon_ai_gateway", host, token)
    except (catalog.ProviderProbeError, ValueError) as error:
        _LOG.warning("Could not warm Neon AI Gateway model catalog (%s)", type(error).__name__)


def _log_sweep_failure(sweep: asyncio.Task[bool]) -> None:
    if not sweep.cancelled() and (error := sweep.exception()):
        _LOG.warning("Unused objects will be deleted later (%s)", type(error).__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    settings = Settings()
    engine, sessionmaker = core.create_db(settings)
    try:
        await core.check_schema_revision(engine)
        await db_sessions.reap_stale_runs(sessionmaker, settings.stale_run_timeout_seconds)
        dspy.configure_cache(enable_disk_cache=False, enable_memory_cache=False)
        skills = SkillRegistry.load(settings.skills_dir, fallback_to_bundled=True)
        turn_semaphore = asyncio.Semaphore(settings.max_concurrent_turns_per_worker)
        await _warm_neon_gateway_catalog(settings)
        async with AsyncExitStack() as clients:
            clients.enter_context(dspy.context(disable_history=True))
            lm = resolution.settings_lm(settings, settings.llm_model)
            clients.push_async_callback(factory.close_lm, lm)
            sub_lm = resolution.settings_lm(settings, settings.sub_llm_model)
            clients.push_async_callback(factory.close_lm, sub_lm)
            decision_lm = resolution.resolve_decision_lm(settings, allow_sync_discovery=False)
            if not factory.is_ambient_lm(decision_lm):
                clients.push_async_callback(factory.close_lm, decision_lm)
            storage = clients.enter_context(closing(ObjectStorage(settings)))
            daytona = await clients.enter_async_context(make_daytona_client(settings))
            runtime = Runtime(
                settings=settings,
                sessionmaker=sessionmaker,
                daytona=daytona,
                storage=storage,
                skills=skills,
                lm=lm,
                sub_lm=sub_lm,
                decision_lm=decision_lm,
                turn_semaphore=turn_semaphore,
                tracking_pending=bool(settings.mlflow_tracking_uri),
            )
            if runtime.tracking_pending:
                await clients.enter_async_context(
                    tracking_client(runtime, optimize_runs.experiment(settings))
                )
            # LIFO: drain orphaned turn workers before tearing down MLflow tracking and shared LMs.
            clients.push_async_callback(
                runtime.drain_orphaned_workers, settings.turn_cancel_grace_seconds
            )
            clients.push_async_callback(optimize_runs.stop_all, runtime.optimizations)
            clients.push_async_callback(runtime.close_runs)
            app.state.runtime = runtime
            # Storage can be slow, so the server doesn't wait for the sweep to start serving.
            sweep = asyncio.create_task(sweep_objects(runtime))
            sweep.add_done_callback(_log_sweep_failure)
            clients.push_async_callback(optimize_runs.stop_all, {sweep})
            yield
    finally:
        app.state.runtime = None
        await engine.dispose()


async def _invalid_request(_request: Request, error: RequestValidationError) -> JSONResponse:
    details = []
    for issue in error.errors():
        kind, location, message = issue["type"], issue["loc"], issue["msg"]
        if kind == "extra_forbidden":
            location = location[:-1]
        if kind in {"value_error", "assertion_error"}:
            message = "Invalid value"
        details.append({"type": kind, "loc": list(location), "msg": message})
    return JSONResponse({"detail": details}, status_code=422)


async def _project_error(_request: Request, error: ProjectError) -> JSONResponse:
    return JSONResponse({"detail": str(error)}, status_code=error.status)


def _answer(status: int, detail: str = "", *, log: str = ""):
    """Answer an error with this detail, or with its own message when there is none."""

    async def handler(_request: Request, error: Exception) -> JSONResponse:
        if log:  # Type names only. A message can hold an address or a path.
            names = [type(item).__name__ for item in (error, error.__cause__) if item]
            _LOG.warning("%s (%s)", log, " from ".join(names))
        return JSONResponse({"detail": detail or str(error)}, status_code=status)

    return handler


app = FastAPI(
    title="Fleet RLM",
    lifespan=lifespan,
    max_body_size=1 * 1024 * 1024,
    exception_handlers={
        RequestValidationError: _invalid_request,
        resolution.InvalidWorkspaceSettings: _answer(409),
        ModelDiscoveryError: _answer(503),
        ProjectError: _project_error,
        models.ProviderConflictError: _answer(409),
        models.SessionNotFoundError: _answer(404, "Session not found"),
        StorageObjectMissing: _answer(404, "File not found"),
        StorageError: _answer(503, "Workspace storage unavailable"),
        SandboxStartupError: _answer(503, WORKSPACE_STARTUP_HELP, log="Workspace startup failed"),
        DaytonaError: _answer(502, "Workspace service unavailable", log="Daytona request failed"),
    },
)


@app.get("/healthz")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/readyz")
async def readiness(runtime: RuntimeDep, db: DbDep) -> dict[str, str]:
    if runtime.daytona is None:
        raise HTTPException(503, "Workspace client is not ready")
    try:
        await db.execute(text("SELECT 1"))
    except SQLAlchemyError as error:
        raise HTTPException(503, "Database is not ready") from error
    return {"status": "ok"}


app.add_middleware(WorkspaceAccess)

api_router = APIRouter(prefix="/api", dependencies=[Depends(require_auth)])
for router in (
    sessions.router,
    files.router,
    knowledge.memories_router,
    knowledge.skills_router,
    projects.router,
    providers.settings_router,
    providers.router,
    optimize.router,
    chat.router,
):
    api_router.include_router(router)
app.include_router(api_router)


def serve_web(app: FastAPI, web: Path) -> None:
    """Serve the built web app from the same address. API routes win over its files."""

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        # This page names the other files of its release, so a browser must not keep an old one.
        return FileResponse(web / "index.html", headers={"Cache-Control": "no-cache"})

    app.frontend("/", directory=web, fallback=None)


if (_web := bundled("web")).is_dir():
    serve_web(app, _web)
