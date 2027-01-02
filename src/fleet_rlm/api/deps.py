"""What routes share: access checks, dependencies and model-selection validation."""

import asyncio
import re
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated, Any, Literal
from urllib.parse import quote, urlsplit, urlunsplit
from uuid import UUID

from fastapi import Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import AfterValidator, BaseModel
from pydantic_core import PydanticCustomError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.types import ASGIApp, Receive, Scope, Send

from fleet_rlm.config import (
    ExecTimeoutSeconds,
    HistoryMaxChars,
    HistoryMaxTurns,
    ProviderDialect,
    RlmMaxDepth,
    RlmMaxIters,
    RlmMaxLlmCalls,
    RlmMaxOutputChars,
    Settings,
)
from fleet_rlm.db import knowledge, models
from fleet_rlm.llm import gateway, resolution
from fleet_rlm.llm.access import (
    ChatModelRole,
    _gateway_chat_models,
    _listed_gateway_model,
    _registered_model,
    chat_model_label,
    effective_settings,
)
from fleet_rlm.runtime import Runtime
from fleet_rlm.skills.registry import SkillRegistry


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


async def skill_registry(runtime: Runtime, project_id: UUID | None = None) -> SkillRegistry:
    """Bundled skills plus the installed skills that every worker reads from Postgres."""
    async with runtime.sessionmaker() as db:
        documents = await knowledge.list_installed_skills(db, project_id)
    return await asyncio.to_thread(runtime.skills.with_installed, documents)


def display_endpoint_url(value: str | None) -> str | None:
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


def display_name(value: str) -> str:
    name = value.strip()
    if not 1 <= len(name) <= 120 or _has_control_chars(name):
        raise PydanticCustomError(
            "display_name", "Use a name of 1 to 120 characters without control characters"
        )
    return name


def refuse_null(value: Any) -> Any:
    if value is None:
        raise PydanticCustomError("null", "Leave this field out instead of sending null")
    return value


DisplayName = Annotated[str, AfterValidator(display_name)]
# Blank text means the same as null.
OptionalText = Annotated[str | None, AfterValidator(lambda value: (value or "").strip() or None)]


async def require_session(db: AsyncSession, session_id: UUID) -> models.Session:
    session = await db.scalar(
        select(models.Session).where(
            models.Session.id == session_id,
            models.Session.deleting.is_(False),
        )
    )
    if session is None:
        raise models.SessionNotFoundError(session_id)
    return session


async def require_idle(db: AsyncSession, session: models.Session) -> None:
    if await db.scalar(
        select(models.Run.id).where(
            models.Run.session_id == session.id,
            models.Run.status == "running",
        )
    ):
        raise HTTPException(409, "Session already has a running turn")


class TemporaryFileResponse(FileResponse):
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await asyncio.to_thread(Path(self.path).unlink, missing_ok=True)


def _create_temp_file(prefix: str) -> Path:
    with NamedTemporaryFile(prefix=prefix, delete=False) as temporary:
        return Path(temporary.name)


async def stream_temp_download(
    filename: str,
    fetch: Callable[[Path], Awaitable[None]],
    *,
    prefix: str = "fleet-download-",
) -> Response:
    """Download into a temporary file, stream it as an attachment, and always unlink it."""
    path = await asyncio.to_thread(_create_temp_file, prefix)
    try:
        await fetch(path)
    except Exception, asyncio.CancelledError:
        await asyncio.to_thread(path.unlink, missing_ok=True)
        raise
    encoded = quote(filename, safe="")
    return TemporaryFileResponse(
        path,
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{encoded}"},
        media_type="application/octet-stream",
    )


_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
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
            origin is None or origin == f"{url.scheme}://{url.netloc}"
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


class WorkspaceAccess:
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


def can_manage_settings(request: Request, runtime: RuntimeDep) -> bool:
    access = getattr(request.state, "fleet_access", None)
    return access == "provider_admin" or (
        access in ("local", "workspace")
        and not runtime.settings.provider_admin_token
        and _direct_loopback(request)
    )


def require_settings_access(request: Request, runtime: RuntimeDep) -> None:
    if not can_manage_settings(request, runtime):
        raise HTTPException(403, "Use the administrator token to change installation settings")


def require_provider_admin(request: Request, runtime: RuntimeDep) -> None:
    if request.state.fleet_access == "provider_admin" or (
        request.state.fleet_access == "local" and not runtime.settings.provider_admin_token
    ):
        return
    raise HTTPException(403, "Provider administration requires the administrator token")


class WorkspaceSettingsFields(BaseModel):
    llm_model: str
    sub_llm_model: str
    decision_model: str
    rlm_max_iters: RlmMaxIters
    rlm_max_llm_calls: RlmMaxLlmCalls
    rlm_max_depth: RlmMaxDepth
    rlm_max_output_chars: RlmMaxOutputChars
    history_max_turns: HistoryMaxTurns
    history_max_chars: HistoryMaxChars
    daytona_exec_timeout_seconds: ExecTimeoutSeconds


def settings_fields(settings: Settings) -> WorkspaceSettingsFields:
    return WorkspaceSettingsFields.model_validate(settings, from_attributes=True)


def env_chat_model_label(selected: str) -> str:
    return chat_model_label(re.split(r"[/:]", selected, maxsplit=1)[-1])


async def env_chat_models(
    base: Settings, effective: Settings, role: ChatModelRole
) -> list[tuple[str, str, ProviderDialect | None]]:
    """List configured and discovered environment models compatible with the selected role."""
    gateway_models = await _gateway_chat_models(effective, role)
    candidates = dict.fromkeys(
        (
            effective.llm_model,
            effective.sub_llm_model,
            base.llm_model,
            base.sub_llm_model,
            *(gateway_models or ()),
        )
    )
    provider = "Environment" if gateway_models is None else "Neon AI Gateway"
    entries: list[tuple[str, str, ProviderDialect | None]] = []
    for name in candidates:
        try:
            resolution.validate_env_model(base, role, name)
        except ValueError:
            continue
        if gateway_models is None or _listed_gateway_model(effective, role, name, gateway_models):
            entries.append((name, provider, resolution.env_model_dialect(effective, role, name)))
    return entries


def _ensure_provider_chat_model(provider: models.LLMProvider, name: str) -> None:
    if provider.dialect == "typesafe":
        raise ValueError("Select a chat model. TypeSafe models only make decisions")
    if provider.dialect == "neon_ai_gateway":
        cached_role = next(
            (item.role for item in resolution.cached_models(provider) if item.id == name), None
        )
        if cached_role == "decision" or gateway.is_neon_jev_model(name):
            raise ValueError("Select a chat model. TypeSafe models only make decisions")


async def validate_workspace_model(
    runtime: Runtime, role: gateway.WorkspaceModelRole, selection: str
) -> None:
    """Validate a workspace Settings model override for *role*."""
    if role == "decision_model":
        await validate_decision_model(runtime, selection)
        return
    if selection.startswith("provider/"):
        provider, name = await _registered_model(runtime, selection)
        _ensure_provider_chat_model(provider, name)
        return
    resolution.validate_env_model(runtime.settings, role, selection)


async def validate_chat_model(
    runtime: Runtime,
    selection: str,
    *,
    effective: Settings | None = None,
) -> None:
    """Validate a thread chat model pick against registered providers or listed env chat models."""
    if selection.startswith("provider/"):
        provider, name = await _registered_model(runtime, selection)
        _ensure_provider_chat_model(provider, name)
        return
    resolution.validate_env_model(runtime.settings, "llm_model", selection)
    resolved = effective if effective is not None else await effective_settings(runtime)
    entries = await env_chat_models(runtime.settings, resolved, "llm_model")
    if all(selection != name for name, _, _ in entries):
        raise ValueError("Select a chat model from the available model list")


async def validate_decision_model(runtime: Runtime, selection: str) -> None:
    if selection.startswith("provider/"):
        provider, model = await _registered_model(runtime, selection)
        if provider.dialect == "typesafe" and resolution.is_valid_decision_model_name(model):
            return
        if provider.dialect == "neon_ai_gateway" and resolution.is_valid_decision_model_name(
            model, allow_neon_gateway=True
        ):
            return
        raise ValueError("Select a compatible TypeSafe Jev decision model")
    uses_gateway = gateway.uses_env_neon_gateway(runtime.settings, "decision_model")
    if selection.startswith("typesafe:") and resolution.is_valid_decision_model_name(
        selection, allow_neon_gateway=uses_gateway
    ):
        return
    if uses_gateway and resolution.is_valid_decision_model_name(selection, allow_neon_gateway=True):
        return
    raise ValueError("Select a compatible TypeSafe Jev decision model")
