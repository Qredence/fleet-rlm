"""Prepare an isolated evaluation and validate versioned evidence for Memory review."""

import hashlib
import json
from pathlib import Path
from uuid import UUID

import dspy
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import agent, interpreter, opt_runner, rlm, skills, tools, workspace_files
from .. import db as store
from .. import memory as memories_api
from ..config import RLM_LIMITS
from ..skills import _host_tools_path
from .dependencies import Runtime
from .models import _chat_model, _effective_settings, _workspace_sub_lm

BENCHMARK = "web-truncation-v1"


def covered(memory: store.Memory) -> bool:
    return memory.source_run_id is not None and memory.skill_name == "web-research"


def _truncated_source():
    return store.Run.ui_parts.contains(
        [
            {"type": "data-web-call", "data": {"tool": "web_open", "outcome": "truncated"}},
        ]
    )


async def available(db: AsyncSession, memory: store.Memory) -> bool:
    return covered(memory) and bool(
        await db.scalar(select(_truncated_source()).where(store.Run.id == memory.source_run_id))
    )


async def summaries(db: AsyncSession, ids: list[UUID]):
    if not ids:
        return {}
    query = (
        select(store.Memory.id, _truncated_source(), latest_job_id())
        .outerjoin(
            store.Run,
            store.Run.id == store.Memory.source_run_id,
        )
        .where(store.Memory.id.in_(ids))
    )
    return {
        id: {"evaluation_available": bool(has_case), "evaluation_job_id": job_id}
        for id, has_case, job_id in await db.execute(query)
    }


def latest_job_id():
    job = store.OptimizationJob
    return (
        select(job.id)
        .where(job.memory_id == store.Memory.id)
        .order_by(job.created_at.desc(), job.id.desc())
        .limit(1)
        .correlate(store.Memory)
        .scalar_subquery()
    )


async def latest_job(db: AsyncSession, memory_id: UUID):
    job = store.OptimizationJob
    return await db.scalar(
        select(job)
        .where(job.memory_id == memory_id)
        .order_by(job.created_at.desc(), job.id.desc())
        .limit(1)
    )


def report(job: store.OptimizationJob | None, fingerprint: str):
    if job is None or job.status != "completed":
        return {}
    evidence = job.report_json or {}
    if evidence.get("fingerprint") != fingerprint or evidence.get("scope") != "global":
        return {}
    return evidence


def qualifies(evidence: dict, content: str) -> bool:
    return any(
        evidence.get("versions", {}).get(arm) == content
        and evidence.get("results", {}).get(arm, {}).get("qualified") is True
        for arm in ("current", "proposal")
    )


def _model_state(model: dspy.LM):
    state = model.dump_state()
    if "api_key" in model.kwargs:
        state["api_key"] = model.kwargs["api_key"]
    return state


async def snapshot(runtime: Runtime):
    effective = await _effective_settings(runtime)
    active = await opt_runner.resolve_active_artifacts(runtime, effective, targets=("rlm",))
    root, _ = await _chat_model(runtime, active.settings, None)
    sub = await _workspace_sub_lm(runtime, active.settings)
    if not isinstance(root, dspy.LM) or not isinstance(sub, dspy.LM):
        raise HTTPException(409, "Evaluation requires a serving model supported by the optimizer.")
    skill = runtime.skills.pin_names().get("web-research")
    tools_path = _host_tools_path(skill) if skill is not None else None
    if skill is None or tools_path is None or skill.unavailable_reason(effective):
        raise HTTPException(409, "Evaluation requires the bundled web-research skill.")
    folder = opt_runner.memory_workflow()
    files = tuple(folder / name for name in ("evaluate.py", "SKILL.md", f"{BENCHMARK}.jsonl"))
    digest = hashlib.sha256()
    for file in (
        *files,
        tools_path,
        skill.path,
        Path(agent.__file__),
        Path(skills.__file__),
        *sorted(Path(interpreter.__file__).parent.glob("*.py")),
        Path(workspace_files.__file__),
        Path(memories_api.__file__),
        Path(tools.__file__),
        Path(rlm.__file__),
        *sorted(Path(store.__file__).parent.glob("*.py")),
    ):
        digest.update(file.read_bytes())
    states = {"root": _model_state(root), "sub": _model_state(sub)}
    serving = {
        "models": {role: model["model"] for role, model in states.items()},
        "limits": effective.model_dump(
            include=RLM_LIMITS | {"daytona_image"},
            mode="json",
        ),
        "dspy": dspy.__version__,
    }
    provenance = {
        "serving": serving,
        "state": active.rlm_state,
        "model_state": {
            role: {k: v for k, v in model.items() if k != "api_key"}
            for role, model in states.items()
        },
    }
    digest.update(json.dumps(provenance, sort_keys=True, default=str).encode())
    return active.settings, {
        "benchmark": BENCHMARK,
        "fingerprint": digest.hexdigest(),
        "serving": serving,
        "state": active.rlm_state,
        "web_skill": {
            "name": skill.name,
            "description": skill.description,
            "body": skill.body,
            "path": str(skill.path.resolve()),
            "allowed_tools": skill.allowed_tools,
            "mcp_servers": skill.mcp_servers,
        },
        **states,
    }


async def start(runtime: Runtime, memory_id: UUID):
    async with runtime.sessionmaker() as db:
        memory = await db.get(store.Memory, memory_id)
        if memory is None:
            raise HTTPException(404, "Memory not found")
        if memory.approved or not await available(db, memory):
            raise HTTPException(409, "Benchmark unavailable for this pending memory")
        content = memory.content
    settings, config = await snapshot(runtime)
    async with runtime.sessionmaker() as db:
        job = await latest_job(db, memory_id)
        if job is not None and job.status in {"queued", "running"}:
            return job.id
        evidence = report(job, config["fingerprint"])
        if any(
            evidence.get("versions", {}).get(arm) == content
            and evidence.get("results", {}).get(arm, {}).get("verdict") != "Inconclusive"
            for arm in ("current", "proposal")
        ):
            assert job is not None
            return job.id
    try:
        job = await opt_runner.admit_optimization_job(
            runtime,
            opt_runner.JobRunSpec(
                target="procedure_memory",
                memory_id=memory_id,
                evaluation={**config, "content": content},
            ),
            effective=settings,
            dataset_id=None,
            branch_mode=None,
            custom_database_url=None,
            allow_direct_opt_in=False,
        )
    except opt_runner.JobAdmissionError as error:
        raise HTTPException(404 if error.not_found else 409, str(error)) from error
    except store.OptimizationConflictError as error:
        async with runtime.sessionmaker() as db:
            job = await latest_job(db, memory_id)
        if job is None or job.status not in {"queued", "running"}:
            raise HTTPException(409, "Another memory evaluation is running") from error
    return job.id
