"""Sandbox, workspace files, and artifact staging for a chat turn."""

import asyncio
import logging
import re
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

import dspy

from .. import db as store
from ..activity import RunActivity
from ..config import Settings
from ..db import projects as project_store
from ..interpreter import (
    AsyncSandbox,
    DaytonaError,
    SandboxStartupError,
    allocate_session_sandbox,
    delete_sandbox_by_id,
    prepare_sandbox,
    reusable_session_sandbox,
)
from ..storage import ObjectStorage, StorageError
from ..tracing import record
from ..tracing import span as workspace_span
from ..workspace_files import (
    ArtifactSizeMismatch,
    download_workspace_file,
    list_new_artifacts,
    project_staging_directory,
    publication_candidates,
    reconcile_managed_workspace,
    reset_managed_workspace,
    stage_prior_prompt,
    stage_verified_file,
    upload_workspace_file,
)
from .dependencies import Runtime, _valid_file_path
from .turn_common import Turn

_LOG = logging.getLogger(__name__)


async def _chat_sandbox(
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
    await prepare_sandbox(sandbox)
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


def _file_manifest(file: store.File) -> dict:
    return {
        "path": file.path,
        "kind": file.kind,
        "sha256": file.sha256,
        "size_bytes": file.size_bytes,
    }


async def _hydrate_workspace(
    runtime: Runtime,
    sandbox: AsyncSandbox,
    files: list[store.File],
    timeout: int,
    *,
    reused: bool = False,
) -> int:
    if any(not _valid_file_path(file.path) for file in files):
        raise StorageError("Invalid durable workspace path")
    if reused and files:
        matched = await reconcile_managed_workspace(
            sandbox, {file.path: (file.sha256, file.size_bytes) for file in files}, timeout=timeout
        )
        files = [file for file in files if file.path not in matched]
    else:
        await reset_managed_workspace(sandbox, timeout=timeout)
    with TemporaryDirectory(prefix="fleet-hydrate-") as temporary:
        remaining = iter(files)

        async def restore(worker: int) -> None:
            path = Path(temporary) / str(worker)
            for file in remaining:
                await runtime.storage.download(
                    file.object_key, path, sha256=file.sha256, size=file.size_bytes
                )
                await upload_workspace_file(
                    sandbox,
                    path,
                    file.path,
                    sha256=file.sha256,
                    size=file.size_bytes,
                    timeout=timeout,
                )

        try:
            async with asyncio.TaskGroup() as workers:
                for worker in range(min(4, len(files))):
                    workers.create_task(restore(worker))
        except ExceptionGroup as failures:
            # Preserve the transfer error and its cause after sibling transfers stop.
            error = failures.exceptions[0]
            raise error from error.__cause__
    return len(files)


async def _put_run_file(runtime: Runtime, turn: Turn, key: str, local: Path) -> tuple[str, int]:
    async def register(upload_id: str) -> None:
        await store.register_object_write(
            runtime.sessionmaker, turn.session_id, key, upload_id, run_id=turn.run_id
        )

    return await runtime.storage.put(key, local, register=register)


async def _retain_inline_documents(runtime: Runtime, turn: Turn) -> None:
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


def _session_tools(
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


async def _retire_workspace(runtime: Runtime, sandbox_id: str) -> None:
    try:
        await delete_sandbox_by_id(runtime.daytona, sandbox_id)
    except DaytonaError as error:
        _LOG.warning("Could not retire Daytona VM %s (%s)", sandbox_id, type(error).__name__)


async def _stage_turn_artifacts(
    runtime: Runtime,
    turn: Turn,
    sandbox: AsyncSandbox,
    settings: Settings,
    known_files: dict[str, tuple[str, int]],
    required_paths: set[str] | None = None,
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
        if required_paths is not None and required_paths != {item["path"] for item in artifacts}:
            raise StorageError("Dispatch artifacts were unavailable for publication")
    return artifacts


PROJECT_PAGE_SIZE = 20
PROJECT_OPENS_PER_TURN = 16
PROJECT_BYTES_PER_TURN = 256 * 1024**2
_SAFE_SUFFIX = re.compile(r"\.[a-z0-9]{1,10}")


@dataclass
class ProjectFiles:
    """One root turn's pinned project view and the verified copies it staged."""

    runtime: Runtime
    turn: Turn
    sandbox: AsyncSandbox
    stack: AsyncExitStack
    timeout: int
    activity: RunActivity | None = None
    opened: dict[UUID, dict] = field(default_factory=dict)
    staged_bytes: int = 0
    _directory: str | None = None
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def project_id(self) -> UUID:
        assert self.turn.project_id is not None
        return self.turn.project_id

    @property
    def pin(self) -> int:
        assert self.turn.project_revision is not None
        return self.turn.project_revision

    async def open(self, file_id: UUID, *, selected: bool = False) -> dict:
        async with self._lock:
            if entry := self.opened.get(file_id):
                return entry
            if len(self.opened) >= PROJECT_OPENS_PER_TURN:
                raise ValueError(
                    "This turn already opened 16 project files. "
                    "Ask the user to narrow the selection."
                )
            try:
                row, head = await project_store.pinned_version(
                    self.runtime.sessionmaker, self.project_id, self.pin, file_id
                )
            except project_store.ProjectError as error:
                raise ValueError("Use a file_id from list_project_files") from error
            if not head and file_id not in self.turn.selected_project_files:
                raise ValueError(
                    "Only current versions at this turn's revision can be opened. "
                    "Ask the user to select an older version explicitly."
                )
            if self.staged_bytes + row.size_bytes > PROJECT_BYTES_PER_TURN:
                raise ValueError(
                    "Project files for this turn would exceed 256 MiB. "
                    "Ask the user to narrow the selection."
                )
            # Meter the attempt, so a failed transfer still counts toward the turn budget.
            self.staged_bytes += row.size_bytes
            if self._directory is None:
                self._directory = await self.stack.enter_async_context(
                    project_staging_directory(self.sandbox, timeout=self.timeout)
                )
            suffix = PurePosixPath(row.path).suffix.lower()
            destination = (
                f"{self._directory}/{uuid4().hex}"
                f"{suffix if _SAFE_SUFFIX.fullmatch(suffix) else '.bin'}"
            )
            row_id = (
                self.activity.start(
                    "project_file",
                    path=row.path,
                    revision=row.revision or 0,
                    historical=not head,
                    selected=selected,
                )
                if self.activity is not None
                else None
            )
            try:
                with TemporaryDirectory(prefix="fleet-project-") as temporary:
                    local = Path(temporary) / "file"
                    await self.runtime.storage.download(
                        row.object_key, local, sha256=row.sha256, size=row.size_bytes
                    )
                    await stage_verified_file(
                        self.sandbox,
                        local,
                        destination,
                        sha256=row.sha256,
                        size=row.size_bytes,
                        timeout=self.timeout,
                    )
            except BaseException:
                if self.activity is not None:
                    self.activity.finish(row_id, "failed", error="operation_failed")
                raise
            entry = {
                "path": destination,
                "kind": "project",
                "project_path": row.path,
                "file_id": str(row.id),
                "revision": row.revision,
                "sha256": row.sha256,
                "size_bytes": row.size_bytes,
                "historical": not head,
            }
            self.opened[file_id] = entry
            if self.activity is not None:
                self.activity.evidence(row_id, outputs={"Verified SHA-256": row.sha256})
                self.activity.finish(row_id)
            return entry

    async def stage_selected(self) -> list[dict]:
        return [
            await self.open(file_id, selected=True) for file_id in self.turn.selected_project_files
        ]

    def inputs(self) -> list[dict]:
        """The verified versions this turn staged, recorded on its root run."""
        return [
            {
                "id": entry["file_id"],
                "path": entry["project_path"],
                "revision": entry["revision"],
                "sha256": entry["sha256"],
                "selected": UUID(entry["file_id"]) in self.turn.selected_project_files,
                "historical": entry["historical"],
            }
            for entry in self.opened.values()
        ]

    def tools(self) -> list[dspy.Tool]:
        async def list_project_files(query: str = "", cursor: str = "") -> dict:
            """List saved project files visible to this turn, 20 per page.

            Filter by words in the path with query. Pass next_cursor as cursor for the next page.
            Each entry has file_id, path, revision, size_bytes, source and freshness. Freshness
            is source, current, stale (an input changed since it was computed) or unknown.
            """
            rows, verdicts = await project_store.pinned_heads(
                self.runtime.sessionmaker,
                self.project_id,
                self.pin,
                query,
                cursor,
                PROJECT_PAGE_SIZE,
            )
            return {
                "revision": self.pin,
                "files": [
                    {
                        "file_id": str(row.id),
                        "path": row.path,
                        "revision": row.revision,
                        "size_bytes": row.size_bytes,
                        "source": row.source_kind,
                        "freshness": verdicts[row.id],
                    }
                    for row in rows
                ],
                "next_cursor": rows[-1].path if len(rows) == PROJECT_PAGE_SIZE else "",
            }

        async def open_project_file(file_id: str) -> dict:
            """Copy one saved project file into Daytona and verify it.

            Use a file_id from list_project_files. Returns a dict: read the file at its "path" key,
            for example open(open_project_file(file_id)["path"]). It also has project_path, revision
            and sha256. Opening the same file again returns the same copy. Saved results and notes
            are prior work. Recompute when a source changed.
            """
            try:
                parsed = UUID(file_id)
            except ValueError as error:
                raise ValueError("Use a file_id from list_project_files") from error
            return await self.open(parsed)

        return [dspy.Tool(list_project_files), dspy.Tool(open_project_file)]
