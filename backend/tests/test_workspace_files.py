"""Staging inputs into a sandbox and collecting artifacts from it."""

import hashlib
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from daytona.v2.filesystem import AsyncFileSystemService
from support.sandbox import LocalSandbox

from fleet_rlm.interpreter import SandboxStartupError, delete_sandbox_by_id, make_daytona_client
from fleet_rlm.workspace_files import (
    ArtifactPublicationLimit,
    ArtifactScanLimit,
    ArtifactSizeMismatch,
    WorkspaceBrowseLimit,
    collect_workspace_artifacts,
    download_workspace_file,
    list_new_artifacts,
    list_workspace_files,
    reconcile_managed_workspace,
    stage_verified_file,
    stage_workspace_bytes,
    verify_staged_files,
)


async def test_artifact_scan_budgets_include_unchanged_files_and_skipped_entries(
    tmp_path, monkeypatch, settings
):
    sandbox = LocalSandbox(tmp_path)
    root = tmp_path / "artifacts"
    nested = root / "nested"
    nested.mkdir(parents=True)
    (nested / "unchanged.txt").write_bytes(b"old")
    (nested / "changed.txt").write_bytes(b"new")
    (root / "link").symlink_to(nested, target_is_directory=True)
    monkeypatch.setattr("fleet_rlm.interpreter.WORKSPACE", str(tmp_path))
    monkeypatch.setattr("fleet_rlm.interpreter.ARTIFACTS", str(root))
    known = {"artifacts/nested/unchanged.txt": (hashlib.sha256(b"old").hexdigest(), 3)}

    settings = settings.model_copy(
        update={"artifact_scan_max_entries": 4, "artifact_scan_max_bytes": 6}
    )
    assert await list_new_artifacts(sandbox, known, settings=settings) == [
        {
            "path": str(nested / "changed.txt"),
            "sha256": hashlib.sha256(b"new").hexdigest(),
            "size_bytes": 3,
        }
    ]
    with pytest.raises(ArtifactScanLimit, match="3 entries"):
        await list_new_artifacts(
            sandbox, known, settings=settings.model_copy(update={"artifact_scan_max_entries": 3})
        )
    with pytest.raises(ArtifactScanLimit, match="5 bytes hashed"):
        await list_new_artifacts(
            sandbox, known, settings=settings.model_copy(update={"artifact_scan_max_bytes": 5})
        )


async def test_artifact_scan_bounds_directory_depth(tmp_path, monkeypatch, settings):
    sandbox = LocalSandbox(tmp_path)
    root = tmp_path / "artifacts"
    path = root.joinpath(*(["d"] * 64))
    path.mkdir(parents=True)
    monkeypatch.setattr("fleet_rlm.interpreter.ARTIFACTS", str(root))
    assert await list_new_artifacts(sandbox, {}, settings=settings) == []
    (path / "d").mkdir()
    with pytest.raises(ArtifactScanLimit, match="64 nested directories"):
        await list_new_artifacts(sandbox, {}, settings=settings)


async def test_list_new_artifacts_detects_overwrites(tmp_path, monkeypatch, settings):
    sandbox = LocalSandbox(tmp_path)
    root = tmp_path / "artifacts"
    root.mkdir()
    monkeypatch.setattr("fleet_rlm.interpreter.WORKSPACE", str(tmp_path))
    monkeypatch.setattr("fleet_rlm.interpreter.ARTIFACTS", str(root))

    unchanged = root / "unchanged.csv"
    unchanged.write_bytes(b"a,b\n1,2\n")
    overwritten = root / "overwritten.csv"
    overwritten.write_bytes(b"v1")
    same_size = root / "same_size.txt"
    same_size.write_bytes(b"aaaa")
    (root / "linked").symlink_to(unchanged)

    known_mapping = {
        "artifacts/unchanged.csv": (
            hashlib.sha256(b"a,b\n1,2\n").hexdigest(),
            len(b"a,b\n1,2\n"),
        ),
        "artifacts/overwritten.csv": (hashlib.sha256(b"v1").hexdigest(), 2),
        str(same_size): (hashlib.sha256(b"aaaa").hexdigest(), 4),
    }

    # The same size of manifest previously exceeded Linux's per-argument limit.
    known_mapping.update(
        {f"files/{index:04d}-{'x' * 246}.csv": ("a" * 64, 1) for index in range(410)}
    )
    assert await list_new_artifacts(sandbox, known_mapping, settings=settings) == []

    # Mutate two existing artifacts and create one brand-new artifact.
    overwritten.write_bytes(b"version-2-longer")
    same_size.write_bytes(b"bbbb")
    brand_new = root / "fresh.json"
    brand_new.write_bytes(b"{}")

    changed = await list_new_artifacts(sandbox, known_mapping, settings=settings)
    assert changed == [
        {
            "path": str(brand_new),
            "sha256": hashlib.sha256(b"{}").hexdigest(),
            "size_bytes": 2,
        },
        {
            "path": str(overwritten),
            "sha256": hashlib.sha256(b"version-2-longer").hexdigest(),
            "size_bytes": len(b"version-2-longer"),
        },
        {
            "path": str(same_size),
            "sha256": hashlib.sha256(b"bbbb").hexdigest(),
            "size_bytes": 4,
        },
    ]


async def test_daytona_v2_and_workspace_file_helpers(settings, tmp_path, monkeypatch):
    monkeypatch.setenv("DAYTONA_V2_API_URL", "https://daytona.invalid")
    async with make_daytona_client(settings) as client:
        assert hasattr(client, "v2")
    monkeypatch.delenv("DAYTONA_V2_API_URL", raising=False)
    async with make_daytona_client(settings) as client:
        assert hasattr(client, "v2")

    sandbox = SimpleNamespace(
        id="sb-1",
        process=SimpleNamespace(run=AsyncMock(return_value=SimpleNamespace(exit_code=0))),
        fs=SimpleNamespace(upload_file=AsyncMock(), download_file=AsyncMock()),
    )
    daytona = SimpleNamespace(v2=SimpleNamespace(delete=AsyncMock()))
    await delete_sandbox_by_id(daytona, "sb-1")
    daytona.v2.delete.assert_awaited_once_with("sb-1", timeout=30)

    source = tmp_path / "a.csv"
    source.write_bytes(b"abc")
    digest = hashlib.sha256(b"abc").hexdigest()
    path = "/tmp/fleet-project/a.csv"
    await stage_verified_file(sandbox, source, path, sha256=digest, size=3, timeout=30)
    sandbox.fs.upload_file.assert_awaited_once_with(source, path, atomic=True)
    (verify_contents,) = sandbox.process.run.await_args_list
    assert verify_contents.kwargs["argv"][-3:] == [path, digest, "3"]
    sandbox.process.run.return_value = SimpleNamespace(exit_code=1)
    with pytest.raises(SandboxStartupError, match="integrity"):
        await stage_verified_file(sandbox, source, path, sha256=digest, size=3, timeout=15)
    destination = tmp_path / "out.txt"
    await download_workspace_file(sandbox, "artifacts/out.txt", destination, timeout=20)
    sandbox.fs.download_file.assert_awaited_once_with("/workspace/artifacts/out.txt", destination)


@pytest.mark.parametrize("expected_size", [0, 2, 8])
async def test_artifact_download_cancels_growth_using_pinned_sdk(tmp_path, expected_size):
    seen = []

    async def chunks():
        for chunk in (b"ab", b"cd", b"ef", b"gh"):
            seen.append(chunk)
            yield chunk

    stream = SimpleNamespace(headers={}, iter_bytes=chunks, close=AsyncMock())
    transport = SimpleNamespace(open_stream=AsyncMock(return_value=stream))
    sandbox = SimpleNamespace(fs=AsyncFileSystemService(transport))
    destination = tmp_path / "artifact"
    destination.write_bytes(b"prior file")
    if expected_size < 8:
        with pytest.raises(ArtifactSizeMismatch):
            await download_workspace_file(
                sandbox, "artifacts/out.txt", destination, timeout=10, expected_size=expected_size
            )
        assert destination.read_bytes() == b"prior file"
        # The SDK may read ahead one chunk before observing cancellation.
        assert len(seen) <= expected_size // 2 + 2
    else:
        await download_workspace_file(
            sandbox, "artifacts/out.txt", destination, timeout=10, expected_size=expected_size
        )
        assert destination.read_bytes() == b"abcdefgh"
    assert list(tmp_path.iterdir()) == [destination]
    assert stream.close.await_count >= 1


async def test_stage_workspace_bytes_and_collect_workspace_artifacts(
    tmp_path, monkeypatch, settings
):
    sandbox = LocalSandbox(tmp_path)
    monkeypatch.setattr("fleet_rlm.interpreter.WORKSPACE", str(tmp_path))
    monkeypatch.setattr("fleet_rlm.interpreter.ARTIFACTS", str(tmp_path / "artifacts"))

    # Pre-populate stale files to verify reset_managed_workspace clears them.
    (tmp_path / "files").mkdir()
    (tmp_path / "artifacts").mkdir()
    (tmp_path / "files" / "stale.txt").write_bytes(b"stale")
    (tmp_path / "artifacts" / "old.txt").write_bytes(b"old")

    # Invalid paths and normalized duplicates are rejected before resetting workspace.
    for bad_files in (
        {"": b"x"},
        {"/etc/passwd": b"x"},
        {"../escape.txt": b"x"},
        {"files/../escape.txt": b"x"},
        {"files/": b"x"},
        {"files//double.csv": b"x"},
        {"files\\win.csv": b"x"},
        {"./dot.csv": b"x"},
        {"dup.csv": b"1", "files/dup.csv": b"2"},
    ):
        with pytest.raises(ValueError, match="workspace input path"):
            await stage_workspace_bytes(sandbox, bad_files, timeout=20)
    assert (tmp_path / "files" / "stale.txt").exists()

    csv_bytes = b"k,v\n1,2\n"
    txt_bytes = b"hello world"
    manifest = await stage_workspace_bytes(
        sandbox,
        {"files/nested/a.txt": txt_bytes, "b.csv": csv_bytes},
        timeout=20,
    )
    assert not (tmp_path / "files" / "stale.txt").exists()
    assert not (tmp_path / "artifacts" / "old.txt").exists()
    assert (tmp_path / "files" / "b.csv").read_bytes() == csv_bytes
    assert (tmp_path / "files" / "nested" / "a.txt").read_bytes() == txt_bytes
    assert manifest == [
        {
            "path": "files/b.csv",
            "kind": "input",
            "sha256": hashlib.sha256(csv_bytes).hexdigest(),
            "size_bytes": len(csv_bytes),
        },
        {
            "path": "files/nested/a.txt",
            "kind": "input",
            "sha256": hashlib.sha256(txt_bytes).hexdigest(),
            "size_bytes": len(txt_bytes),
        },
    ]

    expected = {entry["path"]: (entry["sha256"], entry["size_bytes"]) for entry in manifest}
    expected["files/missing.txt"] = (hashlib.sha256(b"missing").hexdigest(), 7)
    changed = tmp_path / "files" / "b.csv"
    changed.write_bytes(b"x" * len(csv_bytes))
    outside = tmp_path / "unmanaged"
    outside.mkdir()
    (outside / "keep").write_text("keep")
    link = tmp_path / "artifacts" / "linked"
    link.symlink_to(outside)
    retained = await reconcile_managed_workspace(sandbox, expected, timeout=20)
    assert retained == {"files/nested/a.txt"}
    assert not changed.exists()
    assert not link.is_symlink()
    assert (outside / "keep").read_text() == "keep"

    # Collect newly created artifacts; skip known unchanged, oversized, and symlink entries.
    artifacts_root = tmp_path / "artifacts"
    existing = artifacts_root / "existing.txt"
    existing.write_bytes(b"v1")
    report = artifacts_root / "report.json"
    report.write_bytes(b'{"ok": true}')
    nested = artifacts_root / "sub" / "chart.svg"
    nested.parent.mkdir()
    nested.write_bytes(b"<svg/>")
    oversized = artifacts_root / "huge.bin"
    oversized.write_bytes(b"x" * 64)
    (artifacts_root / "linked.json").symlink_to(report)

    known_files = {
        "artifacts/existing.txt": (hashlib.sha256(b"v1").hexdigest(), 2),
        "files/b.csv": (hashlib.sha256(csv_bytes).hexdigest(), len(csv_bytes)),
    }
    with pytest.raises(ArtifactScanLimit, match="6 bytes hashed"):
        await collect_workspace_artifacts(
            sandbox,
            known_files,
            settings=settings.model_copy(update={"artifact_scan_max_bytes": 6}),
        )
    # Even artifacts omitted from verifier memory count against the publication budget.
    for field in ("artifact_max_files", "artifact_max_file_bytes", "artifact_max_total_bytes"):
        with pytest.raises(ArtifactPublicationLimit):
            await collect_workspace_artifacts(
                sandbox, known_files, settings=settings.model_copy(update={field: 1}), max_bytes=32
            )
    collected = await collect_workspace_artifacts(
        sandbox, known_files, settings=settings, max_bytes=32
    )
    assert collected == {
        "artifacts/report.json": b'{"ok": true}',
        "artifacts/sub/chart.svg": b"<svg/>",
    }

    # Overwriting a known artifact causes it to be collected on the next scan.
    existing.write_bytes(b"v2-updated")
    collected_after_update = await collect_workspace_artifacts(
        sandbox, known_files, settings=settings, max_bytes=32
    )
    assert collected_after_update["artifacts/existing.txt"] == b"v2-updated"

    # Daytona reports a file it can't write instead of raising.
    sandbox.write_many = AsyncMock(return_value=SimpleNamespace(errors=("b.csv: disk full",)))
    with pytest.raises(SandboxStartupError, match="write every file"):
        await stage_workspace_bytes(sandbox, {"b.csv": csv_bytes}, timeout=20)

    # Staging empty dict resets /workspace and returns [].
    assert await stage_workspace_bytes(sandbox, {}, timeout=20) == []
    assert list((tmp_path / "files").iterdir()) == []
    assert list((tmp_path / "artifacts").iterdir()) == []


async def test_verify_staged_files_rejects_tampered_symlink_fifo_and_size_mismatch(tmp_path):
    sandbox = LocalSandbox(tmp_path)
    content = b"col\n42\n"
    good = (hashlib.sha256(content).hexdigest(), len(content))
    # More than one batch, so a bad file must be found wherever it is.
    files = {str(tmp_path / f"{index}.csv"): good for index in range(201)}
    for path in files:
        Path(path).write_bytes(content)
    await verify_staged_files(sandbox, files, timeout=10)

    first, last = Path(next(iter(files))), Path(list(files)[-1])

    async def rejected(expected=files):
        with pytest.raises(SandboxStartupError, match="integrity"):
            await verify_staged_files(sandbox, expected, timeout=10)

    for regular in (first, last):
        # Modified bytes with identical length fail SHA-256 verification.
        regular.write_bytes(b"col\n99\n")
        await rejected()

        # Size mismatch fails before hashing.
        regular.write_bytes(content + b"extra")
        await rejected()

        # Symlink to a valid regular file is refused by O_NOFOLLOW.
        regular.unlink()
        regular.symlink_to(tmp_path / "1.csv")
        await rejected()

        regular.unlink()
        await rejected()
        regular.write_bytes(content)

    # FIFO is refused immediately by O_NONBLOCK + S_ISREG without blocking.
    fifo = tmp_path / "pipe.csv"
    os.mkfifo(fifo)
    await rejected({str(fifo): (good[0], 0)})
    await verify_staged_files(sandbox, files, timeout=10)


async def test_list_workspace_files_prunes_git_artifacts_symlinks_and_enforces_limit(
    tmp_path, monkeypatch
):
    from daytona.v2 import BadRequestError

    workspace = tmp_path / "workspace"
    (workspace / ".git" / "objects").mkdir(parents=True)
    (workspace / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (workspace / "artifacts").mkdir()
    (workspace / "artifacts" / "out.txt").write_text("artifact")
    (workspace / "repo" / "sub").mkdir(parents=True)
    (workspace / "repo" / ".git").write_text("gitdir: ../.git/modules/repo\n")
    (workspace / "repo" / "sub" / "main.py").write_text("print(1)\n")
    (workspace / "top.txt").write_text("top")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret")
    (workspace / "linked-dir").symlink_to(outside, target_is_directory=True)
    (workspace / "linked-file.txt").symlink_to(outside / "secret.txt")

    sandbox = LocalSandbox(workspace)
    monkeypatch.setattr("fleet_rlm.interpreter.WORKSPACE", str(workspace))
    listed = await list_workspace_files(sandbox, timeout=10)
    assert [entry["path"] for entry in listed] == ["repo/sub/main.py", "top.txt"]
    assert all(entry["revision"] for entry in listed)

    overflow = SimpleNamespace(
        fs=SimpleNamespace(
            list=AsyncMock(
                side_effect=BadRequestError(
                    "listing exceeded 10000 entry limit", status_code=400, code="BAD_REQUEST"
                )
            )
        )
    )
    with pytest.raises(WorkspaceBrowseLimit, match="5,000 files"):
        await list_workspace_files(overflow, timeout=10)

    # Nested .git overflow falls back to depth-1 BFS skipping .git, and transient NotFoundError
    # on a removed sibling directory preserves the rest of the listing.
    from daytona.v2 import NotFoundError

    (workspace / "vanished").mkdir()
    real_list = sandbox.fs.list

    async def flaky_list(path: str, *, depth: int | None = None):
        if path == str(workspace / "vanished"):
            raise NotFoundError("vanished", status_code=404, code="NOT_FOUND")
        if path == str(workspace / "repo") and depth == 31:
            raise BadRequestError(
                "listing exceeded 10000 entry limit", status_code=400, code="BAD_REQUEST"
            )
        return await real_list(path, depth=depth)

    flaky_sandbox = SimpleNamespace(fs=SimpleNamespace(list=flaky_list))
    recovered = await list_workspace_files(flaky_sandbox, timeout=10)
    assert [entry["path"] for entry in recovered] == ["repo/sub/main.py", "top.txt"]
