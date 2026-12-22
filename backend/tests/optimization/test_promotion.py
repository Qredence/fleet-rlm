"""Promoting an artifact to chat and rolling it back."""

import hashlib
import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import dspy
import pytest
from support.jobs import swap_runtime_settings

from fleet_rlm import api, db, llm, opt_runner
from fleet_rlm import memory as memories_api
from fleet_rlm import rlm as workspace_rlm
from fleet_rlm.skills import SkillRegistry, build_skill_selector


async def test_rlm_api_promotes_only_with_current_complete_incumbent_evidence(
    opt_app, monkeypatch, tmp_path
) -> None:
    store = opt_app.store
    runtime = api.app.state.runtime
    admitted = {}

    async def record_admission(_runtime, job_id, *, incumbent, **_kwargs):
        admitted[job_id] = incumbent

    monkeypatch.setattr(opt_runner.admission, "supervise_optimization_job", record_admission)

    async def complete(instruction: str, *, eligible: bool = True):
        response = await opt_app.client.post(
            "/api/optimizations/jobs",
            json={"target": "rlm", "branch_mode": "configured_branch", "force": not eligible},
        )
        assert response.status_code == 201, response.text
        job_id = UUID(response.json()["id"])
        await runtime.optimization_tasks[job_id]
        incumbent = admitted[job_id]
        program = workspace_rlm.build_program(
            runtime.settings, [], sub_lm=runtime.sub_lm, optimized_state=incumbent.state
        )
        signature = program.generate_action.signature
        program.generate_action.signature = signature.append_instructions(instruction)
        path = tmp_path / f"{job_id}.json"
        program.save(path)
        key = opt_app.storage.optimization_artifact_key(job_id, "rlm")
        digest, size = await opt_app.storage.put_object(key, path)
        await store.finish_job(
            runtime.sessionmaker,
            job_id,
            status="completed",
            stage="completed",
            saved=True,
            artifact_object_key=key,
            artifact_sha256=digest,
            artifact_size_bytes=size,
            report_json={
                "rlm_incumbent": incumbent.identity.model_dump(mode="json"),
                "eligible": eligible,
                "verified_ground_truth": True,
                "evaluation_mode": "qualify",
                "holdout_evidence": {"complete": True},
                "candidate_sha256": digest,
            },
        )
        return store.jobs[job_id]

    async def promote(job, *, confirm=False):
        return await opt_app.client.post(
            f"/api/optimizations/jobs/{job.id}/promote",
            json={"confirm_non_qualifying": confirm},
        )

    first = await complete("First incumbent improvement")
    competing = await complete("Earlier experiment", eligible=False)
    assert first.config_json["rlm_incumbent"]["source"] == "default"
    assert first.config_json["rlm_incumbent"] == competing.config_json["rlm_incumbent"]

    async def blocked_reason(job):
        detail = await opt_app.client.get(f"/api/optimizations/jobs/{job.id}")
        assert detail.status_code == 200, detail.text
        return detail.json()["promotion_blocked_reason"]

    complete_row = (first.config_json, first.report_json)
    incumbent = first.config_json["rlm_incumbent"]
    for config, report, saved, message in (
        ({"rlm_incumbent": None}, {}, True, "lacks an incumbent snapshot"),
        ({}, {"rlm_incumbent": {**incumbent, "state_sha256": "0" * 64}}, True, "complete evidence"),
        ({}, {"holdout_evidence": {"complete": False}}, True, "complete evidence"),
        ({}, {"holdout_evidence": None}, True, "complete evidence"),
        ({}, {"candidate_sha256": "0" * 64}, True, "complete evidence"),
        ({}, {}, False, "complete evidence"),
        ({}, {"verified_ground_truth": False}, True, "verified qualification evidence"),
        ({}, {"evaluation_mode": "search"}, True, "verified qualification evidence"),
    ):
        first.config_json = {**complete_row[0], **config}
        first.report_json = {**complete_row[1], **report}
        first.saved = saved
        rejected = await promote(first, confirm=True)
        assert rejected.status_code == 409 and message in rejected.json()["detail"]
        assert await blocked_reason(first) == rejected.json()["detail"]
    first.config_json, first.report_json = complete_row
    first.saved = True
    assert await blocked_reason(first) is None
    # Failing the quality gate needs confirmation. It does not block promotion.
    assert await blocked_reason(competing) is None

    unconfirmed = await promote(competing)
    assert unconfirmed.status_code == 409 and "confirm_non_qualifying" in unconfirmed.text
    promoted = await promote(first)
    assert promoted.status_code == 200 and promoted.json()["activation_mode"] == "qualified"
    stale = await promote(competing, confirm=True)
    assert stale.status_code == 409 and "serving RLM changed" in stale.text

    next_job = await complete("Fresh experiment", eligible=False)
    assert next_job.config_json["rlm_incumbent"]["promotion_id"] == promoted.json()["id"]
    snapshot = admitted[next_job.id]
    assert (
        "First incumbent improvement"
        in snapshot.state["generate_action"]["signature"]["instructions"]
    )
    experimental = await promote(next_job, confirm=True)
    assert experimental.status_code == 200, experimental.text
    assert experimental.json()["activation_mode"] == "experimental"


@pytest.mark.parametrize(
    ("changes", "status_code", "message"),
    [
        ({"target": "skill_revision"}, 400, "cannot be promoted"),
        ({"target": "skill_revision", "status": "running"}, 400, "cannot be promoted"),
        ({"status": "queued"}, 409, "Wait for the run"),
        ({"status": "running"}, 409, "Wait for the run"),
        ({"status": "failed"}, 409, "Re-run this evaluation"),
        ({"status": "cancelled"}, 409, "Re-run this evaluation"),
        ({"artifact_object_key": None}, 409, "No artifact was saved"),
        ({"artifact_sha256": None}, 409, "No artifact was saved"),
        ({"artifact_size_bytes": None}, 409, "No artifact was saved"),
        ({"decision_provider_id": None}, 422, "registered decision provider"),
        (
            {"decision_provider_id": uuid4(), "resolved_decision_model": None},
            422,
            "exact decision",
        ),
        (
            {"decision_provider_id": uuid4(), "resolved_decision_model": "   "},
            422,
            "exact decision",
        ),
        (
            {"decision_provider_id": uuid4(), "resolved_decision_model": "jev-latest"},
            422,
            "exact decision",
        ),
        (
            {"decision_provider_id": uuid4(), "resolved_decision_model": "typesafe:jev-preview"},
            422,
            "exact decision",
        ),
    ],
)
async def test_job_detail_reports_the_reason_promotion_rejects(
    opt_app, changes, status_code, message
) -> None:
    job = db.OptimizationJob(
        **{
            "id": uuid4(),
            "target": "memory",
            "config_json": {},
            "progress_json": {},
            "cancel_requested": False,
            "status": "completed",
            "stage": "completed",
            "dataset_source": "builtin",
            "saved": True,
            "artifact_object_key": "optimizations/artifacts/blocked/memory.json",
            "artifact_sha256": "0" * 64,
            "artifact_size_bytes": 2,
            "report_json": {"eligible": True},
            "log_tail": "",
            "created_at": datetime.now(UTC),
            **changes,
        }
    )
    opt_app.store.jobs[job.id] = job
    url = f"/api/optimizations/jobs/{job.id}"
    rejected = await opt_app.client.post(f"{url}/promote", json={"confirm_non_qualifying": True})
    assert rejected.status_code == status_code, rejected.text
    reason = rejected.json()["detail"]
    assert message in reason
    assert (await opt_app.client.get(url)).json()["promotion_blocked_reason"] == reason


async def test_promote_force_guard_per_target_reanchor_pinning_and_rollback(
    opt_app, monkeypatch, tmp_path, caplog
) -> None:
    client = opt_app.client
    mem_store = opt_app.store
    storage = opt_app.storage

    # Build valid MemoryGate and SkillSelector artifacts
    gate = dspy.Predict(memories_api.MemoryGate)
    gate_tmp = tmp_path / "gate_seed.json"
    gate.save(gate_tmp)
    gate_bytes = gate_tmp.read_bytes()
    gate_sha = hashlib.sha256(gate_bytes).hexdigest()

    selector = SkillRegistry.load(opt_app.settings.skills_dir).available_skills(opt_app.settings)
    skills_model = "typesafe:jev-1.14.0"
    calibration = build_skill_selector(selector).calibration(skills_model)
    calibration.thresholds["table"].threshold = 0.83
    sel_tmp = tmp_path / "sel_seed.json"
    sel_tmp.write_text(calibration.model_dump_json())
    sel_bytes = sel_tmp.read_bytes()
    sel_sha = hashlib.sha256(sel_bytes).hexdigest()

    # 1. --force ReAnchor run with eligible=False requires confirm_non_qualifying=True
    forced_id = uuid4()
    forced_key = "optimizations/artifacts/forced/memory.json"
    storage.objects[forced_key] = gate_bytes
    mem_store.jobs[forced_id] = db.OptimizationJob(
        id=forced_id,
        target="memory",
        config_json={},
        progress_json={},
        cancel_requested=False,
        status="completed",
        stage="completed",
        dataset_source="builtin",
        dataset_name="memory.jsonl",
        saved=True,
        baseline_score=0.70,
        optimized_score=0.71,
        artifact_object_key=forced_key,
        artifact_sha256=gate_sha,
        artifact_size_bytes=len(gate_bytes),
        report_json={"eligible": False, "saved": True},
        created_at=datetime.now(UTC),
    )
    unpinned_blocked = await client.post(
        f"/api/optimizations/jobs/{forced_id}/promote",
        json={"confirm_non_qualifying": True, "pin_decision_model": False},
    )
    assert unpinned_blocked.status_code == 422
    assert "registered decision provider" in unpinned_blocked.json()["detail"]

    # 2. Per-target ReAnchor pinning: skills uses Provider A, memory uses Provider B,
    #    and NEITHER clobbers workspace_settings.decision_model!
    prov_a = (
        await client.post(
            "/api/optimizations/providers",
            json={
                "name": "Skills Provider A",
                "dialect": "typesafe",
                "base_url": "https://skills-a.example.com/v1",
                "api_key": "ts_providerakey1111111111",
                "default_model": "jev-1.14.0",
            },
        )
    ).json()
    prov_b = (
        await client.post(
            "/api/optimizations/providers",
            json={
                "name": "Memory Provider B",
                "dialect": "typesafe",
                "base_url": "https://api.typesafe.ai",
                "api_key": "ts_providerbkey2222222222",
                "default_model": "jev-1.15.0",
            },
        )
    ).json()

    skills_job_id = uuid4()
    skills_key = "optimizations/artifacts/skills-a/skills.json"
    storage.objects[skills_key] = sel_bytes
    skills_job = mem_store.jobs[skills_job_id] = db.OptimizationJob(
        id=skills_job_id,
        target="skills",
        config_json={},
        progress_json={},
        cancel_requested=False,
        status="completed",
        stage="completed",
        dataset_source="builtin",
        dataset_name="skills.jsonl",
        saved=True,
        baseline_score=0.72,
        optimized_score=0.91,
        artifact_object_key=skills_key,
        artifact_sha256=sel_sha,
        artifact_size_bytes=len(sel_bytes),
        decision_provider_id=UUID(prov_a["id"]),
        resolved_decision_model=skills_model,
        report_json={"eligible": True, "saved": True},
        created_at=datetime.now(UTC),
    )

    mem_job_id = uuid4()
    mem_key = "optimizations/artifacts/mem-b/memory.json"
    storage.objects[mem_key] = gate_bytes
    mem_store.jobs[mem_job_id] = db.OptimizationJob(
        id=mem_job_id,
        target="memory",
        config_json={},
        progress_json={},
        cancel_requested=False,
        status="completed",
        stage="completed",
        dataset_source="builtin",
        dataset_name="memory.jsonl",
        saved=True,
        baseline_score=0.75,
        optimized_score=0.93,
        artifact_object_key=mem_key,
        artifact_sha256=gate_sha,
        artifact_size_bytes=len(gate_bytes),
        decision_provider_id=UUID(prov_b["id"]),
        resolved_decision_model="typesafe:jev-1.15.0",
        report_json={"eligible": True, "saved": True},
        created_at=datetime.now(UTC),
    )

    forced = mem_store.jobs[forced_id]
    forced.decision_provider_id = UUID(prov_b["id"])
    forced.resolved_decision_model = "typesafe:jev-1.15.0"
    blocked = await client.post(
        f"/api/optimizations/jobs/{forced_id}/promote",
        json={"confirm_non_qualifying": False},
    )
    assert blocked.status_code == 409
    unpinned_memory = await client.post(
        f"/api/optimizations/jobs/{forced_id}/promote",
        json={"confirm_non_qualifying": True, "pin_decision_model": False},
    )
    assert unpinned_memory.status_code == 422
    assert "pinned decision model and provider" in unpinned_memory.json()["detail"]
    allowed = await client.post(
        f"/api/optimizations/jobs/{forced_id}/promote",
        json={"confirm_non_qualifying": True},
    )
    assert allowed.status_code == 200
    skills_promotion_url = f"/api/optimizations/jobs/{skills_job_id}/promote"
    downloads = storage.download_calls
    unpinned = await client.post(skills_promotion_url, json={"pin_decision_model": False})
    assert unpinned.status_code == 422
    assert "pinned decision model" in unpinned.json()["detail"]
    assert storage.download_calls == downloads

    for model, error in (
        (None, "exact decision model snapshot"),
        ("typesafe:jev-latest", "exact decision model snapshot"),
        ("typesafe:jev-1.15.0", "does not match the evaluated model"),
    ):
        skills_job.resolved_decision_model = model
        incompatible = await client.post(skills_promotion_url, json={})
        assert incompatible.status_code == 422
        assert error in incompatible.json()["detail"]
    assert all(promotion.target != "skills" for promotion in mem_store.promotions)
    skills_job.resolved_decision_model = skills_model

    p_skills = await client.post(skills_promotion_url, json={})
    assert p_skills.status_code == 200, p_skills.text
    assert p_skills.json()["resolved_decision_model"] == skills_model
    assert p_skills.json()["decision_provider_id"] == prov_a["id"]
    assert p_skills.json()["decision_provider_name"] == "Skills Provider A"
    assert p_skills.json()["optimized_score"] == 0.91
    assert p_skills.json()["baseline_score"] == 0.72

    p_mem = await client.post(f"/api/optimizations/jobs/{mem_job_id}/promote", json={})
    assert p_mem.status_code == 200, p_mem.text
    assert p_mem.json()["decision_provider_id"] == prov_b["id"]
    assert p_mem.json()["decision_provider_name"] == "Memory Provider B"

    # Global workspace_settings.decision_model was NEVER mutated!
    assert "decision_model" not in mem_store.overrides

    # resolve_active_artifacts builds distinct LMs for skills and memory independently!
    built_calls: list[tuple[str, str, str, str | None, str | None]] = []
    real_build_lm = llm.build_dspy_lm

    def spy_build_lm(dialect, api_mode, model, api_key=None, base_url=None, **kwargs):
        built_calls.append((dialect, api_mode, model, api_key, base_url))
        return real_build_lm(dialect, api_mode, model, api_key, base_url, **kwargs)

    monkeypatch.setattr(llm, "build_dspy_lm", spy_build_lm)
    active = await opt_runner.resolve_active_artifacts(api.app.state.runtime, opt_app.settings)
    assert active.settings.skill_selector_path is not None
    assert active.settings.memory_gate_path is not None
    assert active.skills_decision_lm is not None
    assert active.memory_decision_lm is not None
    assert active.skills_decision_lm is not active.memory_decision_lm
    router = build_skill_selector(
        selector, active.settings.skill_selector_path, decision_model=skills_model
    )
    assert active.skills_decision_lm.model == skills_model
    assert router.threshold_parameters()["table"]["threshold"] == 0.83
    assert (
        "typesafe",
        "auto",
        skills_model,
        "ts_providerakey1111111111",
        "https://skills-a.example.com/v1",
    ) in built_calls
    assert (
        "typesafe",
        "auto",
        "typesafe:jev-1.15.0",
        "ts_providerbkey2222222222",
        "https://api.typesafe.ai",
    ) in built_calls

    # 3. Rollback history stepping cleanly backward across P3 -> P2 -> P1 -> default!
    mem_job_3 = uuid4()
    mem_key_3 = "optimizations/artifacts/mem-3/memory.json"
    storage.objects[mem_key_3] = gate_bytes
    mem_store.jobs[mem_job_3] = db.OptimizationJob(
        id=mem_job_3,
        target="memory",
        config_json={},
        progress_json={},
        cancel_requested=False,
        status="completed",
        stage="completed",
        dataset_source="builtin",
        dataset_name="memory.jsonl",
        saved=True,
        baseline_score=0.80,
        optimized_score=0.95,
        decision_provider_id=UUID(prov_b["id"]),
        resolved_decision_model="typesafe:jev-1.15.0",
        artifact_object_key=mem_key_3,
        artifact_sha256=gate_sha,
        artifact_size_bytes=len(gate_bytes),
        report_json={"eligible": True, "saved": True},
        created_at=datetime.now(UTC),
    )
    p3 = await client.post(f"/api/optimizations/jobs/{mem_job_3}/promote", json={})
    assert p3.status_code == 200
    p3_id = p3.json()["id"]
    p2_id = p_mem.json()["id"]
    p1_id = allowed.json()["id"]

    # Overview exposes previous_promotion = P2 while active = P3
    ov_before = (await client.get("/api/optimizations/overview")).json()
    mem_target = next(t for t in ov_before["targets"] if t["target"] == "memory")
    assert mem_target["active_promotion"]["id"] == p3_id
    assert mem_target["previous_promotion"]["id"] == p2_id
    assert mem_target["previous_promotion"]["decision_provider_name"] == "Memory Provider B"

    # Rollback 1: P3 -> P2
    rb1 = (
        await client.post("/api/optimizations/targets/memory/rollback", json={"mode": "previous"})
    ).json()
    assert rb1["active_promotion"]["id"] == p2_id
    assert rb1["previous_promotion"]["id"] == p1_id

    # Rollback 2: P2 -> P1 (does NOT toggle back to P3!)
    rb2 = (
        await client.post("/api/optimizations/targets/memory/rollback", json={"mode": "previous"})
    ).json()
    assert rb2["active_promotion"]["id"] == p1_id
    assert rb2["previous_promotion"] is None
    assert rb2["can_rollback_previous"] is False

    # Rollback 3: P1 -> default
    rb3 = (
        await client.post("/api/optimizations/targets/memory/rollback", json={"mode": "previous"})
    ).json()
    assert rb3["source"] == "default"
    assert rb3["active_promotion"] is None
    assert "decision_model" not in mem_store.overrides

    # Unpromoted local gate paths are ignored by chat, overview, and settings status.
    await client.post("/api/optimizations/targets/skills/rollback", json={"mode": "env"})
    local_settings = opt_app.settings.model_copy(
        update={
            "skill_selector_path": sel_tmp,
            "memory_gate_path": gate_tmp,
        }
    )
    swap_runtime_settings(local_settings)
    ov_local = (await client.get("/api/optimizations/overview")).json()
    for t_name in ("skills", "memory"):
        t_view = next(t for t in ov_local["targets"] if t["target"] == t_name)
        assert t_view["source"] == "default"
        assert t_view["env_path"] is None
    settings_view = (await client.get("/api/settings")).json()["status"]
    assert settings_view["skill_selector_path"] is None
    assert settings_view["memory_gate_path"] is None
    assert "not loaded by chat serving" in settings_view["skill_selector_calibration"]["detail"]
    assert "not loaded by chat serving" in settings_view["memory_gate_calibration"]["detail"]

    # Deleted provider produces a distinct 422 on promote.
    skills_job.decision_provider_id = uuid4()
    missing_prov = await client.post(skills_promotion_url, json={})
    assert missing_prov.status_code == 422
    assert "no longer exists" in missing_prov.json()["detail"]

    # resolve_active_artifacts strips local paths, honors targets=, and validates decision.model.
    local_stripped = await opt_runner.resolve_active_artifacts(
        api.app.state.runtime, local_settings, targets=("rlm",)
    )
    assert local_stripped.settings.skill_selector_path is None
    assert local_stripped.settings.memory_gate_path is None
    assert local_stripped.skills_decision_lm is None
    assert local_stripped.memory_decision_lm is None

    mismatch_promo = db.OptimizationPromotion(
        id=uuid4(),
        target="skills",
        job_id=skills_job_id,
        decision_provider_id=UUID(prov_a["id"]),
        resolved_decision_model="jev-1.15.0",
        artifact_object_key=skills_key,
        artifact_sha256=sel_sha,
        artifact_size_bytes=len(sel_bytes),
        active=True,
        promoted_at=datetime.now(UTC) + timedelta(minutes=1),
    )
    mem_store.promotions.append(mismatch_promo)
    with caplog.at_level(logging.WARNING, logger="fleet_rlm.opt_runner"):
        active_mismatch = await opt_runner.resolve_active_artifacts(
            api.app.state.runtime, local_settings, targets=("skills",)
        )
    assert active_mismatch.settings.skill_selector_path is None
    assert active_mismatch.skills_decision_lm is None
    mem_store.promotions.remove(mismatch_promo)

    # Restore original settings for subsequent tests.
    swap_runtime_settings(opt_app.settings)
