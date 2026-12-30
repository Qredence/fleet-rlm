"""Operator commands run against a migrated deployment.

    fleet-rlm resume-session-deletes --limit 20

Each command prints a JSON report and exits nonzero when anything needs attention.
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass, field
from typing import Any

from fleet_rlm import db as store
from fleet_rlm.accounts import load_account
from fleet_rlm.config import Settings
from fleet_rlm.interpreter import DaytonaError, SandboxStartupError, make_daytona_client
from fleet_rlm.runtime import Services
from fleet_rlm.session_cleanup import drop_sandboxes, release_deleting_session, sweep_objects
from fleet_rlm.storage import ObjectStorage


@dataclass
class DeleteReport:
    completed: list[str] = field(default_factory=list)
    failed: list[dict[str, str]] = field(default_factory=list)
    deferred: int = 0
    swept: bool = True

    @property
    def ok(self) -> bool:
        return not self.failed and self.swept


async def resume_session_deletes(runtime: Services, limit: int) -> DeleteReport:
    """Finish at most `limit` sessions already marked deleting, oldest first.

    This reuses the API's cleanup order and holds no transaction across provider calls.
    A provider failure leaves that session marked deleting for a later pass. The pass ends
    with one sweep of all unused objects, even if an unexpected error stops it early.
    """
    sessions, total = await store.list_deleting_sessions(runtime.sessionmaker, limit)
    report = DeleteReport(deferred=total - len(sessions))
    try:
        for session in sessions:
            try:
                await release_deleting_session(
                    runtime,
                    session.id,
                    session.daytona_sandbox_id,
                    session.pending_sandbox_name,
                    session.sandbox_user_id,
                )
            except (DaytonaError, SandboxStartupError) as error:
                report.failed.append({"session_id": str(session.id), "error": type(error).__name__})
                continue
            # A concurrent API retry may have removed the row first; the session is gone either way.
            report.completed.append(str(session.id))
    finally:
        # Rows removed here or by an interrupted pass may still have unused objects.
        report.swept = await sweep_objects(runtime)
    return report


@asynccontextmanager
async def _services(settings: Settings) -> AsyncGenerator[Services]:
    engine, sessionmaker = store.create_db(settings)
    try:
        await store.check_schema_revision(engine)
        with closing(ObjectStorage(settings)) as storage:
            async with make_daytona_client(settings) as daytona:
                yield Services(settings, sessionmaker, daytona, storage)
    finally:
        await engine.dispose()


async def erase_user_keys(runtime: Services, user_id: str) -> int:
    """Erase a user's keys and model choices, then delete the sandboxes they paid for."""
    # Read first: deleting the sandboxes needs the Daytona key.
    account = await load_account(runtime.sessionmaker, runtime.settings, user_id)
    await store.reap_stale_runs(
        runtime.sessionmaker, runtime.settings.stale_run_timeout_seconds, user_id=user_id
    )
    providers, held = await store.delete_user_keys(runtime.sessionmaker, user_id)
    await drop_sandboxes(runtime, account, held)
    return providers


async def erase_keys_command(settings: Settings, user_id: str) -> int:
    async with _services(settings) as runtime:
        return await erase_user_keys(runtime, user_id)


async def delete_command(settings: Settings, limit: int) -> tuple[bool, dict[str, Any]]:
    async with _services(settings) as runtime:
        report = await resume_session_deletes(runtime, limit)
    return report.ok, {
        "completed": report.completed,
        "failed": report.failed,
        "deferred": report.deferred,
        "swept": report.swept,
    }
