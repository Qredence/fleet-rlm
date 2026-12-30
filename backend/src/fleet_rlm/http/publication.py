"""Share thread files, answers and edits with a project."""

import hashlib
import unicodedata
from datetime import datetime
from pathlib import Path
from uuid import UUID

from fastapi import HTTPException, UploadFile
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from fleet_rlm.db import projects as catalog
from fleet_rlm.db.models import ProjectFile, ProjectMember, Session
from fleet_rlm.http.dependencies import safe_component
from fleet_rlm.http.stored_files import store_bytes
from fleet_rlm.runtime import Runtime


class Version(BaseModel, from_attributes=True):
    id: UUID
    project_id: UUID
    path: str
    revision: int
    sha256: str
    size_bytes: int
    source_kind: str
    source_session_id: UUID | None
    source_file_id: UUID | None
    source_run_id: UUID | None
    dependency_ids: list[UUID] | None
    created_at: datetime
    freshness: catalog.Freshness | None = None


def checked_path(raw: str) -> str:
    path = unicodedata.normalize("NFC", raw)
    folder, _, name = path.partition("/")
    if (
        folder not in {"sources", "results", "notes"}
        or not safe_component(name)
        or name.startswith("inline-message-")
    ):
        raise HTTPException(422, "Use sources, results or notes followed by one safe filename")
    return path


def result_path(session_id: UUID, path: str) -> str:
    """Where a turn's result goes in its project. Each thread path has its own project path."""
    name = Path(path)
    suffix = hashlib.sha256(f"{session_id}/{path}".encode()).hexdigest()[:20]
    stem = name.stem.encode()[:140].decode(errors="ignore")
    filename = unicodedata.normalize("NFC", f"{stem}-{suffix}{name.suffix[:16].rstrip()}")
    if filename.startswith("inline-message-"):
        filename = f"result-{filename}"
    return f"results/{filename if safe_component(filename) else f'result-{suffix}'}"


def version_of(row: ProjectFile, freshness: catalog.Freshness | None = None) -> Version:
    return Version.model_validate(row).model_copy(update={"freshness": freshness})


async def _saved(db: AsyncSession, row: ProjectFile) -> Version:
    verdicts = await catalog.freshness(db, row.project_id, row.revision, [row])
    return version_of(row, verdicts[row.id])


async def save_to_project(
    project_id: UUID, payload: catalog.Save, runtime: Runtime, *, user_id: str
) -> Version:
    source = payload.source
    async with runtime.sessionmaker() as db:
        await catalog.assert_project_member(db, project_id, user_id)
        session = await db.scalar(
            select(Session)
            .join(ProjectMember, ProjectMember.project_id == Session.project_id)
            .where(
                Session.id == source.session_id,
                ProjectMember.user_id == user_id,
                Session.deleting.is_(False),
            )
        )
        if session is None or session.project_id != project_id:
            raise catalog.ProjectError("Source not found", 404)
        content = (
            await catalog.reviewed_answer(db, source)
            if isinstance(source, catalog.AnswerSource)
            else None
        )
    answer = await store_bytes(runtime, content, payload.path) if content is not None else None
    async with runtime.sessionmaker.begin() as db:
        return await _saved(
            db, await catalog.save_file(db, project_id, payload, answer, user_id=user_id)
        )


async def save_edit(
    project_id: UUID,
    file_id: UUID,
    upload: UploadFile,
    runtime: Runtime,
    *,
    user_id: str,
) -> Version:
    async with runtime.sessionmaker() as db:
        await catalog.assert_project_member(db, project_id, user_id)
        path = (await catalog.get_file(db, project_id, file_id, user_id=user_id)).path
    content = await upload.read()  # The route bounds the body.
    if len(content) > catalog.MAX_EDIT_BYTES:
        raise HTTPException(413, "File exceeds 20 MiB")
    stored = await store_bytes(runtime, content, path)
    async with runtime.sessionmaker.begin() as db:
        return await _saved(
            db, await catalog.save_edit(db, project_id, file_id, stored, user_id=user_id)
        )
