"""Offline rollouts of the workspace program in local and Daytona sandboxes."""

import asyncio
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace

import dspy
import pytest
from support.optimizer import (
    BRANCH_URL,
    holdout_at_score,
    revised_candidate,
    run_optimizer,
    write_jsonl,
)

from fleet_rlm import (
    interpreter,
    llm,
    optimize,
    workspace_files,
)
from fleet_rlm.config import Settings


def test_optimize_rlm_ephemeral_daytona_sandbox_and_cleanup_on_errors(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    dataset = write_jsonl(
        tmp_path / "rlm.jsonl",
        [{"task": f"Task {index}", "answer": f"Ans {index}"} for index in range(6)],
    )

    events: list[dict] = []

    def make_fake_daytona(_settings: Settings):
        state: dict = {
            "client_entered": False,
            "client_exited": False,
            "sandboxes_created": 0,
            "sandboxes_deleted": 0,
            "loop": None,
            "factories": [],
        }
        events.append(state)

        class FakeDaytonaClient:
            async def __aenter__(self):
                state["client_entered"] = True
                return self

            async def __aexit__(self, _exc_type, _exc, _tb):
                state["client_exited"] = True

        return FakeDaytonaClient()

    @asynccontextmanager
    async def fake_ephemeral_sandbox(_daytona, _settings: Settings):
        state = events[-1]
        state["loop"] = asyncio.get_running_loop()
        state["sandboxes_created"] += 1
        sandbox_id = f"sb-ephemeral-{state['sandboxes_created']}"
        try:
            yield SimpleNamespace(id=sandbox_id)
        finally:
            state["sandboxes_deleted"] += 1

    def fake_make_interpreter_factory(
        sandbox, _settings: Settings, loop: asyncio.AbstractEventLoop
    ):
        state = events[-1]
        assert sandbox.id.startswith("sb-ephemeral-")
        assert loop is state["loop"]

        class FakeFactory:
            execution_instructions = interpreter.DaytonaCodeInterpreter.execution_instructions

            def __call__(self, **_kwargs):
                return SimpleNamespace(sandbox=sandbox, loop=loop, shutdown=lambda: None)

        factory = FakeFactory()
        state["factories"].append(factory)
        return factory

    observed_factories: list[object] = []
    observed_instructions: list[str] = []
    fail_mode: dict[str, str | None] = {"where": None}

    async def ping_loop() -> str:
        return "pong"

    class FakeEvaluate:
        def __init__(self, *, devset, **_kwargs):
            self.devset = devset
            self.calls = 0

        def __call__(self, program):
            self.calls += 1
            state = events[-1]
            observed_factories.append(dspy.settings.interpreter_factory)
            assert dspy.settings.interpreter_factory is not None
            assert (
                getattr(dspy.settings.interpreter_factory, "execution_instructions", None)
                == interpreter.DaytonaCodeInterpreter.execution_instructions
            )
            assert state["sandboxes_created"] >= 1
            assert state["sandboxes_deleted"] == 0
            assert (
                asyncio.run_coroutine_threadsafe(ping_loop(), state["loop"]).result(timeout=5)
                == "pong"
            )
            observed_instructions.append(program.generate_action.signature.instructions)
            if fail_mode["where"] == "evaluate":
                raise RuntimeError("evaluate exploded")
            return holdout_at_score(self.devset, 40.0 if self.calls == 1 else 80.0)

    class FakeGEPA:
        def __init__(self, **_kwargs):
            pass

        def compile(self, student, *, trainset, valset):
            state = events[-1]
            observed_factories.append(dspy.settings.interpreter_factory)
            assert dspy.settings.interpreter_factory is not None
            assert state["sandboxes_created"] >= 1
            assert state["sandboxes_deleted"] == 0
            if fail_mode["where"] == "compile":
                raise RuntimeError("compile exploded")
            return revised_candidate(student, "Optimized for Daytona.")

    monkeypatch.setattr(dspy, "GEPA", FakeGEPA)
    monkeypatch.setattr(dspy, "Evaluate", FakeEvaluate)
    monkeypatch.setattr(llm, "settings_lm", lambda _s, name: dspy.LM(name, api_key="offline"))
    monkeypatch.setattr(interpreter, "make_daytona_client", make_fake_daytona)
    monkeypatch.setattr(interpreter, "ephemeral_sandbox", fake_ephemeral_sandbox)
    monkeypatch.setattr(interpreter, "make_interpreter_factory", fake_make_interpreter_factory)

    # 1. Success path: default pool creates 2 sandboxes, binds factory, and tears all down
    output_path = tmp_path / "ephemeral_ok.json"
    result = run_optimizer("rlm", settings, dataset=dataset, output=output_path, holdout_repeats=1)
    assert result.saved is True
    assert len(observed_factories) == 3
    assert any(
        interpreter.DaytonaCodeInterpreter.execution_instructions in instr
        for instr in observed_instructions
    )
    assert events[0]["client_entered"] is True
    assert events[0]["client_exited"] is True
    assert events[0]["sandboxes_created"] == 2
    assert events[0]["sandboxes_deleted"] == 2
    assert events[0]["loop"].is_closed() is True
    assert dspy.settings.interpreter_factory is None

    for index, stage in enumerate(("evaluate", "compile"), start=1):
        fail_mode["where"] = stage
        with pytest.raises(RuntimeError, match=f"{stage} exploded"):
            run_optimizer(
                "rlm",
                settings,
                dataset=dataset,
                output=tmp_path / f"ephemeral_{stage}_fail.json",
                holdout_repeats=1,
            )
        event = events[index]
        assert event["client_entered"] and event["client_exited"]
        assert event["sandboxes_created"] == event["sandboxes_deleted"] == 2
        assert event["loop"].is_closed()
        assert dspy.settings.interpreter_factory is None

    # 4. The CLI uses the ephemeral Daytona pool
    fail_mode["where"] = None
    cli_output = tmp_path / "ephemeral_cli.json"
    exit_code = optimize.cli.main(
        [
            "--target",
            "rlm",
            "--database-url",
            BRANCH_URL,
            "--dataset",
            str(dataset),
            "--output",
            str(cli_output),
            "--num-threads",
            "1",
            "--holdout-repeats",
            "1",
        ],
        settings=settings,
    )
    assert exit_code == 0
    assert cli_output.is_file()
    assert events[3]["sandboxes_created"] == 1
    assert events[3]["sandboxes_deleted"] == 1
    assert observed_factories[-1] is events[3]["factories"][0]
    assert events[3]["client_exited"] is True
    assert events[3]["loop"].is_closed() is True
    assert "[rlm] train=4 val=1 holdout=1" in capsys.readouterr().out


def test_offline_web_research_and_workspace_program_contextvar_isolation(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dspy.primitives.code_interpreter import CodeExecutionError
    from dspy.primitives.repl_types import REPL_ENTRY_KEY, REPLEntry

    # 1. Deterministic _OfflineWebResearch contract matches host_tools.py
    tel = optimize.offline._RolloutTelemetry()
    web = optimize.offline._OfflineWebResearch(
        {
            "limit": 3,
            "searches": {
                "georgia": [
                    {
                        "title": "Official Tally",
                        "url": "https://results.example.gov/ga",
                        "snippet": "Certified tally.",
                    }
                ],
                "*": [
                    {
                        "title": "Fallback",
                        "url": "https://fallback.example.com",
                        "snippet": "Fallback snippet.",
                    }
                ],
            },
            "pages": {
                "https://results.example.gov/ga": {
                    "markdown": "Georgia winner: Candidate A.",
                    "truncated": False,
                },
                "https://broken.example.com/404": {"error": "HTTP 404 from origin."},
            },
        },
        tel,
    )
    assert web.web_search("   ")["error_code"] == "invalid_input"
    assert web.web_open("http://127.0.0.1/secret")["error_code"] == "invalid_input"
    assert web.web_open("http://svc.internal/doc")["error_code"] == "invalid_input"

    s1 = web.web_search("Georgia results")
    assert s1["results"][0]["url"] == "https://results.example.gov/ga"
    assert s1["budget"] == {"used": 1, "limit": 3, "requested": True}

    p1 = web.web_open("https://results.example.gov/ga")
    assert "Candidate A" in p1["markdown"]
    assert tel.repeated_web_opens == 0

    p2 = web.web_open("https://results.example.gov/ga")
    assert "Candidate A" in p2["markdown"]
    assert tel.repeated_web_opens == 1

    exhausted = web.web_search("another query")
    assert exhausted["error_code"] == "allowance_exhausted"
    assert tel.web_exhausted is True

    url = "https://docs.example.org/long"
    telemetry = optimize.offline._RolloutTelemetry()
    replay = optimize.offline._OfflineWebResearch(
        {"limit": 1, "pages": {url: {"markdown": "Excerpt", "truncated": True}}}, telemetry
    )
    assert replay.web_open(url)["budget"]["requested"]
    assert replay.web_open(url)["reused"]
    assert replay.web_open(url)["error_code"] == "repeat_open_suppressed"
    assert telemetry.web_calls == 1 and telemetry.repeated_web_opens == 0
    assert not telemetry.web_exhausted

    # 2. load_rlm_dataset with fixtures.py, skill_names, and signature invariance
    (tmp_path / "fixtures.py").write_text(
        """
def get_case_fixtures(fixture_id: str):
    if fixture_id == "web-case":
        return {
            "files": {"notes.txt": b"alpha=1\\n"},
            "web": {
                "limit": 8,
                "searches": {
                    "*": [
                        {
                            "title": "Doc",
                            "url": "https://docs.example.org/p",
                            "snippet": "Fact 99",
                        }
                    ]
                },
                "pages": {
                    "https://docs.example.org/p": {
                        "markdown": "Primary fact: 99",
                        "truncated": False,
                    }
                },
            },
        }
    return {"files": {"plain.csv": b"x\\n1\\n"}, "web": None}
""",
        encoding="utf-8",
    )
    dataset = write_jsonl(
        tmp_path / "rlm_full.jsonl",
        [
            {
                "id": "case-web",
                "lineage": "lin-web",
                "split": "train",
                "task": "Read the workspace file",
                "answer": "99",
                "skill_names": ["data-analysis"],
                "fixture_id": "web-case",
                "enable_web_tools": True,
                "enable_spawn_agent": True,
                "verifier": {"type": "exact", "expected": "99"},
            },
            {
                "id": "case-plain",
                "lineage": "lin-plain",
                "split": "val",
                "task": "Read the workspace file",
                "skill_names": ["data-analysis"],
                "answer": "1",
                "fixture_id": "plain-case",
                "enable_web_tools": False,
                "enable_spawn_agent": False,
                "verifier": {"type": "exact", "expected": "1"},
            },
        ],
    )
    loaded = optimize.datasets.load_rlm_dataset(dataset, settings=settings)
    assert "## data-analysis" in loaded[0].active_skills
    assert loaded[0].enable_web_tools is True
    assert loaded[1].enable_web_tools is False
    assert loaded[1].enable_spawn_agent is False

    staged_files = []

    async def stage_files(_sandbox, files, *, timeout):
        staged_files.append(files)
        return []

    async def collect_artifacts(_sandbox, _paths, *, settings):
        assert settings.artifact_scan_max_entries == 123
        return {}

    slot = SimpleNamespace(sandbox=object(), factory=lambda **_kwargs: None)
    pool = SimpleNamespace(checkout=lambda: nullcontext(slot), run_coro=asyncio.run)
    monkeypatch.setattr(workspace_files, "stage_workspace_bytes", stage_files)
    monkeypatch.setattr(workspace_files, "collect_workspace_artifacts", collect_artifacts)

    by_id, any_web = optimize.rlm_cases.build_case_specs(loaded)
    assert any_web is True

    sub_lm = dspy.LM("openai/gpt-4o-mini", api_key="offline")
    program = optimize.offline.OfflineWorkspaceProgram(
        settings.model_copy(update={"artifact_scan_max_entries": 123}),
        sub_lm=sub_lm,
        pool=pool,
        include_web_tools=any_web,
        case_specs=by_id,
    )
    disabled = optimize.offline.OfflineWorkspaceProgram(
        settings, sub_lm=sub_lm, case_specs={"case-plain": by_id["case-plain"]}
    )
    assert "spawn_agent" not in disabled.rlm.tools
    assert "spawn_agent" in program.rlm.tools
    # deepcopy succeeds cleanly without lock/thread errors
    copied = program.deepcopy()
    assert copied.rlm is not program.rlm
    assert [name for name, _ in program.named_predictors()] == [
        "rlm.generate_action",
        "rlm.extract",
    ]

    action = program.rlm.generate_action
    action.signature = action.signature.append_instructions("Check row counts before submitting.")
    sig_before = action.signature
    observed_tools = []

    def fake_rlm_call(**kwargs):
        current = optimize.offline._ROLLOUT_STATE.get().rlm
        exposed = current.tools
        observed_tools.append(set(exposed))
        assert current.generate_action is action
        assert current.extract is program.rlm.extract
        signature = current._action_signature_for_current_factory(
            kwargs["interpreter_factory"], "Case runtime guidance"
        )
        assert "Check row counts before submitting." in signature.instructions
        assert "Case runtime guidance" in signature.instructions
        for name in program.rlm.tools:
            assert signature.instructions.count(f"- `{name}(") == int(name in exposed)
        search_res = optimize.offline._offline_web_search("fact")
        if "results" in search_res:
            open_res = optimize.offline._offline_web_open(search_res["results"][0]["url"])
            assert "Primary fact: 99" in open_res["markdown"]
            answer = "99"
        else:
            assert search_res["error_code"] == "tool_unavailable"
            if not exposed:
                with pytest.raises(CodeExecutionError, match="disabled"):
                    optimize.offline._offline_spawn_agent("disallowed child")
            answer = "1"
        return dspy.Prediction(
            answer=answer,
            artifact_paths=[],
            history=dspy.History(
                messages=[
                    {
                        REPL_ENTRY_KEY: REPLEntry(reasoning="done", code="SUBMIT()", output="ok"),
                        "answer": answer,
                        "artifact_paths": [],
                    }
                ]
            ),
            trajectory=[{"code": "SUBMIT()", "output": "ok"}],
        )

    monkeypatch.setattr(program.rlm, "forward", fake_rlm_call)

    pred_web = program(**loaded[0].inputs(), case_id=loaded[0].case_id)
    pred_plain = program(**loaded[1].inputs(), case_id=loaded[1].case_id)

    assert staged_files == [{"notes.txt": b"alpha=1\n"}, {"plain.csv": b"x\n1\n"}]
    assert pred_web.answer == "99"
    assert pred_web.telemetry.completion == "submit"
    assert pred_web.telemetry.web_calls == 2
    assert pred_plain.answer == "1"
    assert pred_plain.telemetry.completion == "submit"
    program(task="Spawn only", case_id=loaded[1].case_id, enable_spawn_agent=True)
    program(**loaded[0].inputs(), case_id=loaded[0].case_id)
    all_tools = {"web_search", "web_open", "spawn_agent"}
    assert observed_tools == [all_tools, set(), {"spawn_agent"}, all_tools]
    # GEPA DspyAdapter signature.equals invariant must hold across heterogeneous examples.
    assert program.rlm.generate_action.signature.equals(sig_before)


def test_daytona_sandbox_pool_concurrency_staging_and_partial_startup_cleanup(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    from concurrent.futures import ThreadPoolExecutor

    created_ids: list[str] = []
    deleted_ids: list[str] = []
    fail_on_second = {"enabled": False}

    class FakeDaytonaClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    @asynccontextmanager
    async def fake_ephemeral_sandbox(_daytona, _settings: Settings):
        idx = len(created_ids) + 1
        if fail_on_second["enabled"] and idx == 2:
            raise RuntimeError("sandbox 2 failed to start")
        sb_id = f"sb-pool-{idx}"
        created_ids.append(sb_id)
        try:
            yield SimpleNamespace(id=sb_id)
        finally:
            deleted_ids.append(sb_id)

    def fake_factory(sandbox, _settings, loop):
        class _Factory:
            execution_instructions = interpreter.DaytonaCodeInterpreter.execution_instructions

            def __call__(self, **_kwargs):
                return SimpleNamespace(sandbox=sandbox, loop=loop, shutdown=lambda: None)

        return _Factory()

    monkeypatch.setattr(interpreter, "make_daytona_client", lambda _s: FakeDaytonaClient())
    monkeypatch.setattr(interpreter, "ephemeral_sandbox", fake_ephemeral_sandbox)
    monkeypatch.setattr(interpreter, "make_interpreter_factory", fake_factory)

    # 1. Concurrent checkout across 2 slots uses both sandboxes simultaneously and deletes all.
    barrier = threading.Barrier(2, timeout=5)
    seen_slots: list[str] = []

    with optimize.offline.ephemeral_daytona_pool(settings, pool_size=2) as pool:
        assert pool.pool_size == 2

        def worker():
            with pool.checkout() as slot:
                seen_slots.append(slot.sandbox.id)
                barrier.wait()

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(worker) for _ in range(2)]
            for future in futures:
                future.result()

    assert set(seen_slots) == {"sb-pool-1", "sb-pool-2"}
    assert set(created_ids) == {"sb-pool-1", "sb-pool-2"}
    assert set(deleted_ids) == {"sb-pool-1", "sb-pool-2"}

    # 2. Partial startup failure still deletes sandbox #1 (zero leaked sandboxes).
    created_ids.clear()
    deleted_ids.clear()
    fail_on_second["enabled"] = True
    with (
        pytest.raises(RuntimeError, match="sandbox 2 failed"),
        optimize.offline.ephemeral_daytona_pool(settings, pool_size=2),
    ):
        pass
    assert created_ids == ["sb-pool-1"]
    assert deleted_ids == ["sb-pool-1"]


@pytest.mark.parametrize("body_fails", [False, True])
def test_daytona_pool_cleanup_failure_never_hides_the_body_error(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, caplog, body_fails: bool
) -> None:
    @asynccontextmanager
    async def broken_cleanup(_daytona, _settings):
        yield SimpleNamespace(id="sb")
        raise RuntimeError("cleanup failed")

    monkeypatch.setattr(interpreter, "make_daytona_client", lambda _s: nullcontext())
    monkeypatch.setattr(interpreter, "ephemeral_sandbox", broken_cleanup)
    monkeypatch.setattr(interpreter, "make_interpreter_factory", lambda *_args: None)

    def use_pool():
        with optimize.offline.ephemeral_daytona_pool(settings):
            if body_fails:
                raise RuntimeError("body failed")

    with pytest.raises(RuntimeError, match="body failed" if body_fails else "cleanup failed"):
        use_pool()
    assert ("Daytona cleanup failed" in caplog.text) is body_fails
