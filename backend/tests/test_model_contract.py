"""Golden copies of the text and state Fleet binds to a model.

Saved programs, Skill calibrations and stored evaluations depend on these exact bytes. After an
intended change, rerun this module with FLEET_UPDATE_GOLDEN=1 and review the diff.
"""

import asyncio
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID

import dspy
import pytest
from dspy.utils.dummies import DummyLM
from pydantic import SecretStr, TypeAdapter
from support.sandbox import LocalSandbox

from fleet_rlm import memory, rlm, skills, tools
from fleet_rlm.activity import RunActivity
from fleet_rlm.agent import Workspace, WorkspaceInputs, run_workspace_task
from fleet_rlm.evals import judge
from fleet_rlm.http.turn.project_files import ProjectFiles
from fleet_rlm.http.turn.workspace import session_tools
from fleet_rlm.interpreter import make_interpreter_factory
from fleet_rlm.optimize.cases import AgentCases

RUN_ID = "11111111-1111-1111-1111-111111111111"


@pytest.fixture
def registry():
    """Bundled Skills with short bodies, so editing one does not change these files."""
    bundled = skills.SkillRegistry.load(skills.bundled_skills_dir())
    return skills.SkillRegistry(
        tuple(replace(skill, body=f"Follow {skill.name}.") for skill in bundled.skills)
    )


@pytest.fixture
def web_settings(settings):
    return settings.model_copy(update={"tavily_api_key": SecretStr("offline")})


@pytest.fixture
def selection(web_settings, registry):
    """Only web-research, pinned. With no other Skill to choose, the router model never runs."""
    pinned = tuple(skill for skill in registry.skills if skill.name == "web-research")
    return skills.select_skills(
        web_settings, skills.SkillRegistry(pinned), "Compare", ["web-research"]
    )


async def _unused(*_args, **_kwargs):
    pytest.fail("A golden test called a host tool")


def _session_and_project_tools() -> list[dspy.Tool]:
    history = [{"user_run_id": RUN_ID}]
    files = ProjectFiles(None, None, None, None, 1)  # type: ignore[arg-type]
    return [*session_tools(None, UUID(RUN_ID), None, history, None, 1), *files.tools()]


@pytest.mark.parametrize("ready", [False, True], ids=["chat", "optimizer"])
async def test_turn_messages(web_settings, registry, selection, tmp_path, golden, ready):
    """A project turn with every input and host tool, then the child RLM it starts.

    Chat builds the program for each turn. The optimizer binds the turn's tools to a ready one.
    """
    root = DummyLM(
        [
            {"plan": "Read the inputs", "code": "print(task, files_manifest)"},
            {
                "plan": "Delegate",
                "code": (
                    "import dspy\n"
                    "r = dspy.RLM('task -> answer')(task='Add 2 and 5')\n"
                    "print(r.answer)"
                ),
            },
            {"plan": "Finish", "code": "SUBMIT(r.answer, [])"},
        ]
    )
    child = DummyLM(
        [
            {"plan": "Check", "code": "print(llm_query('Is 2 + 5 = 7?'))"},
            {"text": "yes"},
            {"plan": "Finish", "code": "SUBMIT(str(2 + 5))"},
        ]
    )
    workspace = Workspace(
        web_settings,
        inputs=WorkspaceInputs(
            task="Compare the two files.",
            files_manifest=[
                {"path": "/workspace/files/a.csv", "kind": "input"},
                {
                    "file_id": RUN_ID,
                    "project_path": "sources/b.csv",
                    "revision": 3,
                    "freshness": "source",
                },
            ],
            memories=["Amounts are in euros."],
            prior_turns=[{"user": "Hello", "assistant": "Hi", "user_run_id": RUN_ID}],
            project_instructions="Answer in one sentence.",
        ),
        run_id="root",
        interpreter_factory=make_interpreter_factory(
            LocalSandbox(tmp_path), web_settings, asyncio.get_running_loop()
        ),
        emit=AsyncMock(),
        root_lm=root,
        sub_lm=child,
        selection=selection,
        skill_dirs={"web-research": "/workspace/skills/web-research"},
        host_tools=skills.load_host_tools(registry, selection, web_settings),
        session_tools=[
            *_session_and_project_tools(),
            *skills.skill_read_tools(registry, web_settings, RunActivity()),
        ],
        program=AgentCases(web_settings, child, {}, _unused).rlm if ready else None,
    )
    result = await run_workspace_task(workspace)

    assert result.answer == "7"
    golden(
        "turn_messages",
        {
            "root": root.history[-1]["messages"],
            "child": child.history[-1]["messages"],
            "llm_query": child.history[1]["messages"],
        },
    )


def test_program_state(settings, golden):
    """A fresh program, a state the optimizer saves, and the program that state loads into."""

    def lookup(query: str) -> str:
        """Look up one reference record."""
        return query

    lm = DummyLM([])
    fresh = rlm.build_program(settings, [dspy.Tool(lookup)], sub_lm=lm)
    saved = rlm.build_program(settings, [], sub_lm=lm).dump_state()
    action = saved["generate_action"]["signature"]
    action["instructions"] = "Prefer primary sources.\n" + action["instructions"]
    loaded = rlm.build_program(settings, [dspy.Tool(lookup)], sub_lm=lm, optimized_state=saved)
    golden(
        "program_state",
        {"fresh": fresh.dump_state(), "saved": saved, "loaded": loaded.dump_state()},
    )


def _signature(signature: type[dspy.Signature]) -> dict:
    return {
        "instructions": signature.instructions,
        "fields": {
            name: {
                "desc": field.json_schema_extra["desc"],
                "type": TypeAdapter(field.annotation).json_schema(),
                "criteria": getattr(field.annotation, "criteria", dict)(),
            }
            for name, field in signature.fields.items()
        },
    }


def test_decision_and_judge_signatures(golden):
    skill = skills.SkillDefinition("table", "Analyze tabular data", "", Path("table/SKILL.md"))
    golden(
        "signatures",
        {
            "memory_gate": _signature(memory.MemoryGate),
            "distill_memory": _signature(memory.DistillMemory),
            "procedure_scope": _signature(memory.ProcedureScopeGate),
            "refine_turn": _signature(memory.RefineTurn),
            "rubric_judge": _signature(judge._RubricJudge),
            "skill_router": _signature(skills.route._skill_predictor([skill], {}).signature),
        },
    )


def test_skill_routing(registry, settings, golden):
    """Calibrations store these digests, and a changed one silently falls back to the default."""
    task = skills.format_selector_task(
        "Summarize the sheet",
        [{"user": "Hello", "assistant": "Hi"}],
        settings=settings,
        files=[{"path": "files/rows.csv", "kind": "input"}],
        pins=["pdf"],
        project=True,
    )
    digests = {skill.name: skills.route._criteria_digest(skill) for skill in registry.skills}
    golden("skill_routing", {"task": task, "digests": digests})


async def test_host_tools(web_settings, registry, selection, golden):
    host = skills.load_host_tools(registry, selection, web_settings)
    groups = {
        "skills": skills.skill_read_tools(registry, web_settings, RunActivity()),
        "web": tools.bind(tuple(host), host),
        "session": _session_and_project_tools(),
    }
    golden(
        "host_tools",
        {
            group: [{"name": tool.name, "desc": tool.desc, "args": tool.args} for tool in members]
            for group, members in groups.items()
        },
    )
