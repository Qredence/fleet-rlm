"""Release a deleted session's sandbox and objects, and retry discarded objects."""

import logging
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError

from . import db as store
from .interpreter import delete_pending_sandbox, delete_sandbox_by_id
from .runtime import Services
from .storage import StorageError

_LOG = logging.getLogger(__name__)


async def release_deleting_session(
    runtime: Services,
    session_id: UUID,
    sandbox_id: str | None,
    pending_name: str | None,
) -> bool:
    """Remove a session already marked deleting: its VM first, then objects, then the row.

    Provider calls run outside any transaction. A provider error propagates and leaves the
    row marked deleting, so the API or the operator command can retry it. Every step is
    idempotent, so overlapping retries of the same session are safe.
    """
    if sandbox_id:
        await delete_sandbox_by_id(runtime.daytona, sandbox_id)
    if pending_name:
        await delete_pending_sandbox(runtime.daytona, runtime.settings, pending_name)
    await _reclaim_discarded_objects(runtime, session_id)
    await runtime.storage.delete_session(session_id)
    async with runtime.sessionmaker() as db, db.begin():
        session = await db.get(store.Session, session_id, with_for_update=True)
        if session is None or not session.deleting:
            return False
        await db.delete(session)
    return True


async def _reclaim_discarded_objects(runtime: Services, session_id: UUID) -> None:
    reclaimed = []
    try:
        for entry in await store.list_discarded_objects(runtime.sessionmaker, session_id):
            await runtime.storage.reclaim(entry.object_key, entry.upload_id)
            reclaimed.append(entry.object_key)
    finally:
        if reclaimed:
            await store.forget_discarded_objects(runtime.sessionmaker, reclaimed)


async def try_object_cleanup(runtime: Services, session_id: UUID) -> None:
    try:
        await _reclaim_discarded_objects(runtime, session_id)
    except (StorageError, SQLAlchemyError) as error:
        _LOG.warning("Workspace object cleanup will retry (%s)", type(error).__name__)
