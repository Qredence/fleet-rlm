"""Turn state, finalization and failure reporting shared by chat turns."""

import asyncio
from collections.abc import Awaitable
from dataclasses import dataclass
from typing import cast
from uuid import UUID

import dspy
from dspy import CodeExecutionError
from dspy.lm15 import BillingError

from ... import db as store
from ...interpreter import SandboxStartupError
from ...runtime import Runtime
from ...skills import SkillRegistry
from ...tracing import experiment_link
from ...workspace_files import ArtifactPublicationLimit, ArtifactScanLimit, ArtifactSizeMismatch
from ..dependencies import WORKSPACE_STARTUP_HELP


class ToolGuidanceError(CodeExecutionError, ValueError):
    """Model-facing tool guidance that preserves ValueError for direct callers."""


def parse_tool_uuid(value: object, guidance: str) -> UUID:
    try:
        return UUID(cast(str, value))
    except (ValueError, AttributeError, TypeError) as error:
        raise ToolGuidanceError(guidance) from error


async def guided[T](operation: Awaitable[T]) -> T:
    try:
        return await operation
    except ToolGuidanceError:
        raise
    except ValueError as error:
        raise ToolGuidanceError(str(error)) from error


class TurnPermit:
    def __init__(self, semaphore: asyncio.Semaphore) -> None:
        self.semaphore: asyncio.Semaphore | None = semaphore

    def release(self) -> None:
        if self.semaphore is not None:
            self.semaphore.release()
            self.semaphore = None


@dataclass
class Turn:
    run_id: UUID
    session_id: UUID
    prompt: str
    pinned_skills: list[str]
    skills: SkillRegistry
    deadline: float
    permit: TurnPermit
    sub_lm: dspy.BaseLM | None = None
    project_id: UUID | None = None
    project_revision: int | None = None
    settings_snapshot: dict | None = None
    # Instructions and Skill policy frozen at admission. None outside projects.
    project_policy: dict | None = None
    selected_project_files: tuple[UUID, ...] = ()
    selected_project_threads: tuple[UUID, ...] = ()
    worker: asyncio.Task[list[dict]] | None = None
    finalizing: bool = False
    finalized: bool = False
    sandbox_for_cleanup: str | None = None


async def finish_turn(
    sessionmaker: store.SessionFactory,
    turn: Turn,
    status: store.TerminalStatus,
    **result,
) -> bool:
    committed = await store.finish_run(
        sessionmaker,
        turn.run_id,
        status=status,
        retire_sandbox_id=turn.sandbox_for_cleanup,
        **result,
    )
    turn.finalized = True
    return committed


def trace_link(runtime: Runtime, trace_id: str | None) -> str | None:
    return experiment_link(
        runtime.settings.mlflow_tracking_uri,
        runtime.mlflow_experiment_id,
        "traces?traceId=",
        trace_id,
    )


def turn_failure_message(error: Exception, primary_model: str | None) -> str:
    if isinstance(error.__cause__ or error, (BillingError, dspy.LMBillingError)):
        if primary_model is None:
            return "Model billing failed. Check the workspace model settings."
        return f"Billing failed while using {primary_model}. Choose another model and retry."
    if isinstance(error, TimeoutError):
        return "Turn timed out"
    if isinstance(error, SandboxStartupError):
        return WORKSPACE_STARTUP_HELP
    if isinstance(error, (ArtifactPublicationLimit, ArtifactScanLimit, ArtifactSizeMismatch)):
        return str(error)
    return "Turn failed"
