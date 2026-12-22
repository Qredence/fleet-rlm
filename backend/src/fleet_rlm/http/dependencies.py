"""Application runtime and common FastAPI dependencies."""

import asyncio
import logging
import secrets
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import gettempdir
from typing import Annotated, Any, Literal, Protocol
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

import dspy
from fastapi import Depends, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import AfterValidator
from pydantic_core import PydanticCustomError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.types import ASGIApp, Receive, Scope, Send

from .. import chatgpt_plan
from .. import db as store
from ..config import Settings
from ..db.models import ProjectSkill
from ..interpreter import (
    AsyncDaytona,
    delete_pending_sandbox,
    delete_sandbox_by_id,
    safe_workspace_component,
)
from ..skills import SkillRegistry
from ..storage import ObjectStorage, StorageError

_LOG = logging.getLogger(__name__)

_STREAM_HEADER = "x-vercel-ai-ui-message-stream"


@dataclass
class Runtime:
    settings: Settings
    sessionmaker: store.SessionFactory
    daytona: AsyncDaytona
    storage: ObjectStorage
    skills: SkillRegistry
    lm: dspy.BaseLM
    sub_lm: dspy.BaseLM
    decision_lm: dspy.BaseLM
    turn_semaphore: asyncio.Semaphore
    optimized_program_state: dict[str, Any] | None
    mlflow_experiment_id: str | None = None
    mlflow_optimization_experiment_id: str | None = None
    tracking_pending: bool = False
    chatgpt: chatgpt_plan.ChatGPTPlan | None = None
    artifact_cache_dir: Path = field(
        default_factory=lambda: Path(gettempdir()) / "fleet-rlm-artifacts"
    )
    rlm_state_cache: dict[str, dict[str, Any]] = field(default_factory=dict)
    optimization_tasks: dict[UUID, asyncio.Task[None]] = field(default_factory=dict)
    optimization_procs: dict[UUID, Any] = field(default_factory=dict)
    optimization_cancel_events: dict[UUID, asyncio.Event] = field(default_factory=dict)
    shutdown_event: asyncio.Event = field(default_factory=asyncio.Event)
    memory_semaphore: asyncio.Semaphore = field(init=False)

    def __post_init__(self) -> None:
        self.memory_semaphore = asyncio.Semaphore(
            min(4, self.settings.max_concurrent_turns_per_worker)
        )

    @property
    def tracing_enabled(self) -> bool:
        return bool(self.settings.mlflow_tracking_uri) and not self.tracking_pending


def get_runtime(request: Request) -> Runtime:
    runtime = getattr(request.app.state, "runtime", None)
    if runtime is None:
        raise HTTPException(503, "Fleet is not ready")
    return runtime


RuntimeDep = Annotated[Runtime, Depends(get_runtime)]


async def get_db(runtime: RuntimeDep) -> AsyncIterator[AsyncSession]:
    async with runtime.sessionmaker() as db:
        yield db


DbDep = Annotated[AsyncSession, Depends(get_db, scope="function")]


async def _skill_registry(runtime: Runtime, project_id: UUID | None = None) -> SkillRegistry:
    """Bundled skills plus the installed skills that every worker reads from Postgres."""
    rows = await store.list_installed_skills(runtime.sessionmaker)
    documents: list[bytes] = []
    if project_id is not None:
        async with runtime.sessionmaker() as db:
            documents.extend(
                body.encode()
                for body in await db.scalars(
                    select(ProjectSkill.markdown).where(ProjectSkill.project_id == project_id)
                )
            )
    documents.extend(row.markdown.encode() for row in rows)
    return await asyncio.to_thread(runtime.skills.with_installed, documents)


def _display_endpoint_url(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    if parts.scheme in {"http", "https"} and not parts.hostname:
        return None
    if (
        parts.scheme in {"http", "https"}
        or parts.username
        or parts.password
        or parts.query
        or parts.fragment
    ):
        authority = parts.netloc.rsplit("@", 1)[-1]
        return urlunsplit((parts.scheme, authority, parts.path, "", ""))
    return value


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _display_name(value: str) -> str:
    name = value.strip()
    if not 1 <= len(name) <= 120 or _has_control_chars(name):
        raise PydanticCustomError(
            "display_name", "Use a name of 1 to 120 characters without control characters"
        )
    return name


def _refuse_null(value: Any) -> Any:
    if value is None:
        raise PydanticCustomError("null", "Leave this field out instead of sending null")
    return value


DisplayName = Annotated[str, AfterValidator(_display_name)]
# Blank text means the same as null.
OptionalText = Annotated[str | None, AfterValidator(lambda value: (value or "").strip() or None)]


WORKSPACE_STARTUP_HELP = (
    "Fleet could not start the workspace. Try again. If the problem persists, "
    "ask your administrator to check the Daytona image and region."
)


async def _session(db: AsyncSession, session_id: UUID) -> store.Session:
    session = await db.get(store.Session, session_id)
    if session is None or session.deleting:
        raise store.SessionNotFoundError(session_id)
    return session


class _TemporaryFileResponse(FileResponse):
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await asyncio.to_thread(Path(self.path).unlink, missing_ok=True)


async def spool_upload(upload: UploadFile, path: Path, limit: int | None = None) -> None:
    """Copy an upload to disk, because storage reads a file by its path."""
    if limit is not None and (upload.size or 0) > limit:
        raise HTTPException(413, f"File exceeds {limit // 1024**2} MiB")
    with path.open("wb") as destination:
        while chunk := await upload.read(1024 * 1024):
            destination.write(chunk)


def _safe_component(name: str) -> bool:
    return safe_workspace_component(name) and ":" not in name and "%" not in name


def _valid_file_path(path: str) -> bool:
    root, *parts = path.split("/")
    return root in {"files", "artifacts"} and bool(parts) and all(map(_safe_component, parts))


class SessionCleanupRuntime(Protocol):
    settings: Settings
    sessionmaker: store.SessionFactory
    daytona: AsyncDaytona
    storage: ObjectStorage


async def release_deleting_session(
    runtime: SessionCleanupRuntime,
    session_id: UUID,
    sandbox_id: str | None,
    pending_name: str | None,
) -> bool:
    """Remove a session already marked deleting: its VM first, then objects, then the row.

    Provider calls run outside any transaction. A provider error propagates and leaves the
    row marked deleting, so the API or the operator command can retry it. Every step is
    idempotent, so overlapping retries of the same session are safe.
    """
    if sandbox_id:
        await delete_sandbox_by_id(runtime.daytona, sandbox_id)
    if pending_name:
        await delete_pending_sandbox(runtime.daytona, runtime.settings, pending_name)
    await _reclaim_discarded_objects(runtime, session_id)
    await runtime.storage.delete_session(session_id)
    async with runtime.sessionmaker() as db, db.begin():
        session = await db.get(store.Session, session_id, with_for_update=True)
        if session is None or not session.deleting:
            return False
        await db.delete(session)
    return True


async def _reclaim_discarded_objects(runtime: SessionCleanupRuntime, session_id: UUID) -> None:
    reclaimed = []
    try:
        for entry in await store.list_discarded_objects(runtime.sessionmaker, session_id):
            await runtime.storage.reclaim(entry.object_key, entry.upload_id)
            reclaimed.append(entry.object_key)
    finally:
        if reclaimed:
            await store.forget_discarded_objects(runtime.sessionmaker, reclaimed)


async def _try_object_cleanup(runtime: Runtime, session_id: UUID) -> None:
    try:
        await _reclaim_discarded_objects(runtime, session_id)
    except (StorageError, SQLAlchemyError) as error:
        _LOG.warning("Workspace object cleanup will retry (%s)", type(error).__name__)


class _SettingsCORS:
    """Configure native CORS on the first HTTP request after lifespan startup."""

    def __init__(self, app: ASGIApp):
        self.app = app
        self.cors: CORSMiddleware | None = None
        self.origins: tuple[str, ...] | None = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        runtime = getattr(scope["app"].state, "runtime", None)
        if runtime is None:
            await self.app(scope, receive, send)
            return
        origins = tuple(runtime.settings.cors_origins)
        if self.cors is None or self.origins != origins:
            self.cors = CORSMiddleware(
                self.app,
                allow_origins=origins,
                allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
                allow_headers=["Authorization", "Content-Type"],
                expose_headers=[_STREAM_HEADER, "Link", "Retry-After"],
            )
            self.origins = origins
        await self.cors(scope, receive, send)


_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


_LOCAL_ORIGINS = {
    f"http://{host}:{port}" for host in ("localhost", "127.0.0.1", "[::1]") for port in (5173, 8000)
}


_PROXY_HEADERS = ("forwarded", "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto")


_BEARER = HTTPBearer(
    scheme_name="FleetBearer",
    description="Fleet workspace or provider administrator bearer.",
    auto_error=False,
)


_Access = Literal["local", "workspace", "provider_admin"]


def _direct_loopback(request: Request) -> bool:
    if (
        request.client is None
        or request.client.host not in _LOCAL_HOSTS
        or any(name in request.headers for name in _PROXY_HEADERS)
        or request.headers.get("sec-fetch-site") == "cross-site"
    ):
        return False
    origin = request.headers.get("origin")
    try:
        url = request.url
        return url.hostname in _LOCAL_HOSTS and (
            origin is None or origin in _LOCAL_ORIGINS or origin == f"{url.scheme}://{url.netloc}"
        )
    except ValueError:
        return False


def _invalid_bearer() -> HTTPException:
    return HTTPException(401, "Invalid bearer token", headers={"WWW-Authenticate": "Bearer"})


async def _workspace_access(request: Request, settings: Settings) -> _Access:
    local = not settings.shared_deployment and _direct_loopback(request)
    workspace, admin = settings.api_bearer_token, settings.provider_admin_token
    credentials = await _BEARER(request)
    supplied = credentials.credentials.encode() if credentials else b""
    is_admin = bool(
        supplied and admin and secrets.compare_digest(supplied, admin.get_secret_value().encode())
    )
    if local and workspace is None:
        return "provider_admin" if is_admin else "local"
    if (
        not workspace
        or not supplied
        or not (is_admin or secrets.compare_digest(supplied, workspace.get_secret_value().encode()))
    ):
        raise _invalid_bearer()
    if not local and request.scope.get("scheme") != "https":
        raise HTTPException(403, "Workspace access requires HTTPS")
    return "provider_admin" if is_admin else "workspace"


class _WorkspaceAccess:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            path = scope["path"]
            root = scope.get("root_path", "").rstrip("/")
            if root and path.startswith(f"{root}/"):
                path = path[len(root) :]
            if path == "/api" or path.startswith("/api/"):
                request = Request(scope)
                try:
                    runtime = get_runtime(request)
                    request.state.fleet_access = await _workspace_access(request, runtime.settings)
                except HTTPException as error:
                    response = JSONResponse(
                        {"detail": error.detail},
                        status_code=error.status_code,
                        headers=error.headers,
                    )
                    await response(scope, receive, send)
                    return
        await self.app(scope, receive, send)


async def require_auth(
    request: Request, _credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_BEARER)]
) -> None:
    if not getattr(request.state, "fleet_access", None):
        raise _invalid_bearer()


def require_provider_admin(request: Request, runtime: RuntimeDep) -> None:
    access = getattr(request.state, "fleet_access", None)
    if access == "provider_admin":
        return
    if access == "local" and not runtime.settings.provider_admin_token:
        return
    raise HTTPException(403, "Provider administration requires the administrator token")


def _local_chatgpt(request: Request, runtime: Runtime) -> chatgpt_plan.ChatGPTPlan | None:
    origin = request.headers.get("origin")
    local = _direct_loopback(request) and (origin is None or origin in _LOCAL_ORIGINS)
    return runtime.chatgpt if local else None
