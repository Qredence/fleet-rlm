"""Store verified objects, and fill and publish a session's workspace."""

import asyncio
import hashlib
from contextlib import AsyncExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

import dspy

from fleet_rlm.config import Settings
from fleet_rlm.db import models, sessions
from fleet_rlm.runtime import Runtime
from fleet_rlm.sandbox.daytona import (
    WORKSPACE,
    AsyncSandbox,
    DaytonaError,
    SandboxStartupError,
    StaleImageError,
    allocate_session_sandbox,
    discard_sandbox,
    prepare_sandbox,
    retire_session_sandbox,
    reusable_session_sandbox,
)
from fleet_rlm.sandbox.files import (
    download_workspace_file,
    list_new_artifacts,
    publication_candidates,
    reconcile_managed_workspace,
    reset_managed_workspace,
    stage_prior_prompt,
    valid_file_path,
    verify_staged_files,
)
from fleet_rlm.storage import StorageError, StorageIntegrityError
from fleet_rlm.tracing import record
from fleet_rlm.tracing import span as workspace_span
from fleet_rlm.turn.state import ToolGuidanceError, Turn, guided, parse_tool_uuid

_SEARCHABLE_SUFFIXES = {
    ".txt",
    ".md",
    ".markdown",
    ".csv",
    ".tsv",
    ".json",
    ".jsonl",
    ".py",
    ".yaml",
    ".yml",
    ".log",
}
_SEARCHABLE_BYTES = 65536


def _describe(path: Path, searchable_as: str | None) -> models.StoredObject:
    with path.open("rb") as body:
        digest = hashlib.file_digest(body, "sha256").hexdigest()
        size = body.tell()
        body.seek(0)
        start = body.read(_SEARCHABLE_BYTES)
    text = None
    if searchable_as and Path(searchable_as).suffix.lower() in _SEARCHABLE_SUFFIXES:
        text = start.decode("utf-8", "replace") if start and b"\x00" not in start else None
    return models.StoredObject(
        key=f"objects/{uuid4()}", sha256=digest, size_bytes=size, search_text=text
    )


async def store_file(
    runtime: Runtime,
    path: Path,
    *,
    searchable_as: str | None = None,
    expected_digest: str | None = None,
) -> models.StoredObject:
    """Record an object, upload it and check the stored bytes.

    The record comes first, so a sweep finds the bytes of an upload that never became a file.
    Pass the file's name when a project may share it, so that project search can read it.
    """
    stored = await asyncio.to_thread(_describe, path, searchable_as)
    if expected_digest is not None and stored.sha256 != expected_digest:
        raise StorageIntegrityError("Artifact changed during publication")
    async with runtime.sessionmaker.begin() as db:
        db.add(stored)
    await runtime.storage.put(stored.key, path, sha256=stored.sha256, size=stored.size_bytes)
    return stored


async def store_bytes(
    runtime: Runtime, content: bytes, searchable_as: str | None
) -> models.StoredObject:
    with TemporaryDirectory(prefix="fleet-save-") as directory:
        path = Path(directory) / "content"
        await asyncio.to_thread(path.write_bytes, content)
        return await store_file(runtime, path, searchable_as=searchable_as)


async def chat_sandbox(
    runtime: Runtime,
    session: models.Session,
    settings: Settings,
    *,
    owner_run_id: UUID,
) -> AsyncSandbox:
    existing_sandbox_id = session.daytona_sandbox_id
    if existing_sandbox_id:
        if session.sandbox_needs_cleanup:
            try:
                await retire_session_sandbox(runtime.daytona, existing_sandbox_id)
            except DaytonaError as error:
                raise SandboxStartupError(
                    "Could not retire the previous Daytona workspace"
                ) from error
        elif sandbox := await reusable_session_sandbox(runtime.daytona, existing_sandbox_id):
            return sandbox
    name, recovering = await sessions.reserve_session_sandbox(
        runtime.sessionmaker, session.id, owner_run_id, expected=existing_sandbox_id
    )
    sandbox = await allocate_session_sandbox(runtime.daytona, settings, name, recovering=recovering)
    # The pending name stays recoverable until the workspace itself is ready.
    try:
        await prepare_sandbox(sandbox)
    except StaleImageError:
        # Release the pending name so the next turn can create from the corrected image.
        await discard_sandbox(runtime.daytona, sandbox.id)
        raise
    # A stale worker leaves the reservation for the next owner to reconcile.
    _, won = await sessions.rebind_session_sandbox(
        runtime.sessionmaker,
        session.id,
        sandbox.id,
        expected=existing_sandbox_id,
        owner_run_id=owner_run_id,
        allocation_name=name,
    )
    if not won:
        raise SandboxStartupError("The Daytona workspace binding changed during startup")
    return sandbox


def file_manifest(file: models.File | models.StagedFile) -> dict:
    return {
        "path": file.path,
        "kind": file.kind,
        "sha256": file.object.sha256,
        "size_bytes": file.object.size_bytes,
    }


def published_manifest(files: list[models.File], artifacts: list[models.StagedFile]) -> list[dict]:
    """List the session's files as they stand once these artifacts are committed."""
    updated = {file.path: file_manifest(file) for file in files}
    for path in sessions.replaced_file_paths(updated, (artifact.path for artifact in artifacts)):
        del updated[path]
    updated.update((artifact.path, file_manifest(artifact)) for artifact in artifacts)
    return sorted(updated.values(), key=lambda file: file["path"])


async def hydrate_workspace(
    runtime: Runtime,
    sandbox: AsyncSandbox,
    files: list[models.File],
    timeout: int,
    *,
    reused: bool = False,
) -> int:
    if any(not valid_file_path(file.path) for file in files):
        raise StorageError("Invalid durable workspace path")
    metadata = {file.path: (file.sha256, file.size_bytes) for file in files}
    if reused and files:
        matched = await reconcile_managed_workspace(sandbox, metadata, timeout=timeout)
        files = [file for file in files if file.path not in matched]
    else:
        await reset_managed_workspace(sandbox, timeout=timeout)
    with TemporaryDirectory(prefix="fleet-hydrate-") as temporary:
        remaining = iter(files)

        async def restore(worker: int) -> None:
            local = Path(temporary) / str(worker)
            for file in remaining:
                digest, size = metadata[file.path]
                await runtime.storage.download(file.object_key, local, sha256=digest, size=size)
                async with asyncio.timeout(timeout):
                    await sandbox.fs.upload_file(local, f"{WORKSPACE}/{file.path}", atomic=True)

        try:
            async with asyncio.TaskGroup() as workers:
                for worker in range(min(4, len(files))):
                    workers.create_task(restore(worker))
        except ExceptionGroup as failures:
            # Preserve the transfer error and its cause after sibling transfers stop.
            error = failures.exceptions[0]
            raise error from error.__cause__
    expected = {f"{WORKSPACE}/{file.path}": metadata[file.path] for file in files}
    await verify_staged_files(sandbox, expected, timeout=timeout)
    return len(files)


async def retain_inline_documents(runtime: Runtime, turn: Turn) -> None:
    async with runtime.sessionmaker() as db:
        run_ids = await sessions.list_unpublished_inline_documents(db, turn.session_id)
    if len(turn.prompt) > models.INLINE_DOCUMENT_MIN_CHARS:
        run_ids.append(turn.run_id)
    if not run_ids:
        return
    files = []
    for run_id in run_ids:
        prompt = (
            turn.prompt
            if run_id == turn.run_id
            else await sessions.get_session_prior_prompt(
                runtime.sessionmaker, turn.session_id, run_id
            )
        )
        path = sessions.inline_document_path(run_id)
        stored = await store_bytes(runtime, prompt.encode(), None)
        files.append(models.StagedFile(path, "input", stored))
    async with runtime.sessionmaker.begin() as db:
        await sessions.publish_turn_inputs(db, turn.session_id, turn.run_id, files)


def session_tools(
    sessionmaker: models.SessionFactory,
    session_id: UUID,
    sandbox: AsyncSandbox,
    prior_turns: list[dict[str, str]],
    history_files: AsyncExitStack,
    timeout: int,
) -> list[dspy.Tool]:
    async def list_saved_results(before: str = "") -> list[dict[str, str]]:
        """List saved answers in this session. Pass the last run_id as before for older answers."""
        cursor = (
            parse_tool_uuid(before, "Use a run_id from list_saved_results or omit before")
            if before
            else None
        )
        return await sessions.list_saved_results(sessionmaker, session_id, cursor)

    async def open_saved_result(run_id: str) -> str:
        """Get a Daytona file containing a saved answer from list_saved_results."""
        parsed = parse_tool_uuid(run_id, "Use a run_id from list_saved_results")
        answer = await guided(sessions.get_saved_result(sessionmaker, session_id, parsed))
        return await history_files.enter_async_context(
            stage_prior_prompt(
                sandbox, answer, run_id=run_id, timeout=timeout, source_kind="result"
            )
        )

    tools = [dspy.Tool(list_saved_results), dspy.Tool(open_saved_result)]

    allowed = {entry["user_run_id"] for entry in prior_turns if "user_run_id" in entry}
    if not allowed:
        return tools
    paths: dict[str, str] = {}
    lock = asyncio.Lock()

    async def open_prior_user_message(run_id: str) -> str:
        """Get a Daytona file with the full user message for a user_run_id from prior_turns."""
        if run_id not in allowed:
            raise ToolGuidanceError("Use a user_run_id from prior_turns")
        async with lock:
            if run_id not in paths:
                prompt = await guided(
                    sessions.get_session_prior_prompt(sessionmaker, session_id, UUID(run_id))
                )
                paths[run_id] = await history_files.enter_async_context(
                    stage_prior_prompt(sandbox, prompt, run_id=run_id, timeout=timeout)
                )
            return paths[run_id]

    return [*tools, dspy.Tool(open_prior_user_message)]


async def stage_turn_artifacts(
    runtime: Runtime,
    turn: Turn,
    sandbox: AsyncSandbox,
    settings: Settings,
    known_files: dict[str, tuple[str, int]],
) -> list[models.StagedFile]:
    artifacts: list[models.StagedFile] = []

    with (
        workspace_span("fleet.workspace.publish") as publication,
        TemporaryDirectory(prefix="fleet-publish-") as temporary,
    ):
        local = Path(temporary) / "file"
        discovered = await list_new_artifacts(sandbox, known_files, settings=settings)
        pending = publication_candidates(discovered, settings)
        for path, expected_digest, expected_size in pending:
            await download_workspace_file(
                sandbox,
                path,
                local,
                timeout=settings.daytona_exec_timeout_seconds,
                expected_size=expected_size,
            )
            stored = await store_file(
                runtime, local, searchable_as=path, expected_digest=expected_digest
            )
            artifacts.append(models.StagedFile(path, "artifact", stored))
        if publication is not None:
            record(publication.set_attribute, "fleet.file_count", len(artifacts))
    return artifacts
