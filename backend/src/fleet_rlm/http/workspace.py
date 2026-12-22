"""Sessions, transcripts, files, memories, and skills."""

import asyncio
import logging
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Annotated, Any, Literal
from urllib.parse import quote, urlencode
from uuid import UUID

from fastapi import APIRouter, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi import File as Upload
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import case, func, select, update
from sqlalchemy.dialects.postgresql import distinct_on, insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from .. import chatgpt_plan
from .. import db as store
from .. import memory as memories_api
from ..activity import public_transcript
from ..db.models import ProjectSkill
from ..db.projects import MAX_EDIT_BYTES, lock_active_project, lock_member
from ..interpreter import (
    AsyncSandbox,
    DaytonaError,
    SandboxStartupError,
    get_running_sandbox,
)
from ..skills import MAX_SKILL_BYTES
from ..storage import ObjectStorage, StorageError, StorageIntegrityError, StorageObjectMissing
from ..workspace_files import (
    WorkspaceBrowseLimit,
    list_workspace_files,
    read_browsable_workspace_file,
)
from . import memory_evaluations
from .dependencies import (
    DbDep,
    Runtime,
    RuntimeDep,
    _local_chatgpt,
    _safe_component,
    _session,
    _skill_registry,
    _TemporaryFileResponse,
    _try_object_cleanup,
    _valid_file_path,
    release_deleting_session,
)
from .models import (
    ChatModel,
    ReasoningEffort,
    _applied_effort,
    _chat_defaults,
    _effective_settings,
    _primary_chat_model,
    _request_decision_lm,
    _workspace_sub_lm,
)

router = APIRouter()
_LOG = logging.getLogger(__name__)


class SessionCreate(BaseModel):
    project_id: UUID | None = None
    title: str = Field(default="New session", min_length=1)


class ReasoningOverride(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str
    effort: ReasoningEffort


class SessionEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = None
    model_override: str | None = None
    reasoning_override: ReasoningOverride | None = None


class SessionView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    project_id: UUID | None = None
    title: str
    model_override: str | None = None
    reasoning_override: ReasoningOverride | None = None
    daytona_sandbox_id: str | None = None
    deleting: bool = False
    created_at: datetime
    updated_at: datetime
    # The latest turn's status, so lists can show which threads work or need attention.
    last_run_status: Literal["running", "completed", "failed", "cancelled"] | None = None


async def _session_views(db: AsyncSession, sessions: list[store.Session]) -> list[SessionView]:
    if not sessions:
        return []
    latest = (
        select(store.Run.session_id, store.Run.status)
        .where(
            store.Run.session_id.in_([session.id for session in sessions]),
            store.Run.parent_run_id.is_(None),
        )
        .order_by(store.Run.session_id, store.Run.id.desc())
        .ext(distinct_on(store.Run.session_id))
    )
    statuses = {row.session_id: row.status for row in await db.execute(latest)}
    return [
        SessionView.model_validate(session).model_copy(
            update={"last_run_status": statuses.get(session.id)}
        )
        for session in sessions
    ]


class FileView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    session_id: UUID
    path: str
    version: str
    sha256: str
    size_bytes: int
    kind: str
    origin_run_id: UUID | None = None
    created_at: datetime


class SkillView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    name: str
    description: str


class SkillDetail(SkillView):
    body: str


class SkillInstall(BaseModel):
    path: str = Field(min_length=1, max_length=4096)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class MemoryView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    session_id: UUID | None
    source_run_id: UUID | None
    skill_name: str | None
    procedure_scope: store.MemoryScope | None
    suggested_scope: store.MemoryScope | None
    content: str
    approved: bool
    created_at: datetime
    evaluation_available: bool | None = None
    evaluation_job_id: UUID | None = None
    origin_session_id: UUID | None = None
    origin_run_id: UUID | None = None
    project_id: UUID | None = None

    @field_validator("content")
    @classmethod
    def display_fact(cls, content: str) -> str:
        return memories_api.memory_fact(content)


class MemoryEdit(BaseModel):
    content: str | None = Field(default=None, min_length=1)
    approved: bool | None = None
    use_proposal_from: UUID | None = None
    procedure_scope: store.MemoryScope | None = None


class RefineTurnView(BaseModel):
    memory: MemoryView | None


async def _require_idle(db: AsyncSession, session_id: UUID) -> None:
    if await db.scalar(
        select(store.Run.id).where(
            store.Run.session_id == session_id,
            store.Run.parent_run_id.is_(None),
            store.Run.status == "running",
        )
    ):
        raise HTTPException(409, "Session already has a running turn")


@router.post("/sessions", status_code=201)
async def create_session(db: DbDep, payload: SessionCreate | None = None) -> SessionView:
    payload = payload or SessionCreate()
    async with db.begin():
        session = await store.insert_session(db, title=payload.title, project_id=payload.project_id)
    return SessionView.model_validate(session)


@router.get("/sessions")
async def list_sessions(
    db: DbDep,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    project_id: UUID | None = None,
    standalone: bool = False,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[SessionView]:
    query = select(store.Session)
    if project_id:
        if standalone:
            raise HTTPException(422, "Choose either project_id or standalone")
        query = query.where(store.Session.project_id == project_id)
    elif standalone:
        query = query.where(store.Session.project_id.is_(None))
    sessions = await db.scalars(
        query.order_by(store.Session.updated_at.desc(), store.Session.id.desc())
        .offset(offset)
        .limit(limit)
    )
    return await _session_views(db, list(sessions))


@router.get("/sessions/{session_id}")
async def get_session(session_id: UUID, db: DbDep) -> SessionView:
    session = await db.get(store.Session, session_id)
    if session is None:
        raise store.SessionNotFoundError(session_id)
    return (await _session_views(db, [session]))[0]


@router.get("/chat-model")
async def preview_chat_model(
    request: Request, response: Response, runtime: RuntimeDep, model: str | None = None
) -> ChatModel:
    """Resolve supported effort choices before creating a thread."""
    settings = await _effective_settings(runtime)
    _, defaults = await _chat_defaults(request, runtime)
    response.headers["Cache-Control"] = "private, no-store"
    return await _primary_chat_model(runtime, settings, model, defaults.get("primary"))


@router.get("/sessions/{session_id}/chat-model")
async def get_chat_model(
    session_id: UUID, request: Request, response: Response, runtime: RuntimeDep
) -> ChatModel:
    session = await store.get_session_or_raise(runtime.sessionmaker, session_id)
    model = await preview_chat_model(request, response, runtime, session.model_override)
    return model.model_copy(update={"effort": _applied_effort(model, session.reasoning_override)})


async def _session_edit_changes(
    payload: SessionEdit, request: Request, runtime: Runtime
) -> dict[str, Any]:
    if not payload.model_fields_set:
        raise HTTPException(422, "At least one field to update is required")
    changes: dict[str, Any] = {}
    if "title" in payload.model_fields_set:
        if payload.title is None:
            raise HTTPException(422, "Session title cannot be null")
        title = payload.title.strip()
        if not 1 <= len(title) <= 200:
            raise HTTPException(422, "Session title must be between 1 and 200 characters")
        changes["title"] = title
    if "model_override" in payload.model_fields_set:
        override = payload.model_override.strip() if payload.model_override is not None else ""
        if chatgpt_plan.is_plan_model(override):
            service = _local_chatgpt(request, runtime)
            if service is None:
                raise HTTPException(403, "ChatGPT plan models are available on local Fleet only")
            await asyncio.to_thread(service.validate_model, override)
        changes["model_override"] = override or None
    return changes


@router.patch("/sessions/{session_id}")
async def edit_session(
    session_id: UUID, payload: SessionEdit, db: DbDep, request: Request, runtime: RuntimeDep
) -> SessionView:
    changes = await _session_edit_changes(payload, request, runtime)
    conditions = [store.Session.id == session_id, store.Session.deleting.is_(False)]
    if "reasoning_override" in payload.model_fields_set:
        reasoning = payload.reasoning_override
        if reasoning is not None:
            session = await store.get_session_or_raise(runtime.sessionmaker, session_id)
            settings = await _effective_settings(runtime)
            _, defaults = await _chat_defaults(request, runtime)
            model = await _primary_chat_model(
                runtime,
                settings,
                changes.get("model_override", session.model_override),
                defaults.get("primary"),
            )
            if reasoning.model != model.id:
                raise HTTPException(409, "The active model changed. Select thinking effort again.")
            if reasoning.effort not in model.efforts:
                raise HTTPException(422, "This model does not support the selected thinking effort")
            conditions.append(
                store.Session.model_override.is_not_distinct_from(session.model_override)
            )
        changes["reasoning_override"] = reasoning.model_dump() if reasoning is not None else None
    elif "model_override" in changes:
        changes["reasoning_override"] = case(
            (store.Session.model_override.is_distinct_from(changes["model_override"]), None),
            else_=store.Session.reasoning_override,
        )
    async with db.begin():
        await lock_member(db, session_id)
        try:
            await store.lock_model_providers(db, (changes.get("model_override"),))
        except store.OptimizationConflictError as error:
            raise HTTPException(409, str(error)) from error
        session = await db.scalar(
            update(store.Session)
            .where(*conditions)
            .values(**changes, updated_at=func.now())
            .returning(store.Session)
        )
        if session is None:
            if len(conditions) > 2 and await db.get(store.Session, session_id) is not None:
                raise HTTPException(409, "The active model changed. Select thinking effort again.")
            raise store.SessionNotFoundError(session_id)
    return (await _session_views(db, [session]))[0]


@router.delete("/sessions/{session_id}", status_code=204)
async def delete_session(session_id: UUID, runtime: RuntimeDep) -> None:
    async with runtime.sessionmaker() as db, db.begin():
        session = await db.get(store.Session, session_id, with_for_update=store.SESSION_WRITE_LOCK)
        if session is None:
            raise store.SessionNotFoundError(session_id)
        if not session.deleting:
            await _require_idle(db, session_id)
            if store.upload_is_active(session):
                raise HTTPException(409, "Session already has an upload in progress")
            session.deleting = True
            session.upload_key = session.upload_started_at = None
        sandbox_id = session.daytona_sandbox_id
        pending_name = session.pending_sandbox_name
    try:
        await release_deleting_session(runtime, session_id, sandbox_id, pending_name)
    except (DaytonaError, SandboxStartupError, StorageError) as error:
        raise HTTPException(503, "Workspace deletion can be retried") from error


@router.get("/sessions/{session_id}/messages")
async def session_messages(
    session_id: UUID,
    request: Request,
    response: Response,
    runtime: RuntimeDep,
    limit: Annotated[int | None, Query(ge=1, le=50)] = None,
    before: UUID | None = None,
) -> list[dict]:
    await store.get_session_or_raise(runtime.sessionmaker, session_id)
    page_size = 25 if before is not None and limit is None else limit
    messages, next_before = await store.get_session_ui_message_page(
        runtime.sessionmaker, session_id, limit=page_size, before=before
    )
    if next_before is not None:
        path = request.url_for("session_messages", session_id=session_id).path
        params = urlencode({"limit": page_size, "before": str(next_before)})
        response.headers["Link"] = f'<{path}?{params}>; rel="prev"'
    return public_transcript(messages)


@router.post(
    "/sessions/{session_id}/files",
    status_code=201,
    max_body_size=100 * 1024 * 1024,
    form_limits={"max_files": 1, "max_fields": 4, "max_part_size": 64 * 1024},
)
async def upload_file(
    session_id: UUID, file: Annotated[UploadFile, Upload()], runtime: RuntimeDep
) -> FileView:
    name = file.filename or ""
    if not _safe_component(name):
        raise HTTPException(400, "Invalid filename")
    path = f"files/{name}"
    if path.startswith(store.INLINE_DOCUMENT_PREFIX):
        raise HTTPException(400, "This filename prefix is reserved for saved inline documents")

    key = ObjectStorage.new_key(session_id)
    async with runtime.sessionmaker() as db, db.begin():
        session = await lock_member(db, session_id)
        await _require_idle(db, session_id)
        if store.upload_is_active(session):
            raise HTTPException(409, "Session already has an upload in progress")
        session.upload_key = key
        session.upload_started_at = datetime.now(UTC)

    async def register(upload_id: str) -> None:
        await store.register_object_write(runtime.sessionmaker, session_id, key, upload_id)

    try:
        with TemporaryDirectory(prefix="fleet-upload-") as temporary:
            local = Path(temporary) / "upload"
            with local.open("wb") as destination:
                while chunk := await file.read(1024 * 1024):
                    destination.write(chunk)
            digest, size = await runtime.storage.put(key, local, register=register)
        record = await store.upsert_file_record(
            runtime.sessionmaker,
            session_id,
            path=path,
            sha256=digest,
            size_bytes=size,
            kind="input",
            object_key=key,
            expected_upload=key,
        )
    except (Exception, asyncio.CancelledError):
        with suppress(SQLAlchemyError):
            await store.release_upload(runtime.sessionmaker, session_id, key)
        raise
    finally:
        await _try_object_cleanup(runtime, session_id)
    return FileView.model_validate(record)


def _validate_editable_path(file_path: str) -> None:
    if not _valid_file_path(file_path):
        raise HTTPException(400, "Invalid file path")
    if file_path.startswith(store.INLINE_DOCUMENT_PREFIX):
        raise HTTPException(422, "Inline messages cannot be edited")
    if file_path.startswith("artifacts/") and file_path.rsplit("/", 1)[-1] == "SKILL.md":
        raise HTTPException(422, "SKILL.md artifacts are read-only")


async def _spool_bounded_upload(upload: UploadFile, destination_path: Path, limit: int) -> None:
    total = 0
    with destination_path.open("wb") as destination:
        while chunk := await upload.read(1024 * 1024):
            total += len(chunk)
            if total > limit:
                raise HTTPException(413, "File exceeds 20 MiB")
            destination.write(chunk)


async def _reserve_file_edit(
    runtime: Runtime, session_id: UUID, file_path: str, expected_sha256: str, key: str
) -> None:
    async with runtime.sessionmaker() as db, db.begin():
        session = await lock_member(db, session_id)
        await _require_idle(db, session_id)
        if store.upload_is_active(session):
            raise HTTPException(409, "Session already has an upload in progress")
        existing = await db.scalar(
            select(store.File).where(
                store.File.session_id == session_id, store.File.path == file_path
            )
        )
        if existing is None:
            raise HTTPException(404, "File not found")
        if existing.sha256 != expected_sha256:
            raise HTTPException(409, "File changed since it was opened")
        session.upload_key = key
        session.upload_started_at = datetime.now(UTC)


@router.put(
    "/sessions/{session_id}/files/{file_path:path}",
    max_body_size=MAX_EDIT_BYTES + 128 * 1024,
    form_limits={"max_files": 1, "max_fields": 4, "max_part_size": 64 * 1024},
)
async def save_edited_file(
    session_id: UUID,
    file_path: str,
    file: Annotated[UploadFile, Upload()],
    expected_sha256: Annotated[str, Form(pattern=r"^[0-9a-f]{64}$")],
    runtime: RuntimeDep,
) -> FileView:
    _validate_editable_path(file_path)
    key = ObjectStorage.new_key(session_id)
    await _reserve_file_edit(runtime, session_id, file_path, expected_sha256, key)

    async def register(upload_id: str) -> None:
        await store.register_object_write(runtime.sessionmaker, session_id, key, upload_id)

    try:
        with TemporaryDirectory(prefix="fleet-edit-") as temporary:
            local = Path(temporary) / "edit"
            await _spool_bounded_upload(file, local, MAX_EDIT_BYTES)
            digest, size = await runtime.storage.put(key, local, register=register)
        record = await store.replace_file_record(
            runtime.sessionmaker,
            session_id,
            expected_upload=key,
            expected_sha256=expected_sha256,
            path=file_path,
            sha256=digest,
            size_bytes=size,
            kind="artifact" if file_path.startswith("artifacts/") else "input",
            object_key=key,
        )
    except store.FileConflictError as error:
        with suppress(SQLAlchemyError):
            await store.release_upload(runtime.sessionmaker, session_id, key)
        raise HTTPException(409, str(error)) from error
    except FileNotFoundError as error:
        with suppress(SQLAlchemyError):
            await store.release_upload(runtime.sessionmaker, session_id, key)
        raise HTTPException(404, "File not found") from error
    except (Exception, asyncio.CancelledError):
        with suppress(SQLAlchemyError):
            await store.release_upload(runtime.sessionmaker, session_id, key)
        raise
    finally:
        await _try_object_cleanup(runtime, session_id)
    return FileView.model_validate(record)


@router.get("/sessions/{session_id}/files")
async def session_files(session_id: UUID, db: DbDep) -> list[FileView]:
    await _session(db, session_id)
    files = await db.scalars(
        select(store.File).where(store.File.session_id == session_id).order_by(store.File.path)
    )
    return [FileView.model_validate(file) for file in files]


class WorkspaceEntry(BaseModel):
    path: str
    size_bytes: int
    revision: str


def _browsable_workspace_path(path: str) -> bool:
    parts = path.split("/")
    return parts[0] != "artifacts" and ".git" not in parts and all(map(_safe_component, parts))


async def _browse_sandbox(runtime: Runtime, session_id: UUID) -> tuple[AsyncSandbox | None, int]:
    async with runtime.sessionmaker() as db:
        session = await _session(db, session_id)
        sandbox_id = session.daytona_sandbox_id
    if sandbox_id is None or session.sandbox_needs_cleanup:
        return None, 0
    effective = await _effective_settings(runtime)
    try:
        sandbox = await get_running_sandbox(runtime.daytona, sandbox_id)
    except DaytonaError:
        sandbox = None
    return sandbox, effective.daytona_exec_timeout_seconds


@router.get("/sessions/{session_id}/workspace")
async def browse_workspace(session_id: UUID, runtime: RuntimeDep) -> list[WorkspaceEntry]:
    sandbox, timeout = await _browse_sandbox(runtime, session_id)
    records = await store.list_session_files(runtime.sessionmaker, session_id)
    entries = {
        record.path: WorkspaceEntry(
            path=record.path, size_bytes=record.size_bytes, revision=record.sha256
        )
        for record in records
        if record.kind == "input" and _browsable_workspace_path(record.path)
    }
    if sandbox is None:
        return sorted(entries.values(), key=lambda value: value.path)
    try:
        workspace = await list_workspace_files(sandbox, timeout=timeout)
    except WorkspaceBrowseLimit as error:
        raise HTTPException(413, str(error)) from error
    except (DaytonaError, RuntimeError, ValueError):
        workspace = []
    for entry in workspace:
        if entry["path"] not in entries and _browsable_workspace_path(entry["path"]):
            entries[entry["path"]] = WorkspaceEntry.model_validate(entry)
    return sorted(entries.values(), key=lambda value: value.path)


@router.get("/sessions/{session_id}/workspace/{file_path:path}")
async def download_workspace_entry(
    session_id: UUID, file_path: str, runtime: RuntimeDep
) -> Response:
    if not _browsable_workspace_path(file_path):
        raise HTTPException(400, "Invalid workspace path")
    if _valid_file_path(file_path):
        try:
            stored = await _workspace_file(runtime, session_id, file_path)
        except HTTPException as error:
            if error.status_code != 404:
                raise
        else:
            if stored.size_bytes > 1024 * 1024:
                raise HTTPException(413, "Workspace file preview supports files up to 1 MiB")
            content = await _read_workspace_file(runtime, stored, max_bytes=1024 * 1024)
            return _workspace_response(file_path, content)
    sandbox, timeout = await _browse_sandbox(runtime, session_id)
    if sandbox is None:
        raise HTTPException(404, "File not found")
    try:
        content = await read_browsable_workspace_file(sandbox, file_path, timeout=timeout)
    except WorkspaceBrowseLimit as error:
        raise HTTPException(413, str(error)) from error
    if content is None:
        raise HTTPException(404, "File not found")
    return _workspace_response(file_path, content)


async def _workspace_file(runtime: Runtime, session_id: UUID, file_path: str) -> store.File:
    if not _valid_file_path(file_path):
        raise HTTPException(400, "Invalid workspace path")
    async with runtime.sessionmaker() as db:
        file = await db.scalar(
            select(store.File)
            .join(store.Session)
            .where(
                store.File.session_id == session_id,
                store.File.path == file_path,
                store.Session.deleting.is_(False),
            )
        )
        if file is None:
            await _session(db, session_id)
    if file is None:
        raise HTTPException(404, "File not found")
    return file


async def _copy_committed_file(
    runtime: Runtime,
    record: store.File,
    path: Path,
    *,
    max_bytes: int | None = None,
    expected_sha: str | None = None,
) -> None:
    for attempt in range(2):
        if expected_sha is not None and record.sha256 != expected_sha:
            raise StorageIntegrityError("The artifact changed")
        if max_bytes is not None and record.size_bytes > max_bytes:
            raise HTTPException(413, "Workspace file exceeds the preview size limit")
        try:
            await runtime.storage.download(
                record.object_key, path, sha256=record.sha256, size=record.size_bytes
            )
            return
        except StorageObjectMissing:
            if attempt:
                raise
            # A detached manifest snapshot can lose its object to a concurrent replacement.
            current = await _workspace_file(runtime, record.session_id, record.path)
            if current.object_key == record.object_key:
                raise
            record = current


async def _read_workspace_file(
    runtime: Runtime, record: store.File, *, max_bytes: int, expected_sha: str | None = None
) -> bytes:
    with TemporaryDirectory(prefix="fleet-read-") as temporary:
        path = Path(temporary) / "file"
        await _copy_committed_file(
            runtime, record, path, max_bytes=max_bytes, expected_sha=expected_sha
        )
        return path.read_bytes()


def _attachment_headers(file_path: str) -> dict[str, str]:
    filename = quote(file_path.rsplit("/", 1)[-1], safe="")
    return {"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"}


def _workspace_response(file_path: str, content: bytes) -> Response:
    return Response(
        content,
        media_type="application/octet-stream",
        headers=_attachment_headers(file_path),
    )


@router.get("/sessions/{session_id}/files/{file_path:path}")
async def download_file(session_id: UUID, file_path: str, runtime: RuntimeDep) -> Response:
    record = await _workspace_file(runtime, session_id, file_path)
    with NamedTemporaryFile(prefix="fleet-download-", delete=False) as temporary:
        path = Path(temporary.name)
    try:
        await _copy_committed_file(runtime, record, path)
    except (Exception, asyncio.CancelledError):
        await asyncio.to_thread(path.unlink, missing_ok=True)
        raise
    return _TemporaryFileResponse(
        path,
        headers=_attachment_headers(file_path),
        media_type="application/octet-stream",
    )


@router.get("/memories")
async def list_memories(
    db: DbDep,
    session_id: UUID | None = None,
    project_id: UUID | None = None,
    approved: bool | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    memory_id: UUID | None = None,
    q: Annotated[str, Query(max_length=200)] = "",
    kind: store.MemoryKind | None = None,
    # Project procedures list with session ones: neither is shared across the instance.
    scope: Literal["session", "global"] | None = None,
    before_id: UUID | None = None,
) -> list[MemoryView]:
    term = q.strip()
    if term and before_id is not None:
        raise HTTPException(422, "Search results cannot be paged with before_id")
    memories = await store.list_memories(
        db,
        session_id=session_id,
        project_id=project_id,
        approved=approved,
        memory_id=memory_id,
        kind=kind,
        scope=scope,
        before_id=before_id,
        q=term,
        limit=min(100, limit) if term else limit,
    )
    return await _memory_views(db, memories)


async def _memory_views(db: AsyncSession, memories: list[store.Memory]) -> list[MemoryView]:
    evaluations = await memory_evaluations.summaries(
        db, [memory.id for memory in memories if memory_evaluations.covered(memory)]
    )
    sources = {memory.session_id for memory in memories if memory.source_run_id is not None}
    members = select(store.Session.id, store.Session.project_id).where(
        store.Session.id.in_(sources), store.Session.project_id.is_not(None)
    )
    projects = {row.id: row.project_id for row in await db.execute(members)}
    return [
        MemoryView.model_validate(memory).model_copy(
            update={
                "project_id": memory.project_id or projects.get(memory.session_id),
                **evaluations.get(memory.id, {}),
            }
        )
        for memory in memories
    ]


@router.post("/memories/{memory_id}/evaluate", status_code=202)
async def evaluate_memory(
    memory_id: UUID, request: Request, runtime: RuntimeDep
) -> dict[str, UUID]:
    return {"job_id": await memory_evaluations.start(runtime, memory_id)}


async def _memory_evidence(
    runtime: Runtime,
    memory_id: UUID,
    payload: MemoryEdit,
) -> str | None:
    if payload.procedure_scope != "global" and payload.use_proposal_from is None:
        return None
    async with runtime.sessionmaker() as db:
        memory = await db.get(store.Memory, memory_id)
        if memory is None or not memory_evaluations.covered(memory):
            return None
        if not await memory_evaluations.available(db, memory):
            raise HTTPException(409, "Benchmark unavailable for this memory")
    _, snapshot = await memory_evaluations.snapshot(runtime)
    return snapshot["fingerprint"]


async def _apply_memory_proposal(
    db: AsyncSession, memory: store.Memory, job_id: UUID, fingerprint: str
):
    job = await db.get(store.OptimizationJob, job_id)
    evidence = memory_evaluations.report(job, fingerprint)
    versions = evidence.get("versions", {})
    if (
        memory.approved
        or job is None
        or job.memory_id != memory.id
        or evidence.get("offer_proposal") is not True
        or versions.get("current") != memory.content
    ):
        raise HTTPException(409, "This proposed text is no longer available for the pending memory")
    if not (proposal := versions.get("proposal")) or not memory_evaluations.qualifies(
        evidence, proposal
    ):
        raise HTTPException(409, "The proposed text requires qualifying evidence")
    memory.content = proposal


async def _check_global_approval(
    db: AsyncSession,
    memory: store.Memory,
    payload: MemoryEdit,
    content: str | None,
    fingerprint: str | None,
):
    if payload.procedure_scope != "global" or not memory_evaluations.covered(memory):
        return
    if content is not None and content != memory.content:
        raise HTTPException(422, "Save changes before approving globally")
    job = await memory_evaluations.latest_job(db, memory.id)
    evidence = memory_evaluations.report(job, fingerprint or "")
    if not memory_evaluations.qualifies(evidence, memory.content):
        raise HTTPException(
            409, "Evaluate this exact memory text and pass Global qualification first"
        )


async def _edit_memory_record(
    db: AsyncSession,
    memory: store.Memory,
    payload: MemoryEdit,
    content: str | None,
    fingerprint: str | None,
):
    if payload.use_proposal_from is not None:
        if fingerprint is None or content is not None or payload.approved is not None:
            raise HTTPException(422, "Apply a proposal as a separate review action")
        await _apply_memory_proposal(db, memory, payload.use_proposal_from, fingerprint)
        return
    if payload.procedure_scope is not None and (
        memory.source_run_id is None or memory.session_id is None
    ):
        raise HTTPException(422, "Scope can only be chosen for a procedure memory")
    await _check_global_approval(db, memory, payload, content, fingerprint)
    if payload.approved is not None:
        memory.approved = payload.approved
    if payload.procedure_scope is not None:
        memory.procedure_scope = payload.procedure_scope
    if content is not None and content != memory.content:
        memory.content = content
        if (
            memory.procedure_scope == "global"
            and memory_evaluations.covered(memory)
            and payload.procedure_scope != "global"
        ):
            memory.approved = False
    if not memory.approved and memory.procedure_scope in ("global", "project"):
        memory.procedure_scope = "session"
    if memory.source_run_id:
        await _set_procedure_owner(db, memory)


async def _set_procedure_owner(db: AsyncSession, memory: store.Memory) -> None:
    if memory.procedure_scope == "project":
        memory.project_id = await db.scalar(
            select(store.Session.project_id).where(store.Session.id == memory.session_id)
        )
        if memory.project_id is None:
            raise HTTPException(422, "Only a procedure from a project thread can be shared with it")
    else:
        memory.project_id = None
    if memory.project_id:
        await lock_active_project(db, memory.project_id)
    memory.origin_session_id = memory.session_id if memory.project_id else None
    memory.origin_run_id = memory.source_run_id if memory.project_id else None


@router.patch("/memories/{memory_id}")
async def edit_memory(
    memory_id: UUID,
    payload: MemoryEdit,
    db: DbDep,
    runtime: RuntimeDep,
) -> MemoryView:
    content = memories_api.memory_fact(payload.content) if payload.content is not None else None
    if content == "":
        raise HTTPException(422, "Memory content is required")
    if payload.procedure_scope is not None and payload.approved is not True:
        raise HTTPException(422, "Procedure scope requires explicit approval")
    if content is None and payload.approved is None and payload.use_proposal_from is None:
        raise HTTPException(422, "A content or approval change is required")
    fingerprint = await _memory_evidence(runtime, memory_id, payload)
    async with db.begin():
        memory = await db.get(store.Memory, memory_id, with_for_update=True)
        if memory is None:
            raise HTTPException(404, "Memory not found")
        if memory.origin_run_id and memory.project_id and memory.source_run_id is None:
            # Detached procedures have no live session to fall back to on revocation.
            if payload.procedure_scope not in (None, "project") or payload.use_proposal_from:
                raise HTTPException(422, "A retained procedure belongs to its project")
            if payload.approved:
                await lock_active_project(db, memory.project_id)
            memory.procedure_scope = "project"
            if payload.approved is not None:
                memory.approved = payload.approved
            if content is not None:
                memory.content = content
        else:
            await _edit_memory_record(db, memory, payload, content, fingerprint)
        # Include evaluation state for the review UI. A failed lookup rolls the edit back,
        # so an applied proposal stays retryable.
        [view] = await _memory_views(db, [memory])
    return view


@router.delete("/memories/{memory_id}", status_code=204)
async def delete_memory(memory_id: UUID, db: DbDep) -> None:
    async with db.begin():
        memory = await db.get(store.Memory, memory_id)
        if memory is None:
            raise HTTPException(404, "Memory not found")
        await db.delete(memory)


@router.post("/sessions/{session_id}/runs/{run_id}/refine")
async def refine_turn(session_id: UUID, run_id: UUID, runtime: RuntimeDep) -> RefineTurnView:
    source = await store.get_turn_for_refinement(runtime.sessionmaker, session_id, run_id)
    if source is None:
        raise HTTPException(404, "Turn not found")
    run, existing = source
    if run.status != "completed":
        raise HTTPException(409, "Only completed turns can be refined")
    if existing is not None:
        return RefineTurnView(memory=MemoryView.model_validate(existing))
    skills, observations = memories_api.refinement_evidence(run.ui_parts)
    if not observations:
        raise HTTPException(409, "This turn has no saved RLM telemetry")
    effective = await _effective_settings(runtime)
    try:
        async with asyncio.timeout(30):
            draft = await memories_api.refine_turn(
                run.prompt, skills, observations, lm=await _workspace_sub_lm(runtime, effective)
            )
    except memories_api.UngroundedMemoryError as error:
        _LOG.warning("Refinement rejected for %s (%s)", run.id, error)
        draft = None
    except TimeoutError as error:
        raise HTTPException(504, "Refinement timed out. Try again.") from error
    except Exception as error:
        _LOG.warning("Refinement failed for %s (%s)", run.id, type(error).__name__)
        raise HTTPException(502, "Fleet could not refine this turn. Try again.") from error
    if draft is None:
        return RefineTurnView(memory=None)
    suggested_scope: store.MemoryScope = "session"
    try:
        async with asyncio.timeout(5):
            suggested_scope = await memories_api.recommend_procedure_scope(
                draft, lm=await _request_decision_lm(runtime, effective)
            )
    except Exception as error:
        _LOG.warning(
            "Procedure scope recommendation failed for %s (%s)", run.id, type(error).__name__
        )
    memory = await store.save_turn_memory(
        runtime.sessionmaker,
        session_id,
        run_id,
        content=draft.content,
        skill_name=draft.skill_name,
        suggested_scope=suggested_scope,
    )
    return RefineTurnView(memory=MemoryView.model_validate(memory))


@router.get("/skills")
async def list_skills(runtime: RuntimeDep, project_id: UUID | None = None) -> list[SkillView]:
    registry = await _skill_registry(runtime, project_id)
    return [
        SkillView.model_validate(skill) for skill in registry.available_skills(runtime.settings)
    ]


@router.get("/skills/{name}")
async def get_skill(name: str, runtime: RuntimeDep, project_id: UUID | None = None) -> SkillDetail:
    registry = await _skill_registry(runtime, project_id)
    skill = registry.pin_names().get(name)
    if skill and not skill.unavailable_reason(runtime.settings):
        return SkillDetail.model_validate(skill)
    raise HTTPException(404, "Skill not found")


@router.post("/sessions/{session_id}/skills", status_code=201)
async def install_skill(session_id: UUID, payload: SkillInstall, runtime: RuntimeDep) -> SkillView:
    if not payload.path.startswith("artifacts/") or not payload.path.endswith("/SKILL.md"):
        raise HTTPException(400, "Only generated SKILL.md artifacts can be installed")
    file = await _workspace_file(runtime, session_id, payload.path)
    if file.kind != "artifact":
        raise HTTPException(400, "Only generated SKILL.md artifacts can be installed")
    if file.size_bytes > MAX_SKILL_BYTES:
        raise HTTPException(413, "SKILL.md must be at most 64 KiB")
    if file.sha256 != payload.sha256:
        raise HTTPException(409, "The artifact changed. Reopen its preview and try again.")
    try:
        content = await _read_workspace_file(
            runtime, file, max_bytes=MAX_SKILL_BYTES, expected_sha=payload.sha256
        )
    except StorageIntegrityError as error:
        raise HTTPException(
            409, "The artifact changed. Reopen its preview and try again."
        ) from error
    try:
        skill = runtime.skills.validate_install(content)
    except FileExistsError as error:
        raise HTTPException(409, str(error)) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    try:
        member = await store.get_session_or_raise(runtime.sessionmaker, session_id)
        if member.project_id:
            await _install_project_skill(
                runtime, session_id, member.project_id, skill.name, content
            )
        else:
            await store.install_skill(runtime.sessionmaker, skill.name, content)
    except store.InstalledSkillConflictError as error:
        raise HTTPException(409, str(error)) from error
    return SkillView.model_validate(skill)


async def _install_project_skill(
    runtime: RuntimeDep, session_id: UUID, project_id: UUID, name: str, content: bytes
) -> None:
    registry = await _skill_registry(runtime)
    if name in registry.pin_names():
        raise HTTPException(409, "Skill already exists in the workspace")
    async with runtime.sessionmaker.begin() as db:
        await lock_member(db, session_id)
        body = content.decode()
        await db.execute(
            insert(ProjectSkill)
            .values(project_id=project_id, name=name, markdown=body)
            .on_conflict_do_nothing()
        )
        stored = await db.get(ProjectSkill, (project_id, name))
        if not stored or stored.markdown != body:
            raise HTTPException(409, "Project Skill name already in use")
