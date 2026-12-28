"""Credentials, origins, health checks and request limits."""

import hashlib
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from fleet_rlm import api, db
from fleet_rlm.config import Settings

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


@pytest.mark.parametrize("admin", [None, "   ", "offline-token"])
async def test_shared_startup_checks_credentials_before_database(offline, monkeypatch, admin):
    values = offline.settings.model_dump()
    values.update(shared_deployment=True, provider_admin_token=admin)
    monkeypatch.setattr(api, "Settings", lambda: Settings(_env_file=None, **values))
    create_db = Mock()
    monkeypatch.setattr(db, "create_db", create_db)
    with pytest.raises(ValidationError, match="Shared deployments require distinct"):
        async with api.lifespan(api.app):
            pytest.fail("The app started with invalid shared credentials")
    create_db.assert_not_called()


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


def test_web_app_shares_the_api_address(tmp_path):
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text("Fleet")
    (tmp_path / "assets/app.js").write_text("start()")
    (tmp_path / "health").write_text("not this file")
    app = FastAPI()
    app.get("/health")(lambda: "api")
    api.serve_web(app, tmp_path)
    client = TestClient(app)
    page = client.get("/")
    assert (page.text, page.headers["cache-control"]) == ("Fleet", "no-cache")
    assert client.get("/assets/app.js").text == "start()"
    assert client.get("/health").json() == "api"
    for path in ("/api/unknown", "/assets/old.js", "/assets", "/../secret"):
        assert client.get(path, headers={"Accept": "text/html"}).status_code == 404
    assert client.post("/api/unknown").status_code == 404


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


async def test_form_limits(offline):
    response = await offline.client.post(
        f"{offline.base}/files", files=[("file", ("a", b"x")), ("file", ("b", b"y"))]
    )
    assert response.status_code == 400
    response = await offline.client.post(
        f"{offline.base}/files",
        files={"file": ("a", b"x"), "note": (None, "y" * (64 * 1024 + 1))},
    )
    assert response.status_code == 400
    offline.daytona.v2.get.assert_not_awaited()
    offline.storage.put.assert_not_awaited()


async def test_auth_config_and_me_across_modes(offline):
    from dataclasses import replace

    import httpx
    from pydantic import SecretStr

    from fleet_rlm.auth import ADMIN_TOKEN_USER_ID, WORKSPACE_USER_ID, Principal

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
