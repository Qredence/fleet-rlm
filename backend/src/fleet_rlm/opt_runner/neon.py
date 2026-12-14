"""Ephemeral Neon branches for isolated optimization workers."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote, unquote, urlsplit
from uuid import UUID

import httpx

from .. import db as store
from ..config import Settings

_LOG = logging.getLogger(__name__)
NEON_API_BASE = "https://console.neon.tech/api/v2"
# Outlives the longest optimization stale window so Neon deletes the branch after the job.
_EPHEMERAL_BRANCH_TTL = timedelta(hours=48)


# Ephemeral Neon branch lifecycle


def _neon_db_and_role(settings: Settings) -> tuple[str, str]:
    for raw_url in (settings.database_url, settings.database_direct_url):
        if not raw_url:
            continue
        try:
            parsed = urlsplit(raw_url)
        except ValueError:
            continue
        db_name = unquote(parsed.path.lstrip("/")) if parsed.path else ""
        role_name = unquote(parsed.username) if parsed.username else ""
        if db_name or role_name:
            return db_name or "neondb", role_name or "neondb_owner"
    return "neondb", "neondb_owner"


async def create_ephemeral_neon_branch(
    settings: Settings,
    target: store.OptimizationJobTarget,
    job_id: UUID,
) -> tuple[str, str]:
    """Create a temporary Neon branch and return (branch_id, connection_uri)."""
    api_key = settings.neon_api_key.get_secret_value() if settings.neon_api_key else ""
    project_id = (settings.neon_project_id or "").strip()
    if not api_key or not project_id:
        raise RuntimeError("Auto ephemeral Neon branch is not configured")
    headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}
    expires_at = (datetime.now(UTC) + _EPHEMERAL_BRANCH_TTL).strftime("%Y-%m-%dT%H:%M:%SZ")
    branch_payload: dict[str, Any] = {
        "branch": {
            "name": f"opt-ui-{target}-{job_id.hex[:8]}",
            "expires_at": expires_at,
        },
        "endpoints": [{"type": "read_write"}],
    }
    if settings.neon_parent_branch_id:
        branch_payload["branch"]["parent_id"] = settings.neon_parent_branch_id

    db_name, role_name = _neon_db_and_role(settings)
    proj_quoted = quote(project_id, safe="")

    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post(
            f"{NEON_API_BASE}/projects/{proj_quoted}/branches",
            headers=headers,
            json=branch_payload,
        )
        resp.raise_for_status()
        created = resp.json()
        branch = created.get("branch") or {}
        branch_id = str(branch.get("id") or "")
        if not branch_id:
            raise RuntimeError("Neon REST API did not return a branch ID")
        try:
            uri_resp = await client.get(
                f"{NEON_API_BASE}/projects/{proj_quoted}/connection_uri",
                headers=headers,
                params={
                    "branch_id": branch_id,
                    "database_name": db_name,
                    "role_name": role_name,
                },
            )
            uri_resp.raise_for_status()
            uri = str((uri_resp.json() or {}).get("uri") or "")
            if not uri:
                raise RuntimeError("Neon REST API did not return a connection URI")
            return branch_id, uri
        except BaseException:
            await delete_ephemeral_neon_branch(settings, branch_id)
            raise


async def delete_ephemeral_neon_branch(settings: Settings, branch_id: str) -> None:
    """Delete an ephemeral Neon branch, verifying HTTP status and logging loudly on failure."""
    api_key = settings.neon_api_key.get_secret_value() if settings.neon_api_key else ""
    project_id = (settings.neon_project_id or "").strip()
    if not api_key or not project_id or not branch_id:
        return
    headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            proj = quote(project_id, safe="")
            branch = quote(branch_id, safe="")
            resp = await client.delete(
                f"{NEON_API_BASE}/projects/{proj}/branches/{branch}",
                headers=headers,
            )
            if resp.status_code != 404:
                resp.raise_for_status()
    except httpx.HTTPStatusError as error:
        _LOG.error(
            "Failed to delete ephemeral Neon branch %s (HTTP %s)",
            branch_id,
            error.response.status_code,
        )
    except Exception as error:
        _LOG.error(
            "Failed to delete ephemeral Neon branch %s (%s)",
            branch_id,
            type(error).__name__,
        )
