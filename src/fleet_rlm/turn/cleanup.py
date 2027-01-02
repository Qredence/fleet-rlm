"""Release a deleted session's sandbox, and delete stored objects that nothing uses."""

import logging
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError

from fleet_rlm.db import models, sessions
from fleet_rlm.runtime import Services
from fleet_rlm.sandbox.daytona import delete_pending_sandbox, delete_sandbox_by_id
from fleet_rlm.storage import StorageError

_LOG = logging.getLogger(__name__)
_SWEEP_OBJECTS = 100


async def release_deleting_session(
    runtime: Services,
    session_id: UUID,
    sandbox_id: str | None,
    pending_name: str | None,
) -> bool:
    """Remove a session already marked deleting: its VM first, then the row.

    Provider calls run outside any transaction. A provider error propagates and leaves the
    row marked deleting, so the API or the operator command can retry it. Every step is
    idempotent, so overlapping retries of the same session are safe.
    """
    if sandbox_id:
        await delete_sandbox_by_id(runtime.daytona, sandbox_id)
    if pending_name:
        await delete_pending_sandbox(runtime.daytona, runtime.settings, pending_name)
    async with runtime.sessionmaker() as db, db.begin():
        session = await db.get(models.Session, session_id, with_for_update=True)
        if session is None or not session.deleting:
            return False
        await db.delete(session)
    return True


async def sweep_objects(runtime: Services) -> bool:
    """Delete stored objects that no file has pointed at for as long as an upload takes.

    Storage is called inside the transaction. If it fails, the records stay for the next
    sweep, so an object never loses its record while it exists. Only unused records are locked.
    A storage or database failure is logged and returns False.
    """
    try:
        while True:
            async with runtime.sessionmaker.begin() as db:
                keys = await sessions.delete_unused_objects(db, _SWEEP_OBJECTS)
                if keys:
                    await runtime.storage.delete(keys)
            if len(keys) < _SWEEP_OBJECTS:
                return True
    except (StorageError, SQLAlchemyError) as error:
        _LOG.warning("Unused objects will be deleted later (%s)", type(error).__name__)
        return False
