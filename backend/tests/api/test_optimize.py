"""The Optimization page's routes, and the version chats use."""

import asyncio
import json
from types import SimpleNamespace
from uuid import UUID, uuid4

import dspy
import pytest
from fastapi import HTTPException
from sqlalchemy import delete
from support.api import PAYLOAD

from fleet_rlm import agent, db, llm, optimize_runs, skills, tools
from fleet_rlm.http import optimize as http_optimize
from fleet_rlm.http.turn import memories, routing
from fleet_rlm.memory import memory_criteria_sha256
from fleet_rlm.skills import SkillRegistry, build_skill_selector, unavailable_skill_selection

URL = "/api/optimize"
MODEL = "typesafe:jev-1.14.0"
ROWS = "\n".join(
    json.dumps({"task": f"Task {n}", "answer": "Done", "split": split, **label})
    for n, split in enumerate(["train"] * 4 + ["val"] * 2 + ["holdout"] * 2)
    for label in (
        {"worth_saving": True, "action": "insert", "scope": "global"},
        {"worth_saving": False, "action": "skip"},
    )
)


@pytest.fixture
async def optimize(workspace_api, monkeypatch):
    """The routes, with a worker that reports whatever a test puts in `result`."""
    client, runtime = workspace_api
    runtime.settings.decision_model = MODEL
    runtime.decision_lm = dspy.LM(MODEL)
    runtime.optimizations, runtime.mlflow_optimization_experiment_id = set(), "7"
    page = SimpleNamespace(client=client, runtime=runtime, result={}, jobs=[], go=asyncio.Event())

    async def work(_db, _run_id, job, report):
        page.jobs.append(job)
        await page.go.wait()
        report.result = dict(page.result)
        return 0

    async def finish():
        page.go.set()
        await asyncio.gather(*runtime.optimizations)
        page.go.clear()

    async def start(**choice):
        body = {"program": "memory", "kind": "optimize", **choice}
        return await client.post(f"{URL}/runs", json=body)

    async def clear():
        async with runtime.sessionmaker.begin() as session:
            await session.execute(delete(db.OptimizationRun))
            await session.execute(delete(db.Dataset))

    monkeypatch.setattr(optimize_runs, "_work", work)
    page.start, page.finish = start, finish
    await clear()
    yield page
    await optimize_runs.stop_all(runtime.optimizations)
    await clear()


async def test_a_run_becomes_the_version_chats_use(optimize):
    page, client = optimize, optimize.client
    page.runtime.settings.mlflow_tracking_uri = "http://mlflow.test"
    empty = (await client.get(URL)).json()
    assert empty["models"]["memory"] == MODEL
    assert empty["runs"] == empty["datasets"] == empty["ignored"] == []

    started = await page.start()
    assert started.status_code == 201
    run_id = started.json()
    busy = await page.start(program="agent")
    assert busy.status_code == 409 and "Another optimization" in busy.json()["detail"]
    [running] = (await client.get(URL)).json()["runs"]
    assert (running["id"], running["status"]) == (run_id, "running")
    # It has no version yet.
    choice = {"run_id": run_id}
    assert (await client.put(f"{URL}/versions/memory", json=choice)).status_code == 409

    v2_state = {
        "version": 2,
        "decision_model": MODEL,
        "criteria_sha256": memory_criteria_sha256(),
        "fields": {},
    }
    page.result = {
        "scores": {"cases": 1, "before": 0.0, "after": 100.0},
        "cases": [{"id": "case-1", "task": "Remember", "before": 0.0, "after": 100.0}],
        "changes": [{"name": "worth_saving", "before": 0.5, "after": 0.4}],
        "state": v2_state,
        "mlflow_run_id": "abc",
    }
    await page.finish()
    report = (await client.get(f"{URL}/runs/{run_id}")).json()
    assert report["status"] == "completed" and report["scores"] == page.result["scores"]
    assert report["cases"] == page.result["cases"] and report["changes"] == page.result["changes"]
    assert report["mlflow_url"] == "http://mlflow.test/#/experiments/7/runs/abc"
    assert "state" not in report
    assert (await client.get(f"{URL}/runs/{uuid4()}")).status_code == 404

    assert (await client.put(f"{URL}/versions/skills", json=choice)).status_code == 409
    assert (await client.put(f"{URL}/versions/memory", json=choice)).status_code == 204
    in_use = (await client.get(URL)).json()
    assert in_use["runs"][0]["active"] and in_use["ignored"] == []
    # A gate version counts only with the exact model it was tuned for.
    page.runtime.decision_lm = dspy.LM("typesafe:jev-1.15.0")
    assert (await client.get(URL)).json()["ignored"] == ["memory"]

    # The next run starts from the version in use. An evaluation produces none.
    page.result = {"scores": {"cases": 1, "before": 100.0}}
    scored = (await page.start(kind="evaluate")).json()
    await page.finish()
    assert [job.state for job in page.jobs] == [None, v2_state]
    refused = await client.put(f"{URL}/versions/memory", json={"run_id": scored})
    newest, first = (await client.get(URL)).json()["runs"]
    assert refused.status_code == 409 and first["active"]
    assert (newest["id"], newest["settings"]["version"]) == (scored, run_id)

    assert (await client.put(f"{URL}/versions/memory", json={"run_id": None})).status_code == 204
    assert not any(run["active"] for run in (await client.get(URL)).json()["runs"])


async def test_cancelling_a_run(optimize):
    run_id = (await optimize.start()).json()
    cancel = f"{URL}/runs/{run_id}/cancel"
    assert (await optimize.client.post(cancel)).status_code == 204
    assert (await optimize.client.post(cancel)).status_code == 409
    await optimize.finish()  # Its process reports a result, which no longer counts.
    [run] = (await optimize.client.get(URL)).json()["runs"]
    assert run["status"] == "cancelled" and run["scores"] == {}


async def test_datasets(optimize):
    client = optimize.client

    def upload(text, name="My cases", program="memory"):
        files = {"file": ("cases.jsonl", text.encode())}
        return client.post(f"{URL}/datasets", files=files, data={"program": program, "name": name})

    bad = await upload('{"task": "No label"}\n')
    assert bad.status_code == 422 and "worth_saving" in bad.json()["detail"]
    saved = await upload(ROWS)
    assert saved.status_code == 201, saved.text
    assert (await upload(ROWS)).status_code == 409
    dataset = saved.json()
    assert dataset == {"id": dataset["id"], "program": "memory", "name": "My cases"}
    assert (await client.get(URL)).json()["datasets"] == [dataset]

    assert (await optimize.start(program="agent", dataset_id=dataset["id"])).status_code == 404
    assert (await optimize.start(dataset_id=dataset["id"], model="typesafe:other")).is_success
    await optimize.finish()
    [job] = optimize.jobs
    assert len(job.rows) == 16 and job.settings["decision_model"] == "typesafe:other"
    [run] = (await client.get(URL)).json()["runs"]
    assert run["dataset"] == "My cases"
    assert run["settings"] == {"model": "typesafe:other", "version": None, "budget": "light"}

    url = f"{URL}/datasets/{dataset['id']}"
    assert (await client.delete(url)).status_code == 204
    assert (await client.delete(url)).status_code == 404


async def test_a_run_needs_a_provider_that_exists(optimize):
    gone = await optimize.start(model=f"provider/{UUID(int=0)}/{MODEL}")
    assert gone.status_code == 422 and "no longer exists" in gone.json()["detail"]
    assert (await optimize.client.get(URL)).json()["runs"] == []


async def test_chats_use_the_chosen_versions(offline, monkeypatch):
    versions = {"agent": {"tuned": "agent"}, "skills": {"tuned": "skills"}, "memory": {"tuned": 1}}
    seen = {}

    async def active(_session, *programs):
        return {program: versions[program] for program in programs}

    async def select(_settings, registry, _task, pins, *, state=None, **_options):
        seen["skills"] = state
        return unavailable_skill_selection(registry, pins, MODEL)

    async def run(workspace):
        seen["agent"] = workspace.optimized_state
        await workspace.emit(workspace.run_id, tools.RunResultEvent("Done"))
        return dspy.Prediction(answer="Done", history=dspy.History(messages=[]))

    async def consolidate(*_args, state=None, **_options):
        seen["memory"] = state

    monkeypatch.setattr(db, "active_versions", active)
    monkeypatch.setattr(routing, "select_skills_async", select)
    monkeypatch.setattr(agent, "run_workspace_task", run)
    monkeypatch.setattr(memories.memory, "consolidate_memory", consolidate)
    payload = {**PAYLOAD, "pinned_skills": []}
    response = await offline.client.post(f"{offline.base}/chat", json=payload)
    assert response.status_code == 200 and "Done" in response.text
    async with asyncio.timeout(5):
        while "memory" not in seen:
            await asyncio.sleep(0.01)
    assert seen == versions


@pytest.fixture
def skill_version(settings, monkeypatch):
    """A Skill selector version that was tuned for the bundled skills."""
    registry = SkillRegistry.load(skills.bundled_skills_dir())

    async def installed(_runtime):
        return registry

    monkeypatch.setattr(http_optimize, "skill_registry", installed)
    router = build_skill_selector(registry.available_skills(settings))
    return router.calibration(MODEL).model_dump()


def _with_other_criteria(version, *names):
    """The version as it is after an edit to these skills, or to all of them."""
    stale = {
        name: threshold | {"criteria_sha256": "0" * 64}
        for name, threshold in version["thresholds"].items()
        if name in names or not names
    }
    return version | {"thresholds": version["thresholds"] | stale}


async def test_ignored_handles_provider_errors_and_floating_models(
    settings, monkeypatch, skill_version
):
    runtime = SimpleNamespace(settings=settings, decision_lm=dspy.LM(MODEL))
    valid_memory = {
        "version": 2,
        "decision_model": MODEL,
        "criteria_sha256": memory_criteria_sha256(),
        "fields": {},
    }
    valid_skills = skill_version
    mismatched_skills = valid_skills | {"decision_model": "typesafe:jev-1.13.0"}
    states: dict[db.ProgramName, db.JsonObject | None] = {
        "memory": valid_memory,
        "skills": mismatched_skills,
    }

    from contextlib import asynccontextmanager

    async def resolve_model(model: str):
        @asynccontextmanager
        async def fake(_runtime, _account, _effective):
            yield dspy.LM(model)

        monkeypatch.setattr(http_optimize, "open_decision_lm", fake)

    assert await http_optimize._ignored(runtime, settings, {}) == {}  # type: ignore[arg-type]

    await resolve_model(MODEL)
    assert (
        await http_optimize._ignored(
            runtime,
            settings,
            {"memory": valid_memory, "skills": valid_skills},  # type: ignore[arg-type]
        )
        == {}
    )
    assert await http_optimize._ignored(runtime, settings, states) == {"skills": "model_mismatch"}  # type: ignore[arg-type]

    # Legacy v1 memory, stale criteria digest, and invalid/legacy skills are ignored even when
    # decision_model matches the current model.
    legacy_memory = {"decision_model": MODEL, "gate": {"signature": {"instructions": "old"}}}
    stale_memory = valid_memory | {"criteria_sha256": "0" * 64}
    legacy_skills = {"fields": {"needs_skill": {"threshold": 0.9}}}
    v1_skills = valid_skills | {"version": 1}
    stale_skills = _with_other_criteria(valid_skills)
    for bad_states in (
        {"memory": legacy_memory, "skills": valid_skills},
        {"memory": stale_memory, "skills": valid_skills},
    ):
        assert await http_optimize._ignored(runtime, settings, bad_states) == {
            "memory": "invalid_calibration"
        }  # type: ignore[arg-type]
    for bad_skills in (legacy_skills, v1_skills, stale_skills, None):
        assert await http_optimize._ignored(
            runtime,
            settings,
            {"memory": valid_memory, "skills": bad_skills},  # type: ignore[arg-type]
        ) == {"skills": "invalid_calibration"}
    # One edited skill goes back to its default. Chats still use the rest of the version.
    one_edited = _with_other_criteria(valid_skills, "web-research", "data-analysis")
    assert await http_optimize._ignored(runtime, settings, {"skills": one_edited}) == {}  # type: ignore[arg-type]

    # Floating decision models ignore every tuned gate, even when names match.
    for floating in ("typesafe:jev-latest", "typesafe/jev-preview"):
        await resolve_model(floating)
        floating_states: dict[db.ProgramName, db.JsonObject | None] = {
            "memory": valid_memory | {"decision_model": floating},
            "skills": valid_skills | {"decision_model": floating},
        }
        assert await http_optimize._ignored(runtime, settings, floating_states) == {  # type: ignore[arg-type]
            "memory": "model_unavailable",
            "skills": "model_unavailable",
        }

    # Deleted providers, blocked endpoints, decrypt failures, and HTTP errors never 500.
    for error in (
        ValueError("Selected provider or model is unavailable"),
        llm.EndpointValidationError("Blocked endpoint"),
        llm.CredentialEncryptionError("Cannot decrypt key"),
        HTTPException(409, "Provider missing"),
    ):

        @asynccontextmanager
        async def fail(_runtime, _account, _effective, err=error):
            raise err
            yield  # pragma: no cover

        monkeypatch.setattr(http_optimize, "open_decision_lm", fail)
        assert await http_optimize._ignored(runtime, settings, states) == {  # type: ignore[arg-type]
            "memory": "model_unavailable",
            "skills": "model_unavailable",
        }


async def test_overview_uses_active_versions_to_flag_stale_and_legacy_calibrations(
    settings, monkeypatch, skill_version
):
    from contextlib import asynccontextmanager

    effective = settings.model_copy(update={"decision_model": MODEL})
    seen_programs: list[tuple[db.ProgramName, ...]] = []
    active: dict[str, dict] = {
        "memory": {"decision_model": MODEL, "gate": {}},
        "skills": skill_version,
    }

    async def fake_fail_silent(_db):
        return None

    async def fake_active_versions(_db, *programs):
        seen_programs.append(programs)
        return active

    class FakeDb:
        connected = False

        async def __aenter__(self):
            self.connected = True
            return self

        async def __aexit__(self, *_exc):
            self.connected = False

        async def commit(self):
            return None

        async def scalars(self, _stmt):
            return []

    session = FakeDb()
    runtime = SimpleNamespace(
        settings=effective, decision_lm=dspy.LM(MODEL), sessionmaker=lambda: session
    )

    async def fake_effective(_runtime, _account):
        return effective

    @asynccontextmanager
    async def fake_decision_lm(_runtime, _account, _effective):
        # This and the Skills need sessions of their own. Holding one meanwhile can empty the pool.
        assert not session.connected
        yield dspy.LM(MODEL)

    monkeypatch.setattr(http_optimize, "effective_settings", fake_effective)
    monkeypatch.setattr(http_optimize, "open_decision_lm", fake_decision_lm)
    monkeypatch.setattr(db, "fail_silent_optimizations", fake_fail_silent)
    monkeypatch.setattr(db, "active_versions", fake_active_versions)

    result = await http_optimize.overview(runtime)  # type: ignore[arg-type]
    assert seen_programs == [("skills", "memory")]
    assert result.ignored == ["memory"]

    active["skills"] = _with_other_criteria(skill_version)
    result = await http_optimize.overview(runtime)  # type: ignore[arg-type]
    assert result.ignored == ["memory", "skills"]
    assert result.ignored_reasons == {
        "memory": "invalid_calibration",
        "skills": "invalid_calibration",
    }
