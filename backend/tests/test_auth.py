"""Settings auth-mode validation, user-ID normalization, and EdDSA JWT verification."""

import asyncio
import base64
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import ValidationError

from fleet_rlm.auth import (
    ADMIN_TOKEN_USER_ID,
    UNKNOWN_KID_REFRESH_COOLDOWN_SECONDS,
    WORKSPACE_USER_ID,
    AuthError,
    AuthServiceUnavailableError,
    NeonAuthVerifier,
    normalize_member_user_id,
    normalize_neon_user_id,
)
from fleet_rlm.config import Settings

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


def test_user_id_normalizers() -> None:
    assert WORKSPACE_USER_ID == "fleet:workspace"
    assert ADMIN_TOKEN_USER_ID == "fleet:admin-token"
    assert normalize_neon_user_id("usr_123") == "neon:usr_123"
    assert normalize_neon_user_id("  neon:usr_123  ") == "neon:usr_123"
    assert normalize_neon_user_id("a.b_c:d@e-1") == "neon:a.b_c:d@e-1"
    for bad in (
        "",
        "   ",
        "fleet:workspace",
        "fleet:admin-token",
        "fleet:other",
        "a b",
        "a/b",
        "neon:neon:usr_123",
        "neon:fleet:workspace",
    ):
        with pytest.raises(ValueError, match="Invalid Neon Auth"):
            normalize_neon_user_id(bad)

    assert normalize_member_user_id("fleet:workspace") == "fleet:workspace"
    assert normalize_member_user_id("usr_123") == "neon:usr_123"
    assert normalize_member_user_id("neon:usr_123") == "neon:usr_123"
    for bad in ("fleet:admin-token", "fleet:other", "", "bad/id", "neon:neon:usr_123"):
        with pytest.raises(ValueError, match=r"Reserved principal|Invalid Neon Auth"):
            normalize_member_user_id(bad)


def test_settings_auth_modes_and_validation() -> None:
    local = _make_settings()
    assert local.auth_mode == "local"
    assert local.neon_auth_issuer_origin is None
    assert local.neon_auth_jwks_url is None
    assert local.max_concurrent_turns_per_user == 0

    # Blank values normalize to None.
    blank = _make_settings(
        api_bearer_token="   ",
        provider_admin_token=" ",
        neon_auth_base_url="  ",
        neon_auth_jwks_url="",
    )
    assert blank.auth_mode == "local"
    assert blank.api_bearer_token is None
    assert blank.provider_admin_token is None

    bearer = _make_settings(api_bearer_token="ws-token")
    assert bearer.auth_mode == "bearer"
    assert bearer.provider_admin_token is None

    neon = _make_settings(
        neon_auth_base_url=f"{_BASE_URL}/",
        admin_user_ids="usr_admin_1, neon:usr_admin_2",
        max_concurrent_turns_per_user=2,
    )
    assert neon.auth_mode == "neon_auth"
    assert neon.neon_auth_base_url == _BASE_URL
    assert neon.neon_auth_issuer_origin == _ISSUER_ORIGIN
    assert neon.neon_auth_jwks_url == _JWKS_URL
    assert neon.admin_user_ids == frozenset({"neon:usr_admin_1", "neon:usr_admin_2"})
    assert neon.max_concurrent_turns_per_user == 2

    # Shared deployment allows neon_auth without provider_admin_token.
    shared_neon = _make_settings(shared_deployment=True, neon_auth_base_url=_BASE_URL)
    assert shared_neon.auth_mode == "neon_auth"

    # Loopback HTTP allowed for local dev Neon Auth.
    loopback = _make_settings(neon_auth_base_url="http://127.0.0.1:9999/auth/")
    assert loopback.neon_auth_issuer_origin == "http://127.0.0.1:9999"

    # JSON array and empty string parsing for FLEET_ADMIN_USER_IDS.
    assert _make_settings(admin_user_ids="").admin_user_ids == frozenset()
    assert _make_settings(admin_user_ids='["u1", "neon:u2"]').admin_user_ids == frozenset(
        {"neon:u1", "neon:u2"}
    )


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
