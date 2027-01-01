"""Who may call the API: bearer tokens and direct local access."""

import secrets
from typing import Annotated, Literal

from fastapi import Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.types import ASGIApp, Receive, Scope, Send

from fleet_rlm.config import Settings
from fleet_rlm.http.dependencies import RuntimeDep, get_runtime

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
