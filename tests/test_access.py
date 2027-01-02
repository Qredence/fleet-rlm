import hashlib

import pytest

from fleet_rlm import api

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
