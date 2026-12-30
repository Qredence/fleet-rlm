"""Principal identity contract and async EdDSA JWT verification for Neon Auth."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

import httpx
import jwt

from fleet_rlm.config import (
    ADMIN_TOKEN_USER_ID,
    WORKSPACE_USER_ID,
    AuthMode,
    format_jwt_sub,
    normalize_member_user_id,
    normalize_neon_user_id,
)

__all__ = [
    "ADMIN_TOKEN_USER_ID",
    "DEFAULT_JWKS_TTL_SECONDS",
    "DEFAULT_JWT_LEEWAY_SECONDS",
    "KID_PATTERN",
    "UNKNOWN_KID_REFRESH_COOLDOWN_SECONDS",
    "WORKSPACE_USER_ID",
    "AuthError",
    "AuthKind",
    "AuthMode",
    "AuthServiceUnavailableError",
    "NeonAuthVerifier",
    "Principal",
    "normalize_member_user_id",
    "normalize_neon_user_id",
]

logger = logging.getLogger(__name__)

type AuthKind = Literal["local", "workspace_bearer", "provider_admin", "neon_jwt"]

UNKNOWN_KID_REFRESH_COOLDOWN_SECONDS = 10.0
DEFAULT_JWKS_TTL_SECONDS = 600.0
DEFAULT_JWT_LEEWAY_SECONDS = 30.0
KID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_INVALID_TOKEN_DETAIL = "Invalid bearer token"  # noqa: S105  # HTTP error detail, not a secret


@dataclass(frozen=True, slots=True)
class Principal:
    user_id: str
    is_admin: bool
    auth_kind: AuthKind
    email: str | None = None
    name: str | None = None

    @property
    def key_owner(self) -> str | None:
        """The user whose own keys pay for this caller. None means the server's."""
        return self.user_id if self.auth_kind == "neon_jwt" and not self.is_admin else None


class AuthError(Exception):
    def __init__(
        self,
        status: int,
        detail: str,
        *,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail
        if headers is not None:
            self.headers = dict(headers)
        elif status == 401:
            self.headers = {"WWW-Authenticate": "Bearer"}
        else:
            self.headers = {}


class AuthServiceUnavailableError(AuthError):
    def __init__(self, detail: str = "Authentication service unavailable") -> None:
        super().__init__(503, detail)


def _parse_ban_expires(raw: Any) -> datetime | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, (int, float)):
        try:
            return datetime.fromtimestamp(float(raw), tz=UTC)
        except OverflowError, OSError, ValueError:
            return None
    if isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            return None
        normalized = f"{cleaned[:-1]}+00:00" if cleaned.endswith("Z") else cleaned
        try:
            parsed = datetime.fromisoformat(normalized)
        except ValueError:
            return None
        return parsed if parsed.tzinfo is not None else None
    return None


def _check_not_banned(claims: dict[str, Any], *, now: datetime) -> None:
    if claims.get("banned") is not True:
        return
    expires = _parse_ban_expires(claims.get("banExpires"))
    if expires is None or expires >= now:
        raise AuthError(403, "Account is disabled")


def _optional_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _extract_jwk_map(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("JWKS response must be a JSON object")
    jwk_set = jwt.PyJWKSet.from_dict(payload)
    keys = {jwk.key_id: jwk.key for jwk in jwk_set.keys if jwk.key_id}
    if not keys:
        raise ValueError("JWKS response contained no usable signing keys")
    return keys


def _parse_unverified_kid(token: str) -> str:
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError as error:
        raise AuthError(401, _INVALID_TOKEN_DETAIL) from error
    if header.get("alg") != "EdDSA":
        raise AuthError(401, _INVALID_TOKEN_DETAIL)
    kid = header.get("kid")
    if not isinstance(kid, str) or not KID_PATTERN.fullmatch(kid):
        raise AuthError(401, _INVALID_TOKEN_DETAIL)
    return kid


class NeonAuthVerifier:
    """Async EdDSA JWT verifier backed by a single-flight JWKS cache."""

    def __init__(
        self,
        *,
        jwks_url: str,
        issuer_origin: str,
        admin_user_ids: frozenset[str] = frozenset(),
        http_client: httpx.AsyncClient | None = None,
        jwks_ttl_seconds: float = DEFAULT_JWKS_TTL_SECONDS,
        unknown_kid_cooldown_seconds: float = UNKNOWN_KID_REFRESH_COOLDOWN_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._jwks_url = jwks_url
        self._issuer_origin = issuer_origin
        self._admin_user_ids = admin_user_ids
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(timeout=5.0, follow_redirects=False)
        self._jwks_ttl_seconds = jwks_ttl_seconds
        self._unknown_kid_cooldown_seconds = unknown_kid_cooldown_seconds
        self._clock = clock
        self._wall_clock = wall_clock or (lambda: datetime.now(UTC))
        self._lock = asyncio.Lock()
        self._keys: dict[str, Any] = {}
        self._fetched_at: float | None = None
        self._last_forced_refresh_at: float | None = None
        self._last_failed_refresh_at: float | None = None

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def _is_fresh(self, now: float) -> bool:
        return self._fetched_at is not None and (now - self._fetched_at) < self._jwks_ttl_seconds

    def _can_force_refresh(self, now: float) -> bool:
        return (
            self._last_forced_refresh_at is None
            or (now - self._last_forced_refresh_at) >= self._unknown_kid_cooldown_seconds
        )

    def _should_refresh(self, now: float) -> bool:
        if self._is_fresh(now):
            return False
        return (
            self._last_failed_refresh_at is None
            or (now - self._last_failed_refresh_at) >= self._unknown_kid_cooldown_seconds
        )

    async def _fetch_keys(self) -> dict[str, Any]:
        response = await self._client.get(self._jwks_url)
        response.raise_for_status()
        return _extract_jwk_map(response.json())

    async def _refresh_locked(self, *, now: float, forced: bool) -> None:
        if forced:
            self._last_forced_refresh_at = now
        try:
            keys = await self._fetch_keys()
        except (httpx.HTTPError, ValueError, jwt.PyJWTError) as error:
            self._last_failed_refresh_at = self._clock()
            if self._keys:
                logger.warning("JWKS refresh failed; serving stale cached keys: %s", error)
                return
            raise AuthServiceUnavailableError() from error
        self._keys = keys
        self._fetched_at = self._clock()
        self._last_failed_refresh_at = None

    async def _get_signing_key(self, kid: str) -> Any | None:
        now = self._clock()
        if self._is_fresh(now) and kid in self._keys:
            return self._keys[kid]
        async with self._lock:
            now = self._clock()
            refreshed = False
            if self._should_refresh(now):
                await self._refresh_locked(now=now, forced=False)
                refreshed = True
            if not self._keys:
                # A recent fetch failed. Queued requests fail now instead of each timing out.
                raise AuthServiceUnavailableError()
            key = self._keys.get(kid)
            if key is not None:
                return key
            if not refreshed and self._can_force_refresh(now):
                await self._refresh_locked(now=now, forced=True)
            return self._keys.get(kid)

    async def verify(self, token: str) -> Principal:
        kid = _parse_unverified_kid(token)
        key = await self._get_signing_key(kid)
        if key is None:
            raise AuthError(401, _INVALID_TOKEN_DETAIL)
        try:
            claims = jwt.decode(
                token,
                key,
                algorithms=["EdDSA"],
                issuer=self._issuer_origin,
                audience=self._issuer_origin,
                leeway=DEFAULT_JWT_LEEWAY_SECONDS,
                options={
                    "require": ["exp", "sub", "iss", "aud"],
                    "verify_signature": True,
                    "verify_exp": True,
                    "verify_nbf": True,
                    "verify_iss": True,
                    "verify_aud": True,
                },
            )
        except jwt.PyJWTError as error:
            raise AuthError(401, _INVALID_TOKEN_DETAIL) from error
        raw_sub = claims.get("sub")
        if not isinstance(raw_sub, str):
            raise AuthError(401, _INVALID_TOKEN_DETAIL)
        try:
            user_id = format_jwt_sub(raw_sub)
        except ValueError as error:
            raise AuthError(401, _INVALID_TOKEN_DETAIL) from error
        _check_not_banned(claims, now=self._wall_clock())
        return Principal(
            user_id=user_id,
            is_admin=user_id in self._admin_user_ids,
            auth_kind="neon_jwt",
            email=_optional_str(claims.get("email")),
            name=_optional_str(claims.get("name")),
        )
