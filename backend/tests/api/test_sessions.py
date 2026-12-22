"""Sessions, their transcripts and their deletion."""

import hashlib
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy import create_engine, delete

from fleet_rlm import api, db
from fleet_rlm.http.turn import workspace as turn_workspace
from fleet_rlm.interpreter import DaytonaError, NotFoundError
from fleet_rlm.storage import ObjectStorage

_read_all_messages = db.get_session_ui_message_page


async def test_session_cleanup_filters_each_provider_page(offline, monkeypatch):
    session = uuid4()
    owned = ObjectStorage.new_key(session)
    foreign = ObjectStorage.new_key(uuid4())
    uploads = Mock()
    uploads.paginate.return_value = [
        {"Uploads": [{"Key": foreign, "UploadId": "sibling"}]},
        {"Uploads": [{"Key": owned, "UploadId": token} for token in ("first", "second")]},
    ]
    objects = Mock()
    objects.paginate.return_value = [
        {"Contents": [{"Key": foreign}]},
        {"Contents": [{"Key": owned}, {"Key": foreign}]},
    ]
    sdk = Mock()
    sdk.get_paginator.side_effect = {
        "list_multipart_uploads": uploads,
        "list_objects_v2": objects,
    }.__getitem__
    sdk.delete_objects.return_value = {}
    monkeypatch.setattr("fleet_rlm.storage.boto3.client", Mock(return_value=sdk))
    settings = offline.settings.model_copy(
        update={
            "s3_endpoint_url": "https://storage.example.test",
            "s3_access_key_id": SecretStr("offline"),
            "s3_secret_access_key": SecretStr("offline"),
        }
    )
    storage = ObjectStorage(settings)
    await storage.delete_session(session)
    for paginator in (uploads, objects):
        paginator.paginate.assert_called_once_with(
            Bucket=storage.bucket, Prefix=storage.prefix(session)
        )
    assert [call.kwargs for call in sdk.abort_multipart_upload.call_args_list] == [
        {"Bucket": storage.bucket, "Key": owned, "UploadId": token} for token in ("first", "second")
    ]
    sdk.delete_objects.assert_called_once_with(
        Bucket=storage.bucket, Delete={"Objects": [{"Key": owned}], "Quiet": True}
    )


async def test_patch_session_edits_title_and_model_override(offline):
    unauth = await offline.client.patch(
        offline.base, json={"title": "Blocked"}, headers={"Authorization": ""}
    )
    assert unauth.status_code == 401

    assert (await offline.client.patch(offline.base, json={})).status_code == 422
    assert (await offline.client.patch(offline.base, json={"title": None})).status_code == 422
    assert (await offline.client.patch(offline.base, json={"title": "   "})).status_code == 422
    assert (await offline.client.patch(offline.base, json={"title": "x" * 201})).status_code == 422
    assert (
        await offline.client.patch(f"/api/sessions/{uuid4()}", json={"title": "Missing"})
    ).status_code == 404

    updated = await offline.client.patch(
        offline.base,
        json={"title": "  Quarterly analysis  ", "model_override": "  openai/gpt-4.1  "},
    )
    assert updated.status_code == 200
    body = updated.json()
    assert set(body) == {
        "id",
        "title",
        "project_id",
        "model_override",
        "reasoning_override",
        "daytona_sandbox_id",
        "deleting",
        "created_at",
        "updated_at",
        "last_run_status",
    }
    assert body["id"] == str(offline.store.session_id)
    assert body["title"] == "Quarterly analysis"
    assert body["model_override"] == "openai/gpt-4.1"
    assert body["daytona_sandbox_id"] == "test-sandbox"

    cleared_null = await offline.client.patch(offline.base, json={"model_override": None})
    assert cleared_null.status_code == 200
    assert cleared_null.json()["model_override"] is None
    assert cleared_null.json()["title"] == "Quarterly analysis"

    re_set = await offline.client.patch(offline.base, json={"model_override": "anthropic/claude"})
    assert re_set.status_code == 200
    assert re_set.json()["model_override"] == "anthropic/claude"

    missing = await offline.client.patch(
        offline.base, json={"model_override": f"provider/{uuid4()}/gpt-4.1"}
    )
    assert missing.status_code == 409
    assert missing.json()["detail"] == "The selected provider no longer exists"
    assert offline.store.session.model_override == "anthropic/claude"

    cleared_empty = await offline.client.patch(offline.base, json={"model_override": "   "})
    assert cleared_empty.status_code == 200
    assert cleared_empty.json()["model_override"] is None


async def test_transcript_pages_exclude_running_roots_and_keep_turns_together(offline, monkeypatch):
    # Exercise the projected query and exclusive cursor against an in-memory run table.
    engine = create_engine("sqlite://")
    session_id = offline.store.session_id.hex
    other_session = uuid4().hex
    assistant = json.dumps([{"type": "text", "text": "Saved reply"}])
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE runs (id CHAR(32), session_id CHAR(32), parent_run_id CHAR(32),"
            " status TEXT, prompt TEXT, ui_parts JSON)"
        )

        def insert_run(number, status, prompt, *, owner=session_id, parent=None, parts="[]"):
            connection.exec_driver_sql(
                "INSERT INTO runs VALUES (?, ?, ?, ?, ?, ?)",
                (UUID(int=number).hex, owner, parent, status, prompt, parts),
            )

        insert_run(1, "completed", "Oldest", parts=assistant)
        insert_run(2, "running", "Still running")
        insert_run(3, "cancelled", "Cancelled")
        insert_run(4, "completed", "Latest", parts=assistant)
        insert_run(5, "completed", "Other session", owner=other_session)
        insert_run(6, "completed", "Child turn", parent=UUID(int=4).hex)

        @asynccontextmanager
        async def sessionmaker():
            yield SimpleNamespace(execute=AsyncMock(side_effect=connection.execute))

        runtime = api.app.state.runtime
        api.app.state.runtime = replace(runtime, sessionmaker=sessionmaker)
        monkeypatch.setattr(db, "get_session_ui_message_page", _read_all_messages)
        path = f"{offline.base}/messages"
        first = await offline.client.get(path, params={"limit": 2})
        first.raise_for_status()
        assert [message["parts"][0]["text"] for message in first.json()] == [
            "Cancelled",
            "Latest",
            "Saved reply",
        ]
        assert str(UUID(int=3)) in first.headers["Link"]
        assert 'rel="prev"' in first.headers["Link"]

        insert_run(7, "completed", "New turn")
        older = await offline.client.get(path, params={"before": str(UUID(int=3))})
        older.raise_for_status()
        assert [message["parts"][0]["text"] for message in older.json()] == [
            "Oldest",
            "Saved reply",
        ]
        assert "Link" not in older.headers
        full = await offline.client.get(path)
        assert [message["parts"][0]["text"] for message in full.json()] == [
            "Oldest",
            "Saved reply",
            "Cancelled",
            "Latest",
            "Saved reply",
            "New turn",
        ]
        for params in ({"limit": 51}, {"limit": 0}, {"before": "malformed"}):
            assert (await offline.client.get(path, params=params)).status_code == 422
    engine.dispose()


async def test_sessions_crud_messages_files_and_limit(offline):
    assert (
        await offline.client.post("/api/sessions", headers={"Authorization": ""})
    ).status_code == 401
    assert (await offline.client.post("/api/sessions", json={"title": ""})).status_code == 422

    created_default = await offline.client.post("/api/sessions")
    assert created_default.status_code == 201
    default_body = created_default.json()
    assert default_body["title"] == "New session"
    assert default_body["daytona_sandbox_id"] is None

    created_custom = await offline.client.post("/api/sessions", json={"title": "Q4 Report"})
    assert created_custom.status_code == 201
    custom_id = created_custom.json()["id"]
    assert created_custom.json()["title"] == "Q4 Report"

    listed_all = await offline.client.get("/api/sessions")
    assert listed_all.status_code == 200
    assert len(listed_all.json()) == 3

    listed_limited = await offline.client.get("/api/sessions", params={"limit": 2})
    assert listed_limited.status_code == 200
    assert len(listed_limited.json()) == 2
    assert (await offline.client.get("/api/sessions", params={"limit": 0})).status_code == 422
    assert (await offline.client.get("/api/sessions", params={"limit": 501})).status_code == 422
    original = next(
        item for item in listed_all.json() if item["id"] == str(offline.store.session_id)
    )
    assert all(item["id"] != original["id"] for item in listed_limited.json())
    assert (await offline.client.get(offline.base)).json() == original
    assert (await offline.client.get(f"/api/sessions/{uuid4()}")).status_code == 404

    # Messages endpoint: 404 for unknown session, 200 returns persisted UI messages.
    assert (await offline.client.get(f"/api/sessions/{uuid4()}/messages")).status_code == 404
    expected_messages = [
        {"id": "r1:user", "role": "user", "parts": [{"type": "text", "text": "Hi"}]},
        {"id": "r1", "role": "assistant", "parts": [{"type": "text", "text": "Hello"}]},
    ]
    offline.store.ui_messages_by_session[offline.store.session_id] = expected_messages
    msgs_resp = await offline.client.get(f"{offline.base}/messages")
    assert msgs_resp.status_code == 200
    assert msgs_resp.json() == expected_messages
    assert offline.store.checkouts == 0

    # Files endpoint: 404 for unknown session, sorted FileView list for existing session.
    assert (await offline.client.get(f"/api/sessions/{uuid4()}/files")).status_code == 404
    offline.store.add(
        db.File(
            session_id=offline.store.session_id,
            path="files/z.csv",
            object_key="z",
            sha256="1" * 64,
            size_bytes=10,
            kind="input",
        )
    )
    offline.store.add(
        db.File(
            session_id=offline.store.session_id,
            path="artifacts/a.txt",
            object_key="a",
            sha256="2" * 64,
            size_bytes=20,
            kind="artifact",
        )
    )
    files_resp = await offline.client.get(f"{offline.base}/files")
    assert files_resp.status_code == 200
    assert [item["path"] for item in files_resp.json()] == ["artifacts/a.txt", "files/z.csv"]

    # Delete session: 404 unknown, 409 active root, 204 deletes DB + Daytona sandbox.
    missing_session = await offline.client.delete(f"/api/sessions/{uuid4()}")
    assert missing_session.status_code == 404
    offline.store.active = uuid4()
    busy_session = await offline.client.delete(offline.base)
    assert busy_session.status_code == 409
    offline.store.active = None

    deleted_resp = await offline.client.delete(offline.base)
    assert deleted_resp.status_code == 204
    assert offline.store.session_id not in offline.store.sessions
    offline.daytona.v2.get.assert_not_awaited()
    offline.daytona.v2.delete.assert_awaited_once_with("test-sandbox", timeout=30)
    assert offline.store.checkouts == 0

    # A missing VM permits cleanup. A provider failure leaves a retryable tombstone.
    custom_uuid = UUID(custom_id)
    offline.store.sessions[custom_uuid].daytona_sandbox_id = "remote-missing"
    offline.daytona.v2.delete.side_effect = NotFoundError("VM already deleted")
    deleted_missing_vm = await offline.client.delete(f"/api/sessions/{custom_id}")
    assert deleted_missing_vm.status_code == 204
    assert custom_uuid not in offline.store.sessions

    default_uuid = UUID(default_body["id"])
    session_path = f"/api/sessions/{default_uuid}"
    uploaded = await offline.client.post(
        session_path + "/files", files={"file": ("deletion-retry.csv", b"a\n1\n")}
    )
    assert uploaded.status_code == 201
    retained = set(offline.storage.objects)
    offline.store.sessions[default_uuid].daytona_sandbox_id = "remote-error"
    offline.daytona.v2.delete.side_effect = DaytonaError("Gateway down", status_code=503)
    incomplete = await offline.client.delete(f"/api/sessions/{default_uuid}")
    assert incomplete.status_code == 503
    assert offline.store.sessions[default_uuid].deleting
    assert set(offline.storage.objects) == retained
    listed = await offline.client.get("/api/sessions")
    assert any(item["id"] == str(default_uuid) and item["deleting"] for item in listed.json())
    detail = await offline.client.get(session_path)
    assert detail.status_code == 200 and detail.json()["deleting"]
    files = await offline.client.get(session_path + "/files")
    assert files.status_code == 404
    offline.daytona.v2.delete.side_effect = None
    retried = await offline.client.delete(session_path)
    assert retried.status_code == 204
    assert default_uuid not in offline.store.sessions
    assert all(
        not key.startswith(offline.storage.prefix(default_uuid)) for key in offline.storage.objects
    )


def test_session_select_defers_legacy_history_json():
    from sqlalchemy import select

    from fleet_rlm.db import Session

    assert "history_json" not in str(select(Session).compile())


async def test_two_standalone_sessions(postgres, workspace_api):
    client, runtime = workspace_api
    storage = runtime.storage
    a, b = await db.create_session(postgres), await db.create_session(postgres)
    marker = f"fleetcurrency{uuid4().hex}"
    fact = await db.save_or_update_memory(postgres, session_id=None, content=marker, approved=True)
    try:
        response = await client.post(
            f"/api/sessions/{a.id}/files", files={"file": ("rows.csv", b"10,20")}
        )
        assert response.status_code == 201
        prompt = "private " * 3000
        root = await db.acquire_root_run(postgres, a.id, prompt)
        await turn_workspace.retain_inline_documents(
            runtime, SimpleNamespace(session_id=a.id, run_id=root.id, prompt=prompt)
        )
        key = storage.new_key(a.id)
        storage.objects[key] = b"30"
        assert await db.finish_run(
            postgres,
            root.id,
            status="completed",
            answer="30",
            files=[
                dict(
                    object_key=key,
                    path="artifacts/total.txt",
                    sha256=hashlib.sha256(b"30").hexdigest(),
                    kind="artifact",
                    size_bytes=2,
                )
            ],
        )
        assert {item.path for item in await db.list_session_files(postgres, a.id)} == {
            "files/rows.csv",
            "artifacts/total.txt",
            db.inline_document_path(root.id),
        }
        assert await db.get_saved_result(postgres, a.id, root.id) == "30"
        assert await db.get_session_prior_prompt(postgres, a.id, root.id) == prompt
        assert not await db.list_session_files(postgres, b.id)
        assert not await db.list_saved_results(postgres, b.id)
        assert not await db.get_session_prior_turns(postgres, b.id, max_turns=8, max_chars=16000)
        for read in [db.get_session_prior_prompt, db.get_saved_result]:
            with pytest.raises(ValueError, match="unavailable"):
                await read(postgres, b.id, root.id)
        local = await db.save_or_update_memory(
            postgres, session_id=a.id, content=marker + " private", approved=True
        )
        assert {m.id for m in await db.search_memories(postgres, a.id, marker)} == {
            local.id,
            fact.id,
        }
        assert [m.id for m in await db.search_memories(postgres, b.id, marker)] == [fact.id]
    finally:
        async with postgres.begin() as connection:
            await connection.execute(delete(db.Session).where(db.Session.id.in_([a.id, b.id])))
            await connection.execute(delete(db.Memory).where(db.Memory.id == fact.id))
