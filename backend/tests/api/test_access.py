"""Credentials, origins, health checks and request limits."""

import hashlib
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from fleet_rlm import api, db
from fleet_rlm.config import Settings
from fleet_rlm.http import chat as chat_routes

_MIB = 1024 * 1024


async def test_auth_and_cors(offline):
    for origin, expected in (("https://client.example", 200), ("https://other.example", 400)):
        preflight = await offline.client.options(
            "/api/projects/00000000-0000-0000-0000-000000000001/policy",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "PUT",
                "Access-Control-Request-Headers": "authorization,content-type",
            },
        )
        assert preflight.status_code == expected
    for authorization in ("", "Bearer", "Basic offline-token", "Bearer wrong"):
        response = await offline.client.get("/api/skills", headers={"Authorization": authorization})
        assert response.status_code == 401
        assert response.headers["WWW-Authenticate"] == "Bearer"
    response = await offline.client.get("/api/skills", headers={"Origin": "https://client.example"})
    assert response.status_code == 200
    assert response.json() == [{"name": "table", "description": "Analyze tabular data"}]
    assert response.headers["access-control-allow-origin"] == "https://client.example"
    assert set(response.headers["access-control-expose-headers"].lower().split(", ")) == {
        "x-vercel-ai-ui-message-stream",
        "link",
        "retry-after",
    }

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
    assert (await offline.client.get("/api/skills")).status_code == 401
    local = "http://127.0.0.1:8000/api/skills"
    assert (
        await offline.client.get(local, headers={"Origin": "http://localhost:5173"})
    ).status_code == 200
    assert (
        await offline.client.get(local, headers={"Origin": "https://client.example"})
    ).status_code == 401
    assert (
        await offline.client.get(local, headers={"Forwarded": "proto=https"})
    ).status_code == 401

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
            "Origin": "https://client.example",
        },
        content=upload_body(),
    )
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert response.headers["access-control-allow-origin"] == "https://client.example"
    offline.storage.put.assert_not_awaited()


async def test_health_and_readiness(offline):
    for path in ("/healthz", "/readyz"):
        response = await offline.client.get(path, headers={"Authorization": ""})
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}
    assert offline.store.checkouts == 0


async def test_body_size_limits(offline, monkeypatch):
    monkeypatch.delenv("FLEET_CHAT_MAX_BODY_BYTES", raising=False)
    assert chat_routes._chat_body_limit() is None
    monkeypatch.setenv("FLEET_CHAT_MAX_BODY_BYTES", str(3 * _MIB))
    assert chat_routes._chat_body_limit() == 3 * _MIB
    monkeypatch.setenv("FLEET_CHAT_MAX_BODY_BYTES", "0")
    with pytest.raises(ValueError, match="positive integer"):
        chat_routes._chat_body_limit()

    prefix = b'{"messages":[],"padding":"'
    suffix = b'"}'
    body = prefix + b"x" * (_MIB - len(prefix) - len(suffix)) + suffix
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
