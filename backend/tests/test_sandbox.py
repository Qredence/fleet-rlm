"""Creating, reusing and deleting Daytona sandboxes."""

import asyncio
import json
import sys
from importlib.metadata import version as installed_version
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from daytona.v2 import Resources
from daytona.v2.errors import QueueTimeoutError, SandboxTerminalStateError
from pydantic import ValidationError
from support.sandbox import LocalSandbox

from fleet_rlm.interpreter import (
    DaytonaError,
    NotFoundError,
    NotSupportedError,
    SandboxStartupError,
    StaleImageError,
    allocate_session_sandbox,
    delete_pending_sandbox,
    ephemeral_sandbox,
    make_daytona_client,
    prepare_sandbox,
    retire_session_sandbox,
    reusable_session_sandbox,
)


async def test_provisioning_and_reuse(settings, tmp_path):
    sandbox = LocalSandbox(tmp_path)
    sandbox.process = SimpleNamespace(run=AsyncMock(return_value=SimpleNamespace(exit_code=0)))
    daytona = SimpleNamespace(
        v2=SimpleNamespace(
            create=AsyncMock(return_value=sandbox),
            get=AsyncMock(return_value=sandbox),
            find_by_name=AsyncMock(return_value=[sandbox]),
            delete=AsyncMock(),
        )
    )
    name = f"fleet-{uuid4().hex}"
    assert await allocate_session_sandbox(daytona, settings, name) is sandbox
    await prepare_sandbox(sandbox)
    create = daytona.v2.create
    assert create.call_args.args == (settings.daytona_image,)
    args = create.call_args.kwargs
    assert "env" not in args and "volumes" not in args
    assert args["network_policy"] == {"block_all": True, "allow_domains": []}
    assert args["lifecycle_policy"]["on_idle_timeout"] == "delete"
    assert args["resources"] == Resources(
        cpu=1.0,
        cpu_max=1.0,
        memory_mib=2048,
        memory_max_mib=2048,
        disk_mib=10240,
        disk_max_mib=10240,
    )
    assert args["labels"] == {"fleet-runtime": "v2", "fleet-dspy": installed_version("dspy")}
    sandbox.refresh_data.reset_mock()
    # Matching fleet-dspy label fast-paths started sandboxes with 0 refresh_data and 0 process.run.
    assert await reusable_session_sandbox(daytona, sandbox.id) is sandbox
    sandbox.refresh_data.assert_not_awaited()
    sandbox.process.run.assert_awaited_once()
    daytona.v2.get.reset_mock()
    assert await allocate_session_sandbox(daytona, settings, name, recovering=True) is sandbox
    create.assert_awaited_once()
    daytona.v2.find_by_name.assert_awaited_once_with(name, region=settings.daytona_region)
    daytona.v2.get.assert_awaited_once_with(sandbox.id)
    sandbox.wait.assert_not_awaited()
    sandbox.process.run.reset_mock()
    # Unlabeled or mismatched started sandboxes immediately retire without spawning a probe process.
    for stale_labels in (None, {"fleet-runtime": "v2", "fleet-dspy": "3.5.0"}):
        daytona.v2.delete.reset_mock()
        sandbox.labels = stale_labels
        assert await reusable_session_sandbox(daytona, sandbox.id) is None
        daytona.v2.delete.assert_awaited_once_with(sandbox.id, timeout=30)
        sandbox.process.run.assert_not_awaited()
    daytona.v2.delete.reset_mock()
    sandbox.labels = None
    sandbox.state = "starting"
    sandbox.refresh_data.side_effect = lambda: setattr(sandbox, "state", "started")
    assert await reusable_session_sandbox(daytona, sandbox.id) is sandbox
    sandbox.wait.assert_awaited_once_with(until="started", timeout=110)
    sandbox.process.run.assert_awaited_once()
    sandbox.process.run.return_value = SimpleNamespace(exit_code=42)
    assert await reusable_session_sandbox(daytona, sandbox.id) is None
    daytona.v2.delete.assert_awaited_once_with(sandbox.id, timeout=30)
    daytona.v2.delete.reset_mock()
    for state in ("destroying", "destroyed"):
        sandbox.state = state
        assert await reusable_session_sandbox(daytona, sandbox.id) is None
        daytona.v2.delete.assert_not_awaited()
    sandbox.state = "error"
    assert await reusable_session_sandbox(daytona, sandbox.id) is None
    daytona.v2.delete.assert_awaited_once_with(sandbox.id, timeout=30)


async def test_reusable_session_sandbox_skips_delete_for_gone_vms_and_discards_broken_ones(
    settings, tmp_path
):
    sandbox = LocalSandbox(tmp_path)
    daytona = SimpleNamespace(
        v2=SimpleNamespace(
            get=AsyncMock(return_value=sandbox),
            delete=AsyncMock(side_effect=DaytonaError("delete timed out")),
        )
    )

    # Dying or already-deleted VMs during wait skip discard_sandbox (no 30s delete stall).
    for wait_error in (
        SandboxTerminalStateError(sandbox.id, "destroying", operation="wait"),
        SandboxTerminalStateError(sandbox.id, "destroyed", operation="wait"),
        NotFoundError("Gone"),
    ):
        daytona.v2.delete.reset_mock()
        sandbox.state = "starting"
        sandbox.labels = None
        sandbox.wait = AsyncMock(side_effect=wait_error)
        assert await reusable_session_sandbox(daytona, sandbox.id) is None
        daytona.v2.delete.assert_not_awaited()

    # An errored VM during wait is discarded (and delete timeouts still allow a fresh workspace).
    daytona.v2.delete.reset_mock()
    sandbox.state = "starting"
    sandbox.labels = None
    sandbox.wait = AsyncMock(
        side_effect=SandboxTerminalStateError(sandbox.id, "error", operation="wait")
    )
    assert await reusable_session_sandbox(daytona, sandbox.id) is None
    daytona.v2.delete.assert_awaited_once_with(sandbox.id, timeout=30)

    # A stale image probe (exit code 42 -> StaleImageError) on a starting VM discards the VM.
    daytona.v2.delete.reset_mock()
    sandbox.state = "starting"
    sandbox.labels = None
    sandbox.wait = AsyncMock()
    sandbox.refresh_data = AsyncMock(side_effect=lambda: setattr(sandbox, "state", "started"))
    sandbox.process = SimpleNamespace(run=AsyncMock(return_value=SimpleNamespace(exit_code=42)))
    assert await reusable_session_sandbox(daytona, sandbox.id) is None
    daytona.v2.delete.assert_awaited_once_with(sandbox.id, timeout=30)

    # A stale or unlabeled started VM whose teardown times out still allows a fresh workspace.
    for labels in (None, {"fleet-dspy": "3.5.0"}):
        daytona.v2.delete.reset_mock()
        sandbox.state = "started"
        sandbox.labels = labels
        assert await reusable_session_sandbox(daytona, sandbox.id) is None
        daytona.v2.delete.assert_awaited_once_with(sandbox.id, timeout=30)


async def test_retire_session_sandbox_skips_deleting_and_guards_live_failures(tmp_path):
    sandbox = LocalSandbox(tmp_path)
    sandbox.state = "destroying"
    daytona = SimpleNamespace(
        v2=SimpleNamespace(
            get=AsyncMock(return_value=sandbox),
            delete=AsyncMock(),
        )
    )
    await retire_session_sandbox(daytona, sandbox.id)
    daytona.v2.delete.assert_not_awaited()

    # If delete times out waiting for destroyed, accept once Daytona confirms deleting.
    started = LocalSandbox(tmp_path)
    started.state = "started"
    deleting = LocalSandbox(tmp_path)
    deleting.state = "destroying"
    daytona.v2.get = AsyncMock(side_effect=[started, deleting])
    daytona.v2.delete = AsyncMock(side_effect=DaytonaError("wait timed out"))
    await retire_session_sandbox(daytona, started.id)
    daytona.v2.delete.assert_awaited_once_with(started.id, timeout=30)

    # If delete failed and the VM is still running, propagate so callers refuse to leak it.
    daytona.v2.get = AsyncMock(side_effect=[started, started])
    with pytest.raises(DaytonaError, match="wait timed out"):
        await retire_session_sandbox(daytona, started.id)


async def test_prepare_sandbox_missing_dspy_raises_stale_and_provision_cleans_up(
    settings, tmp_path
):
    sandbox = LocalSandbox(tmp_path)

    async def run_missing_dspy(*, argv, timeout, execution_timeout):
        assert argv[:3] == ["python", "-I", "-c"]
        harness = (
            "import importlib.metadata, sys\n"
            "def _missing(pkg):\n"
            "    raise importlib.metadata.PackageNotFoundError(pkg)\n"
            "importlib.metadata.version = _missing\n"
            f"sys.argv = ['probe', {argv[4]!r}, {str(tmp_path / 'files')!r}, "
            f"{str(tmp_path / 'artifacts')!r}]\n"
            f"exec(compile({argv[3]!r}, '<probe>', 'exec'))\n"
        )
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-c", harness, stdout=asyncio.subprocess.PIPE
        )
        stdout, _ = await process.communicate()
        return SimpleNamespace(exit_code=process.returncode, stdout=stdout.decode())

    sandbox.process = SimpleNamespace(run=run_missing_dspy)
    with pytest.raises(StaleImageError, match="host DSPy version"):
        await prepare_sandbox(sandbox)

    daytona = SimpleNamespace(
        v2=SimpleNamespace(
            create=AsyncMock(return_value=sandbox),
            delete=AsyncMock(),
            find_by_name=AsyncMock(return_value=[]),
        )
    )
    with pytest.raises(StaleImageError, match="host DSPy version"):
        async with ephemeral_sandbox(daytona, settings):
            pytest.fail("a stale image must not yield")
    daytona.v2.delete.assert_awaited_once_with(sandbox.id, timeout=30)


async def test_pending_daytona_error_releases_name_before_retry(settings):
    indexed = SimpleNamespace(id="old-id", state="started")
    broken = SimpleNamespace(id=indexed.id, state="error")
    replacement = SimpleNamespace(id="new-id", state="starting")
    delete = AsyncMock()

    async def create(_image, *, name, **kwargs):
        delete.assert_awaited_once_with(broken.id, timeout=30)
        assert name == "fleet-pending"
        return replacement

    daytona = SimpleNamespace(
        v2=SimpleNamespace(
            find_by_name=AsyncMock(return_value=(indexed,)),
            get=AsyncMock(return_value=broken),
            delete=delete,
            create=create,
        )
    )
    recovered = await allocate_session_sandbox(daytona, settings, "fleet-pending", recovering=True)
    assert recovered is replacement


async def test_pending_daytona_search_uses_authoritative_sandbox_state(settings):
    indexed = SimpleNamespace(id="same-id", state="error")
    running = SimpleNamespace(id=indexed.id, state="started")
    daytona = SimpleNamespace(
        v2=SimpleNamespace(
            find_by_name=AsyncMock(return_value=(indexed,)),
            get=AsyncMock(return_value=running),
            delete=AsyncMock(),
            create=AsyncMock(),
        )
    )
    recovered = await allocate_session_sandbox(daytona, settings, "fleet-pending", recovering=True)
    assert recovered is running
    daytona.v2.delete.assert_not_awaited()
    daytona.v2.create.assert_not_awaited()


async def test_pending_daytona_search_stale_id_replays_named_create(settings):
    stale = SimpleNamespace(id="old-id", state="started")
    replacement = SimpleNamespace(id="new-id", state="starting")
    daytona = SimpleNamespace(
        v2=SimpleNamespace(
            find_by_name=AsyncMock(return_value=(stale,)),
            get=AsyncMock(side_effect=NotFoundError("Gone")),
            delete=AsyncMock(),
            create=AsyncMock(return_value=replacement),
        )
    )
    assert (
        await allocate_session_sandbox(daytona, settings, "fleet-pending", recovering=True)
        is replacement
    )
    daytona.v2.get.assert_awaited_once_with(stale.id)
    assert daytona.v2.create.call_args.kwargs["name"] == "fleet-pending"
    daytona.v2.delete.assert_not_awaited()


@pytest.fixture
def daytona_http_fallback(monkeypatch):
    monkeypatch.delenv("DAYTONA_V2_API_URL", raising=False)
    monkeypatch.setenv("DAYTONA_SANDBOX_EVENTS", "0")
    for proxy in ("ALL_PROXY", "HTTP_PROXY", "HTTPS_PROXY"):
        monkeypatch.delenv(proxy, raising=False)
        monkeypatch.delenv(proxy.lower(), raising=False)


@pytest.mark.parametrize(
    "create_status,detail_statuses",
    [
        ("booting", ("running",)),
        ("running", ("running",)),
        ("booting", ("pending", "running")),
        ("booting", ("deleted",)),
    ],
)
async def test_daytona_prepares_sparse_create_handle(
    settings, monkeypatch, daytona_http_fallback, create_status, detail_statuses
):
    settings = settings.model_copy(update={"daytona_region": "eu"})
    detail = {
        "id": "test-sandbox",
        "name": "fleet-pending",
        "class": "linux",
        "status": "running",
        "cpu": 1,
        "cores_max": 1,
        "memory_mib": 1024,
        "disk_mib": 2048,
        "port_map": [],
        "region_id": "eu",
    }
    calls = []
    statuses = iter(detail_statuses)

    async def send(_client, request, **_kwargs):
        path = request.url.path
        calls.append(path)
        if path == "/sandboxes":
            assert request.method == "POST"
            body = {"id": detail["id"], "status": create_status, "access_token": "fixture-token"}
        elif path == "/sandboxes/batch-wait":
            body = {"sandboxes": [detail]}
        elif path == "/sandboxes/test-sandbox":
            body = {
                **detail,
                "status": next(statuses),
                "toolbox_proxy_url": "https://toolbox.invalid",
            }
        else:
            assert path == "/test-sandbox/processes" and request.method == "POST"
            argv = json.loads(request.content)["argv"]
            assert argv[:3] == ["python", "-I", "-c"]
            assert 'version("dspy")' in argv[3]
            assert argv[4:] == ["3.5.1", "/workspace/files", "/workspace/artifacts"]
            body = {
                "id": "probe",
                "kind": "exec",
                "state": "terminal",
                "cwd": "/",
                "stdin": "closed",
                "keepLogs": "on_exit_ttl",
                "truncatedHead": False,
                "createdAt": "2026-01-01T00:00:00Z",
                "reason": "exited",
                "exitCode": 0,
                "logs": {"frames": [], "nextCursor": "", "eof": True, "truncatedHead": False},
            }
        return httpx.Response(200, request=request, json=body)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    async with make_daytona_client(settings) as daytona:
        sandbox = await allocate_session_sandbox(daytona, settings, "fleet-pending")
        if detail_statuses[-1] == "deleted":
            with pytest.raises(SandboxStartupError, match="stopped before toolbox preparation"):
                await prepare_sandbox(sandbox)
        else:
            await prepare_sandbox(sandbox)
    expected = ["/sandboxes"]
    if create_status == "booting":
        expected.append("/sandboxes/batch-wait")
    expected.extend("/sandboxes/test-sandbox" for _ in detail_statuses)
    if detail_statuses[-1] == "running":
        expected.append("/test-sandbox/processes")
    assert calls == expected


async def test_daytona_create_retries_a_capacity_refusal(
    settings, monkeypatch, daytona_http_fallback
):
    keys = []

    async def send(_client, request, **_kwargs):
        assert (request.method, request.url.path) == ("POST", "/sandboxes")
        keys.append(request.headers["idempotency-key"])
        if len(keys) == 1:
            return httpx.Response(503, request=request, headers={"retry-after": "0"})
        return httpx.Response(200, request=request, json={"id": "ready", "status": "running"})

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    async with make_daytona_client(settings) as daytona:
        sandbox = await allocate_session_sandbox(daytona, settings, "fleet-pending")
    assert sandbox.id == "ready"
    assert len(keys) == 2 and len(set(keys)) == 1


@pytest.mark.parametrize("cleanup_error", [None, DaytonaError("delete failed")])
@pytest.mark.parametrize(
    "failure",
    [
        SandboxTerminalStateError("failed-vm", "error", operation="create"),
        QueueTimeoutError("failed-vm", "queued", operation="create"),
    ],
)
async def test_sandbox_that_fails_during_create_is_deleted(settings, failure, cleanup_error):
    daytona = SimpleNamespace(
        v2=SimpleNamespace(
            create=AsyncMock(side_effect=failure), delete=AsyncMock(side_effect=cleanup_error)
        )
    )
    with pytest.raises(SandboxStartupError) as caught:
        await allocate_session_sandbox(daytona, settings, "fleet-pending")
    assert caught.value.__cause__ is failure
    daytona.v2.delete.assert_awaited_once_with("failed-vm", timeout=30)


def test_daytona_resource_settings_require_half_step_increments(settings):
    for field in ("daytona_cpu", "daytona_memory_gib"):
        with pytest.raises(ValidationError, match="multiple of 0.5"):
            type(settings).model_validate({**settings.model_dump(), field: 1.25})


@pytest.mark.parametrize("batch_outcome", ["complete", "partial", "missing_route"])
async def test_pending_daytona_cleanup_retries_regional_search_page(
    settings, monkeypatch, daytona_http_fallback, batch_outcome
):
    sandbox_name = "fleet-pending"
    settings = settings.model_copy(update={"daytona_region": "eu"})
    cursors = []
    deleted = []
    confirmed = []

    async def send(_client, request, **_kwargs):
        path = request.url.path
        if request.method == "DELETE":
            deleted.append(path.rsplit("/", 1)[-1])
            return httpx.Response(204, request=request)
        assert request.method == "GET"
        if path.endswith("/sandboxes/batch-wait"):
            sandbox_id = request.url.params["ids"]
            assert sandbox_id in deleted
            assert request.url.params["wait_exact"] == "deleted"
            confirmed.append(sandbox_id)
            if batch_outcome == "missing_route" or (
                batch_outcome == "partial" and len(confirmed) == 2
            ):
                return httpx.Response(404, request=request)
            if batch_outcome == "partial":
                return httpx.Response(
                    200,
                    request=request,
                    headers={"x-daytona-cells-failed": "fixture"},
                    json={"sandboxes": []},
                )
            return httpx.Response(200, request=request, json={"sandboxes": []})
        assert path.endswith("/sandboxes/search")
        assert request.headers["x-daytona-region"] == "eu"
        assert request.url.params["region_ids"] == "eu"
        assert json.loads(request.url.params["labels"]) == {"name": sandbox_name}
        cursor = request.url.params.get("cursor")
        cursors.append(cursor)
        if cursors == [None, "next"]:
            return httpx.Response(503, request=request)
        sandbox_id = "older" if cursor else "newer"
        return httpx.Response(
            200,
            request=request,
            json={
                "sandboxes": [
                    {
                        "id": sandbox_id,
                        "class": "linux",
                        "cpu": 1,
                        "memory_mib": 1024,
                        "disk_mib": 2048,
                        "name": sandbox_name,
                        "port_map": [],
                        "region_id": "eu",
                        "status": "running",
                        "cores_max": 1,
                        "toolbox_proxy_url": "https://toolbox.invalid",
                        "cursor": sandbox_id,
                    }
                ],
                "next_cursor": None if cursor else "next",
                "total": 2,
                "total_relation": "eq",
            },
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    async with make_daytona_client(settings) as daytona:
        if batch_outcome == "complete":
            await delete_pending_sandbox(daytona, settings, sandbox_name)
        else:
            with pytest.raises(NotSupportedError):
                await delete_pending_sandbox(daytona, settings, sandbox_name)
    assert cursors == [None, "next", "next"]
    assert deleted == (["newer", "older"] if batch_outcome == "complete" else ["newer"])
    assert confirmed == (["newer", "newer"] if batch_outcome == "partial" else deleted)


@pytest.mark.parametrize("during_create", [True, False])
async def test_failed_workspace_startup_deletes_new_sandbox(settings, tmp_path, during_create):
    sandbox = LocalSandbox(tmp_path)
    sandbox.process = SimpleNamespace(run=AsyncMock(return_value=SimpleNamespace(exit_code=1)))
    daytona = SimpleNamespace(
        v2=SimpleNamespace(
            create=AsyncMock(
                return_value=sandbox,
                side_effect=DaytonaError("Provider rejected startup") if during_create else None,
            ),
            find_by_name=AsyncMock(return_value=[sandbox]),
            delete=AsyncMock(),
        )
    )
    with pytest.raises(SandboxStartupError):
        async with ephemeral_sandbox(daytona, settings):
            pytest.fail("failed allocation must not yield")
    if during_create:
        name = daytona.v2.create.call_args.kwargs["name"]
        daytona.v2.find_by_name.assert_awaited_once_with(name, region=settings.daytona_region)
    else:
        daytona.v2.find_by_name.assert_not_awaited()
    daytona.v2.delete.assert_awaited_once_with(sandbox.id, timeout=30)


async def test_ephemeral_sandbox_creates_without_volumes_and_always_deletes(settings, tmp_path):
    sandbox = LocalSandbox(tmp_path)
    sandbox.process = SimpleNamespace(run=AsyncMock(return_value=SimpleNamespace(exit_code=0)))
    daytona = SimpleNamespace(
        v2=SimpleNamespace(create=AsyncMock(return_value=sandbox), delete=AsyncMock())
    )
    configured = settings.model_copy(
        update={
            "daytona_image": "custom-image",
            "daytona_region": "us-east-ash-1",
            "daytona_idle_timeout_minutes": 7,
            "daytona_optimize_spot": True,
        }
    )
    async with ephemeral_sandbox(daytona, configured) as yielded:
        assert yielded is sandbox
        assert daytona.v2.create.call_args.args == ("custom-image",)
        args = daytona.v2.create.call_args.kwargs
        assert args["region"] == "us-east-ash-1" and args["spot"] is True
        assert args["lifecycle_policy"]["idle_expiry_seconds"] == 420
        assert "volumes" not in args and "env" not in args
        daytona.v2.delete.assert_not_awaited()
    daytona.v2.delete.assert_awaited_once_with(sandbox.id, timeout=30)

    daytona.v2.delete.reset_mock()
    sandbox.process.run.return_value = SimpleNamespace(exit_code=1)
    with pytest.raises(SandboxStartupError, match="initialize the Daytona workspace"):
        async with ephemeral_sandbox(daytona, configured):
            pytest.fail("must not yield when init fails")
    daytona.v2.delete.assert_awaited_once_with(sandbox.id, timeout=30)

    daytona.v2.delete.reset_mock()
    sandbox.process.run.return_value = SimpleNamespace(exit_code=0)
    try:
        with pytest.raises(RuntimeError, match="eval crashed"):
            async with ephemeral_sandbox(daytona, configured):
                raise RuntimeError("eval crashed")
    finally:
        daytona.v2.delete.assert_awaited_once_with(sandbox.id, timeout=30)
