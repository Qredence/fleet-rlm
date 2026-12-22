"""An RLM search, its holdout comparison and the gate that saves a candidate."""

import asyncio
import itertools
import json
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import dspy
import mlflow
import pytest
from dspy.evaluate.evaluate import EvaluationResult
from pydantic import ValidationError
from support.optimizer import (
    BRANCH_URL,
    exact_holdout,
    holdout_at_score,
    revised_candidate,
    run_optimizer,
    tuned,
    write_jsonl,
)

from fleet_rlm import (
    datasets,
    evals,
    interpreter,
    llm,
    optimize,
)
from fleet_rlm import rlm as workspace_rlm
from fleet_rlm.config import Settings
from fleet_rlm.opt_spec import RlmIncumbent, snapshot


def test_direct_evaluation_runs_each_repeat_once_per_arm(settings, monkeypatch):
    timeouts: list[float] = []
    real_evaluate = dspy.Evaluate

    class RecordingEvaluate(real_evaluate):
        def __init__(self, **kwargs):
            timeouts.append(kwargs.get("timeout"))
            super().__init__(**kwargs)

    monkeypatch.setattr(dspy, "Evaluate", RecordingEvaluate)
    program = optimize.offline.OfflineWorkspaceProgram(settings, sub_lm=MagicMock())
    forward = MagicMock(return_value=dspy.Prediction(answer="ok"))
    monkeypatch.setattr(program, "forward", forward)
    examples = optimize.rlm_cases.repeat_holdout_examples(
        [
            dspy.Example(task=task, case_id=case, answer="ok", verifier={"type": "exact"})
            for case, task in (("first", "Say ok"), ("second", "Reply ok"))
        ],
        repeats=2,
    )
    metric = MagicMock(wraps=evals.rlm_metric)
    evaluate = optimize.rlm_search._arm_evaluator(
        examples, metric, MagicMock(), "holdout", 2, "qualify"
    )
    assert timeouts == [0]
    for count, arm in enumerate(("baseline", "candidate"), 1):
        evidence = evaluate(program, arm)
        assert evidence.complete
        assert forward.call_count == metric.call_count == 4 * count
        assert sorted(call.kwargs["case_id"] for call in forward.call_args_list[-4:]) == [
            "first",
            "first",
            "second",
            "second",
        ]
        assert "eval_repeat" not in forward.call_args.kwargs


def test_frozen_search_binds_the_fixtures_that_the_run_uses(settings, tmp_path, monkeypatch):
    splits = ("train", "val", "holdout")
    for split in splits:
        (tmp_path / "fixtures" / split).mkdir(parents=True)
        (tmp_path / "fixtures" / split / "data.txt").write_text(split)
    dataset = write_jsonl(
        tmp_path / "cases.jsonl",
        [
            {
                "id": split,
                "lineage": split,
                "split": split,
                "fixture_id": split,
                "task": f"Return {split}",
                "answer": split,
                "verifier": {"type": "exact"},
                # A Skill that only the holdout uses is no part of the search.
                "skill_names": ["data-analysis"] if split == "holdout" else [],
            }
            for split in splits
        ],
    )
    read = []
    resolve = datasets.resolve_case_fixtures

    def recorded(spec):
        read.append(spec.case_id)
        return resolve(spec)

    scores = itertools.cycle((50.0, 60.0))
    monkeypatch.setattr(datasets, "resolve_case_fixtures", recorded)
    monkeypatch.setattr(
        dspy,
        "Evaluate",
        lambda *, devset, **_: lambda _program: holdout_at_score(devset, next(scores)),
    )
    monkeypatch.setattr(
        optimize.rlm_search, "compile_rlm_candidate", lambda student, _spec, **_: tuned(student)
    )
    candidate, logs = tmp_path / "search.json", tmp_path / "logs"
    frozen = {"candidate": candidate, "search_report": logs / "report.json"}
    for options in (
        {"rlm_experiment": "search", "max_metric_calls": 5, "log_dir": logs, "output": candidate},
        {"rlm_experiment": "compare", **frozen},
        {"output": tmp_path / "qualified.json", **frozen},
    ):
        read.clear()
        run_optimizer(
            "rlm", settings, dataset=dataset, local_interpreter=True, holdout_repeats=1, **options
        )
        opened = splits[:2] if options.get("rlm_experiment") == "search" else splits
        assert sorted(read) == sorted(opened)


def test_optimize_rlm_holdout_gate_force_and_mlflow(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dataset = write_jsonl(
        tmp_path / "rlm.jsonl",
        [{"task": f"Task {index}", "answer": f"Ans {index}"} for index in range(10)],
    )

    class FakeGEPA:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.compile_calls: list[dict] = []
            instances.append(self)

        def compile(self, student, *, trainset, valset):
            self.compile_calls.append({"student": student, "trainset": trainset, "valset": valset})
            compiled = student.deepcopy()
            for predictor in compiled.predictors():
                predictor.lm = dspy.LM("openai/gpt-4o-mini", api_key="secret")
                sig = getattr(predictor, "signature", None)
                if sig is not None:
                    predictor.signature = sig.with_instructions(
                        f"{sig.instructions or ''}\nOptimized instruction variant."
                    )
            return compiled

    scores = iter([60.0, 55.0, 60.0, 80.0, 60.0, 50.0, 50.0, 100.0])
    instances: list[FakeGEPA] = []
    eval_devsets: list[list[dspy.Example]] = []

    class FakeEvaluate:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            eval_devsets.append(list(kwargs["devset"]))

        def __call__(self, program):
            score = next(scores)
            if score == 100.0:
                return EvaluationResult(score, [])
            return holdout_at_score(self.kwargs["devset"], score)

    def forbid_daytona(*_args, **_kwargs):
        raise AssertionError("Daytona must not be initialized for local_interpreter runs")

    autolog_calls: list[dict] = []
    logged_params: list[dict] = []
    logged_artifacts: list[str] = []
    logged_texts: dict[str, str] = {}
    monkeypatch.setattr(dspy, "GEPA", FakeGEPA)
    monkeypatch.setattr(dspy, "Evaluate", FakeEvaluate)
    monkeypatch.setattr(llm, "settings_lm", lambda _s, name: dspy.LM(name, api_key="offline"))
    monkeypatch.setattr(interpreter, "make_daytona_client", forbid_daytona)
    monkeypatch.setattr(interpreter, "ephemeral_sandbox", forbid_daytona)
    monkeypatch.setattr(mlflow, "set_tracking_uri", lambda _uri: None)
    monkeypatch.setattr(mlflow, "set_experiment", lambda _exp: None)
    monkeypatch.setattr(
        mlflow,
        "start_run",
        lambda **_kwargs: nullcontext(SimpleNamespace(info=SimpleNamespace(run_id="run-1"))),
    )
    monkeypatch.setattr(
        mlflow.dspy,
        "autolog",
        lambda **kwargs: autolog_calls.append(kwargs),
    )
    monkeypatch.setattr(
        mlflow,
        "log_params",
        lambda params: logged_params.append(dict(params)),
    )
    monkeypatch.setattr(mlflow, "log_metrics", lambda _metrics: None)
    monkeypatch.setattr(
        mlflow,
        "log_artifact",
        lambda path: logged_artifacts.append(path),
    )
    monkeypatch.setattr(
        mlflow,
        "log_text",
        lambda text, name: logged_texts.update({name: text}),
    )

    # 1. Regression without --force does not save
    rejected_path = tmp_path / "rejected.json"
    rejected = run_optimizer(
        "rlm",
        settings,
        dataset=dataset,
        output=rejected_path,
        local_interpreter=True,
        gepa_component_selector="action",
    )
    assert rejected.report["gepa_component_selector"] == "action"
    assert rejected.saved is False
    assert (rejected.train_size, rejected.val_size, rejected.holdout_size) == (6, 2, 2)
    assert (rejected.baseline_score, rejected.optimized_score) == (60.0, 55.0)
    assert not rejected_path.exists()

    first_compile = instances[0].compile_calls[0]
    assert {ex.task for ex in first_compile["valset"]}.isdisjoint(
        {ex.task for ex in eval_devsets[0]}
    )

    # 2. Improvement saves artifact and logs to MLflow when configured
    mlflow_settings = settings.model_copy(update={"mlflow_tracking_uri": "http://127.0.0.1:5001"})
    improved_path = tmp_path / "artifacts" / "rlm_program.json"
    improved = run_optimizer(
        "rlm", mlflow_settings, dataset=dataset, output=improved_path, local_interpreter=True
    )
    assert improved.saved is True
    assert (improved.train_size, improved.val_size, improved.holdout_size) == (6, 2, 2)
    assert improved_path.exists()
    reloaded = workspace_rlm.build_program(
        settings.model_copy(update={"optimized_program_path": improved_path}), []
    )
    assert all(predictor.lm is None for predictor in reloaded.predictors())
    assert autolog_calls == [
        {"log_compiles": True, "log_evals": True, "log_traces_from_compile": True},
        {"disable": True},
    ]
    assert len(logged_params) == 1
    assert logged_params[0]["target"] == "rlm"
    assert logged_params[0]["auto"] == "budget"
    assert logged_params[0]["max_metric_calls"] == optimize.common.DEFAULT_MAX_METRIC_CALLS
    assert logged_params[0]["holdout_repeats"] == optimize.common.DEFAULT_HOLDOUT_REPEATS
    assert logged_params[0]["disable_cache"] is True
    assert logged_params[0]["train_size"] == 6
    assert logged_params[0]["val_size"] == 2
    assert logged_params[0]["holdout_size"] == 2
    assert logged_params[0]["local_interpreter"] is True
    assert logged_params[0]["force"] is False
    assert logged_artifacts == [str(improved_path)]
    assert improved.mlflow_run_id == "run-1"
    assert json.loads(logged_texts["report.json"])["mlflow_run_id"] == "run-1"

    # 3. Regression with --force saves anyway
    forced_path = tmp_path / "forced.json"
    forced = run_optimizer(
        "rlm", settings, dataset=dataset, output=forced_path, force=True, local_interpreter=True
    )
    assert forced.saved is True
    assert forced_path.exists()

    # 4. Missing evidence saves nothing, even with --force
    incomplete = run_optimizer(
        "rlm",
        settings,
        dataset=dataset,
        output=tmp_path / "incomplete.json",
        local_interpreter=True,
        force=True,
    )
    assert not incomplete.saved
    assert not incomplete.output_path.exists()
    assert incomplete.report["holdout_evidence"]["complete"] is False
    assert incomplete.report["metrics"]["optimized_correctness"] is None
    assert all(row["passed"] is None for row in incomplete.report["candidate_cases"])
    assert incomplete.report["gate_checks"][0]["name"] == "complete_holdout_evidence"


def test_rlm_gepa_compiles_a_copy_of_configured_and_promoted_incumbents(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dspy.utils.dummies import DummyLM

    dataset = write_jsonl(
        tmp_path / "paired.jsonl",
        [
            {"id": split, "split": split, "task": split, "answer": "ground truth", "lineage": split}
            | ({"verifier": {"type": "rubric"}} if split == "holdout" else {})
            for split in ("train", "val", "holdout")
        ],
    )
    initial = workspace_rlm.build_program(settings, [])
    signature = initial.generate_action.signature
    initial.generate_action.signature = signature.append_instructions("Configured version")
    configured_path = tmp_path / "configured.json"
    initial.save(configured_path)
    configured = settings.model_copy(update={"optimized_program_path": configured_path})
    judge_calls = []

    class Judge(DummyLM):
        def __call__(self, request=None, **kwargs):
            judge_calls.append(request)
            return super().__call__(request, **kwargs)

    judge = Judge(
        [
            {"score": str(score), "critique": "checked"}
            for score in [0.6, 0.6, 0.8, 0.8, 0.8, 0.8, 1, 1]
        ]
    )
    model = llm.settings_lm
    monkeypatch.setattr(
        llm,
        "settings_lm",
        lambda cfg, name: judge if name == "judge" else model(cfg, name),
    )
    seeds = []
    evaluated = []

    class GEPA:
        def __init__(self, **_kwargs):
            pass

        def compile(self, student, *, trainset, valset):
            assert [ex.case_id for ex in trainset] == ["train"]
            assert [ex.case_id for ex in valset] == ["val"]
            seeds.append(student.generate_action.signature.instructions)
            assert student is not evaluated[-1]
            assert student.generate_action is not evaluated[-1].generate_action
            student.generate_action.signature = (
                student.generate_action.signature.append_instructions(f"GEPA revision {len(seeds)}")
            )
            return student

    def forward(program, **_inputs):
        evaluated.append(program)
        return dspy.Prediction(answer="ground truth")

    monkeypatch.setattr(dspy, "GEPA", GEPA)
    monkeypatch.setattr(optimize.offline.OfflineWorkspaceProgram, "forward", forward)

    def run(output, incumbent=None):
        return run_optimizer(
            "rlm",
            configured,
            dataset=dataset,
            output=output,
            judge_lm="judge",
            local_interpreter=True,
            holdout_repeats=2,
            num_threads=1,
            incumbent_file=incumbent,
        )

    first = run(tmp_path / "first.json")
    assert first.saved and first.report["rlm_incumbent"]["source"] == "configured"
    assert first.baseline_score == 60 and first.optimized_score == 80
    assert "Configured version" in seeds[0]
    assert "GEPA revision 1" not in evaluated[0].generate_action.signature.instructions
    assert len(judge_calls) == 4
    assert {row["repeat"] for row in first.report["baseline_cases"]} == {1, 2}

    admitted = snapshot(
        workspace_rlm.canonical_rlm_state(
            configured,
            judge,
            workspace_rlm.read_rlm_state(first.output_path, configured, judge),
        ),
        source="promotion",
        promotion_id=uuid4(),
        artifact_sha256=first.report["candidate_sha256"],
    )
    promoted = tmp_path / "incumbent.json"
    promoted.write_text(admitted.model_dump_json())
    second = run(tmp_path / "second.json", incumbent=promoted)
    assert second.saved
    assert second.baseline_score == 80 and second.optimized_score == 100
    assert second.report["rlm_incumbent"] == admitted.identity.model_dump(mode="json")
    assert second.report["provenance"]["split_sha256"] == first.report["provenance"]["split_sha256"]
    assert "GEPA revision 1" in seeds[1] and "GEPA revision 2" not in seeds[1]
    assert "GEPA revision 2" not in evaluated[4].generate_action.signature.instructions
    assert len(judge_calls) == 8
    tampered = admitted.model_dump()
    tampered["state"]["generate_action"]["signature"]["instructions"] = "Edited after admission"
    with pytest.raises(ValidationError, match="digest does not match admission"):
        RlmIncumbent.model_validate(tampered)


def test_optimize_rlm_zero_holdout_leakage_and_ratio_overrides(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dataset = write_jsonl(
        tmp_path / "rlm.jsonl",
        [{"task": f"Task {index}", "answer": f"Ans {index}"} for index in range(10)],
    )
    all_tasks = {f"Task {index}" for index in range(10)}
    recorded: list[dict[str, set[str]]] = []

    class FakeGEPA:
        def __init__(self, **_kwargs):
            pass

        def compile(self, student, *, trainset, valset):
            recorded[-1]["train"] = {ex.task for ex in trainset}
            recorded[-1]["val"] = {ex.task for ex in valset}
            return revised_candidate(student, "Refined.")

    class FakeEvaluate:
        def __init__(self, **kwargs):
            self.devset = kwargs["devset"]
            recorded.append({"holdout": {ex.task for ex in self.devset}})
            self.calls = 0

        def __call__(self, _program):
            self.calls += 1
            return holdout_at_score(self.devset, 50.0 if self.calls == 1 else 70.0)

    monkeypatch.setattr(dspy, "GEPA", FakeGEPA)
    monkeypatch.setattr(dspy, "Evaluate", FakeEvaluate)
    monkeypatch.setattr(llm, "settings_lm", lambda _s, name: dspy.LM(name, api_key="offline"))

    for name, ratios, expected in (
        ("default", {}, (6, 2, 2)),
        ("override", {"train_ratio": 0.7}, None),
        ("custom", {"train_ratio": 0.5, "val_ratio": 0.3}, (5, 3, 2)),
    ):
        result = run_optimizer(
            "rlm",
            settings,
            dataset=dataset,
            output=tmp_path / f"{name}.json",
            local_interpreter=True,
            **ratios,
        )
        sizes = result.train_size, result.val_size, result.holdout_size
        assert sum(sizes) == 10 and min(sizes) >= 1
        if expected is None:
            assert result.train_size == 7
        else:
            assert sizes == expected

    assert len(recorded) == 3
    for split in recorded:
        assert split["train"] and split["val"] and split["holdout"]
        assert split["train"].isdisjoint(split["val"])
        assert split["train"].isdisjoint(split["holdout"])
        assert split["val"].isdisjoint(split["holdout"])
        assert split["train"] | split["val"] | split["holdout"] == all_tasks


def test_optimize_rlm_validates_zero_and_large_valset_budgets(
    settings: Settings, tmp_path: Path
) -> None:
    dataset = write_jsonl(
        tmp_path / "rlm_budget.jsonl",
        [
            {"task": f"Q{i}", "answer": str(i), "verifier": {"type": "exact"}, "split": split}
            for split, count in (("train", 1), ("val", 2), ("holdout", 1))
            for i in range(count)
        ],
    )
    with pytest.raises(ValueError, match="max_metric_calls must be at least 2"):
        run_optimizer(
            "rlm",
            settings,
            dataset=dataset,
            output=tmp_path / "zero.json",
            local_interpreter=True,
            max_metric_calls=0,
        )
    large_val_dataset = write_jsonl(
        tmp_path / "rlm_large_val.jsonl",
        [
            {
                "task": f"Q{split}-{i}",
                "answer": str(i),
                "verifier": {"type": "exact"},
                "split": split,
            }
            for split, count in (
                ("train", 1),
                ("val", optimize.common.DEFAULT_MAX_METRIC_CALLS + 1),
                ("holdout", 1),
            )
            for i in range(count)
        ],
    )
    expected = optimize.common.DEFAULT_MAX_METRIC_CALLS + 1
    with pytest.raises(ValueError, match=f"max_metric_calls must be at least {expected}"):
        run_optimizer(
            "rlm",
            settings,
            dataset=large_val_dataset,
            output=tmp_path / "large.json",
            local_interpreter=True,
        )


def test_holdout_report_does_not_truncate_promotion_regressions() -> None:
    def row(case: str, passed: bool) -> dict:
        return {
            "case_id": case,
            "passed": passed,
            "lineage": f"lineage-{case}",
            "blocking": case == "b",
            "score": float(passed),
            "correctness": float(passed),
        }

    baseline = [row("a", True), row("a", False), row("b", True)]
    candidate = [row("a", False), row("a", False), row("b", False)]
    examples = [dspy.Example(case_id=case, task=f"Task {case}") for case in ("a", "b")]
    deltas, regressions = evals.rlm_case_report(
        baseline, candidate, examples, blocking_failures=[row("b", False)], limit=1
    )
    assert [r["case_id"] for r in deltas] == ["b"]
    assert deltas[0]["blocking_failed"] and deltas[0]["paired_regression"]
    assert deltas[0]["input_preview"] == "Task b"
    assert deltas[0]["lineage"] == "lineage-b" and deltas[0]["blocking"]
    assert regressions == [
        {"case_id": "a", "baseline_pass_rate": 0.5, "candidate_pass_rate": 0.0},
        {"case_id": "b", "baseline_pass_rate": 1.0, "candidate_pass_rate": 0.0},
    ]


def test_rlm_promotion_gate_multirepeat_blocking_regression_and_budget(
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from gepa.utils.stop_condition import MaxMetricCallsStopper

    dataset = write_jsonl(
        tmp_path / "rlm_gate.jsonl",
        [
            {"id": "tr1", "lineage": "l1", "split": "train", "task": "T1", "answer": "A1"},
            {"id": "tr2", "lineage": "l2", "split": "train", "task": "T2", "answer": "A2"},
            {"id": "va1", "lineage": "l3", "split": "val", "task": "V1", "answer": "VA1"},
            exact_holdout("ho-block", "l4", "Blocking case", "EXACT", blocking=True),
            exact_holdout("ho-normal", "l5", "Normal case", "OK"),
        ],
    )

    gepa_inits: list[dict] = []
    created_lms: list[dspy.LM] = []

    def fake_model(_s, name):
        lm = dspy.LM(name, api_key="offline")
        created_lms.append(lm)
        return lm

    monkeypatch.setattr(llm, "settings_lm", fake_model)

    def run_scenario(
        *,
        mutate: bool,
        base_answers: dict[str, str],
        cand_answers: dict[str, str],
        cand_telemetry: dict[str, optimize.offline._RolloutTelemetry] | None = None,
        auto: str | None = None,
        max_metric_calls: int | None = None,
        log_dir: Path | None = None,
    ) -> optimize.common.OptimizationResult:
        class FakeGEPA:
            def __init__(self, **kwargs):
                gepa_inits.append(kwargs)

            def compile(self, student, *, trainset, valset):
                return (
                    revised_candidate(student, "Mutated candidate.")
                    if mutate
                    else student.deepcopy()
                )

        class FakeEvaluate:
            def __init__(self, **kwargs):
                self.devset = list(kwargs["devset"])
                self.metric = kwargs["metric"]
                self.calls = 0

            def __call__(self, _program):
                self.calls += 1
                answers = base_answers if self.calls == 1 else cand_answers
                results = []
                total = 0.0
                for ex in self.devset:
                    tel = (
                        (cand_telemetry or {}).get(ex.case_id)
                        if self.calls == 2
                        else optimize.offline._RolloutTelemetry(completion="submit", root_actions=2)
                    )
                    pred = dspy.Prediction(
                        answer=answers[ex.case_id],
                        telemetry=tel
                        or optimize.offline._RolloutTelemetry(completion="submit", root_actions=2),
                    )
                    score = self.metric(ex, pred)
                    total += float(score)
                    results.append((ex, pred, score))
                return SimpleNamespace(
                    score=round(100.0 * total / len(self.devset), 2),
                    results=results,
                )

        monkeypatch.setattr(dspy, "GEPA", FakeGEPA)
        monkeypatch.setattr(dspy, "Evaluate", FakeEvaluate)
        return run_optimizer(
            "rlm",
            settings,
            dataset=dataset,
            output=tmp_path / f"out_{len(gepa_inits)}.json",
            auto=auto,
            max_metric_calls=max_metric_calls,
            holdout_repeats=2,
            local_interpreter=True,
            log_dir=log_dir,
        )

    # 1. Unchanged instructions block promotion even when score improves.
    unchanged = run_scenario(
        mutate=False,
        base_answers={"ho-block": "EXACT", "ho-normal": "WRONG"},
        cand_answers={"ho-block": "EXACT", "ho-normal": "OK"},
    )
    assert unchanged.saved is False
    assert unchanged.report["instructions_changed"] is False
    assert gepa_inits[-1]["max_metric_calls"] == optimize.common.DEFAULT_MAX_METRIC_CALLS
    assert isinstance(gepa_inits[-1]["gepa_kwargs"]["stop_callbacks"], MaxMetricCallsStopper)
    assert all(lm.cache is False for lm in created_lms)

    # 2. Blocking failure blocks promotion.
    blocked = run_scenario(
        mutate=True,
        base_answers={"ho-block": "WRONG", "ho-normal": "WRONG"},
        cand_answers={"ho-block": "WRONG", "ho-normal": "OK"},
    )
    assert blocked.saved is False
    assert blocked.report["metrics"]["blocking_failures"] == 2

    # 3. Per-case paired pass-rate regression blocks promotion even if mean score improves.
    regressed = run_scenario(
        mutate=True,
        base_answers={"ho-block": "EXACT", "ho-normal": "WRONG"},
        cand_answers={"ho-block": "WRONG", "ho-normal": "OK"},
    )
    assert regressed.saved is False
    assert regressed.report["metrics"]["paired_regressions"] == 1

    # 4. Qualifying promotion saves artifact, writes report.json, and honors explicit --auto.
    log_dir = tmp_path / "gepa-logs"
    promoted = run_scenario(
        mutate=True,
        base_answers={"ho-block": "EXACT", "ho-normal": "WRONG"},
        cand_answers={"ho-block": "EXACT", "ho-normal": "OK"},
        auto="medium",
        log_dir=log_dir,
    )
    assert promoted.saved is True
    assert promoted.output_path.is_file()
    assert (log_dir / "report.json").is_file()
    assert gepa_inits[-1]["auto"] == "medium"
    assert "max_metric_calls" not in gepa_inits[-1]
    assert promoted.report["metrics"]["optimized_submit_rate"] == 1.0
    assert len(promoted.report["candidate_cases"]) == 4  # 2 holdout cases * 2 repeats

    # 5. CLI without --dataset emits a clear warning about unverified DB fallback.
    monkeypatch.setattr(
        optimize.rlm_search,
        "load_rlm_examples_from_db",
        lambda *_args, **_kwargs: asyncio.sleep(
            0,
            result=(
                [
                    dspy.Example(
                        task=f"DB {i}",
                        answer=f"Ans {i}",
                        files_manifest=[],
                        memories=[],
                        active_skills="",
                        prior_turns=[],
                    ).with_inputs(
                        "task", "files_manifest", "memories", "active_skills", "prior_turns"
                    )
                    for i in range(4)
                ],
                {"workspace_files": 2},
            ),
        ),
    )
    monkeypatch.setattr(
        dspy,
        "Evaluate",
        lambda **_kwargs: lambda _prog: SimpleNamespace(score=50.0),
    )
    exit_code = optimize.cli.main(
        [
            "--target",
            "rlm",
            "--database-url",
            BRANCH_URL,
            "--local-interpreter",
            "--holdout-repeats",
            "1",
        ],
        settings=settings,
    )
    assert exit_code == 0
    assert "unverified past DB runs" in capsys.readouterr().err
    assert "Skipped 2 historical runs that cannot be replayed exactly" in caplog.text


def test_saved_rlm_artifact_strips_tool_docs_and_round_trips_runtime(
    settings: Settings, tmp_path: Path
) -> None:
    sub_lm = dspy.LM("openai/gpt-4o-mini", api_key="offline")
    program = optimize.offline.OfflineWorkspaceProgram(
        settings,
        sub_lm=sub_lm,
        pool=None,
        include_web_tools=True,
    )
    # Simulate GEPA mutating generate_action instructions and binding a predictor LM.
    sig = program.rlm.generate_action.signature
    assert sig is not None
    assert workspace_rlm.program._TOOL_DOCS_HEADER in (sig.instructions or "")
    assert workspace_rlm.program._SUBMISSION_GUIDANCE.strip() in (sig.instructions or "")
    program.rlm.generate_action.signature = sig.with_instructions(
        f"{sig.instructions}\nAlways verify numeric totals before SUBMIT."
    )
    program.rlm.generate_action.lm = sub_lm

    artifact_path = tmp_path / "rlm_program.json"
    before = program.rlm.generate_action.signature
    workspace_rlm.save_program(program.rlm, artifact_path)
    assert program.rlm.generate_action.signature is before
    assert program.rlm.generate_action.lm is sub_lm

    raw_state = json.loads(artifact_path.read_text(encoding="utf-8"))
    assert "generate_action" in raw_state
    assert "extract" in raw_state
    assert "rlm.generate_action" not in raw_state
    saved_instructions = raw_state["generate_action"]["signature"]["instructions"]
    assert workspace_rlm.program._TOOL_DOCS_HEADER not in saved_instructions
    assert "web_search" not in saved_instructions
    assert "Always verify numeric totals before SUBMIT." in saved_instructions
    assert workspace_rlm.program._SUBMISSION_GUIDANCE.strip() in saved_instructions
    assert raw_state["generate_action"]["lm"] is None
    assert raw_state["extract"]["lm"] is None

    # Round-trip through the same loader used at serving startup.
    serving_settings = settings.model_copy(update={"optimized_program_path": artifact_path})
    loaded_state = workspace_rlm.read_rlm_state(artifact_path, serving_settings, sub_lm)
    assert loaded_state is not None

    def spawn_agent(task: str) -> dict:
        """Delegate a workspace subtask to an isolated RLM and return its result."""
        return {"answer": task, "artifact_paths": []}

    def web_search(query: str) -> dict:
        """Find public sources."""
        return {"results": []}

    rebuilt = workspace_rlm.build_program(
        serving_settings,
        [spawn_agent, web_search],
        sub_lm=sub_lm,
        optimized_state=loaded_state,
    )
    rebuilt_instr = rebuilt.generate_action.signature.instructions or ""
    assert workspace_rlm.strip_dynamic_tool_docs(rebuilt_instr) == saved_instructions
    assert "Always verify numeric totals before SUBMIT." in rebuilt_instr
    assert "spawn_agent(task: string)" in rebuilt_instr
    assert "web_search(query: string)" in rebuilt_instr
    assert "web_open(" not in rebuilt_instr
    assert rebuilt_instr.count(workspace_rlm.program._SUBMISSION_GUIDANCE.strip()) == 1
    assert all(predictor.lm is None for predictor in rebuilt.predictors())


def test_optimize_rlm_holdout_repeats_preserve_per_repeat_outcomes(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dataset = write_jsonl(
        tmp_path / "rlm_repeats.jsonl",
        [
            {"id": "tr1", "lineage": "l1", "split": "train", "task": "Train 1", "answer": "A"},
            {"id": "va1", "lineage": "l2", "split": "val", "task": "Val 1", "answer": "B"},
            exact_holdout("ho-block", "l3", "Blocking case", "EXACT", blocking=True),
            exact_holdout("ho-normal", "l4", "Normal case", "OK"),
        ],
    )

    class FakeGEPA:
        def __init__(self, **_kwargs):
            pass

        def compile(self, student, *, trainset, valset):
            return revised_candidate(student, "Mutated candidate.")

    class FakeEvaluate:
        def __init__(self, **kwargs):
            self.devset = list(kwargs["devset"])
            self.metric = kwargs["metric"]
            self.calls = 0

        def __call__(self, _program):
            self.calls += 1
            results = []
            total = 0.0
            for ex in self.devset:
                repeat = int(getattr(ex, "eval_repeat", 0))
                assert repeat in (1, 2)
                if self.calls == 1:
                    answer = "EXACT" if ex.case_id == "ho-block" else "WRONG"
                elif ex.case_id == "ho-block":
                    # Repeat 1 fails blocking check; repeat 2 passes. Must not overwrite repeat 1.
                    answer = "WRONG" if repeat == 1 else "EXACT"
                else:
                    answer = "OK"
                pred = dspy.Prediction(
                    answer=answer,
                    telemetry=optimize.offline._RolloutTelemetry(
                        completion="submit", root_actions=2
                    ),
                )
                score = self.metric(ex, pred)
                total += float(score)
                results.append((ex, pred, score))
            return SimpleNamespace(
                score=round(100.0 * total / len(self.devset), 2),
                results=results,
            )

    monkeypatch.setattr(dspy, "GEPA", FakeGEPA)
    monkeypatch.setattr(dspy, "Evaluate", FakeEvaluate)
    monkeypatch.setattr(llm, "settings_lm", lambda _s, name: dspy.LM(name, api_key="offline"))

    result = run_optimizer(
        "rlm",
        settings,
        dataset=dataset,
        output=tmp_path / "rlm_repeats_out.json",
        holdout_repeats=2,
        local_interpreter=True,
    )

    assert result.saved is False
    block_rows = [r for r in result.report["candidate_cases"] if r["case_id"] == "ho-block"]
    assert [r["repeat"] for r in block_rows] == [1, 2]
    assert [r["passed"] for r in block_rows] == [False, True]
    assert result.report["metrics"]["blocking_failures"] == 1
    assert result.report["metrics"]["paired_regressions"] == 1
    assert [(r["case_id"], r["repeat"]) for r in result.report["blocking_failures"]] == [
        ("ho-block", 1)
    ]
