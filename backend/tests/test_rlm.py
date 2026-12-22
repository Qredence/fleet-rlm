"""The workspace program: history, instructions, recursion and submission."""

import asyncio
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import dspy
import pytest
from dspy.clients.call_context import stream_emitted
from dspy.lm15 import Message, Response, Usage
from dspy.primitives.repl_types import REPLEntry
from dspy.utils.dummies import DummyLM
from dspy.utils.exceptions import AdapterParseError, LMUnexpectedError
from pydantic import ValidationError
from support.sandbox import LocalSandbox
from support.skills import write_skill

from fleet_rlm import llm, workspace_files
from fleet_rlm.agent import Workspace, WorkspaceInputs, run_workspace_task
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
    bound_history,
    build_program,
    invoke_workspace,
    strip_dynamic_tool_docs,
)
from fleet_rlm.rlm.adapter import _CORRECTIVE_XML_INSTRUCTIONS
from fleet_rlm.rlm.program import (
    _ACTION_FORMAT_GUIDANCE,
    _ACTION_GUIDANCE,
    _SUBMISSION_GUIDANCE,
    _TOOL_DOCS_HEADER,
    apply_submission_guidance,
)
from fleet_rlm.skills import (
    SkillRegistry,
    select_skills,
)
from fleet_rlm.tools import (
    ChildCallbacks,
    PythonExecFailedEvent,
    PythonExecStartedEvent,
    ReasoningEvent,
    RunResultEvent,
    RunStartedEvent,
    SubagentCompletedEvent,
    SubagentStartedEvent,
)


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


async def test_serving_offline_recursion_parity(settings, tmp_path, monkeypatch):
    from contextlib import nullcontext

    from fleet_rlm import optimize

    loop = asyncio.get_running_loop()
    sandbox = LocalSandbox(tmp_path)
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
    program = optimize.offline.OfflineWorkspaceProgram(settings, sub_lm=sub2, pool=pool)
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
            settings.model_copy(update={"rlm_max_iters": 1, "history_max_chars": 0}),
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
