"""Python cells in a worker process: output, host tools, deadlines and failures."""

import asyncio
import hashlib
import json
import os
from contextlib import aclosing
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import mlflow
import pytest
from dspy.primitives.code_interpreter import CodeExecutionError, CodeInterpreterError, FinalOutput
from dspy.utils.dummies import DummyLM
from mlflow.entities import SpanStatusCode
from support.sandbox import LocalSandbox
from support.skills import write_skill

from fleet_rlm.agent import Workspace, WorkspaceInputs, run_workspace_task
from fleet_rlm.config import Settings
from fleet_rlm.interpreter import (
    ClientTimeoutError,
    DaytonaConnectionError,
    DaytonaError,
    SandboxCleanupError,
    ephemeral_sandbox,
    make_daytona_client,
    make_interpreter_factory,
)
from fleet_rlm.skills import (
    SkillRegistry,
    select_skills,
)
from fleet_rlm.tools import (
    ChildCallbacks,
    PythonExecCompletedEvent,
    PythonExecProgressEvent,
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
    sandbox = LocalSandbox(tmp_path)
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
