"""List and read the files in a running workspace."""

import asyncio
import base64
import json
from collections import deque
from collections.abc import Sequence
from contextlib import suppress
from pathlib import PurePosixPath

from .. import interpreter
from ..interpreter import AsyncSandbox, BadRequestError, NotFoundError, run_script

_MAX_BROWSABLE_FILES = 5_000
_MAX_BROWSE_DEPTH = 31


class WorkspaceBrowseLimit(RuntimeError):
    pass


async def workspace_query(sandbox: AsyncSandbox, name: str, *args: str, timeout: int):
    error = RuntimeError("Could not read the Daytona workspace")
    result = await run_script(sandbox, name, *args, timeout=timeout, error=error)
    return json.loads(result.stdout)


def _is_regular_file(item: object) -> bool:
    return not getattr(item, "is_dir", False) and (getattr(item, "mode", "") or "").startswith("-")


def _is_real_dir(item: object) -> bool:
    return bool(getattr(item, "is_dir", False)) and (getattr(item, "mode", "") or "").startswith(
        "d"
    )


def _relative_workspace_path(root: PurePosixPath, item_path: str) -> str | None:
    try:
        rel = PurePosixPath(item_path).relative_to(root)
    except ValueError:
        return None
    if not rel.parts or ".git" in rel.parts or rel.parts[0] == "artifacts":
        return None
    return rel.as_posix()


def _browse_entry(rel: str, item: object) -> dict:
    mod_time = getattr(item, "mod_time", None)
    if not mod_time:
        modified_at = getattr(item, "modified_at", None)
        mod_time = str(int(modified_at.timestamp())) if modified_at is not None else ""
    return {
        "path": rel,
        "size_bytes": int(getattr(item, "size", 0)),
        "revision": str(mod_time),
    }


def _collect_entries(root: PurePosixPath, items: Sequence[object], entries: list[dict]) -> None:
    for item in items:
        if not _is_regular_file(item):
            continue
        rel = _relative_workspace_path(root, str(getattr(item, "path", "")))
        if rel is None:
            continue
        entries.append(_browse_entry(rel, item))
        if len(entries) > _MAX_BROWSABLE_FILES:
            raise WorkspaceBrowseLimit("Workspace browsing supports up to 5,000 files")


def _is_listing_limit_error(error: BadRequestError) -> bool:
    message = str(error).lower()
    return "10000" in message or "10,000" in message or "limit" in message


async def _walk_dir_skipping_git(
    sandbox: AsyncSandbox, root: PurePosixPath, directory: str, entries: list[dict]
) -> None:
    queue: deque[tuple[str, int]] = deque([(directory, 0)])
    while queue:
        current, depth = queue.popleft()
        with suppress(NotFoundError):
            listing = await sandbox.fs.list(current, depth=1)
            _collect_entries(root, listing.items, entries)
            if depth >= _MAX_BROWSE_DEPTH:
                continue
            for child in listing.items:
                if _is_real_dir(child) and child.name != ".git":
                    queue.append((child.path, depth + 1))


async def _list_dir_entries(
    sandbox: AsyncSandbox, root: PurePosixPath, directory: str, entries: list[dict]
) -> None:
    try:
        with suppress(NotFoundError):
            nested = await sandbox.fs.list(directory, depth=_MAX_BROWSE_DEPTH)
            _collect_entries(root, nested.items, entries)
    except BadRequestError as error:
        if not _is_listing_limit_error(error):
            raise
        await _walk_dir_skipping_git(sandbox, root, directory, entries)


async def list_workspace_files(sandbox: AsyncSandbox, *, timeout: int) -> list[dict]:
    root = PurePosixPath(interpreter.WORKSPACE)
    entries: list[dict] = []
    try:
        async with asyncio.timeout(timeout):
            top = await sandbox.fs.list(interpreter.WORKSPACE, depth=1)
            _collect_entries(root, top.items, entries)
            for item in top.items:
                if not _is_real_dir(item) or item.name in {".git", "artifacts"}:
                    continue
                await _list_dir_entries(sandbox, root, item.path, entries)
    except BadRequestError as error:
        if _is_listing_limit_error(error):
            raise WorkspaceBrowseLimit("Workspace browsing supports up to 5,000 files") from error
        raise
    entries.sort(key=lambda entry: entry["path"])
    return entries


async def read_browsable_workspace_file(
    sandbox: AsyncSandbox, relative_path: str, *, timeout: int
) -> bytes | None:
    result = await workspace_query(
        sandbox, "read_file", interpreter.WORKSPACE, relative_path, timeout=timeout
    )
    if result is None:
        return None
    if result.get("too_large"):
        raise WorkspaceBrowseLimit("Workspace file preview and download support files up to 1 MiB")
    return base64.b64decode(result["data"], validate=True)
