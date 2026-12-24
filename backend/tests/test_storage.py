"""Tests for storage.py multipart uploads and secret removal."""

from __future__ import annotations

import asyncio
import hashlib
import threading
from io import BytesIO
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from botocore.exceptions import ClientError
from botocore.response import StreamingBody

from fleet_rlm.config import Settings, scrub_secrets
from fleet_rlm.storage import (
    ObjectStorage,
    StorageError,
    StorageIntegrityError,
)


def _make_settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "_env_file": None,
        "database_url": "postgresql://primary-host/neondb",
        "database_direct_url": "postgresql://primary-host/neondb",
        "daytona_api_key": "offline",
        "daytona_image": "fleet-test-image",
        "llm_model": "openai/gpt-4o-mini",
        "sub_llm_model": "openai/gpt-4o-mini",
        "llm_api_key": "offline",
        "s3_endpoint_url": "https://storage.example.test",
        "s3_access_key_id": "fixture-key",
        "s3_secret_access_key": "fixture-secret",
    }
    base.update(overrides)
    return Settings(**base)


async def test_storage_put_object_aborts_failed_multipart_and_cleans_corrupt_object(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    content = b'{"task": "hello", "needs_skill": false}\n'
    digest = hashlib.sha256(content).hexdigest()
    source = tmp_path / "dataset.jsonl"
    source.write_bytes(content)

    sdk = Mock(
        create_multipart_upload=Mock(return_value={"UploadId": "up-1"}),
        upload_part=Mock(
            side_effect=ClientError(
                {"Error": {"Code": "InternalError", "Message": "boom"}}, "UploadPart"
            )
        ),
        complete_multipart_upload=Mock(),
        abort_multipart_upload=Mock(),
        delete_object=Mock(),
        get_object=Mock(),
    )
    monkeypatch.setattr("fleet_rlm.storage.boto3.client", Mock(return_value=sdk))
    storage = ObjectStorage(_make_settings())

    # 1. upload_part failure must abort the multipart upload
    with pytest.raises(StorageError):
        await storage.put_object("files/test.jsonl", source)
    sdk.abort_multipart_upload.assert_called_once_with(
        Bucket=storage.bucket, Key="files/test.jsonl", UploadId="up-1"
    )
    sdk.delete_object.assert_not_called()

    # 2. complete_multipart_upload failure must also abort the multipart upload
    sdk.abort_multipart_upload.reset_mock()
    sdk.create_multipart_upload.return_value = {"UploadId": "up-2"}
    sdk.upload_part.side_effect = None
    sdk.upload_part.return_value = {"ETag": "etag-2"}
    sdk.complete_multipart_upload.side_effect = ClientError(
        {"Error": {"Code": "InternalError", "Message": "complete failed"}},
        "CompleteMultipartUpload",
    )
    with pytest.raises(StorageError):
        await storage.put_object("files/test2.jsonl", source)
    sdk.abort_multipart_upload.assert_called_once_with(
        Bucket=storage.bucket, Key="files/test2.jsonl", UploadId="up-2"
    )

    # 3. Integrity verification failure after completion deletes the corrupt object
    sdk.abort_multipart_upload.reset_mock()
    sdk.delete_object.reset_mock()
    sdk.create_multipart_upload.return_value = {"UploadId": "up-3"}
    sdk.complete_multipart_upload.side_effect = None
    sdk.get_object.return_value = {
        "Body": StreamingBody(BytesIO(b"x" * len(content)), len(content)),
        "ContentLength": len(content),
    }
    with pytest.raises(StorageIntegrityError):
        await storage.put_object("files/test3.jsonl", source)
    sdk.delete_object.assert_called_once_with(Bucket=storage.bucket, Key="files/test3.jsonl")

    # 4. Happy path succeeds cleanly
    sdk.delete_object.reset_mock()
    sdk.get_object.return_value = {
        "Body": StreamingBody(BytesIO(content), len(content)),
        "ContentLength": len(content),
    }
    assert await storage.put_object("files/ok.jsonl", source) == (
        digest,
        len(content),
    )


def test_secrets_are_removed_at_every_depth() -> None:
    nested = {
        "error": "failed with napi_1234567890abcdef and custom-token-xyz",
        "items": [
            {"url": "https://user:pw@host.test/a?token=abc123", "ok": True},
            ("xai-1234567890abcdef", 42),
        ],
    }
    scrubbed = scrub_secrets(nested, extra_secrets=["custom-token-xyz"])
    assert "napi_" not in scrubbed["error"]
    assert "custom-token-xyz" not in scrubbed["error"]
    assert "pw" not in scrubbed["items"][0]["url"]
    assert "abc123" not in scrubbed["items"][0]["url"]
    assert scrubbed["items"][0]["ok"] is True
    assert scrubbed["items"][1] == ("[REDACTED]", 42)


async def test_storage_checks_persisted_bytes_with_botocore_streaming_body(monkeypatch, tmp_path):
    content = b"verified workspace file"
    digest = hashlib.sha256(content).hexdigest()
    source = tmp_path / "source.txt"
    source.write_bytes(content)
    target = tmp_path / "target.txt"
    raw = BytesIO(content)
    body = StreamingBody(raw, len(content))
    sdk = Mock(
        create_multipart_upload=Mock(return_value={"UploadId": "fixture-upload"}),
        upload_part=Mock(return_value={"ETag": "fixture-etag"}),
        get_object=Mock(return_value={"Body": body, "ContentLength": len(content)}),
    )
    monkeypatch.setattr("fleet_rlm.storage.boto3.client", Mock(return_value=sdk))
    storage = ObjectStorage(
        Settings(
            _env_file=None,
            database_url="postgresql://localhost/unused",
            database_direct_url="postgresql://localhost/unused",
            daytona_api_key="offline",
            llm_model="openai/gpt-4o-mini",
            sub_llm_model="openai/gpt-4o-mini",
            llm_api_key="offline",
            s3_endpoint_url="https://storage.example.test",
            s3_access_key_id="fixture-key",
            s3_secret_access_key="fixture-secret",
        )
    )

    async def register(upload_id):
        assert upload_id == "fixture-upload"
        sdk.upload_part.assert_not_called()

    saved = await storage.put("object", source, register=register)
    assert saved == (digest, len(content))
    sdk.complete_multipart_upload.assert_called_once()
    assert raw.closed
    sdk.get_object.assert_called_once_with(Bucket=storage.bucket, Key="object")
    sdk.get_object.return_value["Body"] = StreamingBody(BytesIO(content), len(content))
    await storage.download("object", target, sha256=digest, size=len(content))
    assert target.read_bytes() == content

    changed = BytesIO(b"x" * len(content))
    sdk.get_object.return_value["Body"] = StreamingBody(changed, len(content))
    sdk.upload_part.reset_mock()
    with pytest.raises(StorageIntegrityError, match="hash"):
        await storage.put("object", source, register=register)
    assert changed.closed

    sdk.delete_object.assert_not_called()  # The registered session owns reclamation.
    sdk.upload_part.reset_mock()
    sdk.abort_multipart_upload.side_effect = RuntimeError("abort failed")
    with pytest.raises(RuntimeError, match="lease lost"):
        await storage.put(
            "object", source, register=AsyncMock(side_effect=RuntimeError("lease lost"))
        )
    sdk.upload_part.assert_not_called()
    sdk.abort_multipart_upload.assert_called_once()
    sdk.abort_multipart_upload.reset_mock(side_effect=True)

    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def slow_initiation(**_kwargs):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(timeout=5)
        return {"UploadId": "cancelled-upload"}

    sdk.create_multipart_upload.side_effect = slow_initiation
    sdk.upload_part.reset_mock()
    register_cancelled = AsyncMock()
    upload = asyncio.create_task(storage.put("object", source, register=register_cancelled))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        upload.cancel()
        await asyncio.sleep(0)
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await upload
    register_cancelled.assert_not_awaited()
    sdk.upload_part.assert_not_called()
    sdk.abort_multipart_upload.assert_called_once_with(
        Bucket=storage.bucket, Key="object", UploadId="cancelled-upload"
    )
