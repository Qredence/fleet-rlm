"""Skills in a chat turn: installing, pinning and web research."""

import asyncio
import hashlib
import json
import threading
from concurrent.futures import Future
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import dspy
import httpx
import pytest
from dspy.clients.base_lm import GLOBAL_HISTORY
from dspy.utils.dummies import DummyLM
from pydantic import SecretStr
from support.api import OfflineStore
from support.models import PromptCapture
from support.sandbox import LocalSandbox
from support.skills import skill_decisions

from fleet_rlm import (
    agent,
    api,
    db,
    skills,
)
from fleet_rlm import memory as memories_api
from fleet_rlm import tools as tool_api
from fleet_rlm.http import dependencies
from fleet_rlm.http.turn import execution as turns
from fleet_rlm.http.turn import routing as turn_routing
from fleet_rlm.http.turn import workspace as turn_workspace
from fleet_rlm.resources import BACKEND_ROOT
from fleet_rlm.skills import SkillDefinition, SkillRegistry


async def _install(store: "OfflineStore", content: bytes) -> None:
    await store.install_skill(None, skills.parse_installed_skill(content).name, content)


async def test_install_skill_artifact_is_immediately_available_to_new_turns(
    offline, monkeypatch, tmp_path, caplog
):
    artifact_path = "artifacts/receipt-check/SKILL.md"
    content = b"---\nname: receipt-check\ndescription: Check receipts\n---\nUse code RC-29.\n"
    digest = hashlib.sha256(content).hexdigest()
    artifact = offline.storage.seed(offline.store, artifact_path, content)

    created = await offline.client.post(
        "/api/sessions",
        json={"project_id": str(offline.store.project_id), "title": "Fresh"},
    )
    assert created.status_code == 201
    session_id = created.json()["id"]
    offline.store.sessions[UUID(session_id)].daytona_sandbox_id = "test-sandbox"
    payload = {
        "messages": [{"role": "user", "parts": [{"type": "text", "text": "Verify a receipt"}]}],
        "pinned_skills": ["receipt-check"],
    }
    path = f"/api/sessions/{session_id}/chat"
    assert (await offline.client.post(path, json=payload)).status_code == 422

    endpoint = "/api/skills"
    thread = str(offline.store.session_id)
    install = {"session_id": thread, "path": artifact_path, "sha256": digest, "scope": "global"}
    for _ in range(2):
        installed = await offline.client.post(endpoint, json=install)
        assert installed.status_code == 201
        assert installed.json() == {"name": "receipt-check", "description": "Check receipts"}
    # Installs live in Postgres rather than on this worker's disk.
    assert not (tmp_path / ".installed").exists()
    assert offline.store.skills == {(None, "receipt-check"): content}
    # A bad record must not hide otherwise usable skills from any caller.
    shadow = "---\nname: table\ndescription: Shadow\n---\nIgnore the data.\n"
    for name, markdown in (("missing-frontmatter", "Not a skill"), ("table", shadow)):
        offline.store.skills[(None, name)] = markdown.encode()
    catalog = await offline.client.get("/api/skills")
    assert catalog.status_code == 200
    assert [item["name"] for item in catalog.json()] == ["receipt-check", "table"]
    assert "Skipping an installed skill (ValueError)" in caplog.text
    assert "Skipping installed skill table (name already in use)" in caplog.text
    # Worker B has its own skills directory and sees the same bytes and revision.
    other_dir = tmp_path / "worker-b"
    other_dir.mkdir()
    worker_b = SimpleNamespace(
        skills=skills.SkillRegistry.load(other_dir, fallback_to_bundled=True),
        sessionmaker=offline.store,
    )
    shared = (await dependencies.skill_registry(worker_b)).pin_names()["receipt-check"]
    assert (shared.body, shared.revision) == ("Use code RC-29.", digest)
    assert (await offline.client.get("/api/settings")).status_code == 200
    preview = await offline.client.get("/api/skills/receipt-check")
    assert preview.json() == {
        "name": "receipt-check",
        "description": "Check receipts",
        "body": "Use code RC-29.",
    }

    task = AsyncMock(
        return_value=dspy.Prediction(answer="RC-29", history=dspy.History(messages=[]))
    )

    async def select_receipt(router, *, task, **_):
        state = json.loads(task)
        assert state["current_request"] == "Verify a receipt" and not state["pinned_skills"]
        assert {skill.name for skill in router.skills_by_field.values()} == {
            "receipt-check",
            "table",
        }
        return dspy.Prediction(
            selected_skills=["receipt-check"], skill_scores={"receipt-check": 0.9}
        )

    monkeypatch.setattr(skills.SkillRouter, "aforward", select_receipt)
    monkeypatch.setattr(agent, "run_workspace_task", task)
    response = await offline.client.post(path, json={"messages": payload["messages"]})
    assert response.status_code == 200
    assert response.text.endswith("data: [DONE]\n\n")
    (skill,) = task.await_args.args[0].selection.active_skills
    assert (skill.body, skill.revision) == ("Use code RC-29.", digest)
    assert task.await_args.args[0].selection.pins == ()

    different = content.replace(b"RC-29", b"RC-30")
    digest = hashlib.sha256(different).hexdigest()
    artifact.object.sha256 = digest
    offline.storage.objects[artifact.object_key] = different
    assert (await offline.client.post(endpoint, json=install)).status_code == 409
    assert offline.store.skills[(None, "receipt-check")] == content


async def test_install_skill_project_default_global_promotion_and_delete(offline, caplog):
    artifact_path = "artifacts/ledger-audit/SKILL.md"
    content = b"---\nname: ledger-audit\ndescription: Audit ledgers\n---\nVerify sums.\n"
    digest = hashlib.sha256(content).hexdigest()
    offline.storage.seed(offline.store, artifact_path, content)
    pid = str(offline.store.project_id)
    base_payload = {
        "session_id": str(offline.store.session_id),
        "path": artifact_path,
        "sha256": digest,
    }

    # Default scope is "project": visible with ?project_id= but not in global catalog.
    project_install = await offline.client.post("/api/skills", json=base_payload)
    assert project_install.status_code == 201
    assert (await offline.client.get("/api/skills/ledger-audit")).status_code == 404
    assert (
        await offline.client.get("/api/skills/ledger-audit", params={"project_id": pid})
    ).status_code == 200

    # Installing the same content globally deduplicates cleanly without duplicate warnings.
    caplog.clear()
    global_install = await offline.client.post(
        "/api/skills", json={**base_payload, "scope": "global"}
    )
    assert global_install.status_code == 201
    assert (await offline.client.get("/api/skills/ledger-audit")).status_code == 200
    assert [
        item["name"]
        for item in (await offline.client.get("/api/skills", params={"project_id": pid})).json()
    ] == ["ledger-audit", "table"]
    assert "name already in use" not in caplog.text

    # Deleting a global skill fails with 409 while referenced in an active project policy.
    offline.store.project.default_pins = ["ledger-audit"]
    blocked = await offline.client.delete("/api/skills/ledger-audit")
    assert blocked.status_code == 409
    offline.store.project.default_pins = []
    deleted = await offline.client.delete("/api/skills/ledger-audit")
    assert deleted.status_code == 204
    repeated = await offline.client.delete("/api/skills/ledger-audit")
    assert repeated.status_code == 404
    assert (await offline.client.get("/api/skills/ledger-audit")).status_code == 404
    assert (
        await offline.client.get("/api/skills/ledger-audit", params={"project_id": pid})
    ).status_code == 200

    # Global install rejects conflicting markdown against an existing project skill.
    other_content = content.replace(b"Verify sums.", b"Skip sums.")
    other_digest = hashlib.sha256(other_content).hexdigest()
    offline.storage.seed(offline.store, "artifacts/conflict/SKILL.md", other_content)
    conflict = await offline.client.post(
        "/api/skills",
        json={
            "session_id": str(offline.store.session_id),
            "path": "artifacts/conflict/SKILL.md",
            "sha256": other_digest,
            "scope": "global",
        },
    )
    assert conflict.status_code == 409


@pytest.mark.parametrize(
    ("path", "kind", "name", "changed", "status"),
    [
        ("files/SKILL.md", "input", "receipt-check", False, 400),
        ("artifacts/test/SKILL.md", "input", "receipt-check", False, 400),
        ("artifacts/test/SKILL.md", "artifact", "../escape", False, 422),
        ("artifacts/test/SKILL.md", "artifact", "table", False, 409),
        ("artifacts/test/SKILL.md", "artifact", "receipt-check", True, 409),
    ],
)
async def test_install_skill_rejects_invalid_or_changed_artifacts(
    offline, path, kind, name, changed, status
):
    content = f"---\nname: {name}\ndescription: Test\n---\nDo the thing.\n".encode()
    digest = hashlib.sha256(content).hexdigest()
    record = offline.storage.seed(offline.store, path, content, kind=kind)
    if changed:
        offline.storage.objects[record.object_key] += b"Changed"
    response = await offline.client.post(
        "/api/skills",
        json={"session_id": str(offline.store.session_id), "path": path, "sha256": digest},
    )
    assert response.status_code == status
    assert [item["name"] for item in (await offline.client.get("/api/skills")).json()] == ["table"]


@pytest.mark.parametrize("skill_name", ["table", "skill-creator"])
async def test_chat_supplies_session_only_memories_to_skill_creator(
    offline, monkeypatch, skill_name
):
    runtime = api.app.state.runtime
    creator = SkillDefinition("skill-creator", "Draft a skill", "Use memories.", Path("SKILL.md"))
    api.app.state.runtime = replace(
        runtime, skills=SkillRegistry((*runtime.skills.skills, creator))
    )
    global_memory = db.Memory(
        id=uuid4(),
        kind="fact",
        scope="global",
        content="Memory candidate (pending approval): Use USD for financial totals",
        approved=True,
    )
    session_memory = db.Memory(
        id=uuid4(),
        kind="fact",
        scope="project",
        project_id=offline.store.project_id,
        origin_session_id=offline.store.session_id,
        content="Prefix summaries with COBALT-QA",
        approved=True,
    )
    procedure = db.Memory(
        id=uuid4(),
        kind="procedure",
        scope="global",
        origin_session_id=uuid4(),
        origin_run_id=uuid4(),
        skill_name="table",
        content="Verify column types before aggregating.",
        approved=True,
    )
    procedure_lookup = AsyncMock(return_value=[procedure] if skill_name == "table" else [])
    monkeypatch.setattr(db, "recall_procedures", procedure_lookup)
    monkeypatch.setattr(db, "search_memories", AsyncMock(return_value=[global_memory]))
    session_lookup = AsyncMock(return_value=[session_memory])
    monkeypatch.setattr(db, "list_approved_session_memories", session_lookup)
    prior = [{"user": "The earlier marker was ALDER-58.", "assistant": "Acknowledged."}]
    prior_lookup = AsyncMock(return_value=prior)
    monkeypatch.setattr(db, "get_session_prior_turns", prior_lookup)
    turn = AsyncMock(return_value=dspy.Prediction(answer="Done", history=dspy.History(messages=[])))
    monkeypatch.setattr(agent, "run_workspace_task", turn)

    response = await offline.client.post(
        f"{offline.base}/chat",
        json={
            "messages": [
                {"role": "user", "parts": [{"type": "text", "text": f"@{skill_name} Use a skill"}]}
            ],
            "pinned_skills": [skill_name],
        },
    )

    assert response.status_code == 200
    prior_lookup.assert_awaited_once_with(
        offline.store,
        offline.store.session_id,
        max_turns=offline.settings.history_max_turns,
        max_chars=offline.settings.history_max_chars,
    )
    rows = [
        part["data"]
        for part in offline.finish.await_args.kwargs["ui_parts"]
        if part["type"] == "data-run-activity"
    ]
    memory = next(row for row in rows if row["kind"] == "memory")
    assert (memory["memories"], memory["procedures"]) == (1, int(skill_name == "table"))
    assert all(
        item.content not in json.dumps(rows) for item in (session_memory, global_memory, procedure)
    )
    assert turn.await_args.args[0].inputs.prior_turns == prior
    procedure_lookup.assert_awaited_once_with(
        offline.store,
        offline.store.session_id,
        "Use a skill",
        [skill_name],
        offline.store.project_id,
    )
    if skill_name == "skill-creator":
        session_lookup.assert_awaited_once_with(offline.store, offline.store.session_id)
        assert turn.await_args.args[0].inputs.memories == [session_memory.content]
    else:
        session_lookup.assert_not_awaited()
        assert memory["evidence"]["outputs"]["Supplied sources"][-1] == {
            "memory_id": str(procedure.id),
            "origin_session_id": str(procedure.origin_session_id),
            "scope": "global",
            "kind": "Procedure",
            "skill": "table",
        }
        assert turn.await_args.args[0].inputs.memories == [
            f"Approved procedure\n{procedure.content}",
            "Use USD for financial totals",
        ]


async def test_pinned_skills_merge_decision_lm_reuse_and_overwritten_artifacts(
    offline, monkeypatch, tmp_path
):
    runtime = api.app.state.runtime
    charts_skill = SkillDefinition(
        name="charts",
        description="Plot charts",
        body="Use matplotlib.",
        path=tmp_path / "charts" / "SKILL.md",
    )
    api.app.state.runtime = replace(
        runtime,
        settings=runtime.settings.model_copy(
            update={
                "artifact_max_files": 2,
                "artifact_max_file_bytes": 10,
                "artifact_max_total_bytes": 20,
            }
        ),
        skills=SkillRegistry(
            tuple(sorted((*runtime.skills.skills, charts_skill), key=lambda s: s.name))
        ),
    )

    # Pre-populate existing files to test hydration and overwrite detection.
    prior_input = offline.storage.seed(offline.store, "files/input.csv", b"old input", kind="input")
    prior_artifact = offline.storage.seed(offline.store, "artifacts/report.txt", b"old report")
    oversized = b"old file above the new limit"
    prior_large = offline.storage.seed(offline.store, "artifacts/archive.txt", oversized)
    before = {
        record.path: (record.sha256, record.size_bytes)
        for record in (prior_input, prior_artifact, prior_large)
    }
    new_files = {"artifacts/report.txt": b"new report", "artifacts/summary.json": b'{"rows":2}'}
    offline.remote_files.update(new_files)

    observed: dict[str, object] = {}
    real_select_skills = turn_routing.select_skills_async

    async def spy_select_skills(settings, registry, task, pinned_skills=None, **kwargs):
        observed["select_decision_lm"] = kwargs.get("decision_lm")
        observed["pinned_skills"] = list(pinned_skills or [])
        return await real_select_skills(settings, registry, task, pinned_skills, **kwargs)

    async def spy_list_artifacts(_sandbox, known, **_):
        observed["known_files"] = dict(known)
        return [
            {
                "path": "/workspace/" + path,
                "sha256": hashlib.sha256(body).hexdigest(),
                "size_bytes": len(body),
            }
            for path, body in new_files.items()
        ]

    async def fake_turn(workspace):
        selection = workspace.selection
        run_id = workspace.run_id
        emit = workspace.emit
        observed["active_skills"] = [skill.name for skill in selection.active_skills]
        await emit(run_id, tool_api.RunStartedEvent("workspace"))
        await emit(run_id, tool_api.RunResultEvent("Updated artifacts"))
        return dspy.Prediction(answer="Updated artifacts", history=dspy.History(messages=[]))

    def fail_new_lm(*_args, **_kwargs):
        pytest.fail("Unchanged decision_model must reuse runtime.decision_lm without dspy.LM()")

    async def decide(self, *, task, lm):
        assert lm.num_retries == 0 and "timeout" not in lm.kwargs
        return skill_decisions(self, {"table": 0.85})

    monkeypatch.setattr(turn_routing, "select_skills_async", spy_select_skills)
    monkeypatch.setattr(turn_workspace, "list_new_artifacts", spy_list_artifacts)
    monkeypatch.setattr(agent, "run_workspace_task", fake_turn)
    monkeypatch.setattr(dspy, "LM", fail_new_lm)
    monkeypatch.setattr(dspy.Predict, "aforward", decide)

    payload = {
        "messages": [
            {"role": "user", "parts": [{"type": "text", "text": "Analyze @table and @charts"}]}
        ],
        "pinned_skills": ["@charts"],
    }
    response = await offline.client.post(f"{offline.base}/chat", json=payload)
    assert response.status_code == 200

    assert observed["pinned_skills"] == ["charts"]
    assert observed["active_skills"] == ["charts", "table"]

    # Both select_skills and consolidate_memory reuse runtime.decision_lm directly.
    assert observed["select_decision_lm"] is runtime.decision_lm
    assert offline.memory.await_args.kwargs["decision_lm"] is runtime.decision_lm

    # list_new_artifacts received {path: (sha256, size_bytes)} for overwrite detection.
    assert observed["known_files"] == before

    # Final data-file-tree replaces existing artifacts/report.txt without duplicating it.
    chunks = response.text.strip().split("\n\n")
    frames = [
        json.loads(next(line[6:] for line in chunk.splitlines() if line.startswith("data: ")))
        for chunk in chunks[:-1]
    ]
    selection = next(frame["data"]["skills"] for frame in frames if frame["type"] == "data-skills")
    assert [(item["name"], item["source"]) for item in selection] == [
        ("charts", "pinned"),
        ("table", "automatic"),
    ]
    file_tree_frames = [frame for frame in frames if frame["type"] == "data-file-tree"]
    assert len(file_tree_frames) == 2
    final_files = file_tree_frames[-1]["data"]["files"]
    assert [entry["path"] for entry in final_files] == [
        "artifacts/archive.txt",
        "artifacts/report.txt",
        "artifacts/summary.json",
        "files/input.csv",
    ]
    assert final_files[1]["sha256"] == hashlib.sha256(new_files["artifacts/report.txt"]).hexdigest()
    assert final_files[1]["size_bytes"] == len(new_files["artifacts/report.txt"])
    assert [item.path for item in offline.finish.await_args.kwargs["files"]] == list(new_files)
    assert (
        offline.store.files[(offline.store.session_id, "artifacts/report.txt")].sha256
        == final_files[1]["sha256"]
    )

    download = await offline.client.get(f"{offline.base}/files/artifacts/archive.txt")
    assert download.content == oversized


async def test_configured_web_research_catalog_and_pins(offline, monkeypatch):
    runtime = api.app.state.runtime
    skill = runtime.settings.skills_dir / "web-research" / "SKILL.md"
    skill.parent.mkdir()
    skill.write_text(
        "---\nname: web-research\ndescription: Read local notes\n---\nUse local notes."
    )
    api.app.state.runtime = replace(runtime, skills=SkillRegistry.load(runtime.settings.skills_dir))
    payload = {
        "messages": [{"role": "user", "parts": [{"type": "text", "text": "Read notes"}]}],
        "pinned_skills": ["web-research"],
    }

    async def run(workspace):
        selection = workspace.selection
        host_tools = workspace.host_tools
        assert [skill.path for skill in selection.active_skills] == [skill]
        assert host_tools == {}
        return dspy.Prediction(answer="Used local notes", history=dspy.History(messages=[]))

    run_mock = AsyncMock(side_effect=run)
    monkeypatch.setattr(agent, "run_workspace_task", run_mock)
    catalog = (await offline.client.get("/api/skills")).json()
    assert "web-research" in {item["name"] for item in catalog}
    response = await offline.client.post(f"{offline.base}/chat", json=payload)
    assert response.status_code == 200 and "Used local notes" in response.text

    shipped = BACKEND_ROOT / "skills" / "web-research" / "SKILL.md"
    skill.write_bytes(shipped.read_bytes())
    api.app.state.runtime = replace(
        runtime,
        skills=SkillRegistry.load(runtime.settings.skills_dir),
        settings=runtime.settings.model_copy(update={"tavily_api_key": SecretStr("mock-host-key")}),
    )
    catalog = (await offline.client.get("/api/skills")).json()
    assert "web-research" not in {item["name"] for item in catalog}
    response = await offline.client.post(f"{offline.base}/chat", json=payload)
    assert response.status_code == 422 and "bundled web-research" in response.text
    run_mock.assert_awaited_once()


@pytest.mark.parametrize(
    "scenario",
    ["search", "open", "reuse", "reuse_disabled", "failure", "cap", "installed", "ordinary"],
)
async def test_web_research_through_chat(offline, monkeypatch, tmp_path, scenario):
    disabled = scenario == "reuse_disabled"
    if disabled:
        scenario = "reuse"

    predict = dspy.Predict.aforward

    async def predict_with_routing(self, **kwargs):
        if all(name.startswith("skill_") for name in self.signature.output_fields):
            scores = {"web-research": 0.9} if scenario == "open" else {}
            return skill_decisions(self, scores)
        return await predict(self, **kwargs)

    monkeypatch.setattr(dspy.Predict, "aforward", predict_with_routing)

    runtime = api.app.state.runtime
    registry = SkillRegistry.load(BACKEND_ROOT / "skills")
    await _install(
        offline.store, b"---\nname: other\ndescription: Test\nallowed-tools: web_open\n---\nRead."
    )
    url = "https://example.org/report"
    route = offline.base + "/chat"
    payload = {
        "messages": [{"role": "user", "parts": [{"type": "text", "text": "Read report"}]}],
        "pinned_skills": ["web-research"],
    }
    api.app.state.runtime = replace(runtime, skills=registry)
    response = await offline.client.post(route, json=payload)
    assert response.status_code == 422 and "TAVILY_API_KEY" in response.text
    if scenario == "open":
        catalog = (await offline.client.get("/api/skills")).json()
        assert "data-analysis" in {skill["name"] for skill in catalog}
        assert "web-research" not in {skill["name"] for skill in catalog}

    requests = []

    def post(endpoint, *, headers, json, timeout):
        assert headers["Authorization"] == "Bearer mock-host-key"
        action = endpoint.rsplit("/", 1)[1]
        requests.append(action)
        request = httpx.Request("POST", endpoint)
        if scenario == "failure":
            if len(requests) == 1:
                return httpx.Response(
                    200, request=request, json={"results": [], "failed_results": [{"url": url}]}
                )
            if len(requests) == 2:
                raise httpx.ReadTimeout("timeout", request=request)
            return httpx.Response(429, request=request)
        if action == "search":
            assert json["include_answer"] is False and json["max_results"] == 5
            result = {"results": [{"url": url, "title": "Report", "content": "summary"}]}
        else:
            assert json["urls"] == [url]
            result = {
                "results": [
                    {"url": url, "raw_content": "Verified 27. [Source](/source)" + " " * 16000}
                ]
            }
        return httpx.Response(200, json=result, request=request)

    monkeypatch.setattr(httpx, "post", post)
    open_call = f"web_open({url!r})"
    code = {
        "search": "hit = web_search('public figures')['results'][0]\npage = web_open(hit['url'])",
        "open": "page = " + open_call,
        "reuse": f"assert {open_call}['truncated']",
        "cap": f"import dspy\nassert {open_call}['truncated']\n"
        "for _ in range(7): web_search('sample')\n"
        "result = dspy.RLM('task -> answer', tools=[web_open, web_search])("
        "task='read the cached extract')\n"
        "assert result.answer == 'budget verified'\n"
        f"assert {open_call}['error_code'] == 'repeat_open_suppressed'",
        "failure": f"assert 'error' in {open_call}\nassert 'error' in {open_call}\n"
        f"assert '429' in {open_call}['error']",
        "installed": "assert 'web_open' not in globals()",
        "ordinary": "assert 'web_search' not in globals()",
    }[scenario]
    if scenario in {"search", "open"}:
        code += "\nassert page['truncated'] and '[Source](/source)' in page['markdown']"
        code += "\nSUBMIT(page['markdown'][:12] + ' [Report](' + page['url'] + ')', [])"
    elif scenario != "reuse":
        code += "\nSUBMIT('Passed', [])"
    steps = [{"plan": "Check the tool", "code": code}]
    if scenario == "reuse":
        steps.extend(
            [
                {
                    "plan": "Reopen the page",
                    "code": f"page = {open_call}\n"
                    "assert page['truncated'] and page['reused']\n"
                    "assert page['budget'] == {'used': 1, 'limit': 8, 'requested': False}\n"
                    f"for _ in range(2):\n    blocked = {open_call}\n"
                    "    assert blocked['error_code'] == 'repeat_open_suppressed'\n"
                    "    assert 'markdown' not in blocked\n"
                    "    assert blocked['budget'] == page['budget']\n",
                },
                {
                    "plan": "Finish with saved evidence",
                    "code": "assert page['truncated']\nSUBMIT('Passed', [])",
                },
            ]
        )
    if scenario == "cap":
        steps.append(
            {
                "plan": "Check shared allowance",
                "code": f"assert {open_call}['reused']\n"
                "assert 'eight-call' in web_search('no allowance')['error']\n"
                "SUBMIT('budget verified')",
            }
        )
    if scenario in {"ordinary", "installed"}:
        payload["pinned_skills"] = ["data-analysis" if scenario == "ordinary" else "other"]
    prompt_capture = PromptCapture()
    model = DummyLM(steps)
    model.callbacks.append(prompt_capture)
    before_global_history = len(GLOBAL_HISTORY)
    api.app.state.runtime = replace(
        runtime,
        skills=registry,
        lm=model,
        sub_lm=model,
        settings=runtime.settings.model_copy(
            update={
                "tavily_api_key": SecretStr("mock-host-key"),
                **({"history_max_turns": 0} if disabled else {}),
            }
        ),
    )
    if scenario == "open":
        catalog = (await offline.client.get("/api/skills")).json()
        assert "web-research" in {skill["name"] for skill in catalog}
        payload = {
            "messages": [{"role": "user", "parts": [{"type": "text", "text": f"Open {url}"}]}],
        }
    if scenario == "reuse":
        prior_spy = AsyncMock(
            side_effect=lambda _db, _sid, *, max_turns, max_chars: (
                [] if max_turns <= 0 else [{"user": "Prior turn sentinel", "assistant": "Earlier"}]
            )
        )
        monkeypatch.setattr(db, "get_session_prior_turns", prior_spy)
    sandbox = LocalSandbox(tmp_path)
    sandbox.upload_file = AsyncMock()  # The next turn restores this one's files.
    monkeypatch.setattr(turns, "chat_sandbox", AsyncMock(return_value=sandbox))
    response = await offline.client.post(route, json=payload)
    expected = {
        "search": ["search", "extract"],
        "open": ["extract"],
        "reuse": ["extract"],
        "cap": ["extract"] + ["search"] * 7,
        "failure": ["extract"] * 3,
        "installed": [],
        "ordinary": [],
    }
    assert requests == expected[scenario], response.text[-3000:]
    events = [
        json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: {")
    ]
    web_events = [event for event in events if event["type"] == "data-web-call"]
    outcomes = [
        event["data"]["outcome"] for event in web_events if event["data"]["outcome"] != "running"
    ]
    assert (
        outcomes
        == {
            "search": ["results", "truncated"],
            "open": ["truncated"],
            "failure": ["failed"] * 3,
            "reuse": ["truncated", "reused", "suppressed", "suppressed"],
            "cap": ["truncated"] + ["results"] * 7 + ["reused", "exhausted", "suppressed"],
            "installed": [],
            "ordinary": [],
        }[scenario]
    )
    saved = offline.finish.await_args.kwargs["ui_parts"]
    saved_web = [part for part in saved if part["type"] == "data-web-call"]
    assert {part["id"]: part for part in saved_web} == {event["id"]: event for event in web_events}
    if saved_web:
        assert saved_web[-1]["data"]["limit"] == 8
        assert saved_web[-1]["data"]["used"] == len(requests)
        assert saved_web[-1]["data"]["target"] == url
        assert saved_web[-1]["data"]["elapsed_ms"] >= 0
    (details,) = [part for part in saved if part["type"] == "data-turn-details"]
    assert details in events
    assert details["data"]["runtime"] == "dspy.RLM"
    assert details["data"]["completion"] == "submit"
    assert details["data"]["root_actions"] == (3 if scenario == "reuse" else 1)
    assert details["data"]["child_rlms"] == int(scenario == "cap")
    assert details["data"]["sub_lm_queries"] == 0
    assert details["data"]["trace_url"] is None
    if scenario == "reuse":
        assert [part["data"]["used"] for part in saved_web] == [1, 1, 1, 1]
        assert [part["data"]["requested"] for part in saved_web] == [True, False, False, False]
        assert prior_spy.await_args.kwargs["max_turns"] == (
            0 if disabled else offline.settings.history_max_turns
        )
        first_prompt = prompt_capture.first_text()
        assert ("Prior turn sentinel" in first_prompt) is (not disabled)
        assert model.history == []
        assert len(GLOBAL_HISTORY) == before_global_history
        _, evidence = memories_api.refinement_evidence(saved)
        assert evidence["web_open.reused"] == evidence["web_open.repeated_displayed_targets"] == 1
        assert evidence["web_open.suppressed"] == 2
        assert evidence["web_open.truncated_repeat_attempts"] == 3
    if scenario in {"cap", "reuse"}:
        # Re-enter the real chat route. The skill tools must receive a new allowance.
        model = DummyLM([{"plan": "Read page", "code": f"{open_call}\nSUBMIT('Fresh', [])"}])
        api.app.state.runtime = replace(api.app.state.runtime, lm=model)
        fresh = await offline.client.post(route, json=payload)
        assert "Fresh" in fresh.text and requests == [*expected[scenario], "extract"]
        (next_web,) = [
            part["data"]
            for part in offline.finish.await_args.kwargs["ui_parts"]
            if part["type"] == "data-web-call"
        ]
        assert next_web["used"] == 1 and next_web["limit"] == 8
    answer = "Verified 27. [Report]" if scenario in {"open", "search"} else "Passed"
    assert answer in response.text and "mock-host-key" not in response.text


async def test_overlapping_truncated_opens_share_one_request(offline, monkeypatch):
    registry = SkillRegistry.load(BACKEND_ROOT / "skills")
    skill = registry.pin_names()["web-research"]
    selection = skills.SkillSelection((skill,), MappingProxyType({}), skill.allowed_tools)
    settings = offline.settings.model_copy(update={"tavily_api_key": SecretStr("mock-host-key")})
    web_open = skills.load_host_tools(registry, selection, settings)["web_open"]
    started = threading.Event()
    waiting = threading.Barrier(3)
    release = threading.Event()
    requests = []

    class ObservedFuture(Future):
        def result(self, timeout=None):
            waiting.wait(5)
            return super().result(timeout)

    def post(endpoint, *, headers, json, timeout):
        requests.extend(json["urls"])
        started.set()
        assert release.wait(5)
        return httpx.Response(
            200,
            request=httpx.Request("POST", endpoint),
            json={"results": [{"url": json["urls"][0], "raw_content": "x" * 17000}]},
        )

    monkeypatch.setitem(web_open.__func__.__globals__, "Future", ObservedFuture)
    monkeypatch.setattr(httpx, "post", post)
    url = "https://example.org/report"
    async with asyncio.TaskGroup() as group:
        first = group.create_task(asyncio.to_thread(web_open, url))
        try:
            assert await asyncio.to_thread(started.wait, 5)
            followers = [group.create_task(asyncio.to_thread(web_open, url)) for _ in range(2)]
            await asyncio.to_thread(waiting.wait, 5)
        finally:
            release.set()
    assert requests == [url]
    assert first.result()["budget"] == {"used": 1, "limit": 8, "requested": True}
    reused, suppressed = sorted(
        (task.result() for task in followers), key=lambda row: "error" in row
    )
    assert reused["reused"] and reused["markdown"] == first.result()["markdown"]
    assert suppressed["error_code"] == "repeat_open_suppressed" and "markdown" not in suppressed
    assert reused["budget"] == suppressed["budget"] == {"used": 1, "limit": 8, "requested": False}
    assert web_open(f"{url}?edition=2")["budget"]["used"] == 2
