"""The Optimization page's routes, and the version chats use."""

import asyncio
import json
from types import SimpleNamespace
from uuid import UUID, uuid4

import dspy
import pytest
from sqlalchemy import delete
from support.api import PAYLOAD

from fleet_rlm import agent, db, optimize_runs, tools
from fleet_rlm.http.turn import memories, routing
from fleet_rlm.skills import unavailable_skill_selection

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

    page.result = {
        "scores": {"cases": 1, "before": 0.0, "after": 100.0},
        "cases": [{"id": "case-1", "task": "Remember", "before": 0.0, "after": 100.0}],
        "changes": [{"name": "worth_saving", "before": 0.5, "after": 0.4}],
        "state": {"decision_model": MODEL, "gate": {}},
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
    assert [job.state for job in page.jobs] == [None, {"decision_model": MODEL, "gate": {}}]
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

    def select(_settings, registry, _task, pins, *, state=None, **_options):
        seen["skills"] = state
        return unavailable_skill_selection(registry, pins, MODEL)

    async def run(workspace):
        seen["agent"] = workspace.optimized_state
        await workspace.emit(workspace.run_id, tools.RunResultEvent("Done"))
        return dspy.Prediction(answer="Done", history=dspy.History(messages=[]))

    async def consolidate(*_args, state=None, **_options):
        seen["memory"] = state

    monkeypatch.setattr(db, "active_versions", active)
    monkeypatch.setattr(routing, "select_skills", select)
    monkeypatch.setattr(agent, "run_workspace_task", run)
    monkeypatch.setattr(memories.memory, "consolidate_memory", consolidate)
    payload = {**PAYLOAD, "pinned_skills": []}
    response = await offline.client.post(f"{offline.base}/chat", json=payload)
    assert response.status_code == 200 and "Done" in response.text
    async with asyncio.timeout(5):
        while "memory" not in seen:
            await asyncio.sleep(0.01)
    assert seen == versions
