"""Public auth config schema and authenticated identity endpoint."""

from fastapi import APIRouter, Response
from pydantic import BaseModel

from fleet_rlm.auth import AuthKind, AuthMode
from fleet_rlm.http.access import PrincipalDep
from fleet_rlm.http.dependencies import RuntimeDep

router = APIRouter(prefix="/auth", tags=["auth"])


class AuthConfigResponse(BaseModel):
    auth_mode: AuthMode
    neon_auth_url: str | None = None
    require_email_verification: bool = False


class MeResponse(BaseModel):
    user_id: str
    auth_mode: AuthMode
    auth_kind: AuthKind
    is_admin: bool
    email: str | None = None
    name: str | None = None


@router.get("/me")
async def me(response: Response, principal: PrincipalDep, runtime: RuntimeDep) -> MeResponse:
    response.headers["Cache-Control"] = "private, no-store"
    return MeResponse(
        user_id=principal.user_id,
        auth_mode=runtime.settings.auth_mode,
        auth_kind=principal.auth_kind,
        is_admin=principal.is_admin,
        email=principal.email,
        name=principal.name,
    )
