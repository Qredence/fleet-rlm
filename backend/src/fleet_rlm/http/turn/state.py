"""Turn state, finalization and failure reporting shared by chat turns."""

import asyncio
from collections.abc import Awaitable
from dataclasses import dataclass
from typing import cast
from uuid import UUID

import dspy
from dspy.lm15 import AuthError, BillingError

from ... import db as store
from ... import llm
from ...accounts import SERVER_ACCOUNT, Account
from ...config import scrub_secrets
from ...interpreter import SandboxStartupError
from ...runtime import Runtime
from ...skills import SkillRegistry, ToolGuidanceError
from ...tracing import experiment_link
from ...workspace_files import ArtifactPublicationLimit, ArtifactScanLimit, ArtifactSizeMismatch
from ..dependencies import WORKSPACE_STARTUP_HELP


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
    project_id: UUID
    project_revision: int
    # Instructions and Skill policy frozen at admission.
    project_policy: dict
    settings_snapshot: dict | None = None
    selected_project_files: tuple[UUID, ...] = ()
    selected_project_threads: tuple[UUID, ...] = ()
    is_admin: bool = True
    account: Account = SERVER_ACCOUNT
    # The user's own keys, kept out of activity and traces.
    account_keys: tuple[str, ...] = ()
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


def trace_link(
    runtime: Runtime, trace_id: str | None, *, include_trace_link: bool = True
) -> str | None:
    if not include_trace_link:
        return None
    return experiment_link(
        runtime.settings.mlflow_tracking_uri,
        runtime.mlflow_experiment_id,
        "traces?traceId=",
        trace_id,
    )


def _is_billing_failure(error: Exception) -> bool:
    return llm.extract_gateway_billing_error(error) is not None or isinstance(
        error.__cause__ or error, (BillingError, dspy.LMBillingError)
    )


def _own_key_failure(error: Exception) -> str | None:
    """What only the user can fix, because the key is theirs."""
    if _is_billing_failure(error):
        return "Your model provider refused the request for billing reasons. Check your account."
    if isinstance(error.__cause__ or error, (AuthError, dspy.LMAuthError)):
        return "Your model provider rejected your key. Replace it in Settings."
    if isinstance(error, SandboxStartupError):
        return (
            "Fleet could not start a sandbox in your Daytona account. Try again. If the problem "
            "persists, check your Daytona limits, then your key and image in Settings."
        )
    return None


def turn_failure_message(
    error: Exception,
    primary_model: str | None,
    *,
    is_admin: bool = True,
    own_keys: bool = False,
) -> str:
    """Explain a failed turn. `own_keys` means the user pays for the models themselves."""
    if own_keys and (message := _own_key_failure(error)):
        return message
    if gateway_billing := llm.extract_gateway_billing_error(error):
        if not is_admin:
            return "Workspace model billing failed. Contact your administrator."
        return scrub_secrets(str(gateway_billing))
    if isinstance(error.__cause__ or error, (BillingError, dspy.LMBillingError)):
        if not is_admin:
            return "Model billing failed. Choose another model or contact your administrator."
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
