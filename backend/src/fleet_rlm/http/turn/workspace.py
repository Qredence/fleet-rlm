"""Sandbox, workspace files, and artifact staging for a chat turn."""

import asyncio
from contextlib import AsyncExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

import dspy

from fleet_rlm import db as store
from fleet_rlm.accounts import Account, load_account
from fleet_rlm.config import Settings
from fleet_rlm.http.dependencies import valid_file_path
from fleet_rlm.http.stored_files import store_bytes, store_file
from fleet_rlm.http.turn.state import ToolGuidanceError, Turn, guided, parse_tool_uuid
from fleet_rlm.interpreter import (
    WORKSPACE,
    AsyncDaytona,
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
from fleet_rlm.runtime import Runtime
from fleet_rlm.sandbox_image import refresh_user_image
from fleet_rlm.session_cleanup import drop_sandboxes
from fleet_rlm.storage import StorageError
from fleet_rlm.tracing import record
from fleet_rlm.tracing import span as workspace_span
from fleet_rlm.workspace_files import (
    ArtifactSizeMismatch,
    download_workspace_file,
    list_new_artifacts,
    publication_candidates,
    reconcile_managed_workspace,
    reset_managed_workspace,
    stage_prior_prompt,
    verify_staged_files,
)


async def chat_sandbox(
    runtime: Runtime,
    session: store.Session,
    settings: Settings,
    *,
    owner_run_id: UUID,
    account: Account,
    daytona: AsyncDaytona,
) -> AsyncSandbox:
    """Reuse or create the session's sandbox in this account, whose client is `daytona`."""
    existing_sandbox_id = session.daytona_sandbox_id
    holds_sandbox = existing_sandbox_id or session.pending_sandbox_name
    if holds_sandbox and session.sandbox_user_id != account.owner:
        # The project changed hands, or its owner became or stopped being an administrator.
        held = await store.unlink_foreign_sandbox(
            runtime.sessionmaker, session.id, owner_run_id, sandbox_user_id=account.owner
        )
        if held is not None:
            holder = await load_account(runtime.sessionmaker, runtime.settings, held.user_id)
            await drop_sandboxes(runtime, holder, [held])
        existing_sandbox_id = None
    if existing_sandbox_id:
        if session.sandbox_needs_cleanup:
            try:
                await retire_session_sandbox(daytona, existing_sandbox_id)
            except DaytonaError as error:
                raise SandboxStartupError(
                    "Could not retire the previous Daytona workspace"
                ) from error
        elif sandbox := await reusable_session_sandbox(daytona, existing_sandbox_id):
            return sandbox
    name, recovering = await store.reserve_session_sandbox(
        runtime.sessionmaker,
        session.id,
        owner_run_id,
        expected=existing_sandbox_id,
        sandbox_user_id=account.owner,
    )
    try:
        sandbox = await allocate_session_sandbox(daytona, settings, name, recovering=recovering)
    except SandboxStartupError:
        # Users can delete the image from their Daytona account. Settings then offers a new build.
        await refresh_user_image(runtime, account, was="ready")
        raise
    # The pending name stays recoverable until the workspace itself is ready.
    try:
        await prepare_sandbox(sandbox)
    except StaleImageError:
        # Release the pending name so the next turn can create from the corrected image.
        await discard_sandbox(daytona, sandbox.id)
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


def file_manifest(file: store.File | store.StagedFile) -> dict:
    return {
        "path": file.path,
        "kind": file.kind,
        "sha256": file.object.sha256,
        "size_bytes": file.object.size_bytes,
    }


def published_manifest(files: list[store.File], artifacts: list[store.StagedFile]) -> list[dict]:
    """List the session's files as they stand once these artifacts are committed."""
    updated = {file.path: file_manifest(file) for file in files}
    for path in store.replaced_file_paths(updated, (artifact.path for artifact in artifacts)):
        del updated[path]
    updated.update((artifact.path, file_manifest(artifact)) for artifact in artifacts)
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


async def retain_inline_documents(runtime: Runtime, turn: Turn) -> None:
    async with runtime.sessionmaker() as db:
        run_ids = await store.list_unpublished_inline_documents(db, turn.session_id)
    if len(turn.prompt) > store.INLINE_DOCUMENT_MIN_CHARS:
        run_ids.append(turn.run_id)
    if not run_ids:
        return
    files = []
    for run_id in run_ids:
        prompt = (
            turn.prompt
            if run_id == turn.run_id
            else await store.get_session_prior_prompt(runtime.sessionmaker, turn.session_id, run_id)
        )
        path = store.inline_document_path(run_id)
        stored = await store_bytes(runtime, prompt.encode(), None)
        files.append(store.StagedFile(path, "input", stored))
    async with runtime.sessionmaker.begin() as db:
        await store.publish_turn_inputs(db, turn.session_id, turn.run_id, files)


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
        cursor = (
            parse_tool_uuid(before, "Use a run_id from list_saved_results or omit before")
            if before
            else None
        )
        return await store.list_saved_results(sessionmaker, session_id, cursor)

    async def open_saved_result(run_id: str) -> str:
        """Get a Daytona file containing a saved answer from list_saved_results."""
        parsed = parse_tool_uuid(run_id, "Use a run_id from list_saved_results")
        answer = await guided(store.get_saved_result(sessionmaker, session_id, parsed))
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
                    store.get_session_prior_prompt(sessionmaker, session_id, UUID(run_id))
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
            stored = await store_file(runtime, local, searchable_as=path)
            if stored.sha256 != expected_digest:
                raise StorageError("Artifact changed during publication")
            artifacts.append(store.StagedFile(path, "artifact", stored))
        if publication is not None:
            record(publication.set_attribute, "fleet.file_count", len(artifacts))
    return artifacts
