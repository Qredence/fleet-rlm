"""Evaluate and optimize Fleet's programs: the worker, the process around it and its saved run."""

import asyncio
import concurrent.futures
import gc
import io
import json
import signal
import threading
import warnings
from contextlib import asynccontextmanager, suppress
from datetime import timedelta
from importlib.metadata import version
from threading import Thread
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import dspy
import pytest
from dspy.teleprompt.gepa import InstructionProposer
from dspy.utils.dummies import DummyLM
from pydantic import SecretStr
from sqlalchemy import delete, func, update
from sqlalchemy.exc import IntegrityError
from support.optimizer import FakeMemoryLM, FakeSkillLM
from support.sandbox import LocalSandbox

from fleet_rlm import datasets, interpreter, llm, optimize_runs, skills, workspace_files
from fleet_rlm import db as store
from fleet_rlm.memory import (
    MemoryCalibration,
    MemoryGate,
    memory_criteria_sha256,
    memory_gate,
)
from fleet_rlm.optimize import cases, programs, worker
from fleet_rlm.optimize_runs import Job, Request
from fleet_rlm.rlm import WorkspaceAdapter

EXACT_MODEL = "typesafe:jev-1.14.0"


def _job(settings, program, rows, *, kind="optimize", **extra) -> Job:
    return Job(
        program=program,
        kind=kind,
        rows=rows,
        settings=optimize_runs._worker_settings(settings, program),
        **extra,
    )


def _run(job: Job) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Run a job in this process. Returns the result and the progress it reported."""
    stream = io.StringIO()
    result = worker.run_job(job, worker.Reporter(stream))
    json.dumps(result)
    return result, [json.loads(line)["progress"] for line in stream.getvalue().splitlines()]


def _memory_rows() -> list[dict[str, Any]]:
    return [
        {
            "task": f"{'Remember' if save else 'Compute'} item {index}",
            "answer": "Done",
            "worth_saving": save,
            "action": "insert" if save else "skip",
            "scope": "global",
            "split": "train" if index < 6 else "holdout",
        }
        for index in range(9)
        for save in (True, False)
    ]


# The worker


class PolicyLM(DummyLM):
    """Submits the right answer once its instructions say how. Reflection writes that line."""

    LESSON = "Submit the word right."

    def __init__(self):
        super().__init__([], follow_examples=True)

    def _use_example(self, messages):
        rules = messages[0]["content"]
        if "new_instruction" in rules:
            return self._format_answer_fields({"new_instruction": self.LESSON})
        word = "right" if self.LESSON in rules else "wrong"
        return self._format_answer_fields({"plan": "Submit", "code": f"SUBMIT({word!r}, [])"})


@pytest.fixture
def local_sandbox(monkeypatch, tmp_path):
    """Agent cases run in a local process instead of Daytona."""

    @asynccontextmanager
    async def ephemeral(*_args):
        yield LocalSandbox(tmp_path)

    @asynccontextmanager
    async def client(*_args):
        yield None

    monkeypatch.setattr(interpreter, "make_daytona_client", client)
    monkeypatch.setattr(interpreter, "ephemeral_sandbox", ephemeral)
    monkeypatch.setattr(workspace_files, "stage_workspace_bytes", AsyncMock(return_value=[]))
    monkeypatch.setattr(workspace_files, "stage_bundled_skill_files", AsyncMock(return_value={}))
    monkeypatch.setattr(workspace_files, "collect_workspace_artifacts", AsyncMock(return_value={}))


def _agent_rows() -> list[dict[str, Any]]:
    return [
        {
            "id": f"case-{index}",
            "lineage": f"line-{index}",
            "split": ("train", "train", "train", "val", "holdout", "holdout")[index],
            "task": f"Answer question {index}",
            "answer": "right",
            "verifier": {"type": "exact", "expected": "right"},
        }
        for index in range(6)
    ]


def test_gepa_improves_the_agent_through_the_chat_code(settings, local_sandbox, monkeypatch):
    lm, gepa = PolicyLM(), dspy.GEPA
    monkeypatch.setattr(llm, "settings_lm", lambda *_: lm)
    monkeypatch.setattr(
        dspy, "GEPA", lambda **options: gepa(**options | {"auto": None, "max_metric_calls": 12})
    )
    result, progress = _run(_job(settings, "agent", _agent_rows()))

    assert result["scores"] == {"cases": 2, "before": 0.0, "after": 100.0}
    assert [case["id"] for case in result["cases"]] == ["case-4", "case-5"]
    assert {(case["before"], case["after"]) for case in result["cases"]} == {(0.0, 100.0)}
    assert [change["name"] for change in result["changes"]] == ["generate_action"]
    assert PolicyLM.LESSON in result["changes"][0]["after"]
    stages = list(dict.fromkeys(line["stage"] for line in progress))
    assert stages == ["Scoring the version in use", "Improving", "Scoring the new version"]
    assert progress[-1] == {"stage": stages[-1], "total": 2, "cases": 2}

    # The saved version stamps DSPy version, starts from its new score, and chat can load it.
    assert result["state"]["dspy_version"] == version("dspy")
    saved = json.loads(json.dumps(result["state"]))
    again, _ = _run(_job(settings, "agent", _agent_rows(), kind="evaluate", state=saved))
    assert again["scores"] == {"cases": 2, "before": 100.0} and again["state"] is None


def test_agent_gepa_uses_truncating_instruction_proposer(settings, monkeypatch):
    monkeypatch.setattr(llm, "settings_lm", lambda *_: PolicyLM())
    job = _job(settings, "agent", _agent_rows(), budget="quick")
    with programs.prepare(job, settings, lambda: None) as work:
        proposer = work.optimizer.custom_instruction_proposer
        assert isinstance(proposer, InstructionProposer)
        assert proposer.truncate_history_outputs is True
        assert proposer.max_chars is None


def test_counted_metric_inspects_pred_name_positionally_and_by_keyword():
    counted_calls = 0

    def metric(gold, pred, trace=None, pred_name=None, pred_trace=None):
        return (gold, pred, trace, pred_name, pred_trace)

    wrapped = programs._counted(metric, lambda: _increment())

    def _increment():
        nonlocal counted_calls
        counted_calls += 1

    wrapped("g", "p")
    wrapped("g", "p", "t")
    wrapped("g", "p", "t", None, "pt")
    wrapped("g", "p", "t", "rlm.generate_action", "pt")
    wrapped("g", "p", trace="t", pred_name="rlm.generate_action", pred_trace="pt")
    wrapped("g", "p", pred_name=None)
    assert counted_calls == 4


def test_worker_configures_memory_cache_workspace_adapter_and_straggler_guard(
    settings, local_sandbox, monkeypatch
):
    cache_calls: list[dict[str, Any]] = []
    real_configure_cache = dspy.configure_cache

    def record_cache(**kwargs):
        cache_calls.append(kwargs)
        return real_configure_cache(**kwargs)

    monkeypatch.setattr(dspy, "configure_cache", record_cache)

    # Agent optimize job: WorkspaceAdapter active, straggler retry disabled during compile only.
    lm = PolicyLM()
    monkeypatch.setattr(llm, "settings_lm", lambda *_: lm)
    observed: dict[str, Any] = {}

    class InspectingGEPA:
        def __init__(self, **_kwargs):
            pass

        def compile(self, program, *, trainset, valset=None):
            observed["agent_adapter"] = type(dspy.settings.adapter)
            observed["compile_timeout"] = dspy.Evaluate(devset=[], metric=lambda *_: 1.0).timeout
            return program

    monkeypatch.setattr(dspy, "GEPA", InspectingGEPA)
    _run(_job(settings, "agent", _agent_rows()))
    assert cache_calls[-1] == {"enable_disk_cache": False, "enable_memory_cache": True}
    assert observed == {"agent_adapter": WorkspaceAdapter, "compile_timeout": 0}
    assert dspy.Evaluate(devset=[], metric=lambda *_: 1.0).timeout != 0

    # Non-agent jobs do not install WorkspaceAdapter.
    monkeypatch.setattr(dspy, "LM", lambda _model: FakeMemoryLM().copy(model=EXACT_MODEL))
    memory_adapters: list[type[dspy.Adapter] | None] = []
    real_evaluate = worker._evaluate

    def capture_eval(work, program):
        memory_adapters.append(type(dspy.settings.adapter) if dspy.settings.adapter else None)
        return real_evaluate(work, program)

    monkeypatch.setattr(worker, "_evaluate", capture_eval)
    _run(_job(settings, "memory", _memory_rows(), kind="evaluate"))
    assert memory_adapters and memory_adapters[-1] is not WorkspaceAdapter


def test_case_loop_shares_one_daytona_client_and_closes_after_sandbox_cleanup(
    settings, monkeypatch
):
    events: list[str] = []
    client_token = object()

    @asynccontextmanager
    async def fake_client(_settings):
        events.append("client_enter")
        try:
            yield client_token
        finally:
            events.append("client_exit")

    monkeypatch.setattr(interpreter, "make_daytona_client", fake_client)

    with cases.case_loop(settings) as run:
        seen_clients = [
            run(_return_client),
            run(_return_client),
            run(_return_client),
        ]
    assert seen_clients == [client_token, client_token, client_token]
    assert events == ["client_enter", "client_exit"]

    # Cancelling while a case is mid-flight runs sandbox cleanup BEFORE closing the shared client.
    events.clear()
    started = asyncio.Event()

    async def slow_case(_client):
        started.set()
        try:
            await asyncio.sleep(60)
        finally:
            events.append("sandbox_cleanup")
        return dspy.Prediction(answer="never")

    async def wait_started(_client):
        await started.wait()
        return dspy.Prediction(answer="started")

    with cases.case_loop(settings) as run:
        worker_thread = Thread(target=lambda: _swallow(lambda: run(slow_case)))
        worker_thread.start()
        # Wait until the case has acquired the shared client and entered its try block.
        run(wait_started)
    worker_thread.join(timeout=5)
    assert events == ["client_enter", "sandbox_cleanup", "client_exit"]


def test_case_loop_rejects_post_shutdown_and_closing_runs_cleanly(settings, monkeypatch):
    client_enters = 0
    closing = threading.Event()
    allow_close = threading.Event()

    @asynccontextmanager
    async def fake_client(_settings):
        nonlocal client_enters
        client_enters += 1
        try:
            yield object()
        finally:
            closing.set()
            await asyncio.to_thread(allow_close.wait, 5)

    monkeypatch.setattr(interpreter, "make_daytona_client", fake_client)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", RuntimeWarning)
        with cases.case_loop(settings) as run:
            pass
        with pytest.raises(RuntimeError, match="The run is stopping"):
            run(_return_client)
        gc.collect()
    assert client_enters == 0
    assert not [w for w in caught if issubclass(w.category, RuntimeWarning)]

    # While shared_daytona.__aexit__ is still running on the loop, new calls fail cleanly without
    # re-entering make_daytona_client or emitting unawaited-coroutine warnings.
    run_ref: list[cases.Run] = []

    def leave_loop():
        with cases.case_loop(settings) as run:
            run_ref.append(run)
            run(_return_client)

    owner = Thread(target=leave_loop)
    owner.start()
    try:
        assert closing.wait(5)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", RuntimeWarning)
            with pytest.raises(RuntimeError, match="The run is stopping"):
                run_ref[0](_return_client)
            gc.collect()
        assert not [w for w in caught if issubclass(w.category, RuntimeWarning)]
    finally:
        allow_close.set()
        owner.join(timeout=5)
    assert client_enters == 1

    # _schedule_case closes the coroutine if run_coroutine_threadsafe fails on a closed loop.
    closed_loop = asyncio.new_event_loop()
    closed_loop.close()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", RuntimeWarning)
        with pytest.raises(RuntimeError):
            cases._schedule_case(closed_loop, _return_client(None))
        gc.collect()
    assert not [w for w in caught if issubclass(w.category, RuntimeWarning)]


def test_case_loop_prevents_toctou_deadlock_on_loop_close(settings, monkeypatch):
    orig_close = asyncio.BaseEventLoop.close
    orig_schedule = cases._schedule_case
    entered_close = threading.Event()
    worker_done = threading.Event()
    outcome: dict[str, Any] = {}

    def hooked_close(self):
        entered_close.set()
        worker_done.wait(timeout=2.0)
        return orig_close(self)

    # Ordering 1: worker calls run() while BaseEventLoop.close() is poised to close the loop.
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", RuntimeWarning)
        monkeypatch.setattr(asyncio.BaseEventLoop, "close", hooked_close)
        run_ref: list[cases.Run] = []

        def owner():
            with cases.case_loop(settings) as run:
                run_ref.append(run)

        owner_thread = Thread(target=owner)
        owner_thread.start()
        try:
            assert entered_close.wait(timeout=2.0)
            try:
                run_ref[0](_return_client)
            except (Exception, asyncio.CancelledError) as exc:
                outcome["err"] = exc
            finally:
                worker_done.set()
        finally:
            owner_thread.join(timeout=5.0)
        gc.collect()
    assert isinstance(outcome.get("err"), RuntimeError)
    assert str(outcome["err"]) == "The run is stopping"
    assert not [w for w in caught if issubclass(w.category, RuntimeWarning)]

    # Ordering 2: worker acquires submit_lock just before shutdown and schedules right as
    # case_loop's finally tries to stop; shutdown waits for submit_lock so loop.close() cannot
    # drop the queued callback or deadlock future.result().
    entered_schedule = threading.Event()
    allow_schedule = threading.Event()
    close_reached = threading.Event()
    race_outcome: dict[str, Any] = {}

    def delayed_schedule(loop, coro):
        entered_schedule.set()
        allow_schedule.wait(timeout=2.0)
        return orig_schedule(loop, coro)

    def tracking_close(self):
        close_reached.set()
        return orig_close(self)

    @asynccontextmanager
    async def noop_client(_settings):
        yield object()

    monkeypatch.setattr(interpreter, "make_daytona_client", noop_client)
    monkeypatch.setattr(asyncio.BaseEventLoop, "close", tracking_close)
    monkeypatch.setattr(cases, "_schedule_case", delayed_schedule)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", RuntimeWarning)
        with cases.case_loop(settings) as run:

            def worker():
                try:
                    race_outcome["val"] = run(_return_client)
                except (Exception, asyncio.CancelledError) as exc:
                    race_outcome["err"] = exc

            worker_thread = Thread(target=worker)
            worker_thread.start()
            assert entered_schedule.wait(timeout=2.0)

            def release_after_exit_starts():
                # Give the main thread a moment to block on submit_lock in case_loop's finally.
                threading.Event().wait(0.05)
                race_outcome["closed_early"] = close_reached.is_set()
                allow_schedule.set()

            releaser = Thread(target=release_after_exit_starts)
            releaser.start()
        releaser.join(timeout=5.0)
        assert race_outcome.get("closed_early") is False
        worker_thread.join(timeout=5.0)
        assert not worker_thread.is_alive()
        gc.collect()
    assert close_reached.is_set()
    assert "val" in race_outcome or isinstance(
        race_outcome.get("err"),
        (RuntimeError, concurrent.futures.CancelledError, asyncio.CancelledError),
    )
    assert not [w for w in caught if issubclass(w.category, RuntimeWarning)]


def test_case_loop_propagates_startup_error_and_joins_thread(settings, monkeypatch):
    spawned: list[Thread] = []
    real_thread = cases.Thread

    def track_thread(*args, **kwargs):
        thread = real_thread(*args, **kwargs)
        spawned.append(thread)
        return thread

    class FailingStack:
        async def __aenter__(self):
            raise RuntimeError("startup boom")

        async def __aexit__(self, *_exc):
            return False

    monkeypatch.setattr(cases, "Thread", track_thread)
    monkeypatch.setattr(cases, "AsyncExitStack", FailingStack)

    with pytest.raises(RuntimeError, match="startup boom"), cases.case_loop(settings):
        pass

    assert len(spawned) == 1
    assert not spawned[0].is_alive()


async def _return_client(client):
    return client


def _swallow(fn):
    with suppress(Exception):
        fn()


def test_case_loop_propagates_teardown_error_without_masking_body_error(settings, monkeypatch):
    @asynccontextmanager
    async def failing_close_client(_settings):
        yield object()
        raise RuntimeError("close boom")

    monkeypatch.setattr(interpreter, "make_daytona_client", failing_close_client)

    # Case 1: teardown error surfaces when the body completed normally.
    with pytest.raises(RuntimeError, match="close boom"), cases.case_loop(settings) as run:
        run(_return_client)

    # Case 2: teardown error never masks an exception raised by the body.
    def body_boom():
        with cases.case_loop(settings) as run:
            run(_return_client)
            raise ValueError("body boom")

    with pytest.raises(ValueError, match="body boom"):
        body_boom()


@pytest.mark.parametrize(
    ("budget", "auto", "answers"), [("quick", None, 105), ("light", "light", None)]
)
def test_a_quick_budget_replaces_the_one_dspy_picks(settings, monkeypatch, budget, auto, answers):
    monkeypatch.setattr(llm, "settings_lm", lambda *_: PolicyLM())
    job = _job(settings, "agent", _agent_rows(), budget=budget)
    with programs.prepare(job, settings, lambda: None) as work:
        assert (work.optimizer.auto, work.optimizer.max_metric_calls) == (auto, answers)


def test_a_case_that_stops_with_an_error_scores_zero(settings, local_sandbox, monkeypatch):
    lm = PolicyLM()
    monkeypatch.setattr(llm, "settings_lm", lambda *_: lm)
    solve = programs.AgentCases.forward

    def forward(self, task, case_id):
        if case_id == "case-4":
            raise RuntimeError("The sandbox is gone")
        return solve(self, task, case_id)

    monkeypatch.setattr(programs.AgentCases, "forward", forward)
    result, _ = _run(_job(settings, "agent", _agent_rows(), kind="evaluate"))
    assert result["cases"][0]["feedback"] == "The case stopped with an error."
    assert result["cases"][1]["feedback"] != result["cases"][0]["feedback"]


def test_the_report_names_a_check_that_an_upload_would_refuse(settings, local_sandbox, monkeypatch):
    monkeypatch.setattr(llm, "settings_lm", lambda *_: PolicyLM())
    rows = _agent_rows()
    rows[4]["verifier"]["typo"] = 1
    result, _ = _run(_job(settings, "agent", rows, kind="evaluate"))
    outdated, valid = (case["feedback"] for case in result["cases"])
    assert "Row:5: verifier.typo: Extra inputs are not permitted." in outdated
    assert outdated.endswith(f" {valid}")  # The verdict on the answer is the same.


def test_agent_rows_name_what_is_wrong(settings):
    registry = skills.SkillRegistry.load(settings.skills_dir)
    row = _agent_rows()[0]
    with pytest.raises(ValueError, match="Row:2: the ID 'case-0' is used twice"):
        programs.agent_cases([row, row], registry)
    with pytest.raises(ValueError, match="Row:1: unknown skill_names"):
        programs.agent_cases([row | {"skill_names": ["missing"]}], registry)
    with pytest.raises(ValueError, match="Row:1: unknown fixture_id 'missing'"):
        programs.agent_cases([row | {"fixture_id": "missing"}], registry)


def test_reanchor_tunes_the_memory_gate(settings, monkeypatch):
    # The gate is sure of 0.45, below its default threshold, for every turn worth saving.
    lm = FakeMemoryLM(remember=0.45).copy(model=EXACT_MODEL)
    monkeypatch.setattr(dspy, "LM", lambda _model: lm)
    result, _ = _run(_job(settings, "memory", _memory_rows()))

    assert result["scores"]["after"] > result["scores"]["before"]
    assert "worth_saving threshold" in [change["name"] for change in result["changes"]]
    calibration = MemoryCalibration.model_validate(result["state"])
    assert calibration.version == 2
    assert calibration.decision_model == EXACT_MODEL
    assert calibration.criteria_sha256 == memory_criteria_sha256()
    assert calibration.dspy_version == version("dspy")
    assert "gate" not in result["state"]
    restored = memory_gate(result["state"], EXACT_MODEL)
    assert restored.fields == calibration.fields
    assert restored.signature.instructions == MemoryGate.instructions
    assert result["cases"][0]["feedback"].startswith("Expected insert (global). Chose")

    rows, state = _memory_rows(), result["state"]
    kept, _ = _run(_job(settings, "memory", rows, kind="evaluate", state=state))
    assert kept["scores"]["before"] == result["scores"]["after"]
    # Another model, a stale criteria digest, or legacy v1 state falls back to defaults.
    for ignored_state in (
        state | {"decision_model": "typesafe:jev-1.13.0"},
        state | {"criteria_sha256": "0" * 64},
        {"decision_model": EXACT_MODEL, "gate": restored.dump_state()},
    ):
        default, _ = _run(_job(settings, "memory", rows, kind="evaluate", state=ignored_state))
        assert default["scores"]["before"] == result["scores"]["before"]


def test_reanchor_tunes_the_skill_selector(settings, monkeypatch):
    registry = skills.SkillRegistry.load(settings.skills_dir)

    def route(task, name):
        wanted = name == "charts" and "chart" in task["current_request"]
        return 0.45 if wanted else 0.05

    lm = FakeSkillLM(registry, route)
    monkeypatch.setattr(dspy, "LM", lambda _model: lm)
    rows = [
        {
            "task": f"{'Plot a chart' if wanted else 'Say hello'} {index}",
            "expected_skill": "charts" if wanted else None,
            "split": "train" if index < 6 else "holdout",
        }
        for index in range(9)
        for wanted in (True, False)
    ]
    result, _ = _run(_job(settings, "skills", rows))
    assert result["scores"]["after"] == 100.0 > result["scores"]["before"]
    assert [change["name"] for change in result["changes"]] == ["charts threshold"]
    assert result["cases"][0]["feedback"] == "Expected charts. Chose charts."
    skills.SkillCalibration.model_validate(result["state"])


def test_a_gate_is_tuned_only_for_an_exact_model(settings, monkeypatch):
    monkeypatch.setattr(dspy, "LM", lambda _model: FakeMemoryLM())
    with pytest.raises(ValueError, match="Choose an exact decision model"):
        _run(_job(settings, "memory", _memory_rows()))
    result, _ = _run(_job(settings, "memory", _memory_rows(), kind="evaluate"))
    assert "after" not in result["scores"]


def test_the_worker_stops_when_its_parent_is_gone():
    stream = SimpleNamespace(write=Mock(side_effect=BrokenPipeError))
    previous = signal.signal(signal.SIGTERM, worker._cancel)
    try:
        with pytest.raises(KeyboardInterrupt):
            worker.Reporter(stream).stage("Improving")
    finally:
        signal.signal(signal.SIGTERM, previous)


# What the worker receives


def test_the_worker_gets_no_storage_or_database_access(settings, monkeypatch):
    for name in ("FLEET_DATABASE_URL", "AWS_SECRET_ACCESS_KEY", "TYPESAFE_API_KEY"):
        monkeypatch.setenv(name, f"secret-{name}")
    settings = settings.model_copy(
        update={
            "database_url": "postgresql://fleet:db-secret@host/db",
            "llm_api_key": SecretStr("model-secret"),
            "daytona_api_key": SecretStr("sandbox-secret"),
            "tavily_api_key": SecretStr("search-secret"),
        }
    )
    agent, gate = (_job(settings, program, []) for program in ("agent", "memory"))
    assert "db-secret" not in agent.model_dump_json()
    assert "search-secret" not in agent.model_dump_json()
    assert "model-secret" in agent.model_dump_json()
    for key in ("model-secret", "sandbox-secret"):
        assert key not in gate.model_dump_json()
        assert key not in repr(agent)

    assert "TYPESAFE_API_KEY" not in optimize_runs._worker_env(agent)
    assert "TYPESAFE_API_KEY" in optimize_runs._worker_env(gate)
    for job in (agent, gate):
        assert not {"FLEET_DATABASE_URL", "AWS_SECRET_ACCESS_KEY"} & set(
            optimize_runs._worker_env(job)
        )
    gate.providers["decision_model"] = llm.RoleModelConfig(model="jev-1.14.0")
    assert "TYPESAFE_API_KEY" not in optimize_runs._worker_env(gate)


def test_datasets_are_checked_before_a_run_starts():
    counts = {name: len(optimize_runs.builtin_rows(name)) for name in ("agent", "skills", "memory")}
    assert counts == {"agent": 34, "skills": 191, "memory": 100}
    with pytest.raises(ValueError, match="worth_saving"):
        datasets.read_dataset(b'{"task": "No label"}\n', "memory")


# The process around it

_CONNECT = "import json, os, signal, sys, time; job = json.load(sys.stdin); "


@pytest.fixture
def script(monkeypatch):
    """Replace the worker's module with a few lines of Python."""
    spawn, workers = asyncio.create_subprocess_exec, []

    def use(code: str) -> list[asyncio.subprocess.Process]:
        async def fake(python, *_module, **options):
            workers.append(await spawn(python, "-c", _CONNECT + code, **options))
            return workers[-1]

        monkeypatch.setattr(asyncio, "create_subprocess_exec", fake)
        return workers

    return use


@pytest.fixture
def saved(monkeypatch):
    """Keep what a run saves in memory. `running` is what the table answers."""
    state = SimpleNamespace(running=True, progress=[], outcome=None)

    async def progress(_session, _run_id, value):
        state.progress.append(value)
        return state.running

    async def finish(_session, _run_id, status, **outcome):
        state.outcome = status, outcome

    monkeypatch.setattr(optimize_runs.store, "save_optimization_progress", progress)
    monkeypatch.setattr(optimize_runs.store, "finish_optimization", finish)
    monkeypatch.setattr(optimize_runs, "_HEARTBEAT_SECONDS", 0.05)

    @asynccontextmanager
    async def begin():
        yield None

    state.db = SimpleNamespace(begin=begin)
    return state


async def _supervise(settings, saved, seen=None):
    job = _job(settings, "memory", [{"task": "x"}])
    watch = seen.append if seen is not None else lambda _: None
    await optimize_runs.supervise(saved.db, settings, uuid4(), job, watch)


async def test_a_finished_worker_saves_its_result(settings, saved, script):
    script(
        "print(json.dumps({'progress': {'stage': 'Improving', 'cases': 1}}), flush=True); "
        "time.sleep(0.2); "
        "print(json.dumps({'result': {'scores': {'before': 1}, 'cases': job['rows'], "
        "'state': {'folder': os.listdir()}}}))"
    )
    seen = []
    await _supervise(settings, saved, seen)
    assert seen == [{"stage": "Improving", "cases": 1}] and seen[0] in saved.progress
    # The worker's folder is empty, so it cannot find a .env file.
    outcome = {"scores": {"before": 1}, "cases": [{"task": "x"}], "state": {"folder": []}}
    assert saved.outcome == ("completed", outcome)


@pytest.mark.parametrize(
    ("code", "error"),
    [
        ("print(json.dumps({'error': 'The key KEY is wrong'})); sys.exit(1)", "The key "),
        ("sys.exit(3)", "The optimizer stopped with code 3"),
        ("os.kill(os.getpid(), signal.SIGKILL)", "The optimizer stopped with code -9"),
        ("print('not json')", "Expecting value"),
    ],
)
async def test_a_failed_worker_says_why(settings, saved, script, code, error, caplog):
    settings = settings.model_copy(update={"llm_api_key": SecretStr("key-to-hide")})
    script(f"print('Traceback key-to-hide', file=sys.stderr); {code}".replace("KEY", "key-to-hide"))
    await _supervise(settings, saved)
    status, outcome = saved.outcome
    assert status == "failed" and outcome["error"].startswith(error)
    assert "key-to-hide" not in outcome["error"] + caplog.text


@pytest.mark.parametrize("how", ["run", "task"])
async def test_cancelling_stops_the_worker(settings, saved, script, how, tmp_path):
    left = tmp_path / "cleaned-up"
    workers = script(
        f"signal.signal(signal.SIGTERM, lambda *_: (open({str(left)!r}, 'w'), sys.exit(130))); "
        "print(json.dumps({'progress': {'stage': 'Improving'}}), flush=True); time.sleep(60)"
    )
    seen = []
    task = asyncio.create_task(_supervise(settings, saved, seen))
    async with asyncio.timeout(10):
        while not seen:
            await asyncio.sleep(0.01)
        if how == "run":
            saved.running = False
            await task
        else:
            task.cancel()
            await asyncio.wait([task])
    assert saved.outcome == ("cancelled", {})
    assert left.exists() and workers[0].returncode == 130


async def test_a_worker_that_ignores_the_request_is_killed(settings, saved, script, monkeypatch):
    monkeypatch.setattr(optimize_runs, "_STOP_SECONDS", 0.2)
    workers = script(
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "print(json.dumps({'progress': {'stage': 'Improving'}}), flush=True); time.sleep(60)"
    )
    seen = []
    task = asyncio.create_task(_supervise(settings, saved, seen))
    async with asyncio.timeout(10):
        # A signal that arrives before the worker ignores it would stop the worker.
        while not seen:
            await asyncio.sleep(0.01)
        saved.running = False
        await task
    assert workers[0].returncode == -9 and saved.outcome[0] != "completed"


async def test_the_real_worker_reports_a_bad_job(settings, saved):
    """Starts the module itself: imports, stdin, stdout and exit code."""
    async with asyncio.timeout(60):
        await _supervise(settings, saved)
    status, outcome = saved.outcome
    assert status == "failed" and "Row:1" in outcome["error"]


# The saved run


@pytest.fixture
async def runs(db):
    async def clear():
        async with db.begin() as session:
            await session.execute(delete(store.OptimizationRun))

    await clear()
    yield db
    await clear()


def _saved_run(**values) -> store.OptimizationRun:
    return store.OptimizationRun(
        **{"program": "memory", "kind": "optimize", "dataset": "d", "settings": {}} | values
    )


async def _start(db, **values):
    async with db.begin() as session:
        return await store.start_optimization(session, _saved_run(**values))


async def test_one_run_at_a_time(runs, isolated_settings):
    request = Request(program="memory", kind="evaluate", rows=[{"task": "x"}])
    started = await asyncio.gather(
        *(optimize_runs.start(runs, isolated_settings, request) for _ in range(3)),
        return_exceptions=True,
    )
    [(run_id, job)] = [item for item in started if isinstance(item, tuple)]
    assert sum(isinstance(item, store.OptimizationBusyError) for item in started) == 2
    assert job.rows == request.rows and job.state is None

    # A run that stopped answering gives up its place.
    async with runs.begin() as session:
        await session.execute(
            update(store.OptimizationRun).values(heartbeat_at=func.now() - timedelta(minutes=2))
        )
    second = await _start(runs, program="agent")
    async with runs() as session:
        silent = await session.get_one(store.OptimizationRun, run_id)
        assert silent.status == "failed" and silent.finished_at
        assert silent.settings == {"model": isolated_settings.decision_model, "version": None}
        assert (await session.get_one(store.OptimizationRun, second)).status == "running"


async def test_a_cancelled_run_keeps_its_status(runs):
    run_id = await _start(runs)
    async with runs.begin() as session:
        assert await store.save_optimization_progress(session, run_id, {"cases": 1})
        assert await store.finish_optimization(session, run_id, "cancelled")
    async with runs.begin() as session:
        assert not await store.save_optimization_progress(session, run_id, {"cases": 2})
        assert not await store.finish_optimization(session, run_id, "completed", state={})
    async with runs() as session:
        run = await session.get_one(store.OptimizationRun, run_id)
        assert (run.status, run.progress) == ("cancelled", {"cases": 1})


async def test_a_program_has_one_active_version(runs):
    versions = []
    for number in (1, 2):
        versions.append(await _start(runs))
        async with runs.begin() as session:
            outcome = {"cases": [{"task": "NUL \x00"}], "state": {"v": number}}
            await store.finish_optimization(session, versions[-1], "completed", **outcome)
    first, second = versions

    async def use(run_id):
        async with runs.begin() as session:
            return await store.use_version(session, "memory", run_id)

    async def active():
        async with runs() as session:
            return await store.active_versions(session, "memory", "agent")

    assert await active() == {}
    assert await use(first) and await active() == {"memory": {"v": 1}}
    assert await use(second) and await active() == {"memory": {"v": 2}}
    # The table itself allows one version per program, and only from a finished run.
    row = update(store.OptimizationRun).values(active=True)
    for run_id, rule in (
        (first, "optimization_runs_one_active"),
        (await _start(runs), "optimization_runs_check"),
    ):
        with pytest.raises(IntegrityError, match=rule):
            async with runs.begin() as session:
                await session.execute(row.where(store.OptimizationRun.id == run_id))
    assert await use(None) and await active() == {}
