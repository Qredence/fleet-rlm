"""Turn state, finalization and failure reporting shared by chat turns."""

import asyncio
import math
from collections.abc import Awaitable
from dataclasses import dataclass
from typing import Any, cast
from uuid import UUID

import dspy
from dspy.lm15 import (
    AuthError,
    BillingError,
    ContextLengthError,
    RateLimitError,
    ServerError,
    StreamAssemblyError,
    TransportError,
    UnsupportedFeatureError,
    UnsupportedModelError,
)

from fleet_rlm.config import WORKSPACE_STARTUP_HELP, scrub_secrets
from fleet_rlm.db import models, sessions
from fleet_rlm.llm import gateway, resolution
from fleet_rlm.llm.factory import is_timeout_error, iter_error_chain
from fleet_rlm.runtime import Runtime
from fleet_rlm.sandbox.daytona import SandboxStartupError
from fleet_rlm.sandbox.files import (
    ArtifactPublicationLimit,
    ArtifactScanLimit,
    ArtifactSizeMismatch,
)
from fleet_rlm.skills.registry import SkillRegistry, ToolGuidanceError
from fleet_rlm.tracing import experiment_link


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
        self._worker: asyncio.Future[Any] | None = None

    def defer_to(self, worker: asyncio.Future[Any]) -> None:
        self._worker = worker

    def release(self) -> None:
        semaphore = self.semaphore
        if semaphore is None:
            return
        self.semaphore = None
        if self._worker is not None and not self._worker.done():
            self._worker.add_done_callback(lambda _done: semaphore.release())
        else:
            semaphore.release()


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
    worker: asyncio.Task[list[dict]] | None = None
    finalizing: bool = False
    finalized: bool = False
    sandbox_for_cleanup: str | None = None


async def finish_turn(
    sessionmaker: models.SessionFactory,
    turn: Turn,
    status: models.TerminalStatus,
    **result,
) -> bool:
    committed = await sessions.finish_run(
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


def _match_error[E: BaseException](
    error: BaseException, cls: type[E] | tuple[type[E], ...]
) -> E | None:
    for item in iter_error_chain(error):
        if isinstance(item, cls):
            return item
    return None


def _gateway_billing_error(error: BaseException) -> gateway.GatewayBillingError | None:
    for item in iter_error_chain(error):
        if gateway_billing := gateway.extract_gateway_billing_error(item):
            return gateway_billing
    return None


def _billing_failure_message(
    error: BaseException,
    primary_model: str | None,
) -> str | None:
    gateway_billing = _gateway_billing_error(error)
    is_billing = gateway_billing is not None or (
        _match_error(error, (BillingError, dspy.LMBillingError)) is not None
    )
    if not is_billing:
        return None
    if gateway_billing is not None:
        return str(gateway_billing)
    if primary_model is None:
        return "Model billing failed. Check the workspace model settings."
    return f"Billing failed while using {primary_model}. Choose another model and retry."


def _auth_failure_message(error: BaseException) -> str | None:
    if _match_error(error, (AuthError, dspy.LMAuthError)) is None:
        return None
    return "Workspace model authentication failed. Check provider credentials."


def _rate_limit_message(error: BaseException) -> str | None:
    rate_limit = _match_error(error, (dspy.LMRateLimitError, RateLimitError))
    if rate_limit is None:
        return None
    retry_after = getattr(rate_limit, "retry_after", None)
    if (
        isinstance(retry_after, (int, float))
        and not isinstance(retry_after, bool)
        and math.isfinite(retry_after)
        and retry_after > 0
    ):
        return f"Model rate limit reached. Retry in {math.ceil(retry_after)}s."
    return "Model rate limit reached. Please retry shortly."


def _provider_failure_message(error: BaseException) -> str | None:
    if message := _rate_limit_message(error):
        return message
    if _match_error(error, (dspy.ContextWindowExceededError, ContextLengthError)) is not None:
        return (
            "The conversation or input exceeded this model's context window. "
            "Start a new thread or reduce selected files."
        )
    if _match_error(error, (dspy.LMUnsupportedModelError, UnsupportedModelError)) is not None:
        return "The selected model is unavailable on this provider. Choose another model."
    if _match_error(error, (dspy.LMUnsupportedFeatureError, UnsupportedFeatureError)) is not None:
        return (
            "The selected model does not support a feature required for this turn. "
            "Choose another model."
        )
    if is_timeout_error(error):
        return "Turn timed out"
    if (
        _match_error(
            error,
            (
                dspy.LMServerError,
                dspy.LMStreamAssemblyError,
                dspy.LMTransportError,
                ServerError,
                StreamAssemblyError,
                TransportError,
            ),
        )
        is not None
    ):
        return "The model provider encountered a temporary error. Please retry."
    return None


def _workspace_failure_message(error: BaseException) -> str | None:
    if invalid := _match_error(error, resolution.InvalidWorkspaceSettings):
        return str(invalid)
    if _match_error(error, SandboxStartupError) is not None:
        return WORKSPACE_STARTUP_HELP
    if artifact := _match_error(
        error, (ArtifactPublicationLimit, ArtifactScanLimit, ArtifactSizeMismatch)
    ):
        return str(artifact)
    return None


def turn_failure_message(
    error: Exception,
    primary_model: str | None,
) -> str:
    """Explain a failed turn."""
    message = (
        _billing_failure_message(error, primary_model)
        or _auth_failure_message(error)
        or _workspace_failure_message(error)
        or _provider_failure_message(error)
        or "Turn failed"
    )
    return scrub_secrets(message)
