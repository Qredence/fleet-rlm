"""Compatibility checks for clients, saved programs, model prompts and guest code."""

from __future__ import annotations

import ast
import asyncio
import importlib
import json
import sys
from dataclasses import replace
from functools import partial
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID

import dspy
import pytest
from dspy.utils import DummyLM
from pydantic import SecretStr, TypeAdapter
from support.models import PromptCapture
from support.sandbox import LocalSandbox

from fleet_rlm import api, resources
from fleet_rlm.memory import module as memory
from fleet_rlm.optimize import judge
from fleet_rlm.optimize.cases import AgentCases
from fleet_rlm.resources import PACKAGE_ROOT
from fleet_rlm.rlm import module as rlm_module
from fleet_rlm.rlm import tools
from fleet_rlm.rlm.agent import Workspace, WorkspaceInputs, run_workspace_task
from fleet_rlm.rlm.module import build_program, scoped_program
from fleet_rlm.sandbox.interpreter import make_interpreter_factory
from fleet_rlm.skills import registry as skills_registry
from fleet_rlm.skills import router
from fleet_rlm.turn import sse as ui_stream
from fleet_rlm.turn.callbacks import RunActivity
from fleet_rlm.turn.project_tools import ProjectFiles
from fleet_rlm.turn.workspace import session_tools

LABELS = frozenset({"title", "description"})

LIMITS = frozenset(
    [
        "minLength",
        "maxLength",
        "pattern",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
    ]
)


def _shape(node, schemas, ignore=LABELS):
    """Reduce a schema to field names and types, so renaming a model is not a contract change."""
    shape = partial(_shape, schemas=schemas, ignore=ignore)
    if ref := node.get("$ref"):
        return shape(schemas[ref.rpartition("/")[2]])
    if options := node.get("anyOf") or node.get("oneOf"):
        shapes = [shape(option) for option in options]
        return " | ".join(shapes) if all(isinstance(s, str) for s in shapes) else {"any": shapes}
    if fields := node.get("properties"):
        required = node.get("required", ())
        closed = {"other fields": "rejected"} if node.get("additionalProperties") is False else {}
        return {
            name if name in required else f"{name}?": shape(field) for name, field in fields.items()
        } | closed
    if "items" in node:
        return [shape(node["items"])]
    leaf = {key: value for key, value in node.items() if key not in ignore}
    if isinstance(extra := leaf.get("additionalProperties"), dict):
        leaf["additionalProperties"] = shape(extra)
    if set(leaf) <= {"type", "format"}:
        return ":".join(leaf.values()) or "any"
    return leaf


def _operation(operation, schemas):
    accepted = partial(_shape, schemas=schemas, ignore=LABELS | LIMITS)
    body = operation.get("requestBody", {})
    return {
        "authenticated": "security" in operation,
        "parameters": {
            f"{item['in']} {item['name']}{'' if item['required'] else '?'}": accepted(
                item["schema"]
            )
            for item in operation.get("parameters", [])
        },
        "body": {
            f"{media}{'' if body.get('required') else '?'}": accepted(content["schema"])
            for media, content in body.get("content", {}).items()
        },
        # Validation error bodies may change. Every other response may not.
        "responses": {
            status: None
            if status == "422"
            else {
                media: _shape(content.get("schema", {}), schemas)
                for media, content in response.get("content", {}).items()
            }
            for status, response in operation["responses"].items()
        },
    }


def test_api_contract(golden):
    schema = api.app.openapi()
    schemas = schema["components"]["schemas"]
    golden(
        "api",
        {
            f"{method.upper()} {path}": _operation(operation, schemas)
            for path, operations in sorted(schema["paths"].items())
            for method, operation in sorted(operations.items())
        },
    )


RUN_ID = "11111111-1111-1111-1111-111111111111"


@pytest.fixture
def registry():
    """Bundled Skills with short bodies, so editing one does not change these files."""
    bundled = skills_registry.SkillRegistry.load(skills_registry.bundled_skills_dir())
    return skills_registry.SkillRegistry(
        tuple(replace(skill, body=f"Follow {skill.name}.") for skill in bundled.skills)
    )


@pytest.fixture
def web_settings(settings):
    return settings.model_copy(update={"tavily_api_key": SecretStr("offline")})


@pytest.fixture
def selection(web_settings, registry):
    """Only web-research, pinned. With no other Skill to choose, the router model never runs."""
    pinned = tuple(skill for skill in registry.skills if skill.name == "web-research")
    return router.select_skills(
        web_settings, skills_registry.SkillRegistry(pinned), "Compare", ["web-research"]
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
    root_capture = PromptCapture()
    child_capture = PromptCapture()
    root.callbacks.append(root_capture)
    child.callbacks.append(child_capture)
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
        host_tools=router.load_host_tools(registry, selection, web_settings),
        session_tools=[
            *_session_and_project_tools(),
            *skills_registry.skill_read_tools(registry, web_settings, RunActivity()),
        ],
        program=AgentCases(web_settings, child, {}, _unused).rlm if ready else None,
    )
    result = await run_workspace_task(workspace)

    assert result.answer == "7"
    assert root.history == [] and child.history == []
    golden(
        "turn_messages",
        {
            "root": root_capture.messages(-1),
            "child": child_capture.messages(-1),
            "llm_query": child_capture.messages(1),
        },
    )


def test_program_state(settings, golden):
    """A fresh program, a state the optimizer saves, and the program that state loads into."""

    def lookup(query: str) -> str:
        """Look up one reference record."""
        return query

    lm = DummyLM([])
    fresh = rlm_module.build_program(settings, [dspy.Tool(lookup)], sub_lm=lm)
    saved = rlm_module.build_program(settings, [], sub_lm=lm).dump_state()
    action = saved["generate_action"]["signature"]
    action["instructions"] = "Prefer primary sources.\n" + action["instructions"]
    loaded = rlm_module.build_program(
        settings, [dspy.Tool(lookup)], sub_lm=lm, optimized_state=saved
    )
    states = {"fresh": fresh.dump_state(), "saved": saved, "loaded": loaded.dump_state()}
    serialized = json.dumps(states)
    assert "Pyodide" not in serialized and "WebAssembly" not in serialized
    assert "For XML start with <code>" not in serialized
    for name, field in rlm_module.WorkspaceTask.input_fields.items():
        desc = field.json_schema_extra["desc"]
        assert len(desc) <= 160, f"WorkspaceTask.{name} desc too long ({len(desc)} chars)"
    golden("program_state", states)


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
    skill = skills_registry.SkillDefinition(
        "table", "Analyze tabular data", "", Path("table/SKILL.md")
    )
    golden(
        "signatures",
        {
            "memory_gate": _signature(memory.MemoryGate),
            "distill_memory": _signature(memory.DistillMemory),
            "procedure_scope": _signature(memory.ProcedureScopeGate),
            "refine_turn": _signature(memory.RefineTurn),
            "rubric_judge": _signature(judge._RubricJudge),
            "skill_router": _signature(router._skill_predictor([skill], {}).signature),
        },
    )


def test_skill_routing(registry, settings, golden):
    """Calibrations store these digests, and a changed one silently falls back to the default."""
    task = router.format_selector_task(
        "Summarize the sheet",
        [{"user": "Hello", "assistant": "Hi"}],
        settings=settings,
        files=[{"path": "files/rows.csv", "kind": "input"}],
        pins=["pdf"],
        project=True,
    )
    digests = {skill.name: router._criteria_digest(skill) for skill in registry.skills}
    golden("skill_routing", {"task": task, "digests": digests})


async def test_host_tools(web_settings, registry, selection, golden):
    host = router.load_host_tools(registry, selection, web_settings)
    groups = {
        "skills": skills_registry.skill_read_tools(registry, web_settings, RunActivity()),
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


RUNTIME = "Files persist between cells."

RLM_PRIVATE = frozenset(
    {
        "_action_signature_for_current_factory",
        "_format_interpreter_rules",
        "_format_tool_docs",
        "_initial_execution_instructions",
        "_initial_interpreter_rules",
        "_user_tools",
    }
)


class _Submits:
    """An interpreter whose every cell submits an answer."""

    execution_instructions = RUNTIME

    def __init__(self) -> None:
        self.tools: dict = {}

    def start(self) -> None:
        pass

    def execute(self, code, variables=None):
        return dspy.FinalOutput({"answer": "7", "artifact_paths": []})

    def shutdown(self) -> None:
        pass


def lookup(name: str) -> str:
    """Look up one name."""
    return name


def remove(name: str) -> str:
    """Remove one name."""
    return name


def _private_dspy_uses(path: Path):
    """Yield any private DSPy import or private RLM attribute access in a source file."""
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("dspy."):
                    yield f"{path.relative_to(PACKAGE_ROOT)}:{node.lineno} import {alias.name}"
        elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "dspy":
            assert node.module is not None
            module = importlib.import_module(node.module)
            exported = getattr(module, "__all__", None)
            if exported is None:
                yield f"{path.relative_to(PACKAGE_ROOT)}:{node.lineno} {node.module} (no __all__)"
                continue
            for alias in node.names:
                if alias.name not in exported:
                    yield (
                        f"{path.relative_to(PACKAGE_ROOT)}:{node.lineno} {node.module}.{alias.name}"
                    )
        elif isinstance(node, ast.Attribute) and (
            node.attr in RLM_PRIVATE or node.attr == "_make_json_adapter_fallback"
        ):
            yield f"{path.relative_to(PACKAGE_ROOT)}:{node.lineno} .{node.attr}"
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and (
            node.name == "_make_json_adapter_fallback"
        ):
            yield f"{path.relative_to(PACKAGE_ROOT)}:{node.lineno} def {node.name}"


def test_no_private_dspy_imports_or_rlm_private_accesses():
    assert not (PACKAGE_ROOT / "dspy_internals.py").exists()
    uses = [use for path in sorted(PACKAGE_ROOT.rglob("*.py")) for use in _private_dspy_uses(path)]
    assert uses == []


def test_public_rlm_and_scoped_program_contract(settings):
    with dspy.context(interpreter_factory=_Submits):
        program = build_program(settings, [lookup, remove], sub_lm=DummyLM([]))
    instructions = program.generate_action.signature.instructions
    assert RUNTIME in instructions
    assert dspy.PythonInterpreter.execution_instructions not in instructions
    assert "lookup(name: string)" in instructions and "remove(name: string)" in instructions

    lm = DummyLM([{"plan": "Answer", "code": "SUBMIT('7', [])"}])
    with dspy.context(
        lm=lm, adapter=rlm_module.default_agent_adapter(), interpreter_factory=_Submits
    ):
        with scoped_program(program, [dspy.Tool(lookup)]) as scoped:
            result = scoped(
                task="Add 2 and 5",
                files_manifest=[],
                memories=[],
                active_skills="",
                prior_turns=[],
                project_instructions="",
            )
            assert set(scoped.tools) == {"lookup"}
        assert scoped.generate_action.signature.equals(program.generate_action.signature)
        assert scoped.extract.signature.equals(program.extract.signature)

    assert result.answer == "7"
    assert result.trajectory[-1]["output"].startswith("FINAL: ")
    assert set(program.tools) == {"lookup", "remove"}

    # A program built without an ambient interpreter_factory still delegates execution_instructions
    # and execution to dspy.context(interpreter_factory=...) when invoked without a call kwarg.
    standalone = build_program(settings, [], sub_lm=DummyLM([]))
    assert "Execute Python in /workspace." in standalone._interpreter_factory.execution_instructions
    standalone_lm = DummyLM([{"plan": "Answer", "code": "SUBMIT('7', [])"}])
    with dspy.context(
        lm=standalone_lm, adapter=rlm_module.default_agent_adapter(), interpreter_factory=_Submits
    ):
        assert standalone._interpreter_factory.execution_instructions == RUNTIME
        standalone_result = standalone(
            task="Return seven",
            files_manifest=[],
            memories=[],
            active_skills="",
            prior_turns=[],
            project_instructions="",
        )
    assert standalone_result.answer == "7"


def test_sandbox_scripts_need_only_the_standard_library():
    """They run on the image's Python, where Fleet and most of its dependencies are missing."""
    scripts = sorted((resources.PACKAGE_ROOT / "sandbox").glob("guest_*.py"))
    assert scripts
    for script in scripts:
        code = resources.guest_script(script.stem.removeprefix("guest_"))
        for node in ast.walk(ast.parse(code)):
            names = [alias.name for alias in node.names] if isinstance(node, ast.Import) else []
            if isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            for name in names:
                assert name.partition(".")[0] in sys.stdlib_module_names, script.name


def test_ui_frames_and_lossless_nested_snapshots():
    root = ui_stream.UiPartAccumulator("root")
    assert root.start() == {"type": "start", "messageId": "root"}
    assert root.data("skills", {"skills": [{"name": "csv", "score": 0.8}]})["type"] == "data-skills"
    code = "print('x')"
    assert list(root.python("py", code)) == [
        {
            "type": "tool-input-start",
            "toolCallId": "py",
            "toolName": "python_exec",
            "inputEncoding": "text",
        },
        {"type": "tool-input-delta", "toolCallId": "py", "inputTextDelta": code},
    ]
    assert root.tool_error("py", "invalid")["type"] == "tool-output-error"
    assert (
        root.subagent("a", {"task": "Count", "kind": "subagent"})["type"] == "tool-input-available"
    )
    child = ui_stream.UiPartAccumulator("child")
    child.subagent("b", {"task": "Verify", "kind": "llm_query"})
    grandchild = ui_stream.UiPartAccumulator("grandchild")
    early = root.tool_output("a", child.message(), preliminary=True)
    list(grandchild.finish("Verified"))
    child.tool_output("b", grandchild.message(), preliminary=False)
    partial = root.tool_output("a", child.message(), preliminary=True)
    list(child.finish("Two"))
    final = root.tool_output("a", child.message(), preliminary=False)
    root.data("file-tree", {"files": []})
    root.data("file-tree", {"files": [{"path": "counts.csv"}]})
    finish = list(root.finish("Two rows"))
    assert [frame["type"] for frame in finish] == ["text-start", "text-delta", "text-end", "finish"]
    assert early["output"]["parts"][0]["state"] == "input-available"
    assert partial["preliminary"] and len(partial["output"]["parts"]) == 1
    assert final["preliminary"] is False
    expected = [
        {
            "type": "data-skills",
            "id": "root:skills",
            "data": {"skills": [{"name": "csv", "score": 0.8}]},
        },
        {
            "type": "tool-python_exec",
            "toolCallId": "py",
            "state": "output-error",
            "input": code,
            "rawInput": code,
            "errorText": "invalid",
        },
        {
            "type": "tool-subagent",
            "toolCallId": "a",
            "state": "output-available",
            "input": {"task": "Count", "kind": "subagent"},
            "output": child.message(),
            "preliminary": False,
        },
        {
            "type": "data-file-tree",
            "id": "root:file-tree",
            "data": {"files": [{"path": "counts.csv"}]},
        },
        {"type": "text", "text": "Two rows", "state": "done"},
    ]
    snapshot = root.snapshot()
    assert json.loads(json.dumps(snapshot)) == expected
    snapshot[2]["output"]["parts"][0]["output"]["parts"].clear()
    assert root.snapshot() == expected


def _imports(path):
    """Every module a source file names in an import, including lazy ones."""
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            yield from (f"{node.module}.{alias.name}" for alias in node.names)


def _under(name, prefixes):
    return any(name == prefix or name.startswith(f"{prefix}.") for prefix in prefixes)


# Sources (relative to the package) -> the imports they must not have.
PURE = ("fastapi", "sqlalchemy", "fleet_rlm.db", "fleet_rlm.api")
WORKER = ("fleet_rlm.db", "fleet_rlm.storage", "fleet_rlm.api")
FORBIDDEN = {
    ("rlm", "skills", "memory/module.py"): PURE,
    ("db",): ("fleet_rlm.optimize",),
    (
        "optimize/worker.py",
        "optimize/programs.py",
        "optimize/datasets.py",
        "optimize/verifiers.py",
        "optimize/judge.py",
        "optimize/metrics.py",
        "optimize/specs.py",
        "optimize/cases.py",
        "optimize/recorded_web.py",
    ): WORKER,
}
# Imports -> the only sources that may have them.
ONLY = {
    ("fleet_rlm.api",): ("api", "cli.py"),
    ("daytona",): ("sandbox",),
    ("fastapi",): ("api",),
    ("boto3", "botocore"): ("storage.py",),
}


def test_module_boundaries() -> None:
    broken = []
    for path in sorted(PACKAGE_ROOT.rglob("*.py")):
        source = path.relative_to(PACKAGE_ROOT).as_posix()

        def within(entries, source=source):
            return any(source == entry or source.startswith(f"{entry}/") for entry in entries)

        for name in _imports(path):
            broken += [
                f"{source}: {name}"
                for sources, names in FORBIDDEN.items()
                if within(sources) and _under(name, names)
            ]
            broken += [
                f"{source}: {name}"
                for names, sources in ONLY.items()
                if _under(name, names) and not within(sources)
            ]
    assert not broken
