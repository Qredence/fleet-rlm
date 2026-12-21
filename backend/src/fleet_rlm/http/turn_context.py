"""Skill routing, dispatch selection, and memory retrieval and consolidation for a chat turn."""

import asyncio
import functools
import logging
import re
from collections.abc import Sequence
from contextvars import Context
from time import monotonic
from uuid import UUID

import dspy
import mlflow
from mlflow.entities import LiveSpan

from .. import db as store
from .. import memory, opt_runner, rlm
from ..activity import RunActivity
from ..config import Settings
from ..dispatch import (
    DISPATCH_SKILL,
    DispatchRequest,
    ModelCallBudget,
    budgeted_model,
    parse_dispatch_request,
)
from ..skills import (
    SkillRegistry,
    SkillSelection,
    pinned_skills_for_request,
    select_skills,
    unavailable_skill_selection,
)
from ..storage import StorageError
from ..tracing import active_span, capture, record, without_tracing
from ..tracing import span as workspace_span
from .dependencies import Runtime
from .models import _effective_settings, _request_decision_lm
from .turn_common import Turn, _record_budget

_LOG = logging.getLogger(__name__)


_SKILL_ROUTING_SECONDS = 12


_MEMORY_ADMISSION_SECONDS = 1


_MEMORY_EXECUTION_SECONDS = 30


def _skill_mention(name: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![\w@])@{re.escape(name)}(?![\w-])")


async def _consolidate(
    runtime: Runtime,
    turn: Turn,
    answer: str,
    memories: list[dict],
    trace_id: str | None,
    budget: ModelCallBudget | None = None,
) -> None:
    if turn.sub_lm is None:
        _LOG.info("Skipped memory consolidation for %s (no admitted submodel)", turn.run_id)
        return
    try:
        async with asyncio.timeout(_MEMORY_ADMISSION_SECONDS):
            await runtime.memory_semaphore.acquire()
    except TimeoutError:
        _LOG.info("Skipped memory consolidation for turn %s (worker at capacity)", turn.run_id)
        return

    async def traced() -> None:
        with (
            capture(runtime.settings),
            workspace_span("fleet.memory.consolidate", root=True) as active,
        ):
            if active is None:
                with without_tracing():
                    await _consolidate_memory(runtime, turn, answer, memories, budget)
                return
            tags = {"fleet.run_id": str(turn.run_id), "fleet.trace.kind": "memory"}
            if trace_id:
                tags["fleet.parent_trace_id"] = trace_id
            record(mlflow.update_current_trace, tags=tags, session_id=str(turn.session_id))
            await _consolidate_memory(runtime, turn, answer, memories, budget)

    try:
        async with asyncio.timeout(_MEMORY_EXECUTION_SECONDS):
            if runtime.tracking_pending or not runtime.settings.mlflow_tracking_uri:
                with without_tracing():
                    await _consolidate_memory(runtime, turn, answer, memories, budget)
            else:
                await asyncio.create_task(traced(), context=Context())
    except TimeoutError:
        _LOG.warning("Memory consolidation timed out for turn %s", turn.run_id)
    finally:
        runtime.memory_semaphore.release()


def _memory_context(records: Sequence[store.Memory]) -> list[dict]:
    return [
        {
            "id": str(record.id),
            "content": record.content,
            "scope": "global"
            if record.session_id is None and not getattr(record, "project_id", None)
            else "session",
            "approved": bool(record.approved),
        }
        for record in records
    ]


async def _save_memory(runtime: Runtime, turn: Turn, candidate: memory.MemoryCandidate) -> None:
    if candidate.content is None:
        return
    project = turn.project_id is not None
    try:
        await store.save_or_update_memory(
            runtime.sessionmaker,
            project_id=turn.project_id,
            session_id=turn.session_id if project or candidate.scope == "session" else None,
            content=candidate.content,
            approved=candidate.approved,
            memory_id=UUID(candidate.supersedes_id) if candidate.supersedes_id else None,
        )
    except LookupError:
        if not project:
            raise
        _LOG.info("Skipped a project memory update outside session %s", turn.session_id)


async def _consolidate_memory(
    runtime: Runtime,
    turn: Turn,
    answer: str,
    memories: list[dict],
    budget: ModelCallBudget | None = None,
) -> None:
    if budget is not None and not budget.allows("memory_gate"):
        _record_budget(active_span(), budget)
        return
    answer = store.transcript_value(answer)
    project = turn.project_id is not None
    try:
        effective = await _effective_settings(runtime, turn.settings_snapshot)
        active_artifacts = await opt_runner.resolve_active_artifacts(
            runtime, effective, targets=("memory",)
        )
        effective = active_artifacts.settings
        decision_lm = active_artifacts.memory_decision_lm or await _request_decision_lm(
            runtime, effective
        )
        candidates = await store.search_memories(
            runtime.sessionmaker,
            turn.session_id,
            f"{turn.prompt}\n{answer}",
            limit=3,
            include_unapproved=True,
            include_global=not project,
            project_id=turn.project_id,
        )
        merged = _memory_context(candidates)
        seen_ids = {item["id"] for item in merged}
        for item in memories:
            # Project turns only revise facts in this project.
            if item["id"] not in seen_ids and (not project or item["scope"] == "session"):
                merged.append(item)
                seen_ids.add(item["id"])
        await memory.consolidate_memory(
            effective,
            turn.prompt,
            answer,
            merged[:3],
            on_save=functools.partial(_save_memory, runtime, turn),
            sub_lm=turn.sub_lm,
            decision_lm=decision_lm,
            budget=budget,
        )
    except Exception as error:
        _LOG.warning("Memory consolidation failed for %s (%s)", turn.run_id, type(error).__name__)
        if runtime.settings.mlflow_tracking_uri and (active := active_span()):
            record(active.set_status, "ERROR")
            record(active.set_attribute, "error.type", type(error).__name__)
            record(
                mlflow.update_current_trace,
                tags={"fleet.outcome": "failed", "fleet.error.stage": "memory"},
            )
    else:
        if runtime.settings.mlflow_tracking_uri and active_span() is not None:
            record(mlflow.update_current_trace, tags={"fleet.outcome": "completed"})
    finally:
        _record_budget(active_span(), budget)


def _select_dispatch(
    turn: Turn, files: list[store.File], prior_turns: list[dict]
) -> DispatchRequest | None:
    if (
        turn.project_id
        or files
        or prior_turns
        or set(turn.pinned_skills) - {DISPATCH_SKILL, f"@{DISPATCH_SKILL}"}
    ):
        return None
    return parse_dispatch_request(turn.prompt)


def _required_dispatch_paths(
    dispatch: DispatchRequest | None,
    result: dspy.Prediction,
    telemetry: rlm.TurnTelemetry,
) -> set[str] | None:
    if dispatch is None:
        return None
    paths = {dispatch.csv_path, dispatch.report_path}
    if telemetry.completion != "submit" or set(result.artifact_paths) != paths:
        raise StorageError("Dispatch did not submit both validated artifacts")
    return paths


def _record_skill_route(routing: LiveSpan | None, selection: SkillSelection) -> None:
    if routing is None:
        return
    selected = [skill.name for skill in selection.active_skills]
    mode = "automatic"
    if selection.pins:
        mode = "mixed" if len(selection.pins) < len(selected) else "pinned"
    outcome = "selected" if selected else "none"
    if not selection.automatic_available:
        outcome = "unavailable"
    record(
        routing.set_attributes,
        {
            "fleet.skills.selected": selected,
            "fleet.skills.pinned": list(selection.pins),
            "fleet.skills.route": mode,
            "fleet.skills.outcome": outcome,
            "fleet.skills.decision_model": selection.decision_model or "",
        },
    )


async def _route_turn_skills(
    runtime: Runtime,
    effective: Settings,
    turn: Turn,
    prior_turns: list[dict[str, str]],
    files: list[store.File],
    budget: ModelCallBudget | None,
    promoted_decision_lm: dspy.BaseLM | None,
    selected_inputs: Sequence[dict] = (),
) -> SkillSelection:
    registry = turn.skills
    if budget is not None:
        registry = SkillRegistry(
            tuple(skill for skill in registry.skills if skill.name == DISPATCH_SKILL)
        )
    pinned = pinned_skills_for_request(registry, turn.pinned_skills)
    if all(skill in pinned for skill in registry.available_skills(effective)):
        return select_skills(effective, registry, turn.prompt, turn.pinned_skills)
    remaining = turn.deadline - asyncio.get_running_loop().time()
    seconds = min(_SKILL_ROUTING_SECONDS, remaining / 2)
    deadline = monotonic() + seconds
    lm = promoted_decision_lm
    try:
        async with asyncio.timeout(seconds):
            lm = lm or await _request_decision_lm(runtime, effective)
            return await asyncio.to_thread(
                select_skills,
                effective,
                registry,
                turn.prompt,
                turn.pinned_skills,
                prior_turns=prior_turns,
                project=turn.project_id is not None,
                files=[{"path": file.path, "kind": file.kind} for file in files]
                + [{"path": entry["project_path"], "kind": "input"} for entry in selected_inputs],
                decision_lm=budgeted_model(lm, budget, "skill"),
                deadline=deadline,
            )
    except Exception as error:
        _LOG.info("Automatic skill selection unavailable (%s)", type(error).__name__)
        return unavailable_skill_selection(
            turn.skills, turn.pinned_skills, getattr(lm, "model", effective.decision_model)
        )


def _record_memory_evidence(
    activity: RunActivity,
    row_id: str | None,
    records: list[store.Memory],
    procedures: list[store.Memory],
    supplied: list[store.Memory],
) -> None:
    for item in (*records, *procedures, *supplied):
        activity.protect_text(item.content)
    activity.evidence(
        row_id,
        outputs={
            "Supplied sources": [
                {
                    "memory_id": str(item.id),
                    **(
                        {"origin_session_id": str(item.origin_session_id)}
                        if getattr(item, "origin_session_id", None)
                        else {}
                    ),
                    "scope": "project"
                    if getattr(item, "project_id", None)
                    else item.procedure_scope
                    or ("global" if item.session_id is None else "session"),
                    "kind": kind,
                    "skill": item.skill_name,
                }
                for kind, entries in (("Memory", supplied), ("Procedure", procedures))
                for item in entries
            ],
            "Matched memories": len(records),
        },
    )


async def _retrieve_turn_memories(
    runtime: Runtime, turn: Turn, selected: list[str]
) -> tuple[list[store.Memory], list[store.Memory], list[store.Memory]]:
    with workspace_span("fleet.memory.retrieve", span_type="RETRIEVER") as retrieval:
        if retrieval is not None:
            record(retrieval.set_inputs, {"selected_skills": selected})
        # Legacy global facts were never reviewed for sharing into a project.
        records = await store.search_memories(
            runtime.sessionmaker,
            turn.session_id,
            turn.prompt,
            include_global=turn.project_id is None,
            project_id=turn.project_id,
        )
        procedure_query = turn.prompt
        for name in turn.pinned_skills:
            procedure_query = _skill_mention(name).sub(" ", procedure_query)
        procedures = await store.recall_procedures(
            runtime.sessionmaker,
            turn.session_id,
            procedure_query.strip(),
            [name for name, skill in turn.skills.pin_names().items() if skill.name in selected],
            turn.project_id,
        )
        task_memories = records
        if "skill-creator" in selected:
            task_memories = await store.list_approved_session_memories(
                runtime.sessionmaker, turn.session_id
            )
        if retrieval is not None:
            record(
                retrieval.set_outputs,
                {"memories": len(task_memories), "procedures": len(procedures)},
            )
        return records, procedures, task_memories
