"""FastAPI dependencies and request helpers that several routers share."""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

from fastapi import Depends, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import AfterValidator
from pydantic_core import PydanticCustomError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.types import Receive, Scope, Send

from .. import db as store
from ..db.models import ProjectSkill
from ..interpreter import safe_workspace_component
from ..runtime import Runtime
from ..skills import SkillRegistry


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
    rows = await store.list_installed_skills(runtime.sessionmaker)
    documents: list[bytes] = []
    if project_id is not None:
        async with runtime.sessionmaker() as db:
            documents.extend(
                body.encode()
                for body in await db.scalars(
                    select(ProjectSkill.markdown).where(ProjectSkill.project_id == project_id)
                )
            )
    documents.extend(row.markdown.encode() for row in rows)
    return await asyncio.to_thread(runtime.skills.with_installed, documents)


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


async def require_session(db: AsyncSession, session_id: UUID) -> store.Session:
    session = await db.get(store.Session, session_id)
    if session is None or session.deleting:
        raise store.SessionNotFoundError(session_id)
    return session


async def require_idle(db: AsyncSession, session: store.Session) -> None:
    if await db.scalar(
        select(store.Run.id).where(
            store.Run.session_id == session.id,
            store.Run.parent_run_id.is_(None),
            store.Run.status == "running",
        )
    ):
        raise HTTPException(409, "Session already has a running turn")
    if store.upload_is_active(session):
        raise HTTPException(409, "Session already has an upload in progress")


class TemporaryFileResponse(FileResponse):
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await asyncio.to_thread(Path(self.path).unlink, missing_ok=True)


def safe_component(name: str) -> bool:
    return safe_workspace_component(name) and ":" not in name and "%" not in name


def valid_file_path(path: str) -> bool:
    root, *parts = path.split("/")
    return root in {"files", "artifacts"} and bool(parts) and all(map(safe_component, parts))
