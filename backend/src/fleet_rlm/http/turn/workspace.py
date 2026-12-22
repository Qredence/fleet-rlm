"""Sandbox, workspace files, and artifact staging for a chat turn."""

import asyncio
from contextlib import AsyncExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

import dspy

from ... import db as store
from ...config import Settings
from ...interpreter import (
    WORKSPACE,
    AsyncSandbox,
    DaytonaError,
    SandboxStartupError,
    StaleImageError,
    allocate_session_sandbox,
    delete_sandbox_by_id,
    discard_sandbox,
    prepare_sandbox,
    reusable_session_sandbox,
)
from ...runtime import Runtime
from ...storage import ObjectStorage, StorageError
from ...tracing import record
from ...tracing import span as workspace_span
from ...workspace_files import (
    ArtifactSizeMismatch,
    download_workspace_file,
    list_new_artifacts,
    publication_candidates,
    reconcile_managed_workspace,
    reset_managed_workspace,
    stage_prior_prompt,
    verify_staged_files,
)
from ..dependencies import valid_file_path
from .state import Turn


async def chat_sandbox(
    runtime: Runtime,
    session: store.Session,
    settings: Settings,
    *,
    owner_run_id: UUID,
) -> AsyncSandbox:
    existing_sandbox_id = session.daytona_sandbox_id
    if existing_sandbox_id:
        if session.sandbox_needs_cleanup:
            try:
                await delete_sandbox_by_id(runtime.daytona, existing_sandbox_id)
            except DaytonaError as error:
                raise SandboxStartupError(
                    "Could not retire the previous Daytona workspace"
                ) from error
        elif sandbox := await reusable_session_sandbox(runtime.daytona, existing_sandbox_id):
            return sandbox
    name, recovering = await store.reserve_session_sandbox(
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
    _, won = await store.rebind_session_sandbox(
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


def file_manifest(file: store.File) -> dict:
    return {
        "path": file.path,
        "kind": file.kind,
        "sha256": file.sha256,
        "size_bytes": file.size_bytes,
    }


def published_manifest(files: list[store.File], artifacts: list[store.StagedFile]) -> list[dict]:
    """List the session's files as they stand once these artifacts are committed."""
    updated = {file.path: file_manifest(file) for file in files}
    for path in store.replaced_file_paths(updated, (artifact["path"] for artifact in artifacts)):
        del updated[path]
    for artifact in artifacts:
        updated[artifact["path"]] = {
            field: value for field, value in artifact.items() if field != "object_key"
        }
    return sorted(updated.values(), key=lambda file: file["path"])


async def hydrate_workspace(
    runtime: Runtime,
    sandbox: AsyncSandbox,
    files: list[store.File],
    timeout: int,
    *,
    reused: bool = False,
) -> int:
    if any(not valid_file_path(file.path) for file in files):
        raise StorageError("Invalid durable workspace path")
    if reused and files:
        matched = await reconcile_managed_workspace(
            sandbox, {file.path: (file.sha256, file.size_bytes) for file in files}, timeout=timeout
        )
        files = [file for file in files if file.path not in matched]
    else:
        await reset_managed_workspace(sandbox, timeout=timeout)
    targets = {f"{WORKSPACE}/{file.path}": file for file in files}
    with TemporaryDirectory(prefix="fleet-hydrate-") as temporary:
        remaining = iter(targets.items())

        async def restore(worker: int) -> None:
            local = Path(temporary) / str(worker)
            for path, file in remaining:
                await runtime.storage.download(
                    file.object_key, local, sha256=file.sha256, size=file.size_bytes
                )
                async with asyncio.timeout(timeout):
                    await sandbox.fs.upload_file(local, path, atomic=True)

        try:
            async with asyncio.TaskGroup() as workers:
                for worker in range(min(4, len(files))):
                    workers.create_task(restore(worker))
        except ExceptionGroup as failures:
            # Preserve the transfer error and its cause after sibling transfers stop.
            error = failures.exceptions[0]
            raise error from error.__cause__
    expected = {path: (file.sha256, file.size_bytes) for path, file in targets.items()}
    await verify_staged_files(sandbox, expected, timeout=timeout)
    return len(files)


async def _put_run_file(runtime: Runtime, turn: Turn, key: str, local: Path) -> tuple[str, int]:
    async def register(upload_id: str) -> None:
        await store.register_object_write(
            runtime.sessionmaker, turn.session_id, key, upload_id, run_id=turn.run_id
        )

    return await runtime.storage.put(key, local, register=register)


async def retain_inline_documents(runtime: Runtime, turn: Turn) -> None:
    run_ids = await store.list_unpublished_inline_documents(runtime.sessionmaker, turn.session_id)
    if len(turn.prompt) > store.INLINE_DOCUMENT_MIN_CHARS:
        run_ids.append(turn.run_id)
    if not run_ids:
        return
    files: list[store.StagedFile] = []
    with TemporaryDirectory(prefix="fleet-inline-") as temporary:
        local = Path(temporary) / "prompt.txt"
        for run_id in run_ids:
            prompt = (
                turn.prompt
                if run_id == turn.run_id
                else await store.get_session_prior_prompt(
                    runtime.sessionmaker, turn.session_id, run_id
                )
            )
            local.write_text(prompt, encoding="utf-8", newline="")
            key = ObjectStorage.new_key(turn.session_id)
            digest, size = await _put_run_file(runtime, turn, key, local)
            files.append(
                store.StagedFile(
                    path=store.inline_document_path(run_id),
                    kind="input",
                    object_key=key,
                    sha256=digest,
                    size_bytes=size,
                )
            )
    await store.publish_root_inputs(runtime.sessionmaker, turn.session_id, turn.run_id, files)


def session_tools(
    sessionmaker: store.SessionFactory,
    session_id: UUID,
    sandbox: AsyncSandbox,
    prior_turns: list[dict[str, str]],
    history_files: AsyncExitStack,
    timeout: int,
) -> list[dspy.Tool]:
    async def list_saved_results(before: str = "") -> list[dict[str, str]]:
        """List saved answers in this session. Pass the last run_id as before for older answers."""
        return await store.list_saved_results(
            sessionmaker, session_id, UUID(before) if before else None
        )

    async def open_saved_result(run_id: str) -> str:
        """Get a Daytona file containing a saved answer from list_saved_results."""
        answer = await store.get_saved_result(sessionmaker, session_id, UUID(run_id))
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
            raise ValueError("Use a user_run_id from prior_turns")
        async with lock:
            if run_id not in paths:
                prompt = await store.get_session_prior_prompt(
                    sessionmaker, session_id, UUID(run_id)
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
) -> list[store.StagedFile]:
    artifacts: list[store.StagedFile] = []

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
            if local.stat().st_size != expected_size:
                raise ArtifactSizeMismatch
            key = ObjectStorage.new_key(turn.session_id)
            digest, size = await _put_run_file(runtime, turn, key, local)
            if (digest, size) != (expected_digest, expected_size):
                raise StorageError("Artifact changed during publication")
            artifacts.append(
                {
                    "path": path,
                    "kind": "artifact",
                    "object_key": key,
                    "sha256": digest,
                    "size_bytes": size,
                }
            )
        if publication is not None:
            record(publication.set_attribute, "fleet.file_count", len(artifacts))
    return artifacts
