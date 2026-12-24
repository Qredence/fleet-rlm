"""Tests for storage.py uploads, deletions and secret removal."""

from __future__ import annotations

import asyncio
import hashlib
import threading
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError
from botocore.response import StreamingBody

from fleet_rlm.config import Settings, scrub_secrets
from fleet_rlm.storage import (
    ObjectStorage,
    StorageError,
    StorageIntegrityError,
)

CONTENT = b"verified workspace file"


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


def _sdk(content: bytes) -> Mock:
    """A client that serves these bytes, afresh for every read."""

    def read(**_target: str) -> dict[str, Any]:
        return {
            "Body": StreamingBody(BytesIO(content), len(content)),
            "ContentLength": len(content),
        }

    return Mock(get_object=Mock(side_effect=read), delete_objects=Mock(return_value={}))


@pytest.fixture
def saved(tmp_path: Path) -> SimpleNamespace:
    path = tmp_path / "source.txt"
    path.write_bytes(CONTENT)
    digest = hashlib.sha256(CONTENT).hexdigest()
    return SimpleNamespace(path=path, expected={"sha256": digest, "size": len(CONTENT)})


async def test_an_upload_is_read_back_before_it_counts(monkeypatch, saved, tmp_path) -> None:
    sdk = _sdk(CONTENT)
    monkeypatch.setattr("fleet_rlm.storage.boto3.client", Mock(return_value=sdk))
    storage = ObjectStorage(_make_settings())

    await storage.put("object", saved.path, **saved.expected)
    assert sdk.put_object.call_args.kwargs["Key"] == "object"
    sdk.get_object.assert_called_once_with(Bucket=storage.bucket, Key="object")
    await storage.download("object", tmp_path / "copy.txt", **saved.expected)
    assert (tmp_path / "copy.txt").read_bytes() == CONTENT

    for changed, reason in ((b"x" * len(CONTENT), "hash"), (CONTENT + b"!", "size")):
        sdk.get_object.side_effect = _sdk(changed).get_object.side_effect
        with pytest.raises(StorageIntegrityError, match=reason):
            await storage.put("object", saved.path, **saved.expected)

    sdk.put_object.side_effect = ClientError(
        {"Error": {"Code": "InternalError", "Message": "boom"}}, "PutObject"
    )
    with pytest.raises(StorageError):
        await storage.put("object", saved.path, **saved.expected)


async def test_a_cancelled_upload_waits_for_the_client(monkeypatch, saved) -> None:
    """The client reads the caller's temporary file from a thread that cannot be stopped."""
    sdk = _sdk(CONTENT)
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()

    def slow_upload(**_request: Any) -> None:
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(timeout=10)

    sdk.put_object.side_effect = slow_upload
    monkeypatch.setattr("fleet_rlm.storage.boto3.client", Mock(return_value=sdk))
    upload = asyncio.create_task(
        ObjectStorage(_make_settings()).put("object", saved.path, **saved.expected)
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        upload.cancel()
        await asyncio.sleep(0.05)
        assert not upload.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await upload
    sdk.get_object.assert_called_once()


async def test_a_partial_deletion_is_an_error(monkeypatch) -> None:
    sdk = _sdk(b"")
    monkeypatch.setattr("fleet_rlm.storage.boto3.client", Mock(return_value=sdk))
    storage = ObjectStorage(_make_settings())
    await storage.delete(["a", "b"])
    sdk.delete_objects.assert_called_once_with(
        Bucket=storage.bucket, Delete={"Objects": [{"Key": "a"}, {"Key": "b"}], "Quiet": True}
    )
    sdk.delete_objects.return_value = {"Errors": [{"Key": "b"}]}
    with pytest.raises(StorageError, match="could not be deleted"):
        await storage.delete(["a", "b"])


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
