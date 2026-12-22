"""Daytona client and sandbox lifecycle for session workspaces."""

import asyncio
import logging
import os
from collections.abc import (
    AsyncGenerator,
    Mapping,
)
from contextlib import (
    asynccontextmanager,
    suppress,
)
from importlib.metadata import version
from typing import Any
from uuid import uuid4

from daytona import AsyncDaytona, DaytonaConfig
from daytona.v2 import AsyncSandbox
from daytona.v2.errors import (
    DaytonaError,
    NotFoundError,
    SandboxCreateConnectionError,
    SandboxCreateRequestTimeoutError,
    SandboxTerminalStateError,
)
from daytona.v2.types import ProcessResult
from dspy import CodeInterpreterError
from mlflow.environment_variables import MLFLOW_USE_DEFAULT_TRACER_PROVIDER

from ..config import Settings
from ..resources import guest_script

_LOG = logging.getLogger(__name__)

WORKSPACE = "/workspace"
ARTIFACTS = f"{WORKSPACE}/artifacts"


@asynccontextmanager
async def make_daytona_client(settings: Settings) -> AsyncGenerator[AsyncDaytona]:
    if "DAYTONA_V2_API_URL" in os.environ:
        raise ValueError("Unset DAYTONA_V2_API_URL for Daytona v2")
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
            otel_enabled=sdk_otel,
        )
    ) as daytona:
        yield daytona


class SandboxStartupError(RuntimeError):
    """The Session workspace could not be started."""


class SandboxCleanupError(CodeInterpreterError):
    """The sandbox must be retired because its turn resources could not be cleaned up."""


def sandbox_cleanup_failed(error: BaseException) -> bool:
    if isinstance(error, SandboxCleanupError):
        return True
    if isinstance(error, BaseExceptionGroup) and any(map(sandbox_cleanup_failed, error.exceptions)):
        return True
    return error.__cause__ is not None and sandbox_cleanup_failed(error.__cause__)


async def _provision_sandbox(
    daytona: AsyncDaytona, settings: Settings, *, spot: bool = False
) -> AsyncSandbox:
    name = f"fleet-{uuid4().hex}"
    sandbox = None
    try:
        async with asyncio.timeout(120):
            sandbox = await _create_sandbox(daytona, settings, name, spot=spot)
            await prepare_sandbox(sandbox)
            return sandbox
    except (Exception, asyncio.CancelledError) as error:
        # A timed-out create may have allocated a sandbox before the response arrived.
        try:
            async with asyncio.timeout(20):
                candidates = (sandbox,) if sandbox else ()
                if sandbox is None:
                    uncertain = isinstance(
                        error,
                        (
                            asyncio.CancelledError,
                            TimeoutError,
                            SandboxCreateConnectionError,
                            SandboxCreateRequestTimeoutError,
                        ),
                    )
                    delays = (0, 0.5, 1.5, 3) if uncertain else (0,)
                    for delay in delays:
                        await asyncio.sleep(delay)
                        candidates = await daytona.v2.find_by_name(
                            name, region=settings.daytona_region
                        )
                        if candidates:
                            break
                for candidate in candidates:
                    await delete_sandbox_by_id(daytona, candidate.id)
        except (DaytonaError, TimeoutError) as cleanup_error:
            _LOG.warning(
                "Could not clean up Daytona allocation %s (%s)", name, type(cleanup_error).__name__
            )
        if isinstance(error, (DaytonaError, TimeoutError)):
            raise SandboxStartupError("Daytona workspace startup failed") from error
        raise


async def create_sandbox(daytona: AsyncDaytona, settings: Settings, **options: Any) -> AsyncSandbox:
    """Create a sandbox, retrying capacity refusals and deleting one that fails to start."""
    try:
        return await daytona.v2.create(
            settings.daytona_image,
            region=settings.daytona_region,
            create_timeout_seconds=110,
            # Covers retries while Daytona is out of capacity. Zero would disable them.
            wait_seconds=30,
            **options,
        )
    except SandboxTerminalStateError as error:
        # No handle is returned, and the failed sandbox holds its name's key until deleted.
        try:
            async with asyncio.timeout(20):
                await delete_sandbox_by_id(daytona, error.sandbox_id)
        except (DaytonaError, TimeoutError) as cleanup_error:
            _LOG.warning(
                "Could not delete failed Daytona sandbox %s (%s)",
                error.sandbox_id,
                type(cleanup_error).__name__,
            )
        raise


async def _create_sandbox(
    daytona: AsyncDaytona, settings: Settings, name: str, *, spot: bool = False
) -> AsyncSandbox:
    return await create_sandbox(
        daytona,
        settings,
        name=name,
        spot=spot,
        lifecycle_policy={
            "idle_expiry_seconds": settings.daytona_idle_timeout_minutes * 60,
            "on_idle_timeout": "delete",
            "timeout_seconds": settings.daytona_max_lifetime_minutes * 60,
            "on_timeout": "delete",
        },
        network_policy={"block_all": True, "allow_domains": settings.daytona_network_allow_domains},
        labels={"fleet-runtime": "v2", "fleet-dspy": version("dspy")},
    )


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
    """The guest environment predates the current dependency lock."""


async def prepare_sandbox(sandbox: AsyncSandbox, *, refresh: bool = True) -> None:
    try:
        async with asyncio.timeout(120):
            await _prepare_toolbox(sandbox, refresh=refresh)
            result = await run_script(
                sandbox,
                "prepare_workspace",
                version("dspy"),
                f"{WORKSPACE}/files",
                ARTIFACTS,
                timeout=10,
            )
            if result.exit_code == 42:
                raise StaleImageError("Rebuild the Daytona image with the host DSPy version")
            if result.exit_code != 0:
                raise SandboxStartupError("Could not initialize the Daytona workspace")
    except (DaytonaError, TimeoutError) as error:
        raise SandboxStartupError("Daytona workspace startup failed") from error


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
    sandbox = await _provision_sandbox(daytona, settings, spot=settings.daytona_optimize_spot)
    try:
        yield sandbox
    finally:
        await delete_sandbox_by_id(daytona, sandbox.id)


async def get_running_sandbox(daytona: AsyncDaytona, sandbox_id: str) -> AsyncSandbox | None:
    try:
        sandbox = await daytona.v2.get(sandbox_id)
    except NotFoundError:
        return None
    return sandbox if sandbox.state == "started" else None


async def reusable_session_sandbox(daytona: AsyncDaytona, sandbox_id: str) -> AsyncSandbox | None:
    try:
        sandbox = await daytona.v2.get(sandbox_id)
        if sandbox.state == "started":
            labels = getattr(sandbox, "labels", None)
            stamped = labels.get("fleet-dspy") if isinstance(labels, Mapping) else None
            if stamped == version("dspy"):
                return sandbox
            if stamped is not None:
                await delete_sandbox_by_id(daytona, sandbox.id)
                return None
            try:
                await prepare_sandbox(sandbox, refresh=False)
            except StaleImageError:
                await delete_sandbox_by_id(daytona, sandbox.id)
                return None
            return sandbox
        if sandbox.state in _STARTING_SANDBOX_STATES:
            try:
                await prepare_sandbox(sandbox)
            except StaleImageError:
                await delete_sandbox_by_id(daytona, sandbox.id)
                return None
            return sandbox
        if sandbox.state not in _TERMINAL_SANDBOX_STATES:
            raise SandboxStartupError("Daytona workspace is in an unexpected state")
        await delete_sandbox_by_id(daytona, sandbox.id)
    except NotFoundError:
        return None  # Daytona confirmed the binding is gone.
    except DaytonaError as error:
        raise SandboxStartupError("Daytona workspace startup failed") from error
    return None


async def delete_sandbox_by_id(daytona: AsyncDaytona, sandbox_id: str) -> None:
    with suppress(NotFoundError):
        await daytona.v2.delete(sandbox_id, timeout=30)


async def delete_pending_sandbox(daytona: AsyncDaytona, settings: Settings, name: str) -> None:
    for sandbox in await daytona.v2.find_by_name(name, region=settings.daytona_region):
        await delete_sandbox_by_id(daytona, sandbox.id)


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
