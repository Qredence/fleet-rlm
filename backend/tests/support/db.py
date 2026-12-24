"""Call one repository function in a transaction of its own, and store files without HTTP."""

import hashlib
from uuid import uuid4

from fleet_rlm.db import StagedFile, StoredObject


async def call(factory, operation, *args, **options):
    async with factory.begin() as connection:
        return await operation(connection, *args, **options)


def stored_object(content, **values):
    return StoredObject(
        key=f"objects/{uuid4()}",
        sha256=hashlib.sha256(content).hexdigest(),
        size_bytes=len(content),
        **values,
    )


async def stage(factory, path, content, *, kind="artifact", storage=None):
    """Store an object, ready to become a thread's file."""
    stored = stored_object(content)
    async with factory.begin() as connection:
        connection.add(stored)
    if storage is not None:
        storage.objects[stored.key] = content
    return StagedFile(path, kind, stored)
