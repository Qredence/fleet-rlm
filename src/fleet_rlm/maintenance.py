"""Operator commands run against a migrated deployment.

    fleet-rlm resume-session-deletes --limit 20

Each command prints a JSON report and exits nonzero when anything needs attention.
"""

from contextlib import closing
from dataclasses import dataclass, field
from typing import Any

from fleet_rlm.config import Settings
from fleet_rlm.db import core
from fleet_rlm.db import sessions as db_sessions
from fleet_rlm.runtime import Services
from fleet_rlm.sandbox.daytona import DaytonaError, SandboxStartupError, make_daytona_client
from fleet_rlm.storage import ObjectStorage
from fleet_rlm.turn.cleanup import release_deleting_session, sweep_objects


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
    sessions, total = await db_sessions.list_deleting_sessions(runtime.sessionmaker, limit)
    report = DeleteReport(deferred=total - len(sessions))
    try:
        for session in sessions:
            try:
                await release_deleting_session(
                    runtime,
                    session.id,
                    session.daytona_sandbox_id,
                    session.pending_sandbox_name,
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


async def delete_command(settings: Settings, limit: int) -> tuple[bool, dict[str, Any]]:
    engine, sessionmaker = core.create_db(settings)
    try:
        await core.check_schema_revision(engine)
        with closing(ObjectStorage(settings)) as storage:
            async with make_daytona_client(settings) as daytona:
                runtime = Services(settings, sessionmaker, daytona, storage)
                report = await resume_session_deletes(runtime, limit)
    finally:
        await engine.dispose()
    return report.ok, {
        "completed": report.completed,
        "failed": report.failed,
        "deferred": report.deferred,
        "swept": report.swept,
    }
