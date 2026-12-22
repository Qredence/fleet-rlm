"""The evaluation that a global procedure needs before approval."""

import shutil
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import dspy
import pytest
from pydantic import SecretStr

from fleet_rlm import api, db, opt_runner, resources, skills
from fleet_rlm.skills import SkillRegistry


async def test_memory_evaluation_approval_and_proposal_follow_exact_text(offline, monkeypatch):
    from fleet_rlm.http import memory_evaluations

    memory = db.Memory(
        session_id=offline.store.session_id,
        source_run_id=uuid4(),
        approved=False,
        skill_name="web-research",
        procedure_scope="session",
        content="Original procedure.",
    )
    offline.store.add(memory)
    original, proposal = memory.content, "Use the narrower source when extraction is truncated."
    job = db.OptimizationJob(
        id=uuid4(),
        memory_id=memory.id,
        status="completed",
        report_json={
            "fingerprint": "serving-v1",
            "scope": "global",
            "offer_proposal": True,
            "versions": {"current": original, "proposal": proposal},
            "results": {
                "current": {"verdict": "Worse", "qualified": False},
                "proposal": {"verdict": "Improved", "qualified": True},
            },
        },
    )
    monkeypatch.setattr(memory_evaluations, "available", AsyncMock(return_value=True))
    snapshot = AsyncMock(return_value=(None, {"fingerprint": "serving-v1"}))
    monkeypatch.setattr(memory_evaluations, "snapshot", snapshot)
    monkeypatch.setattr(memory_evaluations, "latest_job", AsyncMock(return_value=job))
    summary = {"evaluation_available": True, "evaluation_job_id": job.id}
    monkeypatch.setattr(
        memory_evaluations, "summaries", AsyncMock(return_value={memory.id: summary})
    )
    get = offline.store.get

    async def lookup(model, id, **kwargs):
        if model is db.OptimizationJob:
            return job if id == job.id else None
        return await get(model, id, **kwargs)

    monkeypatch.setattr(offline.store, "get", lookup)
    path = f"/api/memories/{memory.id}"
    approve = {"approved": True, "procedure_scope": "global"}
    assert (await offline.client.post(f"{path}/evaluate")).json() == {"job_id": str(job.id)}
    assert (await offline.client.patch(path, json=approve)).status_code == 409
    payload = {"use_proposal_from": str(job.id)}
    applied = await offline.client.patch(path, json=payload)
    assert applied.status_code == 200 and applied.json()["content"] == proposal
    assert not applied.json()["approved"]
    assert applied.json()["evaluation_job_id"] == str(job.id)
    assert (await offline.client.patch(path, json=payload)).status_code == 409
    snapshot.return_value = (None, {"fingerprint": "serving-v2"})
    assert (await offline.client.patch(path, json=approve)).status_code == 409
    snapshot.return_value = (None, {"fingerprint": "serving-v1"})
    assert (await offline.client.patch(path, json=approve)).json()["procedure_scope"] == "global"
    edited = (await offline.client.patch(path, json={"content": "Changed text."})).json()
    assert not edited["approved"] and edited["procedure_scope"] == "session"
    assert (await offline.client.patch(path, json=approve)).status_code == 409
    session_approval = await offline.client.patch(
        path,
        json={
            "approved": True,
            "procedure_scope": "session",
        },
    )
    assert session_approval.status_code == 200 and session_approval.json()["approved"]


@pytest.mark.parametrize(
    ("change", "status"),
    [({"content": "Edited procedure."}, 409), ({"approved": True}, 409), (None, 404)],
)
async def test_memory_evaluation_rechecks_pending_text_at_admission(
    offline, monkeypatch, change, status
):
    from fleet_rlm.http import memory_evaluations

    memory = db.Memory(
        session_id=offline.store.session_id,
        source_run_id=uuid4(),
        approved=False,
        skill_name="web-research",
        content="Original procedure.",
    )
    offline.store.add(memory)
    path = f"/api/memories/{memory.id}"
    get = AsyncMock(wraps=offline.store.get)
    add = Mock(wraps=offline.store.add)
    monkeypatch.setattr(offline.store, "get", get)
    monkeypatch.setattr(offline.store, "add", add)

    @asynccontextmanager
    async def begin():
        yield offline.store

    async def snapshot(runtime):
        if change is None:
            response = await offline.client.delete(path)
            assert response.status_code == 204
        else:
            response = await offline.client.patch(path, json=change)
            assert response.status_code == 200
        get.reset_mock()
        return runtime.settings, {"benchmark": "web-truncation-v1", "fingerprint": "serving"}

    monkeypatch.setattr(offline.store, "begin", begin)
    monkeypatch.setattr(memory_evaluations, "available", AsyncMock(return_value=True))
    monkeypatch.setattr(memory_evaluations, "snapshot", snapshot)
    monkeypatch.setattr(memory_evaluations, "latest_job", AsyncMock(return_value=None))
    monkeypatch.setattr(
        opt_runner.admission,
        "_resolve_job_branch",
        AsyncMock(return_value=("configured_branch", "unused")),
    )
    supervise = AsyncMock()
    reap = AsyncMock()
    monkeypatch.setattr(opt_runner.admission, "supervise_optimization_job", supervise)
    monkeypatch.setattr(db, "reap_stale_optimization_jobs", reap)

    response = await offline.client.post(f"{path}/evaluate")

    assert response.status_code == status
    get.assert_awaited_once_with(db.Memory, memory.id, with_for_update=True)
    add.assert_not_called()
    supervise.assert_not_called()
    reap.assert_not_awaited()


async def test_memory_evaluation_returns_job_after_concurrent_admission(offline, monkeypatch):
    from fleet_rlm.http import memory_evaluations

    memory = db.Memory(
        session_id=offline.store.session_id,
        source_run_id=uuid4(),
        approved=False,
        skill_name="web-research",
        content="Original procedure.",
    )
    offline.store.add(memory)
    job = db.OptimizationJob(id=uuid4(), memory_id=memory.id, status="queued")
    runtime = api.app.state.runtime
    monkeypatch.setattr(memory_evaluations, "available", AsyncMock(return_value=True))
    monkeypatch.setattr(
        memory_evaluations,
        "snapshot",
        AsyncMock(
            return_value=(
                runtime.settings,
                {"benchmark": "web-truncation-v1", "fingerprint": "serving"},
            )
        ),
    )
    monkeypatch.setattr(memory_evaluations, "latest_job", AsyncMock(side_effect=[None, job]))
    monkeypatch.setattr(
        opt_runner.admission,
        "_resolve_job_branch",
        AsyncMock(return_value=("configured_branch", "unused")),
    )
    monkeypatch.setattr(
        db, "create_optimization_job", AsyncMock(side_effect=db.OptimizationConflictError)
    )
    monkeypatch.setattr(db, "reap_stale_optimization_jobs", AsyncMock(return_value=0))

    response = await offline.client.post(f"/api/memories/{memory.id}/evaluate")

    assert response.status_code == 202
    assert response.json() == {"job_id": str(job.id)}


async def test_memory_evaluation_fingerprint_includes_recall_code(offline, monkeypatch, tmp_path):
    from fleet_rlm.http import memory_evaluations

    runtime = api.app.state.runtime
    settings = runtime.settings.model_copy(update={"tavily_api_key": SecretStr("fixture")})
    runtime = replace(runtime, skills=SkillRegistry.load(skills.bundled_skills_dir()))
    model = dspy.LM("openai/gpt-4o-mini", api_key="fixture")
    monkeypatch.setattr(memory_evaluations, "effective_settings", AsyncMock(return_value=settings))
    monkeypatch.setattr(
        opt_runner,
        "resolve_active_artifacts",
        AsyncMock(return_value=SimpleNamespace(settings=settings, rlm_state=None)),
    )
    monkeypatch.setattr(memory_evaluations, "chat_model", AsyncMock(return_value=(model, "")))
    monkeypatch.setattr(memory_evaluations, "workspace_sub_lm", AsyncMock(return_value=model))
    package = shutil.copytree(resources.PACKAGE_ROOT, tmp_path / "fleet_rlm")
    source = package / "db" / "memories.py"
    monkeypatch.setattr(resources, "PACKAGE_ROOT", package)
    _, original = await memory_evaluations.snapshot(runtime)
    job = db.OptimizationJob(
        status="completed",
        report_json={
            "fingerprint": original["fingerprint"],
            "scope": "global",
            "versions": {"current": "Original procedure."},
            "results": {"current": {"qualified": True}},
        },
    )
    assert memory_evaluations.qualifies(
        memory_evaluations.report(job, original["fingerprint"]), "Original procedure."
    )

    before, marker, recall = source.read_text().partition("async def recall_procedures(")
    source.write_text(before + marker + recall.replace("limit = 2", "limit = 3", 1))
    _, changed = await memory_evaluations.snapshot(runtime)

    assert changed["fingerprint"] != original["fingerprint"]
    assert not memory_evaluations.qualifies(
        memory_evaluations.report(job, changed["fingerprint"]), "Original procedure."
    )


async def test_web_procedure_without_benchmark_keeps_session_approval(offline, monkeypatch):
    from fleet_rlm.http import memory_evaluations

    memory = db.Memory(
        session_id=offline.store.session_id,
        source_run_id=uuid4(),
        approved=False,
        skill_name="web-research",
        procedure_scope="session",
        content="Use a primary source.",
    )
    offline.store.add(memory)
    monkeypatch.setattr(memory_evaluations, "available", AsyncMock(return_value=False))
    path = f"/api/memories/{memory.id}"
    assert (await offline.client.post(f"{path}/evaluate")).status_code == 409
    assert (
        await offline.client.patch(
            path,
            json={
                "approved": True,
                "procedure_scope": "global",
            },
        )
    ).status_code == 409
    assert (
        await offline.client.patch(
            path,
            json={
                "approved": True,
                "procedure_scope": "session",
            },
        )
    ).status_code == 200
