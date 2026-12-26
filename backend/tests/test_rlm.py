"""The workspace program: history, instructions, recursion and submission."""

import asyncio
import base64
import datetime
import decimal
import enum
import json
import os
import sys
import time
import typing
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import dspy
import pytest
from dspy.clients.call_context import stream_emitted
from dspy.lm15 import ImagePart, Message, Response, TextPart, Usage
from dspy.predict import rlm as dspy_rlm
from dspy.primitives.facade import SandboxSession
from dspy.primitives.sandbox_guest import GuestValues, HostTool, Wire
from dspy.utils import BaseCallback
from dspy.utils.dummies import DummyLM
from dspy.utils.exceptions import AdapterParseError, LMUnexpectedError
from pydantic import ValidationError
from support.sandbox import LocalSandbox
from support.skills import write_skill

from fleet_rlm import llm
from fleet_rlm.agent import (
    Workspace,
    WorkspaceInputs,
    _parse_submission,
    _submission_event_output,
    _summarize_query_argument,
    run_workspace_task,
)
from fleet_rlm.config import Settings
from fleet_rlm.dspy_internals import SUB_AGENT_INSTRUCTIONS
from fleet_rlm.interpreter import (
    allocate_session_sandbox,
    delete_sandbox_by_id,
    make_daytona_client,
    make_interpreter_factory,
    prepare_sandbox,
)
from fleet_rlm.memory import consolidate_memory
from fleet_rlm.resources import BACKEND_ROOT
from fleet_rlm.rlm import (
    DelegationBudget,
    TurnTelemetry,
    WorkspaceAdapter,
    bind_program,
    build_program,
    strip_dynamic_tool_docs,
)
from fleet_rlm.rlm.adapter import _as_xml
from fleet_rlm.rlm.program import (
    _ACTION_FORMAT_GUIDANCE,
    _ACTION_GUIDANCE,
    _SUBMISSION_GUIDANCE,
    _TOOL_DOCS_HEADER,
    WorkspaceTask,
    apply_submission_guidance,
)
from fleet_rlm.skills import (
    SkillRegistry,
    select_skills,
)
from fleet_rlm.tools import (
    PythonExecCompletedEvent,
    PythonExecFailedEvent,
    PythonExecStartedEvent,
    RunResultEvent,
    RunStartedEvent,
    SubagentCompletedEvent,
    SubagentStartedEvent,
)
from fleet_rlm.ui_stream import UiStream


def test_optimized_state_keeps_fleets_guidance(settings):
    program = build_program(settings, [])
    program.generate_action.signature = program.generate_action.signature.with_instructions(
        "Optimized workspace prompt"
    )
    restored = build_program(settings, [], optimized_state=program.dump_state())
    expected = "Optimized workspace prompt\n\n" + "\n".join(
        (_SUBMISSION_GUIDANCE, _ACTION_GUIDANCE, _ACTION_FORMAT_GUIDANCE)
    )
    assert restored.generate_action.signature.instructions == expected


async def test_each_step_sees_every_earlier_step_in_full(settings, tmp_path):
    model = DummyLM(
        [
            {"plan": "First", "code": "print('a' * 9_000)"},
            {"plan": "Second", "code": "print('b' * 9_000)"},
            {"plan": "Fail", "code": "1 / 0"},
            {"plan": "Submit", "code": "SUBMIT('Done', [])"},
        ]
    )
    await run_workspace_task(
        Workspace(
            settings,
            inputs=WorkspaceInputs(task="Compare", files_manifest=[], memories=[]),
            interpreter_factory=make_interpreter_factory(
                LocalSandbox(tmp_path), settings, asyncio.get_running_loop()
            ),
            run_id="steps",
            emit=AsyncMock(),
            root_lm=model,
            sub_lm=model,
        )
    )
    prompt = json.dumps(model.get_convo(3)[0])
    assert "a" * 9_000 in prompt and "b" * 9_000 in prompt and "ZeroDivisionError" in prompt
    assert "Use markdown code block" not in prompt


CODE = "import os\nprint(os.listdir('files'))"


def dsml(body: str, name: str = "code") -> str:
    """DeepSeek's tool-call markup, as the provider returned it."""
    call = f'<｜DSML｜ invoke name="{name}">\n{body}</｜DSML｜ invoke>'
    return f"<｜DSML｜ calls>\n{call}\n</｜DSML｜ calls>"


def parameter(name: str, value: str = CODE) -> str:
    return f'<｜DSML｜ parameter name="{name}" string="true">{value}</｜DSML｜ parameter>\n'


FENCED = f"```python\n{CODE}\n```"


@pytest.mark.parametrize(
    "reply",
    [
        f"<code>\n{CODE}\n</code>",
        dsml(parameter("code")),
        dsml(parameter("content")),
        dsml(parameter("input", f"\n{CODE}\n")),
        dsml(f"{CODE}\n</｜DSML｜ parameter>\n"),
        "Let me list the files first.\n\n" + dsml(parameter("code")),
        f"<code>\n{CODE}\n</code>\n</｜DSML｜ parameter>\n</｜DSML｜ invoke>\n</｜DSML｜ calls>",
        f"<code>\n{CODE}\n</｜｜DSML｜｜ parameter>\n</｜｜DSML｜｜ invoke>\n</｜｜DSML｜｜ calls>",
        FENCED,
    ],
)
def test_adapter_reads_code_in_the_wrong_wrapper(reply):
    parsed = WorkspaceAdapter().parse(dspy.Signature("task -> code"), reply)
    assert parsed["code"].strip() == CODE


@pytest.mark.parametrize(
    "reply",
    [
        "The files hold 42 rows.",
        # An invented tool result, and a shell command.
        dsml(f"<code>\n{CODE}\n</code>\n</｜DSML｜ parameter>\n", name="repl_output"),
        dsml(parameter("command", "cat files/sales.csv")),
        # Two values or two calls: which one to run is a guess.
        dsml(parameter("code") + parameter("code", "print(2)")),
        dsml(parameter("code")) + "\n" + dsml(parameter("code", "print(2)")),
        # Prose around a block can claim a result that no code produced.
        f"All 48 records are valid.\n\n{FENCED}",
        f"{FENCED}\n\nThe total is 42.",
        f"{FENCED}\n\nLet's run it.\n\n{FENCED}",
        "```text\nThe total is 42.\n```",
    ],
)
def test_adapter_rejects_what_is_not_one_piece_of_code(reply):
    with pytest.raises(AdapterParseError):
        WorkspaceAdapter().parse(dspy.Signature("task -> code"), reply)


def test_adapter_leaves_markup_inside_code_alone():
    code = f"sample = {dsml(parameter('code', 'print(1)'))!r}\nprint(sample)"
    parsed = WorkspaceAdapter().parse(dspy.Signature("task -> code"), f"<code>\n{code}\n</code>")
    assert parsed["code"].strip() == code


@pytest.mark.parametrize(
    ("replies", "outcome"),
    [
        ([dsml(parameter("code"))], CODE),
        ([FENCED], CODE),
        (["I'll look first.", json.dumps({"code": CODE})], CODE),
        # DSPy's JSON fallback gets the same wrappers back, so it reads them too.
        (["I'll look first.", dsml(parameter("code"))], CODE),
        (["I'll look first.", FENCED], CODE),
        (["I'll look first.", "I'll look first."], AdapterParseError),
        ([RuntimeError("provider failed")], LMUnexpectedError),
        (["visible"], AdapterParseError),
    ],
)
def test_action_model_calls(replies, outcome, monkeypatch):
    requests = []

    class Engine:
        def complete(self, request):
            requests.append(request)
            reply = replies[len(requests) - 1]
            if isinstance(reply, Exception):
                raise reply
            if reply == "visible":
                stream_emitted()  # Text the user has seen cannot be replaced by a retry.
            return Response(
                id=None,
                model=request.model,
                message=Message.assistant(reply),
                finish_reason="stop",
                usage=Usage(),
            )

    lm = dspy.LM(
        "openai/deepseek/deepseek-v4.1-flash", model_type="chat", api_key="test", cache=False
    )
    monkeypatch.setattr("dspy.clients.execution._engine", lambda *_: (Engine(), "openai"))
    inputs = {"history": dspy.History(messages=[]), "variables_info": "", "iteration": "1/20"}
    with dspy.context(lm=lm, adapter=WorkspaceAdapter()):
        action = dspy.RLM("task -> answer").generate_action
        if isinstance(outcome, str):
            assert action(**inputs).code.strip() == outcome
        else:
            with pytest.raises(outcome):
                action(**inputs)
    assert len(requests) == len(replies)


@pytest.mark.parametrize("wrapped", [False, True])
def test_benchmark_reads_only_the_rlm_subtree(monkeypatch, wrapped):
    monkeypatch.syspath_prepend(BACKEND_ROOT.parent / "scripts")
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


async def test_a_child_gets_neither_the_conversation_nor_the_instructions(settings, tmp_path):
    loop = asyncio.get_running_loop()
    sandbox = LocalSandbox(tmp_path)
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
    telemetry = TurnTelemetry()
    result = await run_workspace_task(
        Workspace(
            settings,
            inputs=WorkspaceInputs(
                task="Sum",
                files_manifest=[],
                memories=[],
                prior_turns=[{"user": "a", "assistant": "b"}],
                project_instructions="Answer in euros.",
            ),
            run_id="root",
            interpreter_factory=make_interpreter_factory(
                sandbox, settings, loop, turn_deadline=loop.time() + 60
            ),
            emit=AsyncMock(),
            root_lm=root,
            sub_lm=sub,
            telemetry=telemetry,
        )
    )
    assert (result.answer, result.artifact_paths) == ("7", ["artifacts/sum.txt"])
    assert len(result.history.messages) == 2
    assert telemetry.max_child_depth == telemetry.child_rlms == telemetry.python_errors == 1
    assert (telemetry.root_actions, telemetry.completion) == (2, "submit")
    assert "spawn_agent" in json.dumps(root.get_convo(0))
    assert len(sandbox.contexts) == 2 and set(sandbox.contexts) == set(sandbox.deleted)


async def test_native_rlm_recursion_and_history_round_trip(settings, tmp_path):
    settings = settings.model_copy(update={"rlm_max_depth": 1})
    sandbox = LocalSandbox(tmp_path)
    loop = asyncio.get_running_loop()
    factory = make_interpreter_factory(sandbox, settings, loop, turn_deadline=loop.time() + 60)
    (tmp_path / "sales.csv").write_text("value\n2\n5\n", encoding="utf-8")
    write_skill(tmp_path, "csv")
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
        events.append((run_id, event))

    common = dict(
        interpreter_factory=factory,
        emit=emit,
        root_lm=root_lm,
        sub_lm=sub_lm,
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
    child, nested_child = [
        event.child for _, event in events if isinstance(event, SubagentStartedEvent)
    ]
    assert (child.parent_id, child.kind) == ("root", "subagent")
    assert (nested_child.parent_id, nested_child.kind) == (child.id, "llm_query")
    assert events[0] == ("root", RunStartedEvent("workspace"))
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


@pytest.mark.parametrize("max_iters", [1, 3])
async def test_a_turn_runs_an_optimized_state_without_changing_it(
    settings, tmp_path, max_iters, caplog
):
    base_program = build_program(settings, [])
    base_program.generate_action.signature = (
        base_program.generate_action.signature.with_instructions(
            "Preloaded optimized workspace prompt"
        )
    )
    state = base_program.dump_state()
    state_snapshot = json.dumps(state, sort_keys=True)
    configured = settings.model_copy(update={"rlm_max_iters": max_iters})

    restored = build_program(configured, [], optimized_state=state)
    assert restored.generate_action.signature.instructions.startswith(
        "Preloaded optimized workspace prompt"
    )
    assert _SUBMISSION_GUIDANCE.strip() in restored.generate_action.signature.instructions
    assert all(predictor.lm is None for predictor in restored.predictors())
    assert json.dumps(state, sort_keys=True) == state_snapshot

    sandbox = LocalSandbox(tmp_path)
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
async def test_live_two_turn_csv(tmp_path):
    """Run on an isolated Daytona v2 sandbox and inspect a local MLflow trace."""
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

                common = dict(
                    interpreter_factory=factory,
                    emit=emit,
                    selection=selection,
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
                        sub_lm=llm.settings_lm(settings, settings.sub_llm_model),
                        root_lm=llm.settings_lm(settings, settings.llm_model),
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
                        sub_lm=llm.settings_lm(settings, settings.sub_llm_model),
                        root_lm=llm.settings_lm(settings, settings.llm_model),
                    )
                )
                assert first.answer.strip() == "18" and second.answer.strip() == "18; fresh"
                (child,) = [
                    event.child
                    for _, event in events
                    if isinstance(event, SubagentStartedEvent) and event.child.kind == "subagent"
                ]
                assert child.parent_id == "first"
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
        assert tuple(int(part) for part in mlflow.__version__.split(".")[:2]) >= (3, 18)
        assert any("RLM" in span.name for trace in traces for span in trace.data.spans)
    finally:
        mlflow.dspy.autolog(disable=True)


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
    registry = SkillRegistry.load(BACKEND_ROOT / "skills")
    selection = select_skills(settings, registry, "Synthesize chunks", ["recursive-synthesis"])

    async def emit(_run_id, _event):
        pass

    telemetry = TurnTelemetry()
    result = await run_workspace_task(
        Workspace(
            settings,
            inputs=WorkspaceInputs(task="Synthesize chunks", files_manifest=[], memories=[]),
            interpreter_factory=make_interpreter_factory(
                LocalSandbox(tmp_path), settings, asyncio.get_running_loop()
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
                LocalSandbox(tmp_path), settings, asyncio.get_running_loop()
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
            settings.model_copy(update={"rlm_max_iters": 1}),
            inputs=WorkspaceInputs(task="Inspect evidence", files_manifest=[], memories=[]),
            interpreter_factory=make_interpreter_factory(
                LocalSandbox(tmp_path), settings, asyncio.get_running_loop()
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


def test_build_program_syncs_dynamic_tool_docs_on_optimized_state_load(settings):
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
    stale_state = stale_program.dump_state()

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

    # With no tools, stale tool docs go completely.
    stripped = build_program(settings, [], optimized_state=stale_state)
    assert stripped.generate_action.signature.instructions == stale_base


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
                LocalSandbox(tmp_path), settings, asyncio.get_running_loop()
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
    registry = SkillRegistry.load(BACKEND_ROOT / "skills")
    selection = select_skills(settings, registry, task, ["scientific-computing"])
    with dspy.context(adapter=dspy.XMLAdapter()):
        prediction = await run_workspace_task(
            Workspace(
                settings,
                inputs=WorkspaceInputs(task=task, files_manifest=[], memories=[]),
                interpreter_factory=make_interpreter_factory(
                    LocalSandbox(tmp_path), settings, asyncio.get_running_loop()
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


def test_adapter_fires_parse_callbacks_once_and_guards_non_code_signatures():
    class ParseCounter(BaseCallback):
        def __init__(self) -> None:
            self.starts = 0
            self.ends = 0

        def on_adapter_parse_start(self, call_id, instance, inputs):
            self.starts += 1

        def on_adapter_parse_end(self, call_id, outputs, exception=None):
            self.ends += 1

    code_sig = dspy.Signature("task -> code")
    answer_sig = dspy.Signature("question -> answer")

    # 1. Normal WorkspaceAdapter parse fires exactly 1 start/end pair.
    counter = ParseCounter()
    with dspy.context(callbacks=[counter]):
        assert WorkspaceAdapter().parse(code_sig, FENCED)["code"].strip() == CODE
    assert (counter.starts, counter.ends) == (1, 1)

    # 2. JSON fallback direct JSON parse fires exactly 1 start/end pair.
    counter = ParseCounter()
    fallback = WorkspaceAdapter()._make_json_adapter_fallback()
    with dspy.context(callbacks=[counter]):
        assert fallback.parse(code_sig, json.dumps({"code": CODE}))["code"].strip() == CODE
    assert (counter.starts, counter.ends) == (1, 1)

    # 3. JSON fallback -> XML fallback parse fires exactly 1 start/end pair.
    counter = ParseCounter()
    with dspy.context(callbacks=[counter]):
        assert fallback.parse(code_sig, FENCED)["code"].strip() == CODE
    assert (counter.starts, counter.ends) == (1, 1)

    # 4. Double failure in JSON fallback still fires exactly 1 start/end pair.
    counter = ParseCounter()
    with dspy.context(callbacks=[counter]), pytest.raises(AdapterParseError):
        fallback.parse(code_sig, "not json or xml")
    assert (counter.starts, counter.ends) == (1, 1)

    # 5. Signatures without a `code` output field are never rewritten by _as_xml.
    assert _as_xml(answer_sig, FENCED) == FENCED
    assert _as_xml(answer_sig, dsml(parameter("code"))) == dsml(parameter("code"))
    with pytest.raises(AdapterParseError):
        WorkspaceAdapter().parse(answer_sig, FENCED)


def test_sub_agent_instructions_advertise_spawn_agent_not_blocked_dspy_rlm(settings, tmp_path):
    factory = make_interpreter_factory(LocalSandbox(tmp_path), settings, asyncio.new_event_loop())
    try:
        with dspy.context(interpreter_factory=factory):
            chat_program = build_program(settings, [])
        chat_instructions = chat_program.generate_action.signature.instructions
        assert "dspy.RLM(" not in chat_instructions
        assert "spawn_agent(task)" in chat_instructions
        assert "dspy.Predict(" in chat_instructions
        assert "dspy.ChainOfThought(" in chat_instructions
        assert "dspy.ReAct(" in chat_instructions

        # Optimizer path: built outside dspy.context, then bound under Daytona factory.
        ready_program = build_program(settings, [])
        bound = bind_program(ready_program, [])
        resolved = bound._action_signature_for_current_factory(factory, SUB_AGENT_INSTRUCTIONS)
        assert resolved.instructions == chat_instructions

        # Legacy saved state still carrying stock SUB_AGENT_INSTRUCTIONS is upgraded on load.
        legacy_program = build_program(settings, [])
        legacy_state = legacy_program.dump_state()
        legacy_state["generate_action"]["signature"]["instructions"] = (
            legacy_state["generate_action"]["signature"]["instructions"].replace(
                "spawn_agent(task)", "legacy"
            )
            + SUB_AGENT_INSTRUCTIONS
        )
        upgraded = build_program(settings, [], optimized_state=legacy_state)
        assert "dspy.RLM(" not in upgraded.generate_action.signature.instructions
        assert "spawn_agent(task)" in upgraded.generate_action.signature.instructions
    finally:
        factory.args[1].close()


async def test_wire_wrapped_empty_submit_triggers_recoverable_retry(settings, tmp_path):
    sandbox = LocalSandbox(tmp_path)
    write_skill(tmp_path, "report-skill")
    selection = select_skills(settings, SkillRegistry.load(tmp_path), "Answer", ["report-skill"])
    events = []
    telemetry = TurnTelemetry()

    async def emit(_run_id, event):
        events.append(event)

    root_lm = DummyLM(
        [
            {"plan": "Accidentally submit blank answer", "code": "SUBMIT('   ', [])"},
            {"plan": "Submit real answer", "code": "SUBMIT('verified answer', [])"},
        ]
    )
    result = await run_workspace_task(
        Workspace(
            settings,
            inputs=WorkspaceInputs(task="Answer", files_manifest=[], memories=[]),
            interpreter_factory=make_interpreter_factory(
                sandbox, settings, asyncio.get_running_loop()
            ),
            run_id="empty-submit",
            emit=emit,
            selection=selection,
            telemetry=telemetry,
            root_lm=root_lm,
            sub_lm=DummyLM([]),
        )
    )
    assert result.answer == "verified answer"
    assert telemetry.completion == "submit"
    assert telemetry.python_errors == 1
    assert any(
        isinstance(event, PythonExecFailedEvent) and "nonempty answer" in event.error
        for event in events
    )
    submissions = [
        event
        for event in events
        if isinstance(event, PythonExecCompletedEvent) and event.submission
    ]
    assert len(submissions) == 1


async def test_rejected_submit_suppresses_submission_event_and_counts_python_errors(
    settings, tmp_path
):
    assert "action_format_error" not in typing.get_args(
        typing.get_type_hints(TurnTelemetry)["completion"]
    )
    sandbox = LocalSandbox(tmp_path)
    frames: list[dict] = []

    async def send(frame: dict) -> None:
        frames.append(frame)

    stream = UiStream("rejected-submit", send)
    events = []

    async def emit(run_id, event):
        events.append(event)
        await stream.publish(run_id, event)

    telemetry = TurnTelemetry()
    root_lm = DummyLM(
        [
            {"plan": "Runtime error", "code": "1 / 0"},
            {"plan": "Missing artifact_paths", "code": "SUBMIT('only answer')"},
            {"plan": "Wrong artifact_paths type", "code": "SUBMIT('bad paths', 'not-a-list')"},
            {"plan": "Valid submission", "code": "SUBMIT('final answer', [])"},
        ]
    )
    result = await run_workspace_task(
        Workspace(
            settings,
            inputs=WorkspaceInputs(task="Submit properly", files_manifest=[], memories=[]),
            interpreter_factory=make_interpreter_factory(
                sandbox, settings, asyncio.get_running_loop()
            ),
            run_id="rejected-submit",
            emit=emit,
            telemetry=telemetry,
            root_lm=root_lm,
            sub_lm=DummyLM([]),
        )
    )
    assert result.answer == "final answer"
    assert telemetry.completion == "submit"
    # 1 CodeExecutionError (1/0) + 1 Missing output fields + 1 Type Error = 3 (no double count).
    assert telemetry.python_errors == 3
    submission_events = [
        event
        for event in events
        if isinstance(event, PythonExecCompletedEvent) and event.submission
    ]
    assert len(submission_events) == 1
    assert submission_events[0].execution_id == 4
    submission_frames = [frame for frame in frames if frame.get("type") == "data-python-submission"]
    assert len(submission_frames) == 1

    # Local telemetry mode counts both [Error] and [Type Error] trajectory entries.
    local_telemetry = TurnTelemetry()
    local_telemetry.record_completion(
        dspy.Prediction(
            trajectory=[
                {"output": "[Error] CodeExecutionError: boom"},
                {"output": "[Type Error] artifact_paths: expected list[str]"},
                {"output": "ok"},
            ]
        ),
        local=True,
    )
    assert local_telemetry.python_errors == 2


async def test_multimodal_llm_query_sends_image_part_and_redacts_ui_prompt(
    settings, tmp_path, monkeypatch
):
    # Ensure dspy.adapters.types.image is absent before Workspace/interpreter preload runs.
    for mod in list(sys.modules):
        if mod.startswith("dspy.adapters.types.image"):
            monkeypatch.delitem(sys.modules, mod)

    # Build a valid >1.1 MiB PNG via Pillow so we also verify >1 MiB media RPC transport.
    from PIL import Image as PILImage

    chart = tmp_path / "chart.png"
    noise = os.urandom(640 * 640 * 3)
    PILImage.frombytes("RGB", (640, 640), noise).save(chart, format="PNG")
    assert chart.stat().st_size > 1_100_000, f"expected >1.1 MiB PNG, got {chart.stat().st_size}"

    captured_requests = []

    class VisionEngine:
        def complete(self, request):
            captured_requests.append(request)
            return Response(
                id=None,
                model=request.model,
                message=Message.assistant("chart looks clean"),
                finish_reason="stop",
                usage=Usage(),
            )

    vision_lm = dspy.BaseLM(
        model="openai/vision-test", model_type="chat", cache=False, engine=VisionEngine()
    )

    events = []

    async def emit(_run_id, event):
        events.append(event)

    root_lm = DummyLM(
        [
            {
                "plan": "Inspect the generated chart with llm_query",
                "code": (
                    "import dspy\n"
                    "review = llm_query(['Review this chart', dspy.Image.from_path('chart.png')])\n"
                    "SUBMIT(review, [])"
                ),
            }
        ]
    )
    result = await run_workspace_task(
        Workspace(
            settings,
            inputs=WorkspaceInputs(task="Review chart.png", files_manifest=[], memories=[]),
            interpreter_factory=make_interpreter_factory(
                LocalSandbox(tmp_path), settings, asyncio.get_running_loop()
            ),
            run_id="vision-check",
            emit=emit,
            root_lm=root_lm,
            sub_lm=vision_lm,
        )
    )
    assert result.answer == "chart looks clean"
    assert len(captured_requests) == 1
    parts = captured_requests[0].messages[0].parts
    assert any(isinstance(part, TextPart) and part.text == "Review this chart" for part in parts)
    assert any(isinstance(part, ImagePart) for part in parts)

    (started,) = [event for event in events if isinstance(event, SubagentStartedEvent)]
    assert started.child.kind == "llm_query"
    assert "Review this chart" in started.child.prompt
    assert "[dspy.Image (image/png)]" in started.child.prompt
    assert "base64," not in started.child.prompt


def test_summarize_query_argument_redacts_media_wire_objects_and_data_uris(tmp_path):
    tiny_png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    )
    (tmp_path / "a.png").write_bytes(tiny_png)
    (tmp_path / "b.pdf").write_bytes(b"%PDF-1.4\n")
    (tmp_path / "c.wav").write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt ")
    img = dspy.Image.from_path(tmp_path / "a.png")
    fil = dspy.File.from_path(tmp_path / "b.pdf")
    aud = dspy.Audio.from_path(tmp_path / "c.wav")
    wire = Wire()

    uri = "data:image/svg+xml;base64,QUJDRA=="
    for label in (
        {"__dspy__": uri},
        {"__dspy__": "object", "import": uri},
        {"__dspy__": "object", "fields": {"audio_format": uri}},
    ):
        assert "QUJDRA" not in _summarize_query_argument(label)
    assert _summarize_query_argument("plain text") == "plain text"
    assert (
        _summarize_query_argument("prefix data:image/jpeg;base64,/9j/4AAQ== suffix")
        == "prefix [data:image/jpeg] suffix"
    )
    assert (
        _summarize_query_argument("payload data:text/plain;charset=utf-8;base64,SGVsbG8-_w== end")
        == "payload [data:text/plain] end"
    )
    assert _summarize_query_argument([wire.encode(img), wire.encode(fil), wire.encode(aud)]) == [
        "[dspy.Image (image/png)]",
        "[dspy.File (application/pdf)]",
        "[dspy.Audio (audio/wav)]",
    ]
    assert _summarize_query_argument([img, fil, aud, wire.encode(b"raw")]) == [
        "[dspy.Image (image/png)]",
        "[dspy.File (application/pdf)]",
        "[dspy.Audio (audio/wav)]",
        "[bytes]",
    ]
    tuple_summary = _summarize_query_argument(
        ("Describe", img, b"raw-bytes", bytearray(b"more"), object())
    )
    assert tuple_summary[:4] == ["Describe", "[dspy.Image (image/png)]", "[bytes]", "[bytes]"]
    assert "base64," not in json.dumps(tuple_summary)
    assert _summarize_query_argument(wire.encode(("Describe", img))) == [
        "Describe",
        "[dspy.Image (image/png)]",
    ]

    # D2.1: Non-string dict keys and data-URI keys summarize cleanly for json.dumps.
    b64 = "A" * 128
    non_str_keys = {
        (1, 2): "tuple-val",
        b"raw-key": "bytes-val",
        frozenset({"k"}): "fset-val",
        f"data:image/png;base64,{b64}": "uri-key-val",
        object(): "obj-val",
    }
    summarized_map = _summarize_query_argument(non_str_keys)
    dumped_map = json.dumps(summarized_map)
    assert b64 not in dumped_map
    assert summarized_map["[1, 2]"] == "tuple-val"
    assert summarized_map["[bytes]"] == "bytes-val"
    assert summarized_map['["k"]'] == "fset-val"
    assert summarized_map["[data:image/png]"] == "uri-key-val"

    # D2.2: Native sets/frozensets, uppercase BASE64, and quoted comma MIME params redact cleanly.
    set_dumped = json.dumps(
        _summarize_query_argument({f"data:image/png;base64,{b64}", b"secret-bytes"})
    )
    assert b64 not in set_dumped and "secret-bytes" not in set_dumped
    fset_dumped = json.dumps(_summarize_query_argument(frozenset({f"data:image/png;BASE64,{b64}"})))
    assert b64 not in fset_dumped and "[data:image/png]" in fset_dumped
    assert (
        _summarize_query_argument(f'prefix data:text/plain;name="a,b.txt";BASE64,{b64} suffix')
        == "prefix [data:text/plain] suffix"
    )

    # D2.3: Circular containers, DAGs, and deep nesting never crash with RecursionError.
    shared = {"x": 1}
    assert _summarize_query_argument([shared, shared]) == [{"x": 1}, {"x": 1}]

    circular_dict: dict[str, typing.Any] = {}
    circular_dict["self"] = circular_dict
    assert _summarize_query_argument(circular_dict) == {"self": "[circular]"}
    assert json.dumps(_summarize_query_argument(circular_dict)) == '{"self": "[circular]"}'

    circular_list: list[typing.Any] = []
    circular_list.append(circular_list)
    assert _summarize_query_argument(circular_list) == ["[circular]"]

    root: list[typing.Any] = []
    cursor = root
    for _ in range(100):
        nxt: list[typing.Any] = []
        cursor.append(nxt)
        cursor = nxt
    assert "[max-depth]" in json.dumps(_summarize_query_argument(root))


@pytest.mark.parametrize(
    ("code", "expected_answer", "expected_paths"),
    [
        ("SUBMIT(42, [])", "42", []),
        ("SUBMIT('ok', ['a.csv'])", "ok", ["a.csv"]),
        ("SUBMIT('ok', ('a.csv',))", "ok", ["a.csv"]),
        ("SUBMIT('ok', {'a.csv'})", "ok", ["a.csv"]),
        ("SUBMIT('ok', frozenset({'a.csv'}))", "ok", ["a.csv"]),
        ("SUBMIT('ok', '[\"a.csv\"]')", "ok", ["a.csv"]),
    ],
)
async def test_skill_turn_submissions_parse_dspy_coercions_and_unwrap_wire_envelopes(
    settings, tmp_path, code, expected_answer, expected_paths
):
    sandbox = LocalSandbox(tmp_path)
    write_skill(tmp_path, "report-skill")
    selection = select_skills(settings, SkillRegistry.load(tmp_path), "Submit", ["report-skill"])
    frames: list[dict] = []

    async def send(frame: dict) -> None:
        frames.append(frame)

    stream = UiStream("wire-submit", send)
    events = []

    async def emit(run_id, event):
        events.append(event)
        await stream.publish(run_id, event)

    root_lm = DummyLM([{"plan": "Submit result", "code": f"import dspy\n{code}"}])
    result = await run_workspace_task(
        Workspace(
            settings,
            inputs=WorkspaceInputs(task="Submit", files_manifest=[], memories=[]),
            interpreter_factory=make_interpreter_factory(
                sandbox, settings, asyncio.get_running_loop()
            ),
            run_id="wire-submit",
            emit=emit,
            selection=selection,
            root_lm=root_lm,
            sub_lm=DummyLM([]),
        )
    )
    assert result.answer == expected_answer
    assert result.artifact_paths == expected_paths

    (completed,) = [event for event in events if isinstance(event, PythonExecCompletedEvent)]
    assert completed.submission is True
    assert completed.output == {"answer": expected_answer, "artifact_paths": expected_paths}
    assert isinstance(completed.output["artifact_paths"], list)
    assert "__dspy__" not in json.dumps(completed.output)

    (submission_frame,) = [
        frame for frame in frames if frame.get("type") == "data-python-submission"
    ]
    (output_frame,) = [frame for frame in frames if frame.get("type") == "tool-output-available"]
    assert submission_frame["data"]["tool_call_id"] == output_frame["toolCallId"]
    assert output_frame["output"] == {"answer": expected_answer, "artifact_paths": expected_paths}
    assert "__dspy__" not in json.dumps(output_frame)


async def test_rejected_wire_submit_unwraps_top_level_values_without_mutating_final_output(
    settings, tmp_path
):
    sandbox = LocalSandbox(tmp_path)
    write_skill(tmp_path, "report-skill")
    selection = select_skills(settings, SkillRegistry.load(tmp_path), "Submit", ["report-skill"])
    frames: list[dict] = []

    async def send(frame: dict) -> None:
        frames.append(frame)

    stream = UiStream("wire-reject", send)
    events = []

    async def emit(run_id, event):
        events.append(event)
        await stream.publish(run_id, event)

    root_lm = DummyLM(
        [
            {"plan": "Missing field", "code": "import dspy\nSUBMIT('only')"},
            {"plan": "Wrong type", "code": "SUBMIT('bad', 'not-a-list')"},
            {"plan": "Bad element type", "code": "SUBMIT('bad', [123])"},
            {"plan": "Valid recovery", "code": "SUBMIT('recovered', ['a.csv'])"},
        ]
    )
    result = await run_workspace_task(
        Workspace(
            settings,
            inputs=WorkspaceInputs(task="Submit", files_manifest=[], memories=[]),
            interpreter_factory=make_interpreter_factory(
                sandbox, settings, asyncio.get_running_loop()
            ),
            run_id="wire-reject",
            emit=emit,
            selection=selection,
            root_lm=root_lm,
            sub_lm=DummyLM([]),
        )
    )
    assert result.answer == "recovered"
    assert result.artifact_paths == ["a.csv"]

    completed = [event for event in events if isinstance(event, PythonExecCompletedEvent)]
    assert [event.submission for event in completed] == [False, False, False, True]
    assert [event.output for event in completed] == [
        {"answer": "only"},
        {"answer": "bad", "artifact_paths": "not-a-list"},
        {"answer": "bad", "artifact_paths": [123]},
        {"answer": "recovered", "artifact_paths": ["a.csv"]},
    ]
    for event in completed:
        assert "__dspy__" not in json.dumps(event.output)

    submission_frames = [frame for frame in frames if frame.get("type") == "data-python-submission"]
    assert len(submission_frames) == 1

    # Also verify direct _parse_submission / _submission_event_output edge cases.
    wire = Wire()

    def envelope(value):
        return {"__dspy__": "wire", "session": "s1", "value": wire.encode(value)}

    assert _parse_submission(
        {"answer": envelope(3.14), "artifact_paths": envelope(("a.csv",))}
    ) == {
        "answer": "3.14",
        "artifact_paths": ["a.csv"],
    }
    assert _parse_submission({"answer": envelope("   "), "artifact_paths": envelope([])}) is None
    assert _parse_submission({"answer": envelope("ok"), "artifact_paths": envelope(None)}) is None
    assert _submission_event_output(
        {"answer": envelope("ok"), "artifact_paths": envelope(None)}
    ) == ({"answer": "ok", "artifact_paths": None}, False)

    # D1.1: Wire-encoded non-JSON values (Decimal, UUID, date, StrEnum, media) match DSPy 3.5.1.
    class _ArtifactPath(enum.StrEnum):
        CSV = "artifacts/a.csv"

    sample_uid = UUID("12345678-1234-5678-1234-567812345678")
    assert _parse_submission(
        {
            "answer": envelope(decimal.Decimal("1.50")),
            "artifact_paths": envelope([_ArtifactPath.CSV]),
        }
    ) == {"answer": "1.50", "artifact_paths": ["artifacts/a.csv"]}
    assert _parse_submission(
        {
            "answer": envelope(sample_uid),
            "artifact_paths": envelope((_ArtifactPath.CSV,)),
        }
    ) == {"answer": str(sample_uid), "artifact_paths": ["artifacts/a.csv"]}
    assert _parse_submission(
        {
            "answer": envelope(datetime.date(2026, 1, 2)),
            "artifact_paths": envelope([]),
        }
    ) == {"answer": "2026-01-02", "artifact_paths": []}

    img = dspy.Image(url="data:image/png;base64,iVBORw0KGgo=")
    aud = dspy.Audio(data="AAAA", audio_format="wav")
    assert _parse_submission({"answer": envelope(img), "artifact_paths": envelope([])}) == {
        "answer": "[dspy.Image (image/png)]",
        "artifact_paths": [],
    }
    assert _parse_submission({"answer": envelope(aud), "artifact_paths": envelope([])}) == {
        "answer": "[dspy.Audio (audio/wav)]",
        "artifact_paths": [],
    }

    # D1.2 & D1.3: Non-Mapping wire envelopes, nested wire tags, and live media stay JSON-safe.
    assert _submission_event_output(envelope("hello")) == ("hello", False)
    assert _submission_event_output(envelope(img)) == ("[dspy.Image (image/png)]", False)

    rejected_wire_media, sub = _submission_event_output(
        {"answer": envelope(b"secret"), "artifact_paths": envelope([img, aud])}
    )
    assert sub is False
    assert rejected_wire_media == {
        "answer": "[bytes]",
        "artifact_paths": ["[dspy.Image (image/png)]", "[dspy.Audio (audio/wav)]"],
    }
    dumped_rejected = json.dumps(rejected_wire_media)
    assert "__dspy__" not in dumped_rejected and "iVBORw0KGgo=" not in dumped_rejected

    for live_rejected in ({"answer": "ok", "artifact_paths": [img, aud]}, img, aud):
        sanitized, sub = _submission_event_output(live_rejected)
        assert sub is False
        dumped_live = json.dumps(sanitized)
        assert "iVBORw0KGgo=" not in dumped_live and "AAAA" not in dumped_live

    malformed_wire, sub = _submission_event_output(
        {
            "answer": envelope("ok"),
            "artifact_paths": {
                "__dspy__": "wire",
                "session": "s1",
                "value": {"__dspy__": "unknown_tag", "blob": "data:image/png;base64,AAAA"},
            },
        }
    )
    assert sub is False
    assert malformed_wire == {"answer": "ok", "artifact_paths": "[dspy.unknown_tag]"}
    assert "__dspy__" not in json.dumps(malformed_wire)

    # Non-string / unhashable __dspy__ tags never raise TypeError during event rendering.
    unhashable_tag, sub = _submission_event_output(
        {"answer": "ok", "artifact_paths": [{"__dspy__": []}]}
    )
    assert sub is False
    assert unhashable_tag == {"answer": "ok", "artifact_paths": [{"__dspy__": []}]}
    assert json.loads(json.dumps(unhashable_tag)) == unhashable_tag

    dict_tag = _summarize_query_argument({"__dspy__": {"nested": 1}})
    assert dict_tag == {"__dspy__": {"nested": 1}}
    assert json.loads(json.dumps(dict_tag)) == dict_tag


async def test_wired_submit_non_json_types_and_strenum_match_dspy_end_to_end(settings, tmp_path):
    sandbox = LocalSandbox(tmp_path)
    write_skill(tmp_path, "typed-skill")
    selection = select_skills(settings, SkillRegistry.load(tmp_path), "Submit", ["typed-skill"])
    frames: list[dict] = []

    async def send(frame: dict) -> None:
        frames.append(frame)

    stream = UiStream("typed-wire-submit", send)
    events = []

    async def emit(run_id, event):
        events.append(event)
        await stream.publish(run_id, event)

    root_lm = DummyLM(
        [
            {
                "plan": "Submit Decimal and StrEnum path under wired dspy turn",
                "code": (
                    "import dspy, decimal, enum\n"
                    "class OutPath(enum.StrEnum):\n"
                    "    CSV = 'artifacts/report.csv'\n"
                    "SUBMIT(decimal.Decimal('1.50'), (OutPath.CSV,))"
                ),
            }
        ]
    )
    result = await run_workspace_task(
        Workspace(
            settings,
            inputs=WorkspaceInputs(task="Submit", files_manifest=[], memories=[]),
            interpreter_factory=make_interpreter_factory(
                sandbox, settings, asyncio.get_running_loop()
            ),
            run_id="typed-wire-submit",
            emit=emit,
            selection=selection,
            root_lm=root_lm,
            sub_lm=DummyLM([]),
        )
    )
    assert result.answer == "1.50"
    assert result.artifact_paths == ["artifacts/report.csv"]

    (completed,) = [event for event in events if isinstance(event, PythonExecCompletedEvent)]
    assert completed.submission is True
    assert completed.output == {"answer": "1.50", "artifact_paths": ["artifacts/report.csv"]}
    assert "__dspy__" not in json.dumps(completed.output)
    assert len([f for f in frames if f.get("type") == "data-python-submission"]) == 1


def test_delegation_budget_observe_counts_tuples_wire_tuples_and_empty_batches():
    wire = Wire()

    def envelope(value):
        return {"__dspy__": "wire", "session": "s1", "value": wire.encode(value)}

    budget = DelegationBudget(8)
    telemetry = TurnTelemetry()

    assert budget.observe("llm_query_batched", [("a", "b", "c")], {}, telemetry)[0] == 3
    assert budget.observe("llm_query_batched", [envelope(("d", "e"))], {}, telemetry)[0] == 2
    assert budget.observe("llm_query_batched", [wire.encode(("f", "g"))], {}, telemetry)[0] == 2
    assert budget.observe("llm_query_batched", [[]], {}, telemetry)[0] == 0
    assert budget.observe("llm_query_batched", [()], {}, telemetry)[0] == 0
    assert budget.observe("llm_query_batched", [envelope(())], {}, telemetry)[0] == 0
    assert telemetry.sub_lm_queries == 7

    # Remaining budget is 1: empty batch still succeeds, 2-tuple raises budget limit.
    assert budget.observe("llm_query_batched", [], {"prompts": []}, telemetry)[0] == 0
    with pytest.raises(dspy.CodeExecutionError, match="Shared sub-LM call limit reached"):
        budget.observe("llm_query_batched", [envelope(("x", "y"))], {}, telemetry)


def test_submission_parity_with_dspy_for_host_tools_failed_wire_and_invalid_media():
    class _BinaryCodec(dspy.SandboxSerializable):
        def __init__(self, payload: bytes) -> None:
            self.payload = payload

        def sandbox_setup(self) -> str:
            return "import base64"

        def to_sandbox(self) -> bytes:
            return self.payload

        def sandbox_assignment(self, var_name: str, data_expr: str) -> str:
            return f"{var_name} = base64.b64decode({data_expr})"

        def rlm_preview(self, max_chars: int = 500) -> str:
            return "_BinaryCodec"

    def spawn_agent(task: str) -> dict:
        """Delegate."""
        return {}

    host_tool = dspy.Tool(spawn_agent)
    guest_wire = GuestValues()
    guest_tool = HostTool(Wire().encode(host_tool), lambda **_kw: None, guest_wire)
    secret_b64 = "U0VDUkVUUEFZTE9BRDEyMzQ1Njc4OTA="
    aud = dspy.Audio(data=secret_b64, audio_format="wav")
    rlm_prog = dspy.RLM(WorkspaceTask)

    # Bug 1: [dspy.Audio, HostTool] wire payload matches DSPy acceptance without leaking wire/b64.
    session = SandboxSession({"spawn_agent": host_tool})
    raw_pair = {
        "answer": {
            "__dspy__": "wire",
            "session": session.id,
            "value": guest_wire.encode([aud, guest_tool]),
        },
        "artifact_paths": {"__dspy__": "wire", "session": session.id, "value": []},
    }
    tok = dspy_rlm._repl_session.set(session)
    try:
        dspy_parsed, dspy_err = rlm_prog._process_final_output(
            dspy.FinalOutput(raw_pair), ["answer", "artifact_paths"]
        )
    finally:
        dspy_rlm._repl_session.reset(tok)
        session.close()

    fleet_out, fleet_submitted = _submission_event_output(raw_pair)
    assert dspy_parsed is not None and dspy_err is None
    assert fleet_submitted is True
    dumped_pair = json.dumps(fleet_out)
    assert "__dspy__" not in dumped_pair
    assert secret_b64 not in dumped_pair

    # Failed wire envelopes (codec, [aud, codec], ref, nested wire, unknown tag, bad paths)
    # must never be accepted as submissions and must strip wire tags and base64 payloads.
    codec_bytes = b"\x80\xffTOP_SECRET_CODEC_PAYLOAD_12345"
    codec_b64 = base64.b64encode(codec_bytes).decode()
    codec_node = guest_wire.encode(_BinaryCodec(codec_bytes))

    def envelope(inner):
        return {"__dspy__": "wire", "session": "s1", "value": inner}

    for raw_bad_wire in (
        {"answer": envelope(codec_node), "artifact_paths": envelope([])},
        {
            "answer": envelope([guest_wire.encode(aud), codec_node]),
            "artifact_paths": envelope([]),
        },
        {"answer": envelope({"__dspy__": "ref", "ref": 0}), "artifact_paths": envelope([])},
        {
            "answer": envelope(envelope(guest_wire.encode(aud))),
            "artifact_paths": envelope([]),
        },
        {
            "answer": envelope({"__dspy__": "future_tag", "base64": secret_b64}),
            "artifact_paths": envelope([]),
        },
        {"answer": envelope("ok"), "artifact_paths": envelope(codec_node)},
    ):
        assert _parse_submission(raw_bad_wire) is None
        sanitized, submitted = _submission_event_output(raw_bad_wire)
        assert submitted is False
        dumped = json.dumps(sanitized)
        assert "__dspy__" not in dumped
        assert secret_b64 not in dumped
        assert codec_b64 not in dumped

    # Bug 2: invalid media instances rejected by dspy.RLM._process_final_output stay unsubmitted.
    for bad_media in (
        dspy.File(filename="a.pdf"),
        dspy.File(file_data="raw-not-data-uri", filename="a.pdf"),
        dspy.Audio(data="", audio_format="wav"),
    ):
        for raw_bad in (
            {"answer": bad_media, "artifact_paths": []},
            {"answer": envelope(guest_wire.encode(bad_media)), "artifact_paths": envelope([])},
        ):
            if raw_bad["answer"] is bad_media:
                dspy_parsed, dspy_err = rlm_prog._process_final_output(
                    dspy.FinalOutput(raw_bad), ["answer", "artifact_paths"]
                )
                assert dspy_parsed is None and (dspy_err or "").startswith("[Type Error]")
            assert _parse_submission(raw_bad) is None
            sanitized, submitted = _submission_event_output(raw_bad)
            assert submitted is False
            assert "raw-not-data-uri" not in json.dumps(sanitized)

    # Valid media instances remain accepted and redacted across live and wire forms.
    for valid_media, expected_summary in (
        (dspy.File(file_id="file-123"), "[dspy.File]"),
        (
            dspy.File(file_data=f"data:application/pdf;base64,{secret_b64}", filename="a.pdf"),
            "[dspy.File (application/pdf)]",
        ),
        (dspy.Image(url=f"data:image/png;base64,{secret_b64}"), "[dspy.Image (image/png)]"),
        (dspy.Image(url=f"data:;base64,{secret_b64}"), "[dspy.Image (text/plain)]"),
        (aud, "[dspy.Audio (audio/wav)]"),
    ):
        dspy_parsed, dspy_err = rlm_prog._process_final_output(
            dspy.FinalOutput({"answer": valid_media, "artifact_paths": []}),
            ["answer", "artifact_paths"],
        )
        assert dspy_parsed is not None and dspy_err is None
        for raw_good in (
            {"answer": valid_media, "artifact_paths": []},
            {"answer": envelope(guest_wire.encode(valid_media)), "artifact_paths": envelope([])},
        ):
            out, submitted = _submission_event_output(raw_good)
            assert submitted is True
            assert out == {"answer": expected_summary, "artifact_paths": []}
            assert secret_b64 not in json.dumps(out)


def test_data_uri_redaction_handles_rfc2397_multiline_and_preserves_prose():
    secret = base64.b64encode(b"TOP_SECRET_BINARY_PAYLOAD_" * 5).decode()
    multiline = base64.encodebytes(b"TOP_SECRET_BINARY_PAYLOAD_" * 5).decode()
    multiline_60 = base64.encodebytes(b"A" * 60).decode()
    multiline_crlf = multiline.replace("\n", "\r\n")
    pem64 = "\n".join(["A" * 64, "B" * 64, "C" * 12])

    # RFC 2397 omitted media types (including charset params and live dspy.Image).
    for uri in (
        f"data:;base64,{secret}",
        f"data:;charset=utf-8;base64,{secret}",
        f"DATA:;CHARSET=UTF-8;BASE64,{secret}",
    ):
        redacted = _summarize_query_argument(uri)
        assert redacted == "[data:text/plain]"
        assert secret not in redacted
    assert (
        _summarize_query_argument(dspy.Image(url=f"data:;base64,{secret}"))
        == "[dspy.Image (text/plain)]"
    )

    # Standalone & embedded multi-line base64.encodebytes / CRLF / PEM data URIs.
    standalone = _summarize_query_argument(f"data:image/png;base64,{multiline}")
    assert "[data:image/png]" in standalone
    for line in multiline.splitlines():
        assert line not in standalone

    assert (
        _summarize_query_argument(f"data:image/png;base64,{multiline_60}") == "[data:image/png]\n"
    )
    assert (
        _summarize_query_argument(f"data:image/png;base64,{multiline_crlf}")
        == "[data:image/png]\r\n"
    )
    assert (
        _summarize_query_argument(f"Look:\ndata:image/png;base64,{multiline}Describe this chart.")
        == "Look:\n[data:image/png]\nDescribe this chart."
    )
    assert (
        _summarize_query_argument(f"data:;base64,{multiline}Describe this.")
        == "[data:text/plain]\nDescribe this."
    )
    assert (
        _summarize_query_argument(f"data:image/png;base64,{pem64}\nDescribe this")
        == "[data:image/png]\nDescribe this"
    )
    assert (
        _summarize_query_argument(f"![img](data:image/png;base64,{multiline.rstrip()})")
        == "![img]([data:image/png])"
    )
    assert (
        _summarize_query_argument(dspy.Image(url=f"data:image/png;base64,{multiline}"))
        == "[dspy.Image (image/png)]"
    )
    # Escaped newlines in submitted list/dict string representations also redact all lines.
    submitted_list, ok = _submission_event_output(
        {"answer": [f"data:image/png;base64,{multiline}"], "artifact_paths": []}
    )
    assert ok is True
    for line in multiline.splitlines():
        assert line not in submitted_list["answer"]

    # Normal prose on the following line is never swallowed.
    assert (
        _summarize_query_argument("data:image/png;base64,AAAA\nDescribe this")
        == "[data:image/png]\nDescribe this"
    )
    assert (
        _summarize_query_argument("data:image/png;base64,AAAA\nDescribe")
        == "[data:image/png]\nDescribe"
    )
    assert (
        _summarize_query_argument("data:image/png;base64,AAAA==\nDescribe")
        == "[data:image/png]\nDescribe"
    )
    assert (
        _summarize_query_argument(
            f"data:image/png;base64,{base64.encodebytes(b'A' * 57).decode()}Describe this"
        )
        == "[data:image/png]\nDescribe this"
    )
    assert (
        _summarize_query_argument(
            f"Use data:text/plain; it works with data:image/png;base64,{secret}"
        )
        == "Use data:text/plain; it works with [data:image/png]"
    )

    # Pathological inputs stay linear-time without catastrophic backtracking.
    for pathological in (
        "data:text/plain" + ";a=b" * 3000,
        'data:text/plain;a="' + ";" * 3000,
        "data:image/png;a=1;" * 1500,
        "data:image/png;base64," + ("A" * 76 + "\n") * 1500 + "B" * 3000 + "!",
        "data:image/png;base64,AAAA" + ("\n" + "B" * 20) * 1500 + "\nnot_padded",
        "data:image/png;base64," + "A" * 76 + "\n" + "-" * 50_000,
        "data:image/png;base64," + "A" * 76 + ("\n" + "-" * 76) * 1500,
        "data:image/png;base64," + "A" * 50_000 + "\nSummary",
        "data:image/png;base64," + "A" * 76 + "\n" + "B" * 50_000 + "!",
        "data:image/png;base64," + ("A" * 76 + "\\n") * 1500 + "B" * 50_000 + "!",
    ):
        started = time.perf_counter()
        _summarize_query_argument(pathological)
        assert (time.perf_counter() - started) < 0.1


def test_data_uri_redaction_preserves_following_lines_and_redacts_inline_multiline():
    # Part A: Standard single-line base64.b64encode URIs never swallow following prose/Markdown.
    b64_416 = base64.b64encode(b"PNGDATA!" * 39).decode()
    assert "=" not in b64_416 and len(b64_416) == 416
    b64_80 = base64.b64encode(b"x" * 60).decode()
    assert "=" not in b64_80 and len(b64_80) == 80
    b64_76_padded = base64.b64encode(b"x" * 56).decode()
    assert b64_76_padded.endswith("=") and len(b64_76_padded) == 76

    for payload in (b64_416, b64_80, b64_76_padded):
        for suffix in (
            "\nSummary\nPlease explain this chart.",
            "\n---\nNext section",
            "\n----\nNext section",
            f"\n{'-' * 64}\nHeading",
            "\nDescribe",
            "\nDescribe this",
            "\nThanks",
            "\nAnalyze_this",
            "\npath/to/dir",
        ):
            assert (
                _summarize_query_argument(f"data:image/png;base64,{payload}{suffix}")
                == f"[data:image/png]{suffix}"
            )

    for nbytes in (45, 48, 54, 57):
        wrapped_width_single = base64.b64encode(b"x" * nbytes).decode()
        assert "=" not in wrapped_width_single and len(wrapped_width_single) in {60, 64, 72, 76}
        for suffix in (
            "\nSummary\nPlease explain this chart.",
            "\n---\nNext section",
            "\n----\nNext section",
            f"\n{'-' * 64}\nHeading",
            "\nThanks",
            "\nDescribe this",
            "\nContinue.",
            "\npath/to/dir",
        ):
            assert (
                _summarize_query_argument(f"data:image/png;base64,{wrapped_width_single}{suffix}")
                == f"[data:image/png]{suffix}"
            )

    # Part B: Stripped multi-line base64.encodebytes embedded inline before space/punctuation.
    multiline_cases = (
        base64.encodebytes(b"TOP_SECRET_BINARY_PAYLOAD_" * 5).decode().rstrip("\r\n"),
        base64.encodebytes(b"SECRET_PAYLOAD_" * 7 + b"X").decode().rstrip("\r\n"),
        base64.encodebytes(b"SECRET_PAYLOAD_" * 7 + b"XY").decode().rstrip("\r\n"),
        base64.encodebytes(b"A" * 114).decode().rstrip("\r\n"),
        base64.encodebytes(b"A" * 171).decode().rstrip("\r\n"),
    )
    for ml in multiline_cases:
        for text, expected in (
            (f"Analyze data:image/png;base64,{ml} please", "Analyze [data:image/png] please"),
            (
                f"Here is data:image/png;base64,{ml}, describe it",
                "Here is [data:image/png], describe it",
            ),
            (f"See data:image/png;base64,{ml}.", "See [data:image/png]."),
            (f"See data:image/png;base64,{ml}....", "See [data:image/png]...."),
            (f"See data:image/png;base64,{ml}; next", "See [data:image/png]; next"),
        ):
            redacted = _summarize_query_argument(text)
            assert redacted == expected
            for line in ml.splitlines():
                assert line not in redacted

    # Consecutive data URIs on adjacent lines or separated by punctuation both redact cleanly.
    ml_padded = multiline_cases[0]
    ml_full = multiline_cases[3]
    assert (
        _summarize_query_argument(
            f"data:image/png;base64,{b64_416}\ndata:image/jpeg;base64,{b64_416}"
        )
        == "[data:image/png]\n[data:image/jpeg]"
    )
    assert (
        _summarize_query_argument(
            f"data:image/png;base64,{ml_full}\ndata:image/jpeg;base64,{ml_full}"
        )
        == "[data:image/png]\n[data:image/jpeg]"
    )
    assert (
        _summarize_query_argument(
            f"data:image/png;base64,{ml_padded}, data:image/jpeg;base64,{ml_padded}"
        )
        == "[data:image/png], [data:image/jpeg]"
    )

    # Short unpadded final lines before inline prose, including the 1–3 quad tails.
    for short_quads in (1, 2, 3, 4, 14):
        short_wrapped = "QUFB" * 19 + "\n" + "QUFB" * short_quads
        redacted = _summarize_query_argument(f"data:image/png;base64,{short_wrapped} please")
        assert redacted == "[data:image/png] please"
        for line in short_wrapped.splitlines():
            assert line not in redacted

    # Full N = 1..200 sweep of base64.encodebytes across LF, stripped, CRLF, and repr() has 0 leaks.
    for nbytes in range(1, 201):
        ml = base64.encodebytes((b"TOP_SECRET_BINARY_PAYLOAD_" * 10)[:nbytes]).decode()
        lines = ml.splitlines()
        for suffix in (" please", ", describe it", "."):
            assert _summarize_query_argument(f"data:image/png;base64,{ml.rstrip()}{suffix}") == (
                f"[data:image/png]{suffix}"
            )
        for text in (
            f"data:image/png;base64,{ml}",
            f"data:image/png;base64,{ml.rstrip()}",
            f"data:image/png;base64,{ml.replace('\n', '\r\n')}",
            repr([f"data:image/png;base64,{ml}"]),
        ):
            redacted = _summarize_query_argument(text)
            for line in lines:
                assert line not in redacted
