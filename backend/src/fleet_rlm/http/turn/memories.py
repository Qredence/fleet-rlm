"""Retrieve memories for a chat turn and consolidate new ones after it."""

import asyncio
import functools
import logging
import re
from collections.abc import Sequence
from contextvars import Context
from uuid import UUID

import dspy
import mlflow

from ... import db as store
from ... import llm, memory
from ...activity import RunActivity
from ...runtime import Runtime
from ...tracing import active_span, record, root_trace
from ...tracing import span as workspace_span
from ..models import effective_settings, open_decision_lm, open_sub_lm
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
    if turn.account.owner is not None and not turn.account.models["decision_model"]:
        return  # Memory needs a decision model, which is optional for users with their own keys.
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
        with (
            root_trace(
                runtime.settings,
                "fleet.memory.consolidate",
                enabled=runtime.tracing_enabled,
                session_id=str(turn.session_id),
                tags=tags,
                secrets=turn.account_keys,
            ),
            dspy.context(disable_history=True),
        ):
            await _consolidate_memory(runtime, turn, answer, memories)

    try:
        await asyncio.create_task(consolidate(), context=Context())
    finally:
        runtime.memory_semaphore.release()


def memory_context(records: Sequence[store.Memory]) -> list[dict]:
    return [
        {
            "id": str(record.id),
            "content": record.content,
            "scope": record.scope,
            "approved": bool(record.approved),
        }
        for record in records
    ]


async def _save_memory(runtime: Runtime, turn: Turn, candidate: memory.MemoryCandidate) -> None:
    if candidate.content is None:
        return
    try:
        async with runtime.sessionmaker.begin() as db:
            await store.save_or_update_memory(
                db,
                project_id=turn.project_id,
                session_id=turn.session_id,
                content=candidate.content,
                approved=candidate.approved,
                memory_id=UUID(candidate.supersedes_id) if candidate.supersedes_id else None,
            )
    except LookupError:
        _LOG.info("Skipped a project memory update outside session %s", turn.session_id)


def _record_consolidation_error(outcome: str, error: BaseException) -> None:
    if active := active_span():
        record(active.set_status, "ERROR")
        record(active.set_attribute, "error.type", type(error).__name__)
        record(
            mlflow.update_current_trace,
            tags={"fleet.outcome": outcome, "fleet.error.stage": "memory"},
        )


async def _consolidate_memory(
    runtime: Runtime,
    turn: Turn,
    answer: str,
    memories: list[dict],
) -> None:
    answer = store.transcript_value(answer)
    try:
        async with asyncio.timeout(_MEMORY_EXECUTION_SECONDS):
            effective = await effective_settings(runtime, turn.account, turn.settings_snapshot)
            async with runtime.sessionmaker() as db:
                versions = await store.active_versions(db, "memory")
                candidates = await store.search_memories(
                    db,
                    f"{turn.prompt}\n{answer}",
                    project_id=turn.project_id,
                    limit=3,
                    include_unapproved=True,
                    include_global=False,
                )
            merged = memory_context(candidates)
            seen_ids = {item["id"] for item in merged}
            for item in memories:
                # Include retrieved global facts as read-only deduplication context so the gate
                # skips facts already covered globally; consolidate_memory forbids updating them.
                if item["id"] not in seen_ids:
                    merged.append(item)
                    seen_ids.add(item["id"])
            async with (
                open_sub_lm(runtime, turn.account, effective) as sub_lm,
                open_decision_lm(runtime, turn.account, effective) as decision_lm,
            ):
                await memory.consolidate_memory(
                    effective,
                    turn.prompt,
                    answer,
                    merged[:3],
                    on_save=functools.partial(_save_memory, runtime, turn),
                    sub_lm=sub_lm,
                    decision_lm=decision_lm,
                    state=versions.get("memory"),
                )
    except asyncio.CancelledError as error:
        _record_consolidation_error("cancelled", error)
        raise
    except Exception as error:
        timed_out = llm.is_timeout_error(error)
        if timed_out:
            _LOG.warning("Memory consolidation timed out for turn %s", turn.run_id)
        else:
            _LOG.warning(
                "Memory consolidation failed for %s (%s)", turn.run_id, type(error).__name__
            )
        _record_consolidation_error("timeout" if timed_out else "failed", error)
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
    activity.evidence(
        row_id,
        outputs={
            "Supplied sources": [
                {
                    "memory_id": str(item.id),
                    **(
                        {"origin_session_id": str(item.origin_session_id)}
                        if item.origin_session_id and item.scope != "global"
                        else {}
                    ),
                    "scope": item.scope,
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
        procedure_query = turn.prompt
        for name in turn.pinned_skills:
            procedure_query = _skill_mention(name).sub(" ", procedure_query)
        async with runtime.sessionmaker() as db:
            # Recall approved project facts first, then fill remaining slots with global facts.
            records = await store.search_memories(
                db,
                turn.prompt,
                project_id=turn.project_id,
                include_global=True,
            )
            procedures = await store.recall_procedures(
                db,
                turn.session_id,
                procedure_query.strip(),
                [name for name, skill in turn.skills.pin_names().items() if skill.name in selected],
                turn.project_id,
            )
            task_memories = records
            if "skill-creator" in selected:
                task_memories = await store.list_approved_session_memories(db, turn.session_id)
        if retrieval is not None:
            record(
                retrieval.set_outputs,
                {"memories": len(task_memories), "procedures": len(procedures)},
            )
        return records, procedures, task_memories
