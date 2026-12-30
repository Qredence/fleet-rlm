"""Who may call the API: local loopback, shared bearer, and Neon Auth EdDSA JWTs."""

import secrets
from typing import Annotated

import dspy
from fastapi import Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.types import ASGIApp, Receive, Scope, Send

from ..accounts import Account, load_account
from ..auth import (
    ADMIN_TOKEN_USER_ID,
    WORKSPACE_USER_ID,
    AuthError,
    AuthServiceUnavailableError,
    Principal,
)
from ..config import Settings
from ..runtime import Runtime
from .dependencies import RuntimeDep, get_runtime

_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
_PROXY_HEADERS = ("forwarded", "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto")
_BEARER = HTTPBearer(
    scheme_name="FleetBearer",
    description="Fleet workspace bearer, Neon Auth JWT, or provider administrator bearer.",
    auto_error=False,
)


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


def _matches_secret(supplied: str, secret: object) -> bool:
    if not supplied or secret is None:
        return False
    get_value = getattr(secret, "get_secret_value", None)
    expected = get_value() if callable(get_value) else None
    if not isinstance(expected, str) or not expected:
        return False
    return secrets.compare_digest(supplied.encode(), expected.encode())


def _require_https_if_remote(request: Request, *, local: bool) -> None:
    if not local and request.scope.get("scheme") != "https":
        raise HTTPException(403, "Workspace access requires HTTPS")


def _bearer_principal(
    request: Request,
    *,
    local: bool,
    supplied: str,
    is_admin_token: bool,
    settings: Settings,
) -> Principal:
    if not supplied:
        raise _invalid_bearer()
    _require_https_if_remote(request, local=local)
    is_workspace = _matches_secret(supplied, settings.api_bearer_token)
    if not (is_admin_token or is_workspace):
        raise _invalid_bearer()
    if is_admin_token:
        return Principal(
            user_id=WORKSPACE_USER_ID,
            is_admin=True,
            auth_kind="provider_admin",
        )
    return Principal(
        user_id=WORKSPACE_USER_ID,
        # Remote callers always need the separate administrator token.
        is_admin=local and settings.provider_admin_token is None,
        auth_kind="workspace_bearer",
    )


async def _workspace_access(request: Request, runtime: Runtime) -> Principal:
    settings = runtime.settings
    local = not settings.shared_deployment and _direct_loopback(request)
    credentials = await _BEARER(request)
    supplied = credentials.credentials if credentials else ""
    admin_token = settings.provider_admin_token
    is_admin_token = _matches_secret(supplied, admin_token)
    mode = settings.auth_mode

    if mode == "local":
        if not local:
            raise _invalid_bearer()
        if is_admin_token:
            return Principal(
                user_id=WORKSPACE_USER_ID,
                is_admin=True,
                auth_kind="provider_admin",
            )
        return Principal(
            user_id=WORKSPACE_USER_ID,
            is_admin=admin_token is None,
            auth_kind="local",
        )

    if mode == "bearer":
        return _bearer_principal(
            request,
            local=local,
            supplied=supplied,
            is_admin_token=is_admin_token,
            settings=settings,
        )

    # neon_auth mode
    if not supplied:
        raise _invalid_bearer()
    _require_https_if_remote(request, local=local)
    if is_admin_token:
        return Principal(
            user_id=ADMIN_TOKEN_USER_ID,
            is_admin=True,
            auth_kind="provider_admin",
        )
    verifier = runtime.auth_verifier
    if verifier is None:
        raise AuthServiceUnavailableError()
    return await verifier.verify(supplied)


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
                    request.state.principal = await _workspace_access(request, runtime)
                except AuthError as error:
                    response = JSONResponse(
                        {"detail": error.detail},
                        status_code=error.status,
                        headers=error.headers or None,
                    )
                    await response(scope, receive, send)
                    return
                except HTTPException as error:
                    response = JSONResponse(
                        {"detail": error.detail},
                        status_code=error.status_code,
                        headers=error.headers,
                    )
                    await response(scope, receive, send)
                    return
        if scope["type"] == "http":
            with dspy.context(disable_history=True):
                await self.app(scope, receive, send)
            return
        await self.app(scope, receive, send)


async def require_auth(
    request: Request,
    _credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_BEARER)],
) -> None:
    if not isinstance(getattr(request.state, "principal", None), Principal):
        raise _invalid_bearer()


def require_principal(request: Request) -> Principal:
    principal = getattr(request.state, "principal", None)
    if not isinstance(principal, Principal):
        raise _invalid_bearer()
    return principal


PrincipalDep = Annotated[Principal, Depends(require_principal)]


def require_admin(principal: PrincipalDep) -> Principal:
    if not principal.is_admin:
        raise HTTPException(403, "Administrator access required")
    return principal


AdminDep = Annotated[Principal, Depends(require_admin)]


def require_key_manager(principal: PrincipalDep) -> Principal:
    """Administrators manage the server's keys. Users who bring keys manage their own."""
    if principal.key_owner is None:
        return require_admin(principal)
    return principal


async def _request_account(principal: PrincipalDep, runtime: RuntimeDep) -> Account:
    return await load_account(runtime.sessionmaker, runtime.settings, principal.key_owner)


# Whose keys and models this request uses.
AccountDep = Annotated[Account, Depends(_request_account)]
