"""Turn state, root finalization, and failure reporting shared by chat turns."""

import asyncio
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

import dspy
from mlflow.entities import LiveSpan

from .. import chatgpt_plan
from .. import db as store
from ..dispatch import ModelBudgetExceeded, ModelCallBudget
from ..interpreter import SandboxStartupError
from ..skills import SkillRegistry
from ..tracing import active_span, experiment_link, record
from ..workspace_files import ArtifactPublicationLimit, ArtifactScanLimit, ArtifactSizeMismatch
from .dependencies import _WORKSPACE_STARTUP_HELP, Runtime


class _TurnPermit:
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
    permit: _TurnPermit
    sub_lm: dspy.BaseLM | None = None
    project_id: UUID | None = None
    project_revision: int | None = None
    settings_snapshot: dict | None = None
    # Instructions and Skill policy frozen at admission. None outside projects.
    project_policy: dict | None = None
    selected_project_files: tuple[UUID, ...] = ()
    worker: asyncio.Task[list[dict]] | None = None
    finalizing: bool = False
    finalized: bool = False
    sandbox_for_cleanup: str | None = None


async def _finish_root(
    sessionmaker: store.SessionFactory,
    turn: Turn,
    status: store.TerminalStatus,
    *,
    child_snapshots: dict[str, list[dict]] | None = None,
    **result,
) -> bool:
    committed = await store.finish_run(
        sessionmaker,
        turn.run_id,
        status=status,
        retire_sandbox_id=turn.sandbox_for_cleanup,
        child_snapshots={
            UUID(child_id): parts for child_id, parts in (child_snapshots or {}).items()
        },
        **result,
    )
    turn.finalized = True
    return committed


def _trace_link(runtime: Runtime, trace_id: str | None) -> str | None:
    return experiment_link(
        runtime.settings.mlflow_tracking_uri,
        runtime.mlflow_experiment_id,
        "traces?traceId=",
        trace_id,
    )


def _turn_failure_message(
    error: Exception, billing_model: tuple[Literal["primary", "decision"], str] | None
) -> str:
    cause: BaseException | None = error
    while cause is not None:
        if isinstance(cause, ModelBudgetExceeded):
            return "The dispatch model-call budget was exhausted before validation completed."
        if isinstance(cause, chatgpt_plan.PlanError):
            return str(cause)
        cause = cause.__cause__
    if type(error.__cause__ or error).__name__ in {"BillingError", "LMBillingError"}:
        if billing_model is None:
            return "Model billing failed. Check the workspace model settings."
        role, label = billing_model
        if role == "decision":
            return (
                f"Billing failed while using the Decision Model ({label}). "
                "Update it in Settings → Models."
            )
        return f"Billing failed while using {label}. Choose another model and retry."
    if isinstance(error, TimeoutError):
        return "Turn timed out"
    if isinstance(error, SandboxStartupError):
        return _WORKSPACE_STARTUP_HELP
    if isinstance(error, (ArtifactPublicationLimit, ArtifactScanLimit, ArtifactSizeMismatch)):
        return str(error)
    return "Turn failed"


def _active_trace_id() -> str | None:
    active = active_span()
    return active.trace_id if active is not None else None


def _record_budget(span: LiveSpan | None, budget: ModelCallBudget | None) -> None:
    if span is not None and budget is not None:
        record(span.set_attributes, budget.attributes())
