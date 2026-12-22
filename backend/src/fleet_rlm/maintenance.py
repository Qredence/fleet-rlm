"""Operator commands run against a migrated deployment.

    fleet-rlm resume-session-deletes --limit 20

Each command prints a JSON report and exits nonzero when anything needs attention.
"""

from contextlib import closing
from dataclasses import dataclass, field
from typing import Any

from . import db as store
from .config import Settings
from .db.projects import claim_cleanup, finish_cleanup, retry_cleanup
from .http.dependencies import release_deleting_session
from .interpreter import AsyncDaytona, DaytonaError, SandboxStartupError, make_daytona_client
from .storage import ObjectStorage, StorageError


@dataclass
class _CleanupRuntime:
    settings: Settings
    sessionmaker: store.SessionFactory
    daytona: AsyncDaytona
    storage: ObjectStorage


@dataclass
class DeleteReport:
    completed: list[str] = field(default_factory=list)
    failed: list[dict[str, str]] = field(default_factory=list)
    deferred: int = 0

    @property
    def ok(self) -> bool:
        return not self.failed


async def resume_session_deletes(runtime: _CleanupRuntime, limit: int) -> DeleteReport:
    """Finish at most `limit` sessions already marked deleting, oldest first.

    This reuses the API's cleanup order and holds no transaction across provider calls.
    A provider failure leaves that session marked deleting for a later pass.
    """
    sessions, total = await store.list_deleting_sessions(runtime.sessionmaker, limit)
    report = DeleteReport(deferred=total - len(sessions))
    for session in sessions:
        try:
            await release_deleting_session(
                runtime, session.id, session.daytona_sandbox_id, session.pending_sandbox_name
            )
        except (DaytonaError, SandboxStartupError, StorageError) as error:
            report.failed.append({"session_id": str(session.id), "error": type(error).__name__})
            continue
        # A concurrent API retry may have removed the row first; the session is gone either way.
        report.completed.append(str(session.id))
    return report


async def cleanup_projects(settings: Settings, limit: int) -> tuple[bool, dict[str, Any]]:
    engine, factory = store.create_db(settings)
    try:
        await store.check_schema_revision(engine)
        with closing(ObjectStorage(settings)) as storage:
            keys = await claim_cleanup(factory, limit)
            deleted, failed = [], []
            for key in keys:
                try:
                    await storage.delete_object(key)
                except StorageError:
                    failed.append(key)
                else:
                    deleted.append(key)
            # A crash before this point leaves each claim leased, so a later run retries it.
            await finish_cleanup(factory, deleted)
            await retry_cleanup(factory, failed)
            return not failed, {"checked": len(keys), "failed": len(failed)}
    finally:
        await engine.dispose()


async def delete_command(settings: Settings, limit: int) -> tuple[bool, dict[str, Any]]:
    engine, sessionmaker = store.create_db(settings)
    try:
        await store.check_schema_revision(engine)
        with closing(ObjectStorage(settings)) as storage:
            async with make_daytona_client(settings) as daytona:
                runtime = _CleanupRuntime(settings, sessionmaker, daytona, storage)
                report = await resume_session_deletes(runtime, limit)
    finally:
        await engine.dispose()
    return report.ok, {
        "completed": report.completed,
        "failed": report.failed,
        "deferred": report.deferred,
    }


if __name__ == "__main__":
    # `python -m fleet_rlm.maintenance` ran operator commands before 0.16.0. Fail loudly so
    # scheduled jobs that still call it do not report success without doing any work.
    raise SystemExit(
        "python -m fleet_rlm.maintenance was replaced in 0.16.0. Run "
        "`fleet-rlm resume-session-deletes` instead."
    )
