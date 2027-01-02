"""List and read the files in a running workspace."""

import base64
import json

from fleet_rlm import interpreter
from fleet_rlm.interpreter import AsyncSandbox, run_script


class WorkspaceBrowseLimit(RuntimeError):
    pass


async def workspace_query(sandbox: AsyncSandbox, name: str, *args: str, timeout: int):
    error = RuntimeError("Could not read the Daytona workspace")
    result = await run_script(sandbox, name, *args, timeout=timeout, error=error)
    return json.loads(result.stdout)


async def list_workspace_files(sandbox: AsyncSandbox, *, timeout: int) -> list[dict]:
    entries = await workspace_query(sandbox, "list_files", interpreter.WORKSPACE, timeout=timeout)
    if entries is None:
        raise WorkspaceBrowseLimit("Workspace browsing supports up to 5,000 files")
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
