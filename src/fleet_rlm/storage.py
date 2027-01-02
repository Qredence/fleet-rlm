"""Host-only storage for workspace files."""

import asyncio
import hashlib
from collections.abc import Callable
from contextlib import closing, suppress
from pathlib import Path
from typing import BinaryIO

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from fleet_rlm.config import Settings


class StorageError(RuntimeError):
    """A workspace object could not be read or written."""


class StorageObjectMissing(StorageError):
    """The object named by the current file record no longer exists."""


class StorageIntegrityError(StorageError):
    """The returned bytes differ from the committed file record."""


async def _transfer(operation: Callable[[], None]) -> None:
    task = asyncio.create_task(asyncio.to_thread(operation))
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        # The SDK uses blocking I/O. Keep the caller's temporary file alive until
        # the request settles, even when the HTTP client has disconnected.
        settlement = asyncio.gather(task, return_exceptions=True)
        while not settlement.done():
            with suppress(asyncio.CancelledError):
                await asyncio.shield(settlement)
        raise
    except ClientError as error:
        if error.response["Error"]["Code"] in {"404", "NoSuchKey", "NotFound"}:
            raise StorageObjectMissing("Workspace object not found") from error
        raise StorageError("Workspace storage request failed") from error
    except BotoCoreError as error:
        raise StorageError("Workspace storage request failed") from error


class ObjectStorage:
    def __init__(self, settings: Settings) -> None:
        if (
            not settings.s3_endpoint_url
            or not settings.s3_access_key_id
            or not settings.s3_secret_access_key
        ):
            raise ValueError("Configure the Neon Object Storage endpoint and credentials")
        self.bucket = settings.s3_bucket
        self._client = boto3.client(
            "s3",
            endpoint_url=settings.s3_endpoint_url,
            region_name=settings.s3_region,
            aws_access_key_id=settings.s3_access_key_id.get_secret_value(),
            aws_secret_access_key=settings.s3_secret_access_key.get_secret_value(),
            config=Config(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
                connect_timeout=10,
                read_timeout=30,
                retries={"mode": "standard", "total_max_attempts": 4},
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
            ),
        )

    def close(self) -> None:
        self._client.close()

    def check_bucket(self) -> None:
        """Raise unless the configured bucket is reachable with these credentials."""
        self._client.head_bucket(Bucket=self.bucket)

    async def put(self, key: str, path: Path, *, sha256: str, size: int) -> None:
        """Upload a file, then read it back to check that storage holds the same bytes."""

        def write() -> None:
            with path.open("rb") as body:
                self._client.put_object(Bucket=self.bucket, Key=key, Body=body, ContentLength=size)
            self._read_verified(key, sha256=sha256, size=size)

        await _transfer(write)

    async def download(self, key: str, path: Path, *, sha256: str, size: int) -> None:
        def read() -> None:
            with path.open("wb") as output:
                self._read_verified(key, sha256=sha256, size=size, output=output)

        await _transfer(read)

    def _read_verified(
        self, key: str, *, sha256: str, size: int, output: BinaryIO | None = None
    ) -> None:
        item = self._client.get_object(Bucket=self.bucket, Key=key)
        with closing(item["Body"]) as body:
            if item["ContentLength"] != size:
                raise StorageIntegrityError("Workspace object size does not match its record")
            digest = hashlib.sha256()
            length = 0
            for chunk in body.iter_chunks(chunk_size=1024 * 1024):
                digest.update(chunk)
                length += len(chunk)
                if output is not None:
                    output.write(chunk)
            if length != size or digest.hexdigest() != sha256:
                raise StorageIntegrityError("Workspace object hash does not match its record")

    async def delete(self, keys: list[str]) -> None:
        def delete() -> None:
            result = self._client.delete_objects(
                Bucket=self.bucket,
                Delete={"Objects": [{"Key": key} for key in keys], "Quiet": True},
            )
            if result.get("Errors"):
                raise StorageError("Some workspace objects could not be deleted")

        await _transfer(delete)
