"""FastAPI application assembly, startup, and health probes."""

import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager, closing
from pathlib import Path
from tempfile import gettempdir

import dspy
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from . import db as store
from . import llm, opt_runner, optimize_runs, rlm
from .config import Settings
from .db.projects import ProjectError
from .http import (
    chat,
    files,
    memories,
    optimizations,
    optimize,
    projects,
    providers,
    sessions,
    settings,
    skills,
)
from .http.access import SettingsCORS, WorkspaceAccess, require_auth
from .http.dependencies import WORKSPACE_STARTUP_HELP, DbDep, RuntimeDep
from .interpreter import (
    DaytonaError,
    SandboxStartupError,
    make_daytona_client,
)
from .runtime import Runtime
from .skills import SkillRegistry
from .storage import ObjectStorage, StorageError, StorageObjectMissing
from .tracing import tracking_client

_LOG = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    settings = Settings()
    engine, sessionmaker = store.create_db(settings)
    try:
        await store.check_schema_revision(engine)
        await store.reap_stale_runs(sessionmaker, settings.stale_run_timeout_seconds)
        await store.reap_stale_optimization_jobs(
            sessionmaker, settings.optimization_heartbeat_stale_seconds
        )
        skills = SkillRegistry.load(settings.skills_dir, fallback_to_bundled=True)
        lm = llm.settings_lm(settings, settings.llm_model)
        sub_lm = llm.settings_lm(settings, settings.sub_llm_model)
        decision_lm = dspy.LM(settings.decision_model)
        optimized_program_state = (
            rlm.read_rlm_state(path, settings, sub_lm)
            if (path := settings.optimized_program_path) is not None
            else None
        )
        turn_semaphore = asyncio.Semaphore(settings.max_concurrent_turns_per_worker)
        cache_dir = opt_runner.ensure_private_cache_dir(
            settings.artifact_cache_dir or (Path(gettempdir()) / "fleet-rlm-artifacts")
        )
        with closing(ObjectStorage(settings)) as storage:
            async with AsyncExitStack() as clients:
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
                    optimized_program_state=optimized_program_state,
                    tracking_pending=bool(settings.mlflow_tracking_uri),
                    artifact_cache_dir=cache_dir,
                )
                if runtime.tracking_pending:
                    await clients.enter_async_context(
                        tracking_client(runtime, opt_runner.optimization_experiment(settings))
                    )
                clients.push_async_callback(opt_runner.shutdown_optimization_runtime, runtime)
                clients.push_async_callback(optimize_runs.stop_all, runtime.optimizations)
                app.state.runtime = runtime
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
        ProjectError: _project_error,
        store.OptimizationConflictError: _answer(409),
        store.SessionNotFoundError: _answer(404, "Session not found"),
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
app.add_middleware(SettingsCORS)

api_router = APIRouter(prefix="/api", dependencies=[Depends(require_auth)])
for router in (
    sessions.router,
    files.router,
    memories.router,
    skills.router,
    projects.router,
    settings.router,
    providers.router,
    optimize.router,
    optimizations.router,
    chat.router,
):
    api_router.include_router(router)
app.include_router(api_router)
