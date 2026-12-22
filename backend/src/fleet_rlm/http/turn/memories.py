"""Retrieve memories for a chat turn and consolidate new ones after it."""

import asyncio
import functools
import logging
import re
from collections.abc import Sequence
from contextvars import Context
from uuid import UUID

import mlflow

from ... import db as store
from ... import memory, opt_runner
from ...activity import RunActivity
from ...runtime import Runtime
from ...tracing import active_span, record, root_trace
from ...tracing import span as workspace_span
from ..models import _effective_settings, _request_decision_lm
from .state import Turn

_LOG = logging.getLogger(__name__)


_MEMORY_ADMISSION_SECONDS = 1


_MEMORY_EXECUTION_SECONDS = 30


def _skill_mention(name: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![\w@])@{re.escape(name)}(?![\w-])")


async def consolidate_turn(
    runtime: Runtime,
    turn: Turn,
    answer: str,
    memories: list[dict],
    trace_id: str | None,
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

    async def consolidate() -> None:
        tags = {"fleet.run_id": str(turn.run_id), "fleet.trace.kind": "memory"}
        if trace_id:
            tags["fleet.parent_trace_id"] = trace_id
        with root_trace(
            runtime.settings,
            "fleet.memory.consolidate",
            enabled=runtime.tracing_enabled,
            session_id=str(turn.session_id),
            tags=tags,
        ):
            await _consolidate_memory(runtime, turn, answer, memories)

    try:
        async with asyncio.timeout(_MEMORY_EXECUTION_SECONDS):
            await asyncio.create_task(consolidate(), context=Context())
    except TimeoutError:
        _LOG.warning("Memory consolidation timed out for turn %s", turn.run_id)
    finally:
        runtime.memory_semaphore.release()


def memory_context(records: Sequence[store.Memory]) -> list[dict]:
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
) -> None:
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
        merged = memory_context(candidates)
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
        )
    except Exception as error:
        _LOG.warning("Memory consolidation failed for %s (%s)", turn.run_id, type(error).__name__)
        if active := active_span():
            record(active.set_status, "ERROR")
            record(active.set_attribute, "error.type", type(error).__name__)
            record(
                mlflow.update_current_trace,
                tags={"fleet.outcome": "failed", "fleet.error.stage": "memory"},
            )
    else:
        if active_span() is not None:
            record(mlflow.update_current_trace, tags={"fleet.outcome": "completed"})


def record_memory_evidence(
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


async def retrieve_turn_memories(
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
