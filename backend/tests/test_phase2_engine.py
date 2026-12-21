"""Phase 2 verification. Live services require FLEET_RUN_PHASE2_LIVE=1."""

import asyncio
import base64
import hashlib
import json
import os
import sys
from contextlib import aclosing
from importlib.metadata import version as installed_version
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4
from xml.etree import ElementTree

import dspy
import httpx
import mlflow
import pytest
from daytona.v2.errors import SandboxTerminalStateError
from daytona.v2.filesystem import AsyncFileSystemService
from dspy.adapters.xml_adapter import XMLAdapter
from dspy.clients.call_context import stream_emitted
from dspy.lm15 import Message, Request, Response, StreamAssemblyError, TextPart, ThinkingPart, Usage
from dspy.primitives.code_interpreter import (
    CodeExecutionError,
    CodeInterpreterError,
    FinalOutput,
)
from dspy.primitives.repl_types import REPLEntry
from dspy.utils.dummies import DummyLM
from dspy.utils.exceptions import AdapterParseError, LMStreamAssemblyError, LMUnexpectedError
from mlflow.entities import SpanStatusCode
from pydantic import SecretStr, ValidationError

from fleet_rlm import dispatch_solver, llm_registry, skills, tracing, workspace_files
from fleet_rlm.activity import RunActivity
from fleet_rlm.agent import Workspace, WorkspaceInputs, run_workspace_task
from fleet_rlm.config import Settings
from fleet_rlm.dispatch import (
    DISPATCH_ACTION,
    ModelBudgetExceeded,
    ModelCallBudget,
    action_options,
    budgeted_model,
    parse_dispatch_request,
)
from fleet_rlm.interpreter import (
    ClientTimeoutError,
    DatasetVolumeError,
    DaytonaConnectionError,
    DaytonaError,
    NotFoundError,
    NotSupportedError,
    SandboxCleanupError,
    SandboxStartupError,
    StaleImageError,
    allocate_session_sandbox,
    delete_pending_sandbox,
    delete_sandbox_by_id,
    ephemeral_sandbox,
    make_daytona_client,
    make_interpreter_factory,
    prepare_sandbox,
    reusable_session_sandbox,
)
from fleet_rlm.interpreter.sandbox import _provision_sandbox
from fleet_rlm.interpreter.volumes import _create_volume_helper_sandbox
from fleet_rlm.memory import DistillMemory, MemoryGate, consolidate_memory
from fleet_rlm.rlm import (
    _ACTION_FORMAT_GUIDANCE,
    _ACTION_GUIDANCE,
    _CORRECTIVE_XML_INSTRUCTIONS,
    _SUBMISSION_GUIDANCE,
    _TOOL_DOCS_HEADER,
    INPUT_NAMES,
    TurnTelemetry,
    WorkspaceAdapter,
    apply_submission_guidance,
    bound_history,
    build_program,
    invoke_workspace,
    strip_dynamic_tool_docs,
)
from fleet_rlm.skills import (
    DEFAULT_SELECTION_THRESHOLD,
    SkillCalibration,
    SkillRegistry,
    build_skill_selector,
    format_selector_task,
    select_skills,
    skill_read_tools,
)
from fleet_rlm.tools import (
    ChildCallbacks,
    PythonExecCompletedEvent,
    PythonExecFailedEvent,
    PythonExecProgressEvent,
    PythonExecStartedEvent,
    ReasoningEvent,
    RunResultEvent,
    RunStartedEvent,
    SubagentCompletedEvent,
    SubagentStartedEvent,
)
from fleet_rlm.workspace_files import (
    ArtifactPublicationLimit,
    ArtifactScanLimit,
    ArtifactSizeMismatch,
    collect_workspace_artifacts,
    download_workspace_file,
    list_new_artifacts,
    reconcile_managed_workspace,
    stage_workspace_bytes,
    upload_workspace_file,
    verify_staged_file,
)


@pytest.fixture
def settings():
    return Settings(
        _env_file=None,
        database_url="postgresql://localhost/unused",
        database_direct_url="postgresql://localhost/unused",
        daytona_api_key="offline",
        daytona_image="offline",
        llm_model="openai/gpt-4o-mini",
        sub_llm_model="openai/gpt-4o-mini",
        llm_api_key="offline",
        daytona_exec_timeout_seconds=20,
    )


def _skill(root, name, description="Analyze CSV data"):
    path = root / name / "SKILL.md"
    path.parent.mkdir()
    path.write_text(
        f"---\nname: {name}\ndescription: {description}\n"
        "allowed_tools: [inspect_csv, retrieve]\nmcp_servers: [catalog]\n---\n"
        "Inspect the CSV header.\n\n---\nBody after the horizontal rule.\n",
        encoding="utf-8",
    )
    return path


def _skill_decisions(predictor, scores):
    decisions = {}
    for field, info in predictor.signature.output_fields.items():
        name = (
            info.annotation.criteria()["true"]
            .removeprefix("The current request needs this workflow: ")
            .partition(":")[0]
        )
        probability = scores.get(name, 0.05)
        decisions[field] = info.annotation(
            value=probability >= predictor.fields[field]["threshold"],
            probability=probability,
            confidence=0.9,
        )
    return dspy.Prediction(**decisions)


async def test_skill_read_tools_only_expose_admitted_instructions(settings, tmp_path):
    _skill(tmp_path, "allowed")
    _skill(tmp_path, "denied")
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
    # Printing a read_skill body inside a Python cell must be redacted from activity evidence.
    cell_row = activity.start("predict", model="primary")
    activity.evidence(cell_row, python={"code": "print(body)", "result": result["body"]})
    activity.finish(cell_row)
    assert expected_body not in str(activity.rows())
    assert "[REDACTED]" in str(activity.rows())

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
        _skill(many_root, f"skill-{index:02}")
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


def test_skill_calibration_rejects_floating_and_padded_decision_model_aliases():
    calibration = SkillCalibration(version=2, decision_model="typesafe:jev-1.14.0", thresholds={})
    calibration.validate_decision_model("typesafe:jev-1.14.0")
    for rejected in (
        "jev-latest",
        "jev-preview",
        "typesafe/jev-latest",
        "typesafe/jev-preview",
        "typesafe:jev-latest",
        "  typesafe:jev-latest  ",
        "  typesafe:jev-1.14.0  ",
        "",
        None,
    ):
        with pytest.raises(ValueError, match="exact decision model snapshot"):
            calibration.validate_decision_model(rejected)


def test_skill_registry_with_additive_pins_and_provider_fallback(settings, tmp_path, monkeypatch):
    path = _skill(tmp_path, "data-analysis")
    _skill(tmp_path, "charts")
    registry = SkillRegistry.load(tmp_path)

    def decide(self, **kwargs):
        assert len(self.signature.output_fields) == 1
        assert json.loads(kwargs["task"])["pinned_skills"] == ["data-analysis"]
        return _skill_decisions(self, {"charts": 0.85})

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
        _skill(tmp_path, f"skill-{index:02}", "Render an image. " * 34)
    registry = SkillRegistry.load(tmp_path)
    router = build_skill_selector(registry.skills)
    for predictor in router.batches:
        for field in predictor.fields:
            if router.skills_by_field[field].name == "skill-64":
                predictor.fields[field]["threshold"] = 0.75
    path = tmp_path / "selector.json"
    path.write_text(router.calibration(settings.decision_model).model_dump_json())
    settings = settings.model_copy(update={"skill_selector_path": path})
    seen = []

    def decide(self, *, task):
        seen.extend(self.signature.output_fields)
        return _skill_decisions(self, {"skill-00": 0.8, "skill-09": 0.81, "skill-64": 0.73})

    monkeypatch.setattr(dspy.Predict, "forward", decide)
    result = select_skills(settings, registry, "Render images")
    assert len(set(seen)) == 65 and len(router.batches) > 1
    assert [skill.name for skill in result.active_skills] == ["skill-00", "skill-09"]
    assert result.scores["skill-64"] == 0.73

    changed = settings.model_copy(update={"decision_model": "typesafe:jev-1.10.0"})
    result = select_skills(changed, registry, "Render images")
    assert [skill.name for skill in result.active_skills] == ["skill-00", "skill-09", "skill-64"]


def test_single_router_rejects_missing_probability_and_ignores_legacy_state(
    settings,
    tmp_path,
    monkeypatch,
):
    _skill(tmp_path, "data-analysis", "Inspect tabular CSV datasets")
    registry = SkillRegistry.load(tmp_path)
    path = tmp_path / "legacy.json"
    path.write_text(json.dumps({"fields": {"needs_skill": {"threshold": 0.99}}}))
    settings = settings.model_copy(update={"skill_selector_path": path})

    monkeypatch.setattr(
        dspy.Predict, "forward", lambda self, **_: _skill_decisions(self, {"data-analysis": 0.85})
    )
    selected = select_skills(settings, registry, "Analyze CSV totals")
    assert [skill.name for skill in selected.active_skills] == ["data-analysis"]
    assert selected.scores == {"data-analysis": 0.85}

    def invalid(self, **kwargs):
        field, info = next(iter(self.signature.output_fields.items()))
        return dspy.Prediction(**{field: info.annotation(value=True, confidence=0.9)})

    monkeypatch.setattr(dspy.Predict, "forward", invalid)
    unavailable = select_skills(settings, registry, "Analyze CSV totals")
    assert not unavailable.active_skills and not unavailable.automatic_available


@pytest.mark.parametrize(
    ("value", "action", "probability", "scope", "saved_action", "approved"),
    [
        (False, "insert", 0.4, "global", "skip", False),
        (True, "skip", 0.99, "global", "skip", False),
        (True, "update", 0.899, "session", "insert", False),
        (True, "update", 0.90, "session", "update", True),
        (True, "update", 0.99, "global", "insert", True),
        (True, "insert", None, "global", "insert", False),
    ],
)
async def test_memory_gate(
    settings, tmp_path, monkeypatch, value, action, probability, scope, saved_action, approved
):
    selected = dspy.LM("openai/selected")
    gate = dspy.Predict(MemoryGate)
    gate.fields = {"worth_saving": {"threshold": 0.6}}
    path = tmp_path / "gate.json"
    gate.save(path)
    settings = settings.model_copy(update={"memory_gate_path": path})
    called = []

    async def predict(self, **kwargs):
        called.append(self.signature)
        assert len(kwargs["existing_memories"]) == 3
        assert len(kwargs["task"]) == 2000
        if self.signature is DistillMemory:
            assert dspy.settings.lm is selected
            assert kwargs["scope"] == scope
            return SimpleNamespace(content="The CSV uses EUR.", supersedes_id="current")
        assert self.fields["worth_saving"]["threshold"] == 0.6
        assert kwargs["lm"].model == "typesafe:jev-latest"
        return SimpleNamespace(
            worth_saving=SimpleNamespace(value=value, probability=probability),
            action=SimpleNamespace(value=action),
            scope=SimpleNamespace(value=scope),
        )

    monkeypatch.setattr(dspy.Predict, "aforward", predict)
    save = AsyncMock()
    memories = [
        {"id": item, "content": "Uses USD", "scope": "session"}
        for item in ["current", "two", "three", "four"]
    ]
    candidate = await consolidate_memory(
        settings, "x" * 3000, "EUR", memories, on_save=save, sub_lm=selected
    )
    assert (candidate.action, candidate.scope, candidate.approved) == (
        saved_action,
        scope,
        approved,
    )
    assert candidate.worth_saving == value and candidate.probability == probability
    if saved_action == "skip":
        save.assert_not_awaited()
        assert len(called) == 1
    else:
        save.assert_awaited_once_with(candidate)
        assert len(called) == 2 and called[-1] is DistillMemory
        assert candidate.content == "The CSV uses EUR."
        assert candidate.supersedes_id == ("current" if saved_action == "update" else None)


async def test_memory_gate_updates_pending_in_place_without_touching_approved(
    settings, monkeypatch
):
    seen_statuses: list[list[str]] = []

    async def predict(self, **kwargs):
        if self.signature is DistillMemory:
            target_id = kwargs["existing_memories"][0]["id"]
            return SimpleNamespace(content="Refined memory fact.", supersedes_id=target_id)
        seen_statuses.append([item["status"] for item in kwargs["existing_memories"]])
        return SimpleNamespace(
            worth_saving=SimpleNamespace(value=True, probability=0.75),
            action=SimpleNamespace(value="update"),
            scope=SimpleNamespace(value="global"),
        )

    monkeypatch.setattr(dspy.Predict, "aforward", predict)
    pending_candidate = await consolidate_memory(
        settings,
        "remember it",
        "Remembered.",
        [{"id": "pending-1", "content": "Old pending.", "scope": "global", "approved": False}],
        decision_lm=dspy.LM("typesafe:jev-latest"),
    )
    assert pending_candidate.action == "update"
    assert pending_candidate.supersedes_id == "pending-1"
    assert pending_candidate.approved is False

    approved_candidate = await consolidate_memory(
        settings,
        "remember it",
        "Remembered.",
        [{"id": "approved-1", "content": "Approved rule.", "scope": "global", "approved": True}],
        decision_lm=dspy.LM("typesafe:jev-latest"),
    )
    assert approved_candidate.action == "insert"
    assert approved_candidate.supersedes_id is None
    assert approved_candidate.approved is False
    assert seen_statuses == [["pending"], ["approved"]]


def test_bounded_history_and_optimized_state(settings, tmp_path):
    base = dspy.History(
        messages=[
            {"iteration": "1/20", "task": "old"},
            {"iteration": "2/20", "answer": "old answer"},
            {"iteration": "1/20", "task": "recent"},
            {"iteration": "2/20", "answer": "recent answer"},
        ]
    )
    recent = bound_history(base, 1, 1000)
    assert recent.messages == base.messages[-2:]
    bounded = bound_history(base, 8, len(recent.model_dump_json()) - 1)
    assert bounded.messages == base.messages[-1:]
    bounded.messages[-1]["answer"] = "changed"
    assert base.messages[-1]["answer"] == "recent answer"
    program = build_program(settings, [])
    program.generate_action.signature = program.generate_action.signature.with_instructions(
        "Optimized workspace prompt"
    )
    path = tmp_path / "optimized.json"
    program.save(path)
    restored = build_program(settings.model_copy(update={"optimized_program_path": path}), [])
    expected = "Optimized workspace prompt\n\n" + "\n".join(
        (_SUBMISSION_GUIDANCE, _ACTION_GUIDANCE, _ACTION_FORMAT_GUIDANCE)
    )
    assert restored.generate_action.signature.instructions == expected


@pytest.mark.parametrize("adapter", [dspy.XMLAdapter(), dspy.JSONAdapter()])
def test_action_replay_retains_calculation_after_error(settings, adapter):
    conf = settings.model_copy(update={"history_max_chars": 1600, "history_max_turns": 0})
    program = build_program(conf, [])
    signature = program.generate_action.signature
    assert (
        "Use markdown code block" not in signature.output_fields["code"].json_schema_extra["desc"]
    )
    opened = {
        "id": dict(
            file_id="id",
            project_path="source.csv",
            revision=3,
            freshness="source",
            path="/tmp/staged.csv",
            secret="never render",
        ),
    }

    def run(*, history_processor, **kwargs):
        replay = history_processor(dspy.History(messages=[])).model_copy(deep=True)
        for i, output in enumerate(["total: 35", "[Error] SyntaxError", "x" * 20000], 1):
            replay.messages.append(
                {
                    "iteration": f"{i}/20",
                    "variables_info": ["skills" * 1000],
                    "repl_entry": REPLEntry(code="print(total)", output=output),
                }
            )
            replay = history_processor(replay)
            assert len(replay.model_dump_json()) <= conf.history_max_chars
            rendered = str(replay.format(adapter, signature))
            assert "total: 35" in rendered
            assert rendered.count("/tmp/staged.csv") == 1
            assert "never render" not in rendered
            if i == 2:
                assert "SyntaxError" in rendered
        replay.messages.append(
            {
                "iteration": "4/20",
                "repl_entry": REPLEntry(code="SUBMIT('35', [])", output=""),
                "answer": "35",
                "artifact_paths": [],
            }
        )
        return dspy.Prediction(history=replay, answer="35")

    mock = Mock(side_effect=run, history_processor=program.history_processor)
    result = invoke_workspace(mock, "compute", settings=conf, opened_files=opened)
    assert result.history.messages[-1]["answer"] == "35"
    assert "total: 35" in result.history.model_dump_json()
    with pytest.raises(TypeError, match="task-scoped history"):
        invoke_workspace(mock, "compute", settings=conf, history=dspy.History(messages=[]))


class _LocalWorker:
    def __init__(self, process, tag, sandbox):
        self.process = process
        self.id = tag
        self.sandbox = sandbox
        self.cursor = 0

    async def write_stdin(self, message):
        frame = json.loads(message)
        if frame["kind"] == "reply":
            self.sandbox.replies.append(frame)
        else:
            self.sandbox.run_code_timeouts.append(frame["rpc_timeout"])
        self.process.stdin.write(message.encode())
        await self.process.stdin.drain()

    async def stream_logs(self, *, cursor, encoding):
        assert encoding == "base64"
        while chunk := await self.process.stdout.read(1024):
            cut = len(chunk) // 2 or 1
            for part in (chunk[:cut], chunk[cut:]):
                if part:
                    self.cursor += 1
                    yield SimpleNamespace(
                        type="log",
                        cursor=str(self.cursor),
                        frame=SimpleNamespace(channel="stdout", data=base64.b64encode(part)),
                    )

    async def delete(self):
        self.sandbox.deleted.append(self)


class _LocalSandbox:
    """Run the production worker locally through the v2 process interface."""

    def __init__(self, cwd):
        self.cwd = cwd
        self.process = self
        self.fs = self
        self.contexts = []
        self.deleted = []
        self.replies = []
        self.run_code_timeouts = []
        self.worker_timeouts = []
        self.state = "started"
        self.id = "test-sandbox"
        self.wait = AsyncMock()
        self.refresh_data = AsyncMock()

    async def write_bytes(self, path, data, *, atomic):
        assert atomic
        Path(path).write_bytes(data)

    async def remove(self, path):
        Path(path).unlink(missing_ok=True)

    async def start(self, *, argv, cwd, stdin, tag, execution_timeout=None):
        assert cwd == "/workspace" and stdin == "open"
        self.worker_timeouts.append(execution_timeout)
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            *argv[1:],
            cwd=self.cwd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        worker = _LocalWorker(process, tag, self)
        self.contexts.append(worker)
        return worker

    async def kill_all(self, *, tag, timeout):
        for worker in self.contexts:
            if worker.id == tag and worker.process.returncode is None:
                worker.process.kill()
                await worker.process.wait()

    async def run(self, *, argv, timeout, execution_timeout):
        executable = [sys.executable, *argv[1:]] if argv[0] == "python" else list(argv)
        process = await asyncio.create_subprocess_exec(
            *executable,
            stdout=asyncio.subprocess.PIPE,
        )
        stdout, _ = await process.communicate()
        return SimpleNamespace(exit_code=process.returncode, stdout=stdout.decode())


async def test_provisioning_and_reuse(settings, tmp_path):
    sandbox = _LocalSandbox(tmp_path)
    sandbox.process = SimpleNamespace(run=AsyncMock(return_value=SimpleNamespace(exit_code=0)))
    daytona = SimpleNamespace(
        v2=SimpleNamespace(
            create=AsyncMock(return_value=sandbox),
            get=AsyncMock(return_value=sandbox),
            find_by_name=AsyncMock(return_value=[sandbox]),
            delete=AsyncMock(),
        )
    )
    name = f"fleet-{uuid4().hex}"
    assert await allocate_session_sandbox(daytona, settings, name) is sandbox
    await prepare_sandbox(sandbox)
    create = daytona.v2.create
    assert create.call_args.args == (settings.daytona_image,)
    args = create.call_args.kwargs
    assert "env" not in args and "volumes" not in args
    assert args["network_policy"] == {"block_all": True, "allow_domains": []}
    assert args["lifecycle_policy"]["on_idle_timeout"] == "delete"
    assert args["labels"] == {"fleet-runtime": "v2", "fleet-dspy": installed_version("dspy")}
    sandbox.refresh_data.reset_mock()
    assert await reusable_session_sandbox(daytona, sandbox.id) is sandbox
    # Legacy unlabeled started sandboxes skip redundant refresh_data() and run the guest probe once.
    sandbox.refresh_data.assert_not_awaited()
    daytona.v2.get.reset_mock()
    assert await allocate_session_sandbox(daytona, settings, name, recovering=True) is sandbox
    create.assert_awaited_once()
    daytona.v2.find_by_name.assert_awaited_once_with(name, region=settings.daytona_region)
    daytona.v2.get.assert_awaited_once_with(sandbox.id)
    sandbox.wait.assert_not_awaited()
    assert sandbox.process.run.await_count == 2
    sandbox.process.run.reset_mock()
    # Matching fleet-dspy label fast-paths started sandboxes with 0 refresh_data and 0 process.run.
    sandbox.labels = {"fleet-runtime": "v2", "fleet-dspy": installed_version("dspy")}
    assert await reusable_session_sandbox(daytona, sandbox.id) is sandbox
    sandbox.refresh_data.assert_not_awaited()
    sandbox.process.run.assert_not_awaited()
    # Mismatched fleet-dspy label immediately retires without spawning a probe process.
    sandbox.labels = {"fleet-runtime": "v2", "fleet-dspy": "3.5.0"}
    assert await reusable_session_sandbox(daytona, sandbox.id) is None
    daytona.v2.delete.assert_awaited_once_with(sandbox.id, timeout=30)
    sandbox.process.run.assert_not_awaited()
    daytona.v2.delete.reset_mock()
    sandbox.labels = None
    sandbox.state = "starting"
    sandbox.refresh_data.side_effect = lambda: setattr(sandbox, "state", "started")
    assert await reusable_session_sandbox(daytona, sandbox.id) is sandbox
    sandbox.wait.assert_awaited_once_with(until="started", timeout=110)
    sandbox.process.run.assert_awaited_once()
    sandbox.process.run.return_value = SimpleNamespace(exit_code=42)
    assert await reusable_session_sandbox(daytona, sandbox.id) is None
    daytona.v2.delete.assert_awaited_once_with(sandbox.id, timeout=30)
    daytona.v2.delete.reset_mock()
    sandbox.state = "destroyed"
    assert await reusable_session_sandbox(daytona, sandbox.id) is None
    daytona.v2.delete.assert_awaited_once_with(sandbox.id, timeout=30)


async def test_prepare_sandbox_missing_dspy_raises_stale_and_provision_cleans_up(
    settings, tmp_path
):
    sandbox = _LocalSandbox(tmp_path)

    async def run_missing_dspy(*, argv, timeout, execution_timeout):
        assert argv[:3] == ["python", "-I", "-c"]
        harness = (
            "import importlib.metadata, sys\n"
            "def _missing(pkg):\n"
            "    raise importlib.metadata.PackageNotFoundError(pkg)\n"
            "importlib.metadata.version = _missing\n"
            f"sys.argv = ['probe', {argv[4]!r}, {str(tmp_path / 'files')!r}, "
            f"{str(tmp_path / 'artifacts')!r}]\n"
            f"exec(compile({argv[3]!r}, '<probe>', 'exec'))\n"
        )
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-c", harness, stdout=asyncio.subprocess.PIPE
        )
        stdout, _ = await process.communicate()
        return SimpleNamespace(exit_code=process.returncode, stdout=stdout.decode())

    sandbox.process = SimpleNamespace(run=run_missing_dspy)
    with pytest.raises(StaleImageError, match="host DSPy version"):
        await prepare_sandbox(sandbox)

    daytona = SimpleNamespace(
        v2=SimpleNamespace(
            create=AsyncMock(return_value=sandbox),
            delete=AsyncMock(),
            find_by_name=AsyncMock(return_value=[]),
        )
    )
    with pytest.raises(StaleImageError, match="host DSPy version"):
        await _provision_sandbox(daytona, settings)
    daytona.v2.delete.assert_awaited_once_with(sandbox.id, timeout=30)


async def test_pending_daytona_error_releases_name_before_retry(settings):
    indexed = SimpleNamespace(id="old-id", state="started")
    broken = SimpleNamespace(id=indexed.id, state="error")
    replacement = SimpleNamespace(id="new-id", state="starting")
    delete = AsyncMock()

    async def create(_image, *, name, **kwargs):
        delete.assert_awaited_once_with(broken.id, timeout=30)
        assert name == "fleet-pending"
        return replacement

    daytona = SimpleNamespace(
        v2=SimpleNamespace(
            find_by_name=AsyncMock(return_value=(indexed,)),
            get=AsyncMock(return_value=broken),
            delete=delete,
            create=create,
        )
    )
    recovered = await allocate_session_sandbox(daytona, settings, "fleet-pending", recovering=True)
    assert recovered is replacement


async def test_pending_daytona_search_uses_authoritative_sandbox_state(settings):
    indexed = SimpleNamespace(id="same-id", state="error")
    running = SimpleNamespace(id=indexed.id, state="started")
    daytona = SimpleNamespace(
        v2=SimpleNamespace(
            find_by_name=AsyncMock(return_value=(indexed,)),
            get=AsyncMock(return_value=running),
            delete=AsyncMock(),
            create=AsyncMock(),
        )
    )
    recovered = await allocate_session_sandbox(daytona, settings, "fleet-pending", recovering=True)
    assert recovered is running
    daytona.v2.delete.assert_not_awaited()
    daytona.v2.create.assert_not_awaited()


async def test_pending_daytona_search_stale_id_replays_named_create(settings):
    stale = SimpleNamespace(id="old-id", state="started")
    replacement = SimpleNamespace(id="new-id", state="starting")
    daytona = SimpleNamespace(
        v2=SimpleNamespace(
            find_by_name=AsyncMock(return_value=(stale,)),
            get=AsyncMock(side_effect=NotFoundError("Gone")),
            delete=AsyncMock(),
            create=AsyncMock(return_value=replacement),
        )
    )
    assert (
        await allocate_session_sandbox(daytona, settings, "fleet-pending", recovering=True)
        is replacement
    )
    daytona.v2.get.assert_awaited_once_with(stale.id)
    assert daytona.v2.create.call_args.kwargs["name"] == "fleet-pending"
    daytona.v2.delete.assert_not_awaited()


@pytest.fixture
def daytona_http_fallback(monkeypatch):
    monkeypatch.delenv("DAYTONA_V2_API_URL", raising=False)
    monkeypatch.setenv("DAYTONA_SANDBOX_EVENTS", "0")
    for proxy in ("ALL_PROXY", "HTTP_PROXY", "HTTPS_PROXY"):
        monkeypatch.delenv(proxy, raising=False)
        monkeypatch.delenv(proxy.lower(), raising=False)


@pytest.mark.parametrize(
    "create_status,detail_statuses",
    [
        ("booting", ("running",)),
        ("running", ("running",)),
        ("booting", ("pending", "running")),
        ("booting", ("deleted",)),
    ],
)
async def test_daytona_prepares_sparse_create_handle(
    settings, monkeypatch, daytona_http_fallback, create_status, detail_statuses
):
    settings = settings.model_copy(update={"daytona_region": "eu"})
    detail = {
        "id": "test-sandbox",
        "name": "fleet-pending",
        "class": "linux",
        "status": "running",
        "cpu": 1,
        "cores_max": 1,
        "memory_mib": 1024,
        "disk_mib": 2048,
        "port_map": [],
        "region_id": "eu",
    }
    calls = []
    statuses = iter(detail_statuses)

    async def send(_client, request, **_kwargs):
        path = request.url.path
        calls.append(path)
        if path == "/sandboxes":
            assert request.method == "POST"
            body = {"id": detail["id"], "status": create_status, "access_token": "fixture-token"}
        elif path == "/sandboxes/batch-wait":
            body = {"sandboxes": [detail]}
        elif path == "/sandboxes/test-sandbox":
            body = {
                **detail,
                "status": next(statuses),
                "toolbox_proxy_url": "https://toolbox.invalid",
            }
        else:
            assert path == "/test-sandbox/processes" and request.method == "POST"
            argv = json.loads(request.content)["argv"]
            assert argv[:3] == ["python", "-I", "-c"]
            assert "version('dspy')" in argv[3]
            assert argv[4:] == ["3.5.1", "/workspace/files", "/workspace/artifacts"]
            body = {
                "id": "probe",
                "kind": "exec",
                "state": "terminal",
                "cwd": "/",
                "stdin": "closed",
                "keepLogs": "on_exit_ttl",
                "truncatedHead": False,
                "createdAt": "2026-01-01T00:00:00Z",
                "reason": "exited",
                "exitCode": 0,
                "logs": {"frames": [], "nextCursor": "", "eof": True, "truncatedHead": False},
            }
        return httpx.Response(200, request=request, json=body)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    async with make_daytona_client(settings) as daytona:
        sandbox = await allocate_session_sandbox(daytona, settings, "fleet-pending")
        if detail_statuses[-1] == "deleted":
            with pytest.raises(SandboxStartupError, match="stopped before toolbox preparation"):
                await prepare_sandbox(sandbox)
        else:
            await prepare_sandbox(sandbox)
    expected = ["/sandboxes"]
    if create_status == "booting":
        expected.append("/sandboxes/batch-wait")
    expected.extend("/sandboxes/test-sandbox" for _ in detail_statuses)
    if detail_statuses[-1] == "running":
        expected.append("/test-sandbox/processes")
    assert calls == expected


async def test_daytona_create_retries_a_capacity_refusal(
    settings, monkeypatch, daytona_http_fallback
):
    keys = []

    async def send(_client, request, **_kwargs):
        assert (request.method, request.url.path) == ("POST", "/sandboxes")
        keys.append(request.headers["idempotency-key"])
        if len(keys) == 1:
            return httpx.Response(503, request=request, headers={"retry-after": "0"})
        return httpx.Response(200, request=request, json={"id": "ready", "status": "running"})

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    async with make_daytona_client(settings) as daytona:
        sandbox = await allocate_session_sandbox(daytona, settings, "fleet-pending")
    assert sandbox.id == "ready"
    assert len(keys) == 2 and len(set(keys)) == 1


@pytest.mark.parametrize("cleanup_error", [None, DaytonaError("delete failed")])
@pytest.mark.parametrize("helper", [False, True])
async def test_sandbox_that_fails_during_create_is_deleted(settings, helper, cleanup_error):
    failure = SandboxTerminalStateError("failed-vm", "error", operation="create")
    daytona = SimpleNamespace(
        v2=SimpleNamespace(
            create=AsyncMock(side_effect=failure), delete=AsyncMock(side_effect=cleanup_error)
        )
    )
    if helper:
        with pytest.raises(DatasetVolumeError) as caught:
            await _create_volume_helper_sandbox(
                daytona, settings, volume_id="vol_1", read_only=False, idle_expiry_seconds=60
            )
    else:
        with pytest.raises(SandboxStartupError) as caught:
            await allocate_session_sandbox(daytona, settings, "fleet-pending")
    assert caught.value.__cause__ is failure
    daytona.v2.delete.assert_awaited_once_with("failed-vm", timeout=30)


@pytest.mark.parametrize("batch_outcome", ["complete", "partial", "missing_route"])
async def test_pending_daytona_cleanup_retries_regional_search_page(
    settings, monkeypatch, daytona_http_fallback, batch_outcome
):
    sandbox_name = "fleet-pending"
    settings = settings.model_copy(update={"daytona_region": "eu"})
    cursors = []
    deleted = []
    confirmed = []

    async def send(_client, request, **_kwargs):
        path = request.url.path
        if request.method == "DELETE":
            deleted.append(path.rsplit("/", 1)[-1])
            return httpx.Response(204, request=request)
        assert request.method == "GET"
        if path.endswith("/sandboxes/batch-wait"):
            sandbox_id = request.url.params["ids"]
            assert sandbox_id in deleted
            assert request.url.params["wait_exact"] == "deleted"
            confirmed.append(sandbox_id)
            if batch_outcome == "missing_route" or (
                batch_outcome == "partial" and len(confirmed) == 2
            ):
                return httpx.Response(404, request=request)
            if batch_outcome == "partial":
                return httpx.Response(
                    200,
                    request=request,
                    headers={"x-daytona-cells-failed": "fixture"},
                    json={"sandboxes": []},
                )
            return httpx.Response(200, request=request, json={"sandboxes": []})
        assert path.endswith("/sandboxes/search")
        assert request.headers["x-daytona-region"] == "eu"
        assert request.url.params["region_ids"] == "eu"
        assert json.loads(request.url.params["labels"]) == {"name": sandbox_name}
        cursor = request.url.params.get("cursor")
        cursors.append(cursor)
        if cursors == [None, "next"]:
            return httpx.Response(503, request=request)
        sandbox_id = "older" if cursor else "newer"
        return httpx.Response(
            200,
            request=request,
            json={
                "sandboxes": [
                    {
                        "id": sandbox_id,
                        "class": "linux",
                        "cpu": 1,
                        "memory_mib": 1024,
                        "disk_mib": 2048,
                        "name": sandbox_name,
                        "port_map": [],
                        "region_id": "eu",
                        "status": "running",
                        "cores_max": 1,
                        "toolbox_proxy_url": "https://toolbox.invalid",
                        "cursor": sandbox_id,
                    }
                ],
                "next_cursor": None if cursor else "next",
                "total": 2,
                "total_relation": "eq",
            },
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    async with make_daytona_client(settings) as daytona:
        if batch_outcome == "complete":
            await delete_pending_sandbox(daytona, settings, sandbox_name)
        else:
            with pytest.raises(NotSupportedError):
                await delete_pending_sandbox(daytona, settings, sandbox_name)
    assert cursors == [None, "next", "next"]
    assert deleted == (["newer", "older"] if batch_outcome == "complete" else ["newer"])
    assert confirmed == (["newer", "newer"] if batch_outcome == "partial" else deleted)


@pytest.mark.parametrize("during_create", [True, False])
async def test_failed_workspace_startup_deletes_new_sandbox(settings, tmp_path, during_create):
    sandbox = _LocalSandbox(tmp_path)
    sandbox.process = SimpleNamespace(run=AsyncMock(return_value=SimpleNamespace(exit_code=1)))
    daytona = SimpleNamespace(
        v2=SimpleNamespace(
            create=AsyncMock(
                return_value=sandbox,
                side_effect=DaytonaError("Provider rejected startup") if during_create else None,
            ),
            find_by_name=AsyncMock(return_value=[sandbox]),
            delete=AsyncMock(),
        )
    )
    with pytest.raises(SandboxStartupError):
        async with ephemeral_sandbox(daytona, settings):
            pytest.fail("failed allocation must not yield")
    if during_create:
        name = daytona.v2.create.call_args.kwargs["name"]
        daytona.v2.find_by_name.assert_awaited_once_with(name, region=settings.daytona_region)
    else:
        daytona.v2.find_by_name.assert_not_awaited()
    daytona.v2.delete.assert_awaited_once_with(sandbox.id, timeout=30)


async def test_daytona_cell_spans_are_nested_and_preserve_execution_results(
    settings, tmp_path, monkeypatch
):
    monkeypatch.setenv("MLFLOW_TRACKING_URI", f"sqlite:///{tmp_path / 'traces.db'}")
    sandbox = _LocalSandbox(tmp_path)
    interpreter = make_interpreter_factory(sandbox, settings, asyncio.get_running_loop())()
    interpreter.output_fields = [{"name": "answer"}]
    waiting = asyncio.Event()

    async def wait_for_abort():
        waiting.set()
        await asyncio.Future()

    interpreter.tools["wait_for_abort"] = wait_for_abort
    try:
        with mlflow.start_span("rlm-test") as root:
            assert await asyncio.to_thread(interpreter.execute, "print(6 * 7)") == "42\n"
            assert await asyncio.to_thread(interpreter.execute, "SUBMIT('done')") == FinalOutput(
                {"answer": "done"}
            )
            with pytest.raises(CodeExecutionError):
                await asyncio.to_thread(interpreter.execute, "raise ValueError('test error')")
            cell = asyncio.create_task(asyncio.to_thread(interpreter.execute, "wait_for_abort()"))
            await asyncio.wait_for(waiting.wait(), timeout=5)
            await interpreter.abort()
            with pytest.raises(asyncio.CancelledError):
                await cell
    finally:
        await asyncio.to_thread(interpreter.shutdown)

    mlflow.flush_trace_async_logging()
    trace = mlflow.get_trace(root.trace_id)
    assert trace is not None
    cells = [span for span in trace.data.spans if span.name == "daytona.python.execute"]
    stdout, submitted, failure, cancelled = cells
    start, stop = [span for span in trace.data.spans if span.name.startswith("daytona.worker.")]
    assert (start.name, stop.name) == ("daytona.worker.start", "daytona.worker.stop")
    for span in (start, stop):
        assert span.parent_id == root.span_id
        assert span.attributes["daytona.worker_id"] == sandbox.contexts[0].id
    for span in (stdout, submitted, failure, cancelled):
        assert span.name == "daytona.python.execute"
        assert span.span_type == "TOOL"
        assert span.parent_id == root.span_id
        assert span.attributes["daytona.sandbox_id"] == sandbox.id
    assert stdout.inputs == {"code": "print(6 * 7)"}
    assert stdout.outputs == {"stdout": "42\n"}
    assert submitted.outputs == {"submission": {"answer": "done"}}
    assert failure.status.status_code == SpanStatusCode.ERROR
    assert cancelled.inputs == {"code": "wait_for_abort()"}
    assert cancelled.outputs is None
    assert cancelled.status.status_code == SpanStatusCode.ERROR
    assert cancelled.attributes["daytona.execution.status"] == "cancelled"


async def test_activity_reports_recovered_xml_and_usage_without_mlflow():
    class Engine:
        def complete(self, _request):
            return Response(
                id=None,
                model="fixture/model",
                finish_reason="stop",
                message=Message.assistant("<answer>ok</answer>"),
                usage=Usage(input_tokens=11, output_tokens=3, total_tokens=14),
            )

    class RecoveringXMLAdapter(XMLAdapter):
        def __call__(self, lm, lm_kwargs, signature, demos, inputs):
            with pytest.raises(AdapterParseError):
                self.parse(signature, "<bad>private-output</bad>")
            return super().__call__(lm, lm_kwargs, signature, demos, inputs)

    activity = RunActivity()
    lm = dspy.LM("fixture/model", engine=Engine(), cache=False)
    route = activity.start("skill_route")
    with (
        tracing.without_tracing(),
        dspy.context(adapter=RecoveringXMLAdapter()),
        activity.models("decision", parent_id=route),
    ):
        prediction = await asyncio.to_thread(
            dspy.Predict("question -> answer"), question="private prompt", lm=lm
        )
    assert prediction.answer == "ok"
    activity.finish(route, skills=["table"])
    pending = activity.start("worker")
    rows = activity.close(timed_out=True)
    activity.finish(pending)
    assert activity.rows() == rows
    routing, predict, failure, model, worker = rows
    assert predict["parent_id"] == routing["id"]
    assert failure["parent_id"] == model["parent_id"] == predict["id"]
    assert (failure["status"], failure["error"]) == ("recovered", "xml_output")
    assert (model["input_tokens"], model["output_tokens"]) == (11, 3)
    assert predict["evidence"]["signature"] == {
        "inputs": [{"name": "question", "type": "str"}],
        "outputs": [{"name": "answer", "type": "str"}],
    }
    assert [event for event in predict["evidence"]["events"] if ".parse " in event] == [
        "RecoveringXMLAdapter.parse failed",
        "RecoveringXMLAdapter.parse completed",
    ]
    assert "RecoveringXMLAdapter.format completed" in predict["evidence"]["events"]
    assert model["evidence"]["outputs"]["answer"] == "ok"
    assert (worker["status"], worker["error"]) == ("interrupted", "timeout")
    assert "private" not in json.dumps(rows)


async def test_activity_redacts_model_and_call_credentials_before_a_parse_failure(monkeypatch):
    model_key = "fixture-internal-model-passphrase"
    call_key = "fixture-internal-call-passphrase"

    class Engine:
        def complete(self, request):
            return Response(
                id=None,
                model=request.model,
                finish_reason="stop",
                message=Message.assistant(
                    f"<answer>Gateway echoed {model_key} and {call_key}</answer>"
                ),
                usage=Usage(),
            )

    lm = dspy.LM("openai/gpt-4.1", api_key=model_key, cache=False)
    monkeypatch.setattr("dspy.clients.execution._engine", lambda *_: (Engine(), "openai"))
    activity = RunActivity()
    with (
        tracing.without_tracing(),
        dspy.context(adapter=XMLAdapter()),
        activity.models("primary"),
        pytest.raises(AdapterParseError),
    ):
        dspy.Predict("question -> result")(
            question="Check the response", lm=lm, config={"api_key": call_key}
        )

    rows = activity.close(timed_out=False)
    model_output = next(row["evidence"]["outputs"] for row in rows if row["kind"] == "model")
    assert model_output["answer"] == "Gateway echoed [REDACTED] and [REDACTED]"
    assert model_key not in json.dumps(rows) and call_key not in json.dumps(rows)


@pytest.mark.parametrize(
    ("scenario", "call_count"),
    [
        ("deepseek_native", 2),
        ("deepseek_dsml", 3),
        ("deepseek_native_route_dsml", 3),
        ("deepseek_openrouter_dsml", 3),
        ("deepseek_openai_slash_dsml", 3),
        ("corrected", 3),
        ("still_malformed", 3),
        ("ordinary_fallback", 2),
        ("non_action", 2),
        ("provider_error", 1),
        ("visible_output", 1),
    ],
)
def test_workspace_corrective_xml_retry(scenario, call_count, monkeypatch):
    deepseek = scenario.startswith("deepseek_")
    dsml_json_retry = scenario in {
        "deepseek_dsml",
        "deepseek_native_route_dsml",
        "deepseek_openrouter_dsml",
    }
    correction = 3
    dsml = (
        '<｜DSML｜function_calls><｜DSML｜invoke name="SUBMIT">'
        "</｜DSML｜invoke></｜DSML｜function_calls>"
    )
    fenced = "```python\nSUBMIT('malformed output')\n```"
    code = "SUBMIT('valid action')"
    requests = []

    class Engine:
        def complete(self, request):
            requests.append(request)
            if scenario == "provider_error":
                raise RuntimeError("provider failed")
            if scenario == "visible_output":
                stream_emitted()
            if dsml_json_retry:
                body = dsml if len(requests) < 3 else json.dumps({"plan": "Finish.", "code": code})
            elif scenario == "deepseek_openai_slash_dsml":
                body = dsml if len(requests) < 3 else f"<code>{code}</code>"
            elif scenario == "deepseek_native" and len(requests) == 2:
                body = json.dumps({"plan": "Finish the task.", "code": code})
            elif len(requests) == 1 or (scenario == "still_malformed" and len(requests) == 3):
                body = dsml
            elif scenario == "ordinary_fallback":
                body = json.dumps({"plan": "Finish the task.", "code": code})
            elif len(requests) == correction and scenario.endswith("corrected"):
                body = f"<plan>Finish the task.</plan><code>{code}</code>"
            else:
                body = fenced
            return Response(
                id=None,
                model=request.model,
                message=Message.assistant(body),
                finish_reason="stop",
                usage=Usage(),
            )

    model = {
        "deepseek_native_route_dsml": "deepseek:deepseek-v4.1-flash",
        "deepseek_openrouter_dsml": "openrouter:deepseek/deepseek-v4.1-flash",
        "deepseek_openai_slash_dsml": "openai/deepseek/deepseek-v4.1-flash",
    }.get(scenario, "openai-chat:deepseek/deepseek-v4.1-flash" if deepseek else "fixture/model")
    if deepseek:
        lm = dspy.LM(model, api_key="test", cache=False)
        monkeypatch.setattr("dspy.clients.execution._engine", lambda *_: (Engine(), "openai"))
    else:
        lm = dspy.LM(model, engine=Engine(), cache=False)
    if scenario == "non_action":
        predict = dspy.Predict("task -> answer")
        inputs = {"task": "Return JSON only."}
    else:
        predict = dspy.RLM("task -> answer").generate_action
        inputs = {
            "history": dspy.History(messages=[]),
            "variables_info": "task: str",
            "iteration": "1",
        }
    with dspy.context(lm=lm, adapter=WorkspaceAdapter()):
        if (
            scenario.endswith("corrected")
            or dsml_json_retry
            or scenario in {"ordinary_fallback", "deepseek_native", "deepseek_openai_slash_dsml"}
        ):
            assert predict(**inputs).code == code
        elif scenario == "provider_error":
            with pytest.raises(LMUnexpectedError, match="provider failed"):
                predict(**inputs)
        else:
            with pytest.raises(AdapterParseError):
                predict(**inputs)

    assert len(requests) == call_count
    for index, request in enumerate(requests):
        assert (_CORRECTIVE_XML_INSTRUCTIONS in repr(request)) == (
            index + 1 == correction and not dsml_json_retry
        )
        if dsml_json_retry and index == 2:
            assert request.config.response_format == {"type": "json_object"}
        if scenario == "deepseek_openai_slash_dsml" and index == 1:
            assert request.config.response_format == {"type": "json_object"}
        if scenario == "deepseek_openai_slash_dsml" and index == 2:
            assert request.config.response_format != {"type": "json_object"}
        if deepseek and index == 0:
            assert request.config.response_format != {"type": "json_object"}
        assert dsml not in repr(request)
        assert fenced not in repr(request)


async def test_activity_retains_lifecycle_milestones_after_diagnostic_limit():
    activity = RunActivity()
    for _ in range(103):
        activity.finish(activity.start("model"))
    activity.finish(activity.start("publish"), artifacts=2)
    rows = activity.close(timed_out=False)
    assert [row["kind"] for row in rows] == ["model"] * 100 + ["publish", "omitted"]
    assert rows[-1]["omitted"] == 3


async def test_mlflow_capture_redacts_before_export_and_counts_leaf_usage(
    settings, monkeypatch, tmp_path, request
):
    previous_uri = mlflow.get_tracking_uri()
    mlflow.set_tracking_uri(f"sqlite:///{tmp_path / 'traces.db'}")
    request.addfinalizer(lambda: mlflow.set_tracking_uri(previous_uri))
    monkeypatch.setattr(
        "mlflow.dspy.callback.get_autologging_config",
        lambda _flavor, key: key == "log_traces",
    )
    fixture_key = "synthetic-option-key-for-traces"
    options = {"headers": {"Authorization": f"Bearer {fixture_key}"}}
    options["nested"] = options
    assert set(tracing._option_secrets(options)) == {f"Bearer {fixture_key}", fixture_key}
    fixture_body = "raw error body marker"
    inline_media = "base64-attachment-marker"
    signed_url = "https://example.test/object?X-Amz-Signature=signature-marker&download=yes"
    db_passwords = (
        "synthetic-pool%40password",
        "synthetic-pool@password",
        "synthetic-direct%24password",
        "synthetic-direct$password",
        "synthetic-opt+password",
        "synthetic-opt password",
    )
    credentials = " / ".join(db_passwords)

    class Engine:
        def complete(self, request):
            label = request.messages[0].parts[0].text
            if label in {"invalid", "invalid_private_code"}:
                raise dspy.lm15.InvalidRequestError(
                    fixture_body,
                    status=400,
                    provider_code="invalid_prompt" if label == "invalid" else fixture_key,
                )
            if label == "unreported":
                usage = Usage()
            elif label == "partial":
                usage = Usage(input_tokens=4, output_tokens=2, total_tokens=6)
            else:
                usage = Usage(input_tokens=20, output_tokens=10, total_tokens=30)
            response = Response(
                id=None,
                model="fixture/model",
                finish_reason="stop",
                message=Message.assistant(fixture_key + " " + "界" * 8000),
                usage=usage,
            )
            if label == "partial":
                raise StreamAssemblyError(fixture_body, partial=response)
            return response

    calls = {}
    monkeypatch.setattr(
        dspy,
        "cache",
        SimpleNamespace(
            get=lambda key, _ignored: calls.get(str(key)),
            put=lambda key, result, _ignored: calls.__setitem__(str(key), result),
        ),
    )
    settings = settings.model_copy(
        update={
            "llm_api_key": SecretStr(fixture_key),
            "database_url": f"postgresql://u:{db_passwords[0]}@host/fleet",
            "database_direct_url": f"postgresql://u:{db_passwords[2]}@host/fleet",
            "optimization_database_url": SecretStr(
                f"postgresql://u@opt-host/fleet?password={db_passwords[4]}"
            ),
        }
    )
    lm = dspy.LM("openai/gpt-4o-mini", engine=Engine())
    prompt = Request(
        model="openai/gpt-4o-mini",
        messages=(
            Message.user(
                f"Inspect {signed_url}; media data:image/png;base64,{inline_media} {credentials}"
            ),
        ),
    )

    def failure(token: str) -> None:
        """Run the failing fixture."""
        raise ValueError(fixture_body)

    tool = dspy.Tool(failure)
    activity = RunActivity()
    with (
        tracing.capture(settings),
        tracing.span("fleet.capture.test", root=True) as root,
        activity.models("primary"),
    ):
        mlflow.update_current_trace(request_preview=tracing.preview(credentials))
        assert lm(prompt).usage.total_tokens == 30
        assert lm(prompt).usage.total_tokens == 30  # Same request, served from the DSPy cache.
        with pytest.raises(LMStreamAssemblyError):
            lm(Request(lm.model, (Message.user("partial"),)), cache=False)
        assert (
            lm(Request(lm.model, (Message.user("unreported"),)), cache=False).usage.total_tokens
            is None
        )
        with pytest.raises(ValueError, match=fixture_body):
            tool(token=f"{fixture_key} {credentials}")
        for label in ("invalid", "invalid_private_code"):
            with pytest.raises(dspy.LMInvalidRequestError):
                lm(Request(lm.model, (Message.user(label),)), cache=False)

    mlflow.flush_trace_async_logging()
    trace = mlflow.get_trace(root.trace_id)
    assert trace is not None
    assert trace.info.request_preview == " / ".join("[REDACTED]" for _ in db_passwords)
    first, cached, partial, unreported, invalid, invalid_private_code = [
        span for span in trace.data.spans if span.name == "LM.__call__"
    ]
    assert invalid.attributes["fleet.model.http_status"] == 400
    assert invalid.attributes["fleet.model.error_code"] == "invalid_prompt"
    assert "fleet.model.error_code" not in invalid_private_code.attributes
    assert first.parent_id == cached.parent_id == root.span_id
    assert first.attributes["mlflow.chat.tokenUsage"] == {
        "input_tokens": 20,
        "output_tokens": 10,
        "total_tokens": 30,
    }
    assert cached.attributes["fleet.model.cache_hit"] is True
    assert "mlflow.chat.tokenUsage" not in cached.attributes
    assert partial.attributes["mlflow.chat.tokenUsage"]["total_tokens"] == 6
    assert partial.status.status_code == SpanStatusCode.ERROR
    assert unreported.attributes["fleet.model.usage_reported"] is False
    assert "mlflow.chat.tokenUsage" not in unreported.attributes
    assert trace.info.token_usage == {"input_tokens": 24, "output_tokens": 12, "total_tokens": 36}
    rows = activity.close(timed_out=False)
    assert [row["kind"] for row in rows] == ["model"] * 6
    assert rows[0]["input_tokens"] == 20 and rows[0]["output_tokens"] == 10
    assert rows[1]["cached"] is True and "input_tokens" not in rows[1]
    assert rows[2]["status"] == "failed" and rows[2]["output_tokens"] == 2
    assert "input_tokens" not in rows[3] and "output_tokens" not in rows[3]
    assert fixture_key not in json.dumps(rows) and fixture_body not in json.dumps(rows)
    assert first.outputs["truncated"] is True
    assert len(json.dumps(first.outputs, ensure_ascii=False).encode()) <= 16 * 1024
    failed = next(s for s in trace.data.spans if s.name == "Tool.failure")
    assert failed.status.status_code == SpanStatusCode.ERROR
    assert failed.attributes["error.type"] == "ValueError"
    assert not failed.events
    assert not any(
        marker in trace.to_json()
        for marker in (
            fixture_key,
            fixture_body,
            inline_media,
            "signature-marker",
            "mlflow-attachment://",
            *db_passwords,
        )
    )


async def test_interpreter_outputs_artifacts_and_cancelled_replies(settings, tmp_path, monkeypatch):
    sandbox = _LocalSandbox(tmp_path)
    factory = make_interpreter_factory(
        sandbox, settings.model_copy(update={"rlm_max_output_chars": 8}), asyncio.get_running_loop()
    )
    interpreter = factory()
    interpreter.output_fields = [{"name": "answer"}]
    interpreter.tools["add"] = lambda x, y: x + y

    async def execute(code, values=None):
        return await asyncio.to_thread(interpreter.execute, code, values)

    try:
        assert await execute("print('ABCDEFGHIJK')") == "ABCDEFGH"
        # A multi-megabyte UTF-8 variable should fit without JSON's ASCII escape expansion.
        assert await execute("print(len(task))", {"task": "界" * 800_000}) == "800000\n"
        assert await execute("result = add(x, y)\nprint(result)", {"x": 2, "y": 5}) == "7\n"
        with pytest.raises(CodeExecutionError, match="nonempty answer"):
            await execute("SUBMIT('   ')")
        assert await execute("SUBMIT(result)\nraise AssertionError") == FinalOutput({"answer": 7})
        with pytest.raises(CodeExecutionError) as error:
            await execute("raise ValueError('bad data')")
        assert json.loads(str(error.value))["name"] == "ValueError"

        waiting = asyncio.Event()
        cancelled = asyncio.Event()

        async def slow():
            waiting.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        interpreter.tools["slow"] = slow
        replies = len(sandbox.replies)
        cell = asyncio.create_task(execute("slow()"))
        await asyncio.wait_for(waiting.wait(), timeout=5)
        await interpreter.abort()
        with pytest.raises(asyncio.CancelledError):
            await cell
        assert cancelled.is_set() and len(sandbox.replies) == replies
    finally:
        await asyncio.to_thread(interpreter.shutdown)
    assert sandbox.contexts == sandbox.deleted

    root = tmp_path / "artifacts"
    root.mkdir()
    monkeypatch.setattr("fleet_rlm.interpreter.ARTIFACTS", str(root))
    (root / "old").touch()
    (root / "new.csv").write_bytes(b"x\n1\n")
    (root / "linked").symlink_to(root / "new.csv")
    known = {str(root / "old"): (hashlib.sha256(b"").hexdigest(), 0)}
    assert await list_new_artifacts(sandbox, known, settings=settings) == [
        {
            "path": str(root / "new.csv"),
            "size_bytes": 4,
            "sha256": hashlib.sha256(b"x\n1\n").hexdigest(),
        }
    ]


async def test_cancelled_abort_waits_for_pending_worker_start(settings, tmp_path, monkeypatch):
    sandbox = _LocalSandbox(tmp_path)
    entered = asyncio.Event()
    release = asyncio.Event()
    start = sandbox.start

    async def delayed_start(**kwargs):
        entered.set()
        await release.wait()
        return await start(**kwargs)

    monkeypatch.setattr(sandbox, "start", delayed_start)
    worker = make_interpreter_factory(sandbox, settings, asyncio.get_running_loop())()
    starting = asyncio.create_task(asyncio.to_thread(worker.start))
    await asyncio.wait_for(entered.wait(), timeout=5)
    aborting = asyncio.create_task(worker.abort())
    try:
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        aborting.cancel()
        await asyncio.sleep(0)
        assert not aborting.done()
    finally:
        release.set()
        await starting
        with pytest.raises(asyncio.CancelledError):
            await aborting
    assert len(sandbox.contexts) == 1 and sandbox.contexts == sandbox.deleted
    assert sandbox.contexts[0].process.returncode is not None


async def test_should_raise_recoverable_execution_error_and_reset_context_when_cell_times_out(
    settings, tmp_path, monkeypatch
):
    sandbox = _LocalSandbox(tmp_path)
    factory = make_interpreter_factory(
        sandbox,
        settings.model_copy(update={"daytona_exec_timeout_seconds": 1}),
        asyncio.get_running_loop(),
    )
    interpreter = factory()
    interpreter.output_fields = [{"name": "answer"}]

    async def execute(code, values=None):
        return await asyncio.to_thread(interpreter.execute, code, values)

    try:
        assert await execute("cached = 42\nprint(cached)") == "42\n"
        assert len(sandbox.contexts) == 1
        first_context = sandbox.contexts[0]

        with pytest.raises(
            CodeExecutionError,
            match=r"Python execution timed out after 1s; interpreter context was reset",
        ):
            await execute("import time\ntime.sleep(5)")

        assert sandbox.deleted == [first_context]
        assert interpreter._closed is False
        assert interpreter._handle is None

        assert await execute(
            "assert 'cached' not in globals()\nSUBMIT('recovered')"
        ) == FinalOutput({"answer": "recovered"})
        assert len(sandbox.contexts) == 2
        assert interpreter._handle is sandbox.contexts[1]
        assert interpreter._closed is False
    finally:
        await asyncio.to_thread(interpreter.shutdown)
    assert sandbox.contexts == sandbox.deleted

    for failure in (
        DaytonaError("transport closed"),
        ExceptionGroup("transport group", [DaytonaError("frame error")]),
    ):
        broken = factory()
        try:
            await asyncio.to_thread(broken.start)
            handle = broken._handle
            send = AsyncMock(side_effect=failure)
            monkeypatch.setattr(handle, "write_stdin", send)
            with pytest.raises(CodeInterpreterError, match="Daytona execution transport failed"):
                await asyncio.to_thread(broken.execute, "print('unreachable')")
            send.assert_awaited_once()
            assert broken._closed is True
        finally:
            await asyncio.to_thread(broken.shutdown)


async def test_expired_turn_does_not_start_a_worker(settings, tmp_path):
    sandbox = _LocalSandbox(tmp_path)
    loop = asyncio.get_running_loop()
    interpreter = make_interpreter_factory(sandbox, settings, loop, turn_deadline=loop.time())()
    with pytest.raises(TimeoutError, match="Turn timed out"):
        await asyncio.to_thread(interpreter.start)
    await interpreter.abort()
    assert sandbox.worker_timeouts == []


@pytest.mark.parametrize("wrapped", [False, True])
def test_benchmark_reads_only_the_rlm_subtree(monkeypatch, wrapped):
    monkeypatch.syspath_prepend(Path(__file__).resolve().parents[2] / "scripts")
    from workflow_evidence import workspace_trace_root, workspace_trace_task, workspace_trace_usage

    usage = {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12}
    rlm = SimpleNamespace(
        name="fleet.rlm.run",
        span_id="rlm",
        parent_id="turn" if wrapped else None,
        inputs={"task": "Synthetic task"},
        attributes={"fleet.depth": 0, "fleet.run_id": "run"},
    )
    forward = SimpleNamespace(
        name="RLM.forward",
        span_id="forward",
        parent_id="rlm",
        attributes={"mlflow.chat.tokenUsage": usage},
    )
    spans = [
        rlm,
        forward,
        SimpleNamespace(name="LM.__call__", span_id="model", parent_id="forward"),
    ]
    if wrapped:
        spans[:0] = [
            SimpleNamespace(name="fleet.turn", span_id="turn", parent_id=None),
            SimpleNamespace(name="LM.__call__", span_id="skill-selector", parent_id="turn"),
        ]
    trace = SimpleNamespace(
        info=SimpleNamespace(tags={"fleet.run_id": "run"}, token_usage=None if wrapped else usage),
        data=SimpleNamespace(spans=spans),
    )
    assert workspace_trace_root(trace) is rlm
    assert (
        workspace_trace_task(SimpleNamespace(get_trace=lambda _: trace), "trace")
        == "Synthetic task"
    )
    assert workspace_trace_usage(trace, rlm) == (usage, 1)


async def test_serving_offline_recursion_parity(settings, tmp_path, monkeypatch):
    from contextlib import nullcontext

    from fleet_rlm import optimize

    loop = asyncio.get_running_loop()
    sandbox = _LocalSandbox(tmp_path)
    factory = make_interpreter_factory(sandbox, settings, loop, turn_deadline=loop.time() + 60)
    slot = SimpleNamespace(sandbox=sandbox, factory=factory)
    pool = SimpleNamespace(checkout=lambda: nullcontext(slot), run_coro=asyncio.run)
    monkeypatch.setattr(workspace_files, "stage_workspace_bytes", AsyncMock(return_value=[]))
    monkeypatch.setattr(workspace_files, "collect_workspace_artifacts", AsyncMock(return_value={}))

    def models():
        root = DummyLM(
            [
                {"plan": "Check recovery", "code": "raise ValueError('fixture')"},
                {
                    "plan": "Delegate",
                    "code": (
                        "assert prior_turns[0]['user']=='a'\n"
                        "assert project_instructions=='Answer in euros.'\n"
                        "r=spawn_agent('sum')\n"
                        "SUBMIT(r['answer'], r['artifact_paths'])"
                    ),
                },
            ]
        )
        sub = DummyLM(
            [
                {
                    "plan": "Sum",
                    "code": (
                        "assert prior_turns == [] and project_instructions == ''\n"
                        "SUBMIT(str(2+5), ['artifacts/sum.txt'])"
                    ),
                }
            ]
        )
        return root, sub

    root, sub = models()
    tel = TurnTelemetry()
    # Children get neither the conversation nor the project's instructions.
    inputs = dict(
        task="Sum",
        files_manifest=[],
        memories=[],
        prior_turns=[{"user": "a", "assistant": "b"}],
        project_instructions="Answer in euros.",
    )
    live = await run_workspace_task(
        Workspace(
            settings,
            inputs=WorkspaceInputs(**inputs),
            run_id="root",
            interpreter_factory=factory,
            emit=AsyncMock(),
            root_lm=root,
            sub_lm=sub,
            telemetry=tel,
        )
    )
    root2, sub2 = models()
    program = optimize.offline._OfflineWorkspaceProgram(settings, sub_lm=sub2, pool=pool)
    with dspy.context(lm=root2, adapter=WorkspaceAdapter()):
        offline = await asyncio.to_thread(program, **inputs)
    assert live.answer == offline.answer == "7"
    assert live.artifact_paths == offline.artifact_paths == ["artifacts/sum.txt"]
    assert len(live.history.messages) == len(offline.history.messages) == 2
    assert tel.max_child_depth == tel.child_rlms == tel.python_errors == 1
    assert tel.root_actions == 2
    for lm in (root, root2):
        assert "spawn_agent" in json.dumps(lm.get_convo(0))
    for key in (
        "root_actions",
        "child_rlms",
        "sub_lm_queries",
        "completion",
        "max_child_depth",
        "python_errors",
    ):
        assert getattr(tel, key) == getattr(offline.telemetry, key)
    assert len(sandbox.contexts) == 4 and set(sandbox.contexts) == set(sandbox.deleted)


async def test_native_rlm_recursion_and_history_round_trip(settings, tmp_path):
    settings = settings.model_copy(update={"rlm_max_depth": 1})
    sandbox = _LocalSandbox(tmp_path)
    loop = asyncio.get_running_loop()
    factory = make_interpreter_factory(sandbox, settings, loop, turn_deadline=loop.time() + 60)
    (tmp_path / "sales.csv").write_text("value\n2\n5\n", encoding="utf-8")
    _skill(tmp_path, "csv")
    selection = select_skills(settings, SkillRegistry.load(tmp_path), "Count", ["@csv"])

    def inspect_csv() -> str:
        """Return the fixture name."""
        return "sales.csv"

    def unrelated() -> None:
        pytest.fail("An unselected tool was called")

    root_lm = DummyLM(
        [
            {
                "plan": "Delegate CSV arithmetic",
                "code": "import dspy\n"
                "sentinel = 1\n"
                "assert inspect_csv() == 'sales.csv'\n"
                "assert 'unrelated' not in globals()\n"
                "child = spawn_agent('Total sales')\n"
                "SUBMIT(child['answer'], [])",
            },
            {
                "plan": "Verify fresh context",
                "code": "assert 'sentinel' not in globals()\n"
                "assert prior_turns == [{'user': 'Delegate CSV arithmetic', 'assistant': '7'}]\n"
                "SUBMIT('Still 7', [])",
            },
        ]
    )
    sub_lm = DummyLM(
        [
            {
                "plan": "Sum the CSV",
                "code": "import csv\n"
                "import dspy\n"
                "try:\n"
                "    spawn_agent('Exceeds allowed depth')\n"
                "except RuntimeError as err:\n"
                "    assert str(err) == 'Maximum spawn_agent depth reached', str(err)\n"
                "else:\n"
                "    raise AssertionError('Depth limit was bypassed')\n"
                "with open('sales.csv') as f:\n"
                "    total = sum(int(row['value']) for row in csv.DictReader(f))\n"
                "assert 'verified' in llm_query('Check the calculation')\n"
                "SUBMIT(str(total), [])",
            },
            {"text": "verified"},
        ]
    )
    events = []

    async def emit(run_id, event):
        if isinstance(event, SubagentCompletedEvent):
            assert callbacks.on_child_finish.await_args.args[0].id == event.child_id
        events.append((run_id, event))

    persisted_id = uuid4()
    callbacks = ChildCallbacks(AsyncMock(side_effect=[persisted_id, None]), AsyncMock())
    common = dict(
        interpreter_factory=factory,
        emit=emit,
        root_lm=root_lm,
        sub_lm=sub_lm,
        callbacks=callbacks,
        selection=selection,
        host_tools={"inspect_csv": inspect_csv, "unrelated": unrelated},
    )
    first = await run_workspace_task(
        Workspace(
            settings,
            inputs=WorkspaceInputs(
                task="Delegate CSV arithmetic",
                files_manifest=[{"path": "/workspace/files/sales.csv"}],
                memories=[],
            ),
            run_id="root",
            **common,
        )
    )
    history = dspy.History.model_validate_json(first.history.model_dump_json())
    second = await run_workspace_task(
        Workspace(
            settings,
            inputs=WorkspaceInputs(
                task="Recall the result",
                prior_turns=[{"user": "Delegate CSV arithmetic", "assistant": "7"}],
                files_manifest=[{"path": "/workspace/files/sales.csv"}],
                memories=[],
            ),
            run_id="followup",
            **common,
        )
    )
    assert first.answer == "7" and second.answer == "Still 7"
    assert len(sandbox.contexts) == 3 and set(sandbox.contexts) == set(sandbox.deleted)
    root_timeout, child_timeout, followup_timeout = sandbox.worker_timeouts
    assert 0 < followup_timeout < child_timeout < root_timeout <= 60
    assert len(history.messages) == 1 and len(second.history.messages) == 1
    assert "Delegate CSV arithmetic" in json.dumps(root_lm.get_convo(1)[0])
    assert callbacks.on_child_start.await_count == callbacks.on_child_finish.await_count == 2
    child, status, answer, error = callbacks.on_child_finish.await_args.args
    assert child.id == str(persisted_id)
    assert (child.depth, child.parent_id, status, answer, error) == (
        1,
        "root",
        "completed",
        "7",
        None,
    )
    nested_child = callbacks.on_child_start.await_args_list[1].args[0]
    assert (nested_child.depth, nested_child.parent_id, nested_child.kind) == (
        2,
        child.id,
        "llm_query",
    )
    assert events[0] == ("root", RunStartedEvent("workspace"))
    assert all(not isinstance(event, ReasoningEvent) for _, event in events)
    assert any(
        run_id == child.id and isinstance(event, PythonExecStartedEvent) for run_id, event in events
    )
    assert [
        (run_id, event)
        for run_id, event in events
        if isinstance(event, (SubagentStartedEvent, SubagentCompletedEvent))
    ] == [
        ("root", SubagentStartedEvent(child)),
        (child.id, SubagentStartedEvent(nested_child)),
        (child.id, SubagentCompletedEvent(nested_child.id)),
        ("root", SubagentCompletedEvent(child.id)),
    ]
    assert (child.id, RunResultEvent("7")) in events
    assert ("root", RunResultEvent("7")) in events
    assert events[-1] == ("followup", RunResultEvent("Still 7"))


async def test_should_publish_stdout_while_python_is_running(settings, tmp_path):
    sandbox = _LocalSandbox(tmp_path)
    factory = make_interpreter_factory(sandbox, settings, asyncio.get_running_loop())
    previews = {stdout: asyncio.Event() for stdout in ("working\n", "working\nstill working\n")}
    observed = []
    completed = []

    async def checkpoint(stdout: str) -> None:
        """Wait for a preview before allowing the Python cell to continue."""
        await asyncio.wait_for(previews[stdout].wait(), timeout=2)

    async def emit(run_id, event):
        if run_id == "root" and isinstance(event, PythonExecProgressEvent):
            observed.append(event.stdout)
            previews[event.stdout].set()
        if isinstance(event, PythonExecCompletedEvent) and not event.submission:
            completed.append(event.output)

    _skill(tmp_path, "probe")
    selection = select_skills(settings, SkillRegistry.load(tmp_path), "Print progress", ["probe"])
    lm = DummyLM(
        [
            {
                "plan": "Print both progress lines and wait for each preview",
                "code": (
                    "print('working')\ninspect_csv('working\\n')\n"
                    "print('still working')\nprint('tail', end='')\n"
                    "inspect_csv('working\\nstill working\\n')"
                ),
            },
            {"plan": "Done", "code": "SUBMIT('done', [])"},
        ]
    )
    result = await run_workspace_task(
        Workspace(
            settings,
            inputs=WorkspaceInputs(task="Print progress", files_manifest=[], memories=[]),
            interpreter_factory=factory,
            emit=emit,
            run_id="root",
            selection=selection,
            host_tools={"inspect_csv": checkpoint},
            root_lm=lm,
            sub_lm=DummyLM([]),
        )
    )
    assert result.answer == "done"
    assert observed == list(previews)
    assert completed == ["working\nstill working\ntail"]
    assert [reply["value"] for reply in sandbox.replies] == [None, None]


@pytest.mark.parametrize("abort", [False, True])
async def test_blocked_stdout_publisher_stops_with_cell(settings, tmp_path, abort):
    sandbox = _LocalSandbox(tmp_path)
    settings = settings.model_copy(update={"daytona_exec_timeout_seconds": 1})
    queue = asyncio.Queue(maxsize=1)
    queue.put_nowait("earlier frame")
    publishing = asyncio.Event()
    stopped = asyncio.Event()

    async def publish(stdout):
        publishing.set()
        try:
            await queue.put(stdout)
        finally:
            stopped.set()

    async def observe(_code, execute):
        return await execute(publish)

    async def checkpoint():
        await asyncio.wait_for(publishing.wait(), timeout=2)

    factory = make_interpreter_factory(sandbox, settings, asyncio.get_running_loop())
    interpreter = factory(on_execution=observe)
    interpreter.tools["checkpoint"] = checkpoint
    code = "print('working')\ncheckpoint()"
    if abort:
        code += "\nimport time\ntime.sleep(5)"
    running = asyncio.create_task(asyncio.to_thread(interpreter.execute, code))
    try:
        await asyncio.wait_for(publishing.wait(), timeout=2)
        if abort:
            await interpreter.abort()
            with pytest.raises(asyncio.CancelledError):
                await running
        else:
            assert await running == "working\n"
            assert not sandbox.deleted
        assert stopped.is_set()
        assert queue.get_nowait() == "earlier frame"
        assert queue.empty()
    finally:
        await interpreter.abort()


@pytest.mark.parametrize("interruption", [DaytonaConnectionError, ClientTimeoutError])
async def test_stream_resumes_at_cursor_without_repeating_host_calls(
    settings, tmp_path, monkeypatch, interruption
):
    sandbox = _LocalSandbox(tmp_path)
    interpreter = make_interpreter_factory(sandbox, settings, asyncio.get_running_loop())()
    interpreter.output_fields = [{"name": "answer"}]
    tool = AsyncMock(return_value="resume-ok")
    interpreter.tools["probe"] = tool
    await asyncio.to_thread(interpreter.start)
    handle = interpreter._handle
    stream = handle.stream_logs(cursor=None, encoding="base64")
    cursors = []

    async def interrupted(*, cursor, encoding):
        cursors.append(cursor)
        assert encoding == "base64"
        async for event in stream:
            yield event
            if len(cursors) == 1:
                # Model the provider retaining unread frames after disconnect.
                raise interruption("log stream interrupted")

    # Retain a single generator behind the simulated reconnect, including the
    # second half of a JSON frame that was split by the local provider.
    monkeypatch.setattr(handle, "stream_logs", interrupted)
    try:
        result = await asyncio.to_thread(interpreter.execute, "SUBMIT(probe())")
        assert result == FinalOutput({"answer": "resume-ok"})
        assert cursors == [None, "1"]
        tool.assert_awaited_once()
    finally:
        await stream.aclose()
        await asyncio.to_thread(interpreter.shutdown)


async def test_unknown_worker_cleanup_fails_closed(settings, tmp_path, monkeypatch):
    sandbox = _LocalSandbox(tmp_path)
    interpreter = make_interpreter_factory(sandbox, settings, asyncio.get_running_loop())()
    await asyncio.to_thread(interpreter.start)
    failing_kill = AsyncMock(side_effect=DaytonaError("cleanup lost"))
    try:
        with monkeypatch.context() as patch:
            patch.setattr(sandbox, "kill_all", failing_kill)
            with pytest.raises(SandboxCleanupError, match="cleanup could not be verified"):
                await interpreter.abort()
            failing_kill.assert_awaited_once()
            assert interpreter._closed is True
    finally:
        await interpreter.abort()
    assert sandbox.contexts == sandbox.deleted


async def test_cell_timer_pauses_during_slow_host_rpc_and_times_out_pure_python(settings, tmp_path):
    sandbox = _LocalSandbox(tmp_path)
    short_settings = settings.model_copy(update={"daytona_exec_timeout_seconds": 1})
    factory = make_interpreter_factory(sandbox, short_settings, asyncio.get_running_loop())
    interpreter = factory()
    interpreter.output_fields = [{"name": "answer"}]

    async def slow_rpc() -> str:
        await asyncio.sleep(1.4)
        return "rpc-complete"

    interpreter.tools["slow_rpc"] = slow_rpc

    async def execute(code: str) -> str | FinalOutput:
        return await asyncio.to_thread(interpreter.execute, code)

    try:
        # Host RPC takes longer than daytona_exec_timeout_seconds (1s), yet succeeds because
        # the active-time watchdog pauses while tasks are in flight and remote_timeout >= 600.
        result = await execute("res = slow_rpc()\nprint(res)")
        assert result == "rpc-complete\n"
        assert sandbox.run_code_timeouts[-1] == 600

        # Pure Python sleep still trips the 1s active-time watchdog and resets context cleanly.
        with pytest.raises(
            CodeExecutionError,
            match=r"Python execution timed out after 1s; interpreter context was reset",
        ):
            await execute("import time\ntime.sleep(3)")
        assert interpreter._closed is False
        assert interpreter._handle is None
        assert await execute("SUBMIT('alive')") == FinalOutput({"answer": "alive"})
    finally:
        await asyncio.to_thread(interpreter.shutdown)
    assert set(sandbox.contexts) == set(sandbox.deleted)

    # Also verify a multi-step spawn_agent tree whose total wall time exceeds the 1s parent
    # cell timeout completes cleanly while each child cell stays under 1s.
    root_lm = DummyLM(
        [
            {
                "plan": "Delegate to multi-step child",
                "code": "child = spawn_agent('run two steps')\nSUBMIT(child['answer'], [])",
            }
        ]
    )
    sub_lm = DummyLM(
        [
            {"plan": "First half", "code": "import time\ntime.sleep(0.6)\nprint('step-1')"},
            {
                "plan": "Second half",
                "code": "import time\ntime.sleep(0.6)\nSUBMIT('nested-ok', [])",
            },
        ]
    )

    async def emit(_run_id, _event):
        return None

    nested = await run_workspace_task(
        Workspace(
            short_settings.model_copy(update={"rlm_max_depth": 1}),
            inputs=WorkspaceInputs(task="Delegate slow child", files_manifest=[], memories=[]),
            interpreter_factory=factory,
            run_id="root-pause",
            emit=emit,
            root_lm=root_lm,
            sub_lm=sub_lm,
        )
    )
    assert nested.answer == "nested-ok"
    assert set(sandbox.contexts) == set(sandbox.deleted)


async def test_host_tool_code_execution_error_forwarded_and_other_errors_masked(settings, tmp_path):
    sandbox = _LocalSandbox(tmp_path)
    factory = make_interpreter_factory(sandbox, settings, asyncio.get_running_loop())
    interpreter = factory()

    def hit_depth_limit() -> None:
        raise CodeExecutionError("Maximum spawn_agent depth reached")

    def long_safe_error() -> None:
        raise CodeExecutionError("A" * 700)

    def leaky_failure() -> None:
        raise ValueError("secret_api_key=sk-live-99999")

    interpreter.tools["hit_depth_limit"] = hit_depth_limit
    interpreter.tools["long_safe_error"] = long_safe_error
    interpreter.tools["leaky_failure"] = leaky_failure

    async def execute(code: str) -> str | FinalOutput:
        return await asyncio.to_thread(interpreter.execute, code)

    try:
        out = await execute(
            "msgs = []\n"
            "for fn in (hit_depth_limit, long_safe_error, leaky_failure):\n"
            "    try:\n"
            "        fn()\n"
            "    except RuntimeError as exc:\n"
            "        msgs.append(str(exc))\n"
            "import json\n"
            "print(json.dumps(msgs))"
        )
        assert isinstance(out, str)
        messages = json.loads(out)
        assert messages[0] == "Maximum spawn_agent depth reached"
        assert messages[1] == "A" * 512
        assert messages[2] == "Host tool 'leaky_failure' failed (ValueError)"
        assert "sk-live-99999" not in messages[2]
    finally:
        await asyncio.to_thread(interpreter.shutdown)


async def test_artifact_scan_budgets_include_unchanged_files_and_skipped_entries(
    tmp_path, monkeypatch, settings
):
    sandbox = _LocalSandbox(tmp_path)
    root = tmp_path / "artifacts"
    nested = root / "nested"
    nested.mkdir(parents=True)
    (nested / "unchanged.txt").write_bytes(b"old")
    (nested / "changed.txt").write_bytes(b"new")
    (root / "link").symlink_to(nested, target_is_directory=True)
    monkeypatch.setattr("fleet_rlm.interpreter.WORKSPACE", str(tmp_path))
    monkeypatch.setattr("fleet_rlm.interpreter.ARTIFACTS", str(root))
    known = {"artifacts/nested/unchanged.txt": (hashlib.sha256(b"old").hexdigest(), 3)}

    settings = settings.model_copy(
        update={"artifact_scan_max_entries": 4, "artifact_scan_max_bytes": 6}
    )
    assert await list_new_artifacts(sandbox, known, settings=settings) == [
        {
            "path": str(nested / "changed.txt"),
            "sha256": hashlib.sha256(b"new").hexdigest(),
            "size_bytes": 3,
        }
    ]
    with pytest.raises(ArtifactScanLimit, match="3 entries"):
        await list_new_artifacts(
            sandbox, known, settings=settings.model_copy(update={"artifact_scan_max_entries": 3})
        )
    with pytest.raises(ArtifactScanLimit, match="5 bytes hashed"):
        await list_new_artifacts(
            sandbox, known, settings=settings.model_copy(update={"artifact_scan_max_bytes": 5})
        )


async def test_artifact_scan_bounds_directory_depth(tmp_path, monkeypatch, settings):
    sandbox = _LocalSandbox(tmp_path)
    root = tmp_path / "artifacts"
    path = root.joinpath(*(["d"] * 64))
    path.mkdir(parents=True)
    monkeypatch.setattr("fleet_rlm.interpreter.ARTIFACTS", str(root))
    assert await list_new_artifacts(sandbox, {}, settings=settings) == []
    (path / "d").mkdir()
    with pytest.raises(ArtifactScanLimit, match="64 nested directories"):
        await list_new_artifacts(sandbox, {}, settings=settings)


async def test_list_new_artifacts_detects_overwrites(tmp_path, monkeypatch, settings):
    sandbox = _LocalSandbox(tmp_path)
    root = tmp_path / "artifacts"
    root.mkdir()
    monkeypatch.setattr("fleet_rlm.interpreter.WORKSPACE", str(tmp_path))
    monkeypatch.setattr("fleet_rlm.interpreter.ARTIFACTS", str(root))

    unchanged = root / "unchanged.csv"
    unchanged.write_bytes(b"a,b\n1,2\n")
    overwritten = root / "overwritten.csv"
    overwritten.write_bytes(b"v1")
    same_size = root / "same_size.txt"
    same_size.write_bytes(b"aaaa")
    (root / "linked").symlink_to(unchanged)

    known_mapping = {
        "artifacts/unchanged.csv": (
            hashlib.sha256(b"a,b\n1,2\n").hexdigest(),
            len(b"a,b\n1,2\n"),
        ),
        "artifacts/overwritten.csv": (hashlib.sha256(b"v1").hexdigest(), 2),
        str(same_size): (hashlib.sha256(b"aaaa").hexdigest(), 4),
    }

    # The same size of manifest previously exceeded Linux's per-argument limit.
    known_mapping.update(
        {f"files/{index:04d}-{'x' * 246}.csv": ("a" * 64, 1) for index in range(410)}
    )
    assert await list_new_artifacts(sandbox, known_mapping, settings=settings) == []

    # Mutate two existing artifacts and create one brand-new artifact.
    overwritten.write_bytes(b"version-2-longer")
    same_size.write_bytes(b"bbbb")
    brand_new = root / "fresh.json"
    brand_new.write_bytes(b"{}")

    changed = await list_new_artifacts(sandbox, known_mapping, settings=settings)
    assert changed == [
        {
            "path": str(brand_new),
            "sha256": hashlib.sha256(b"{}").hexdigest(),
            "size_bytes": 2,
        },
        {
            "path": str(overwritten),
            "sha256": hashlib.sha256(b"version-2-longer").hexdigest(),
            "size_bytes": len(b"version-2-longer"),
        },
        {
            "path": str(same_size),
            "sha256": hashlib.sha256(b"bbbb").hexdigest(),
            "size_bytes": 4,
        },
    ]


async def test_ephemeral_sandbox_creates_without_volumes_and_always_deletes(settings, tmp_path):
    sandbox = _LocalSandbox(tmp_path)
    sandbox.process = SimpleNamespace(run=AsyncMock(return_value=SimpleNamespace(exit_code=0)))
    daytona = SimpleNamespace(
        v2=SimpleNamespace(create=AsyncMock(return_value=sandbox), delete=AsyncMock())
    )
    configured = settings.model_copy(
        update={
            "daytona_image": "custom-image",
            "daytona_region": "us-east-ash-1",
            "daytona_idle_timeout_minutes": 7,
            "daytona_optimize_spot": True,
        }
    )
    async with ephemeral_sandbox(daytona, configured) as yielded:
        assert yielded is sandbox
        assert daytona.v2.create.call_args.args == ("custom-image",)
        args = daytona.v2.create.call_args.kwargs
        assert args["region"] == "us-east-ash-1" and args["spot"] is True
        assert args["lifecycle_policy"]["idle_expiry_seconds"] == 420
        assert "volumes" not in args and "env" not in args
        daytona.v2.delete.assert_not_awaited()
    daytona.v2.delete.assert_awaited_once_with(sandbox.id, timeout=30)

    daytona.v2.delete.reset_mock()
    sandbox.process.run.return_value = SimpleNamespace(exit_code=1)
    with pytest.raises(SandboxStartupError, match="initialize the Daytona workspace"):
        async with ephemeral_sandbox(daytona, configured):
            pytest.fail("must not yield when init fails")
    daytona.v2.delete.assert_awaited_once_with(sandbox.id, timeout=30)

    daytona.v2.delete.reset_mock()
    sandbox.process.run.return_value = SimpleNamespace(exit_code=0)
    try:
        with pytest.raises(RuntimeError, match="eval crashed"):
            async with ephemeral_sandbox(daytona, configured):
                raise RuntimeError("eval crashed")
    finally:
        daytona.v2.delete.assert_awaited_once_with(sandbox.id, timeout=30)


async def test_daytona_v2_and_workspace_file_helpers(settings, tmp_path, monkeypatch):
    monkeypatch.setenv("DAYTONA_V2_API_URL", "https://daytona.invalid")
    with pytest.raises(ValueError, match="Unset DAYTONA_V2_API_URL"):
        async with make_daytona_client(settings):
            pytest.fail("The v2 endpoint override was accepted")
    monkeypatch.delenv("DAYTONA_V2_API_URL", raising=False)
    async with make_daytona_client(settings) as client:
        assert hasattr(client, "v2")

    sandbox = SimpleNamespace(
        id="sb-1",
        process=SimpleNamespace(run=AsyncMock(return_value=SimpleNamespace(exit_code=0))),
        fs=SimpleNamespace(upload_file=AsyncMock(), download_file=AsyncMock()),
    )
    daytona = SimpleNamespace(v2=SimpleNamespace(delete=AsyncMock()))
    await delete_sandbox_by_id(daytona, "sb-1")
    daytona.v2.delete.assert_awaited_once_with("sb-1", timeout=30)

    source = tmp_path / "a.csv"
    source.write_bytes(b"abc")
    digest = hashlib.sha256(b"abc").hexdigest()
    await upload_workspace_file(sandbox, source, "files/a.csv", sha256=digest, size=3, timeout=30)
    sandbox.fs.upload_file.assert_awaited_once_with(source, "/workspace/files/a.csv", atomic=True)
    make_directory, verify_contents = sandbox.process.run.await_args_list
    assert make_directory.kwargs["argv"] == ["mkdir", "-p", "/workspace/files"]
    assert verify_contents.kwargs["argv"][-3:] == ["/workspace/files/a.csv", digest, "3"]
    sandbox.process.run.return_value = SimpleNamespace(exit_code=1)
    with pytest.raises(SandboxStartupError, match="file directory"):
        await upload_workspace_file(
            sandbox, source, "files/b.csv", sha256=digest, size=3, timeout=15
        )
    sandbox.fs.upload_file.assert_awaited_once()
    destination = tmp_path / "out.txt"
    await download_workspace_file(sandbox, "artifacts/out.txt", destination, timeout=20)
    sandbox.fs.download_file.assert_awaited_once_with("/workspace/artifacts/out.txt", destination)


@pytest.mark.parametrize("expected_size", [0, 2, 8])
async def test_artifact_download_cancels_growth_using_pinned_sdk(tmp_path, expected_size):
    seen = []

    async def chunks():
        for chunk in (b"ab", b"cd", b"ef", b"gh"):
            seen.append(chunk)
            yield chunk

    stream = SimpleNamespace(headers={}, iter_bytes=chunks, close=AsyncMock())
    transport = SimpleNamespace(open_stream=AsyncMock(return_value=stream))
    sandbox = SimpleNamespace(fs=AsyncFileSystemService(transport))
    destination = tmp_path / "artifact"
    destination.write_bytes(b"prior file")
    if expected_size < 8:
        with pytest.raises(ArtifactSizeMismatch):
            await download_workspace_file(
                sandbox, "artifacts/out.txt", destination, timeout=10, expected_size=expected_size
            )
        assert destination.read_bytes() == b"prior file"
        # The SDK may read ahead one chunk before observing cancellation.
        assert len(seen) <= expected_size // 2 + 2
    else:
        await download_workspace_file(
            sandbox, "artifacts/out.txt", destination, timeout=10, expected_size=expected_size
        )
        assert destination.read_bytes() == b"abcdefgh"
    assert list(tmp_path.iterdir()) == [destination]
    assert stream.close.await_count >= 1


async def test_decision_lm_reuse_for_independent_skills_and_memory(settings, tmp_path, monkeypatch):
    _skill(tmp_path, "rare-skill", "Handle specialized actuarial tables")
    _skill(tmp_path, "general-csv", "Analyze tabular CSV files")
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
        return _skill_decisions(self, {"rare-skill": 0.88 if relevant else 0.1})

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


def test_states_saved_before_projects_name_project_instructions(settings):
    """A state optimized with five inputs keeps its prompt and lists the sixth input."""
    state = build_program(settings, []).dump_state()
    current = ", ".join(f"`{name}`" for name in INPUT_NAMES)
    legacy = ", ".join(f"`{name}`" for name in INPUT_NAMES[:-1])
    signature = state["generate_action"]["signature"]
    assert signature["instructions"].count(current) == 2
    signature["instructions"] = "Tuned prompt\n" + signature["instructions"].replace(
        current, legacy
    )
    restored = build_program(settings, [], optimized_state=state).generate_action.signature
    assert restored.instructions.startswith("Tuned prompt")
    assert restored.instructions.count(current) == restored.instructions.count(legacy) == 2


@pytest.mark.parametrize("max_iters", [1, 3])
async def test_preloaded_optimized_state_skips_disk_reads_and_clears_predictor_lms(
    settings, tmp_path, max_iters, caplog
):
    base_program = build_program(settings, [])
    base_program.generate_action.signature = (
        base_program.generate_action.signature.with_instructions(
            "Preloaded optimized workspace prompt"
        )
    )
    path = tmp_path / "optimized.json"
    base_program.save(path)
    state = json.loads(path.read_text(encoding="utf-8"))
    state_snapshot = json.dumps(state, sort_keys=True)
    # Remove file on disk to prove build_program & run_workspace_task never read from disk.
    path.unlink()
    configured = settings.model_copy(
        update={"optimized_program_path": path, "rlm_max_iters": max_iters}
    )

    restored = build_program(configured, [], optimized_state=state)
    assert restored.generate_action.signature.instructions.startswith(
        "Preloaded optimized workspace prompt"
    )
    assert _SUBMISSION_GUIDANCE.strip() in restored.generate_action.signature.instructions
    assert all(predictor.lm is None for predictor in restored.predictors())
    assert json.dumps(state, sort_keys=True) == state_snapshot

    sandbox = _LocalSandbox(tmp_path)
    factory = make_interpreter_factory(sandbox, configured, asyncio.get_running_loop())
    actions = [{"plan": "Finish", "code": "SUBMIT('ok', [])"}]
    if max_iters == 3:
        actions.insert(0, {"plan": "Check", "code": "print('verified')"})
    root_lm = DummyLM(actions)
    sub_lm = DummyLM([{"text": "unused"}])
    telemetry = TurnTelemetry()

    async def emit(_run_id, _event):
        return None

    prediction = await run_workspace_task(
        Workspace(
            configured,
            inputs=WorkspaceInputs(task="Say ok", files_manifest=[], memories=[]),
            interpreter_factory=factory,
            run_id="root",
            emit=emit,
            root_lm=root_lm,
            sub_lm=sub_lm,
            optimized_state=state,
            telemetry=telemetry,
        )
    )
    assert prediction.answer == "ok"
    prompt = json.dumps(root_lm.get_convo(0)[0])
    assert "Failed to deep copy attribute '_user_tools'" not in caplog.text
    assert "Preloaded optimized workspace prompt" in prompt
    assert "On the penultimate" in prompt and "submit by the last action" in prompt
    assert f"1/{max_iters}" in prompt
    assert telemetry.completion == "submit"
    assert telemetry.root_actions == len(actions)


@pytest.mark.skipif(
    os.environ.get("FLEET_RUN_PHASE2_LIVE") != "1", reason="Requires authorized live services"
)
async def test_live_daytona_enforces_worker_deadline():
    settings = Settings()
    async with make_daytona_client(settings) as daytona, ephemeral_sandbox(daytona, settings) as vm:
        loop = asyncio.get_running_loop()
        interpreter = make_interpreter_factory(vm, settings, loop, turn_deadline=loop.time() + 8)()
        try:
            output = await asyncio.to_thread(
                interpreter.execute,
                "import subprocess, sys\n"
                "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                "print(child.pid)",
            )
            assert isinstance(output, str)
            pid = int(output.strip())
            handle = interpreter._handle
            assert handle is not None
            await handle.wait(timeout=15)
            info = await handle.get()
            assert info.state == "terminal" and info.reason == "timed_out"
            assert info.execution_timeout is not None and 0 < info.execution_timeout <= 8
            check_code = (
                "from pathlib import Path\n"
                "import sys\n"
                "p = Path('/proc') / sys.argv[1] / 'stat'\n"
                "assert not p.exists() or p.read_text().rsplit(') ', 1)[1].startswith('Z ')"
            )
            check = await vm.process.run(
                argv=["python", "-c", check_code, str(pid)],
                timeout=5,
                execution_timeout=5,
            )
            assert check.exit_code == 0, check.stderr
        finally:
            await interpreter.abort()


@pytest.mark.skipif(
    os.environ.get("FLEET_RUN_PHASE2_LIVE") != "1", reason="Requires authorized live services"
)
async def test_live_streamed_worker_failure_recovery(monkeypatch):
    class LiveSettings(Settings):
        database_url: str = "postgresql://localhost/unused"
        database_direct_url: str = "postgresql://localhost/unused"

    settings = LiveSettings().model_copy(update={"daytona_exec_timeout_seconds": 3})
    if not settings.mlflow_tracking_uri:
        pytest.skip("Configure the staging MLflow tracking URI")
    mlflow.set_tracking_uri(settings.mlflow_tracking_uri)
    mlflow.set_experiment(settings.mlflow_experiment)

    async with make_daytona_client(settings) as daytona, ephemeral_sandbox(daytona, settings) as vm:
        await vm.fs.write_bytes("/workspace/files/worker-canary.txt", b"fixture", atomic=True)
        factory = make_interpreter_factory(vm, settings, asyncio.get_running_loop())
        probe = factory()
        probe.output_fields = [{"name": "answer"}]

        async def slow_check():
            await asyncio.sleep(3.4)
            return "host-tool-ok"

        probe.tools["slow_check"] = slow_check
        execute = probe.execute
        with mlflow.start_span("fleet.acceptance.worker_recovery") as span:
            try:
                await asyncio.to_thread(probe.start)
                original_worker = probe._handle
                assert original_worker is not None
                open_logs = original_worker.stream_logs
                cursors = []

                async def drop_first_event(*, cursor, encoding):
                    cursors.append(cursor)
                    async with aclosing(open_logs(cursor=cursor, encoding=encoding)) as logs:
                        async for event in logs:
                            yield event
                            if len(cursors) == 1:
                                raise ClientTimeoutError("Simulated stream timeout")

                called = AsyncMock(return_value="cursor resumed")
                probe.tools["probe_resume"] = called
                with monkeypatch.context() as patch:
                    patch.setattr(original_worker, "stream_logs", drop_first_event)
                    assert await asyncio.to_thread(execute, "print(probe_resume())") == (
                        "cursor resumed\n"
                    )
                assert cursors[0] is None and len(cursors) == 2 and cursors[1]
                called.assert_awaited_once()
                assert await asyncio.to_thread(execute, "sentinel = 42; print(sentinel)") == "42\n"
                with pytest.raises(CodeExecutionError, match="ordinary failure"):
                    await asyncio.to_thread(execute, "raise ValueError('ordinary failure')")
                assert await asyncio.to_thread(execute, "print(sentinel)") == "42\n"
                assert await asyncio.to_thread(execute, "print(slow_check())") == "host-tool-ok\n"
                with pytest.raises(CodeExecutionError, match="interpreter context was reset"):
                    await asyncio.to_thread(execute, "import time; time.sleep(20)")
                result = await asyncio.to_thread(
                    execute,
                    "assert 'sentinel' not in globals()\n"
                    "SUBMIT(open('/workspace/files/worker-canary.txt').read())",
                )
                assert result == FinalOutput({"answer": "fixture"})
            finally:
                await probe.abort()
        print(f"worker recovery MLflow trace {span.trace_id}, sandbox {vm.id}")

        child_running = asyncio.Event()
        callbacks = ChildCallbacks(AsyncMock(), AsyncMock())
        callbacks.on_child_start.return_value = uuid4()

        async def emit(_run_id, _event):
            pass

        async def wait_in_child():
            child_running.set()
            await asyncio.Future()

        root_lm = DummyLM([{"plan": "Run the child", "code": "spawn_agent('Wait in the child')"}])
        sub_lm = DummyLM(
            [
                {
                    "plan": "Stage an uncommitted file and wait",
                    "code": "open('/workspace/artifacts/unpublished.txt','w').write('partial')\n"
                    "wait_in_child()",
                }
            ]
        )
        with mlflow.start_span("fleet.acceptance.stop_recursive") as span:
            executing = asyncio.create_task(
                run_workspace_task(
                    Workspace(
                        settings,
                        inputs=WorkspaceInputs(
                            task="Stop while the child is active", files_manifest=[], memories=[]
                        ),
                        interpreter_factory=factory,
                        run_id=str(uuid4()),
                        emit=emit,
                        callbacks=callbacks,
                        root_lm=root_lm,
                        sub_lm=sub_lm,
                        selection=SimpleNamespace(
                            active_skills=(), allowed_tools=("wait_in_child",)
                        ),
                        host_tools={"wait_in_child": wait_in_child},
                    )
                )
            )
            try:
                await asyncio.wait_for(child_running.wait(), 20)
            finally:
                stopping = asyncio.get_running_loop().time()
                executing.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await executing
                elapsed = asyncio.get_running_loop().time() - stopping
                span.set_attribute("fleet.acceptance.stop_seconds", elapsed)
            assert callbacks.on_child_finish.await_args.args[1] == "cancelled"
        mlflow.flush_trace_async_logging()
        trace = mlflow.get_trace(span.trace_id)
        cancelled_cells = [
            cell
            for cell in trace.data.spans
            if cell.attributes.get("daytona.execution.status") == "cancelled"
        ]
        assert len({cell.attributes["daytona.worker_id"] for cell in cancelled_cells}) == 2
        print(f"recursive stop in {elapsed:.3f}s, MLflow trace {span.trace_id}, sandbox {vm.id}")


@pytest.mark.skipif(
    os.environ.get("FLEET_RUN_PHASE2_LIVE") != "1", reason="Requires authorized live services"
)
async def test_live_two_turn_csv(tmp_path):
    """Run on an isolated Daytona v2 sandbox and inspect a local MLflow trace."""
    import mlflow
    import mlflow.dspy

    class LiveSettings(Settings):
        database_url: str = "postgresql://localhost/unused"
        database_direct_url: str = "postgresql://localhost/unused"

    try:
        settings = LiveSettings()
    except ValidationError:
        pytest.skip("Configure backend/.env for Daytona and the generative models")
    if not all(
        value.strip()
        for value in (
            settings.daytona_api_key.get_secret_value(),
            settings.llm_api_key.get_secret_value(),
            settings.llm_model,
            settings.sub_llm_model,
        )
    ):
        pytest.skip("Configure Daytona and host model credentials")
    if not os.environ.get("TYPESAFE_API_KEY", "").strip():
        pytest.skip("Configure the host TYPESAFE_API_KEY for Jev")

    registry = SkillRegistry.load(settings.skills_dir)
    selection = await asyncio.to_thread(select_skills, settings, registry, "Summarize a CSV")
    assert "data-analysis" in {skill.name for skill in selection.active_skills}
    selection = select_skills(settings, registry, "Summarize a CSV", ["@data-analysis"])

    mlflow.set_tracking_uri(f"sqlite:///{tmp_path / 'mlflow.db'}")
    experiment = mlflow.set_experiment(f"phase2-csv-{uuid4()}")
    mlflow.dspy.autolog()
    try:
        async with make_daytona_client(settings) as daytona:
            sandbox = await allocate_session_sandbox(daytona, settings, f"fleet-{uuid4().hex}")
            path = "/workspace/files/sales.csv"
            uploaded = False
            try:
                await prepare_sandbox(sandbox)
                await sandbox.fs.write_bytes(path, b"value\n2\n5\n11\n", atomic=True)
                uploaded = True
                factory = make_interpreter_factory(sandbox, settings, asyncio.get_running_loop())
                events = []

                async def emit(run_id, event):
                    events.append((run_id, event))

                callbacks = ChildCallbacks(AsyncMock(return_value=None), AsyncMock())
                common = dict(
                    interpreter_factory=factory,
                    emit=emit,
                    selection=selection,
                    callbacks=callbacks,
                )
                first = await run_workspace_task(
                    Workspace(
                        settings,
                        run_id="first",
                        inputs=WorkspaceInputs(
                            files_manifest=[{"path": path}],
                            memories=[],
                            task="Use spawn_agent exactly once to compute the CSV sum. "
                            "Tell the child to "
                            "read the file itself. Set a Python global phase2_sentinel = 'first' "
                            "in the root context. Answer with only the integer sum.",
                        ),
                        **common,
                        sub_lm=llm_registry.settings_lm(settings, settings.sub_llm_model),
                        root_lm=llm_registry.settings_lm(settings, settings.llm_model),
                    )
                )
                history = dspy.History.model_validate_json(first.history.model_dump_json())
                second = await run_workspace_task(
                    Workspace(
                        settings,
                        run_id="second",
                        inputs=WorkspaceInputs(
                            prior_turns=[{"user": "Sum the CSV", "assistant": first.answer}],
                            files_manifest=[{"path": path}],
                            memories=[],
                            task="Use Python to verify phase2_sentinel is absent from globals(). "
                            "Then use the prior turn's answer and reply '<sum>; fresh'. "
                            "Do not spawn another child.",
                        ),
                        **common,
                        sub_lm=llm_registry.settings_lm(settings, settings.sub_llm_model),
                        root_lm=llm_registry.settings_lm(settings, settings.llm_model),
                    )
                )
                assert first.answer.strip() == "18" and second.answer.strip() == "18; fresh"
                calls = [
                    call.args[0]
                    for call in callbacks.on_child_start.await_args_list
                    if call.args[0].kind == "subagent"
                ]
                assert len(calls) == 1 and calls[0].depth == 1
                child = calls[0]
                assert ("first", SubagentStartedEvent(child)) in events
                assert (child.id, RunStartedEvent("workspace")) in events
                assert ("first", SubagentCompletedEvent(child.id)) in events
                assert second.history.messages and history.messages != second.history.messages
                assert any("phase2_sentinel" in step["code"] for step in first.trajectory)
                assert any("phase2_sentinel" in step["code"] for step in second.trajectory)
                gate = await consolidate_memory(settings, "Summarize the CSV", first.answer, [])
                assert gate.probability is not None and 0 <= gate.probability <= 1
                assert gate.action in {"insert", "update", "skip"}
            finally:
                try:
                    if uploaded:
                        await sandbox.fs.remove(path)
                finally:
                    await delete_sandbox_by_id(daytona, sandbox.id)
        traces = mlflow.search_traces(
            locations=[experiment.experiment_id], return_type="list", flush=True
        )
        assert mlflow.__version__.startswith("3.18.")
        assert any("RLM" in span.name for trace in traces for span in trace.data.spans)
    finally:
        mlflow.dspy.autolog(disable=True)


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
    registry = SkillRegistry.load(Path(__file__).resolve().parents[1] / "skills")
    monkeypatch.setattr(
        dspy.Predict,
        "forward",
        lambda self, **_: _skill_decisions(
            self,
            dict.fromkeys(expected, 0.9),
        ),
    )
    selection = select_skills(settings, registry, "Continue with the relevant request.", pins)
    assert selection.automatic_available
    assert [skill.name for skill in selection.active_skills] == expected


async def test_production_skills_catalog_and_independent_selection(settings, tmp_path, monkeypatch):
    skills_root = Path(__file__).resolve().parents[1] / "skills"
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
            return _skill_decisions(self, {})
        return _skill_decisions(self, {"chart-visualization": 0.89, "data-analysis": 0.9})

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

    sandbox = _LocalSandbox(tmp_path)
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


async def test_recursive_synthesis_can_recover_a_failed_batch_item(settings, tmp_path):
    class PartiallyFailingLM(DummyLM):
        def __call__(self, prompt=None, **kwargs):
            if prompt == "failed chunk":
                raise dspy.LMError("Synthetic provider failure")
            return ["12" if prompt == "first chunk" else "17"]

    root_lm = DummyLM(
        [
            {
                "plan": "Extract figures concurrently and isolate a partial failure.",
                "code": (
                    "results = llm_query_batched(['first chunk', 'failed chunk'])\n"
                    "assert results == ['12', '[ERROR] Model query failed']\n"
                    "replacement = llm_query('retry chunk')\n"
                    "assert replacement == '17'\n"
                    "SUBMIT(str(int(results[0]) + int(replacement)), [])"
                ),
            }
        ]
    )
    registry = SkillRegistry.load(Path(__file__).resolve().parents[1] / "skills")
    selection = select_skills(settings, registry, "Synthesize chunks", ["recursive-synthesis"])

    async def emit(_run_id, _event):
        pass

    telemetry = TurnTelemetry()
    result = await run_workspace_task(
        Workspace(
            settings,
            inputs=WorkspaceInputs(task="Synthesize chunks", files_manifest=[], memories=[]),
            interpreter_factory=make_interpreter_factory(
                _LocalSandbox(tmp_path), settings, asyncio.get_running_loop()
            ),
            run_id="partial-batch",
            emit=emit,
            selection=selection,
            telemetry=telemetry,
            root_lm=root_lm,
            sub_lm=PartiallyFailingLM([]),
        )
    )
    assert result.answer == "29"
    assert telemetry.sub_lm_queries == 3


async def test_two_pinned_skills_have_complete_instructions_in_first_prompt(settings, tmp_path):
    registry = SkillRegistry.load(tmp_path)
    installed = []
    middle_rule = "Check the synthetic label CEDAR-47 / café."
    second_rule = "Verify the row labeled ALDER-29."
    for name, body in (
        ("first-review", "Inspect the schema.\n" * 30 + middle_rule + "\nCheck edge cases." * 12),
        ("second-review", "Corroborate the totals.\n" * 24 + second_rule),
    ):
        installed.append(
            f"---\nname: {name}\ndescription: Review the output.\n---\n{body}\n".encode()
        )
    selection = select_skills(
        settings,
        registry.with_installed(installed),
        "Review output",
        ["first-review", "second-review"],
    )
    expected = "\n\n".join(f"## {skill.name}\n{skill.body}" for skill in selection.active_skills)
    assert middle_rule not in expected[:500] + expected[-500:]
    root_lm = DummyLM(
        [
            {
                "plan": "Use both checks.",
                "code": (
                    "assert type(active_skills) is str\n"
                    f"assert active_skills == {expected!r}\n"
                    "SUBMIT('CEDAR-47 and ALDER-29', [])"
                ),
            }
        ]
    )

    async def emit(*_):
        pass

    result = await run_workspace_task(
        Workspace(
            settings,
            inputs=WorkspaceInputs(task="Review output", files_manifest=[], memories=[]),
            interpreter_factory=make_interpreter_factory(
                _LocalSandbox(tmp_path), settings, asyncio.get_running_loop()
            ),
            run_id="two-pinned-skills",
            emit=emit,
            selection=selection,
            root_lm=root_lm,
            sub_lm=DummyLM([]),
        )
    )
    prompt = json.dumps(root_lm.get_convo(0)[0], ensure_ascii=False)
    assert middle_rule in prompt and second_rule in prompt
    assert result.answer == "CEDAR-47 and ALDER-29"
    assert json.loads(result.history.model_dump_json())["messages"][0]["active_skills"] == expected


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
            lambda self, **_: _skill_decisions(self, {"long-review": 1.0}),
        )
        selection = select_skills(
            settings, registry.with_installed(installed), "Review output", pins
        )
    expected = "\n\n".join(f"## {skill.name}\n{skill.body}" for skill in selection.active_skills)
    rule_offset = expected.index(rule)
    factory = make_interpreter_factory(
        _LocalSandbox(tmp_path), settings, asyncio.get_running_loop()
    )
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

    skills_root = Path(__file__).resolve().parents[1] / "skills"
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
                "subtasks with spawn_agent and map-reduce chunks with llm_query_batched."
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
                    sub_lm=llm_registry.settings_lm(live_settings, live_settings.sub_llm_model),
                    root_lm=llm_registry.settings_lm(live_settings, live_settings.llm_model),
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
        ("---\nname: broken\ndescription: " + "x" * 1025 + "\n---\nBody", "1024"),
        ("x" * 65537, "64 KiB"),
    ],
)
def test_skill_validation_on_load_and_install(tmp_path, monkeypatch, content, reason):
    monkeypatch.setattr(skills, "bundled_skills_dir", lambda: tmp_path)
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
    monkeypatch.setattr(skills, "bundled_skills_dir", lambda: bundled)
    path = _skill(bundled, "old")
    path.write_text(path.read_text().replace("name: old", "name: another"))
    with pytest.raises(ValueError, match="directory"):
        SkillRegistry.load(bundled)

    configured = tmp_path / "configured"
    configured.mkdir()
    custom = _skill(configured, "old-folder")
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
    _skill(bundled, "web-research")
    monkeypatch.setattr(skills, "bundled_skills_dir", lambda: bundled)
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
    assert skills._host_tools_path(installed) is None
    assert catalog.pin_names()["web-research"] in registry.skills


def test_model_decides_direct_urls_and_preserves_web_tool_availability(settings, monkeypatch):
    from pydantic import SecretStr

    registry = SkillRegistry.load(Path(__file__).resolve().parents[1] / "skills")
    seen = []

    def decide(self, *, task):
        request = json.loads(task)["current_request"]
        seen.append(request)
        scores = {"web-research": 0.9} if "Don't open" not in request else {}
        if "plot" in request:
            scores["chart-visualization"] = 0.88
        return _skill_decisions(self, scores)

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
        return _skill_decisions(self, {"custom-chart": 0.90 if use else 0.03})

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


async def test_turn_telemetry_detects_real_iteration_limit(settings, tmp_path):
    telemetry = TurnTelemetry()
    model = DummyLM(
        [
            {"plan": "Inspect", "code": "print('available evidence')"},
            {"answer": "Partial", "artifact_paths": []},
        ]
    )

    async def emit(*_):
        pass

    result = await run_workspace_task(
        Workspace(
            settings.model_copy(update={"rlm_max_iters": 1, "history_max_chars": 0}),
            inputs=WorkspaceInputs(task="Inspect evidence", files_manifest=[], memories=[]),
            interpreter_factory=make_interpreter_factory(
                _LocalSandbox(tmp_path), settings, asyncio.get_running_loop()
            ),
            run_id="extract",
            emit=emit,
            root_lm=model,
            sub_lm=model,
            telemetry=telemetry,
        )
    )
    assert result.answer == "Partial" and result.history.messages
    assert telemetry.completion == "iteration_limit"
    assert telemetry.root_actions == 1 and telemetry.elapsed_ms is not None


def test_build_program_syncs_dynamic_tool_docs_on_optimized_state_load(settings, tmp_path):
    def spawn_agent(task: str) -> dict:
        """Delegate a workspace subtask."""
        return {"answer": task, "artifact_paths": []}

    def web_search(query: str) -> dict:
        """Search public web sources."""
        return {"results": [query]}

    def stale_tool(value: str) -> str:
        """Legacy compiled-only tool."""
        return value

    # strip_dynamic_tool_docs keeps plain instructions intact, strips tool docs at EOF
    # byte-for-byte, and preserves trailing guidance/GEPA text after the tool-doc block.
    assert strip_dynamic_tool_docs("Plain optimized prompt") == "Plain optimized prompt"
    with_docs = f"Plain optimized prompt{_TOOL_DOCS_HEADER}\n- `stale_tool(value: string)` - Old."
    assert strip_dynamic_tool_docs(with_docs) == "Plain optimized prompt"
    assert "- Always verify units." in strip_dynamic_tool_docs(
        with_docs + "\n- Always verify units."
    )
    trailing_gepa = "GEPA instruction: verify units.\n- keep trailing markdown bullets"
    with_trailing = f"{with_docs}\n\n{_SUBMISSION_GUIDANCE}\n\n{trailing_gepa}"
    stripped_with_trailing = strip_dynamic_tool_docs(with_trailing)
    assert stripped_with_trailing == (
        f"Plain optimized prompt\n\n{_SUBMISSION_GUIDANCE}\n\n{trailing_gepa}"
    )
    assert _TOOL_DOCS_HEADER not in stripped_with_trailing
    assert "stale_tool" not in stripped_with_trailing

    # An unguided artifact receives guidance once when loaded with tools=[]
    # and appends current-turn tool docs when loaded with active tools.
    no_tools_program = build_program(settings, [])
    no_tools_program.generate_action.signature = (
        no_tools_program.generate_action.signature.with_instructions("Compiled base prompt")
    )
    no_tools_state = no_tools_program.dump_state()

    restored_no_tools = build_program(settings, [], optimized_state=no_tools_state)
    expected = "Compiled base prompt\n\n" + "\n".join(
        (_SUBMISSION_GUIDANCE, _ACTION_GUIDANCE, _ACTION_FORMAT_GUIDANCE)
    )
    assert restored_no_tools.generate_action.signature.instructions == expected
    assert all(predictor.lm is None for predictor in restored_no_tools.predictors())

    restored_with_tools = build_program(
        settings, [spawn_agent, web_search], optimized_state=no_tools_state
    )
    with_tools_instructions = restored_with_tools.generate_action.signature.instructions
    assert strip_dynamic_tool_docs(with_tools_instructions) == expected
    assert with_tools_instructions.count(_TOOL_DOCS_HEADER) == 1
    assert "spawn_agent(task: string)" in with_tools_instructions
    assert "web_search(query: string)" in with_tools_instructions
    assert all(predictor.lm is None for predictor in restored_with_tools.predictors())

    # Artifact compiled with stale tools strips stale tool docs and re-appends only current tools.
    stale_program = build_program(settings, [stale_tool, web_search])
    stale_program.generate_action.lm = dspy.LM("openai/compiled-model", api_key="fixture")
    stale_base = strip_dynamic_tool_docs(stale_program.generate_action.signature.instructions)
    stale_path = tmp_path / "stale_optimized.json"
    stale_program.save(stale_path)
    stale_state = json.loads(stale_path.read_text(encoding="utf-8"))

    refreshed = build_program(settings, [spawn_agent], optimized_state=stale_state)
    refreshed_instructions = refreshed.generate_action.signature.instructions
    assert refreshed_instructions.count(_TOOL_DOCS_HEADER) == 1
    assert refreshed_instructions.count("spawn_agent(task: string)") == 1
    assert set(refreshed.tools) == {"spawn_agent"}
    assert all(predictor.lm is None for predictor in refreshed.predictors())
    assert "stale_tool" not in refreshed_instructions
    assert "web_search" not in refreshed_instructions
    assert strip_dynamic_tool_docs(refreshed_instructions) == stale_base

    # Saved state with stale tool docs followed by GEPA trailing text preserves the trailing text
    # and replaces stale tool docs with current runtime tools in canonical order.
    mid_block_program = build_program(settings, [stale_tool])
    mid_block_program.generate_action.signature = (
        mid_block_program.generate_action.signature.append_instructions(
            f"{_SUBMISSION_GUIDANCE}\n\n{trailing_gepa}"
        )
    )
    mid_block_state = mid_block_program.dump_state()
    mid_restored = build_program(settings, [spawn_agent], optimized_state=mid_block_state)
    mid_instructions = mid_restored.generate_action.signature.instructions
    assert "stale_tool" not in mid_instructions
    assert _SUBMISSION_GUIDANCE.strip() in mid_instructions
    assert trailing_gepa in mid_instructions
    assert "spawn_agent(task: string)" in mid_instructions
    assert mid_instructions.index(trailing_gepa) < mid_instructions.index(_TOOL_DOCS_HEADER)

    # Disk-loaded artifact with tools=[] strips stale tool docs completely.
    disk_stripped = build_program(
        settings.model_copy(update={"optimized_program_path": stale_path}), []
    )
    assert disk_stripped.generate_action.signature.instructions == stale_base
    assert _TOOL_DOCS_HEADER not in disk_stripped.generate_action.signature.instructions


async def test_apply_submission_guidance_is_idempotent(settings, tmp_path):
    def spawn_agent(task: str) -> dict:
        """Delegate a workspace subtask."""
        return {"answer": task, "artifact_paths": []}

    program = build_program(settings, [])
    apply_submission_guidance(program)
    once = program.generate_action.signature.instructions
    assert once.count(_SUBMISSION_GUIDANCE.strip()) == 1
    assert once.count(_ACTION_GUIDANCE.strip()) == 1
    assert once.count(_ACTION_FORMAT_GUIDANCE.strip()) == 1

    apply_submission_guidance(program)
    assert program.generate_action.signature.instructions == once
    assert program.generate_action.signature.instructions.count(_SUBMISSION_GUIDANCE.strip()) == 1

    # Canonical ordering when tools are present: _SUBMISSION_GUIDANCE comes before tool docs,
    # survives strip_dynamic_tool_docs(), and round-trips identically to unoptimized runtime.
    with_tools = build_program(settings, [spawn_agent])
    apply_submission_guidance(with_tools)
    with_tools_instructions = with_tools.generate_action.signature.instructions
    assert with_tools_instructions.index(_SUBMISSION_GUIDANCE.strip()) < (
        with_tools_instructions.index(_TOOL_DOCS_HEADER)
    )
    apply_submission_guidance(with_tools)
    assert with_tools.generate_action.signature.instructions == with_tools_instructions

    stripped_for_save = strip_dynamic_tool_docs(with_tools_instructions)
    assert _SUBMISSION_GUIDANCE.strip() in stripped_for_save
    assert _TOOL_DOCS_HEADER not in stripped_for_save

    saved_for_runtime = build_program(settings, [spawn_agent])
    saved_for_runtime.generate_action.signature = (
        saved_for_runtime.generate_action.signature.with_instructions(stripped_for_save)
    )
    reloaded_with_tools = build_program(
        settings, [spawn_agent], optimized_state=saved_for_runtime.dump_state()
    )
    apply_submission_guidance(reloaded_with_tools)
    assert reloaded_with_tools.generate_action.signature.instructions == with_tools_instructions

    # Previously saved state receives the new action guidance alongside its existing budget guide.
    program.generate_action.signature = program.generate_action.signature.with_instructions(
        once.replace(_ACTION_GUIDANCE.strip(), "")
        .replace(_ACTION_FORMAT_GUIDANCE.strip(), "")
        .strip()
    )
    state = program.dump_state()
    root_lm = DummyLM([{"plan": "Submit", "code": "SUBMIT('{\"done\": true}', [])"}])
    sub_lm = DummyLM([{"text": "unused"}])

    async def emit(*_):
        pass

    prediction = await run_workspace_task(
        Workspace(
            settings,
            inputs=WorkspaceInputs(
                task='Return only a JSON object with "done" set to true.',
                files_manifest=[],
                memories=[],
            ),
            interpreter_factory=make_interpreter_factory(
                _LocalSandbox(tmp_path), settings, asyncio.get_running_loop()
            ),
            run_id="idempotent-guidance",
            emit=emit,
            root_lm=root_lm,
            sub_lm=sub_lm,
            optimized_state=state,
        )
    )
    assert json.loads(prediction.answer) == {"done": True}
    prompt = json.dumps(root_lm.get_convo(0)[0])
    assert prompt.count("On the penultimate") == 1
    assert prompt.count("Return the action signature's code field") == 1
    assert prompt.count("SUBMIT(answer, [])") == 1
    assert "Do not copy or regenerate source files" in prompt
    assert prompt.count("Follow the adapter's response format") == 1
    assert "the code string" in prompt
    assert prompt.count("Aim for two Python actions") == 1
    assert "Take more steps when evidence is missing" in prompt
    assert "resolve independent lookups together" in prompt
    assert "submit from computed variables" in prompt
    assert "applies to the answer string" in prompt
    assert "spawn_agent(task: string)" in prompt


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


async def test_stage_workspace_bytes_and_collect_workspace_artifacts(
    tmp_path, monkeypatch, settings
):
    class _StageableLocalSandbox(_LocalSandbox):
        async def upload_file(self, source, destination, *, atomic=False):
            assert atomic
            dest = Path(destination)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(Path(source).read_bytes())

        async def download_file(self, source, destination, **kwargs):
            Path(destination).write_bytes(Path(source).read_bytes())

        async def run(self, *, argv, timeout, execution_timeout):
            if argv[:2] == ["mkdir", "-p"]:
                for directory in argv[2:]:
                    Path(directory).mkdir(parents=True, exist_ok=True)
                return SimpleNamespace(exit_code=0, stdout="")
            return await super().run(
                argv=argv, timeout=timeout, execution_timeout=execution_timeout
            )

    sandbox = _StageableLocalSandbox(tmp_path)
    monkeypatch.setattr("fleet_rlm.interpreter.WORKSPACE", str(tmp_path))
    monkeypatch.setattr("fleet_rlm.interpreter.ARTIFACTS", str(tmp_path / "artifacts"))

    # Pre-populate stale files to verify reset_managed_workspace clears them.
    (tmp_path / "files").mkdir()
    (tmp_path / "artifacts").mkdir()
    (tmp_path / "files" / "stale.txt").write_bytes(b"stale")
    (tmp_path / "artifacts" / "old.txt").write_bytes(b"old")

    # Invalid paths and normalized duplicates are rejected before resetting workspace.
    for bad_files in (
        {"": b"x"},
        {"/etc/passwd": b"x"},
        {"../escape.txt": b"x"},
        {"files/../escape.txt": b"x"},
        {"files/": b"x"},
        {"files//double.csv": b"x"},
        {"files\\win.csv": b"x"},
        {"./dot.csv": b"x"},
        {"dup.csv": b"1", "files/dup.csv": b"2"},
    ):
        with pytest.raises(ValueError, match="workspace input path"):
            await stage_workspace_bytes(sandbox, bad_files, timeout=20)
    assert (tmp_path / "files" / "stale.txt").exists()

    csv_bytes = b"k,v\n1,2\n"
    txt_bytes = b"hello world"
    manifest = await stage_workspace_bytes(
        sandbox,
        {"files/nested/a.txt": txt_bytes, "b.csv": csv_bytes},
        timeout=20,
    )
    assert not (tmp_path / "files" / "stale.txt").exists()
    assert not (tmp_path / "artifacts" / "old.txt").exists()
    assert (tmp_path / "files" / "b.csv").read_bytes() == csv_bytes
    assert (tmp_path / "files" / "nested" / "a.txt").read_bytes() == txt_bytes
    assert manifest == [
        {
            "path": "files/b.csv",
            "kind": "input",
            "sha256": hashlib.sha256(csv_bytes).hexdigest(),
            "size_bytes": len(csv_bytes),
        },
        {
            "path": "files/nested/a.txt",
            "kind": "input",
            "sha256": hashlib.sha256(txt_bytes).hexdigest(),
            "size_bytes": len(txt_bytes),
        },
    ]

    expected = {entry["path"]: (entry["sha256"], entry["size_bytes"]) for entry in manifest}
    expected["files/missing.txt"] = (hashlib.sha256(b"missing").hexdigest(), 7)
    changed = tmp_path / "files" / "b.csv"
    changed.write_bytes(b"x" * len(csv_bytes))
    outside = tmp_path / "unmanaged"
    outside.mkdir()
    (outside / "keep").write_text("keep")
    link = tmp_path / "artifacts" / "linked"
    link.symlink_to(outside)
    retained = await reconcile_managed_workspace(sandbox, expected, timeout=20)
    assert retained == {"files/nested/a.txt"}
    assert not changed.exists()
    assert not link.is_symlink()
    assert (outside / "keep").read_text() == "keep"

    # Collect newly created artifacts; skip known unchanged, oversized, and symlink entries.
    artifacts_root = tmp_path / "artifacts"
    existing = artifacts_root / "existing.txt"
    existing.write_bytes(b"v1")
    report = artifacts_root / "report.json"
    report.write_bytes(b'{"ok": true}')
    nested = artifacts_root / "sub" / "chart.svg"
    nested.parent.mkdir()
    nested.write_bytes(b"<svg/>")
    oversized = artifacts_root / "huge.bin"
    oversized.write_bytes(b"x" * 64)
    (artifacts_root / "linked.json").symlink_to(report)

    known_files = {
        "artifacts/existing.txt": (hashlib.sha256(b"v1").hexdigest(), 2),
        "files/b.csv": (hashlib.sha256(csv_bytes).hexdigest(), len(csv_bytes)),
    }
    with pytest.raises(ArtifactScanLimit, match="6 bytes hashed"):
        await collect_workspace_artifacts(
            sandbox,
            known_files,
            settings=settings.model_copy(update={"artifact_scan_max_bytes": 6}),
        )
    # Even artifacts omitted from verifier memory count against the publication budget.
    for field in ("artifact_max_files", "artifact_max_file_bytes", "artifact_max_total_bytes"):
        with pytest.raises(ArtifactPublicationLimit):
            await collect_workspace_artifacts(
                sandbox, known_files, settings=settings.model_copy(update={field: 1}), max_bytes=32
            )
    collected = await collect_workspace_artifacts(
        sandbox, known_files, settings=settings, max_bytes=32
    )
    assert collected == {
        "artifacts/report.json": b'{"ok": true}',
        "artifacts/sub/chart.svg": b"<svg/>",
    }

    # Overwriting a known artifact causes it to be collected on the next scan.
    existing.write_bytes(b"v2-updated")
    collected_after_update = await collect_workspace_artifacts(
        sandbox, known_files, settings=settings, max_bytes=32
    )
    assert collected_after_update["artifacts/existing.txt"] == b"v2-updated"

    # Staging empty dict resets /workspace and returns [].
    assert await stage_workspace_bytes(sandbox, {}, timeout=20) == []
    assert list((tmp_path / "files").iterdir()) == []
    assert list((tmp_path / "artifacts").iterdir()) == []


async def test_verify_staged_file_rejects_tampered_symlink_fifo_and_size_mismatch(tmp_path):
    sandbox = _LocalSandbox(tmp_path)
    regular = tmp_path / "verified.csv"
    content = b"col\n42\n"
    regular.write_bytes(content)
    digest = hashlib.sha256(content).hexdigest()

    await verify_staged_file(sandbox, str(regular), digest, len(content), timeout=10)

    # Modified bytes with identical length fail SHA-256 verification.
    regular.write_bytes(b"col\n99\n")
    with pytest.raises(SandboxStartupError, match="integrity"):
        await verify_staged_file(sandbox, str(regular), digest, len(content), timeout=10)

    # Size mismatch fails before hashing.
    regular.write_bytes(content + b"extra")
    with pytest.raises(SandboxStartupError, match="integrity"):
        await verify_staged_file(sandbox, str(regular), digest, len(content), timeout=10)

    # Symlink to a valid regular file is refused by O_NOFOLLOW.
    regular.write_bytes(content)
    link = tmp_path / "linked.csv"
    link.symlink_to(regular)
    with pytest.raises(SandboxStartupError, match="integrity"):
        await verify_staged_file(sandbox, str(link), digest, len(content), timeout=10)

    # FIFO is refused immediately by O_NONBLOCK + S_ISREG without blocking.
    fifo = tmp_path / "pipe.csv"
    os.mkfifo(fifo)
    with pytest.raises(SandboxStartupError, match="integrity"):
        await verify_staged_file(sandbox, str(fifo), digest, 0, timeout=5)


@pytest.mark.parametrize("case", ["single_cell", "disagreement", "xml_fallback", "file_backed"])
async def test_validated_calculation_submission(settings, tmp_path, monkeypatch, case):
    tmp_path.joinpath("prices.csv").write_text("2,8,3\n")
    code = """
from itertools import accumulate, product
from pathlib import Path

states = {1: 0}
for price in prices:
    states = {
        end: min(cost + price * (2 + end - start)
                 for start, cost in states.items() if abs(end - start) <= 1)
        for end in range(3)
    }
dp = states[1]
exhaustive = min(
    sum(price * (2 + action) for price, action in zip(prices, actions))
    for actions in product((-1, 0, 1), repeat=len(prices))
    if sum(actions) == 0 and all(0 <= level <= 2 for level in accumulate(actions, initial=1))
)
"""
    if case == "disagreement":
        code += "dp += 1\n"
    code += """
assert dp == exhaustive, "Solvers disagree"
Path("artifacts").mkdir()
Path("artifacts/dispatch.csv").write_text(f"cost\\n{dp}\\n")
Path("artifacts/summary.md").write_text(f"# Validated cost\\n{dp}\\n")
SUBMIT(str(dp), ["artifacts/dispatch.csv", "artifacts/summary.md"])
"""
    if case == "file_backed":
        responses = [
            "<plan>Read the supplied prices.</plan><code>from pathlib import Path\n"
            "prices = [int(x) for x in Path('prices.csv').read_text().split(',')]\n"
            "print(prices)</code>",
            f"<plan>Validate and submit.</plan><code>{code}</code>",
        ]
    else:
        code = "prices = (2, 8, 3)\n" + code
        responses = [f"<plan>Validate and submit.</plan><code>{code}</code>"]
        if case == "disagreement":
            responses.append(
                "<plan>Report failed validation.</plan><code>SUBMIT('Solvers disagree', [])</code>"
            )
        elif case == "xml_fallback":
            responses = [
                "<answer>20</answer><artifact_paths>[]</artifact_paths>",
                json.dumps({"plan": "Validate and submit.", "code": code}),
            ]

    lm = DummyLM([{"text": response} for response in responses])
    monkeypatch.setattr(lm, "_format_answer_fields", lambda fields: fields["text"])
    events = []

    async def emit(_run_id, event):
        events.append(event)

    task = "Find the minimum cost and validate it independently."
    registry = SkillRegistry.load(Path(__file__).resolve().parents[1] / "skills")
    selection = select_skills(settings, registry, task, ["scientific-computing"])
    with dspy.context(adapter=dspy.XMLAdapter()):
        prediction = await run_workspace_task(
            Workspace(
                settings,
                inputs=WorkspaceInputs(task=task, files_manifest=[], memories=[]),
                interpreter_factory=make_interpreter_factory(
                    _LocalSandbox(tmp_path), settings, asyncio.get_running_loop()
                ),
                run_id="validated-calculation",
                emit=emit,
                selection=selection,
                root_lm=lm,
                sub_lm=DummyLM([]),
            )
        )

    assert len(lm.history) == len(responses)
    prompt = json.dumps(lm.get_convo(0)[0], ensure_ascii=False)
    assert "compare full validated action sequences in Python" in prompt
    assert "use that exact sentence in both report and `SUBMIT`" in prompt
    if case == "disagreement":
        assert prediction.answer == "Solvers disagree"
        assert prediction.artifact_paths == []
        assert not tmp_path.joinpath("artifacts").exists()
        assert any(isinstance(event, PythonExecFailedEvent) for event in events)
    else:
        assert prediction.answer == "20"
        assert prediction.artifact_paths == ["artifacts/dispatch.csv", "artifacts/summary.md"]
        assert tmp_path.joinpath("artifacts/dispatch.csv").read_text() == "cost\n20\n"
        assert tmp_path.joinpath("artifacts/summary.md").read_text() == "# Validated cost\n20\n"


@pytest.fixture
def dispatch_prompt():
    return (
        "Analyze this synthetic eight-hour microgrid scheduling problem using Python in the "
        "workspace. Demand by hour is [3, 4, 5, 4, 3, 5, 4, 3], solar generation is "
        "[0, 0, 2, 5, 6, 2, 0, 0], and grid prices in cents per energy unit are "
        "[12, 15, 22, 30, 18, 42, 35, 13]. A battery holds 0–3 units, starts and ends "
        "at 1 unit, and can charge 1, idle, or discharge 1 each hour. For action a in "
        "{-1, 0, 1}, with positive values charging, hourly cost is price × "
        "max(0, demand − solar + a) + 2 × abs(a). Excess energy can be spilled, "
        "and there is no export revenue.\n\n"
        "Use dynamic programming to find the minimum-cost dispatch for the base case and for "
        "a sensitivity case where hour 6 grid price drops from 42 to 20. Break cost ties by "
        "taking the lexicographically smallest action sequence, using -1 < 0 < 1. "
        "Independently verify each optimum by exhaustive enumeration of all 3^8 action sequences. "
        "Compare both with their no-battery baselines, report savings in cents and percent, "
        "and explain what changed in the dispatch. Save the per-hour results for both scenarios "
        "to artifacts/microgrid_dispatch.csv and the short findings and validation to "
        "artifacts/microgrid_summary.md. Use only the supplied data and standard-library Python, "
        "and link both artifacts in the chat response."
    )


@pytest.mark.parametrize(
    ("case", "model_name"),
    [
        ("xml", None),
        ("xml", "openai/gpt-4.1"),
        ("json_recovery", None),
        ("python_recovery", None),
        ("exhausted", None),
    ],
)
async def test_bounded_dispatch_uses_native_rlm(
    settings, tmp_path, monkeypatch, dispatch_prompt, case, model_name
):
    dispatch = parse_dispatch_request(dispatch_prompt)
    assert dispatch is not None
    assert parse_dispatch_request(dispatch_prompt + " Also browse for real-time grid data.") is None
    assert parse_dispatch_request(dispatch_prompt.replace("drops from 42", "drops from 43")) is None
    xml = f"<plan>Solve and submit.</plan><code>{DISPATCH_ACTION}</code>"
    wrong = "<plan>Solve.</plan><code>print([12, 15] * 2 + 2)</code>"
    responses = {
        "xml": [xml],
        "json_recovery": [
            "```python\nSUBMIT(*solve_dispatch(dispatch_inputs))\n```",
            json.dumps({"plan": "Submit.", "code": DISPATCH_ACTION}),
        ],
        "python_recovery": [wrong, xml],
        "exhausted": [wrong, wrong],
    }[case]
    lm = DummyLM([{"text": response} for response in responses])
    monkeypatch.setattr(lm, "_format_answer_fields", lambda fields: fields["text"])
    if model_name is not None:

        def resolve_model(resolved_settings, name):
            assert resolved_settings is settings and name == model_name
            return lm

        monkeypatch.setattr("fleet_rlm.llm_registry.settings_lm", resolve_model)
    budget = ModelCallBudget()
    budget.claim("skill")
    telemetry = TurnTelemetry()
    events = []
    activity = RunActivity(prompt=dispatch_prompt)

    async def emit(_run_id, event):
        events.append(event)

    work = run_workspace_task(
        Workspace(
            settings,
            inputs=WorkspaceInputs(task=dispatch_prompt, files_manifest=[], memories=[]),
            interpreter_factory=make_interpreter_factory(
                _LocalSandbox(tmp_path),
                settings,
                asyncio.get_running_loop(),
                dispatch=dispatch,
            ),
            run_id="bounded-dispatch",
            **action_options(dispatch),
            emit=emit,
            telemetry=telemetry,
            activity=activity,
            root_lm=llm_registry.settings_lm(settings, model_name) if model_name else lm,
            sub_lm=DummyLM([]),
            budget=budget,
        )
    )
    with tracing.without_tracing():
        if case == "exhausted":
            with pytest.raises(ModelBudgetExceeded):
                await work
        else:
            result = await work
            assert telemetry.completion == "submit"
            assert result.artifact_paths == [dispatch.csv_path, dispatch.report_path]
            assert "same dispatch" in result.answer and "6,561 candidates" in result.answer
            assert "Cost 392 cents" in result.answer and "Cost 348 cents" in result.answer
            assert "same dispatch" in (tmp_path / dispatch.report_path).read_text()
            assert len((tmp_path / dispatch.csv_path).read_text().splitlines()) == 17
    assert len(lm.history) == len(responses)
    assert budget.allows("memory_gate") == (case == "xml")
    assert budget.attributes()["fleet.model_budget.used"] == 1 + len(responses)
    if case == "exhausted":
        assert not (tmp_path / "artifacts").exists()
    if case == "python_recovery":
        assert any(isinstance(event, PythonExecFailedEvent) for event in events)
    if case == "xml":
        predict = next(row for row in activity.rows() if row["kind"] == "predict")
        evidence = predict["evidence"]
        assert evidence["signature"]["outputs"][-1] == {"name": "code", "type": "str"}
        assert any(field["name"] == "variables_info" for field in evidence["signature"]["inputs"])
        assert evidence["inputs"]["task"].startswith(dispatch_prompt[:500])
        assert evidence["inputs"]["task"].endswith(dispatch_prompt[-500:])
        assert evidence["note"] == {"source": "Declared action note", "text": "Solve and submit."}
        assert "solve_dispatch(dispatch_inputs)" in evidence["python"]["code"]
        assert evidence["python"]["submission"] is True
        assert evidence["python"]["result"]["artifact_paths"] == [
            dispatch.csv_path,
            dispatch.report_path,
        ]


def test_activity_projects_declared_output_without_native_thinking():
    from fleet_rlm.activity import redact_evidence, response_values

    response = Response(
        id=None,
        model="fixture/model",
        finish_reason="stop",
        message=Message.assistant(
            [
                ThinkingPart(text="opaque-marker"),
                TextPart(
                    text="<think>private-marker</think><code>print('host-token-marker')</code>"
                ),
            ]
        ),
        usage=Usage(),
    )
    projected = redact_evidence(response_values(response), ("host-token-marker",))
    assert projected == {"Finish reason": "stop", "code": "print('[REDACTED]')"}


@pytest.mark.parametrize("count", [3, 10, 12])
def test_dispatch_solver_rejects_malformed_input_shape(count):
    with pytest.raises(ValueError, match="Expected 11 dispatch inputs"):
        dispatch_solver.solve_dispatch((None,) * count)


def test_dispatch_solver_checks_changed_schedules_and_disagreement(tmp_path, monkeypatch):
    paths = (tmp_path / "dispatch.csv", tmp_path / "summary.md")
    args = ((2, 2, 2), (0, 0, 0), (2, 8, 3), 2, 1, 1, 0, 2, 1, *paths)
    answer, _ = dispatch_solver.solve_dispatch(args)
    assert "The dispatch changes at hours" in answer
    assert "The dispatch changes at hours" in paths[1].read_text()
    output = tmp_path / "rejected"
    monkeypatch.setattr(dispatch_solver, "_dynamic_program", lambda *_: (0, (0, 0, 0)))
    with pytest.raises(ValueError, match="Dispatch validation failed"):
        dispatch_solver.solve_dispatch((*args[:-2], output / "out.csv", output / "out.md"))
    assert not output.exists()


async def test_dispatch_memory_has_no_distillation_without_a_slot(settings, monkeypatch):
    budget = ModelCallBudget()
    budget.claim("skill")
    budget.claim("action")
    lm = AsyncMock(return_value=[])
    monkeypatch.setattr(dspy.BaseLM, "acall", lm)
    calls = []

    async def predict(self, **kwargs):
        calls.append(self.signature)
        await kwargs["lm"].acall("gate")
        return SimpleNamespace(
            worth_saving=SimpleNamespace(value=True, probability=1),
            action=SimpleNamespace(value="insert"),
            scope=SimpleNamespace(value="session"),
        )

    monkeypatch.setattr(dspy.Predict, "aforward", predict)
    save = AsyncMock()
    candidate = await consolidate_memory(
        settings, "dispatch", "verified", [], on_save=save, budget=budget
    )
    assert candidate.action == "skip" and calls == [MemoryGate]
    assert budget.attributes()["fleet.model_budget.skipped"] == ["memory_distill"]
    save.assert_not_awaited()


def test_dispatch_budget_preserves_native_decision_requests(settings):
    lm = dspy.LM(settings.decision_model)
    assert lm.supports_decision_requests is True
    assert budgeted_model(lm, ModelCallBudget(), "skill").supports_decision_requests is True


def test_session_select_defers_legacy_history_json():
    from sqlalchemy import select

    from fleet_rlm.db import Session

    assert "history_json" not in str(select(Session).compile())
