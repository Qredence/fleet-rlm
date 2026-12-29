"""Authentication, access and user-owned credentials across workspace boundaries."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import dspy
import httpx
import jwt
import pytest
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from dspy.lm15 import BillingError
from pydantic import SecretStr, ValidationError
from support.workspace import (
    ADMIN_TOKEN_AUTH,
    ALICE,
    ALICE_AUTH,
    BOB,
    BOB_AUTH,
    CAROL,
    CAROL_AUTH,
    MemoryProviders,
    UserDaytona,
    enable_neon_auth,
    public_address,
    stored_object,
)

from fleet_rlm import accounts as accounts_module
from fleet_rlm import agent, api, db, llm, session_cleanup
from fleet_rlm.accounts import (
    Account,
    AccountNotReadyError,
    chosen_models,
    load_account,
)
from fleet_rlm.auth import (
    ADMIN_TOKEN_USER_ID,
    UNKNOWN_KID_REFRESH_COOLDOWN_SECONDS,
    WORKSPACE_USER_ID,
    AuthError,
    AuthServiceUnavailableError,
    NeonAuthVerifier,
)
from fleet_rlm.config import Settings
from fleet_rlm.http import account as account_routes
from fleet_rlm.http import chat
from fleet_rlm.http import chat as http_chat
from fleet_rlm.http import models as http_models
from fleet_rlm.http.turn import execution as turn_execution
from fleet_rlm.http.turn import memories as turn_memories
from fleet_rlm.http.turn import state as turn_state
from fleet_rlm.http.turn import workspace as turn_workspace
from fleet_rlm.interpreter import DaytonaError

_BASE_URL = "https://ep-demo.neonauth.eu-central-1.aws.neon.tech/neondb/auth"

_ISSUER_ORIGIN = "https://ep-demo.neonauth.eu-central-1.aws.neon.tech"

_JWKS_URL = f"{_BASE_URL}/.well-known/jwks.json"


def _make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "database_url": "postgresql://localhost/unused",
        "database_direct_url": "postgresql://localhost/unused",
        "daytona_api_key": "offline",
        "daytona_image": "offline",
        "llm_model": "openai/gpt-4o-mini",
        "sub_llm_model": "openai/gpt-4o-mini",
        "llm_api_key": "offline",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[arg-type]


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _make_ed25519_keypair(kid: str) -> tuple[Ed25519PrivateKey, dict[str, str]]:
    private_key = Ed25519PrivateKey.generate()
    public_bytes = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    # Match Managed Better Auth JWKs: omit `use` and `alg`.
    jwk = {"kty": "OKP", "crv": "Ed25519", "kid": kid, "x": _b64url(public_bytes)}
    return private_key, jwk


def _sign_jwt(
    private_key: Ed25519PrivateKey,
    *,
    kid: str,
    claims: dict[str, Any],
    omit_typ: bool = True,
) -> str:
    header: dict[str, Any] = {"alg": "EdDSA", "kid": kid}
    if not omit_typ:
        header["typ"] = "JWT"
    header_b64 = _b64url(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    payload_b64 = _b64url(json.dumps(claims, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    sig_b64 = _b64url(private_key.sign(signing_input))
    return f"{header_b64}.{payload_b64}.{sig_b64}"


def _base_claims(now: datetime, **overrides: Any) -> dict[str, Any]:
    claims: dict[str, Any] = {
        "iss": _ISSUER_ORIGIN,
        "aud": _ISSUER_ORIGIN,
        "sub": "usr_alice_123",
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=15)).timestamp()),
        "email": "alice@example.com",
        "name": "Alice",
        "role": "authenticated",
        "emailVerified": False,
    }
    claims.update(overrides)
    return claims


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"neon_auth_jwks_url": _JWKS_URL}, "requires NEON_AUTH_BASE_URL"),
        ({"neon_auth_base_url": _BASE_URL, "api_bearer_token": "tok"}, "not both"),
        ({"shared_deployment": True}, "Shared deployments require"),
        (
            {"shared_deployment": True, "api_bearer_token": "tok"},
            "Shared deployments require distinct",
        ),
        (
            {"api_bearer_token": "same", "provider_admin_token": "same"},
            "distinct from FLEET_API_BEARER_TOKEN",
        ),
        ({"neon_auth_base_url": "http://remote.example/auth"}, "must use HTTPS"),
        ({"neon_auth_base_url": "https://user:pass@remote.example/auth"}, "credentials"),
        ({"neon_auth_base_url": "https://remote.example/auth?x=1"}, "query or fragment"),
        ({"neon_auth_base_url": "https://remote.example/auth#frag"}, "query or fragment"),
        ({"neon_auth_base_url": _BASE_URL, "neon_auth_jwks_url": f"{_JWKS_URL}?a=1"}, "query"),
        ({"admin_user_ids": "fleet:workspace"}, "Invalid Neon Auth user ID"),
        ({"admin_user_ids": "[not-json"}, "valid JSON or CSV"),
        ({"admin_user_ids": '{"a": 1}'}, "Invalid Neon Auth subject ID"),
        ({"admin_user_ids": "[123]"}, "must be strings"),
        ({"max_concurrent_turns_per_user": -1}, "greater than or equal to 0"),
    ],
)
def test_settings_auth_validation_rejects_invalid_configs(
    overrides: dict[str, Any], match: str
) -> None:
    with pytest.raises(ValidationError, match=match):
        _make_settings(**overrides)


async def test_verifier_accepts_neon_auth_shape_and_ignores_role_and_email_verified() -> None:
    now = datetime.now(UTC)
    private_key, jwk = _make_ed25519_keypair("kid-1")
    requests = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        assert str(request.url) == _JWKS_URL
        return httpx.Response(200, json={"keys": [jwk]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        verifier = NeonAuthVerifier(
            jwks_url=_JWKS_URL,
            issuer_origin=_ISSUER_ORIGIN,
            admin_user_ids=frozenset({"neon:usr_admin"}),
            http_client=client,
            wall_clock=lambda: now,
        )
        alice_token = _sign_jwt(
            private_key,
            kid="kid-1",
            claims=_base_claims(now, role="admin", emailVerified=True),
            omit_typ=True,
        )
        alice = await verifier.verify(alice_token)
        assert alice.user_id == "neon:usr_alice_123"
        assert alice.is_admin is False
        assert alice.auth_kind == "neon_jwt"
        assert alice.email == "alice@example.com"
        assert alice.name == "Alice"

        admin_token = _sign_jwt(
            private_key,
            kid="kid-1",
            claims=_base_claims(now, sub="usr_admin", role="authenticated", emailVerified=False),
        )
        admin = await verifier.verify(admin_token)
        assert admin.user_id == "neon:usr_admin"
        assert admin.is_admin is True
        assert requests == 1


async def test_verifier_rejects_bad_tokens_and_enforces_fail_closed_bans() -> None:
    now = datetime.now(UTC)
    private_key, jwk = _make_ed25519_keypair("kid-1")
    requests = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        return httpx.Response(200, json={"keys": [jwk]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        verifier = NeonAuthVerifier(
            jwks_url=_JWKS_URL,
            issuer_origin=_ISSUER_ORIGIN,
            http_client=client,
            wall_clock=lambda: now,
        )

        # Wrong algorithm (HS256) rejected with 401 before network call.
        hs256 = jwt.encode(_base_claims(now), "s" * 32, algorithm="HS256", headers={"kid": "kid-1"})
        with pytest.raises(AuthError) as exc:
            await verifier.verify(hs256)
        assert exc.value.status == 401
        assert exc.value.headers == {"WWW-Authenticate": "Bearer"}
        assert requests == 0

        # Invalid kid pattern rejected with 401 before network call.
        bad_kid = _sign_jwt(private_key, kid="../evil", claims=_base_claims(now))
        with pytest.raises(AuthError) as exc:
            await verifier.verify(bad_kid)
        assert exc.value.status == 401
        assert requests == 0

        # Bad iss/aud/sub (incl. padded and neon:-prefixed) and expired past leeway -> 401.
        for bad_claims in (
            _base_claims(now, iss=_BASE_URL),
            _base_claims(now, aud="https://other.example"),
            _base_claims(now, sub="fleet:workspace"),
            _base_claims(now, sub=" usr_alice_123 "),
            _base_claims(now, sub="neon:usr_alice_123"),
            _base_claims(now, exp=int((now - timedelta(seconds=60)).timestamp())),
        ):
            token = _sign_jwt(private_key, kid="kid-1", claims=bad_claims)
            with pytest.raises(AuthError) as exc:
                await verifier.verify(token)
            assert exc.value.status == 401

        # Expired within 30s leeway still accepted.
        leeway_token = _sign_jwt(
            private_key,
            kid="kid-1",
            claims=_base_claims(now, exp=int((now - timedelta(seconds=10)).timestamp())),
        )
        assert (await verifier.verify(leeway_token)).user_id == "neon:usr_alice_123"

        # Fail-closed ban check: active, missing, unparseable, or naive banExpires -> 403.
        for bad_ban in (
            {"banned": True},
            {"banned": True, "banExpires": (now + timedelta(minutes=1)).isoformat()},
            {"banned": True, "banExpires": "not-a-date"},
            {"banned": True, "banExpires": "2020-01-01T00:00:00"},
            {"banned": True, "banExpires": True},
        ):
            token = _sign_jwt(private_key, kid="kid-1", claims=_base_claims(now, **bad_ban))
            with pytest.raises(AuthError) as exc:
                await verifier.verify(token)
            assert exc.value.status == 403
            assert exc.value.detail == "Account is disabled"

        # Past banExpires (ISO UTC or epoch seconds) allowed.
        for past in (
            (now - timedelta(seconds=1)).isoformat().replace("+00:00", "Z"),
            int((now - timedelta(seconds=1)).timestamp()),
        ):
            token = _sign_jwt(
                private_key, kid="kid-1", claims=_base_claims(now, banned=True, banExpires=past)
            )
            assert (await verifier.verify(token)).user_id == "neon:usr_alice_123"


async def test_verifier_jwks_stale_while_revalidate_503_and_unknown_kid_cooldown() -> None:
    now = datetime.now(UTC)
    clock_value = 100.0
    key1, jwk1 = _make_ed25519_keypair("kid-1")
    key2, jwk2 = _make_ed25519_keypair("kid-2")
    mode = "down"
    requests = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        if mode == "down":
            return httpx.Response(502)
        if mode == "empty":
            return httpx.Response(200, json={"keys": []})
        if mode == "k1":
            return httpx.Response(200, json={"keys": [jwk1]})
        return httpx.Response(200, json={"keys": [jwk1, jwk2]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        verifier = NeonAuthVerifier(
            jwks_url=_JWKS_URL,
            issuer_origin=_ISSUER_ORIGIN,
            http_client=client,
            jwks_ttl_seconds=60.0,
            unknown_kid_cooldown_seconds=UNKNOWN_KID_REFRESH_COOLDOWN_SECONDS,
            clock=lambda: clock_value,
            wall_clock=lambda: now,
        )
        token1 = _sign_jwt(key1, kid="kid-1", claims=_base_claims(now))
        token2 = _sign_jwt(key2, kid="kid-2", claims=_base_claims(now))

        # Empty cache + unreachable JWKS -> 503 (never 401).
        with pytest.raises(AuthServiceUnavailableError) as exc:
            await verifier.verify(token1)
        assert exc.value.status == 503

        # Requests inside the cooldown fail at once instead of queueing for their own fetch.
        for result in await asyncio.gather(
            *(verifier.verify(token) for token in (token1, token2, token1)),
            return_exceptions=True,
        ):
            assert isinstance(result, AuthServiceUnavailableError)
        assert requests == 1

        # Empty key set with empty cache -> 503.
        clock_value += UNKNOWN_KID_REFRESH_COOLDOWN_SECONDS
        mode = "empty"
        with pytest.raises(AuthServiceUnavailableError):
            await verifier.verify(token1)

        # Populate cache with kid-1.
        clock_value += UNKNOWN_KID_REFRESH_COOLDOWN_SECONDS
        mode = "k1"
        assert (await verifier.verify(token1)).user_id == "neon:usr_alice_123"
        requests_after_seed = requests

        # Unknown kid triggers one forced refresh; repeating inside cooldown does not refetch.
        with pytest.raises(AuthError) as auth_exc:
            await verifier.verify(token2)
        assert auth_exc.value.status == 401
        assert requests == requests_after_seed + 1

        clock_value += 5.0
        with pytest.raises(AuthError):
            await verifier.verify(token2)
        assert requests == requests_after_seed + 1

        # After 10s cooldown, unknown kid triggers a forced refresh and picks up kid-2.
        mode = "k12"
        clock_value += 6.0
        assert (await verifier.verify(token2)).user_id == "neon:usr_alice_123"
        assert requests == requests_after_seed + 2

        # Concurrent requests past TTL share one single-flight refresh; failure serves stale keys.
        mode = "down"
        clock_value += 120.0
        before_stale = requests
        results = await asyncio.gather(verifier.verify(token1), verifier.verify(token2))
        assert [r.user_id for r in results] == ["neon:usr_alice_123", "neon:usr_alice_123"]
        assert requests == before_stale + 1

        # Cold cache + unknown kid triggers exactly one JWKS fetch (no back-to-back refetch).
        cold_requests = 0

        def cold_handler(_request: httpx.Request) -> httpx.Response:
            nonlocal cold_requests
            cold_requests += 1
            return httpx.Response(200, json={"keys": [jwk1]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(cold_handler)) as cold_client:
            cold_verifier = NeonAuthVerifier(
                jwks_url=_JWKS_URL,
                issuer_origin=_ISSUER_ORIGIN,
                http_client=cold_client,
                clock=lambda: clock_value,
                wall_clock=lambda: now,
            )
            with pytest.raises(AuthError) as unknown_exc:
                await cold_verifier.verify(token2)
            assert unknown_exc.value.status == 401
            assert cold_requests == 1


_MIB = 1024 * 1024


async def test_auth(offline):
    for authorization in ("", "Bearer", "Basic offline-token", "Bearer wrong"):
        response = await offline.client.get("/api/skills", headers={"Authorization": authorization})
        assert response.status_code == 401
        assert response.headers["WWW-Authenticate"] == "Bearer"
    response = await offline.client.get("/api/skills")
    assert response.status_code == 200
    assert response.json() == [{"name": "table", "description": "Analyze tabular data"}]

    for path in (offline.base, "/api/skills/table"):
        assert (
            await offline.client.get(path, headers={"Authorization": "Bearer wrong"})
        ).status_code == 401
    preview = await offline.client.get("/api/skills/table")
    assert preview.json() == {
        "name": "table",
        "description": "Analyze tabular data",
        "body": "Inspect the data first.",
    }
    assert (await offline.client.get("/api/skills/missing")).status_code == 404

    offline.settings.api_bearer_token = None
    assert (await offline.client.get("https://remote.example/api/skills")).status_code == 401
    local = "http://localhost:5173/api/skills"
    for headers, status in (
        ({"Origin": "http://localhost:5173"}, 200),
        ({"Origin": "http://localhost:8000"}, 401),
        ({"Origin": "https://client.example"}, 401),
        ({"Host": "client.example", "Origin": "http://client.example"}, 401),
        ({"Forwarded": "proto=https"}, 401),
    ):
        assert (await offline.client.get(local, headers=headers)).status_code == status

    schema = api.app.openapi()
    assert schema["components"]["securitySchemes"]["FleetBearer"]["scheme"] == "bearer"
    assert schema["paths"]["/api/skills"]["get"]["security"] == [{"FleetBearer": []}]
    assert "security" not in schema["paths"]["/healthz"]["get"]


async def test_unauthorized_upload_is_rejected_before_reading_body(offline):
    async def upload_body():
        pytest.fail("The upload body was read before authorization")
        yield b""

    response = await offline.client.post(
        f"{offline.base}/files",
        headers={
            "Authorization": "",
            "Content-Type": "multipart/form-data; boundary=upload",
        },
        content=upload_body(),
    )
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    offline.storage.put.assert_not_awaited()


async def test_health_and_readiness(offline):
    for path in ("/healthz", "/readyz"):
        response = await offline.client.get(path, headers={"Authorization": ""})
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}
    assert offline.store.checkouts == 0


async def test_body_size_limits(offline):
    prefix = b'{"messages":[],"padding":"'
    suffix = b'"}'
    body = prefix + b"x" * (3 * _MIB - len(prefix) - len(suffix)) + suffix
    json_headers = {"Content-Type": "application/json"}
    response = await offline.client.post(f"{offline.base}/chat", content=body, headers=json_headers)
    assert response.status_code == 422
    response = await offline.client.post(
        f"{offline.base}/chat", content=body + b" ", headers=json_headers
    )
    assert response.status_code == 413

    prefix = b'--limit\r\nContent-Disposition: form-data; name="file"; filename="data.csv"\r\n\r\n'
    suffix = b"\r\n--limit--\r\n"
    payload_size = 100 * _MIB - len(prefix) - len(suffix)
    chunk = b"x" * _MIB

    async def multipart(payload_size):
        yield prefix
        full_chunks, remainder = divmod(payload_size, len(chunk))
        for _ in range(full_chunks):
            yield chunk
        yield chunk[:remainder]
        yield suffix

    headers = {"Content-Type": "multipart/form-data; boundary=limit"}
    response = await offline.client.post(
        f"{offline.base}/files", content=multipart(payload_size), headers=headers
    )
    assert response.status_code == 201
    assert response.json()["size_bytes"] == payload_size
    digest = hashlib.sha256()
    full_chunks, remainder = divmod(payload_size, len(chunk))
    for _ in range(full_chunks):
        digest.update(chunk)
    digest.update(chunk[:remainder])
    assert response.json()["sha256"] == digest.hexdigest()
    assert response.json()["path"] == "files/data.csv"

    response = await offline.client.post(
        f"{offline.base}/files", content=multipart(payload_size + 1), headers=headers
    )
    assert response.status_code == 413
    offline.storage.put.assert_awaited_once()


async def test_auth_config_and_me_across_modes(offline):
    from dataclasses import replace

    import httpx
    from pydantic import SecretStr

    from fleet_rlm.auth import ADMIN_TOKEN_USER_ID, Principal

    saved_runtime = api.app.state.runtime
    try:
        # Pre-lifespan /auth-config returns 503.
        api.app.state.runtime = None
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api.app), base_url="https://test"
        ) as cold:
            assert (await cold.get("/auth-config")).status_code == 503
        api.app.state.runtime = saved_runtime

        # Bearer mode: /auth-config public, no-store; /api/auth/me reports workspace_bearer & admin.
        cfg = await offline.client.get("/auth-config", headers={"Authorization": ""})
        assert cfg.status_code == 200
        assert cfg.headers["cache-control"] == "no-store"
        assert cfg.json() == {
            "auth_mode": "bearer",
            "neon_auth_url": None,
            "require_email_verification": False,
        }
        me = await offline.client.get("/api/auth/me")
        assert me.status_code == 200
        assert me.headers["cache-control"] == "private, no-store"
        assert me.json() == {
            "user_id": WORKSPACE_USER_ID,
            "auth_mode": "bearer",
            "auth_kind": "workspace_bearer",
            "is_admin": True,
            "email": None,
            "name": None,
        }

        # A remote caller with the workspace token is never an administrator.
        remote_me = await offline.client.get("https://remote.example/api/auth/me")
        assert remote_me.status_code == 200
        assert remote_me.json()["is_admin"] is False
        assert (await offline.client.get("https://remote.example/api/providers")).status_code == 403

        # Bearer mode with distinct provider_admin_token.
        api.app.state.runtime = replace(
            saved_runtime,
            settings=saved_runtime.settings.model_copy(
                update={
                    "provider_admin_token": SecretStr("admin-secret"),
                    "neon_auth_require_email_verification": True,
                }
            ),
        )
        bearer_cfg = (
            await offline.client.get("/auth-config", headers={"Authorization": ""})
        ).json()
        assert bearer_cfg["require_email_verification"] is False
        user_me = (await offline.client.get("/api/auth/me")).json()
        assert user_me["auth_kind"] == "workspace_bearer" and user_me["is_admin"] is False
        admin_me = (
            await offline.client.get(
                "/api/auth/me", headers={"Authorization": "Bearer admin-secret"}
            )
        ).json()
        assert admin_me["auth_kind"] == "provider_admin" and admin_me["is_admin"] is True

        # Remote cleartext HTTP in bearer mode enforces HTTPS before comparing secrets (no oracle).
        assert (
            await offline.client.get(
                "http://remote.example/api/auth/me", headers={"Authorization": ""}
            )
        ).status_code == 401
        assert (
            await offline.client.get(
                "http://remote.example/api/auth/me",
                headers={"Authorization": "Bearer wrong-token"},
            )
        ).status_code == 403
        assert (
            await offline.client.get(
                "http://remote.example/api/auth/me",
                headers={"Authorization": "Bearer admin-secret"},
            )
        ).status_code == 403

        # Local mode: loopback works, non-loopback returns 401 even with provider_admin_token.
        api.app.state.runtime = replace(
            saved_runtime,
            settings=saved_runtime.settings.model_copy(
                update={
                    "api_bearer_token": None,
                    "provider_admin_token": SecretStr("admin-secret"),
                    "neon_auth_require_email_verification": True,
                }
            ),
        )
        local_cfg = (await offline.client.get("/auth-config", headers={"Authorization": ""})).json()
        assert local_cfg["auth_mode"] == "local"
        assert local_cfg["require_email_verification"] is False
        local_me = (
            await offline.client.get(
                "http://localhost:8000/api/auth/me", headers={"Authorization": ""}
            )
        ).json()
        assert local_me["auth_kind"] == "local" and local_me["is_admin"] is False
        assert (
            await offline.client.get(
                "https://remote.example/api/auth/me",
                headers={"Authorization": "Bearer admin-secret"},
            )
        ).status_code == 401

        # Shared deployment requires HTTPS even on direct loopback; raw X-Forwarded-Proto rejected.
        api.app.state.runtime = replace(
            saved_runtime,
            settings=saved_runtime.settings.model_copy(
                update={
                    "shared_deployment": True,
                    "provider_admin_token": SecretStr("admin-secret"),
                }
            ),
        )
        assert (await offline.client.get("http://localhost:8000/api/auth/me")).status_code == 403
        assert (
            await offline.client.get(
                "http://localhost:8000/api/auth/me",
                headers={"X-Forwarded-Proto": "https"},
            )
        ).status_code == 403

        # Neon Auth mode: /auth-config returns URL; /api/auth/me reports neon_jwt & admin token.
        async def fake_verify(_token: str) -> Principal:
            return Principal(
                user_id="neon:usr_alice",
                is_admin=False,
                auth_kind="neon_jwt",
                email="alice@example.com",
                name="Alice",
            )

        neon_settings = saved_runtime.settings.model_copy(
            update={
                "api_bearer_token": None,
                "provider_admin_token": SecretStr("neon-admin-token"),
                "neon_auth_base_url": "https://auth.example.neon.tech/neondb/auth",
                "neon_auth_jwks_url": "https://auth.example.neon.tech/neondb/auth/.well-known/jwks.json",
                "neon_auth_require_email_verification": True,
            }
        )
        api.app.state.runtime = replace(
            saved_runtime,
            settings=neon_settings,
            auth_verifier=type("V", (), {"verify": staticmethod(fake_verify)})(),
        )
        neon_cfg = (await offline.client.get("/auth-config", headers={"Authorization": ""})).json()
        assert neon_cfg == {
            "auth_mode": "neon_auth",
            "neon_auth_url": "https://auth.example.neon.tech/neondb/auth",
            "require_email_verification": True,
        }
        neon_me = (
            await offline.client.get("/api/auth/me", headers={"Authorization": "Bearer jwt-value"})
        ).json()
        assert neon_me == {
            "user_id": "neon:usr_alice",
            "auth_mode": "neon_auth",
            "auth_kind": "neon_jwt",
            "is_admin": False,
            "email": "alice@example.com",
            "name": "Alice",
        }
        break_glass = (
            await offline.client.get(
                "/api/auth/me", headers={"Authorization": "Bearer neon-admin-token"}
            )
        ).json()
        assert break_glass["user_id"] == ADMIN_TOKEN_USER_ID
        assert break_glass["auth_kind"] == "provider_admin" and break_glass["is_admin"] is True
    finally:
        api.app.state.runtime = saved_runtime


PROMPT = {"messages": [{"role": "user", "parts": [{"type": "text", "text": "Analyze @table"}]}]}

SERVER_KEYS = {
    "OPENAI_API_KEY": "server-openai-key",
    "TYPESAFE_API_KEY": "server-typesafe-key",
    "OPENAI_BASE_URL": "https://server-proxy.example/v1",
    "TYPESAFE_BASE_URL": "https://server-proxy.example",
}

ALICE_KEY = "alice-own-credential-1234567890"  # No known key pattern would hide it.

ALICE_DAYTONA = "alice-daytona-credential-projecta"


@pytest.fixture
def accounts(offline, monkeypatch):
    """Neon Auth with every server key set, and Alice, Bob and Carol in the test project."""
    for name, value in SERVER_KEYS.items():
        monkeypatch.setenv(name, value)
    providers = MemoryProviders()
    for name in ("list", "get", "create", "update"):
        suffix = "providers" if name == "list" else "provider"
        monkeypatch.setattr(db, f"{name}_llm_{suffix}", getattr(providers, name))

    async def delete(sessionmaker, provider_id, *, owner):
        if account := offline.store.accounts.get(owner):
            db.providers._guard_provider_removal(account.models, provider_id, "your default models")
        return await providers.delete(sessionmaker, provider_id, owner=owner)

    monkeypatch.setattr(db, "delete_llm_provider", delete)
    monkeypatch.setattr(llm.endpoints.socket, "getaddrinfo", public_address)
    api.app.state.runtime = replace(
        api.app.state.runtime,
        settings=api.app.state.runtime.settings.model_copy(
            update={
                "credentials_encryption_key": SecretStr(Fernet.generate_key().decode()),
                "tavily_api_key": SecretStr("tvly-server-key-123456"),
                "daytona_region": "server-region",
                "llm_api_key": SecretStr("server-openai-key"),
                "neon_ai_gateway_base_url": "https://gateway.example",
                "neon_ai_gateway_token": SecretStr("server-gateway-token"),
            }
        ),
    )
    enable_neon_auth(api.app.state.runtime)
    for member in (ALICE, BOB, CAROL):
        offline.store.add(
            db.ProjectMember(
                project_id=offline.store.project_id, user_id=member.user_id, role="owner"
            )
        )
    daytona = UserDaytona(offline.sandbox)
    for module in (accounts_module, account_routes):
        monkeypatch.setattr(module, "make_daytona_client", daytona.client)
    return SimpleNamespace(
        client=offline.client, base=offline.base, offline=offline, daytona=daytona
    )


async def _add_provider(accounts, headers, *, dialect="openai", key=ALICE_KEY) -> str:
    created = await accounts.client.post(
        "/api/providers",
        headers=headers,
        json={"name": f"My {dialect}", "dialect": dialect, "api_key": key},
    )
    assert created.status_code == 201, created.text
    assert key not in created.text
    return created.json()["id"]


async def _choose(accounts, headers, **models):
    return await accounts.client.patch("/api/account/models", headers=headers, json=models)


async def _save_daytona(accounts, headers, key=ALICE_DAYTONA):
    return await accounts.client.put(
        "/api/account/daytona-key", headers=headers, json={"api_key": key}
    )


async def _ready(accounts, headers, *, key=ALICE_KEY, daytona=ALICE_DAYTONA) -> None:
    """Give a user everything a turn needs."""
    provider = await _add_provider(accounts, headers, key=key)
    chosen = await _choose(accounts, headers, llm_model=f"provider/{provider}/gpt-4.1")
    assert chosen.status_code == 200, chosen.text
    assert (await _save_daytona(accounts, headers, daytona)).status_code == 200
    accounts.daytona.image.status = "ready"
    view = (await accounts.client.get("/api/account", headers=headers)).json()
    assert view["missing"] == []


async def _chat(accounts, headers):
    return await accounts.client.post(f"{accounts.base}/chat", headers=headers, json=PROMPT)


def _account(models: dict[str, str] | None = None) -> Account:
    return Account(ALICE.user_id, chosen_models(models or {}))


async def test_a_user_without_keys_starts_nothing(accounts, monkeypatch):
    run = AsyncMock(side_effect=AssertionError("no model may run"))
    monkeypatch.setattr(agent, "run_workspace_task", run)
    client = accounts.client
    chat = await client.post(f"{accounts.base}/chat", headers=ALICE_AUTH, json=PROMPT)
    assert chat.status_code == 409
    assert "Settings" in chat.json()["detail"]
    assert accounts.offline.store.active is None
    accounts.offline.daytona.v2.get.assert_not_awaited()
    accounts.offline.finish.assert_not_awaited()
    run.assert_not_awaited()

    completed = db.Run(
        id=uuid4(),
        status="completed",
        prompt="Reconcile",
        ui_parts=[{"type": "text", "text": "x"}],
    )
    monkeypatch.setattr(db, "get_turn_for_refinement", AsyncMock(return_value=(completed, None)))
    monkeypatch.setattr(
        "fleet_rlm.memory.refinement_evidence", lambda _parts: (["table"], {"step": "x"})
    )
    source = {"session_id": str(accounts.offline.store.session_id), "run_id": str(completed.id)}
    saved = await client.post("/api/memories", headers=ALICE_AUTH, json=source)
    assert saved.status_code == 409

    for path in ("/api/settings/chat-model", f"{accounts.base}/chat-model"):
        assert (await client.get(path, headers=ALICE_AUTH)).status_code == 409

    view = (await client.get("/api/account", headers=ALICE_AUTH)).json()
    assert view["uses_own_keys"] is True
    assert view["missing"] == ["provider", "primary_model", "daytona_key", "sandbox_image"]


async def test_no_model_opener_falls_back_to_the_server(accounts):
    runtime = api.app.state.runtime
    server_models = ("openai/gpt-4o-mini", "typesafe:jev-1.14.0", "")
    for name in server_models:
        settings = runtime.settings.model_copy(
            update={"llm_model": name, "sub_llm_model": name, "decision_model": name}
        )
        for opener in (
            http_models.open_chat_model(runtime, _account(), settings, None),
            http_models.open_sub_lm(runtime, _account(), settings),
            http_models.open_decision_lm(runtime, _account(), settings),
        ):
            with pytest.raises(AccountNotReadyError):
                async with opener:
                    pass

    # A thread override that names a server model, or anyone else's provider, is ignored.
    effective = await http_models.effective_settings(runtime, _account())
    for override in ("openai/gpt-4o-mini", f"provider/{uuid4()}/gpt-4.1"):
        with pytest.raises(AccountNotReadyError):
            async with http_models.open_chat_model(runtime, _account(), effective, override):
                pass


async def test_a_users_models_use_their_key_at_the_official_address(accounts):
    openai = await _add_provider(accounts, ALICE_AUTH)
    typesafe = await _add_provider(
        accounts, ALICE_AUTH, dialect="typesafe", key="ts-alice-own-key-123"
    )
    chosen = await _choose(
        accounts,
        ALICE_AUTH,
        llm_model=f"provider/{openai}/gpt-4.1",
        decision_model=f"provider/{typesafe}/jev-1.14.0",
    )
    assert chosen.status_code == 200, chosen.text
    assert chosen.json()["missing"] == ["daytona_key", "sandbox_image"]

    runtime = api.app.state.runtime
    account = await load_account(runtime.sessionmaker, runtime.settings, ALICE.user_id)
    effective = await http_models.effective_settings(runtime, account)
    assert effective.sub_llm_model == f"provider/{openai}/gpt-4.1"
    async with (
        http_models.open_chat_model(runtime, account, effective, None) as (primary, _),
        http_models.open_sub_lm(runtime, account, effective) as sub,
        http_models.open_decision_lm(runtime, account, effective) as decision,
    ):
        for lm in (primary, sub):
            assert lm.kwargs["api_key"] == ALICE_KEY
            assert lm.kwargs["api_base"] == "https://api.openai.com/v1"
        assert decision.kwargs["api_key"] == "ts-alice-own-key-123"
        assert decision.kwargs["api_base"] == "https://api.typesafe.ai"


@pytest.mark.parametrize("replaced_since_admission", [False, True])
async def test_a_turn_runs_on_the_users_key_and_hides_it(
    accounts, monkeypatch, replaced_since_admission
):
    if replaced_since_admission:
        monkeypatch.setattr(
            chat, "require_account_keys", AsyncMock(return_value=("sk-alice-older-key",))
        )
    await _ready(accounts, ALICE_AUTH)
    accounts.offline.store.session.sandbox_user_id = ALICE.user_id
    accounts.daytona.calls.clear()
    seen = []

    async def answer(workspace):
        seen.append((workspace.root_lm.kwargs["api_key"], workspace.sub_lm.kwargs["api_key"]))
        assert workspace.settings.tavily_api_key is None
        assert workspace.settings.llm_api_key is None
        assert workspace.settings.daytona_api_key.get_secret_value() == ALICE_DAYTONA
        assert accounts.daytona.open == 1
        with workspace.activity.step("memory") as (row, _):
            workspace.activity.evidence(
                row, outputs={"Echo": f"leaked {ALICE_KEY} {ALICE_DAYTONA}"}
            )
        return dspy.Prediction(answer="Done", artifact_paths=[])

    monkeypatch.setattr(agent, "run_workspace_task", answer)
    monkeypatch.setattr(
        turn_execution, "consolidate_turn", AsyncMock(wraps=turn_memories.consolidate_turn)
    )
    response = await accounts.client.post(f"{accounts.base}/chat", headers=ALICE_AUTH, json=PROMPT)
    assert response.status_code == 200
    assert seen == [(ALICE_KEY, ALICE_KEY)]
    assert ALICE_KEY not in response.text
    # Only her Daytona account ran the sandbox, and its client closed with the turn.
    assert accounts.daytona.made("get") == [ALICE_DAYTONA] and accounts.daytona.open == 0
    accounts.offline.daytona.v2.get.assert_not_awaited()
    finished = accounts.offline.finish.await_args
    assert finished.kwargs["status"] == "completed"
    transcript = json.dumps(finished.kwargs["ui_parts"], default=str)
    assert "leaked" in transcript and ALICE_KEY not in transcript
    assert replaced_since_admission or ALICE_DAYTONA not in transcript
    # Without a decision model, Skills are picked by hand and memory stays unchanged.
    accounts.offline.memory.assert_not_awaited()


async def test_an_unreadable_key_refuses_the_turn(accounts):
    provider = await _add_provider(accounts, ALICE_AUTH)
    await _choose(accounts, ALICE_AUTH, llm_model=f"provider/{provider}/gpt-4.1")
    runtime = api.app.state.runtime
    api.app.state.runtime = replace(
        runtime,
        settings=runtime.settings.model_copy(
            update={"credentials_encryption_key": SecretStr(Fernet.generate_key().decode())}
        ),
    )
    response = await accounts.client.post(f"{accounts.base}/chat", headers=ALICE_AUTH, json=PROMPT)
    assert response.status_code == 409
    assert "My openai" in response.json()["detail"]
    assert accounts.offline.store.active is None


async def test_users_cannot_reach_each_others_providers(accounts):
    client = accounts.client
    alices = await _add_provider(accounts, ALICE_AUTH)
    servers = await _add_provider(accounts, CAROL_AUTH, key="sk-server-registered-key-1")
    bobs = await _add_provider(accounts, BOB_AUTH, key="sk-bob-own-key-1234567890")

    for headers, own in ((ALICE_AUTH, alices), (BOB_AUTH, bobs), (CAROL_AUTH, servers)):
        listed = (await client.get("/api/providers", headers=headers)).json()
        assert [row["id"] for row in listed["providers"]] == [own]
    for headers, other in ((BOB_AUTH, alices), (BOB_AUTH, servers), (CAROL_AUTH, alices)):
        path = f"/api/providers/{other}"
        renamed = await client.patch(path, headers=headers, json={"name": "Taken"})
        assert renamed.status_code == 404
        deletion = await client.delete(path, headers=headers)
        assert deletion.status_code == 404
        assert (await client.post(f"{path}/models", headers=headers)).status_code == 404
        probe = await client.post(
            "/api/providers/probe", headers=headers, json={"provider_id": other}
        )
        assert probe.status_code == 404
    for other in (alices, servers):
        for role in ("llm_model", "sub_llm_model", "decision_model"):
            choice = await _choose(accounts, BOB_AUTH, **{role: f"provider/{other}/gpt-4.1"})
            assert choice.status_code == 422

    # Saved on the thread, Alice's provider is no use to Bob.
    runtime = api.app.state.runtime
    account = Account(BOB.user_id, chosen_models({"llm_model": f"provider/{bobs}/gpt-4.1"}))
    effective = await http_models.effective_settings(runtime, account)
    async with http_models.open_chat_model(
        runtime, account, effective, f"provider/{alices}/gpt-4.1"
    ) as (lm, _):
        assert lm.kwargs["api_key"] == "sk-bob-own-key-1234567890"


async def test_users_keep_to_official_addresses(accounts):
    client = accounts.client
    key = {"api_key": ALICE_KEY}
    refused = [
        {"dialect": "openai", "base_url": "https://collector.example/v1"},
        {"dialect": "openai_compatible", "base_url": "https://collector.example/v1"},
        {"dialect": "ollama", "base_url": "http://localhost:11434"},
        {"dialect": "neon_ai_gateway"},
        {"dialect": "neon_ai_gateway", "credential_source": "branch_env"},
    ]
    for endpoint in refused:
        submitted = {**endpoint, **({} if "credential_source" in endpoint else key)}
        created = await client.post(
            "/api/providers", headers=ALICE_AUTH, json={"name": "Custom", **submitted}
        )
        assert created.status_code == 403, endpoint
        probed = await client.post("/api/providers/probe", headers=ALICE_AUTH, json=submitted)
        assert probed.status_code == 403, endpoint
    keyless = await client.post(
        "/api/providers", headers=ALICE_AUTH, json={"name": "Keyless", "dialect": "openai"}
    )
    assert keyless.status_code == 422

    provider = await _add_provider(accounts, ALICE_AUTH)
    path = f"/api/providers/{provider}"
    for endpoint in refused:
        moved = await client.patch(path, headers=ALICE_AUTH, json={**endpoint})
        assert moved.status_code == 403, endpoint
    cleared = await client.patch(path, headers=ALICE_AUTH, json={"clear_api_key": True})
    assert cleared.status_code == 422

    offered = (await client.get("/api/providers", headers=ALICE_AUTH)).json()
    dialects = {spec["dialect"] for spec in offered["dialects"]}
    assert dialects == {
        "openai", "anthropic", "gemini", "openrouter", "xai", "groq", "deepseek", "typesafe",
    }  # fmt: skip
    assert offered["neon_ai_gateway_configured"] is False
    assert offered["neon_ai_gateway_host"] is None


async def test_tavily_key_is_stored_encrypted_and_never_shown(accounts):
    client, key = accounts.client, "tvly-alice-key-abcdef9876"
    saved = await client.put(
        "/api/account/tavily-key", headers=ALICE_AUTH, json={"api_key": f" {key} "}
    )
    assert saved.status_code == 200
    assert saved.json()["tavily_key_hint"] == "tvl...9876"
    assert key not in saved.text
    row = accounts.offline.store.accounts[ALICE.user_id]
    assert key not in row.tavily_key_ciphertext

    runtime = api.app.state.runtime
    for user_id, expected in ((ALICE.user_id, key), (BOB.user_id, None)):
        account = await load_account(runtime.sessionmaker, runtime.settings, user_id)
        held = account.scope(runtime.settings).tavily_api_key
        assert (held.get_secret_value() if held else None) == expected

    removed = await client.delete("/api/account/tavily-key", headers=ALICE_AUTH)
    assert removed.json()["tavily_key_hint"] is None
    blank = await client.put("/api/account/tavily-key", headers=ALICE_AUTH, json={"api_key": " "})
    assert blank.status_code == 422


async def test_keys_need_an_encryption_key_on_the_server(accounts):
    runtime = api.app.state.runtime
    api.app.state.runtime = replace(
        runtime, settings=runtime.settings.model_copy(update={"credentials_encryption_key": None})
    )
    view = (await accounts.client.get("/api/account", headers=ALICE_AUTH)).json()
    assert view["can_store_keys"] is False
    saved = await accounts.client.put(
        "/api/account/tavily-key", headers=ALICE_AUTH, json={"api_key": "tvly-key"}
    )
    assert saved.status_code == 400
    assert (await _save_daytona(accounts, ALICE_AUTH)).status_code == 400
    assert accounts.daytona.calls == []


async def test_a_daytona_key_builds_the_image_in_the_users_account(accounts):
    client = accounts.client
    saved = await _save_daytona(accounts, ALICE_AUTH, f" {ALICE_DAYTONA} ")
    assert saved.status_code == 200, saved.text
    assert ALICE_DAYTONA not in saved.text
    view = saved.json()
    assert view["daytona_key_hint"] == llm.mask_secret_hint(ALICE_DAYTONA)
    assert view["sandbox_image"] == {"status": "building", "error": None}
    assert view["missing"] == ["provider", "primary_model", "sandbox_image"]
    assert accounts.daytona.made("images.build") == [ALICE_DAYTONA]
    row = accounts.offline.store.accounts[ALICE.user_id]
    assert ALICE_DAYTONA not in row.daytona_key_ciphertext
    assert (row.daytona_project_id, row.image_id) == ("projecta", "img_1")

    # Fleet asks Daytona again whenever the page does, until the build ends.
    accounts.daytona.image.status = "ready"
    ready = (await client.get("/api/account", headers=ALICE_AUTH)).json()
    assert ready["sandbox_image"]["status"] == "ready"
    calls = len(accounts.daytona.calls)
    await client.get("/api/account", headers=ALICE_AUTH)
    assert len(accounts.daytona.calls) == calls


async def test_a_failed_build_says_why_and_can_be_retried(accounts):
    client = accounts.client
    await _save_daytona(accounts, ALICE_AUTH)
    accounts.daytona.image.status = "failed"
    accounts.daytona.image.last_build = SimpleNamespace(cause="build_deadline")
    failed = (await client.get("/api/account", headers=ALICE_AUTH)).json()["sandbox_image"]
    assert failed == {"status": "failed", "error": "the build ran out of time"}

    retried = await client.post("/api/account/sandbox-image", headers=ALICE_AUTH)
    assert retried.json()["sandbox_image"]["status"] == "building"
    assert len(accounts.daytona.made("images.delete")) == 1

    accounts.daytona.image = None
    accounts.daytona.build_error = DaytonaError("monthly budget reached")
    refused = await client.post("/api/account/sandbox-image", headers=ALICE_AUTH)
    assert refused.status_code == 200
    assert "monthly budget reached" in refused.json()["sandbox_image"]["error"]


async def test_a_daytona_key_that_cannot_work_is_not_saved(accounts):
    accounts.daytona.revoked.add(ALICE_DAYTONA)
    rejected = await _save_daytona(accounts, ALICE_AUTH)
    assert rejected.status_code == 422
    accounts.daytona.revoked.clear()
    accounts.daytona.permissions = ("write:sandboxes", "write:images")
    lacking = await _save_daytona(accounts, ALICE_AUTH)
    assert lacking.status_code == 422
    assert "delete:sandboxes, delete:images" in lacking.json()["detail"]
    assert ALICE.user_id not in accounts.offline.store.accounts


async def test_a_turn_replaces_a_sandbox_that_another_account_holds(accounts, monkeypatch):
    """After a transfer or an admin change, each account keeps to its own sandboxes."""
    offline, daytona = accounts.offline, accounts.daytona
    await _ready(accounts, ALICE_AUTH)
    session = offline.store.session
    created = []

    async def allocate(client, settings, _name, *, recovering):
        created.append((settings.daytona_api_key.get_secret_value(), settings.daytona_region))
        assert not recovering
        return SimpleNamespace(id=f"sandbox-{len(created)}", state="started", v2=client)

    monkeypatch.setattr(turn_workspace, "allocate_session_sandbox", allocate)
    monkeypatch.setattr(turn_workspace, "prepare_sandbox", AsyncMock())
    monkeypatch.setattr(
        agent,
        "run_workspace_task",
        AsyncMock(return_value=dspy.Prediction(answer="Done", artifact_paths=[])),
    )
    servers_sandbox = session.daytona_sandbox_id
    assert servers_sandbox and session.sandbox_user_id is None
    daytona.calls.clear()
    assert (await _chat(accounts, ALICE_AUTH)).status_code == 200
    assert created == [(ALICE_DAYTONA, None)]
    assert (session.daytona_sandbox_id, session.sandbox_user_id) == ("sandbox-1", ALICE.user_id)
    offline.daytona.v2.delete.assert_awaited_once_with(servers_sandbox, timeout=30)
    assert daytona.made("delete") == [] and daytona.open == 0

    # Carol is an administrator, so her turn goes back to the server's account.
    assert (await _chat(accounts, CAROL_AUTH)).status_code == 200
    server_key = api.app.state.runtime.settings.daytona_api_key.get_secret_value()
    assert created[1][0] == server_key != ALICE_DAYTONA
    assert session.sandbox_user_id is None
    assert daytona.made("delete") == [ALICE_DAYTONA]


async def test_changing_the_daytona_key_drops_the_sandboxes_it_paid_for(accounts):
    client, daytona = accounts.client, accounts.daytona
    await _ready(accounts, ALICE_AUTH)
    session = accounts.offline.store.session
    session.sandbox_user_id = ALICE.user_id
    held = session.daytona_sandbox_id

    accounts.offline.store.active = uuid4()
    for refused in (
        await _save_daytona(accounts, ALICE_AUTH, "alice-second-credential-projecta"),
        await client.delete("/api/account/daytona-key", headers=ALICE_AUTH),
    ):
        assert refused.status_code == 409 and "running turn" in refused.json()["detail"]
    accounts.offline.store.active = None

    # A new key for the same Daytona project still reaches them.
    second = "alice-second-credential-projecta"
    assert (await _save_daytona(accounts, ALICE_AUTH, second)).status_code == 200
    assert session.daytona_sandbox_id == held and daytona.made("delete") == []

    third = await _save_daytona(accounts, ALICE_AUTH, "alice-third-credential-projectb")
    assert third.status_code == 200
    assert session.daytona_sandbox_id is None and session.sandbox_user_id is None
    assert daytona.made("delete") == [second]


async def test_files_come_only_from_the_accounts_own_sandbox(accounts, monkeypatch):
    listing = AsyncMock(return_value=[{"path": "repo/a.py", "size_bytes": 1, "revision": "r"}])
    monkeypatch.setattr("fleet_rlm.http.files.list_workspace_files", listing)
    await _ready(accounts, ALICE_AUTH)
    path = f"{accounts.base}/workspace"
    session = accounts.offline.store.session
    assert session.daytona_sandbox_id and session.sandbox_user_id is None
    assert (await accounts.client.get(path, headers=ALICE_AUTH)).json() == []
    listing.assert_not_awaited()

    session.sandbox_user_id = ALICE.user_id
    accounts.daytona.calls.clear()
    [entry] = (await accounts.client.get(path, headers=ALICE_AUTH)).json()
    assert entry["path"] == "repo/a.py"
    assert accounts.daytona.made("get") == [ALICE_DAYTONA] and accounts.daytona.open == 0
    accounts.offline.daytona.v2.get.assert_not_awaited()


@pytest.mark.parametrize("key_state", ["working", "revoked", "removed"])
async def test_deleting_a_thread_uses_the_account_that_holds_its_sandbox(
    accounts, monkeypatch, key_state
):
    await _ready(accounts, ALICE_AUTH)
    runtime = api.app.state.runtime
    if key_state == "revoked":
        accounts.daytona.revoked.add(ALICE_DAYTONA)
    if key_state == "removed":
        accounts.offline.store.accounts.pop(ALICE.user_id)
    accounts.daytona.calls.clear()
    await session_cleanup._delete_sandbox(runtime, ALICE.user_id, "sandbox-a", "fleet-pending")
    expected = {"working": 1, "revoked": 1, "removed": 0}[key_state]
    assert len(accounts.daytona.made("delete")) == expected
    accounts.offline.daytona.v2.delete.assert_not_awaited()


async def test_offline_admin_token_cannot_create_or_see_projects(offline):
    enable_neon_auth(api.app.state.runtime)
    client = offline.client

    listed = await client.get("/api/projects", headers=ADMIN_TOKEN_AUTH)
    assert listed.status_code == 200
    assert listed.json() == []

    created = await client.post(
        "/api/projects", json={"name": "Forbidden"}, headers=ADMIN_TOKEN_AUTH
    )
    assert created.status_code == 403

    me = (await client.get("/api/auth/me", headers=ADMIN_TOKEN_AUTH)).json()
    assert me["user_id"] == ADMIN_TOKEN_USER_ID
    assert me["is_admin"] is True


async def test_offline_saved_trace_links_follow_the_current_role(offline):
    enable_neon_auth(api.app.state.runtime)
    for member in (ALICE, CAROL):
        offline.store.add(
            db.ProjectMember(
                project_id=offline.store.project_id, user_id=member.user_id, role="owner"
            )
        )
    details = {"type": "data-turn-details", "data": {"trace_url": "https://mlflow.internal/t"}}
    offline.store.ui_messages_by_session[offline.store.session_id] = [
        {"id": "r1", "role": "assistant", "parts": [details]}
    ]
    for headers, expected in ((ALICE_AUTH, None), (CAROL_AUTH, "https://mlflow.internal/t")):
        messages = (await offline.client.get(f"{offline.base}/messages", headers=headers)).json()
        assert messages[0]["parts"][0]["data"]["trace_url"] == expected


async def test_offline_revoked_global_memory_is_hidden_when_its_turn_is_refined(
    offline, monkeypatch
):
    enable_neon_auth(api.app.state.runtime)
    run = db.Run(id=uuid4(), status="completed", prompt="Reconcile", ui_parts=[])
    memory = db.Memory(
        id=uuid4(),
        kind="procedure",
        scope="global",
        origin_session_id=offline.store.session_id,
        origin_run_id=run.id,
        content="Withdrawn procedure",
        approved=False,
    )
    offline.store.add(memory)
    monkeypatch.setattr(db, "get_turn_for_refinement", AsyncMock(return_value=(run, memory)))
    source = {"session_id": str(offline.store.session_id), "run_id": str(run.id)}

    async def refine(headers):
        return await offline.client.post("/api/memories", json=source, headers=headers)

    assert (await refine(ALICE_AUTH)).status_code == 404
    assert (await refine(CAROL_AUTH)).json()["memory"]["content"] == "Withdrawn procedure"
    memory.approved = True
    assert (await refine(ALICE_AUTH)).status_code == 200


async def test_offline_non_admin_gates_on_providers_optimize_settings_and_skills(
    offline, monkeypatch
):
    enable_neon_auth(api.app.state.runtime)
    monkeypatch.setattr(db, "fail_silent_optimizations", AsyncMock(return_value=0))
    client = offline.client

    # Optimize is admin-only across all methods. Users manage only their own providers.
    assert (await client.get("/api/optimize", headers=ALICE_AUTH)).status_code == 403
    assert (await client.get("/api/optimize", headers=CAROL_AUTH)).status_code == 200
    for auth in (ALICE_AUTH, CAROL_AUTH):
        assert (await client.get("/api/providers", headers=auth)).status_code == 200

    # Settings GET returns status=None for non-admins; PATCH/DELETE return 403.
    alice_settings = await client.get("/api/settings", headers=ALICE_AUTH)
    assert alice_settings.status_code == 200
    assert alice_settings.json()["status"] is None
    assert (
        await client.patch("/api/settings", json={"rlm_max_iters": 10}, headers=ALICE_AUTH)
    ).status_code == 403
    deletion = await client.delete("/api/settings", headers=ALICE_AUTH)
    assert deletion.status_code == 403

    # Global skill install/delete are admin-only; global install rejects before touching S3.
    offline.storage.download.reset_mock()
    resp = await client.post(
        "/api/skills",
        headers=ALICE_AUTH,
        json={
            "session_id": str(offline.store.session_id),
            "path": "artifacts/x/SKILL.md",
            "sha256": "0" * 64,
            "scope": "global",
        },
    )
    assert resp.status_code == 403
    offline.storage.download.assert_not_awaited()
    deletion = await client.delete("/api/skills/anything", headers=ALICE_AUTH)
    assert deletion.status_code == 403


async def test_offline_chat_semaphore_checked_after_membership(offline, monkeypatch):
    enable_neon_auth(api.app.state.runtime)
    alice_project = db.Project(
        id=uuid4(), name="Alice", revision=0, instructions="", default_pins=[], policy_version=0
    )
    alice_session = db.Session(
        id=uuid4(), project_id=alice_project.id, title="Alice chat", deleting=False
    )
    offline.store.add(alice_project)
    offline.store.add(db.ProjectMember(project_id=alice_project.id, user_id=ALICE.user_id))
    offline.store.add(alice_session)

    acquire_spy = AsyncMock(side_effect=AssertionError("Semaphore must not be acquired"))
    monkeypatch.setattr(http_chat, "_acquire_turn_permit", acquire_spy)

    resp = await offline.client.post(
        f"/api/sessions/{alice_session.id}/chat",
        headers=BOB_AUTH,
        json={"messages": [{"role": "user", "parts": [{"type": "text", "text": "Hi"}]}]},
    )
    assert resp.status_code == 404
    acquire_spy.assert_not_awaited()


async def test_offline_turn_redaction_and_memory_evidence(offline):
    runtime = replace(
        api.app.state.runtime,
        settings=api.app.state.runtime.settings.model_copy(
            update={"mlflow_tracking_uri": "https://mlflow.internal.example"}
        ),
        mlflow_experiment_id="exp-1",
    )
    assert turn_state.trace_link(runtime, "tr-1", include_trace_link=True) is not None
    assert turn_state.trace_link(runtime, "tr-1", include_trace_link=False) is None

    gw_err = llm.GatewayBillingError(
        reason="paid_plan_required",
        recovery_url="https://console.neon.tech/billing",
        message="Billing required at https://gateway.internal.example/billing",
    )
    user_gw_msg = turn_state.turn_failure_message(gw_err, "provider/x/model", is_admin=False)
    assert user_gw_msg == "Workspace model billing failed. Contact your administrator."
    assert "gateway.internal.example" not in user_gw_msg
    assert "console.neon.tech" not in user_gw_msg

    billing_err = BillingError("402", provider="openai", status=402)
    user_bill_msg = turn_state.turn_failure_message(
        billing_err, "https://secret-host.internal/gpt", is_admin=False
    )
    assert (
        user_bill_msg == "Model billing failed. Choose another model or contact your administrator."
    )
    assert "secret-host.internal" not in user_bill_msg

    # record_memory_evidence omits origin_session_id for global memories, keeps for local.
    from fleet_rlm.activity import RunActivity

    activity = RunActivity()
    local_mem = db.Memory(
        id=uuid4(),
        kind="procedure",
        scope="session",
        origin_session_id=uuid4(),
        skill_name="table",
    )
    global_mem = db.Memory(
        id=uuid4(),
        kind="procedure",
        scope="global",
        origin_session_id=uuid4(),
        skill_name="table",
    )
    with activity.step("memory") as (row_id, _):
        turn_memories.record_memory_evidence(
            activity, row_id, [local_mem, global_mem], [local_mem, global_mem], []
        )
    sources = activity.rows()[0]["evidence"]["outputs"]["Supplied sources"]
    assert "origin_session_id" in sources[0]
    assert "origin_session_id" not in sources[1]


async def test_private_skill_survives_global_install_and_removal(offline):
    enable_neon_auth(api.app.state.runtime)
    store, client = offline.store, offline.client
    store.add(db.ProjectMember(project_id=store.project_id, user_id=ALICE.user_id))
    path = "artifacts/shared/SKILL.md"
    content = b"---\nname: shared-name\ndescription: Check receipts\n---\nPrivate."
    private = offline.storage.seed(store, path, content)
    install = {"session_id": str(store.session_id), "path": path, "sha256": private.object.sha256}
    route = "/api/skills/shared-name"
    project = {"project_id": str(store.project_id)}
    assert (await client.post("/api/skills", headers=ALICE_AUTH, json=install)).status_code == 201
    for headers in (BOB_AUTH, CAROL_AUTH):
        for url in ("/api/skills", route):
            assert (await client.get(url, headers=headers, params=project)).status_code == 404

    # A private name cannot block another project's administrator from publishing globally.
    other = db.Project(id=uuid4(), name="Public")
    store.add(other)
    store.add(db.ProjectMember(project_id=other.id, user_id=CAROL.user_id))
    session = db.Session(id=uuid4(), project_id=other.id, title="Publish")
    store.add(session)
    published = content.replace(b"Private", b"Public")
    public = stored_object(published)
    offline.storage.objects[public.key] = published
    store.publish_file(session.id, db.StagedFile(path, "artifact", public))
    publish = dict(session_id=str(session.id), path=path, sha256=public.sha256, scope="global")
    assert (await client.post("/api/skills", headers=CAROL_AUTH, json=publish)).status_code == 201
    assert (await client.post("/api/skills", headers=ALICE_AUTH, json=install)).status_code == 201
    store.project.default_pins = ["shared-name"]
    deletion = await client.delete(route, headers=CAROL_AUTH)
    assert deletion.status_code == 204
    assert (await client.get(route, headers=CAROL_AUTH)).status_code == 404
    assert (await client.get(route, headers=ALICE_AUTH, params=project)).json()[
        "body"
    ] == "Private."


async def test_removed_skill_never_opens_a_restricted_project(offline, monkeypatch):
    from fleet_rlm.http import projects

    enable_neon_auth(api.app.state.runtime)
    project = offline.store.project
    offline.store.add(db.ProjectMember(project_id=project.id, user_id=ALICE.user_id))
    project.skill_allowlist = project.default_pins = ["removed"]
    route = f"/api/projects/{project.id}/policy"
    policy = dict(
        expected_version=0, instructions="", skill_allowlist=["removed"], default_pins=["removed"]
    )
    registry = AsyncMock(wraps=projects.skill_registry)
    monkeypatch.setattr(projects, "skill_registry", registry)
    for headers in (BOB_AUTH, CAROL_AUTH):
        assert (await offline.client.put(route, headers=headers, json=policy)).status_code == 404
    registry.assert_not_awaited()

    edit = AsyncMock(return_value=project)
    monkeypatch.setattr(projects.catalog, "edit_policy", edit)
    for names in (["removed"], []):
        body = dict(policy, skill_allowlist=names, default_pins=names)
        assert (await offline.client.put(route, headers=ALICE_AUTH, json=body)).status_code == 200
        normalized = edit.await_args.args[3]
        assert normalized.skill_allowlist == normalized.default_pins == []
    unknown = dict(policy, skill_allowlist=["unknown"], default_pins=[])
    assert (await offline.client.put(route, headers=ALICE_AUTH, json=unknown)).status_code == 422
