"""Release a deleted session's sandbox, and delete stored objects that nothing uses."""

import asyncio
import logging
from collections.abc import Sequence
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError

from fleet_rlm import db as store
from fleet_rlm.accounts import Account, load_account, open_daytona
from fleet_rlm.interpreter import (
    AuthenticationError,
    DaytonaError,
    ForbiddenError,
    delete_pending_sandbox,
    delete_sandbox_by_id,
    discard_sandbox,
)
from fleet_rlm.runtime import Services
from fleet_rlm.storage import StorageError

_LOG = logging.getLogger(__name__)
_SWEEP_OBJECTS = 100
_CONCURRENT_DELETES = 8


async def _delete_sandbox(
    runtime: Services, owner: str | None, sandbox_id: str | None, pending_name: str | None
) -> None:
    """Delete a session's sandbox from the Daytona account that holds it.

    Without a working key only its user can delete it, so Fleet leaves it to expire.
    """
    if not (sandbox_id or pending_name):
        return
    account = await load_account(runtime.sessionmaker, runtime.settings, owner)
    if owner is not None and account.daytona_api_key is None:
        _LOG.warning("Left a sandbox to expire: its user's Daytona key is gone")
        return
    try:
        async with open_daytona(runtime, account) as daytona:
            if sandbox_id:
                await delete_sandbox_by_id(daytona, sandbox_id)
            if pending_name:
                settings = account.scope(runtime.settings)
                await delete_pending_sandbox(daytona, settings, pending_name)
    except (AuthenticationError, ForbiddenError) as error:
        if owner is None:
            raise
        _LOG.warning("Left a sandbox to expire (%s)", type(error).__name__)


async def drop_sandboxes(
    runtime: Services, account: Account, sandboxes: Sequence[store.HeldSandbox]
) -> None:
    """Delete sandboxes that no session points at. Those that can't be deleted expire."""
    if not sandboxes or (account.owner is not None and account.daytona_api_key is None):
        return
    settings = account.scope(runtime.settings)
    slots = asyncio.Semaphore(_CONCURRENT_DELETES)
    async with open_daytona(runtime, account) as daytona:

        async def drop(held: store.HeldSandbox) -> None:
            async with slots:
                if held.sandbox_id:
                    await discard_sandbox(daytona, held.sandbox_id)
                if held.pending_name:
                    try:
                        async with asyncio.timeout(30):
                            await delete_pending_sandbox(daytona, settings, held.pending_name)
                    except (DaytonaError, TimeoutError) as error:
                        _LOG.warning("Left a sandbox to expire (%s)", type(error).__name__)

        await asyncio.gather(*map(drop, sandboxes))


async def release_deleting_session(
    runtime: Services,
    session_id: UUID,
    sandbox_id: str | None,
    pending_name: str | None,
    sandbox_user_id: str | None,
) -> bool:
    """Remove a session already marked deleting: its VM first, then the row.

    Provider calls run outside any transaction. A provider error propagates and leaves the
    row marked deleting, so the API or the operator command can retry it. Every step is
    idempotent, so overlapping retries of the same session are safe.
    """
    await _delete_sandbox(runtime, sandbox_user_id, sandbox_id, pending_name)
    async with runtime.sessionmaker() as db, db.begin():
        session = await db.get(store.Session, session_id, with_for_update=True)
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
                keys = await store.delete_unused_objects(db, _SWEEP_OBJECTS)
                if keys:
                    await runtime.storage.delete(keys)
            if len(keys) < _SWEEP_OBJECTS:
                return True
    except (StorageError, SQLAlchemyError) as error:
        _LOG.warning("Unused objects will be deleted later (%s)", type(error).__name__)
        return False
