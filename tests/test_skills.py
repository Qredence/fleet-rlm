"""Skill selection, staging, document results and workflow evidence."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import io
import json
import math
import os
import shutil
import stat
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from runpy import run_path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4
from xml.etree import ElementTree

import dspy
import httpx
import numpy as np
import pandas as pd
import pytest
from dspy.clients.base_lm import GLOBAL_HISTORY
from dspy.utils.dummies import DummyLM
from PIL import Image, ImageDraw
from pydantic import SecretStr, ValidationError
from scipy import stats
from support.models import PromptCapture, skill_decisions, write_skill
from support.sandbox import LocalSandbox
from support.workspace import OfflineStore

from fleet_rlm import api
from fleet_rlm.config import Settings
from fleet_rlm.db import sessions
from fleet_rlm.llm import resolution
from fleet_rlm.memory import module as memories_api
from fleet_rlm.optimize.metrics import rlm_metric
from fleet_rlm.resources import PROJECT_ROOT
from fleet_rlm.rlm.agent import Workspace, WorkspaceInputs, run_workspace_task
from fleet_rlm.sandbox import files as sandbox_files
from fleet_rlm.sandbox.daytona import SandboxStartupError, ephemeral_sandbox, make_daytona_client
from fleet_rlm.sandbox.interpreter import make_interpreter_factory
from fleet_rlm.skills import registry as skills_registry
from fleet_rlm.skills import router as route
from fleet_rlm.skills.registry import SkillRegistry, skill_read_tools
from fleet_rlm.skills.router import (
    build_skill_selector,
    select_skills,
    select_skills_async,
    skill_calibration_applies,
)
from fleet_rlm.turn import routing as turn_routing
from fleet_rlm.turn import runner as turns
from fleet_rlm.turn.callbacks import RunActivity
from fleet_rlm.turn.state import Turn, TurnPermit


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
    bundled = SkillRegistry.load(skills_registry.bundled_skills_dir())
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
    pins = skills_registry.explicit_skill_pins(
        registry, "@data-analysis Count rows", ["@data-analysis"]
    )
    result = select_skills(settings, registry, "Count rows", pins)
    assert [skill.name for skill in result.active_skills] == ["data-analysis", "charts"]
    assert result.pins == ("data-analysis",)
    skill = result.active_skills[0]
    assert skill.path == path
    assert skill.body == "Inspect the CSV header.\n\n---\nBody after the horizontal rule."
    assert skill.mcp_servers == ("catalog",)
    assert result.scores == {"data-analysis": 1.0, "charts": 0.85}
    assert result.allowed_tools == ("inspect_csv", "retrieve")
    assert skills_registry.explicit_skill_pins(registry, "Don't use @charts.") == ()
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
        pytest.skip("Configure the root .env for Daytona and generative models")
    if not all(
        value.strip()
        for value in (
            live_settings.daytona_api_key.get_secret_value(),
            live_settings.llm_api_key.get_secret_value(),
            live_settings.llm_model,
            live_settings.sub_llm_model,
        )
    ):
        pytest.skip("Configure Daytona and host LLM credentials in the root .env")
    if not os.environ.get("TYPESAFE_API_KEY", "").strip():
        pytest.skip("Configure TYPESAFE_API_KEY for Jev")

    skills_root = PROJECT_ROOT / "skills"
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
                    sub_lm=resolution.settings_lm(live_settings, live_settings.sub_llm_model),
                    root_lm=resolution.settings_lm(live_settings, live_settings.llm_model),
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
    monkeypatch.setattr(skills_registry, "bundled", lambda *_: tmp_path)
    registry = SkillRegistry.load(tmp_path)
    path = tmp_path / "broken" / "SKILL.md"
    path.parent.mkdir()
    path.write_text(content)
    with pytest.raises(ValueError, match=reason):
        SkillRegistry.load(tmp_path)
    with pytest.raises(ValueError, match=reason):
        registry.validate_install(content.encode())


def test_installed_skills_are_data_that_never_shadow_bundled_names(tmp_path, monkeypatch):
    bundled = tmp_path / "bundled_skills"
    bundled.mkdir()
    write_skill(bundled, "web-research")
    monkeypatch.setattr(skills_registry, "bundled", lambda *_: bundled)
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
    assert skills_registry.host_tools_path(installed) is None
    assert catalog.pin_names()["web-research"] in registry.skills


async def test_route_turn_skills_disables_history_and_cancels_cooperatively(
    settings, tmp_path, monkeypatch
):
    from dspy.clients.base_lm import GLOBAL_HISTORY

    from fleet_rlm.turn.routing import route_turn_skills
    from fleet_rlm.turn.state import Turn, TurnPermit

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


async def test_route_turn_skills_raises_timeout_when_deadline_expired(
    settings, tmp_path, monkeypatch
):
    write_skill(tmp_path, "data-analysis", "Inspect tabular CSV datasets")
    registry = SkillRegistry.load(tmp_path)
    decision_lm = DummyLM([])
    runtime = SimpleNamespace(settings=settings, decision_lm=decision_lm)
    loop = asyncio.get_running_loop()

    def make_turn(deadline: float) -> Turn:
        return Turn(
            uuid4(),
            uuid4(),
            "Analyze CSV totals",
            [],
            registry,
            deadline,
            TurnPermit(asyncio.Semaphore(1)),
            uuid4(),
            0,
            {"version": 0, "instructions": "", "skill_allowlist": None, "default_pins": []},
        )

    # 1. Already-expired deadline raises TimeoutError before entering routing or opening an LM.
    open_spy = Mock(side_effect=AssertionError("must not open decision LM after deadline"))
    monkeypatch.setattr(turn_routing, "open_decision_lm", open_spy)
    with pytest.raises(TimeoutError, match="before skill routing"):
        await turn_routing.route_turn_skills(
            runtime, settings, make_turn(loop.time() - 0.1), [], []
        )
    open_spy.assert_not_called()

    # 2. Timeout/error reaching except block once loop.time() >= turn.deadline raises TimeoutError.
    monkeypatch.undo()

    async def slow_cleanup_past_deadline(*_args, **_kwargs):
        try:
            await asyncio.sleep(10)
        finally:
            await asyncio.sleep(0.05)

    monkeypatch.setattr(turn_routing, "select_skills_async", slow_cleanup_past_deadline)
    with pytest.raises(TimeoutError):
        await turn_routing.route_turn_skills(
            runtime, settings, make_turn(loop.time() + 0.03), [], []
        )

    # 3. Real select_skills_async degrading AFTER turn.deadline must still raise TimeoutError.
    import time

    monkeypatch.undo()
    monkeypatch.setattr(turn_routing, "_SKILL_ROUTING_SECONDS", 5.0)

    class LateFailingLM(dspy.BaseLM):
        async def acall(self, *_args, **_kwargs):
            time.sleep(0.05)  # noqa: ASYNC251  # Intentionally blocks past turn.deadline before raising RuntimeError
            raise RuntimeError("late provider failure")

    late_runtime = SimpleNamespace(
        settings=settings, decision_lm=LateFailingLM(model="typesafe:jev-1.14.0")
    )
    with pytest.raises(TimeoutError, match="during skill routing"):
        await turn_routing.route_turn_skills(
            late_runtime, settings, make_turn(loop.time() + 0.04), [], []
        )

    # 4. External cancellation during cleanup before deadline propagates as CancelledError.
    from contextlib import asynccontextmanager

    entered = asyncio.Event()

    @asynccontextmanager
    async def failing_close_lm(*_args, **_kwargs):
        try:
            yield decision_lm
        finally:
            raise RuntimeError("close failed during cancel")

    async def wait_forever(*_args, **_kwargs):
        entered.set()
        await asyncio.sleep(10)

    monkeypatch.setattr(turn_routing, "open_decision_lm", failing_close_lm)
    monkeypatch.setattr(turn_routing, "select_skills_async", wait_forever)
    cancelled_task = asyncio.create_task(
        turn_routing.route_turn_skills(runtime, settings, make_turn(loop.time() + 60), [], [])
    )
    await asyncio.wait_for(entered.wait(), timeout=2.0)
    cancelled_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(cancelled_task, timeout=2.0)

    # 5. Inner TimeoutError or RuntimeError before turn.deadline still degrades gracefully.
    monkeypatch.undo()
    for error in (RuntimeError("transient"), TimeoutError("routing budget")):
        monkeypatch.setattr(turn_routing, "select_skills_async", AsyncMock(side_effect=error))
        degraded = await turn_routing.route_turn_skills(
            runtime, settings, make_turn(loop.time() + 60), [], []
        )
        assert degraded.automatic_available is False and degraded.active_skills == ()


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


def _make_skill_md(name: str, body: str = "Follow the bundled instructions.") -> bytes:
    return f"---\nname: {name}\ndescription: Demo skill {name}.\n---\n{body}\n".encode()


def _unlock_tree(root: Path) -> None:
    if not root.exists():
        return
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        os.chmod(dirpath, stat.S_IRWXU)
        for entry in (*dirnames, *filenames):
            path = Path(dirpath) / entry
            if not path.is_symlink():
                os.chmod(path, stat.S_IRWXU)


class _SkillStageSandbox:
    """Mock Daytona sandbox executing real probe/prepare/chmod against tmp_path."""

    def __init__(self) -> None:
        self.id = "skill-stage-sandbox"
        self.process = self
        self.fs = self
        self.commands: list[list[str]] = []
        self.writes: list[tuple[str, bytes, bool]] = []
        self.write_errors: tuple[str, ...] = ()

    async def write_many(self, files: dict[str, bytes], *, atomic: bool = False):
        assert atomic is True
        for path, data in files.items():
            self.writes.append((path, bytes(data), atomic))
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_bytes(data)
        return SimpleNamespace(errors=self.write_errors)

    async def run(self, *, argv: list[str], timeout: int, execution_timeout: int):
        self.commands.append(list(argv))
        if argv[0] == "python":
            executable = [sys.executable, *argv[1:]]
        elif argv[0] == "chmod":
            chmod_bin = shutil.which("chmod") or "/bin/chmod"
            executable = [chmod_bin, *argv[1:]]
        else:
            raise AssertionError(f"Unexpected sandbox command: {argv!r}")
        proc = await asyncio.create_subprocess_exec(
            *executable,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await proc.communicate()
        return SimpleNamespace(
            exit_code=proc.returncode,
            stdout=stdout.decode("utf-8"),
            stderr=stderr.decode("utf-8"),
        )


def _create_bundled_demo_skill(
    root: Path,
    name: str = "demo-skill",
    *,
    body: str = "Use bundled helpers.",
    scripts: dict[str, bytes] | None = None,
    references: dict[str, bytes] | None = None,
) -> skills_registry.SkillDefinition:
    skill_dir = root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_bytes(_make_skill_md(name, body))
    for rel, content in (scripts or {}).items():
        path = skill_dir / "scripts" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    for rel, content in (references or {}).items():
        path = skill_dir / "references" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    registry = skills_registry.SkillRegistry.load(root)
    return registry.pin_names()[name]


def test_skill_support_files_filters_exclusions_and_ignores_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_registry = skills_registry.SkillRegistry.load(skills_registry.bundled_skills_dir())
    web_support = skills_registry.skill_support_files(real_registry.pin_names()["web-research"])
    assert "scripts/host_tools.py" not in web_support
    assert list(web_support) == ["references/research_protocol.md"]

    bundled_root = tmp_path / "bundled"
    skill = _create_bundled_demo_skill(
        bundled_root,
        "demo-skill",
        scripts={
            "recalc.py": b"print('recalc')\n",
            "nested/check.py": b"print('check')\n",
            "host_tools.py": b"SECRET_HOST = True\n",
            "__pycache__/recalc.cpython-313.pyc": b"\x00pyc",
            "stale.pyc": b"\x00pyc",
            "stale.pyo": b"\x00pyo",
            ".env": b"TOKEN=secret\n",
            ".hidden/leak.py": b"print('hidden')\n",
        },
        references={
            "recipes.md": b"# Recipes\n",
            "sub/guide.md": b"# Guide\n",
            ".DS_Store": b"junk",
        },
    )
    outside = tmp_path / "outside.py"
    outside.write_bytes(b"print('outside')\n")
    (bundled_root / "demo-skill" / "scripts" / "symlink.py").symlink_to(outside)
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (outside_dir / "leak.md").write_bytes(b"leak")
    (bundled_root / "demo-skill" / "references" / "linked_dir").symlink_to(outside_dir)

    monkeypatch.setattr(skills_registry, "bundled", lambda *_: bundled_root)

    support = skills_registry.skill_support_files(skill)
    assert list(support) == [
        "references/recipes.md",
        "references/sub/guide.md",
        "scripts/nested/check.py",
        "scripts/recalc.py",
    ]
    assert support["scripts/recalc.py"] == b"print('recalc')\n"
    assert support["references/recipes.md"] == b"# Recipes\n"

    installed = skills_registry.parse_installed_skill(
        _make_skill_md("demo-skill", "Installed body.")
    )
    assert skills_registry.skill_support_files(installed) == {}

    other_root = tmp_path / "other"
    other_skill = _create_bundled_demo_skill(
        other_root,
        "demo-skill",
        scripts={"recalc.py": b"print('other')\n"},
    )
    assert skills_registry.skill_support_files(other_skill) == {}


async def test_stage_bundled_skill_files_fast_path_fallback_and_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundled_root = tmp_path / "bundled"
    opt_root = tmp_path / "opt-skills"
    staged_root = tmp_path / "tmp-skills"
    monkeypatch.setattr(skills_registry, "bundled", lambda *_: bundled_root)
    monkeypatch.setattr(sandbox_files, "OPT_SKILLS_ROOT", str(opt_root))
    monkeypatch.setattr(sandbox_files, "STAGED_SKILLS_ROOT", str(staged_root))

    empty_skill = _create_bundled_demo_skill(bundled_root, "plain-skill")
    installed_skill = skills_registry.parse_installed_skill(_make_skill_md("custom-skill"))
    sandbox = _SkillStageSandbox()

    try:
        # 1. No support files -> zero sandbox calls.
        assert (
            await sandbox_files.stage_bundled_skill_files(
                sandbox, [empty_skill, installed_skill], timeout=10
            )
            == {}
        )
        assert sandbox.commands == []
        assert sandbox.writes == []

        # 2. Fast path: exact match under /opt/skills/<name> -> 0 uploads, 1 probe command.
        demo = _create_bundled_demo_skill(
            bundled_root,
            "demo-skill",
            scripts={"recalc.py": b"print(1)\n"},
            references={"recipes.md": b"# Recipes\n"},
        )
        opt_demo = opt_root / "demo-skill"
        (opt_demo / "scripts" / "__pycache__").mkdir(parents=True)
        (opt_demo / "references").mkdir(parents=True)
        (opt_demo / "SKILL.md").write_bytes(_make_skill_md("demo-skill"))
        (opt_demo / "scripts" / "recalc.py").write_bytes(b"print(1)\n")
        (opt_demo / "scripts" / "__pycache__" / "recalc.cpython-313.pyc").write_bytes(b"pyc")
        (opt_demo / "references" / "recipes.md").write_bytes(b"# Recipes\n")

        dirs = await sandbox_files.stage_bundled_skill_files(sandbox, [demo], timeout=10)
        assert dirs == {"demo-skill": f"{opt_root}/demo-skill"}
        assert len(sandbox.commands) == 1
        assert sandbox.writes == []

        # 3. Stale or polluted /opt/skills (e.g. host_tools.py leaked) -> fallback upload + chmod.
        (opt_demo / "scripts" / "host_tools.py").write_bytes(b"host_only = True\n")
        sandbox.commands.clear()
        sandbox.writes.clear()

        dirs = await sandbox_files.stage_bundled_skill_files(sandbox, [demo], timeout=10)
        expected_staged = staged_root / "demo-skill"
        assert dirs == {"demo-skill": str(expected_staged)}
        assert not str(expected_staged).startswith("/workspace/files")
        assert not str(expected_staged).startswith("/workspace/artifacts")

        written_paths = [path for path, _, _ in sandbox.writes]
        assert written_paths == [
            f"{expected_staged}/references/recipes.md",
            f"{expected_staged}/scripts/recalc.py",
        ]
        assert (expected_staged / "scripts" / "recalc.py").read_bytes() == b"print(1)\n"
        assert (expected_staged / "references" / "recipes.md").read_bytes() == b"# Recipes\n"
        assert not (expected_staged / "scripts" / "host_tools.py").exists()
        assert ["chmod", "-R", "a-w", str(expected_staged)] in sandbox.commands
        assert (expected_staged / "scripts" / "recalc.py").stat().st_mode & 0o222 == 0
        assert expected_staged.stat().st_mode & 0o222 == 0

        # 4. Second-turn cache hit under /tmp/fleet-skills -> 0 re-uploads, 1 probe command.
        sandbox.commands.clear()
        sandbox.writes.clear()
        dirs = await sandbox_files.stage_bundled_skill_files(sandbox, [demo], timeout=10)
        assert dirs == {"demo-skill": str(expected_staged)}
        assert len(sandbox.commands) == 1
        assert sandbox.writes == []

        # 5. Host update invalidates read-only /tmp/fleet-skills cache and re-stages cleanly.
        (bundled_root / "demo-skill" / "scripts" / "recalc.py").write_bytes(b"print(2)\n")
        sandbox.commands.clear()
        sandbox.writes.clear()
        dirs = await sandbox_files.stage_bundled_skill_files(sandbox, [demo], timeout=10)
        assert dirs == {"demo-skill": str(expected_staged)}
        assert (expected_staged / "scripts" / "recalc.py").read_bytes() == b"print(2)\n"
        assert (expected_staged / "scripts" / "recalc.py").stat().st_mode & 0o222 == 0

        # 6. Writable /tmp/fleet-skills cache entry is rejected and restaged read-only.
        _unlock_tree(expected_staged)
        sandbox.commands.clear()
        sandbox.writes.clear()
        dirs = await sandbox_files.stage_bundled_skill_files(sandbox, [demo], timeout=10)
        assert dirs == {"demo-skill": str(expected_staged)}
        assert sandbox.writes
        assert (expected_staged / "scripts" / "recalc.py").stat().st_mode & 0o222 == 0

        # A partly written Skill never counts as staged.
        _unlock_tree(expected_staged)
        sandbox.write_errors = ("scripts/recalc.py: disk full",)
        with pytest.raises(SandboxStartupError, match="write every file"):
            await sandbox_files.stage_bundled_skill_files(sandbox, [demo], timeout=10)
        sandbox.write_errors = ()
        assert expected_staged.stat().st_mode & 0o222
        dirs = await sandbox_files.stage_bundled_skill_files(sandbox, [demo], timeout=10)
        assert dirs == {"demo-skill": str(expected_staged)}
        assert expected_staged.stat().st_mode & 0o222 == 0

        # 7. Symlinked staging root is rejected before cache hits so all skills stay valid.
        other = _create_bundled_demo_skill(
            bundled_root,
            "other-skill",
            scripts={"helper.py": b"print(9)\n"},
        )
        real_cache = tmp_path / "symlink-cache"
        real_cache.mkdir()
        _unlock_tree(staged_root)
        shutil.move(str(expected_staged), str(real_cache / "demo-skill"))
        shutil.rmtree(staged_root)
        staged_root.symlink_to(real_cache)
        sandbox.commands.clear()
        sandbox.writes.clear()
        dirs = await sandbox_files.stage_bundled_skill_files(sandbox, [demo, other], timeout=10)
        assert dirs == {
            "demo-skill": str(staged_root / "demo-skill"),
            "other-skill": str(staged_root / "other-skill"),
        }
        assert not staged_root.is_symlink() and staged_root.is_dir()
        assert (staged_root / "demo-skill" / "scripts" / "recalc.py").is_file()
        assert (staged_root / "other-skill" / "scripts" / "helper.py").is_file()

        # 8. Stale symlink and stale regular file at staged target are replaced safely.
        _unlock_tree(expected_staged)
        shutil.rmtree(expected_staged)
        outside_dir = tmp_path / "outside-target"
        outside_dir.mkdir()
        canary = outside_dir / "canary.txt"
        canary.write_text("keep", encoding="utf-8")
        expected_staged.symlink_to(outside_dir)
        dirs = await sandbox_files.stage_bundled_skill_files(sandbox, [demo], timeout=10)
        assert dirs == {"demo-skill": str(expected_staged)}
        assert not expected_staged.is_symlink() and expected_staged.is_dir()
        assert canary.read_text(encoding="utf-8") == "keep"
        assert (expected_staged / "scripts" / "recalc.py").read_bytes() == b"print(2)\n"

        _unlock_tree(expected_staged)
        shutil.rmtree(expected_staged)
        expected_staged.write_text("stale file", encoding="utf-8")
        dirs = await sandbox_files.stage_bundled_skill_files(sandbox, [demo], timeout=10)
        assert dirs == {"demo-skill": str(expected_staged)}
        assert expected_staged.is_dir()
        assert (expected_staged / "scripts" / "recalc.py").read_bytes() == b"print(2)\n"
    finally:
        _unlock_tree(staged_root)
        _unlock_tree(opt_root)


SKILLS_DIR = PROJECT_ROOT / "skills"


def _load_script(skill_name: str, script_name: str):
    path = SKILLS_DIR / skill_name / "scripts" / script_name
    return _load_module(path.stem, path)


def test_tabular_audit_dirty_invoices_and_conservation() -> None:
    mod = _load_script("data-analysis", "tabular_audit.py")
    csv_text = (
        "invoice_id,region,status,amount_eur\n"
        "INV-101,EU ,paid, 120.50 \n"
        "INV-102, US,paid,€85.00\n"
        "INV-103,EU,paid,64.50\n"
        "INV-104,APAC,paid,210.00\n"
        "INV-105,,paid,45.00\n"
        "INV-106,US,void,30.00\n"
        "INV-107,EU,refunded,19.00\n"
        "INV-108,APAC,paid,N/A\n"
        "INV-109,US,paid,115.00\n"
    )
    df = pd.read_csv(io.StringIO(csv_text))
    profile = mod.profile_table(df)
    assert profile["row_count"] == 9
    assert profile["column_count"] == 4
    assert profile["columns"]["region"]["null_count"] == 1

    df["region_clean"] = df["region"].astype("string").str.strip()
    df["status_clean"] = df["status"].astype("string").str.strip().str.lower()
    df["amount_num"], invalid_amt = mod.clean_numeric(df["amount_eur"])
    assert int(invalid_amt.sum()) == 1

    void_or_refund = (~invalid_amt) & df["status_clean"].isin(["void", "refunded"])
    missing_region = (
        (~invalid_amt)
        & (~void_or_refund)
        & (df["region_clean"].isna() | (df["region_clean"] == ""))
    )
    included = (~invalid_amt) & (~void_or_refund) & (~missing_region)

    audit = mod.reconcile_partition(
        df,
        included,
        "amount_num",
        {
            "void_or_refunded": void_or_refund,
            "missing_region": missing_region,
            "invalid_amount": invalid_amt,
        },
    )
    assert audit["reconciled"] is True
    assert audit["source_rows"] == 9
    assert audit["included_rows"] == 5
    assert audit["excluded_rows"] == {
        "void_or_refunded": 2,
        "missing_region": 1,
        "invalid_amount": 1,
    }
    assert math.isclose(audit["source_valid_total"], 689.0, abs_tol=1e-6)
    totals = df.loc[included].groupby("region_clean")["amount_num"].sum().to_dict()
    assert totals == {"APAC": 210.0, "EU": 185.0, "US": 200.0}


def test_verify_chart_png_nonblank_and_blank_detection(tmp_path: Path) -> None:
    mod = _load_script("chart-visualization", "verify_chart.py")
    mod.apply_clean_style()
    import matplotlib.pyplot as plt

    fig, ax = plt.subplots(figsize=(4, 3), layout="constrained")
    ax.bar(["auth", "billing"], [18, 34])
    png_path = tmp_path / "latency.png"
    fig.savefig(png_path, dpi=150)
    plt.close(fig)

    ok = mod.verify_png(png_path, min_size=100)
    assert ok["valid"] is True
    assert ok["nonblank"] is True
    assert ok["width"] >= 100 and ok["height"] >= 100

    blank_path = tmp_path / "blank.png"
    Image.new("RGB", (200, 200), "white").save(blank_path)
    blank = mod.verify_png(blank_path, min_size=100)
    assert blank["valid"] is False
    assert blank["nonblank"] is False

    tiny_path = tmp_path / "tiny.png"
    tiny = Image.new("RGB", (40, 40), "white")
    tiny.putpixel((0, 0), (0, 0, 0))
    tiny.save(tiny_path)
    assert mod.verify_png(tiny_path, min_size=100)["valid"] is False


def test_stats_tools_welch_valid_and_invalid_cases() -> None:
    mod = _load_script("scientific-computing", "stats_tools.py")
    control = [142.5, 138.0, 145.2, 140.8, 144.1, 139.4, 141.7, 143.6, 137.9, 146.0]
    treatment = [129.8, 130.4, 129.2, 130.9, 129.5, 130.1, 130.6, 129.9, np.nan, np.nan]

    res = mod.welch_ttest_guarded(control, treatment, alpha=0.05)
    ref = stats.ttest_ind(control, [v for v in treatment if not np.isnan(v)], equal_var=False)
    assert res["valid"] is True
    assert res["control_n"] == 10
    assert res["treatment_n"] == 8
    assert res["dropped_nan_count"] == 2
    assert math.isclose(res["t"], 12.74, abs_tol=0.01)
    assert math.isclose(res["df"], 9.87, abs_tol=0.01)
    assert math.isclose(res["p"], float(ref.pvalue), rel_tol=1e-9)
    assert res["significant"] is True

    # Insufficient sample size (n < 2)
    too_small = mod.welch_ttest_guarded([10.2, np.nan], [8.4, 9.1])
    assert too_small["valid"] is False
    assert too_small["control_n"] == 1
    assert too_small["treatment_n"] == 2
    assert too_small["p"] is None
    assert too_small["reason"] == "insufficient_sample_size"

    # Zero variance refusal
    zero_var = mod.welch_ttest_guarded([12.0, 12.0, 12.0, 12.0], [12.0, 12.0, 12.0, np.nan])
    assert zero_var["valid"] is False
    assert zero_var["control_n"] == 4
    assert zero_var["treatment_n"] == 3
    assert zero_var["reason_zero_variance"] is True
    assert zero_var["p"] is None

    # Non-finite (+/-inf) refusal
    inf_res = mod.welch_ttest_guarded([1.0, 2.0, float("inf")], [3.0, 4.0, 5.0])
    assert inf_res["valid"] is False
    assert inf_res["p"] is None


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_fixtures():
    return _load_module(
        "fleet_eval_fixtures_office_test", PROJECT_ROOT / "eval_datasets/fixtures.py"
    )


def _build_depot_pdf_bytes() -> bytes:
    """Build a synthetic 3-page PDF matching `bundled_skill_cases._pdf()`."""
    from matplotlib.backends.backend_pdf import PdfPages
    from matplotlib.figure import Figure
    from PIL import ImageFont

    stream = io.BytesIO()
    with PdfPages(stream) as pdf:
        page = Figure(figsize=(4, 3))
        page.text(0.1, 0.8, "North depot shipped 42 crates.")
        pdf.savefig(page)

        scan = Figure(figsize=(4, 3))
        image = Image.new("L", (700, 140), "white")
        ImageDraw.Draw(image).text(
            (18, 40), "Seal code: VA74", font=ImageFont.load_default(size=50), fill=0
        )
        scan.subplots().imshow(image, cmap="gray", vmin=0, vmax=255)
        scan.axes[0].set_axis_off()
        pdf.savefig(scan)

        illustration = Figure(figsize=(4, 3))
        illustration.subplots().imshow([[0, 1], [1, 0]], cmap="gray")
        illustration.axes[0].set_axis_off()
        pdf.savefig(illustration)
    return stream.getvalue()


def test_pdf_tools_assemble_and_verify_rotation(tmp_path):
    pypdf = pytest.importorskip("pypdf")
    pdf_tools = _load_script("pdf", "pdf_tools.py")

    depot_path = tmp_path / "depot.pdf"
    depot_path.write_bytes(_build_depot_pdf_bytes())

    appendix = tmp_path / "appendix.pdf"
    report = pdf_tools.assemble_pdf([(depot_path, 3, 90), (depot_path, 1, 0)], appendix)
    assert report["verified"] is True
    assert report["source_pages"] == [3, 1]
    assert report["pages"][0]["output_rotation"] == 90
    assert report["pages"][0]["rotation_ok"] is True
    if shutil.which("pdftoppm") is not None:
        assert report["pages"][0]["visual_ok"] is True
        assert report["pages"][1]["visual_ok"] is True

    reader = pypdf.PdfReader(str(appendix))
    assert len(reader.pages) == 2
    assert reader.pages[0].rotation % 360 == 90
    assert "42 crates" in (reader.pages[1].extract_text() or "")


def test_audit_workbook_hidden_merged_missing_cache_and_off_by_one_sum(tmp_path):
    audit_mod = _load_script("xlsx", "audit_workbook.py")
    fixtures = _load_fixtures()

    # 1. Off-by-one SUM(A2:A2) in A4 omitting hidden A3=8 (matching catalog_skill_cases ledger).
    off_by_one_bytes = fixtures._build_xlsx(
        [
            fixtures.SheetSpec(
                name="Detail",
                rows=(
                    ("Amount",),
                    (12,),
                    (8,),
                    (fixtures.FormulaCell("=SUM(A2:A2)", cached=None),),
                ),
                hidden_rows=(3,),
                merged_ranges=("B1:C1",),
            ),
            fixtures.SheetSpec(name="Summary", rows=((20,),)),
        ]
    )
    ledger_path = tmp_path / "ledger.xlsx"
    ledger_path.write_bytes(off_by_one_bytes)

    report = audit_mod.audit_workbook(ledger_path)
    detail = report["sheets"]["Detail"]
    assert detail["hidden_rows"] == [3]
    assert detail["merged_ranges"] == ["B1:C1"]
    assert report["missing_cache_cells"] == ["Detail!A4"]
    assert len(detail["formulas"]) == 1
    omission = detail["formulas"][0]["suspected_range_omission"]
    assert omission == {
        "range": "A2:A2",
        "omitted_cells": ["A3"],
        "range_sum": 12,
        "full_sum": 20,
        "suggested_range": "A2:A3",
    }
    assert detail["numeric_column_summaries"]["A"]["all_rows_sum"] == 20
    assert detail["numeric_column_summaries"]["A"]["visible_rows_sum"] == 12

    # 2. Cross-sheet + merged + hidden rows fixture (`budget_west.xlsx`).
    budget_path = tmp_path / "budget_west.xlsx"
    budget_path.write_bytes(fixtures._fixture_xls_merged_crosssheet()["files"]["budget_west.xlsx"])
    budget_report = audit_mod.audit_workbook(budget_path)
    assert budget_report["sheets"]["Ops"]["hidden_rows"] == [5]
    assert budget_report["sheets"]["Ops"]["merged_ranges"] == ["A1:C1"]
    assert budget_report["sheets"]["Ops"]["numeric_column_summaries"]["B"]["all_rows_sum"] == 615
    assert (
        budget_report["sheets"]["Ops"]["numeric_column_summaries"]["B"]["visible_rows_sum"] == 500
    )
    assert budget_report["sheets"]["Executive"]["cross_sheet_refs"] == [
        {"cell": "B2", "formula": "=Ops!B7", "targets": ["Ops!B7"]}
    ]
    assert budget_report["sheets"]["Executive"]["formulas"][0]["cached_value"] == 500
    assert budget_report["missing_cache_cells"] == ["Ops!B7"]

    # 3. Verify CLI JSON output.
    proc = subprocess.run(
        [
            sys.executable,
            str(SKILLS_DIR / "xlsx/scripts/audit_workbook.py"),
            str(ledger_path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    cli_report = json.loads(proc.stdout)
    assert cli_report["missing_cache_cells"] == ["Detail!A4"]


def test_docx_tools_roundtrip_with_python_docx(tmp_path):
    docx = pytest.importorskip("docx")
    docx_tools = _load_script("docx", "docx_tools.py")

    src = tmp_path / "status.docx"
    dst = tmp_path / "status-final.docx"
    doc = docx.Document()
    doc.add_heading("Depot operations", level=1)
    para = doc.add_paragraph()
    para.add_run("Confirmed intake: ")
    para.add_run("40").bold = True
    para.add_run(" crates").italic = True
    doc.add_table(rows=1, cols=1).cell(0, 0).text = "Ticket OPS-14"
    doc.save(str(src))

    inspected = docx_tools.inspect_docx(src)
    assert inspected["paragraph_count"] == 2
    assert inspected["table_count"] == 1
    assert inspected["paragraphs"][0]["style"] == "Heading 1"

    summary = docx_tools.replace_run_text(src, dst, {"40 crates": "41 crates"})
    assert summary["replacements_applied"] == 1

    reopened = docx.Document(str(dst))
    runs = reopened.paragraphs[1].runs
    assert reopened.paragraphs[0].text == "Depot operations"
    assert reopened.paragraphs[0].style.name == "Heading 1"
    assert reopened.paragraphs[1].text == "Confirmed intake: 41 crates"
    assert any("41" in r.text and r.bold for r in runs)
    assert any("crates" in r.text and r.italic for r in runs)
    assert reopened.tables[0].cell(0, 0).text == "Ticket OPS-14"


def test_pptx_tools_chart_edit_preserves_order_caption_and_appendix(tmp_path):
    pptx = pytest.importorskip("pptx")
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE
    from pptx.util import Inches

    pptx_tools = _load_script("pptx", "pptx_tools.py")

    src = tmp_path / "throughput.pptx"
    dst = tmp_path / "throughput-final.pptx"

    deck = pptx.Presentation()
    slide0 = deck.slides.add_slide(deck.slide_layouts[5])
    slide0.shapes.title.text = "Depot throughput"
    chart_data = CategoryChartData()
    chart_data.categories = ["Shipped", "Received"]
    chart_data.add_series("Crates", [42, 38])
    slide0.shapes.add_chart(
        XL_CHART_TYPE.COLUMN_CLUSTERED,
        Inches(1),
        Inches(1.5),
        Inches(7),
        Inches(4),
        chart_data,
    )
    slide0.shapes.add_textbox(
        Inches(1), Inches(6), Inches(7), Inches(0.5)
    ).text = "Source: depot log, section 2"
    deck.slides.add_slide(deck.slide_layouts[5]).shapes.title.text = "Appendix F17"
    deck.save(str(src))

    inspected = pptx_tools.inspect_pptx(src)
    assert inspected["slide_count"] == 2
    assert inspected["slides"][0]["charts"][0]["categories"] == ["Shipped", "Received"]

    result = pptx_tools.update_chart_series(src, dst, 0, {"Crates": {"Received": 40}})
    assert result["categories"] == ["Shipped", "Received"]
    assert result["series"] == [{"name": "Crates", "values": [42, 40]}]

    reopened = pptx.Presentation(str(dst))
    assert len(reopened.slides) == 2
    charts = [shape.chart for shape in reopened.slides[0].shapes if shape.has_chart]
    assert len(charts) == 1
    assert [c.label for c in charts[0].plots[0].categories] == ["Shipped", "Received"]
    assert list(charts[0].series[0].values) == [42, 40]
    slide0_text = " ".join(s.text for s in reopened.slides[0].shapes if s.has_text_frame)
    slide1_text = " ".join(s.text for s in reopened.slides[1].shapes if s.has_text_frame)
    assert "depot log, section 2" in slide0_text
    assert slide1_text == "Appendix F17"


def _chart(eu: int, us: int) -> bytes:
    """A bar chart where one SVG unit is one EUR."""
    return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 220 200">
      <path d="M 40 20 V 160 H 200" stroke="black" fill="none"/>
      <rect x="65" y="{160 - eu}" width="35" height="{eu}"/>
      <rect x="135" y="{160 - us}" width="35" height="{us}"/>
      <text x="72" y="178">EU</text><text x="144" y="178">US</text>
    </svg>""".encode()


@pytest.mark.parametrize(
    ("eu", "us", "label", "viewbox", "us_width", "passed"),
    [
        (120, 80, b"EU", b"220 200", b"35", True),
        (80, 120, b"EU", b"220 200", b"35", False),
        (120, 80, b"AP", b"220 200", b"35", False),
        (120, 80, b"EU", b"1 1", b"35", False),
        (120, 80, b"EU", b"220 200", b"0", False),
    ],
)
def test_canonical_metric_checks_chart_geometry_and_axis_labels(
    eu, us, label, viewbox, us_width, passed
):
    svg = (
        _chart(eu, us)
        .replace(b">EU</text>", b">" + label + b"</text>")
        .replace(b'viewBox="0 0 220 200"', b'viewBox="0 0 ' + viewbox + b'"')
        .replace(b'width="35" height="80"', b'width="' + us_width + b'" height="80"')
    )
    path = "artifacts/revenue.svg"
    verifier = {
        "type": "artifact",
        "artifacts": {
            path: {
                "svg_bars": {
                    "baseline": 160,
                    "units_per_value": 1,
                    "bars": {"EU": {"x": 65, "value": 120}, "US": {"x": 135, "value": 80}},
                }
            }
        },
    }
    score = rlm_metric(dspy.Example(verifier=verifier), dspy.Prediction(artifacts={path: svg}))
    assert score.outcome.passed is passed
    assert score.score == float(passed)


def test_project_fixture_split_and_evidence():
    fixtures = run_path(
        str(Path(__file__).resolve().parents[1] / "scripts/diagnostics/project_cases.py")
    )
    cases = dict(fixtures["cases"]())
    assert {k for k, c in cases.items() if c["split"] == "holdout"} == {"multi", "clutter"}
    assert [fixtures["truth"](c)["total"] for c in cases.values()] == [
        35,
        39,
        32,
        54,
        37,
        31,
        12502500,
        59,
        81,
        29,
    ]
    for case in cases.values():
        review = dict(
            fixtures["truth"](case),
            fresh_calculation=True,
            supported_attribution=True,
            complete=True,
            independent_recheck=True,
            unsupported_claims=[],
        )
        assert not fixtures["score"](case, review)["grounding_failures"]
        review["unsupported_claims"] = ["inferred unread subtotal"]
        assert fixtures["score"](case, review)["grounding_failures"] == ["unsupported_claims"]


def test_project_live_resume_keeps_interrupted_attempts(monkeypatch, tmp_path):
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    pilot = run_path(str(scripts / "project_reuse_cases.py"))

    def args(output, **kwargs):
        values = {
            "input_price": None,
            "output_price": None,
            "method": None,
            "study": False,
            "smoke": False,
            "family": ["ledger"],
            "repeats": 2,
            "seed": 0,
            "review": None,
            "resume": None,
            "live": False,
            "output": output,
        }
        return SimpleNamespace(**{**values, **kwargs})

    report = pilot["run"](args(tmp_path / "schedule.json"))
    report.update(live=True)
    report["rows"][0]["verdict"] = "running"
    saved = tmp_path / "stopped.json"
    saved.write_text(json.dumps(report))
    resumed = pilot["run"](args(tmp_path / "resumed.json", resume=saved, family=["inventory"]))
    assert resumed["families"] == {"ledger": resumed["summary"]}
    assert resumed["rows"][0]["verdict"] == "execution_failure"
    assert resumed["rows"][0]["error"] == "Interrupted"
    assert resumed["rows"][1]["verdict"] == "scheduled"
    assert resumed["resumed_from"] == [str(saved)]

    report["rows"][0]["halt"] = "overwrite"
    saved.write_text(json.dumps(report))
    with pytest.raises(ValueError, match="cannot be resumed"):
        pilot["run"](args(tmp_path / "halted.json", resume=saved))

    saved.write_text(json.dumps(dict(report, program_sha256="other")))
    with pytest.raises(ValueError, match="same program"):
        pilot["run"](args(tmp_path / "other.json", resume=saved))


@pytest.mark.parametrize(
    ("error_type", "done", "halt"),
    [
        ("AdapterParseError", True, None),
        ("TimeoutError", True, "infrastructure"),
        ("AdapterParseError", False, "infrastructure"),
    ],
)
async def test_project_failed_stream(monkeypatch, error_type, done, halt):
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    pilot = run_path(str(scripts / "project_reuse_cases.py"))
    row = {"arm": "A", "attempt": "test", "variant": "test", "files": [], "question": "question"}
    turn = SimpleNamespace(name="fleet.turn", parent_id=None, attributes={"error.type": error_type})
    root = SimpleNamespace(
        name="fleet.rlm.run",
        parent_id="turn",
        span_id="root",
        attributes={"fleet.depth": 0, "fleet.run_id": "run"},
        start_time_ns=1,
        end_time_ns=2,
    )
    trace = SimpleNamespace(
        info=SimpleNamespace(
            tags={"fleet.run_id": "run", "fleet.error.stage": "rlm"},
            trace_metadata={"mlflow.trace.session": "session"},
            token_usage={"input_tokens": 1, "output_tokens": 1},
        ),
        data=SimpleNamespace(spans=[turn, root]),
    )
    parts = [
        {
            "type": "data-turn-details",
            "data": {"completion": "failed", "trace_url": "traceId=tr-" + "a" * 32},
        },
        {"type": "data-run-activity", "data": {"kind": "model", "id": "m", "cached": False}},
    ]
    messages = [
        *pilot["chat_payload"]("question")["messages"],
        {"role": "assistant", "id": "run", "parts": parts},
    ]

    class FakePilot(pilot["Pilot"]):
        async def call(self, method, path, **kwargs):
            return SimpleNamespace(
                json=lambda: messages if path.endswith("/messages") else {"id": "project"}
            )

        async def session(self, label, project_id):
            return "session"

        async def heads(self, project_id):
            return []

        async def post(self, *args, **kwargs):
            text = 'data: {"type":"error","errorText":"failed"}\n\n'
            return SimpleNamespace(is_success=True, text=text + ("data: [DONE]" if done else ""))

    runner = FakePilot(None, SimpleNamespace(get_trace=lambda _: trace))
    runner.client = runner
    await runner.follow_up(row)
    assert row["verdict"] == "execution_failure"
    assert pilot["blocking"](row) == halt


@pytest.mark.parametrize("settles", [True, False])
async def test_project_usage_waits_for_trace_ownership(monkeypatch, settles):
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    pilot = run_path(str(scripts / "project_reuse_cases.py"))

    async def no_wait(_):
        return None

    monkeypatch.setattr(pilot["asyncio"], "sleep", no_wait)
    root = SimpleNamespace(
        name="fleet.rlm.run",
        parent_id="turn",
        span_id="root",
        attributes={"fleet.depth": 0, "fleet.run_id": "run"},
        start_time_ns=1,
        end_time_ns=2,
    )

    def trace(session):
        return SimpleNamespace(
            info=SimpleNamespace(
                tags={"fleet.run_id": "run"},
                trace_metadata={"mlflow.trace.session": session} if session else {},
                token_usage={"input_tokens": 3, "output_tokens": 2},
            ),
            data=SimpleNamespace(spans=[root]),
        )

    # Async export can expose the spans before the session metadata.
    reads = iter([trace(None), trace("session" if settles else "other")] + [trace("other")] * 8)
    runner = pilot["Pilot"](None, SimpleNamespace(get_trace=lambda _: next(reads)))
    row = {"trace_id": "tr-1", "run_id": "run", "session_id": "session"}
    if settles:
        usage = await runner.usage(row)
        assert usage["input_tokens"] == 3
        assert row["trace_verified"] is True
    else:
        with pytest.raises(ValueError, match="does not belong"):
            await runner.usage(row)
        assert "trace_verified" not in row


@pytest.fixture
def migration(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import daytona_migration_cases

    return daytona_migration_cases


@pytest.mark.parametrize("admin_token", [SecretStr("admin"), None])
async def test_migration_keeps_setup_and_cleanup_failures(
    migration, monkeypatch, tmp_path, admin_token
):
    from contextlib import nullcontext

    import httpx

    def reply(request):
        if request.url.path == "/api/settings":
            is_admin = request.headers.get("Authorization") == "Bearer admin"
            return httpx.Response(
                200,
                json={
                    "effective": dict.fromkeys(
                        (
                            "llm_model",
                            "sub_llm_model",
                            "decision_model",
                            "rlm_max_iters",
                            "rlm_max_llm_calls",
                            "rlm_max_depth",
                            "rlm_max_output_chars",
                        ),
                        1,
                    ),
                    "status": {"mlflow_experiment": "test"} if is_admin else None,
                },
            )
        if request.url.path == "/api/projects":
            return httpx.Response(201, json={"id": "project-1"})
        if request.url.path == "/api/sessions":
            if b"reconciliation" in request.content:
                return httpx.Response(503)
            return httpx.Response(201, json={"id": "created"})
        return httpx.Response(500)

    client = httpx.AsyncClient(base_url="http://test", transport=httpx.MockTransport(reply))
    monkeypatch.setattr(migration.httpx, "AsyncClient", lambda **_: client)
    monkeypatch.setattr(
        migration,
        "Settings",
        lambda: SimpleNamespace(
            mlflow_tracking_uri="test", api_bearer_token=None, provider_admin_token=admin_token
        ),
    )
    monkeypatch.setattr(migration, "make_daytona_client", lambda _: nullcontext())
    monkeypatch.setattr(migration.mlflow, "set_tracking_uri", lambda _: None)
    tracker = Mock()
    tracker.get_experiment_by_name.return_value.experiment_id = "1"
    monkeypatch.setattr(migration.mlflow, "MlflowClient", lambda: tracker)
    if admin_token is None:
        with pytest.raises(ValueError, match="FLEET_PROVIDER_ADMIN_TOKEN"):
            await migration.run_daytona_migration("http://test", tmp_path, 1)
        return
    assert not await migration.run_daytona_migration("http://test", tmp_path, 1)
    report = json.loads((tmp_path / "daytona-v2.json").read_text())
    assert report["complete"] is True
    first, second = report["rows"]
    assert first["error"] and first["cleanup_error"] and first["cleanup_http"] == 500
    assert second["error"].startswith("Session creation") and second["cleanup_http"] is None
    assert not first["passed"] and not second["passed"]


async def _install(store: OfflineStore, content: bytes) -> None:
    await store.install_skill(None, skills_registry.parse_installed_skill(content).name, content)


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
    registry = SkillRegistry.load(PROJECT_ROOT / "skills")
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
        monkeypatch.setattr(sessions, "get_session_prior_turns", prior_spy)
    sandbox = LocalSandbox(tmp_path)
    sandbox.upload_file = AsyncMock()  # The next turn restores this one's files.
    monkeypatch.setattr(sandbox, "download_file", offline.pull)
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
