"""Uploading, browsing and downloading session files."""

import asyncio
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from support.api import OfflineStorage
from support.sandbox import LocalSandbox

from fleet_rlm import (
    interpreter,
)
from fleet_rlm.storage import (
    StorageError,
    StorageObjectMissing,
)


@pytest.mark.parametrize("name", ["../outside.csv", r"..\outside.csv", "/absolute.csv", "C:one"])
async def test_upload_rejects_unsafe_names(offline, name):
    response = await offline.client.post(f"{offline.base}/files", files={"file": (name, b"x")})
    assert response.status_code == 400
    offline.daytona.v2.get.assert_not_awaited()
    offline.storage.put.assert_not_awaited()


async def test_download_requires_a_safe_registered_path(offline):
    path = f"{offline.base}/files"
    response = await offline.client.get(f"{path}/artifacts/%2e%2e/secret")
    assert response.status_code == 400
    response = await offline.client.get(f"{path}/artifacts/report.txt")
    assert response.status_code == 404
    offline.daytona.v2.get.assert_not_awaited()

    file_path = "artifacts/report 1.txt"
    record = offline.storage.seed(offline.store, file_path, b"report")
    response = await offline.client.get(f"{path}/artifacts/report%201.txt")
    assert response.content == b"report"
    assert response.headers["content-disposition"] == "attachment; filename*=UTF-8''report%201.txt"
    assert offline.storage.download.await_args.args[0] == record.object_key
    response = await offline.client.get(
        f"{path}/artifacts/report%201.txt", headers={"Range": "bytes=100-199"}
    )
    assert response.status_code == 416
    assert not offline.storage.download.await_args.args[1].exists()
    offline.daytona.v2.get.assert_not_awaited()


@pytest.mark.parametrize(
    ("error", "expected", "detail"),
    [
        (StorageObjectMissing("missing"), 404, "File not found"),
        (StorageError("unavailable"), 503, "Workspace storage unavailable"),
    ],
)
async def test_download_handles_object_storage_errors(offline, error, expected, detail):
    offline.storage.seed(offline.store, "artifacts/report.txt", b"report")
    offline.storage.download.side_effect = error
    response = await offline.client.get(f"{offline.base}/files/artifacts/report.txt")
    assert response.status_code == expected and response.json()["detail"] == detail
    offline.daytona.v2.get.assert_not_awaited()


async def test_download_reloads_metadata_if_replacement_reclaims_selected_object(offline):
    path = "artifacts/report.txt"
    old = offline.storage.seed(offline.store, path, b"old")

    async def race(key, local, **metadata):
        if key == old.object_key:
            offline.store.files.pop((offline.store.session_id, path))
            offline.storage.seed(offline.store, path, b"new")
            offline.storage.objects.pop(key)
        await OfflineStorage.download(offline.storage, key, local, **metadata)

    offline.storage.download.side_effect = race
    result = await offline.client.get(f"{offline.base}/files/{path}")
    assert result.status_code == 200 and result.content == b"new"
    assert offline.storage.download.await_count == 2


async def test_workspace_browses_checkout_and_skips_symlinks(offline, monkeypatch, tmp_path):
    workspace = tmp_path / "workspace"
    checkout = workspace / "repo"
    checkout.mkdir(parents=True)
    (checkout / "README.md").write_text("# Example checkout")
    (workspace / "artifacts").mkdir()
    (workspace / "artifacts" / "report.md").write_text("# Report")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "private.txt").write_text("outside the workspace")
    (checkout / "link").symlink_to(outside, target_is_directory=True)
    (checkout / "alias.txt").symlink_to(outside / "private.txt")
    monkeypatch.setattr(interpreter, "WORKSPACE", str(workspace))

    async def run(*, argv, timeout, execution_timeout):
        result = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, *argv[1:]],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return SimpleNamespace(exit_code=result.returncode, stdout=result.stdout)

    offline.sandbox.fs = LocalSandbox(workspace)
    offline.sandbox.process = SimpleNamespace(run=run)
    route = f"{offline.base}/workspace"
    response = await offline.client.get(route)
    assert response.status_code == 200
    assert [entry["path"] for entry in response.json()] == ["repo/README.md"]
    assert (await offline.client.get(f"{route}/repo/README.md")).content == b"# Example checkout"
    assert (await offline.client.get(f"{route}/repo/link/private.txt")).status_code == 404
    assert (await offline.client.get(f"{route}/repo/alias.txt")).status_code == 404
    assert (await offline.client.get(f"{route}/repo/%2e%2e/outside")).status_code == 400

    # A listing timeout degrades gracefully to committed session files instead of HTTP 500.
    offline.sandbox.fs = SimpleNamespace(list=AsyncMock(side_effect=TimeoutError()))
    timed_out = await offline.client.get(route)
    assert timed_out.status_code == 200
    assert timed_out.json() == []
