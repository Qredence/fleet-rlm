"""FastAPI dependencies and request helpers that several routers share."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated, Any
from urllib.parse import quote, urlsplit, urlunsplit
from uuid import UUID

from fastapi import Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse
from pydantic import AfterValidator
from pydantic_core import PydanticCustomError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.types import Receive, Scope, Send

from fleet_rlm import db as store
from fleet_rlm import llm
from fleet_rlm.config import Settings
from fleet_rlm.interpreter import safe_workspace_component
from fleet_rlm.runtime import Runtime
from fleet_rlm.skills import SkillRegistry


def get_runtime(request: Request) -> Runtime:
    runtime = getattr(request.app.state, "runtime", None)
    if runtime is None:
        raise HTTPException(503, "Fleet is not ready")
    return runtime


RuntimeDep = Annotated[Runtime, Depends(get_runtime)]


async def get_db(runtime: RuntimeDep) -> AsyncIterator[AsyncSession]:
    async with runtime.sessionmaker() as db:
        yield db


DbDep = Annotated[AsyncSession, Depends(get_db, scope="function")]


async def skill_registry(runtime: Runtime, project_id: UUID | None = None) -> SkillRegistry:
    """Bundled skills plus the installed skills that every worker reads from Postgres."""
    async with runtime.sessionmaker() as db:
        documents = await store.list_installed_skills(db, project_id)
    return await asyncio.to_thread(runtime.skills.with_installed, documents)


def protect_key(settings: Settings, key: str) -> tuple[str, str]:
    """Encrypt a key and return it with the hint that Settings shows."""
    if not llm.encryption_configured(settings):
        raise HTTPException(
            400,
            "FLEET_CREDENTIALS_ENCRYPTION_KEY must be configured on the server to save API "
            "keys (keyless local endpoints like Ollama/vLLM work without an API key).",
        )
    try:
        ciphertext = llm.encrypt_secret(key, settings)
    except llm.CredentialEncryptionError as error:
        raise HTTPException(400, str(error)) from error
    return ciphertext, llm.mask_secret_hint(key)


def display_endpoint_url(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    if parts.scheme in {"http", "https"} and not parts.hostname:
        return None
    if (
        parts.scheme in {"http", "https"}
        or parts.username
        or parts.password
        or parts.query
        or parts.fragment
    ):
        authority = parts.netloc.rsplit("@", 1)[-1]
        return urlunsplit((parts.scheme, authority, parts.path, "", ""))
    return value


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def display_name(value: str) -> str:
    name = value.strip()
    if not 1 <= len(name) <= 120 or _has_control_chars(name):
        raise PydanticCustomError(
            "display_name", "Use a name of 1 to 120 characters without control characters"
        )
    return name


def refuse_null(value: Any) -> Any:
    if value is None:
        raise PydanticCustomError("null", "Leave this field out instead of sending null")
    return value


DisplayName = Annotated[str, AfterValidator(display_name)]
# Blank text means the same as null.
OptionalText = Annotated[str | None, AfterValidator(lambda value: (value or "").strip() or None)]


WORKSPACE_STARTUP_HELP = (
    "Fleet could not start the workspace. Try again. If the problem persists, "
    "ask your administrator to check the Daytona image and region."
)


async def require_session(db: AsyncSession, session_id: UUID, user_id: str) -> store.Session:
    session = await db.scalar(
        select(store.Session)
        .join(store.ProjectMember, store.ProjectMember.project_id == store.Session.project_id)
        .where(
            store.Session.id == session_id,
            store.ProjectMember.user_id == user_id,
            store.Session.deleting.is_(False),
        )
    )
    if session is None:
        raise store.SessionNotFoundError(session_id)
    return session


async def require_idle(db: AsyncSession, session: store.Session) -> None:
    if await db.scalar(
        select(store.Run.id).where(
            store.Run.session_id == session.id,
            store.Run.status == "running",
        )
    ):
        raise HTTPException(409, "Session already has a running turn")


class TemporaryFileResponse(FileResponse):
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await asyncio.to_thread(Path(self.path).unlink, missing_ok=True)


def _create_temp_file(prefix: str) -> Path:
    with NamedTemporaryFile(prefix=prefix, delete=False) as temporary:
        return Path(temporary.name)


async def stream_temp_download(
    filename: str,
    fetch: Callable[[Path], Awaitable[None]],
    *,
    prefix: str = "fleet-download-",
) -> Response:
    """Download into a temporary file, stream it as an attachment, and always unlink it."""
    path = await asyncio.to_thread(_create_temp_file, prefix)
    try:
        await fetch(path)
    except Exception, asyncio.CancelledError:
        await asyncio.to_thread(path.unlink, missing_ok=True)
        raise
    encoded = quote(filename, safe="")
    return TemporaryFileResponse(
        path,
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{encoded}"},
        media_type="application/octet-stream",
    )


def safe_component(name: str) -> bool:
    return safe_workspace_component(name) and ":" not in name and "%" not in name


def valid_file_path(path: str) -> bool:
    root, *parts = path.split("/")
    return root in {"files", "artifacts"} and bool(parts) and all(map(safe_component, parts))
