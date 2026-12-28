"""Python cells in a worker process: output, host tools, deadlines and failures."""

import asyncio
import hashlib
import json
import os
from contextlib import AsyncExitStack, aclosing
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import dspy
import mlflow
import pytest
from dspy.primitives.code_interpreter import CodeExecutionError, CodeInterpreterError, FinalOutput
from dspy.utils.dummies import DummyLM
from mlflow.entities import SpanStatusCode
from support.sandbox import LocalSandbox
from support.skills import write_skill

from fleet_rlm.activity import RunActivity
from fleet_rlm.agent import Workspace, WorkspaceInputs, run_workspace_task
from fleet_rlm.config import Settings
from fleet_rlm.http.turn.project_files import ProjectFiles
from fleet_rlm.http.turn.workspace import session_tools
from fleet_rlm.interpreter import (
    ClientTimeoutError,
    DaytonaConnectionError,
    DaytonaError,
    SandboxCleanupError,
    ephemeral_sandbox,
    make_daytona_client,
    make_interpreter_factory,
    sandbox_cleanup_failed,
)
from fleet_rlm.interpreter import code as interpreter_code
from fleet_rlm.skills import (
    SkillRegistry,
    select_skills,
    skill_read_tools,
)
from fleet_rlm.tools import (
    PythonExecCompletedEvent,
    PythonExecProgressEvent,
    SubagentCompletedEvent,
    SubagentFailedEvent,
)
from fleet_rlm.workspace_files import (
    list_new_artifacts,
    list_workspace_files,
    read_browsable_workspace_file,
    reconcile_managed_workspace,
    verify_staged_files,
)


async def test_daytona_cell_spans_are_nested_and_preserve_execution_results(
    settings, tmp_path, monkeypatch
):
    monkeypatch.setenv("MLFLOW_TRACKING_URI", f"sqlite:///{tmp_path / 'traces.db'}")
    sandbox = LocalSandbox(tmp_path)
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


async def test_interpreter_outputs_artifacts_and_cancelled_replies(settings, tmp_path, monkeypatch):
    sandbox = LocalSandbox(tmp_path)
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
        assert json.loads(str(error.value)) == {
            "name": "ValueError",
            "message": "bad data",
            "traceback": "Traceback (most recent call last):\n"
            '  File "<workspace>", line 1, in <module>\nValueError: bad data\n',
        }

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


async def test_should_raise_recoverable_execution_error_and_reset_context_when_cell_times_out(
    settings, tmp_path, monkeypatch
):
    sandbox = LocalSandbox(tmp_path)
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
    sandbox = LocalSandbox(tmp_path)
    loop = asyncio.get_running_loop()
    interpreter = make_interpreter_factory(sandbox, settings, loop, turn_deadline=loop.time())()
    with pytest.raises(TimeoutError, match="Turn timed out"):
        await asyncio.to_thread(interpreter.start)
    await interpreter.abort()
    assert sandbox.worker_timeouts == []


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


@pytest.mark.parametrize("abort", [False, True])
async def test_blocked_stdout_publisher_stops_with_cell(settings, tmp_path, abort):
    sandbox = LocalSandbox(tmp_path)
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


async def test_cell_timer_pauses_during_slow_host_rpc_and_times_out_pure_python(settings, tmp_path):
    sandbox = LocalSandbox(tmp_path)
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

    # Also verify a multi-step nested dspy.RLM tree whose total wall time exceeds the 1s parent
    # cell timeout completes cleanly while each child cell stays under 1s.
    root_lm = DummyLM(
        [
            {
                "plan": "Delegate to multi-step child",
                "code": (
                    "import dspy\n"
                    "child = dspy.RLM('task -> answer')(task='run two steps')\n"
                    "SUBMIT(child.answer, [])"
                ),
            }
        ]
    )
    sub_lm = DummyLM(
        [
            {"plan": "First half", "code": "import time\ntime.sleep(0.6)\nprint('step-1')"},
            {
                "plan": "Second half",
                "code": "import time\ntime.sleep(0.6)\nSUBMIT('nested-ok')",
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
    sandbox = LocalSandbox(tmp_path)
    factory = make_interpreter_factory(sandbox, settings, asyncio.get_running_loop())
    interpreter = factory()

    def hit_depth_limit() -> None:
        raise CodeExecutionError("Maximum nested RLM depth reached")

    def long_safe_error() -> None:
        raise CodeExecutionError("A" * 700)

    def leaky_failure() -> None:
        raise ValueError("secret_api_key=sk-live-99999")

    def unknown_tool_failure() -> None:
        raise CodeInterpreterError("Unknown tool 'secret_internal'")

    interpreter.tools["hit_depth_limit"] = hit_depth_limit
    interpreter.tools["long_safe_error"] = long_safe_error
    interpreter.tools["leaky_failure"] = leaky_failure
    interpreter.tools["unknown_tool_failure"] = unknown_tool_failure

    async def execute(code: str) -> str | FinalOutput:
        return await asyncio.to_thread(interpreter.execute, code)

    try:
        out = await execute(
            "msgs = []\n"
            "for fn in (hit_depth_limit, long_safe_error, leaky_failure, unknown_tool_failure):\n"
            "    try:\n"
            "        fn()\n"
            "    except RuntimeError as exc:\n"
            "        msgs.append(str(exc))\n"
            "import json\n"
            "print(json.dumps(msgs))"
        )
        assert isinstance(out, str)
        messages = json.loads(out)
        assert messages[0] == "Maximum nested RLM depth reached"
        assert messages[1] == "A" * 512
        assert messages[2] == "Host tool 'leaky_failure' failed (ValueError)"
        assert "sk-live-99999" not in messages[2]
        assert messages[3] == "Host tool 'unknown_tool_failure' failed (CodeInterpreterError)"
        assert "secret_internal" not in messages[3]
        assert await execute("print('worker-still-alive')") == "worker-still-alive\n"
    finally:
        await asyncio.to_thread(interpreter.shutdown)


async def test_dspy_predictors_work_in_every_cell(settings, tmp_path):
    """DSPy keeps the host functions of the cell that first imported it."""
    ask = "dspy.Predict('question -> answer')(question='Ready?').answer"
    result = await run_workspace_task(
        Workspace(
            settings,
            inputs=WorkspaceInputs(task="Ask twice", files_manifest=[], memories=[]),
            interpreter_factory=make_interpreter_factory(
                LocalSandbox(tmp_path), settings, asyncio.get_running_loop()
            ),
            run_id="predictors",
            emit=AsyncMock(),
            root_lm=DummyLM(
                [
                    {"plan": "Ask", "code": f"import dspy\nprint({ask})"},
                    {"plan": "Ask again", "code": f"SUBMIT({ask}, [])"},
                ]
            ),
            sub_lm=DummyLM([{"answer": "first"}, {"answer": "second"}]),
        )
    )
    assert result.answer == "second"


async def test_a_workspace_module_cannot_replace_fleets_own(tmp_path, monkeypatch, settings):
    """A json.py beside the user's files used to break every script and cell in the sandbox."""
    sandbox = LocalSandbox(tmp_path)
    monkeypatch.setattr("fleet_rlm.interpreter.WORKSPACE", str(tmp_path))
    monkeypatch.setattr("fleet_rlm.interpreter.ARTIFACTS", str(tmp_path / "artifacts"))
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


async def test_guest_worker_supports_forward_refs_and_prunes_removed_tools(settings, tmp_path):
    sandbox = LocalSandbox(tmp_path)
    interpreter = make_interpreter_factory(sandbox, settings, asyncio.get_running_loop())()
    interpreter.output_fields = [{"name": "answer"}]
    interpreter.tools["ephemeral"] = lambda: "present"

    async def execute(code: str) -> str | FinalOutput:
        return await asyncio.to_thread(interpreter.execute, code)

    try:
        out = await execute(
            "from __future__ import annotations\n"
            "import dataclasses, typing\n"
            "import pydantic\n"
            "@dataclasses.dataclass\n"
            "class Tree:\n"
            "    value: int\n"
            "    child: Tree | None = None\n"
            "class Item(pydantic.BaseModel):\n"
            "    name: str\n"
            "    nested: Item | None = None\n"
            "hints = typing.get_type_hints(Tree)\n"
            "item = Item(name='root', nested=Item(name='leaf'))\n"
            "assert __name__ == '__main__'\n"
            "if __name__ == '__main__':\n"
            "    print(ephemeral(), 'child' in hints, item.nested.name)\n"
        )
        assert out == "present True leaf\n"

        submitted = await execute("if __name__ == '__main__':\n    SUBMIT('done')\n")
        assert submitted == FinalOutput({"answer": "done"})

        del interpreter.tools["ephemeral"]
        pruned = await execute("print('ephemeral' in globals())")
        assert pruned == "False\n"

        interpreter.tools["ephemeral"] = lambda: "present"
        await execute("ephemeral = 42")
        del interpreter.tools["ephemeral"]
        assert await execute("print(ephemeral)") == "42\n"
    finally:
        await asyncio.to_thread(interpreter.shutdown)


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
    short_settings = settings.model_copy(update={"daytona_exec_timeout_seconds": 1})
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
            {"plan": "Trigger timeout reset", "code": "import time\ntime.sleep(3)"},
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


async def test_call_tool_masks_unexpected_errors_with_inner_name_and_forwards_tool_guidance(
    settings, tmp_path
):
    sandbox = LocalSandbox(tmp_path)
    factory = make_interpreter_factory(sandbox, settings, asyncio.get_running_loop())

    # 1. Unexpected ValueError through a dunder dispatch reports inner tool name, not the dunder.
    interpreter = factory()

    def serve_call_tool(*, tool: str, arguments: dict) -> None:
        raise ValueError(f"secret_key=sk-live-secret for {tool} {arguments}")

    dispatcher_name = "__dspy_tool_call__"
    interpreter.tools[dispatcher_name] = serve_call_tool
    try:
        out = await asyncio.to_thread(
            interpreter.execute,
            "try:\n"
            f"    {dispatcher_name}(tool='leaky_inner', arguments={{}})\n"
            "except RuntimeError as exc:\n"
            "    print(str(exc))",
        )
        assert out == "Host tool 'leaky_inner' failed (ValueError)\n"
        assert "sk-live-secret" not in out
        assert dispatcher_name not in out
    finally:
        await asyncio.to_thread(interpreter.shutdown)

    # 2. Safe guidance errors from project_files, session_tools, and skill_read_tools reach the
    #    REPL verbatim while still satisfying ValueError for direct callers.
    write_skill(tmp_path, "allowed-skill")
    registry = SkillRegistry.load(tmp_path)
    read_tools = skill_read_tools(registry, settings, RunActivity())
    run_uid = str(uuid4())
    async with AsyncExitStack() as stack:
        sess_tools = session_tools(
            None,  # type: ignore[arg-type]
            UUID(run_uid),
            None,  # type: ignore[arg-type]
            [{"user_run_id": run_uid}],
            stack,
            5,
        )
        project_files = ProjectFiles(None, None, None, stack, 5)  # type: ignore[arg-type]
        proj_tools = project_files.tools()

        # Direct callers still observe ValueError (and CodeExecutionError).
        with pytest.raises(ValueError, match="Use a file_id from list_project_files") as proj_err:
            await next(t for t in proj_tools if t.name == "open_project_file").acall(
                file_id="not-a-uuid"
            )
        assert isinstance(proj_err.value, CodeExecutionError)

        with pytest.raises(ValueError, match="Use a user_run_id from prior_turns") as sess_err:
            await next(t for t in sess_tools if t.name == "open_prior_user_message").acall(
                run_id="wrong-id"
            )
        assert isinstance(sess_err.value, CodeExecutionError)

        with pytest.raises(ValueError, match="Invalid offset") as skill_err:
            await next(t for t in read_tools if t.name == "list_skills").acall(offset=-1)
        assert isinstance(skill_err.value, CodeExecutionError)
        # One class, so code that handles guidance handles it from every tool.
        assert type(skill_err.value) is type(sess_err.value) is type(proj_err.value)

        # Inside a workspace turn (through HostTool -> CALL_TOOL), guidance reaches the model.
        root_lm = DummyLM(
            [
                {
                    "plan": "Exercise safe tool guidance and an unexpected leaky tool",
                    "code": (
                        "import json\n"
                        "messages = {}\n"
                        "for label, fn in [\n"
                        "    ('project', lambda: open_project_file('not-a-uuid')),\n"
                        "    ('cursor', lambda: search_project_context('q', 'bad')),\n"
                        "    ('excerpt', lambda: open_project_excerpt('not-a-uuid')),\n"
                        "    ('prior', lambda: open_prior_user_message('wrong-id')),\n"
                        "    ('saved', lambda: open_saved_result('not-a-uuid')),\n"
                        "    ('skill', lambda: read_skill('missing-skill')),\n"
                        "    ('leaky', lambda: leaky_tool()),\n"
                        "]:\n"
                        "    try:\n"
                        "        fn()\n"
                        "    except RuntimeError as exc:\n"
                        "        messages[label] = str(exc)\n"
                        "SUBMIT(json.dumps(messages), [])"
                    ),
                }
            ]
        )

        def leaky_tool() -> str:
            """Raise an unexpected ValueError with a secret."""
            raise ValueError("secret=sk-live-do-not-expose")

        selection = select_skills(settings, registry, "Check tools", ["allowed-skill"])
        result = await run_workspace_task(
            Workspace(
                settings,
                inputs=WorkspaceInputs(task="Check tools", files_manifest=[], memories=[]),
                interpreter_factory=factory,
                run_id="tool-guidance",
                emit=AsyncMock(),
                selection=selection,
                host_tools={"leaky_tool": leaky_tool},
                session_tools=[*proj_tools, *sess_tools, *read_tools, dspy.Tool(leaky_tool)],
                root_lm=root_lm,
                sub_lm=DummyLM([]),
            )
        )
        messages = json.loads(result.answer)
        assert messages["project"] == "Use a file_id from list_project_files"
        assert "next_cursor" in messages["cursor"]
        assert messages["excerpt"] == "Use the id from an exchange search hit"
        assert messages["prior"] == "Use a user_run_id from prior_turns"
        assert messages["saved"] == "Use a run_id from list_saved_results"
        assert messages["skill"] == "Use a permitted skill name and valid offset"
        assert messages["leaky"] == "Host tool 'leaky_tool' failed (ValueError)"
        assert "sk-live-do-not-expose" not in messages["leaky"]


async def test_root_timeout_resets_root_and_propagates_nested_cleanup_failure(
    settings, tmp_path, monkeypatch
):
    sandbox = LocalSandbox(tmp_path)
    configured = settings.model_copy(update={"daytona_exec_timeout_seconds": 10})
    loop = asyncio.get_running_loop()
    factory = make_interpreter_factory(sandbox, configured, loop)
    child_entered = asyncio.Event()
    killed_tags: list[str] = []
    original_kill_all = sandbox.process.kill_all

    class _TriggerTimeoutOnceChildRuns(interpreter_code._Cell):
        async def watch(self, target: asyncio.Task, deadline: float):
            if len(sandbox.contexts) == 1 and "hold_child" in self.tools:
                await child_entered.wait()
                self.timed_out = True
                target.cancel()
                return
            await super().watch(target, deadline)

    async def hold_child() -> str:
        """Hold the nested worker open until root times out."""
        child_entered.set()
        await asyncio.Future()
        return "never"

    async def flaky_kill_all(*, tag: str, timeout: int = 10) -> None:
        killed_tags.append(tag)
        if len(sandbox.contexts) >= 2 and tag == sandbox.contexts[1].id:
            raise DaytonaError("child kill failed")
        await original_kill_all(tag=tag, timeout=timeout)

    monkeypatch.setattr(interpreter_code, "_Cell", _TriggerTimeoutOnceChildRuns)
    monkeypatch.setattr(sandbox.process, "kill_all", flaky_kill_all)

    root_lm = DummyLM(
        [
            {
                "plan": "Run blocking nested RLM until root times out",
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

    try:
        with pytest.raises(SandboxCleanupError, match="Nested worker cleanup failed") as exc_info:
            await run_workspace_task(
                Workspace(
                    configured,
                    inputs=WorkspaceInputs(
                        task="Timeout with stuck child", files_manifest=[], memories=[]
                    ),
                    interpreter_factory=factory,
                    run_id="root-timeout-cleanup",
                    emit=AsyncMock(),
                    root_lm=root_lm,
                    sub_lm=sub_lm,
                    selection=selection,
                    host_tools={"hold_child": hold_child},
                )
            )
    finally:
        for worker in sandbox.contexts:
            await original_kill_all(tag=worker.id, timeout=10)

    assert child_entered.is_set()
    assert sandbox_cleanup_failed(exc_info.value)
    assert len(sandbox.contexts) == 2
    root_ctx, child_ctx = sandbox.contexts
    assert child_ctx.id in killed_tags
    assert root_ctx.id in killed_tags
    assert root_ctx in sandbox.deleted


async def test_timeout_preserves_both_errors_when_callback_and_root_reset_fail(
    settings, tmp_path, monkeypatch
):
    sandbox = LocalSandbox(tmp_path)
    configured = settings.model_copy(update={"daytona_exec_timeout_seconds": 1})
    loop = asyncio.get_running_loop()
    original_kill_all = sandbox.process.kill_all

    async def fail_callback() -> None:
        raise SandboxCleanupError("nested cleanup failed")

    async def fail_root_kill(*, tag: str, timeout: int = 10) -> None:
        raise DaytonaError("root kill failed")

    monkeypatch.setattr(sandbox.process, "kill_all", fail_root_kill)
    interpreter = make_interpreter_factory(sandbox, configured, loop)(on_timeout=fail_callback)
    try:
        with pytest.raises(ExceptionGroup, match="Daytona timeout cleanup failed") as exc_info:
            await asyncio.to_thread(interpreter.execute, "import time; time.sleep(5)")
        assert sandbox_cleanup_failed(exc_info.value)
        assert len(exc_info.value.exceptions) == 2
        assert interpreter._closed is True
    finally:
        monkeypatch.setattr(sandbox.process, "kill_all", original_kill_all)
        await interpreter.abort()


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
        with pytest.raises(CodeExecutionError, match="transport limit.*reset"):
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
