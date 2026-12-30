"""Daytona client and sandbox lifecycle for session workspaces."""

import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import (
    asynccontextmanager,
    suppress,
)
from importlib.metadata import version
from typing import Literal
from uuid import uuid4

from daytona import AsyncDaytona, DaytonaConfig
from daytona.v2 import (
    AsyncSandbox,
    DaytonaError,
    NotFoundError,
    ProcessResult,
    Resources,
    SandboxCreateConnectionError,
    SandboxCreateRequestTimeoutError,
    SandboxTerminalStateError,
)
from dspy import CodeInterpreterError
from mlflow.environment_variables import MLFLOW_USE_DEFAULT_TRACER_PROVIDER

from fleet_rlm.config import Settings
from fleet_rlm.llm import iter_error_chain
from fleet_rlm.resources import guest_script

_LOG = logging.getLogger(__name__)

WORKSPACE = "/workspace"
ARTIFACTS = f"{WORKSPACE}/artifacts"


@asynccontextmanager
async def make_daytona_client(settings: Settings) -> AsyncGenerator[AsyncDaytona]:
    shared_mlflow_provider = (
        settings.mlflow_tracking_uri and not MLFLOW_USE_DEFAULT_TRACER_PROVIDER.get()
    )
    sdk_otel = settings.daytona_otel_enabled
    if sdk_otel and shared_mlflow_provider and not settings.mlflow_full_trace_capture:
        _LOG.info("Using Fleet Daytona spans for bounded MLflow tracing")
        sdk_otel = False
    async with AsyncDaytona(
        DaytonaConfig(
            api_key=settings.daytona_api_key.get_secret_value(),
            request_timeout=30,
            max_response_bytes=64 * 1024 * 1024,
            otel_enabled=sdk_otel,
        )
    ) as daytona:
        yield daytona


class SandboxStartupError(RuntimeError):
    """The Session workspace could not be started."""


class SandboxCleanupError(CodeInterpreterError):
    """The sandbox must be retired because its turn resources could not be cleaned up."""


def sandbox_cleanup_failed(error: BaseException) -> bool:
    return any(isinstance(item, SandboxCleanupError) for item in iter_error_chain(error))


async def _create_sandbox(
    daytona: AsyncDaytona, settings: Settings, name: str, *, spot: bool = False
) -> AsyncSandbox:
    """Create a sandbox, retrying capacity refusals and deleting one that fails to start."""
    memory_mib = round(settings.daytona_memory_gib * 1024)
    disk_mib = settings.daytona_disk_gib * 1024
    try:
        return await daytona.v2.create(
            settings.daytona_image,
            name=name,
            region=settings.daytona_region,
            spot=spot,
            resources=Resources(
                cpu=settings.daytona_cpu,
                cpu_max=settings.daytona_cpu,
                memory_mib=memory_mib,
                memory_max_mib=memory_mib,
                disk_mib=disk_mib,
                disk_max_mib=disk_mib,
            ),
            create_timeout_seconds=110,
            # Covers retries while Daytona is out of capacity. Zero would disable them.
            wait_seconds=30,
            lifecycle_policy={
                "idle_expiry_seconds": settings.daytona_idle_timeout_minutes * 60,
                "on_idle_timeout": "delete",
                "timeout_seconds": settings.daytona_max_lifetime_minutes * 60,
                "on_timeout": "delete",
            },
            network_policy={
                "block_all": True,
                "allow_domains": settings.daytona_network_allow_domains,
            },
            # Diagnostic metadata only; reuse always probes the guest runtime.
            labels={"fleet-runtime": "v2", "fleet-dspy": version("dspy")},
        )
    except SandboxTerminalStateError as error:
        # No handle is returned, and the failed sandbox holds its name's key until deleted.
        if error.sandbox_id:
            await discard_sandbox(daytona, error.sandbox_id)
        raise


_STARTING_SANDBOX_STATES = frozenset({"queued", "creating", "starting"})


async def _prepare_toolbox(sandbox: AsyncSandbox, *, refresh: bool = True) -> None:
    if sandbox.state != "started":
        await sandbox.wait(until="started", timeout=110)
        refresh = True
    if not refresh:
        return
    # A wait can finish before a detail read supplies current state and the toolbox URL.
    while True:
        await sandbox.refresh_data()
        if sandbox.state == "started":
            return
        if sandbox.state not in _STARTING_SANDBOX_STATES:
            raise SandboxStartupError("Daytona sandbox stopped before toolbox preparation")
        await asyncio.sleep(0.5)


async def run_script(
    sandbox: AsyncSandbox, name: str, *args: str, timeout: int, error: Exception | None = None
) -> ProcessResult:
    """Run guest/<name>.py to completion. With `error`, a script that fails raises it."""
    result = await sandbox.process.run(
        # -I keeps /workspace off the import path. A json.py there would replace the module.
        argv=["python", "-I", "-c", guest_script(name), *args],
        timeout=timeout,
        execution_timeout=timeout,
    )
    if error is not None and result.exit_code != 0:
        raise error
    return result


class StaleImageError(SandboxStartupError):
    """The guest Python or locked package versions do not match the host runtime."""


async def prepare_sandbox(sandbox: AsyncSandbox, *, reuse: bool = False) -> None:
    # Hydration repairs managed directories in a reused workspace.
    folders = () if reuse else (f"{WORKSPACE}/files", ARTIFACTS)
    try:
        async with asyncio.timeout(120):
            await _prepare_toolbox(sandbox, refresh=not reuse)
            result = await run_script(
                sandbox,
                "prepare_workspace",
                version("dspy"),
                version("pydantic"),
                *folders,
                timeout=10,
            )
            if result.exit_code == 42:
                raise StaleImageError(
                    "Rebuild the Daytona image with Python 3.14 and "
                    "matching DSPy and Pydantic versions"
                )
            if result.exit_code != 0:
                raise SandboxStartupError("Could not initialize the Daytona workspace")
    except (DaytonaError, TimeoutError) as error:
        raise SandboxStartupError("Daytona workspace startup failed") from error


_DELETING_SANDBOX_STATES = frozenset({"destroyed", "destroying"})
_TERMINAL_SANDBOX_STATES = frozenset({"destroyed", "destroying", "error"})


async def allocate_session_sandbox(
    daytona: AsyncDaytona, settings: Settings, name: str, *, recovering: bool = False
) -> AsyncSandbox:
    """Resume a persisted allocation using the same name-derived idempotency key."""
    try:
        if recovering:
            matches = await daytona.v2.find_by_name(name, region=settings.daytona_region)
            if matches:
                # Name search can lag writes. Confirm state by ID before reusing or deleting.
                with suppress(NotFoundError):
                    sandbox = await daytona.v2.get(matches[0].id)
                    if sandbox.state not in _TERMINAL_SANDBOX_STATES:
                        return sandbox
                    # Deletion releases Daytona's name-derived key before recreating.
                    await delete_sandbox_by_id(daytona, sandbox.id)
        return await _create_sandbox(daytona, settings, name)
    except DaytonaError as error:
        raise SandboxStartupError("Daytona workspace allocation failed") from error


@asynccontextmanager
async def ephemeral_sandbox(
    daytona: AsyncDaytona, settings: Settings
) -> AsyncGenerator[AsyncSandbox]:
    """Hold a sandbox that no session owns, and delete it at the end."""
    name = f"fleet-{uuid4().hex}"
    sandbox = None
    try:
        async with asyncio.timeout(120):
            sandbox = await _create_sandbox(
                daytona, settings, name, spot=settings.daytona_optimize_spot
            )
            await prepare_sandbox(sandbox)
    except (Exception, asyncio.CancelledError) as error:
        if sandbox is None:
            await _discard_failed_create(daytona, settings, name, error)
        else:
            await discard_sandbox(daytona, sandbox.id)
        if isinstance(error, (DaytonaError, TimeoutError)):
            raise SandboxStartupError("Daytona workspace startup failed") from error
        raise
    try:
        yield sandbox
    finally:
        await delete_sandbox_by_id(daytona, sandbox.id)


async def _discard_failed_create(
    daytona: AsyncDaytona, settings: Settings, name: str, error: BaseException
) -> None:
    """Find by name what a failed create left behind. After a timeout it can appear late."""
    uncertain = isinstance(
        error,
        (
            asyncio.CancelledError,
            TimeoutError,
            SandboxCreateConnectionError,
            SandboxCreateRequestTimeoutError,
        ),
    )
    try:
        async with asyncio.timeout(20):
            for delay in (0, 0.5, 1.5, 3) if uncertain else (0,):
                await asyncio.sleep(delay)
                if await delete_pending_sandbox(daytona, settings, name):
                    return
    except (DaytonaError, TimeoutError) as cleanup_error:
        _LOG.warning(
            "Could not clean up Daytona allocation %s (%s)", name, type(cleanup_error).__name__
        )


async def get_running_sandbox(daytona: AsyncDaytona, sandbox_id: str) -> AsyncSandbox | None:
    try:
        sandbox = await daytona.v2.get(sandbox_id)
    except NotFoundError:
        return None
    return sandbox if sandbox.state == "started" else None


type _ReuseOutcome = Literal["ready", "discard", "gone"]


async def _prepare_reusable_sandbox(sandbox: AsyncSandbox) -> _ReuseOutcome:
    try:
        await prepare_sandbox(sandbox, reuse=True)
    except SandboxStartupError as error:
        cause = error.__cause__
        if (
            sandbox.state in _DELETING_SANDBOX_STATES
            or isinstance(cause, NotFoundError)
            or (
                isinstance(cause, SandboxTerminalStateError)
                and cause.state in _DELETING_SANDBOX_STATES
            )
        ):
            return "gone"
        if (
            isinstance(error, StaleImageError)
            or sandbox.state in _TERMINAL_SANDBOX_STATES
            or isinstance(cause, SandboxTerminalStateError)
        ):
            return "discard"
        raise
    return "ready"


async def _reuse_outcome(sandbox: AsyncSandbox) -> _ReuseOutcome:
    if sandbox.state in _DELETING_SANDBOX_STATES:
        return "gone"
    if sandbox.state == "started" or sandbox.state in _STARTING_SANDBOX_STATES:
        return await _prepare_reusable_sandbox(sandbox)
    if sandbox.state in _TERMINAL_SANDBOX_STATES:
        return "discard"
    raise SandboxStartupError("Daytona workspace is in an unexpected state")


async def reusable_session_sandbox(daytona: AsyncDaytona, sandbox_id: str) -> AsyncSandbox | None:
    """Return a session's sandbox if the next turn can use it. Otherwise retire it."""
    try:
        sandbox = await daytona.v2.get(sandbox_id)
        outcome = await _reuse_outcome(sandbox)
        if outcome == "ready":
            return sandbox
        if outcome == "discard":
            await discard_sandbox(daytona, sandbox.id)
    except NotFoundError:
        pass  # Daytona confirmed the binding is gone.
    except DaytonaError as error:
        raise SandboxStartupError("Daytona workspace startup failed") from error
    return None


async def retire_session_sandbox(daytona: AsyncDaytona, sandbox_id: str) -> None:
    """Ensure a dirty session sandbox is deleted or already deleting before replacement."""
    try:
        sandbox = await daytona.v2.get(sandbox_id)
    except NotFoundError:
        return
    if sandbox.state in _DELETING_SANDBOX_STATES:
        return
    try:
        await delete_sandbox_by_id(daytona, sandbox.id)
    except DaytonaError:
        with suppress(DaytonaError):
            try:
                refreshed = await daytona.v2.get(sandbox.id)
            except NotFoundError:
                return
            if refreshed.state in _DELETING_SANDBOX_STATES:
                _LOG.warning(
                    "Daytona sandbox %s is still %s; continuing with a fresh workspace",
                    sandbox.id,
                    refreshed.state,
                )
                return
        raise


async def delete_sandbox_by_id(daytona: AsyncDaytona, sandbox_id: str) -> None:
    with suppress(NotFoundError):
        await daytona.v2.delete(sandbox_id, timeout=30)


async def discard_sandbox(daytona: AsyncDaytona, sandbox_id: str) -> None:
    """Delete a sandbox that can't be used. A failure is only logged: idle sandboxes expire."""
    try:
        async with asyncio.timeout(30):
            await delete_sandbox_by_id(daytona, sandbox_id)
    except (DaytonaError, TimeoutError) as error:
        _LOG.warning("Could not delete Daytona sandbox %s (%s)", sandbox_id, type(error).__name__)


async def delete_pending_sandbox(daytona: AsyncDaytona, settings: Settings, name: str) -> bool:
    """Delete every sandbox with this name. False if there was none."""
    sandboxes = await daytona.v2.find_by_name(name, region=settings.daytona_region)
    for sandbox in sandboxes:
        await delete_sandbox_by_id(daytona, sandbox.id)
    return bool(sandboxes)


def safe_workspace_component(name: str) -> bool:
    return (
        bool(name)
        and name == name.strip()
        and name not in {".", ".."}
        and not any(char in name for char in "/\\")
        and "\x00" not in name
        and name.isprintable()
        and len(name.encode("utf-8")) <= 255
    )
