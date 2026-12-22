"""Tests for storage.py multipart uploads and dataset validation."""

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
from fleet_rlm.datasets import (
    DatasetValidationError,
    same_db_endpoint,
    validate_and_summarize_jsonl,
)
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
        await storage.put_object("optimizations/datasets/test.jsonl", source)
    sdk.abort_multipart_upload.assert_called_once_with(
        Bucket=storage.bucket, Key="optimizations/datasets/test.jsonl", UploadId="up-1"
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
        await storage.put_object("optimizations/datasets/test2.jsonl", source)
    sdk.abort_multipart_upload.assert_called_once_with(
        Bucket=storage.bucket, Key="optimizations/datasets/test2.jsonl", UploadId="up-2"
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
        await storage.put_object("optimizations/datasets/test3.jsonl", source)
    sdk.delete_object.assert_called_once_with(
        Bucket=storage.bucket, Key="optimizations/datasets/test3.jsonl"
    )

    # 4. Happy path succeeds cleanly
    sdk.delete_object.reset_mock()
    sdk.get_object.return_value = {
        "Body": StreamingBody(BytesIO(content), len(content)),
        "ContentLength": len(content),
    }
    assert await storage.put_object("optimizations/datasets/ok.jsonl", source) == (
        digest,
        len(content),
    )


def test_opt_datasets_validation_secret_scan_scrub_and_endpoint_normalization() -> None:
    # Endpoint normalization (default port 5432 + trailing '.')
    assert same_db_endpoint(
        "postgresql://u:p@ep-abc.neon.tech./neondb",
        "postgresql+psycopg://other:pw@EP-ABC.NEON.TECH:5432/neondb/",
    )
    assert not same_db_endpoint(
        "postgresql://u:p@ep-abc.neon.tech:5433/neondb",
        "postgresql://u:p@ep-abc.neon.tech/neondb",
    )
    settings = _make_settings(database_url="postgresql://u:p@primary-host.neon.tech/neondb")
    assert same_db_endpoint("postgresql://u:p@PRIMARY-HOST.NEON.TECH.:5432/neondb", settings)

    # Expanded secret scanning and recursive scrubbing
    secret_samples = [
        "napi_1234567890abcdef",
        "AKIAIOSFODNN7EXAMPLE",
        "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n-----END RSA PRIVATE KEY-----",
        "https://alice:supersecret@proxy.example.com/path",
        "xai-abcdef1234567890",
        "gsk_1234567890abcdefghij",
        "https://api.example.com/v1?api_key=my_secret_token_99",
    ]
    for sample in secret_samples:
        bad_jsonl = (
            f'{{"task": "{sample.replace(chr(10), " ")}", "worth_saving": false}}\n'
            '{"task": "second row", "worth_saving": true}\n'
        ).encode()
        with pytest.raises(DatasetValidationError, match="credentials or API keys"):
            validate_and_summarize_jsonl(bad_jsonl, "memory")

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

    # Minimum row counts: 2 for skills/memory, 3 for rlm
    with pytest.raises(DatasetValidationError, match="at least 2"):
        validate_and_summarize_jsonl(b'{"task": "only one", "worth_saving": false}\n', "memory")
    with pytest.raises(DatasetValidationError, match="at least 3"):
        validate_and_summarize_jsonl(
            b'{"task": "t1", "answer": "a1"}\n{"task": "t2", "answer": "a2"}\n',
            "rlm",
        )

    # RLM schema rejects expected_answer without answer or valid verifier, and checks skill_names
    with pytest.raises(DatasetValidationError, match="answer"):
        validate_and_summarize_jsonl(
            b'{"task": "t1", "expected_answer": "42"}\n'
            b'{"task": "t2", "answer": "ok"}\n'
            b'{"task": "t3", "answer": "ok"}\n',
            "rlm",
        )
    with pytest.raises(DatasetValidationError, match="unknown skill"):
        validate_and_summarize_jsonl(
            b'{"task": "t1", "answer": "a", "skill_names": ["missing-skill"]}\n'
            b'{"task": "t2", "answer": "b"}\n'
            b'{"task": "t3", "answer": "c"}\n',
            "rlm",
            skill_names={"data-analysis": ("data-analysis", None)},
        )

    # Memory validates existing_memories structure
    with pytest.raises(DatasetValidationError, match="existing_memories"):
        validate_and_summarize_jsonl(
            b'{"task": "t1", "worth_saving": true, "existing_memories": [{"scope": "bad"}]}\n'
            b'{"task": "t2", "worth_saving": false}\n',
            "memory",
        )

    # Split/lineage leakage check
    with pytest.raises(DatasetValidationError, match="leaks across multiple dataset splits"):
        validate_and_summarize_jsonl(
            b'{"task": "t1", "worth_saving": true, "split": "train", "lineage": "grp1"}\n'
            b'{"task": "t2", "worth_saving": false, "split": "holdout", "lineage": "grp1"}\n',
            "memory",
        )

    # Built-in eval datasets all pass canonical validation
    eval_dir = Path(__file__).resolve().parents[1] / "eval_datasets"
    for target, filename in (
        ("skills", "skills.jsonl"),
        ("memory", "memory.jsonl"),
        ("rlm", "rlm.jsonl"),
    ):
        raw = (eval_dir / filename).read_bytes()
        rows, summary = validate_and_summarize_jsonl(raw, target, strict_secrets=False)  # type: ignore[arg-type]
        assert len(rows) == summary["row_count"]
        assert len(rows) >= (3 if target == "rlm" else 2)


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
