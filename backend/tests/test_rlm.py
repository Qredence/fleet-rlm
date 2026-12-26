"""The workspace program: history, instructions, recursion and submission."""

import asyncio
import base64
import json
import os
import sys
import time
import typing
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import dspy
import pytest
from dspy.clients.call_context import stream_emitted
from dspy.lm15 import (
    AudioPart,
    DocumentPart,
    ImagePart,
    Message,
    Request,
    Response,
    TextPart,
    Usage,
)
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
    _prompt_preview,
    _redact_data_uris,
    run_workspace_task,
)
from fleet_rlm.config import Settings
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
    TurnTelemetry,
    WorkspaceAdapter,
    build_program,
    scoped_program,
    strip_dynamic_tool_docs,
)
from fleet_rlm.rlm.adapter import _as_xml
from fleet_rlm.rlm.program import (
    _ACTION_FORMAT_GUIDANCE,
    _ACTION_GUIDANCE,
    _LEGACY_SUB_AGENT_INSTRUCTIONS,
    _SUBMISSION_GUIDANCE,
    _TOOL_DOCS_HEADER,
    apply_submission_guidance,
)
from fleet_rlm.skills import (
    SkillRegistry,
    select_skills,
)
from fleet_rlm.tools import (
    PythonExecCompletedEvent,
    PythonExecFailedEvent,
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
                    "import dspy\n"
                    "assert prior_turns[0]['user']=='a'\n"
                    "assert project_instructions=='Answer in euros.'\n"
                    "r = dspy.RLM('task -> answer')(task='sum')\n"
                    "SUBMIT(r.answer, ['artifacts/sum.txt'])"
                ),
            },
        ]
    )
    sub = DummyLM(
        [
            {
                "plan": "Sum",
                "code": (
                    "assert 'prior_turns' not in globals()\n"
                    "assert 'project_instructions' not in globals()\n"
                    "SUBMIT(str(2+5))"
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
    assert telemetry.child_rlms == telemetry.python_errors == 1
    assert (telemetry.root_actions, telemetry.completion) == (2, "submit")
    assert "dspy.RLM(" in json.dumps(root.get_convo(0))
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

    async def root_only_secret() -> str:
        """Root-only session tool."""
        return "secret"

    root_lm = DummyLM(
        [
            {
                "plan": "Delegate CSV arithmetic to two depth-1 siblings",
                "code": "import dspy\n"
                "sentinel = 1\n"
                "assert inspect_csv() == 'sales.csv'\n"
                "assert 'unrelated' not in globals()\n"
                "child = dspy.RLM('task -> answer', tools=[root_only_secret])("
                "task='Total sales')\n"
                "sibling = dspy.RLM('task -> answer')(task='Confirm sibling')\n"
                "assert sibling.answer == 'sibling-ok'\n"
                "SUBMIT(child.answer, [])",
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
                "plan": "Sum the CSV and verify depth + root-only isolation",
                "code": "import csv\n"
                "try:\n"
                "    root_only_secret()\n"
                "except RuntimeError as err:\n"
                "    assert 'only available in the root workspace' in str(err), str(err)\n"
                "else:\n"
                "    raise AssertionError('Root-only tool was not blocked')\n"
                "import dspy\n"
                "try:\n"
                "    root_only_secret()\n"
                "except RuntimeError:\n"
                "    pass\n"
                "else:\n"
                "    raise AssertionError('Root-only tool bypassed after import dspy')\n"
                "try:\n"
                "    dspy.RLM('task -> answer')(task='Exceeds allowed depth')\n"
                "except RuntimeError as err:\n"
                "    assert 'Maximum nested RLM depth reached' in str(err), str(err)\n"
                "else:\n"
                "    raise AssertionError('Depth limit was bypassed')\n"
                "with open('sales.csv') as f:\n"
                "    total = sum(int(row['value']) for row in csv.DictReader(f))\n"
                "assert 'verified' in llm_query('Check the calculation')\n"
                "SUBMIT(str(total))",
            },
            {"text": "verified"},
            {"plan": "Confirm sibling runs at depth 1", "code": "SUBMIT('sibling-ok')"},
        ]
    )
    events = []

    async def emit(run_id, event):
        events.append((run_id, event))

    telemetry = TurnTelemetry()
    common = dict(
        interpreter_factory=factory,
        emit=emit,
        root_lm=root_lm,
        sub_lm=sub_lm,
        selection=selection,
        host_tools={"inspect_csv": inspect_csv, "unrelated": unrelated},
        session_tools=[dspy.Tool(root_only_secret)],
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
            telemetry=telemetry,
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
    assert telemetry.child_rlms == 2 and telemetry.sub_lm_queries == 1
    assert len(sandbox.contexts) == 4 and set(sandbox.contexts) == set(sandbox.deleted)
    root_timeout, child_timeout, sibling_timeout, followup_timeout = sandbox.worker_timeouts
    assert 0 < followup_timeout < sibling_timeout < child_timeout < root_timeout <= 60
    assert len(history.messages) == 1 and len(second.history.messages) == 1
    assert "Delegate CSV arithmetic" in json.dumps(root_lm.get_convo(1)[0])
    (llm_child,) = [event.child for _, event in events if isinstance(event, SubagentStartedEvent)]
    assert (llm_child.parent_id, llm_child.kind) == ("root", "llm_query")
    assert events[0] == ("root", RunStartedEvent("workspace"))
    assert [
        (run_id, event)
        for run_id, event in events
        if isinstance(event, (SubagentStartedEvent, SubagentCompletedEvent))
    ] == [
        ("root", SubagentStartedEvent(llm_child)),
        ("root", SubagentCompletedEvent(llm_child.id)),
    ]
    assert ("root", RunResultEvent("7")) in events
    assert events[-1] == ("followup", RunResultEvent("Still 7"))


async def test_cancelling_turn_aborts_nested_interpreter_before_root_without_deadlock(
    settings, tmp_path
):
    sandbox = LocalSandbox(tmp_path)
    loop = asyncio.get_running_loop()
    factory = make_interpreter_factory(sandbox, settings, loop, turn_deadline=loop.time() + 60)
    child_entered = asyncio.Event()

    async def hold_child() -> str:
        """Pause inside the nested RLM until cancelled."""
        child_entered.set()
        await asyncio.Future()
        return "never"

    root_lm = DummyLM(
        [
            {
                "plan": "Spawn blocking child RLM",
                "code": (
                    "import dspy\n"
                    "dspy.RLM('task -> answer', tools=[hold_child])(task='block')\n"
                    "SUBMIT('unreachable', [])"
                ),
            }
        ]
    )
    sub_lm = DummyLM([{"plan": "Block", "code": "hold_child()"}])
    selection = SimpleNamespace(active_skills=(), allowed_tools=("hold_child",))
    task = asyncio.create_task(
        run_workspace_task(
            Workspace(
                settings,
                inputs=WorkspaceInputs(task="Cancel nested", files_manifest=[], memories=[]),
                interpreter_factory=factory,
                run_id="cancel-nested",
                emit=AsyncMock(),
                root_lm=root_lm,
                sub_lm=sub_lm,
                selection=selection,
                host_tools={"hold_child": hold_child},
            )
        )
    )
    await asyncio.wait_for(child_entered.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=5)
    assert len(sandbox.contexts) == 2 and set(sandbox.contexts) == set(sandbox.deleted)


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
                first_telemetry = TurnTelemetry()
                first = await run_workspace_task(
                    Workspace(
                        settings,
                        run_id="first",
                        inputs=WorkspaceInputs(
                            files_manifest=[{"path": path}],
                            memories=[],
                            task="Use a nested dspy.RLM sub-agent exactly once to compute the CSV "
                            "sum. Tell the child to read the file itself. Set a Python global "
                            "phase2_sentinel = 'first' in the root context. Answer with only the "
                            "integer sum.",
                        ),
                        telemetry=first_telemetry,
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
                assert first_telemetry.child_rlms >= 1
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
    class PartiallyFailingEngine:
        def complete(self, request):
            prompt = "".join(
                part.text
                for message in request.messages
                for part in message.parts
                if isinstance(part, TextPart)
            )
            if prompt == "failed chunk":
                raise dspy.LMError("Synthetic provider failure")
            text = "12" if prompt == "first chunk" else "17"
            return Response(
                id=None,
                model=request.model,
                message=Message.assistant(text),
                finish_reason="stop",
                usage=Usage(),
            )

    sub_lm = dspy.BaseLM(
        model="openai/stub-sub", model_type="chat", cache=False, engine=PartiallyFailingEngine()
    )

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
            sub_lm=sub_lm,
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
    def lookup_record(query: str) -> dict:
        """Look up a workspace record."""
        return {"query": query}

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
        settings, [lookup_record, web_search], optimized_state=no_tools_state
    )
    with_tools_instructions = restored_with_tools.generate_action.signature.instructions
    assert strip_dynamic_tool_docs(with_tools_instructions) == expected
    assert with_tools_instructions.count(_TOOL_DOCS_HEADER) == 1
    assert "lookup_record(query: string)" in with_tools_instructions
    assert "web_search(query: string)" in with_tools_instructions
    assert all(predictor.lm is None for predictor in restored_with_tools.predictors())

    # Artifact compiled with stale tools strips stale tool docs and re-appends only current tools.
    stale_program = build_program(settings, [stale_tool, web_search])
    stale_program.generate_action.lm = dspy.LM("openai/compiled-model", api_key="fixture")
    stale_base = strip_dynamic_tool_docs(stale_program.generate_action.signature.instructions)
    stale_state = stale_program.dump_state()

    refreshed = build_program(settings, [lookup_record], optimized_state=stale_state)
    refreshed_instructions = refreshed.generate_action.signature.instructions
    assert refreshed_instructions.count(_TOOL_DOCS_HEADER) == 1
    assert refreshed_instructions.count("lookup_record(query: string)") == 1
    assert set(refreshed.tools) == {"lookup_record"}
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
    mid_restored = build_program(settings, [lookup_record], optimized_state=mid_block_state)
    mid_instructions = mid_restored.generate_action.signature.instructions
    assert "stale_tool" not in mid_instructions
    assert _SUBMISSION_GUIDANCE.strip() in mid_instructions
    assert trailing_gepa in mid_instructions
    assert "lookup_record(query: string)" in mid_instructions
    assert mid_instructions.index(trailing_gepa) < mid_instructions.index(_TOOL_DOCS_HEADER)

    # With no tools, stale tool docs go completely.
    stripped = build_program(settings, [], optimized_state=stale_state)
    assert stripped.generate_action.signature.instructions == stale_base


async def test_apply_submission_guidance_is_idempotent(settings, tmp_path):
    def lookup_record(query: str) -> dict:
        """Look up a workspace record."""
        return {"query": query}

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
    with_tools = build_program(settings, [lookup_record])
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

    saved_for_runtime = build_program(settings, [lookup_record])
    saved_for_runtime.generate_action.signature = (
        saved_for_runtime.generate_action.signature.with_instructions(stripped_for_save)
    )
    reloaded_with_tools = build_program(
        settings, [lookup_record], optimized_state=saved_for_runtime.dump_state()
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
    assert "dspy.RLM(" in prompt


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


def test_program_keeps_stock_dspy_sub_agent_instructions_and_scoped_parity(settings, tmp_path):
    loop = asyncio.new_event_loop()
    factory = make_interpreter_factory(LocalSandbox(tmp_path), settings, loop)
    try:
        with dspy.context(interpreter_factory=factory):
            chat_program = build_program(settings, [])
        chat_instructions = chat_program.generate_action.signature.instructions
        assert "dspy.RLM(" in chat_instructions
        assert "dspy.Predict(" in chat_instructions
        assert "dspy.ChainOfThought(" in chat_instructions
        assert "dspy.ReAct(" in chat_instructions

        # Optimizer path: built outside dspy.context, then scoped under Daytona factory.
        ready_program = build_program(settings, [])
        with dspy.context(interpreter_factory=factory):
            with scoped_program(ready_program, []) as scoped:
                assert scoped.generate_action.signature.instructions == chat_instructions
            assert scoped.generate_action.signature.equals(ready_program.generate_action.signature)
            assert scoped.extract.signature.equals(ready_program.extract.signature)
    finally:
        loop.close()


async def test_blank_submit_retries_plain_and_fails_cleanly_when_wired(settings, tmp_path):
    # Plain (non-wired) blank SUBMIT retries in-loop and submits cleanly on step 2.
    plain_sandbox = LocalSandbox(tmp_path)
    plain_events = []
    plain_telemetry = TurnTelemetry()

    async def plain_emit(_run_id, event):
        plain_events.append(event)

    plain_result = await run_workspace_task(
        Workspace(
            settings,
            inputs=WorkspaceInputs(task="Answer", files_manifest=[], memories=[]),
            interpreter_factory=make_interpreter_factory(
                plain_sandbox, settings, asyncio.get_running_loop()
            ),
            run_id="plain-empty-submit",
            emit=plain_emit,
            telemetry=plain_telemetry,
            root_lm=DummyLM(
                [
                    {"plan": "Accidentally submit blank answer", "code": "SUBMIT('   ', [])"},
                    {"plan": "Submit real answer", "code": "SUBMIT('verified answer', [])"},
                ]
            ),
            sub_lm=DummyLM([]),
        )
    )
    assert plain_result.answer == "verified answer"
    assert plain_telemetry.completion == "submit"
    assert plain_telemetry.python_errors == 1
    assert any(
        isinstance(event, PythonExecFailedEvent) and "nonempty answer" in event.error
        for event in plain_events
    )

    # Wired (skill turn) blank SUBMIT ends RLM.forward(), flushes PythonExecFailedEvent so UI
    # never hangs in input-streaming, emits no submission frame, and raises CodeExecutionError.
    wired_sandbox = LocalSandbox(tmp_path)
    write_skill(tmp_path, "report-skill")
    selection = select_skills(settings, SkillRegistry.load(tmp_path), "Answer", ["report-skill"])
    frames: list[dict] = []

    async def send(frame: dict) -> None:
        frames.append(frame)

    stream = UiStream("wired-empty-submit", send)
    wired_events = []

    async def wired_emit(run_id, event):
        wired_events.append(event)
        await stream.publish(run_id, event)

    with pytest.raises(dspy.CodeExecutionError, match="final answer"):
        await run_workspace_task(
            Workspace(
                settings,
                inputs=WorkspaceInputs(task="Answer", files_manifest=[], memories=[]),
                interpreter_factory=make_interpreter_factory(
                    wired_sandbox, settings, asyncio.get_running_loop()
                ),
                run_id="wired-empty-submit",
                emit=wired_emit,
                selection=selection,
                root_lm=DummyLM(
                    [{"plan": "Accidentally submit blank answer", "code": "SUBMIT('   ', [])"}]
                ),
                sub_lm=DummyLM([]),
            )
        )
    assert any(isinstance(event, PythonExecFailedEvent) for event in wired_events)
    assert not any(
        isinstance(event, PythonExecCompletedEvent) and event.submission for event in wired_events
    )
    assert not [frame for frame in frames if frame.get("type") == "data-python-submission"]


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


def test_prompt_preview_redacts_media_parts_and_data_uris():
    assert _prompt_preview("plain text", 500) == "plain text"
    assert (
        _prompt_preview("prefix data:image/jpeg;base64,/9j/4AAQ== suffix", 500)
        == "prefix [data:image/jpeg] suffix"
    )
    assert (
        _prompt_preview("payload data:text/plain;charset=utf-8;base64,SGVsbG8-_w== end", 500)
        == "payload [data:text/plain] end"
    )
    b64 = "A" * 128
    assert (
        _prompt_preview(f'prefix data:text/plain;name="a,b.txt";BASE64,{b64} suffix', 500)
        == "prefix [data:text/plain] suffix"
    )
    request = Request(
        model="openai/vision",
        messages=(
            Message(
                role="user",
                parts=(
                    TextPart("Inspect"),
                    ImagePart(media_type="image/png", data="iVBORw0KGgo="),
                    DocumentPart(media_type="application/pdf", data="JVBERi0="),
                    AudioPart(media_type="audio/wav", data="UklGRg=="),
                ),
            ),
        ),
    )
    assert (
        _prompt_preview(request, 500)
        == "Inspect [dspy.Image (image/png)] [dspy.File (application/pdf)] [dspy.Audio (audio/wav)]"
    )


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
        "SUBMIT rejected; retrying",
        "SUBMIT rejected; retrying",
        "SUBMIT rejected; retrying",
        {"answer": "recovered", "artifact_paths": ["a.csv"]},
    ]
    for event in completed:
        assert "__dspy__" not in json.dumps(event.output)

    submission_frames = [frame for frame in frames if frame.get("type") == "data-python-submission"]
    assert len(submission_frames) == 1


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


def test_data_uri_redaction_handles_rfc2397_multiline_and_preserves_prose():
    secret = base64.b64encode(b"TOP_SECRET_BINARY_PAYLOAD_" * 5).decode()
    multiline = base64.encodebytes(b"TOP_SECRET_BINARY_PAYLOAD_" * 5).decode()
    multiline_60 = base64.encodebytes(b"A" * 60).decode()
    multiline_crlf = multiline.replace("\n", "\r\n")
    pem64 = "\n".join(["A" * 64, "B" * 64, "C" * 12])

    # RFC 2397 omitted media types (including charset params).
    for uri in (
        f"data:;base64,{secret}",
        f"data:;charset=utf-8;base64,{secret}",
        f"DATA:;CHARSET=UTF-8;BASE64,{secret}",
    ):
        redacted = _redact_data_uris(uri)
        assert redacted == "[data:text/plain]"
        assert secret not in redacted

    # Standalone & embedded multi-line base64.encodebytes / CRLF / PEM data URIs.
    standalone = _redact_data_uris(f"data:image/png;base64,{multiline}")
    assert "[data:image/png]" in standalone
    for line in multiline.splitlines():
        assert line not in standalone

    assert _redact_data_uris(f"data:image/png;base64,{multiline_60}") == "[data:image/png]\n"
    assert _redact_data_uris(f"data:image/png;base64,{multiline_crlf}") == "[data:image/png]\r\n"
    assert (
        _redact_data_uris(f"Look:\ndata:image/png;base64,{multiline}Describe this chart.")
        == "Look:\n[data:image/png]\nDescribe this chart."
    )
    assert (
        _redact_data_uris(f"data:;base64,{multiline}Describe this.")
        == "[data:text/plain]\nDescribe this."
    )
    assert (
        _redact_data_uris(f"data:image/png;base64,{pem64}\nDescribe this")
        == "[data:image/png]\nDescribe this"
    )
    assert (
        _redact_data_uris(f"![img](data:image/png;base64,{multiline.rstrip()})")
        == "![img]([data:image/png])"
    )
    # Escaped newlines in repr strings also redact all lines.
    redacted_repr = _redact_data_uris(repr([f"data:image/png;base64,{multiline}"]))
    for line in multiline.splitlines():
        assert line not in redacted_repr

    # Normal prose on the following line is never swallowed.
    assert (
        _redact_data_uris("data:image/png;base64,AAAA\nDescribe this")
        == "[data:image/png]\nDescribe this"
    )
    assert _redact_data_uris("data:image/png;base64,AAAA\nDescribe") == "[data:image/png]\nDescribe"
    assert (
        _redact_data_uris("data:image/png;base64,AAAA==\nDescribe") == "[data:image/png]\nDescribe"
    )
    assert (
        _redact_data_uris(
            f"data:image/png;base64,{base64.encodebytes(b'A' * 57).decode()}Describe this"
        )
        == "[data:image/png]\nDescribe this"
    )
    assert (
        _redact_data_uris(f"Use data:text/plain; it works with data:image/png;base64,{secret}")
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
        _redact_data_uris(pathological)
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
                _redact_data_uris(f"data:image/png;base64,{payload}{suffix}")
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
                _redact_data_uris(f"data:image/png;base64,{wrapped_width_single}{suffix}")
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
            redacted = _redact_data_uris(text)
            assert redacted == expected
            for line in ml.splitlines():
                assert line not in redacted

    # Consecutive data URIs on adjacent lines or separated by punctuation both redact cleanly.
    ml_padded = multiline_cases[0]
    ml_full = multiline_cases[3]
    assert (
        _redact_data_uris(f"data:image/png;base64,{b64_416}\ndata:image/jpeg;base64,{b64_416}")
        == "[data:image/png]\n[data:image/jpeg]"
    )
    assert (
        _redact_data_uris(f"data:image/png;base64,{ml_full}\ndata:image/jpeg;base64,{ml_full}")
        == "[data:image/png]\n[data:image/jpeg]"
    )
    assert (
        _redact_data_uris(f"data:image/png;base64,{ml_padded}, data:image/jpeg;base64,{ml_padded}")
        == "[data:image/png], [data:image/jpeg]"
    )

    # Short unpadded final lines before inline prose, including the 1–3 quad tails.
    for short_quads in (1, 2, 3, 4, 14):
        short_wrapped = "QUFB" * 19 + "\n" + "QUFB" * short_quads
        redacted = _redact_data_uris(f"data:image/png;base64,{short_wrapped} please")
        assert redacted == "[data:image/png] please"
        for line in short_wrapped.splitlines():
            assert line not in redacted

    # Full N = 1..200 sweep of base64.encodebytes across LF, stripped, CRLF, and repr() has 0 leaks.
    for nbytes in range(1, 201):
        ml = base64.encodebytes((b"TOP_SECRET_BINARY_PAYLOAD_" * 10)[:nbytes]).decode()
        lines = ml.splitlines()
        for suffix in (" please", ", describe it", "."):
            assert _redact_data_uris(f"data:image/png;base64,{ml.rstrip()}{suffix}") == (
                f"[data:image/png]{suffix}"
            )
        for text in (
            f"data:image/png;base64,{ml}",
            f"data:image/png;base64,{ml.rstrip()}",
            f"data:image/png;base64,{ml.replace('\n', '\r\n')}",
            repr([f"data:image/png;base64,{ml}"]),
        ):
            redacted = _redact_data_uris(text)
            for line in lines:
                assert line not in redacted


async def test_nested_rlm_timeout_recovers_wire_input_without_replaying_action(settings, tmp_path):
    sandbox = LocalSandbox(tmp_path)
    configured = settings.model_copy(update={"daytona_exec_timeout_seconds": 3})
    loop = asyncio.get_running_loop()
    factory = make_interpreter_factory(sandbox, configured, loop)
    tiny_png = (
        "data:image/png;base64,"
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    )
    root_lm = DummyLM(
        [
            {
                "plan": "Delegate image inspection to a nested RLM",
                "code": (
                    "import dspy\n"
                    f"img = dspy.Image(url={tiny_png!r})\n"
                    "res = dspy.RLM('img, task -> answer', max_iters=3)(img=img, task='recover')\n"
                    "SUBMIT(res.answer, [])"
                ),
            }
        ]
    )
    sub_lm = DummyLM(
        [
            {
                "plan": "Record side effect and time out",
                "code": (
                    "import time\n"
                    "assert type(img).__name__ == 'Image'\n"
                    "with open('child-action-count.txt', 'a', encoding='utf-8') as f:\n"
                    "    f.write('step1\\n')\n"
                    "time.sleep(6)"
                ),
            },
            {
                "plan": "Verify wire input survived reset without replaying step1",
                "code": (
                    "with open('child-action-count.txt', encoding='utf-8') as f:\n"
                    "    runs = len(f.read().splitlines())\n"
                    "SUBMIT(f'{type(img).__name__}:{runs}:{task}:{img.url.startswith(\"data:image/png;base64,\")}')"
                ),
            },
        ]
    )

    result = await run_workspace_task(
        Workspace(
            configured,
            inputs=WorkspaceInputs(
                task="Recover nested wire input", files_manifest=[], memories=[]
            ),
            interpreter_factory=factory,
            run_id="nested-wire-recovery",
            emit=AsyncMock(),
            root_lm=root_lm,
            sub_lm=sub_lm,
        )
    )
    assert result.answer == "Image:1:recover:True"
    # Root worker + initial child worker + recovered child worker, all cleaned up.
    assert len(sandbox.contexts) == 3 and set(sandbox.contexts) == set(sandbox.deleted)


def test_pre_migration_saved_state_replaces_spawn_agent_guidance(settings):
    base = build_program(settings, [])
    base_sig = base.generate_action.signature
    assert base_sig is not None
    stock_instructions = base_sig.instructions or ""
    start = stock_instructions.index("\nSub-agents (dspy):\n")
    end = stock_instructions.index("\nAvailable:\n", start)
    legacy_instructions = (
        "Optimized domain rule: always verify totals.\n\n"
        + stock_instructions[:start]
        + _LEGACY_SUB_AGENT_INSTRUCTIONS
        + stock_instructions[end:]
    )
    base.generate_action.signature = base_sig.with_instructions(legacy_instructions)
    legacy_state = base.dump_state()

    restored = build_program(settings, [], optimized_state=legacy_state)
    restored_instructions = restored.generate_action.signature.instructions or ""
    assert "spawn_agent(task)" not in restored_instructions
    assert 'dspy.RLM("context, query -> answer")' in restored_instructions
    assert "Optimized domain rule: always verify totals." in restored_instructions

    with scoped_program(base, []) as scoped:
        scoped_instructions = scoped.generate_action.signature.instructions or ""
        assert "spawn_agent(task)" not in scoped_instructions
        assert 'dspy.RLM("context, query -> answer")' in scoped_instructions
        assert "Optimized domain rule: always verify totals." in scoped_instructions

    # Slightly edited GEPA wording inside the legacy sub-agent block still upgrades cleanly.
    edited_legacy = legacy_instructions.replace(
        "delegate a distinct recursive workspace subtask", "run a recursive subtask"
    )
    base.generate_action.signature = base_sig.with_instructions(edited_legacy)
    upgraded = build_program(settings, [], optimized_state=base.dump_state())
    upgraded_instructions = upgraded.generate_action.signature.instructions or ""
    assert "spawn_agent(task)" not in upgraded_instructions
    assert 'dspy.RLM("context, query -> answer")' in upgraded_instructions
    assert "Optimized domain rule: always verify totals." in upgraded_instructions


async def test_telemetry_records_iteration_limit_when_last_output_starts_with_final(
    settings, tmp_path
):
    sandbox = LocalSandbox(tmp_path)
    configured = settings.model_copy(update={"rlm_max_iters": 1})
    factory = make_interpreter_factory(sandbox, configured, asyncio.get_running_loop())
    telemetry = TurnTelemetry()
    root_lm = DummyLM(
        [
            {"plan": "Print a draft starting with FINAL:", "code": "print('FINAL: draft')"},
            {"answer": "extracted at limit", "artifact_paths": []},
        ]
    )

    result = await run_workspace_task(
        Workspace(
            configured,
            inputs=WorkspaceInputs(task="Print FINAL draft", files_manifest=[], memories=[]),
            interpreter_factory=factory,
            run_id="forced-final-prefix",
            emit=AsyncMock(),
            root_lm=root_lm,
            sub_lm=DummyLM([]),
            telemetry=telemetry,
        )
    )
    assert result.answer == "extracted at limit"
    assert result.trajectory[-1]["output"].startswith("FINAL: ")
    assert telemetry.completion == "iteration_limit"
