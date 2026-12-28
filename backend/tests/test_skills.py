"""Skill files, the registry, and which Skills a turn receives."""

import asyncio
import hashlib
import inspect
import json
import os
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4
from xml.etree import ElementTree

import dspy
import pytest
from dspy.utils.dummies import DummyLM
from pydantic import SecretStr, ValidationError
from support.models import PromptCapture
from support.sandbox import LocalSandbox
from support.skills import skill_decisions, write_skill

from fleet_rlm import llm, skills
from fleet_rlm.activity import RunActivity
from fleet_rlm.agent import Workspace, WorkspaceInputs, run_workspace_task
from fleet_rlm.config import Settings
from fleet_rlm.interpreter import (
    ephemeral_sandbox,
    make_daytona_client,
    make_interpreter_factory,
)
from fleet_rlm.memory import consolidate_memory
from fleet_rlm.resources import BACKEND_ROOT
from fleet_rlm.skills import (
    DEFAULT_SELECTION_THRESHOLD,
    SkillRegistry,
    build_skill_selector,
    format_selector_task,
    route,
    select_skills,
    select_skills_async,
    skill_calibration_applies,
    skill_read_tools,
)


async def test_skill_read_tools_only_expose_admitted_instructions(settings, tmp_path):
    write_skill(tmp_path, "allowed")
    write_skill(tmp_path, "denied")
    long_path = tmp_path / "long-skill" / "SKILL.md"
    long_path.parent.mkdir()
    long_body = ("Alpha secret instruction line.\n" * 300).strip()
    long_path.write_text(
        f"---\nname: long-skill\ndescription: Long instructions\n---\n{long_body}\n",
        encoding="utf-8",
    )
    registry = SkillRegistry.load(tmp_path).only(["allowed", "long-skill"])
    activity = RunActivity()
    listing, read = skill_read_tools(registry, settings, activity)
    assert [row["name"] for row in await listing.acall()] == ["allowed", "long-skill"]
    with pytest.raises(ValueError, match="permitted skill"):
        await read.acall(name="denied")
    result = await read.acall(name="allowed")
    expected_body = next(s.body for s in registry.skills if s.name == "allowed")
    assert result["body"] == expected_body
    assert result["revision"] and result["revision"] in str(activity.rows())
    assert result["body"] not in str(activity.rows())

    # Paging read_skill (>8000 chars) and validating offset bounds/types.
    page1 = await read.acall(name="long-skill")
    assert len(page1["body"]) == 8000 and page1["next_offset"] == 8000
    page2 = await read.acall(name="long-skill", offset=page1["next_offset"])
    assert page2["next_offset"] is None and page1["body"] + page2["body"] == long_body
    with pytest.raises(ValueError, match="permitted skill"):
        await read.acall(name="allowed", offset=-1)
    with pytest.raises(ValueError, match="permitted skill"):
        await read.acall(name="allowed", offset=len(expected_body) + 1)
    with pytest.raises(ValueError, match="not of type 'integer'"):
        await read.acall(name="allowed", offset=True)
    with pytest.raises(ValueError, match="Invalid offset"):
        await listing.acall(offset=-1)

    # list_skills pagination (>20 skills) and unavailable web-research exclusion.
    many_root = tmp_path / "many"
    many_root.mkdir()
    for index in range(25):
        write_skill(many_root, f"skill-{index:02}")
    many_listing, _ = skill_read_tools(SkillRegistry.load(many_root), settings, RunActivity())
    assert len(await many_listing.acall()) == 20
    assert len(await many_listing.acall(offset=20)) == 5
    bundled = SkillRegistry.load(skills.bundled_skills_dir())
    no_tavily = settings.model_copy(update={"tavily_api_key": None})
    bundled_listing, bundled_read = skill_read_tools(bundled, no_tavily, RunActivity())
    listed_names = [row["name"] for row in await bundled_listing.acall()]
    assert "web-research" not in listed_names
    with pytest.raises(ValueError, match="permitted skill"):
        await bundled_read.acall(name="web-research")

    # Repeated read_skill rows obey _DIAGNOSTIC_LIMIT while preserving routed skill_context.
    capped = RunActivity()
    milestone = capped.start("skill_context", skills=["allowed"])
    capped.finish(milestone)
    _, capped_read = skill_read_tools(registry, settings, capped)
    for _ in range(105):
        await capped_read.acall(name="allowed")
    rows = capped.close(timed_out=False)
    assert rows[0]["kind"] == "skill_context" and "tool" not in rows[0]
    assert sum(1 for row in rows if row.get("tool") == "read_skill") == 100
    assert rows[-1]["kind"] == "omitted" and rows[-1]["omitted"] == 5
    assert skill_read_tools(registry.only([]), settings, activity) == []


def test_tuned_thresholds_apply_only_with_the_model_and_criteria_they_were_tuned_with(
    tmp_path, monkeypatch
):
    exact = "typesafe:jev-1.14.0"
    write_skill(tmp_path, "charts")
    write_skill(tmp_path, "table")
    charts, table = SkillRegistry.load(tmp_path).skills
    router = build_skill_selector((charts, table))
    for predictor in router.batches:
        for config in predictor.fields.values():
            config["threshold"] = 0.7
    state = router.calibration(exact).model_dump()

    def applied(saved, model, candidates=(charts, table)):
        """What chats use. The Optimization page has to agree."""
        selector = build_skill_selector(candidates, saved, decision_model=model)
        thresholds = selector.threshold_parameters().items()
        tuned = {name for name, config in thresholds if config["threshold"] == 0.7}
        assert skill_calibration_applies(saved, model, candidates) is bool(tuned)
        return tuned

    assert applied(state, exact) == {"charts", "table"}
    for model in ("typesafe:jev-1.15.0", f"  {exact}  ", "jev-latest", "", None):
        assert applied(state, model) == set()
    for floating in ("typesafe:jev-latest", "typesafe/jev-preview"):
        assert applied(state | {"decision_model": floating}, floating) == set()
    for invalid_state in (
        None,
        {"fields": {"needs_skill": {"threshold": 0.99}}},
        state | {"version": 1},
        state | {"thresholds": {}},
    ):
        assert applied(invalid_state, exact) == set()

    # An edited skill goes back to the default alone. A version that tunes no skill is not in use.
    edited = replace(table, description="Join two tables")
    assert applied(state, exact, (charts, edited)) == {"charts"}
    assert applied(state, exact, (edited,)) == set()
    assert applied(state, exact, ()) == set()
    monkeypatch.setattr(route, "_ROUTING_GUIDANCE", "Judge every candidate.")
    assert applied(state, exact) == set()


def test_skill_registry_with_additive_pins_and_provider_fallback(settings, tmp_path, monkeypatch):
    path = write_skill(tmp_path, "data-analysis")
    write_skill(tmp_path, "charts")
    registry = SkillRegistry.load(tmp_path)

    def decide(self, **kwargs):
        assert len(self.signature.output_fields) == 1
        assert json.loads(kwargs["task"])["pinned_skills"] == ["data-analysis"]
        return skill_decisions(self, {"charts": 0.85})

    monkeypatch.setattr(dspy.Predict, "forward", decide)
    pins = skills.explicit_skill_pins(registry, "@data-analysis Count rows", ["@data-analysis"])
    result = select_skills(settings, registry, "Count rows", pins)
    assert [skill.name for skill in result.active_skills] == ["data-analysis", "charts"]
    assert result.pins == ("data-analysis",)
    skill = result.active_skills[0]
    assert skill.path == path
    assert skill.body == "Inspect the CSV header.\n\n---\nBody after the horizontal rule."
    assert skill.mcp_servers == ("catalog",)
    assert result.scores == {"data-analysis": 1.0, "charts": 0.85}
    assert result.allowed_tools == ("inspect_csv", "retrieve")
    assert skills.explicit_skill_pins(registry, "Don't use @charts.") == ()
    with pytest.raises(ValueError, match="Unknown pinned Skills"):
        select_skills(settings, registry, "Count rows", ["@missing"])

    with monkeypatch.context() as scoped:
        scoped.setattr(dspy.Predict, "forward", Mock(side_effect=RuntimeError("provider failed")))
        degraded = select_skills(settings, registry, "Count rows", pins)
    assert degraded.active_skills == (skill,)
    assert not degraded.automatic_available

    path.write_text("---\nname: data-analysis\n---\n", encoding="utf-8")
    assert registry.skills[-1].description == "Analyze CSV data"
    with pytest.raises(ValueError, match="description"):
        SkillRegistry.load(tmp_path)


def test_router_considers_the_whole_catalog_and_loads_matching_calibration(
    settings, tmp_path, monkeypatch
):
    settings = settings.model_copy(update={"decision_model": "typesafe:jev-1.14.0"})
    for index in range(65):
        write_skill(tmp_path, f"skill-{index:02}", "Render an image. " * 34)
    registry = SkillRegistry.load(tmp_path)
    router = build_skill_selector(registry.skills)
    for predictor in router.batches:
        for field in predictor.fields:
            if router.skills_by_field[field].name == "skill-64":
                predictor.fields[field]["threshold"] = 0.75
    state = router.calibration(settings.decision_model).model_dump()
    seen = []

    def decide(self, *, task):
        seen.extend(self.signature.output_fields)
        return skill_decisions(self, {"skill-00": 0.8, "skill-09": 0.81, "skill-64": 0.73})

    monkeypatch.setattr(dspy.Predict, "forward", decide)
    result = select_skills(settings, registry, "Render images", state=state)
    assert len(set(seen)) == 65 and len(router.batches) > 1
    assert [skill.name for skill in result.active_skills] == ["skill-00", "skill-09"]
    assert result.scores["skill-64"] == 0.73

    changed = settings.model_copy(update={"decision_model": "typesafe:jev-1.10.0"})
    result = select_skills(changed, registry, "Render images", state=state)
    assert [skill.name for skill in result.active_skills] == ["skill-00", "skill-09", "skill-64"]


def test_single_router_rejects_missing_probability_and_ignores_legacy_state(
    settings,
    tmp_path,
    monkeypatch,
):
    write_skill(tmp_path, "data-analysis", "Inspect tabular CSV datasets")
    registry = SkillRegistry.load(tmp_path)
    legacy = {"fields": {"needs_skill": {"threshold": 0.99}}}

    monkeypatch.setattr(
        dspy.Predict, "forward", lambda self, **_: skill_decisions(self, {"data-analysis": 0.85})
    )
    selected = select_skills(settings, registry, "Analyze CSV totals", state=legacy)
    assert [skill.name for skill in selected.active_skills] == ["data-analysis"]
    assert selected.scores == {"data-analysis": 0.85}

    def invalid(self, **kwargs):
        field, info = next(iter(self.signature.output_fields.items()))
        return dspy.Prediction(**{field: info.annotation(value=True, confidence=0.9)})

    monkeypatch.setattr(dspy.Predict, "forward", invalid)
    unavailable = select_skills(settings, registry, "Analyze CSV totals")
    assert not unavailable.active_skills and not unavailable.automatic_available


async def test_decision_lm_reuse_for_independent_skills_and_memory(settings, tmp_path, monkeypatch):
    write_skill(tmp_path, "rare-skill", "Handle specialized actuarial tables")
    write_skill(tmp_path, "general-csv", "Analyze tabular CSV files")
    registry = SkillRegistry.load(tmp_path)

    def fail_lm(*args, **kwargs):
        pytest.fail("dspy.LM must not be instantiated when a decision LM is already available")

    monkeypatch.setattr(dspy, "LM", fail_lm)
    provided = DummyLM([{}])
    provided.model = settings.decision_model
    seen_lms = []

    def decide_skills(self, *, task):
        seen_lms.append(dspy.settings.lm)
        relevant = json.loads(task)["current_request"] == "specialized"
        return skill_decisions(self, {"rare-skill": 0.88 if relevant else 0.1})

    monkeypatch.setattr(dspy.Predict, "forward", decide_skills)
    selected = select_skills(settings, registry, "specialized", decision_lm=provided)
    assert [skill.name for skill in selected.active_skills] == ["rare-skill"]
    assert selected.scores["rare-skill"] == 0.88
    with dspy.context(lm=provided):
        skipped = select_skills(settings, registry, "no-skill-needed")
    assert skipped.active_skills == ()
    assert seen_lms == [provided, provided]

    # consolidate_memory reuses explicit decision_lm and matching context LM without dspy.LM().
    memory_lms = []

    async def decide_memory(self, **kwargs):
        memory_lms.append(kwargs["lm"])
        return SimpleNamespace(
            worth_saving=SimpleNamespace(value=False, probability=0.1),
            action=SimpleNamespace(value="skip"),
            scope=SimpleNamespace(value="session"),
        )

    monkeypatch.setattr(dspy.Predict, "aforward", decide_memory)
    first_mem = await consolidate_memory(settings, "task", "answer", [], decision_lm=provided)
    assert first_mem.action == "skip"
    assert memory_lms[-1] is provided

    with dspy.context(lm=provided):
        second_mem = await consolidate_memory(settings, "task", "answer", [])
    assert second_mem.action == "skip"
    assert memory_lms[-1] is provided


@pytest.mark.parametrize(
    ("expected", "pins"),
    [
        (["chart-visualization", "data-analysis", "xlsx"], []),
        (["xlsx", "chart-visualization", "data-analysis"], ["xlsx"]),
        (["pdf", "recursive-synthesis"], []),
        ([], []),
    ],
)
def test_model_can_select_an_arbitrary_skill_set(settings, monkeypatch, expected, pins):
    registry = SkillRegistry.load(BACKEND_ROOT / "skills")
    monkeypatch.setattr(
        dspy.Predict,
        "forward",
        lambda self, **_: skill_decisions(
            self,
            dict.fromkeys(expected, 0.9),
        ),
    )
    selection = select_skills(settings, registry, "Continue with the relevant request.", pins)
    assert selection.automatic_available
    assert [skill.name for skill in selection.active_skills] == expected


async def test_production_skills_catalog_and_independent_selection(settings, tmp_path, monkeypatch):
    skills_root = BACKEND_ROOT / "skills"
    registry = SkillRegistry.load(skills_root)
    expected_names = (
        "chart-visualization",
        "data-analysis",
        "docx",
        "pdf",
        "pptx",
        "recursive-synthesis",
        "report-writing",
        "scientific-computing",
        "skill-creator",
        "web-research",
        "xlsx",
    )
    assert tuple(skill.name for skill in registry.skills) == expected_names
    router = build_skill_selector(registry.skills)
    assert len(router.batches) == 1 and len(router.skills_by_field) == len(expected_names)

    def fake_jev_decide(self, *, task):
        if json.loads(task)["pinned_skills"]:
            return skill_decisions(self, {})
        return skill_decisions(self, {"chart-visualization": 0.89, "data-analysis": 0.9})

    with monkeypatch.context() as scoped:
        scoped.setattr(dspy.Predict, "forward", fake_jev_decide)
        pinned = select_skills(settings, registry, "repair the workbook", ["@xlsx", "xlsx"])
        assert [skill.name for skill in pinned.active_skills] == ["xlsx"]
        with pytest.raises(ValueError, match="Unknown pinned Skills"):
            select_skills(settings, registry, "repair the workbook", ["@spreadsheet-audit"])
        prod_settings = settings.model_copy(update={"skills_dir": skills_root})
        selection = select_skills(
            prod_settings,
            registry,
            "Analyze regional sales CSV and render a verified revenue chart PNG",
        )
    assert [skill.name for skill in selection.active_skills] == [
        "chart-visualization",
        "data-analysis",
    ]

    sandbox = LocalSandbox(tmp_path)
    (tmp_path / "files").mkdir()
    (tmp_path / "artifacts").mkdir()
    csv_path = tmp_path / "files" / "sales.csv"
    csv_path.write_text(
        "region,status,amount_eur\nEU,completed,120\nUS,completed,80\nEU,cancelled,50\n",
        encoding="utf-8",
    )
    factory = make_interpreter_factory(sandbox, prod_settings, asyncio.get_running_loop())
    root_lm = DummyLM(
        [
            {
                "plan": "Inspect CSV headers, filter cancelled orders, assert totals, and plot PNG",
                "code": (
                    "import csv\n"
                    "assert '## chart-visualization' in active_skills\n"
                    "assert '## data-analysis' in active_skills\n"
                    f"assert {selection.active_skills[1].body.splitlines()[0]!r} in active_skills\n"
                    "with open('files/sales.csv', encoding='utf-8') as f:\n"
                    "    rows = list(csv.DictReader(f))\n"
                    "comp = [int(r['amount_eur']) for r in rows if r['status'] == 'completed']\n"
                    "excl = [int(r['amount_eur']) for r in rows if r['status'] != 'completed']\n"
                    "assert sum(comp) + sum(excl) == sum(int(r['amount_eur']) for r in rows)\n"
                    "with open('artifacts/summary.csv', 'w', encoding='utf-8') as out:\n"
                    "    out.write(f'completed_eur,{sum(comp)}\\n')\n"
                    "print(f'total={sum(comp)} excluded={len(excl)}')\n"
                ),
            },
            {
                "plan": "Submit verified answer with units, exclusions, and artifact paths",
                "code": (
                    "SUBMIT("
                    "'Completed revenue: 200 EUR (excluded 1 cancelled row of 50 EUR).', "
                    "['artifacts/summary.csv']"
                    ")"
                ),
            },
        ]
    )
    sub_lm = DummyLM([{"text": "unused"}])
    events = []

    async def emit(run_id, event):
        events.append((run_id, event))

    prediction = await run_workspace_task(
        Workspace(
            prod_settings,
            inputs=WorkspaceInputs(
                task="Summarize completed sales in EUR and save a summary artifact",
                files_manifest=[{"path": "files/sales.csv", "kind": "input"}],
                memories=[],
            ),
            interpreter_factory=factory,
            run_id="skill-verify",
            emit=emit,
            selection=selection,
            root_lm=root_lm,
            sub_lm=sub_lm,
        )
    )
    assert "200 EUR" in prediction.answer
    assert "excluded 1 cancelled" in prediction.answer
    assert prediction.artifact_paths == ["artifacts/summary.csv"]
    prompt_dump = json.dumps(root_lm.get_convo(0)[0])
    assert "## chart-visualization" in prompt_dump
    assert "In this app, Fleet means Fleet-RLM" in prompt_dump

    # Verify @skill-creator synthesizes and validates a SKILL.md artifact from memories.
    creator_sel = select_skills(
        prod_settings,
        SkillRegistry((registry.pin_names()["skill-creator"],)),
        "Create a skill",
        ["@skill-creator"],
    )
    creator_lm = DummyLM(
        [
            {
                "plan": "Draft and validate SKILL.md from approved session memories",
                "code": (
                    "from pathlib import Path\n"
                    "import yaml\n"
                    "assert 'Always report revenue in EUR' in memories[0]\n"
                    "body = 'Report revenue in EUR and exclude cancelled rows.'\n"
                    "assert body.strip()\n"
                    "doc = '---\\nname: eur-revenue\\ndescription: Report EUR revenue.\\n---\\n\\n'"
                    " + body + '\\n'\n"
                    "meta = yaml.safe_load(doc.split('---')[1])\n"
                    "assert meta['name'] == 'eur-revenue' and meta['description']\n"
                    "out = Path('artifacts/eur-revenue/SKILL.md')\n"
                    "out.parent.mkdir(parents=True, exist_ok=True)\n"
                    "out.write_text(doc, encoding='utf-8')\n"
                    "SUBMIT('Created eur-revenue skill.', ['artifacts/eur-revenue/SKILL.md'])\n"
                ),
            }
        ]
    )
    created = await run_workspace_task(
        Workspace(
            prod_settings,
            inputs=WorkspaceInputs(
                task="Create a reusable skill from our session memories",
                files_manifest=[],
                memories=["Always report revenue in EUR and exclude cancelled orders."],
            ),
            interpreter_factory=factory,
            run_id="skill-creator-verify",
            emit=emit,
            selection=creator_sel,
            root_lm=creator_lm,
            sub_lm=sub_lm,
        )
    )
    assert created.artifact_paths == ["artifacts/eur-revenue/SKILL.md"]
    generated_registry = SkillRegistry.load(tmp_path / "artifacts")
    assert [s.name for s in generated_registry.skills] == ["eur-revenue"]


@pytest.mark.parametrize("pins", [None, ["short-review", "long-review"]])
async def test_long_installed_skill_is_readable_past_preview(settings, tmp_path, monkeypatch, pins):
    registry = SkillRegistry.load(tmp_path)
    rule = "Return the synthetic code GROVE-27."
    padding = "Verify each output against the fixture. " * 55
    installed = [
        (
            "---\nname: long-review\ndescription: Review synthetic output\n---\n"
            f"{padding}\n{rule}\n{padding.strip()}\n"
        ).encode()
    ]
    if pins:
        installed.append(
            b"---\nname: short-review\ndescription: Format the audit.\n---\n"
            b"Use the audit code only.\n"
        )
    with monkeypatch.context() as scoped:
        scoped.setattr(
            dspy.Predict,
            "forward",
            lambda self, **_: skill_decisions(self, {"long-review": 1.0}),
        )
        selection = select_skills(
            settings, registry.with_installed(installed), "Review output", pins
        )
    expected = "\n\n".join(f"## {skill.name}\n{skill.body}" for skill in selection.active_skills)
    rule_offset = expected.index(rule)
    factory = make_interpreter_factory(LocalSandbox(tmp_path), settings, asyncio.get_running_loop())
    root_lm = DummyLM(
        [
            {
                "plan": "Read the omitted instructions.",
                "code": f"print(active_skills[{rule_offset}:{rule_offset + len(rule)}])",
            },
            {"plan": "Follow the revealed rule.", "code": "SUBMIT('GROVE-27', [])"},
        ]
    )

    async def emit(_run_id, _event):
        pass

    result = await run_workspace_task(
        Workspace(
            settings,
            inputs=WorkspaceInputs(task="Review output", files_manifest=[], memories=[]),
            interpreter_factory=factory,
            run_id="long-installed-skill",
            emit=emit,
            selection=selection,
            root_lm=root_lm,
            sub_lm=DummyLM([]),
        )
    )
    first_prompt = json.dumps(root_lm.get_convo(0)[0])
    assert (
        f"Omitted. Read active_skills[{expected.index('## long-review')}:{len(expected)}]"
        in first_prompt
    )
    if pins:
        assert "Use the audit code only." in first_prompt
    assert rule not in first_prompt
    assert rule in json.dumps(root_lm.get_convo(1)[0])
    assert result.answer == "GROVE-27"


@pytest.mark.skipif(
    os.environ.get("FLEET_RUN_PHASE2_LIVE") != "1", reason="Requires authorized live services"
)
async def test_live_skill_selection_and_ab_results():
    """Verify live Jev routing and compare correct results from both arms in Daytona."""

    class LiveSkillSettings(Settings):
        database_url: str = "postgresql://localhost/unused"
        database_direct_url: str = "postgresql://localhost/unused"

    try:
        live_settings = LiveSkillSettings()
    except ValidationError:
        pytest.skip("Configure backend/.env for Daytona and generative models")
    if not all(
        value.strip()
        for value in (
            live_settings.daytona_api_key.get_secret_value(),
            live_settings.llm_api_key.get_secret_value(),
            live_settings.llm_model,
            live_settings.sub_llm_model,
        )
    ):
        pytest.skip("Configure Daytona and host LLM credentials in backend/.env")
    if not os.environ.get("TYPESAFE_API_KEY", "").strip():
        pytest.skip("Configure TYPESAFE_API_KEY for Jev")

    skills_root = BACKEND_ROOT / "skills"
    live_settings = live_settings.model_copy(
        update={"skills_dir": skills_root, "rlm_max_iters": 6, "daytona_exec_timeout_seconds": 60}
    )
    registry = SkillRegistry.load(skills_root)

    # Verify live TypeSafe Jev routes each skill and co-activates both for a compound task.
    routing_cases = [
        (
            "data-analysis",
            (
                "Inspect sales_2026.csv in /workspace/files, group revenue by region excluding "
                "cancelled orders, and save a summary Parquet table."
            ),
        ),
        (
            "pdf",
            (
                "Read quarterly_report.pdf with pypdf and use batched sub-LM queries to extract "
                "risk factors per page."
            ),
        ),
        (
            "chart-visualization",
            (
                "Create a high-DPI matplotlib bar chart of monthly revenue saved to "
                "/workspace/artifacts/revenue.png and verify the image with Pillow."
            ),
        ),
        (
            "xlsx",
            (
                "Audit the multi-sheet financial_model.xlsx workbook with openpyxl, check formula "
                "cells vs cached values, and reconcile sheet subtotals."
            ),
        ),
        (
            "scientific-computing",
            (
                "Run a two-sample Welch t-test and curve fit using scipy.stats and numpy, "
                "verifying the p-value with two independent calculations."
            ),
        ),
        (
            "recursive-synthesis",
            (
                "Decompose this multi-file investigation by delegating isolated workspace "
                "subtasks with nested dspy.RLM sub-agents and map-reduce chunks with "
                "llm_query_batched."
            ),
        ),
        (
            "skill-creator",
            (
                "Create a reusable Agent Skill (SKILL.md) under /workspace/artifacts from our "
                "approved session memories and conversation history."
            ),
        ),
    ]
    for expected_skill, task_prompt in routing_cases:
        sel = await asyncio.to_thread(select_skills, live_settings, registry, task_prompt)
        active_names = [s.name for s in sel.active_skills]
        assert expected_skill in active_names, (
            f"Expected {expected_skill} in {active_names} (scores={dict(sel.scores)})"
        )

    compound_prompt = (
        "Analyze the regional sales CSV dataset and also create a matplotlib chart saved to "
        "/workspace/artifacts/chart.png"
    )
    compound_sel = await asyncio.to_thread(select_skills, live_settings, registry, compound_prompt)
    compound_names = {s.name for s in compound_sel.active_skills}
    assert compound_names == {"data-analysis", "chart-visualization"}

    async def run_arm(prompt, filename, data, selection, artifact_path=None):
        async def noop_emit(_run_id, _event):
            return None

        async with (
            make_daytona_client(live_settings) as daytona,
            ephemeral_sandbox(daytona, live_settings) as sandbox,
        ):
            input_path = f"/workspace/files/{filename}"
            await sandbox.fs.write_bytes(input_path, data, atomic=True)
            prediction = await run_workspace_task(
                Workspace(
                    live_settings,
                    inputs=WorkspaceInputs(
                        task=prompt,
                        files_manifest=[{"path": input_path, "kind": "input"}],
                        memories=[],
                    ),
                    interpreter_factory=make_interpreter_factory(
                        sandbox, live_settings, asyncio.get_running_loop()
                    ),
                    run_id=f"ab-{uuid4().hex[:8]}",
                    emit=noop_emit,
                    selection=selection,
                    sub_lm=llm.settings_lm(live_settings, live_settings.sub_llm_model),
                    root_lm=llm.settings_lm(live_settings, live_settings.llm_model),
                )
            )
            answer = json.loads(prediction.answer)
            if artifact_path is None:
                return answer, None
            assert artifact_path in {
                path.removeprefix("/workspace/") for path in prediction.artifact_paths
            }
            artifact = await sandbox.fs.read_bytes(f"/workspace/{artifact_path}")
            return answer, artifact

    sales = (
        b"region,status,revenue_eur\n"
        b"EMEA,completed,1200\nEMEA,cancelled,450\nAMER,completed,1800\n"
        b"APAC,completed,950\nAMER,cancelled,300\n"
    )
    chart_path = "artifacts/revenue_chart.svg"
    chart_prompt = (
        "Analyze files/sales.csv by region, excluding cancelled orders. Create a labeled "
        f"Matplotlib bar chart at {chart_path} in EUR. Set matplotlib rcParams "
        "svg.fonttype to 'none' so text is readable in the SVG. Annotate each bar with "
        "its region and exact total in a single text label formatted REGION NUMBER. "
        "Return only a JSON object mapping each region to its completed revenue."
    )
    expected_totals = {"EMEA": 1200, "AMER": 1800, "APAC": 950}
    for label, selection in (("baseline", None), ("skill-guided", compound_sel)):
        totals, svg = await run_arm(chart_prompt, "sales.csv", sales, selection, chart_path)
        assert totals == expected_totals, label
        chart = ElementTree.fromstring(svg)
        assert chart.tag == "{http://www.w3.org/2000/svg}svg", label
        labels = {"".join(node.itertext()).strip() for node in chart.findall(".//{*}text")}
        assert {f"{region} {value}" for region, value in expected_totals.items()} <= labels, label

    experiment = (
        b"control_ms,treatment_ms\n"
        b"124.2,108.5\n131.0,111.2\n128.4,106.8\n126.9,109.9\n"
        b"133.5,112.4\n129.1,107.6\n127.8,110.1\n130.2,109.0\n"
    )
    stats_prompt = (
        "Compare control_ms and treatment_ms in files/experiment.csv with a two-sided "
        "Welch t-test, taking control minus treatment. At alpha 0.05, decide whether "
        "treatment is significantly faster. Return only a JSON object with numeric "
        "fields t, df, p and boolean field treatment_is_faster."
    )
    stats_selection = select_skills(live_settings, registry, stats_prompt, ["scientific-computing"])
    for label, selection in (("baseline", None), ("skill-guided", stats_selection)):
        result, _ = await run_arm(stats_prompt, "experiment.csv", experiment, selection)
        assert result["treatment_is_faster"] is True, label
        assert result["t"] == pytest.approx(16.3978, abs=0.01), label
        assert result["df"] == pytest.approx(12.1326, abs=0.01), label
        assert 0 < result["p"] < 1e-7, label


@pytest.mark.parametrize(
    "content,reason",
    [
        ("---\nname: broken\ndescription: [\n---\nBody", "YAML"),
        ("---\nname: bad--name\ndescription: Desc\n---\nBody", "kebab-case"),
        ("---\nname: broken\ndescription: Desc\n---\n", "instructions"),
        ("---\nname: broken\ndescription: 5\n---\nBody", "description must be a nonempty string"),
        (
            "---\nname: broken\ndescription: Desc\nallowed-tools: [1]\n---\nBody",
            "allowed-tools must contain nonempty names",
        ),
        (
            "---\nname: broken\ndescription: Desc\nmcp_servers: !!set {a, b}\n---\nBody",
            "mcp_servers must contain nonempty names",
        ),
        ("---\nname: broken\ndescription: " + "x" * 1025 + "\n---\nBody", "1024"),
        ("x" * 65537, "64 KiB"),
    ],
)
def test_skill_validation_on_load_and_install(tmp_path, monkeypatch, content, reason):
    monkeypatch.setattr(skills.definition, "bundled", lambda *_: tmp_path)
    registry = SkillRegistry.load(tmp_path)
    path = tmp_path / "broken" / "SKILL.md"
    path.parent.mkdir()
    path.write_text(content)
    with pytest.raises(ValueError, match=reason):
        SkillRegistry.load(tmp_path)
    with pytest.raises(ValueError, match=reason):
        registry.validate_install(content.encode())


def test_skill_directory_and_legacy_description(tmp_path, monkeypatch):
    bundled = tmp_path / "bundled_skills"
    bundled.mkdir()
    monkeypatch.setattr(skills.definition, "bundled", lambda *_: bundled)
    path = write_skill(bundled, "old")
    path.write_text(path.read_text().replace("name: old", "name: another"))
    with pytest.raises(ValueError, match="directory"):
        SkillRegistry.load(bundled)

    configured = tmp_path / "configured"
    configured.mkdir()
    custom = write_skill(configured, "old-folder")
    custom.write_text(
        custom.read_text()
        .replace("name: old-folder", "name: old_skill")
        .replace("Analyze CSV data", "L" * 1025)
    )
    catalog = SkillRegistry.load(configured, fallback_to_bundled=True)
    assert [skill.name for skill in catalog.skills] == ["old_skill"]
    for skill in catalog.skills:
        assert len(skill.description) == 1025
        assert skill.allowed_tools == ("inspect_csv", "retrieve")


def test_installed_skills_are_data_that_never_shadow_bundled_names(tmp_path, monkeypatch):
    bundled = tmp_path / "bundled_skills"
    bundled.mkdir()
    write_skill(bundled, "web-research")
    monkeypatch.setattr(skills.definition, "bundled", lambda *_: bundled)
    registry = SkillRegistry.load(tmp_path / "unused", fallback_to_bundled=True)
    custom = b"---\nname: custom\ndescription: Custom skill\n---\nRead it."
    shadow = custom.replace(b"name: custom", b"name: web-research")
    with pytest.raises(FileExistsError):
        registry.validate_install(shadow)
    catalog = registry.with_installed([custom, shadow, custom.replace(b"Read", b"Skim")])
    assert [skill.name for skill in catalog.skills] == ["custom", "web-research"]
    installed = catalog.pin_names()["custom"]
    assert installed.revision == hashlib.sha256(custom).hexdigest()
    assert installed.body == "Read it."
    assert skills.host_tools_path(installed) is None
    assert catalog.pin_names()["web-research"] in registry.skills


def test_model_decides_direct_urls_and_preserves_web_tool_availability(settings, monkeypatch):

    registry = SkillRegistry.load(BACKEND_ROOT / "skills")
    seen = []

    def decide(self, *, task):
        request = json.loads(task)["current_request"]
        seen.append(request)
        scores = {"web-research": 0.9} if "Don't open" not in request else {}
        if "plot" in request:
            scores["chart-visualization"] = 0.88
        return skill_decisions(self, scores)

    monkeypatch.setattr(dspy.Predict, "forward", decide)
    prompt = "Open https://example.org/report"
    disabled = settings.model_copy(update={"tavily_api_key": None})
    assert not select_skills(disabled, registry, prompt).active_skills
    settings = settings.model_copy(update={"tavily_api_key": SecretStr("mock")})
    plain = select_skills(settings, registry, prompt)
    assert seen == [prompt, prompt]
    assert [skill.name for skill in plain.active_skills] == ["web-research"]
    compound = select_skills(settings, registry, "Read https://example.org/report and plot revenue")
    assert [skill.name for skill in compound.active_skills] == [
        "chart-visualization",
        "web-research",
    ]
    assert compound.allowed_tools == ("web_search", "web_open")
    assert not select_skills(
        settings, registry, "Don't open https://example.org/report"
    ).active_skills


def test_skill_selector_reassesses_with_history_files_and_local_installs(
    settings, monkeypatch, tmp_path
):
    registry = SkillRegistry.load(tmp_path)
    installed = registry.with_installed(
        [b"---\nname: custom-chart\ndescription: Plot CSVs\n---\nRender visibly."]
    )
    earlier = [{"user": "Read the quarterly numbers.", "assistant": "There are two regions."}]
    files = [{"path": "artifacts/summary.csv", "kind": "artifact"}]

    def decide(self, *, task):
        state = json.loads(task)
        assert state["workspace_files"] == [{"name": "summary.csv", "kind": "artifact"}]
        prompt = state["current_request"]
        use = prompt == "Can you make that visual?" and bool(state["previous_exchanges"])
        return skill_decisions(self, {"custom-chart": 0.90 if use else 0.03})

    monkeypatch.setattr(dspy.Predict, "forward", decide)

    def select(prompt, conf=settings):
        return select_skills(conf, installed, prompt, prior_turns=earlier, files=files)

    assert [skill.name for skill in select("Can you make that visual?").active_skills] == [
        "custom-chart"
    ]
    assert select("Hi").active_skills == ()
    assert "project" not in json.loads(format_selector_task("Hi"))
    project_state = format_selector_task("x" * 20000, earlier, project=True, files=files * 500)
    assert len(project_state.encode()) <= 16384
    assert "Local catalog" in json.loads(project_state)["project"]
    assert (
        select(
            "Can you make that visual?", settings.model_copy(update={"history_max_turns": 0})
        ).active_skills
        == ()
    )


def test_format_selector_task_bounds_context_and_prioritizes_the_current_request(settings):
    assert DEFAULT_SELECTION_THRESHOLD == 0.50
    turns = [{"user": "Café", "assistant": "Résumé", "runtime": "not routing evidence"}]
    state = json.loads(
        format_selector_task(
            "Summarize CSV",
            turns,
            files=[{"path": "files/measurements.csv", "kind": "input"}],
            pins=["data-analysis"],
        )
    )
    assert state == {
        "current_request": "Summarize CSV",
        "pinned_skills": ["data-analysis"],
        "workspace_files": [{"kind": "input", "name": "measurements.csv"}],
        "previous_exchanges": [{"user": "Café", "assistant": "Résumé"}],
    }
    disabled = settings.model_copy(update={"history_max_turns": 0})
    assert (
        json.loads(format_selector_task("Hi", turns, settings=disabled))["previous_exchanges"] == []
    )
    limited = settings.model_copy(update={"history_max_turns": 1, "history_max_chars": 1000})
    history = [{"user": "Older", "assistant": "Ignore"}, {"user": "x" * 995, "assistant": "012345"}]
    assert json.loads(format_selector_task("Hi", history, settings=limited))[
        "previous_exchanges"
    ] == [{"user": "x" * 995, "assistant": "01234"}]
    long = format_selector_task("Start " + ("é" * 22_000) + " at the end", turns * 80)
    assert len(long.encode()) <= 16 * 1024
    prompt = json.loads(long)["current_request"]
    assert prompt.startswith("Start") and prompt.endswith("at the end")

    crowded = format_selector_task(
        "Start " + ('\t"' * 12_000) + " at the end",
        turns * 80,
        files=[{"path": "files/measurements.csv", "kind": "input"}],
        pins=[f"example-skill-{index:05}" for index in range(5000)],
    )
    assert len(crowded.encode()) <= 16 * 1024
    bounded = json.loads(crowded)
    assert bounded["current_request"].endswith("at the end")
    assert bounded["workspace_files"][0]["name"] == "measurements.csv"
    assert bounded["previous_exchanges"]


async def test_async_skill_router_runs_batches_concurrently_without_engine_pool_leak(
    settings, tmp_path, monkeypatch
):
    from dspy.clients.engines.lm15_engine import AsyncLM15Engine

    settings = settings.model_copy(update={"decision_model": "typesafe:jev-1.14.0"})
    for index in range(65):
        write_skill(tmp_path, f"skill-{index:02}", "Render an image. " * 34)
    registry = SkillRegistry.load(tmp_path)
    router = build_skill_selector(registry.skills)
    assert len(router.batches) > 1
    for predictor in router.batches:
        for field in predictor.fields:
            if router.skills_by_field[field].name == "skill-64":
                predictor.fields[field]["threshold"] = 0.75
    state = router.calibration(settings.decision_model).model_dump()

    # Prove batches execute concurrently via an asyncio barrier across all batches.
    entered = 0
    all_entered = asyncio.Event()
    seen_lms: list[dspy.BaseLM] = []

    async def concurrent_decide(self, *, task, lm):
        nonlocal entered
        seen_lms.append(lm)
        entered += 1
        if entered == len(router.batches):
            all_entered.set()
        await asyncio.wait_for(all_entered.wait(), timeout=2)
        return skill_decisions(self, {"skill-00": 0.8, "skill-09": 0.81, "skill-64": 0.73})

    base_lm = dspy.LM(settings.decision_model, api_key="stub")
    with monkeypatch.context() as scoped:
        scoped.setattr(dspy.Predict, "aforward", concurrent_decide)
        result = await select_skills_async(
            settings, registry, "Render images", decision_lm=base_lm, state=state
        )

    assert [skill.name for skill in result.active_skills] == ["skill-00", "skill-09"]
    assert result.scores["skill-64"] == 0.73
    assert len(seen_lms) == len(router.batches)
    assert all(lm.num_retries == 0 and "timeout" not in lm.kwargs for lm in seen_lms)

    # Exercise real _select_engine across repeated async turns and verify _engine_store stays 1.
    async def fake_engine_complete(_self, request):
        props = request.config.response_format["schema"]["properties"]
        part = dspy.lm15.DataPart(
            value=dict.fromkeys(props, True),
            probabilities={name: {"true": 0.8, "false": 0.2} for name in props},
            method="provider_classification",
        )
        answers = {name: {"noul": 0.8, "confidence": 0.8} for name in props}
        return dspy.lm15.Response(
            id=None,
            model=request.model,
            finish_reason="stop",
            message=dspy.lm15.Message(role="assistant", parts=(part,)),
            usage=dspy.lm15.Usage(input_tokens=10, output_tokens=5, total_tokens=15),
            provider_data={"typesafe": {"answers": answers}},
        )

    real_lm = dspy.LM("typesafe:jev-1.14.0", api_key="stub", cache=False)
    monkeypatch.setattr(AsyncLM15Engine, "complete", fake_engine_complete)
    small_dir = tmp_path / "small"
    small_dir.mkdir()
    write_skill(small_dir, "alpha", "Alpha workflow")
    small_registry = SkillRegistry.load(small_dir)
    try:
        for _ in range(5):
            selection = await select_skills_async(
                settings, small_registry, "Run alpha", decision_lm=real_lm
            )
            assert selection.automatic_available is True
            assert "alpha" in selection.scores
        assert len(real_lm._engine_store) == 1
    finally:
        await real_lm.aclose()


async def test_select_skills_async_supports_cooperative_cancellation_and_custom_lms(
    settings, tmp_path, monkeypatch
):
    write_skill(tmp_path, "data-analysis", "Inspect tabular CSV datasets")
    registry = SkillRegistry.load(tmp_path)

    with pytest.raises(ValueError, match="Unknown pinned Skills"):
        await select_skills_async(settings, registry, "Analyze", ["@missing"])

    # Cooperative cancellation via asyncio.timeout cancels in-flight Predict.aforward immediately.
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow_decide(self, **_kwargs):
        started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    with monkeypatch.context() as scoped:
        scoped.setattr(dspy.Predict, "aforward", slow_decide)
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.05):
                await select_skills_async(
                    settings, registry, "Analyze CSV", decision_lm=DummyLM([])
                )
    assert started.is_set() and cancelled.is_set()

    # Invalid Noul evidence degrades cleanly to pinned skills only.
    async def invalid_evidence(self, **_kwargs):
        field, info = next(iter(self.signature.output_fields.items()))
        return dspy.Prediction(**{field: info.annotation(value=True, confidence=0.9)})

    with monkeypatch.context() as scoped:
        scoped.setattr(dspy.Predict, "aforward", invalid_evidence)
        degraded = await select_skills_async(
            settings, registry, "Analyze CSV", decision_lm=DummyLM([])
        )
    assert degraded.active_skills == () and degraded.automatic_available is False

    # Custom/dummy LMs without .copy() or whose .copy() raises ValueError work safely.
    seen_lms = []

    async def ok_decide(self, *, task, lm=None):
        seen_lms.append(lm)
        return skill_decisions(self, {"data-analysis": 0.9})

    monkeypatch.setattr(dspy.Predict, "aforward", ok_decide)

    class _NoCopyLM:
        model = "typesafe:jev-1.14.0"

    class _RaisingCopyLM:
        model = "typesafe:jev-1.14.0"

        def copy(self, **_kwargs):
            raise ValueError("custom engine does not support copy overrides")

    dummy = DummyLM([])
    dummy.model = "typesafe:jev-1.14.0"
    no_copy = _NoCopyLM()
    raising_copy = _RaisingCopyLM()
    for candidate in (dummy, no_copy, raising_copy):
        selection = await select_skills_async(
            settings, registry, "Analyze CSV", decision_lm=candidate
        )
        assert [skill.name for skill in selection.active_skills] == ["data-analysis"]
    assert seen_lms[0].num_retries == 0
    assert seen_lms[1] is no_copy
    assert seen_lms[2] is raising_copy


async def test_route_turn_skills_disables_history_and_cancels_cooperatively(
    settings, tmp_path, monkeypatch
):
    from dspy.clients.base_lm import GLOBAL_HISTORY

    from fleet_rlm.http.turn.routing import route_turn_skills
    from fleet_rlm.http.turn.state import Turn, TurnPermit

    write_skill(tmp_path, "data-analysis", "Inspect tabular CSV datasets")
    registry = SkillRegistry.load(tmp_path)
    capture = PromptCapture()
    decision_lm = DummyLM([{route._field_name(registry.skills[0]): {"noul": 0.9}}])
    decision_lm.callbacks.append(capture)
    runtime = SimpleNamespace(settings=settings, decision_lm=decision_lm)
    loop = asyncio.get_running_loop()
    turn = Turn(
        uuid4(),
        uuid4(),
        "Analyze CSV totals",
        [],
        registry,
        loop.time() + 60,
        TurnPermit(asyncio.Semaphore(1)),
        uuid4(),
        0,
        {"version": 0, "instructions": "", "skill_allowlist": None, "default_pins": []},
    )
    before_global_history = len(GLOBAL_HISTORY)
    selection = await route_turn_skills(runtime, settings, turn, [], [])
    assert [skill.name for skill in selection.active_skills] == ["data-analysis"]
    assert len(capture.requests) == 1
    assert decision_lm.history == []
    assert len(GLOBAL_HISTORY) == before_global_history

    # Client disconnect / external task cancellation cancels routing cooperatively.
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow_decide(self, **_kwargs):
        started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(dspy.Predict, "aforward", slow_decide)
    task = asyncio.create_task(route_turn_skills(runtime, settings, turn, [], []))
    await asyncio.wait_for(started.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=2)
    assert cancelled.is_set()


async def test_skill_routing_computes_candidates_once_and_drops_legacy_deadline(
    settings, tmp_path, monkeypatch
):
    from fleet_rlm.http.turn import routing as turn_routing
    from fleet_rlm.http.turn.state import Turn, TurnPermit

    write_skill(tmp_path, "data-analysis", "Inspect tabular CSV datasets")
    write_skill(tmp_path, "charts", "Plot charts")
    registry = SkillRegistry.load(tmp_path)

    # L2: obsolete deadline parameter is removed from SkillRouter.forward and select_skills.
    assert "deadline" not in inspect.signature(skills.SkillRouter.forward).parameters
    parameters = [*inspect.signature(select_skills).parameters]
    assert "deadline" not in parameters
    assert [*inspect.signature(select_skills_async).parameters] == [*parameters, "blocking"]

    # U5: select_skills and select_skills_async compute pins and available_skills once per call.
    available_calls = 0
    pin_calls = 0
    real_available = SkillRegistry.available_skills
    real_pins = route.pinned_skills_for_request

    def counting_available(self, conf):
        nonlocal available_calls
        available_calls += 1
        return real_available(self, conf)

    def counting_pins(reg, requested):
        nonlocal pin_calls
        pin_calls += 1
        return real_pins(reg, requested)

    monkeypatch.setattr(SkillRegistry, "available_skills", counting_available)
    monkeypatch.setattr(route, "pinned_skills_for_request", counting_pins)
    monkeypatch.setattr(
        dspy.Predict, "forward", lambda self, **_: skill_decisions(self, {"charts": 0.9})
    )

    async def decide_async(self, **_kwargs):
        return skill_decisions(self, {"charts": 0.9})

    monkeypatch.setattr(dspy.Predict, "aforward", decide_async)
    sync_sel = select_skills(settings, registry, "Plot", ["data-analysis"], decision_lm=DummyLM([]))
    assert [s.name for s in sync_sel.active_skills] == ["data-analysis", "charts"]
    assert (available_calls, pin_calls) == (1, 1)

    available_calls = 0
    pin_calls = 0
    async_sel = await select_skills_async(
        settings, registry, "Plot", ["data-analysis"], decision_lm=DummyLM([])
    )
    assert async_sel == sync_sel
    assert (available_calls, pin_calls) == (1, 1)

    # L1: route_turn_skills all-pinned fast path uses build_selection directly.
    assert not hasattr(turn_routing, "select_skills")
    turn = Turn(
        uuid4(),
        uuid4(),
        "Plot",
        ["data-analysis", "charts"],
        registry,
        asyncio.get_running_loop().time() + 60,
        TurnPermit(asyncio.Semaphore(1)),
        uuid4(),
        0,
        {"version": 0, "instructions": "", "skill_allowlist": None, "default_pins": []},
    )
    fast = await turn_routing.route_turn_skills(
        SimpleNamespace(settings=settings, decision_lm=DummyLM([])), settings, turn, [], []
    )
    assert [s.name for s in fast.active_skills] == ["data-analysis", "charts"]
    assert fast.pins == ("data-analysis", "charts")
    assert fast.automatic_available is True


async def test_both_selectors_keep_only_the_pins_when_routing_fails(
    settings, tmp_path, monkeypatch, caplog
):
    write_skill(tmp_path, "data-analysis")
    write_skill(tmp_path, "charts")
    registry = SkillRegistry.load(tmp_path)
    failure = RuntimeError("provider failed")
    monkeypatch.setattr(dspy.Predict, "forward", Mock(side_effect=failure))
    monkeypatch.setattr(dspy.Predict, "aforward", AsyncMock(side_effect=failure))
    lm = DummyLM([])
    request = (settings, registry, "Plot", ["data-analysis"])
    with caplog.at_level("INFO", logger=route.__name__):
        blocking = select_skills(*request, decision_lm=lm)
        awaited = await select_skills_async(*request, decision_lm=lm)
    assert blocking == awaited
    assert [skill.name for skill in blocking.active_skills] == ["data-analysis"]
    assert blocking.automatic_available is False and blocking.decision_model == lm.model
    assert caplog.messages == ["Automatic skill selection unavailable (RuntimeError)"] * 2


async def test_select_skills_async_cancels_pending_batches_on_failure(
    settings, tmp_path, monkeypatch
):
    for index in range(65):
        write_skill(
            tmp_path,
            f"skill-{index:02d}",
            f"Workflow {index:02d} " + ("detail " * 80),
        )
    registry = SkillRegistry.load(tmp_path)
    started_second = asyncio.Event()
    cancelled_second = asyncio.Event()
    cleanup_done = asyncio.Event()
    batch_calls = 0

    async def failing_first_cancelling_second(self, **_kwargs):
        nonlocal batch_calls
        batch_calls += 1
        if batch_calls == 1:
            await started_second.wait()
            raise RuntimeError("provider failure")
        started_second.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled_second.set()
            await asyncio.sleep(0)
            cleanup_done.set()
            raise

    monkeypatch.setattr(dspy.Predict, "aforward", failing_first_cancelling_second)
    selection = await select_skills_async(
        settings, registry, "Run workflow", ["skill-00"], decision_lm=DummyLM([])
    )
    assert batch_calls >= 2
    assert cancelled_second.is_set()
    assert cleanup_done.is_set()
    assert [s.name for s in selection.active_skills] == ["skill-00"]
    assert selection.automatic_available is False
