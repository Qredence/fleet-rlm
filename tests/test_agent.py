"""Run the production guest worker locally and verify sandbox lifecycle and isolation."""

from __future__ import annotations

import ast
import asyncio
import base64
import hashlib
import json
import os
import sys
import threading
import time
from contextlib import aclosing
from contextvars import Context, ContextVar
from importlib.metadata import version as installed_version
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import dspy
import httpx
import mlflow
import pytest
from daytona.v2 import ConnectionError as DaytonaConnectionError
from daytona.v2.errors import QueueTimeoutError, SandboxTerminalStateError
from daytona.v2.filesystem import AsyncFileSystemService
from dspy.clients.base_lm import GLOBAL_HISTORY
from dspy.lm15 import (
    ImagePart,
    Message,
    Response,
    TextPart,
    Usage,
)
from dspy.primitives.code_interpreter import CodeExecutionError, CodeInterpreterError, FinalOutput
from dspy.utils.dummies import DummyLM
from fastapi import BackgroundTasks
from pydantic import ValidationError
from support.models import PromptCapture, write_skill
from support.sandbox import LocalSandbox

from fleet_rlm.config import Settings
from fleet_rlm.db import sessions as db_sessions
from fleet_rlm.llm import factory as llm_factory
from fleet_rlm.llm import resolution
from fleet_rlm.memory.module import (
    ProcedureDraft,
    consolidate_memory,
    recommend_procedure_scope,
    refine_turn,
)
from fleet_rlm.resources import guest_script
from fleet_rlm.rlm.agent import Workspace, WorkspaceInputs, run_workspace_task
from fleet_rlm.rlm.module import (
    _SUBMISSION_GUIDANCE,
    TurnTelemetry,
    build_program,
    default_agent_adapter,
)
from fleet_rlm.rlm.tools import (
    PythonExecCompletedEvent,
    PythonExecFailedEvent,
    PythonExecProgressEvent,
    SubagentCompletedEvent,
    SubagentFailedEvent,
    SubagentStartedEvent,
)
from fleet_rlm.sandbox.daytona import (
    ClientTimeoutError,
    DaytonaError,
    NotSupportedError,
    SandboxCleanupError,
    SandboxStartupError,
    StaleImageError,
    allocate_session_sandbox,
    delete_pending_sandbox,
    delete_sandbox_by_id,
    ephemeral_sandbox,
    make_daytona_client,
    prepare_sandbox,
    retire_session_sandbox,
    reusable_session_sandbox,
    sandbox_cleanup_failed,
)
from fleet_rlm.sandbox.files import (
    ArtifactScanLimit,
    ArtifactSizeMismatch,
    download_workspace_file,
    list_new_artifacts,
    list_workspace_files,
    read_browsable_workspace_file,
    reconcile_managed_workspace,
    stage_workspace_bytes,
    verify_staged_files,
)
from fleet_rlm.sandbox.interpreter import make_interpreter_factory
from fleet_rlm.skills import router as route
from fleet_rlm.skills.registry import SkillRegistry
from fleet_rlm.skills.router import select_skills, select_skills_async
from fleet_rlm.tracing import redact_data_uris as _redact_data_uris
from fleet_rlm.turn import runner as turn_execution
from fleet_rlm.turn import workspace as turn_workspace
from fleet_rlm.turn.sse import UiStream

TINY_PNG = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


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
    root_capture = PromptCapture()
    root.callbacks.append(root_capture)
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
    assert "dspy.RLM(" in root_capture.first_text()
    assert root.history == [] and sub.history == []
    assert len(sandbox.contexts) == 2 and set(sandbox.contexts) == set(sandbox.deleted)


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
    root_capture = PromptCapture()
    root_lm.callbacks.append(root_capture)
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
    prompt = json.dumps(root_capture.messages(0))
    assert root_lm.history == []
    assert "Failed to deep copy attribute '_user_tools'" not in caplog.text
    assert "Preloaded optimized workspace prompt" in prompt
    assert "On the penultimate" in prompt and "submit by the last action" in prompt
    assert f"1/{max_iters}" in prompt
    assert telemetry.completion == "submit"
    assert telemetry.root_actions == len(actions)


async def test_nested_rlm_timeout_recovers_wire_input_without_replaying_action(settings, tmp_path):
    sandbox = LocalSandbox(tmp_path)
    configured = settings.model_copy(update={"daytona_exec_timeout_seconds": 3})
    loop = asyncio.get_running_loop()
    factory = make_interpreter_factory(sandbox, configured, loop)
    root_lm = DummyLM(
        [
            {
                "plan": "Delegate image inspection to a nested RLM",
                "code": (
                    "import dspy\n"
                    f"img = dspy.Image(url={TINY_PNG!r})\n"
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
        pytest.skip("Configure the root .env for Daytona and the generative models")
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

                common = {
                    "interpreter_factory": factory,
                    "emit": emit,
                    "selection": selection,
                }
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
                        sub_lm=resolution.settings_lm(settings, settings.sub_llm_model),
                        root_lm=resolution.settings_lm(settings, settings.llm_model),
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
                        sub_lm=resolution.settings_lm(settings, settings.sub_llm_model),
                        root_lm=resolution.settings_lm(settings, settings.llm_model),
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


async def test_blank_submit_retries_plain_and_wired_and_nested_empty_allowed(settings, tmp_path):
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

    # Wired (skill turn) blank SUBMIT also retries cleanly in-loop without crashing the turn.
    wired_sandbox = LocalSandbox(tmp_path)
    write_skill(tmp_path, "report-skill")
    selection = select_skills(settings, SkillRegistry.load(tmp_path), "Answer", ["report-skill"])
    frames: list[dict] = []

    async def send(frame: dict) -> None:
        frames.append(frame)

    stream = UiStream("wired-empty-submit", send)
    wired_events = []
    wired_telemetry = TurnTelemetry()

    async def wired_emit(run_id, event):
        wired_events.append(event)
        await stream.publish(run_id, event)

    wired_result = await run_workspace_task(
        Workspace(
            settings,
            inputs=WorkspaceInputs(task="Answer", files_manifest=[], memories=[]),
            interpreter_factory=make_interpreter_factory(
                wired_sandbox, settings, asyncio.get_running_loop()
            ),
            run_id="wired-empty-submit",
            emit=wired_emit,
            selection=selection,
            telemetry=wired_telemetry,
            root_lm=DummyLM(
                [
                    {"plan": "Accidentally submit blank answer", "code": "SUBMIT('   ', [])"},
                    {
                        "plan": "Submit real answer",
                        "code": "SUBMIT('See [report](a.pdf) [1].', [])",
                    },
                ]
            ),
            sub_lm=DummyLM([]),
        )
    )
    assert wired_result.answer == "See [report](a.pdf) [1]."
    assert wired_telemetry.completion == "submit"
    assert wired_telemetry.python_errors == 1
    assert any(
        isinstance(event, PythonExecFailedEvent) and "nonempty answer" in event.error
        for event in wired_events
    )
    assert len([f for f in frames if f.get("type") == "data-python-submission"]) == 1

    # Nested dspy.RLM with an empty answer="" succeeds without DaytonaCodeInterpreter interference.
    nested_sandbox = LocalSandbox(tmp_path)
    nested_result = await run_workspace_task(
        Workspace(
            settings,
            inputs=WorkspaceInputs(task="Allow empty nested", files_manifest=[], memories=[]),
            interpreter_factory=make_interpreter_factory(
                nested_sandbox, settings, asyncio.get_running_loop()
            ),
            run_id="nested-empty-answer",
            emit=AsyncMock(),
            root_lm=DummyLM(
                [
                    {
                        "plan": "Spawn nested RLM returning empty string",
                        "code": (
                            "import dspy\n"
                            "res = dspy.RLM('task -> answer')(task='empty')\n"
                            "assert res.answer == ''\n"
                            "SUBMIT('nested-empty-ok', [])"
                        ),
                    }
                ]
            ),
            sub_lm=DummyLM([{"plan": "Submit empty", "code": "SUBMIT('')"}]),
        )
    )
    assert nested_result.answer == "nested-empty-ok"


async def test_non_reasoning_lm_xml_adapter_parses_plan_and_code_in_one_call(settings, tmp_path):
    requests = []

    class NonReasoningEngine:
        def complete(self, request):
            requests.append(request)
            return Response(
                id=None,
                model=request.model,
                message=Message.assistant(
                    "<plan>\nCompute the sum and submit\n</plan>\n\n"
                    "<code>\n# compute sum\nSUBMIT(str(3 + 4), [])\n</code>"
                ),
                finish_reason="stop",
                usage=Usage(input_tokens=10, output_tokens=12, total_tokens=22),
            )

    root_lm = dspy.BaseLM(
        model="openai/gpt-4o-mini",
        model_type="chat",
        cache=False,
        engine=NonReasoningEngine(),
    )
    assert root_lm.supports_reasoning is False

    result = await run_workspace_task(
        Workspace(
            settings,
            inputs=WorkspaceInputs(task="Add 3 and 4", files_manifest=[], memories=[]),
            interpreter_factory=make_interpreter_factory(
                LocalSandbox(tmp_path), settings, asyncio.get_running_loop()
            ),
            run_id="non-reasoning-xml",
            emit=AsyncMock(),
            root_lm=root_lm,
            sub_lm=DummyLM([]),
        )
    )
    assert result.answer == "7"
    assert len(requests) == 1
    system_text = requests[0].system or ""
    assert "<plan>" in system_text and "<code>" in system_text
    assert "For XML start with <code>" not in system_text
    assert isinstance(default_agent_adapter(), dspy.XMLAdapter)
    assert default_agent_adapter().use_native_function_calling is True


async def test_only_deepseek_4_models_are_asked_for_dsml(settings, tmp_path):
    dsml = "\uff5cDSML\uff5c"
    root, sub = "openai/deepseek/deepseek-v4.1-flash", "openai/gpt-4o-mini"
    prompts = {}

    def model(name, reply):
        class Engine:
            def complete(self, request):
                prompts[name] = request.system or ""
                return Response(
                    id=None,
                    model=request.model,
                    message=Message.assistant(reply),
                    finish_reason="stop",
                    usage=Usage(input_tokens=10, output_tokens=12, total_tokens=22),
                )

        return dspy.BaseLM(model=name, model_type="chat", cache=False, engine=Engine())

    # A sandbox sub-agent shares the run's adapter but is answered by the sub-model.
    code = (
        "import dspy\n"
        "answer = dspy.Predict('question -> answer')(question='3 + 4').answer\n"
        "SUBMIT(answer, [])"
    )
    result = await run_workspace_task(
        Workspace(
            settings,
            inputs=WorkspaceInputs(task="Add 3 and 4", files_manifest=[], memories=[]),
            interpreter_factory=make_interpreter_factory(
                LocalSandbox(tmp_path), settings, asyncio.get_running_loop()
            ),
            run_id="deepseek-dsml",
            emit=AsyncMock(),
            root_lm=model(
                root, f'<{dsml}parameter name="code" string="true">\n{code}\n</{dsml}parameter>'
            ),
            sub_lm=model(sub, "<answer>\n7\n</answer>"),
        )
    )
    assert result.answer == "7"
    assert f"{dsml}parameter" in prompts[root]
    assert "DSML" not in prompts[sub] and "<answer>" in prompts[sub]


def test_unreadable_deepseek_4_reply_is_asked_again_in_dsml():
    dsml = "\uff5cDSML\uff5c"
    replies = iter(
        ["print(1)", f'<{dsml}parameter name="code" string="true">print(1)</{dsml}parameter>']
    )
    prompts = []

    class Engine:
        def complete(self, request):
            prompts.append(request.system or "")
            return Response(
                id=None,
                model=request.model,
                message=Message.assistant(next(replies)),
                finish_reason="stop",
                usage=Usage(input_tokens=1, output_tokens=1, total_tokens=2),
            )

    # With the cache on, the retry must not be answered by the reply that did not parse.
    dspy.configure_cache(enable_disk_cache=False, enable_memory_cache=True)
    lm = dspy.BaseLM(
        model="openai/deepseek-v4.1-flash", model_type="chat", cache=True, engine=Engine()
    )
    with dspy.context(lm=lm, adapter=default_agent_adapter()):
        assert dspy.Predict("question -> code")(question="hi").code == "print(1)"
    assert [dsml in prompt for prompt in prompts] == [True, True]


async def test_concurrent_nested_rlms_timeout_reset_never_replays_actions(settings, tmp_path):
    sandbox = LocalSandbox(tmp_path)
    configured = settings.model_copy(update={"daytona_exec_timeout_seconds": 2})
    loop = asyncio.get_running_loop()
    factory = make_interpreter_factory(sandbox, configured, loop)

    class RoutingSubEngine:
        def __init__(self) -> None:
            self.steps = {"childA": 0, "childB": 0}

        def complete(self, request):
            prompt_text = " ".join(
                part.text
                for message in request.messages
                for part in message.parts
                if isinstance(part, TextPart)
            )
            label = "childA" if "childA" in prompt_text else "childB"
            step = self.steps[label]
            self.steps[label] += 1
            if step == 0:
                code = (
                    "import time\n"
                    "assert type(img).__name__ == 'Image'\n"
                    f"with open('{label}.txt', 'a', encoding='utf-8') as f:\n"
                    "    f.write('ran\\n')\n"
                    "time.sleep(5)"
                )
            else:
                code = (
                    f"with open('{label}.txt', encoding='utf-8') as f:\n"
                    "    runs = len(f.read().splitlines())\n"
                    f"SUBMIT(f'{label}:{{type(img).__name__}}:{{runs}}')"
                )
            return Response(
                id=None,
                model=request.model,
                message=Message.assistant(
                    f"<plan>\nStep {step}\n</plan>\n\n<code>\n{code}\n</code>"
                ),
                finish_reason="stop",
                usage=Usage(),
            )

    sub_lm = dspy.BaseLM(
        model="openai/gpt-4o-mini", model_type="chat", cache=False, engine=RoutingSubEngine()
    )
    root_lm = DummyLM(
        [
            {
                "plan": "Spawn two concurrent nested RLMs that both hit timeout reset",
                "code": (
                    "import concurrent.futures, dspy\n"
                    f"img = dspy.Image(url={TINY_PNG!r})\n"
                    "def run_child(label):\n"
                    "    rlm = dspy.RLM('img, task -> answer', max_iters=3)\n"
                    "    return rlm(img=img, task=label).answer\n"
                    "with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:\n"
                    "    out = sorted(pool.map(run_child, ['childA', 'childB']))\n"
                    "SUBMIT(','.join(out), [])"
                ),
            }
        ]
    )

    result = await run_workspace_task(
        Workspace(
            configured,
            inputs=WorkspaceInputs(
                task="Concurrent nested timeout", files_manifest=[], memories=[]
            ),
            interpreter_factory=factory,
            run_id="concurrent-nested-timeout",
            emit=AsyncMock(),
            root_lm=root_lm,
            sub_lm=sub_lm,
        )
    )
    assert result.answer == "childA:Image:1,childB:Image:1"
    assert len(sandbox.contexts) == 5 and set(sandbox.contexts) == set(sandbox.deleted)


async def test_root_tool_succeeds_during_active_nested_rlm_while_nested_is_blocked(
    settings, tmp_path
):
    sandbox = LocalSandbox(tmp_path)
    loop = asyncio.get_running_loop()
    factory = make_interpreter_factory(sandbox, settings, loop)
    child_active = asyncio.Event()
    release_child = asyncio.Event()
    root_calls = 0

    async def root_secret() -> str:
        """Root-only session tool."""
        nonlocal root_calls
        root_calls += 1
        return "root-secret-ok"

    async def wait_child() -> str:
        """Coordinate child active window with root thread."""
        child_active.set()
        await asyncio.wait_for(release_child.wait(), timeout=5)
        return "child-released"

    async def sync_root_after_child() -> str:
        """Wait until the nested RLM is running before invoking root_secret."""
        await asyncio.wait_for(child_active.wait(), timeout=5)
        return "ready"

    async def release() -> str:
        """Let the waiting nested RLM continue."""
        release_child.set()
        return "done"

    root_lm = DummyLM(
        [
            {
                "plan": "Run root_secret concurrently with an active nested RLM",
                "code": (
                    "import concurrent.futures, dspy\n"
                    "def run_child():\n"
                    "    rlm = dspy.RLM('task -> answer', tools=[root_secret, wait_child])\n"
                    "    return rlm(task='c').answer\n"
                    "def run_root():\n"
                    "    sync_root_after_child()\n"
                    "    value = root_secret()\n"
                    "    release()\n"
                    "    return value\n"
                    "with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:\n"
                    "    f_child = pool.submit(run_child)\n"
                    "    f_root = pool.submit(run_root)\n"
                    "    SUBMIT(f'{f_root.result()}|{f_child.result()}', [])"
                ),
            }
        ]
    )
    sub_lm = DummyLM(
        [
            {
                "plan": "Wait while active, then verify root_secret is unavailable in child",
                "code": (
                    "status = wait_child()\n"
                    "try:\n"
                    "    root_secret()\n"
                    "    direct = 'UNEXPECTED'\n"
                    "except NameError as exc:\n"
                    "    direct = type(exc).__name__\n"
                    "try:\n"
                    "    __dspy_tool_call__(tool='root_secret', arguments={})\n"
                    "    bridge_kw = 'UNEXPECTED'\n"
                    "except Exception as exc:\n"
                    "    bridge_kw = f'{type(exc).__name__}:{exc}'\n"
                    "try:\n"
                    "    __dspy_tool_call__('root_secret', {})\n"
                    "    bridge_pos = 'UNEXPECTED'\n"
                    "except Exception as exc:\n"
                    "    bridge_pos = f'{type(exc).__name__}:{exc}'\n"
                    "try:\n"
                    "    __dspy_tool_call__(123, {})\n"
                    "    bridge_bad = 'UNEXPECTED'\n"
                    "except Exception as exc:\n"
                    "    bridge_bad = f'{type(exc).__name__}:{exc}'\n"
                    "SUBMIT(f'{status}:{direct}:{bridge_kw}|{bridge_pos}|{bridge_bad}')"
                ),
            }
        ]
    )
    selection = SimpleNamespace(
        active_skills=(), allowed_tools=("wait_child", "sync_root_after_child", "release")
    )
    result = await run_workspace_task(
        Workspace(
            settings,
            inputs=WorkspaceInputs(task="Concurrent root tool", files_manifest=[], memories=[]),
            interpreter_factory=factory,
            run_id="root-vs-nested-tools",
            emit=AsyncMock(),
            root_lm=root_lm,
            sub_lm=sub_lm,
            selection=selection,
            host_tools={
                "wait_child": wait_child,
                "sync_root_after_child": sync_root_after_child,
                "release": release,
            },
            session_tools=[dspy.Tool(root_secret)],
        )
    )
    assert root_calls == 1
    assert result.answer.startswith("root-secret-ok|child-released:NameError:")
    assert result.answer.count("only available in the root workspace") == 2
    assert "requires a valid tool name" in result.answer
    assert "UNEXPECTED" not in result.answer


def test_legacy_pyodide_optimized_state_refreshes_to_daytona_instructions(settings):
    from fleet_rlm.config import DAYTONA_EXECUTION_INSTRUCTIONS

    legacy_program = build_program(settings, [])
    legacy_instructions = (legacy_program.generate_action.signature.instructions or "").replace(
        DAYTONA_EXECUTION_INSTRUCTIONS, dspy.PythonInterpreter.execution_instructions
    )
    assert "Pyodide/WebAssembly" in legacy_instructions
    legacy_program.generate_action.signature = (
        legacy_program.generate_action.signature.with_instructions(legacy_instructions)
    )
    legacy_state = legacy_program.dump_state()

    restored = build_program(settings, [], optimized_state=legacy_state)
    instructions = restored.generate_action.signature.instructions or ""
    assert DAYTONA_EXECUTION_INSTRUCTIONS in instructions
    assert "Pyodide/WebAssembly" not in instructions


async def test_double_cancel_during_nested_abort_still_aborts_root_and_reports_cleanup_error(
    settings,
):
    nested_started = asyncio.Event()
    release_nested = asyncio.Event()
    root_aborted = False
    order: list[str] = []

    class SlowNestedInterpreter:
        async def abort(self) -> None:
            order.append("nested-start")
            nested_started.set()
            await release_nested.wait()
            order.append("nested-end")

    class FailingRootInterpreter:
        async def abort(self) -> None:
            nonlocal root_aborted
            root_aborted = True
            order.append("root")
            raise SandboxCleanupError("root kill failed")

    from fleet_rlm.rlm.agent import _Run

    loop = asyncio.get_running_loop()
    workspace = Workspace(
        settings.model_copy(update={"turn_cancel_grace_seconds": 0.1}),
        inputs=WorkspaceInputs(task="cancel", files_manifest=[], memories=[]),
        root_lm=DummyLM([]),
        sub_lm=DummyLM([]),
        run_id="double-cancel-nested",
        emit=AsyncMock(),
        interpreter_factory=lambda **_kwargs: FailingRootInterpreter(),
    )
    run = _Run(workspace, loop)
    run._nested_interpreters.append(SlowNestedInterpreter())
    run._root_interpreter = FailingRootInterpreter()
    worker: asyncio.Future[dspy.Prediction] = loop.create_future()
    worker.set_result(dspy.Prediction(answer="done", artifact_paths=[]))

    cleanup_task = asyncio.create_task(run._cancel_and_cleanup(worker))
    await asyncio.wait_for(nested_started.wait(), timeout=2)
    # Second cancellation while nested abort is still running must not skip root.abort().
    cleanup_task.cancel()
    await asyncio.sleep(0)
    release_nested.set()
    with pytest.raises(ExceptionGroup) as caught:
        await asyncio.wait_for(cleanup_task, timeout=2)
    assert root_aborted is True
    assert order == ["nested-start", "nested-end", "root"]
    assert any(isinstance(exc, SandboxCleanupError) for exc in caught.value.exceptions)


async def test_guest_syntax_error_raises_syntax_error_and_single_source_telemetry(
    settings, tmp_path
):
    sandbox = LocalSandbox(tmp_path)
    loop = asyncio.get_running_loop()
    factory = make_interpreter_factory(sandbox, settings, loop)

    # Direct DaytonaCodeInterpreter raises Python SyntaxError with readable traceback (not JSON).
    worker = factory()
    try:
        with pytest.raises(SyntaxError) as caught:
            await asyncio.to_thread(worker.execute, "def broken(:\n")
        assert "SyntaxError" in str(caught.value)
        assert not str(caught.value).startswith("{")
    finally:
        await asyncio.to_thread(worker.shutdown)

    # In a full turn, guest SyntaxError increments telemetry.python_errors exactly once.
    telemetry = TurnTelemetry()
    result = await run_workspace_task(
        Workspace(
            settings,
            inputs=WorkspaceInputs(task="Recover syntax", files_manifest=[], memories=[]),
            interpreter_factory=factory,
            run_id="syntax-telemetry",
            emit=AsyncMock(),
            telemetry=telemetry,
            root_lm=DummyLM(
                [
                    {"plan": "Emit syntax error", "code": "def broken(:\n"},
                    {"plan": "Fix and submit", "code": "SUBMIT('syntax-fixed', [])"},
                ]
            ),
            sub_lm=DummyLM([]),
        )
    )
    assert result.answer == "syntax-fixed"
    assert telemetry.root_actions == 2
    assert telemetry.python_errors == 1
    assert telemetry.completion == "submit"

    # Hitting max_iters sets completion="iteration_limit" via _RunObserver extract callback flag.
    extract_settings = settings.model_copy(update={"rlm_max_iters": 1})
    extract_telemetry = TurnTelemetry()
    extracted = await run_workspace_task(
        Workspace(
            extract_settings,
            inputs=WorkspaceInputs(task="Extract fallback", files_manifest=[], memories=[]),
            interpreter_factory=make_interpreter_factory(
                LocalSandbox(tmp_path), extract_settings, loop
            ),
            run_id="extract-telemetry",
            emit=AsyncMock(),
            telemetry=extract_telemetry,
            root_lm=DummyLM(
                [
                    {"plan": "Explore only", "code": "print('inspected')"},
                    {"answer": "extracted-answer", "artifact_paths": []},
                ]
            ),
            sub_lm=DummyLM([]),
        )
    )
    assert extracted.answer == "extracted-answer"
    assert extract_telemetry.completion == "iteration_limit"
    assert extract_telemetry.root_actions == 1
    assert extract_telemetry.python_errors == 0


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


async def test_cancelled_abort_waits_for_pending_worker_start(settings, tmp_path, monkeypatch):
    sandbox = LocalSandbox(tmp_path)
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


async def test_should_publish_stdout_while_python_is_running(settings, tmp_path):
    sandbox = LocalSandbox(tmp_path)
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

    write_skill(tmp_path, "probe")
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


async def test_host_errors_expose_only_approved_guidance(settings, tmp_path):
    sandbox = LocalSandbox(tmp_path)
    interpreter = make_interpreter_factory(sandbox, settings, asyncio.get_running_loop())()

    def dispatch(*, tool, arguments):
        if tool == "depth":
            raise CodeExecutionError("Maximum nested RLM depth reached")
        raise ValueError("secret_api_key=sk-live-99999")

    interpreter.tools["__dspy_tool_call__"] = dispatch
    try:
        output = await asyncio.to_thread(
            interpreter.execute,
            """for name in ("lookup", "depth"):
    try:
        __dspy_tool_call__(tool=name, arguments={})
    except RuntimeError as exc:
        print(str(exc))""",
        )
        assert (
            output == "Host tool 'lookup' failed (ValueError)\nMaximum nested RLM depth reached\n"
        )
    finally:
        await asyncio.to_thread(interpreter.shutdown)


@pytest.mark.parametrize("interruption", [DaytonaConnectionError, ClientTimeoutError])
async def test_stream_resumes_at_cursor_without_repeating_host_calls(
    settings, tmp_path, monkeypatch, interruption
):
    sandbox = LocalSandbox(tmp_path)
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
    sandbox = LocalSandbox(tmp_path)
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


async def test_a_workspace_module_cannot_replace_fleets_own(tmp_path, monkeypatch, settings):
    """A json.py beside the user's files used to break every script and cell in the sandbox."""
    sandbox = LocalSandbox(tmp_path)
    monkeypatch.setattr("fleet_rlm.sandbox.daytona.WORKSPACE", str(tmp_path))
    monkeypatch.setattr("fleet_rlm.sandbox.daytona.ARTIFACTS", str(tmp_path / "artifacts"))
    (tmp_path / "artifacts").mkdir()
    report = tmp_path / "artifacts" / "report.txt"
    report.write_bytes(b"done")
    saved = (hashlib.sha256(b"done").hexdigest(), 4)
    for module in ("json", "hashlib", "stat", "queue"):
        (tmp_path / f"{module}.py").write_text("raise SystemExit('replaced')")
    (tmp_path / "helper.py").write_text("VALUE = 7")

    listed = await list_workspace_files(sandbox, timeout=10)
    assert {"helper.py", "json.py"} <= {entry["path"] for entry in listed}
    assert await read_browsable_workspace_file(sandbox, "helper.py", timeout=10) == b"VALUE = 7"
    [found] = await list_new_artifacts(sandbox, {}, settings=settings)
    assert (found["sha256"], found["size_bytes"]) == saved
    await verify_staged_files(sandbox, {str(report): saved}, timeout=10)

    interpreter = make_interpreter_factory(sandbox, settings, asyncio.get_running_loop())()
    interpreter.output_fields = [{"name": "answer"}]
    try:
        code = "import json, helper; print(json.dumps([helper.VALUE]))"
        assert await asyncio.to_thread(interpreter.execute, code) == "[7]\n"
    finally:
        await asyncio.to_thread(interpreter.shutdown)

    known = {"artifacts/report.txt": saved}
    assert await reconcile_managed_workspace(sandbox, known, timeout=10) == set(known)


async def test_workspace_staging_manifest_and_reuse_restore_only_changed_files(
    tmp_path, monkeypatch
):
    sandbox = LocalSandbox(tmp_path)
    monkeypatch.setattr("fleet_rlm.sandbox.daytona.WORKSPACE", str(tmp_path))
    monkeypatch.setattr(turn_workspace, "WORKSPACE", str(tmp_path))
    inputs = {"z.txt": b"keep", "b.txt": b"missing", "a.txt": b"original"}
    manifest = await stage_workspace_bytes(sandbox, inputs, timeout=10)
    assert manifest == [
        {
            "path": f"files/{path}",
            "kind": "input",
            "sha256": hashlib.sha256(data).hexdigest(),
            "size_bytes": len(data),
        }
        for path, data in sorted(inputs.items())
    ]
    (tmp_path / "files/b.txt").unlink()
    (tmp_path / "files/a.txt").write_bytes(b"modified")

    async def download(key, destination, *, sha256, size):
        data = inputs[key]
        assert (sha256, size) == (hashlib.sha256(data).hexdigest(), len(data))
        destination.write_bytes(data)

    storage = SimpleNamespace(download=AsyncMock(side_effect=download))
    files = [
        SimpleNamespace(
            path=row["path"],
            object_key=Path(row["path"]).name,
            sha256=row["sha256"],
            size_bytes=row["size_bytes"],
        )
        for row in manifest
    ]
    restored = await turn_workspace.hydrate_workspace(
        SimpleNamespace(storage=storage), sandbox, files, 10, reused=True
    )
    assert restored == 2
    assert sorted(call.args[0] for call in storage.download.await_args_list) == ["a.txt", "b.txt"]
    assert {path: (tmp_path / "files" / path).read_bytes() for path in inputs} == inputs


async def test_rpc_frame_limit_allows_multimegabyte_media_and_rejects_oversized(settings, tmp_path):
    sandbox = LocalSandbox(tmp_path)
    interpreter = make_interpreter_factory(sandbox, settings, asyncio.get_running_loop())()
    received_lengths: list[int] = []
    interpreter.tools["upload_blob"] = lambda payload: received_lengths.append(len(payload)) or "ok"

    async def execute(code: str) -> str | FinalOutput:
        return await asyncio.to_thread(interpreter.execute, code)

    try:
        # >1 MiB payload (would fail under the old 1 MiB ceiling) succeeds under 4 MiB.
        assert await execute("print(upload_blob('x' * 1_600_000))") == "ok\n"
        assert received_lengths == [1_600_000]

        # >4 MiB payload still fails cleanly inside the guest.
        with pytest.raises(CodeExecutionError, match="exceeds the size limit"):
            await execute("upload_blob('x' * 4_500_000)")
    finally:
        await asyncio.to_thread(interpreter.shutdown)


async def test_timeout_reset_replays_dspy_setup_and_active_skills_while_clearing_user_vars(
    settings, tmp_path
):
    sandbox = LocalSandbox(tmp_path)
    short_settings = settings.model_copy(update={"daytona_exec_timeout_seconds": 2})
    factory = make_interpreter_factory(sandbox, short_settings, asyncio.get_running_loop())
    write_skill(tmp_path, "audit-check")
    selection = select_skills(
        short_settings, SkillRegistry.load(tmp_path), "Check", ["audit-check"]
    )

    root_lm = DummyLM(
        [
            {
                "plan": "Set a user variable, verify active_skills and dspy.Predict",
                "code": (
                    "ephemeral_var = 99\n"
                    "assert 'audit-check' in active_skills\n"
                    "print(dspy.Predict('question -> answer')(question='before').answer)"
                ),
            },
            {"plan": "Trigger timeout reset", "code": "import time\ntime.sleep(5)"},
            {
                "plan": "Verify user var cleared while active_skills and dspy bridge survive",
                "code": (
                    "assert 'ephemeral_var' not in globals()\n"
                    "assert 'audit-check' in active_skills\n"
                    "reply = dspy.Predict('question -> answer')(question='after').answer\n"
                    "SUBMIT(reply, [])"
                ),
            },
        ]
    )
    sub_lm = DummyLM([{"answer": "before-ok"}, {"answer": "after-ok"}])

    result = await run_workspace_task(
        Workspace(
            short_settings,
            inputs=WorkspaceInputs(task="Recover from timeout", files_manifest=[], memories=[]),
            interpreter_factory=factory,
            run_id="timeout-replay",
            emit=AsyncMock(),
            selection=selection,
            root_lm=root_lm,
            sub_lm=sub_lm,
        )
    )
    assert result.answer == "after-ok"
    assert len(sandbox.contexts) == 2 and set(sandbox.contexts) == set(sandbox.deleted)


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
        events = []

        async def emit(_run_id, event):
            events.append(type(event))

        async def wait_in_child():
            child_running.set()
            await asyncio.Future()

        root_lm = DummyLM(
            [
                {
                    "plan": "Run the child",
                    "code": (
                        "import dspy\n"
                        "dspy.RLM('task -> answer', tools=[wait_in_child])("
                        "task='Wait in the child')"
                    ),
                }
            ]
        )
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
            assert not {SubagentCompletedEvent, SubagentFailedEvent} & set(events)
        mlflow.flush_trace_async_logging()
        trace = mlflow.get_trace(span.trace_id)
        cancelled_cells = [
            cell
            for cell in trace.data.spans
            if cell.attributes.get("daytona.execution.status") == "cancelled"
        ]
        assert len({cell.attributes["daytona.worker_id"] for cell in cancelled_cells}) == 2
        print(f"recursive stop in {elapsed:.3f}s, MLflow trace {span.trace_id}, sandbox {vm.id}")


async def test_payload_too_large_resets_worker_and_stream_events_report_reason(
    settings, tmp_path, monkeypatch
):
    from daytona.v2 import (
        PayloadTooLargeError,
        StreamLogEofEvent,
        StreamLogStateEvent,
        StreamLogWarningEvent,
        WaitResult,
    )

    sandbox = LocalSandbox(tmp_path)
    factory = make_interpreter_factory(sandbox, settings, asyncio.get_running_loop())
    worker = factory()
    worker.output_fields = [{"name": "answer"}]
    try:
        assert await asyncio.to_thread(worker.execute, "x = 1\nprint(x)") == "1\n"
        first_handle = worker._handle

        async def oversized_stream(*, cursor, encoding):
            raise PayloadTooLargeError("too large", status_code=413, code="PAYLOAD_TOO_LARGE")
            yield  # pragma: no cover

        monkeypatch.setattr(first_handle, "stream_logs", oversized_stream)
        with pytest.raises(CodeExecutionError, match=r"transport limit.*reset"):
            await asyncio.to_thread(worker.execute, "print('big')")
        assert worker._closed is False
        assert worker._handle is None
        assert await asyncio.to_thread(
            worker.execute, "assert 'x' not in globals()\nSUBMIT('ok')"
        ) == FinalOutput({"answer": "ok"})
    finally:
        await asyncio.to_thread(worker.shutdown)

    cases = [
        (
            StreamLogWarningEvent(message="truncated", cursor="1", first_available_cursor="2"),
            "truncated before the cell completed",
        ),
        (
            StreamLogStateEvent(result=WaitResult(reason="exited", exit_code=137), cursor="1"),
            "exited, exit_code=137",
        ),
        (StreamLogEofEvent(cursor="1"), "exited before completing"),
    ]
    for event, expected in cases:
        broken = factory()
        try:
            await asyncio.to_thread(broken.start)

            async def single_event(*, cursor, encoding, item=event):
                yield item

            monkeypatch.setattr(broken._handle, "stream_logs", single_event)
            with pytest.raises(CodeInterpreterError) as caught:
                await asyncio.to_thread(broken.execute, "print(1)")
            assert expected in str(caught.value.__cause__)
            assert broken._closed is True
        finally:
            await asyncio.to_thread(broken.shutdown)


async def test_retire_session_sandbox_skips_deleting_and_guards_live_failures(tmp_path):
    sandbox = LocalSandbox(tmp_path)
    sandbox.state = "destroying"
    daytona = SimpleNamespace(
        v2=SimpleNamespace(
            get=AsyncMock(return_value=sandbox),
            delete=AsyncMock(),
        )
    )
    await retire_session_sandbox(daytona, sandbox.id)
    daytona.v2.delete.assert_not_awaited()

    # If delete times out waiting for destroyed, accept once Daytona confirms deleting.
    started = LocalSandbox(tmp_path)
    started.state = "started"
    deleting = LocalSandbox(tmp_path)
    deleting.state = "destroying"
    daytona.v2.get = AsyncMock(side_effect=[started, deleting])
    daytona.v2.delete = AsyncMock(side_effect=DaytonaError("wait timed out"))
    await retire_session_sandbox(daytona, started.id)
    daytona.v2.delete.assert_awaited_once_with(started.id, timeout=30)

    # If delete failed and the VM is still running, propagate so callers refuse to leak it.
    daytona.v2.get = AsyncMock(side_effect=[started, started])
    with pytest.raises(DaytonaError, match="wait timed out"):
        await retire_session_sandbox(daytona, started.id)


def _probe_runner(tmp_path: Path, mismatch: str | None = None, *, reuse: bool = False):
    """Run the prepare_workspace job against tmp_path, optionally simulating a stale runtime."""
    setup = {
        None: "",
        "missing": "importlib.metadata.version = lambda pkg: _missing(pkg)",
        "missing_pydantic": (
            "importlib.metadata.version = lambda pkg: "
            "_missing(pkg) if pkg == 'pydantic' else _version(pkg)"
        ),
        "python": "sys.version_info = (3, 13, 0)",
        "dspy": (
            "importlib.metadata.version = lambda pkg: '0' if pkg == 'dspy' else _version(pkg)"
        ),
        "pydantic": (
            "importlib.metadata.version = lambda pkg: '0' if pkg == 'pydantic' else _version(pkg)"
        ),
    }[mismatch]

    async def run_guest(*, argv, timeout, execution_timeout):
        assert argv[:3] == ["python", "-I", "-c"]
        folders = [] if reuse else ["/workspace/files", "/workspace/artifacts"]
        assert argv[4] == "prepare_workspace"
        assert argv[7:] == folders
        guest_args = [*argv[4:7], *(str(tmp_path / Path(folder).name) for folder in folders)]
        if mismatch is None:
            command = [sys.executable, "-I", "-c", argv[3], *guest_args]
        else:
            harness = (
                "import importlib.metadata, sys\n"
                "_version = importlib.metadata.version\n"
                "def _missing(pkg):\n"
                "    raise importlib.metadata.PackageNotFoundError(pkg)\n"
                f"{setup}\n"
                f"sys.argv = {['probe', *guest_args]!r}\n"
                f"exec(compile({argv[3]!r}, '<probe>', 'exec'))\n"
            )
            command = [sys.executable, "-c", harness]
        process = await asyncio.create_subprocess_exec(*command, stdout=asyncio.subprocess.PIPE)
        stdout, _ = await process.communicate()
        return SimpleNamespace(exit_code=process.returncode, stdout=stdout.decode())

    return run_guest


@pytest.mark.parametrize("mismatch", ["missing", "missing_pydantic", "python", "dspy", "pydantic"])
async def test_prepare_sandbox_rejects_stale_runtime_and_cleans_up(settings, tmp_path, mismatch):
    sandbox = LocalSandbox(tmp_path)
    sandbox.process = SimpleNamespace(run=_probe_runner(tmp_path, mismatch))
    with pytest.raises(StaleImageError, match=r"Python 3\.14 and matching DSPy and Pydantic"):
        await prepare_sandbox(sandbox)
    assert not (tmp_path / "files").exists()
    assert not (tmp_path / "artifacts").exists()

    daytona = SimpleNamespace(
        v2=SimpleNamespace(
            create=AsyncMock(return_value=sandbox),
            delete=AsyncMock(),
            find_by_name=AsyncMock(return_value=[]),
        )
    )
    with pytest.raises(StaleImageError, match=r"Python 3\.14 and matching DSPy and Pydantic"):
        async with ephemeral_sandbox(daytona, settings):
            pytest.fail("a stale image must not yield")
    daytona.v2.delete.assert_awaited_once_with(sandbox.id, timeout=30)


async def test_prepare_sandbox_accepts_python_314_and_creates_workspace_dirs(tmp_path):
    ast.parse(guest_script("ops"), feature_version=(3, 13))
    sandbox = LocalSandbox(tmp_path)
    sandbox.process = SimpleNamespace(run=_probe_runner(tmp_path))

    await prepare_sandbox(sandbox)

    sandbox.refresh_data.assert_awaited_once()
    assert (tmp_path / "files").is_dir()
    assert (tmp_path / "artifacts").is_dir()


async def test_reusable_session_sandbox_probes_started_vm_despite_matching_dspy_label(tmp_path):
    stale = LocalSandbox(tmp_path / "stale")
    assert stale.state == "started"
    assert stale.labels["fleet-dspy"] == installed_version("dspy")
    stale.process = SimpleNamespace(run=_probe_runner(tmp_path / "stale", "python", reuse=True))
    stale_daytona = SimpleNamespace(
        v2=SimpleNamespace(get=AsyncMock(return_value=stale), delete=AsyncMock())
    )

    assert await reusable_session_sandbox(stale_daytona, stale.id) is None
    stale_daytona.v2.get.assert_awaited_once_with(stale.id)
    stale_daytona.v2.delete.assert_awaited_once_with(stale.id, timeout=30)
    stale.refresh_data.assert_not_awaited()
    assert not (tmp_path / "stale" / "files").exists()

    ready = LocalSandbox(tmp_path / "ready")
    workspace = tmp_path / "ready"
    workspace.mkdir()
    (workspace / "files").write_text("Hydration will repair this path.")
    assert ready.state == "started"
    assert ready.labels["fleet-dspy"] == installed_version("dspy")
    ready.process = SimpleNamespace(run=_probe_runner(workspace, reuse=True))
    ready_daytona = SimpleNamespace(
        v2=SimpleNamespace(get=AsyncMock(return_value=ready), delete=AsyncMock())
    )

    assert await reusable_session_sandbox(ready_daytona, ready.id) is ready
    ready_daytona.v2.get.assert_awaited_once_with(ready.id)
    ready_daytona.v2.delete.assert_not_awaited()
    ready.refresh_data.assert_not_awaited()
    assert (workspace / "files").is_file()
    assert not (workspace / "artifacts").exists()


@pytest.mark.parametrize("recovering", [False, True])
async def test_chat_sandbox_discards_stale_allocation_before_rebind_and_hydrate(
    settings, tmp_path, monkeypatch, recovering
):
    sandbox = LocalSandbox(tmp_path)
    sandbox.process = SimpleNamespace(run=_probe_runner(tmp_path, "python"))
    daytona = SimpleNamespace(
        v2=SimpleNamespace(
            create=AsyncMock(return_value=sandbox),
            find_by_name=AsyncMock(return_value=[SimpleNamespace(id=sandbox.id)]),
            get=AsyncMock(return_value=sandbox),
            delete=AsyncMock(),
        )
    )
    session = SimpleNamespace(
        id=uuid4(),
        daytona_sandbox_id=None,
        pending_sandbox_name="fleet-pending" if recovering else None,
        sandbox_needs_cleanup=False,
    )
    reserve = AsyncMock(return_value=("fleet-pending", recovering))
    rebind = AsyncMock()
    hydrate = AsyncMock()
    monkeypatch.setattr(db_sessions, "reserve_session_sandbox", reserve)
    monkeypatch.setattr(db_sessions, "rebind_session_sandbox", rebind)
    monkeypatch.setattr(turn_execution, "hydrate_workspace", hydrate)

    runtime = SimpleNamespace(sessionmaker=object(), settings=settings)
    turn = SimpleNamespace(
        run_id=uuid4(),
        session_id=session.id,
        sandbox_for_cleanup=None,
    )
    execution = turn_execution.TurnExecution(
        runtime, turn, asyncio.Queue(), BackgroundTasks(), trace=None
    )
    runtime.daytona = daytona

    with pytest.raises(StaleImageError, match=r"Python 3\.14 and matching DSPy and Pydantic"):
        await execution.open_sandbox(session, settings)

    if recovering:
        daytona.v2.find_by_name.assert_awaited_once_with(
            "fleet-pending", region=settings.daytona_region
        )
        daytona.v2.get.assert_awaited_once_with(sandbox.id)
        daytona.v2.create.assert_not_awaited()
    else:
        daytona.v2.create.assert_awaited_once()
        daytona.v2.find_by_name.assert_not_awaited()
    daytona.v2.delete.assert_awaited_once_with(sandbox.id, timeout=30)
    rebind.assert_not_awaited()
    hydrate.assert_not_awaited()
    assert not (tmp_path / "files").exists()
    assert not (tmp_path / "artifacts").exists()


@pytest.fixture
def daytona_http_fallback(monkeypatch):
    monkeypatch.delenv("DAYTONA_V2_API_URL", raising=False)
    monkeypatch.setenv("DAYTONA_SANDBOX_EVENTS", "0")
    for proxy in ("ALL_PROXY", "HTTP_PROXY", "HTTPS_PROXY"):
        monkeypatch.delenv(proxy, raising=False)
        monkeypatch.delenv(proxy.lower(), raising=False)


@pytest.mark.parametrize("cleanup_error", [None, DaytonaError("delete failed")])
@pytest.mark.parametrize(
    "failure",
    [
        SandboxTerminalStateError("failed-vm", "error", operation="create"),
        QueueTimeoutError("failed-vm", "queued", operation="create"),
    ],
)
async def test_sandbox_that_fails_during_create_is_deleted(settings, failure, cleanup_error):
    daytona = SimpleNamespace(
        v2=SimpleNamespace(
            create=AsyncMock(side_effect=failure), delete=AsyncMock(side_effect=cleanup_error)
        )
    )
    with pytest.raises(SandboxStartupError) as caught:
        await allocate_session_sandbox(daytona, settings, "fleet-pending")
    assert caught.value.__cause__ is failure
    daytona.v2.delete.assert_awaited_once_with("failed-vm", timeout=30)


@pytest.mark.parametrize("batch_outcome", ["complete", "partial", "missing_route"])
async def test_pending_daytona_cleanup_retries_regional_search_page(
    settings, monkeypatch, daytona_http_fallback, batch_outcome
):
    # Exercise SDK retry decisions without waiting for network backoff.
    monkeypatch.setattr("daytona.v2._pages._sleep", AsyncMock())
    monkeypatch.setattr("daytona.v2._events._BATCH_MIN_INTERVAL_S", 0.01)
    monkeypatch.setattr("daytona.v2._events._BATCH_MAX_INTERVAL_S", 0.02)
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


async def test_ephemeral_sandbox_creates_without_volumes_and_always_deletes(settings, tmp_path):
    sandbox = LocalSandbox(tmp_path)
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


async def test_artifact_scan_budgets_include_unchanged_files_and_skipped_entries(
    tmp_path, monkeypatch, settings
):
    sandbox = LocalSandbox(tmp_path)
    root = tmp_path / "artifacts"
    nested = root / "nested"
    nested.mkdir(parents=True)
    (nested / "unchanged.txt").write_bytes(b"old")
    (nested / "changed.txt").write_bytes(b"new")
    (root / "link").symlink_to(nested, target_is_directory=True)
    monkeypatch.setattr("fleet_rlm.sandbox.daytona.WORKSPACE", str(tmp_path))
    monkeypatch.setattr("fleet_rlm.sandbox.daytona.ARTIFACTS", str(root))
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


@pytest.mark.parametrize("expected_size", [0, 2, 8, 10])
async def test_artifact_download_requires_exact_size_using_pinned_sdk(tmp_path, expected_size):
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
    if expected_size != 8:
        with pytest.raises(ArtifactSizeMismatch):
            await download_workspace_file(
                sandbox, "artifacts/out.txt", destination, timeout=10, expected_size=expected_size
            )
        if expected_size < 8:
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


async def test_verify_staged_files_rejects_tampered_symlink_fifo_and_size_mismatch(tmp_path):
    sandbox = LocalSandbox(tmp_path)
    content = b"col\n42\n"
    good = (hashlib.sha256(content).hexdigest(), len(content))
    # More than one batch, so a bad file must be found wherever it is.
    files = {str(tmp_path / f"{index}.csv"): good for index in range(201)}
    for path in files:
        Path(path).write_bytes(content)
    await verify_staged_files(sandbox, files, timeout=10)

    first, last = Path(next(iter(files))), Path(list(files)[-1])

    async def rejected(expected=files):
        with pytest.raises(SandboxStartupError, match="integrity"):
            await verify_staged_files(sandbox, expected, timeout=10)

    for regular in (first, last):
        # Modified bytes with identical length fail SHA-256 verification.
        regular.write_bytes(b"col\n99\n")
        await rejected()

        # Size mismatch fails before hashing.
        regular.write_bytes(content + b"extra")
        await rejected()

        # Symlink to a valid regular file is refused by O_NOFOLLOW.
        regular.unlink()
        regular.symlink_to(tmp_path / "1.csv")
        await rejected()

        regular.unlink()
        await rejected()
        regular.write_bytes(content)

    # FIFO is refused immediately by O_NONBLOCK + S_ISREG without blocking.
    fifo = tmp_path / "pipe.csv"
    os.mkfifo(fifo)
    await rejected({str(fifo): (good[0], 0)})
    await verify_staged_files(sandbox, files, timeout=10)


async def test_daytona_client_timeout_chains_timeout_error_across_transport_and_startup(
    settings, tmp_path, monkeypatch
):
    sandbox = LocalSandbox(tmp_path)
    loop = asyncio.get_running_loop()

    # 1. Exhausted stream_logs retries on ClientTimeoutError chain TimeoutError.
    interpreter = make_interpreter_factory(sandbox, settings, loop)()
    await asyncio.to_thread(interpreter.start)
    handle = interpreter._handle
    assert handle is not None
    attempts = 0

    async def always_timeout(*, cursor, encoding):
        nonlocal attempts
        del cursor, encoding
        attempts += 1
        raise ClientTimeoutError("stream timed out")
        yield  # pragma: no cover

    monkeypatch.setattr(handle, "stream_logs", always_timeout)
    try:
        with pytest.raises(CodeInterpreterError, match="transport failed or timed out") as caught:
            await asyncio.to_thread(interpreter.execute, "print(1)")
        assert attempts == 3
        assert llm_factory.is_timeout_error(caught.value) is True
        assert isinstance(caught.value.__cause__, TimeoutError)
        assert isinstance(caught.value.__cause__.__cause__, ClientTimeoutError)
    finally:
        await interpreter.abort()

    # 2. Direct ClientTimeoutError on write_stdin also chains TimeoutError.
    interpreter2 = make_interpreter_factory(sandbox, settings, loop)()
    await asyncio.to_thread(interpreter2.start)
    handle2 = interpreter2._handle
    assert handle2 is not None
    monkeypatch.setattr(
        handle2, "write_stdin", AsyncMock(side_effect=ClientTimeoutError("stdin timed out"))
    )
    try:
        with pytest.raises(CodeInterpreterError, match="transport failed or timed out") as caught2:
            await asyncio.to_thread(interpreter2.execute, "print(1)")
        assert llm_factory.is_timeout_error(caught2.value) is True
        assert isinstance(caught2.value.__cause__, TimeoutError)
        assert isinstance(caught2.value.__cause__.__cause__, ClientTimeoutError)
    finally:
        await interpreter2.abort()

    # 3. Exhausted DaytonaConnectionError retries are NOT misclassified as TimeoutError.
    interpreter3 = make_interpreter_factory(sandbox, settings, loop)()
    await asyncio.to_thread(interpreter3.start)
    handle3 = interpreter3._handle
    assert handle3 is not None

    async def always_disconnect(*, cursor, encoding):
        del cursor, encoding
        raise DaytonaConnectionError("connection dropped")
        yield  # pragma: no cover

    monkeypatch.setattr(handle3, "stream_logs", always_disconnect)
    try:
        with pytest.raises(CodeInterpreterError, match="transport failed or timed out") as caught3:
            await asyncio.to_thread(interpreter3.execute, "print(1)")
        assert llm_factory.is_timeout_error(caught3.value) is False
    finally:
        await interpreter3.abort()

    # 4. ClientTimeoutError during worker startup chains TimeoutError too.
    failing_sandbox = SimpleNamespace(
        id="timeout-start-sandbox",
        process=SimpleNamespace(
            start=AsyncMock(side_effect=ClientTimeoutError("start timed out")),
            kill_all=AsyncMock(),
        ),
    )
    interpreter4 = make_interpreter_factory(failing_sandbox, settings, loop)()
    with pytest.raises(CodeInterpreterError, match="startup failed") as caught4:
        await asyncio.to_thread(interpreter4.start)
    assert llm_factory.is_timeout_error(caught4.value) is True
    assert isinstance(caught4.value.__cause__, TimeoutError)
    assert isinstance(caught4.value.__cause__.__cause__, ClientTimeoutError)

    # 5. Wedged sandbox where stream_logs AND kill_all both fail preserves timeout AND cleanup flag.
    interpreter5 = make_interpreter_factory(sandbox, settings, loop)()
    await asyncio.to_thread(interpreter5.start)
    handle5 = interpreter5._handle
    assert handle5 is not None
    monkeypatch.setattr(handle5, "stream_logs", always_timeout)
    monkeypatch.setattr(
        sandbox, "kill_all", AsyncMock(side_effect=ClientTimeoutError("kill_all timed out"))
    )
    with pytest.raises(ExceptionGroup, match="timed out and cleanup failed") as caught5:
        await asyncio.to_thread(interpreter5.execute, "print(1)")
    assert llm_factory.is_timeout_error(caught5.value) is True
    assert sandbox_cleanup_failed(caught5.value) is True

    # 6. sandbox_cleanup_failed traverses __context__ chains, not only __cause__.
    def _raise_outer_during_teardown() -> None:
        try:
            raise SandboxCleanupError("cleanup failed")
        finally:
            raise RuntimeError("outer teardown error")

    with pytest.raises(RuntimeError, match="outer teardown error") as chained:
        _raise_outer_during_teardown()
    assert sandbox_cleanup_failed(chained.value) is True


async def test_workspace_worker_runs_on_daemon_thread_and_preserves_context(settings, tmp_path):
    sentinel: ContextVar[str] = ContextVar("worker_context_sentinel", default="unset")
    observed: dict[str, object] = {}

    class ObservingEngine:
        def complete(self, request):
            current = threading.current_thread()
            observed["daemon"] = current.daemon
            observed["name"] = current.name
            observed["context"] = sentinel.get()
            return Response(
                id=None,
                model=request.model,
                message=Message.assistant(
                    "<plan>\nDone\n</plan>\n<code>\nSUBMIT('ok', [])\n</code>"
                ),
                finish_reason="stop",
                usage=Usage(),
            )

    root_lm = dspy.BaseLM(
        model="openai/gpt-4o-mini", model_type="chat", cache=False, engine=ObservingEngine()
    )
    sandbox = LocalSandbox(tmp_path)
    loop = asyncio.get_running_loop()
    token = sentinel.set("propagated-value")
    try:
        result = await run_workspace_task(
            Workspace(
                settings,
                inputs=WorkspaceInputs(task="Check thread", files_manifest=[], memories=[]),
                run_id="daemon-check",
                interpreter_factory=make_interpreter_factory(sandbox, settings, loop),
                emit=AsyncMock(),
                root_lm=root_lm,
                sub_lm=root_lm,
            )
        )
    finally:
        sentinel.reset(token)

    assert result.answer == "ok"
    assert observed["daemon"] is True
    assert str(observed["name"]).startswith("fleet-rlm-")
    assert observed["context"] == "propagated-value"


async def test_dspy_boundaries_disable_history_in_clean_context(settings, tmp_path):
    write_skill(tmp_path, "table", "Analyze tabular CSV files")
    registry = SkillRegistry.load(tmp_path)
    before_global = len(GLOBAL_HISTORY)

    async def exercise_boundaries() -> None:
        assert dspy.settings.disable_history is False

        # 1. agent.run_workspace_task
        root_lm = DummyLM([{"plan": "Done", "code": "SUBMIT('verified', [])"}])
        sandbox = LocalSandbox(tmp_path / "sandbox")
        (tmp_path / "sandbox").mkdir()
        result = await run_workspace_task(
            Workspace(
                settings,
                inputs=WorkspaceInputs(task="Say verified", files_manifest=[], memories=[]),
                run_id="boundary-history",
                interpreter_factory=make_interpreter_factory(
                    sandbox, settings, asyncio.get_running_loop()
                ),
                emit=AsyncMock(),
                root_lm=root_lm,
                sub_lm=root_lm,
            )
        )
        assert result.answer == "verified"
        assert root_lm.history == []

        # 2. skills.select_skills_async, select_skills, and direct SkillRouter calls
        skill_field = route._field_name(registry.skills[0])
        skill_lm = DummyLM([{skill_field: {"noul": 0.9}}] * 4)
        selected_async = await select_skills_async(
            settings, registry, "Analyze CSV", decision_lm=skill_lm
        )
        selected_sync = select_skills(settings, registry, "Analyze CSV", decision_lm=skill_lm)
        router = route.build_skill_selector(registry.skills, decision_model=skill_lm.model)
        with dspy.context(lm=skill_lm):
            direct_sync = router(task="Analyze CSV")
            direct_async = await router.acall(task="Analyze CSV")
        assert [s.name for s in selected_async.active_skills] == ["table"]
        assert [s.name for s in selected_sync.active_skills] == ["table"]
        assert direct_sync.selected_skills == ["table"]
        assert direct_async.selected_skills == ["table"]
        assert skill_lm.history == []

        # 3. memory.consolidate_memory, refine_turn, and recommend_procedure_scope
        gate_lm = DummyLM(
            [
                {
                    "worth_saving": {"noul": 0.95},
                    "action": {
                        "probabilities": {"insert": 0.9, "update": 0.05, "skip": 0.05},
                        "confidence": 0.9,
                    },
                },
                {
                    "scope": {
                        "probabilities": {"global": 0.9, "session": 0.1},
                        "confidence": 0.9,
                    }
                },
            ]
        )
        distill_lm = DummyLM(
            [
                {"content": "User prefers euros.", "supersedes_id": None},
                {
                    "memory": {
                        "content": "Reuse opened snippets.",
                        "evidence_ref": "rlm.root_actions",
                        "skill_name": "table",
                    }
                },
            ]
        )
        candidate = await consolidate_memory(
            settings,
            "Always use euros.",
            "Understood.",
            [],
            sub_lm=distill_lm,
            decision_lm=gate_lm,
        )
        assert candidate.action == "insert" and candidate.content == "User prefers euros."
        draft = await refine_turn("Analyze CSV", ["table"], {"rlm.root_actions": 2}, lm=distill_lm)
        assert isinstance(draft, ProcedureDraft)
        scope = await recommend_procedure_scope(draft, lm=gate_lm)
        assert scope == "global"
        assert gate_lm.history == []
        assert distill_lm.history == []

    await asyncio.create_task(exercise_boundaries(), context=Context())
    assert len(GLOBAL_HISTORY) == before_global
