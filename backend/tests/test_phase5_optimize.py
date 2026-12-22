"""Offline verification for Phase 5 optimization CLI (GEPA, ReAnchor, Neon guard)."""

import asyncio
import json
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import dspy
import httpx
import mlflow
import pytest
from dspy.clients.backend_selection import select_backend
from dspy.clients.base_lm import BaseLM
from dspy.evaluate.evaluate import EvaluationResult
from dspy.teleprompt.gepa.gepa_utils import ScoreWithFeedback
from dspy.utils.exceptions import AdapterParseError
from pydantic import SecretStr, ValidationError

from fleet_rlm import (
    db,
    eval_metrics,
    eval_qualification,
    interpreter,
    llm_registry,
    opt_datasets,
    opt_runner,
    optimize,
    skills,
    workspace_files,
)
from fleet_rlm import memory as memories_api
from fleet_rlm import rlm as workspace_rlm
from fleet_rlm.config import Settings, scrub_secrets
from fleet_rlm.opt_spec import RlmIncumbent, snapshot

_BRANCH_URL = (
    "postgresql+psycopg://user:password@ep-branch-123-pooler.region.aws.neon.tech/fleet"
    "?sslmode=require"
)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    for name, desc in (
        ("data-analysis", "Analyze tabular CSV data"),
        ("charts", "Render matplotlib visualizations"),
    ):
        skill_dir = skills_dir / name
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: {desc}\n---\nUse {name}.\n",
            encoding="utf-8",
        )
    return Settings(
        _env_file=None,
        database_url=(
            "postgresql+psycopg://user:password@ep-prod-pooler.region.aws.neon.tech/fleet"
            "?sslmode=require"
        ),
        database_direct_url=(
            "postgresql+psycopg://user:password@ep-prod.region.aws.neon.tech/fleet?sslmode=require"
        ),
        daytona_api_key="offline",
        daytona_image="offline",
        llm_model="openai/gpt-4o-mini",
        sub_llm_model="openai/gpt-4o-mini",
        llm_api_key="offline",
        mlflow_tracking_uri=None,
        skills_dir=skills_dir,
    )


def _write_jsonl(path: Path, rows: list[dict]) -> Path:
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    return path


def _revised_candidate(student, instruction):
    compiled = student.deepcopy()
    signature = compiled.generate_action.signature
    assert signature is not None
    compiled.generate_action.signature = signature.with_instructions(
        f"{signature.instructions or ''}\n{instruction}"
    )
    return compiled


def _exact_holdout(case_id, lineage, task, answer, *, blocking=False):
    return {
        "id": case_id,
        "lineage": lineage,
        "split": "holdout",
        "task": task,
        "answer": answer,
        "blocking": blocking,
        "verifier": {"type": "exact", "expected": answer},
    }


def _holdout_at_score(devset, score: float) -> EvaluationResult:
    outcome = eval_metrics.RlmCaseOutcome(score / 100, 1.0, True, "Checked", False, {})
    return EvaluationResult(
        score,
        [
            (
                ex,
                dspy.Prediction(answer=ex.answer),
                ScoreWithFeedback(score=outcome.score, feedback=outcome.feedback, outcome=outcome),
            )
            for ex in devset
        ],
    )


def test_guard_database_url_rejects_configured_urls_unless_allowed(settings: Settings) -> None:
    with pytest.raises(optimize.common.DatabaseSafetyError):
        optimize.common.guard_database_url(settings.database_url, settings)
    with pytest.raises(optimize.common.DatabaseSafetyError):
        optimize.common.guard_database_url(settings.database_direct_url, settings)
    with pytest.raises(optimize.common.DatabaseSafetyError):
        optimize.common.guard_database_url(
            "postgresql://other:pw@ep-prod-pooler.region.aws.neon.tech/fleet?application_name=x&sslmode=require",
            settings,
        )

    assert optimize.common.guard_database_url(_BRANCH_URL, settings) == _BRANCH_URL
    assert optimize.common.guard_database_url(
        settings.database_url, settings, allow_direct=True
    ) == opt_datasets.normalize_pg_url(settings.database_url)


def test_oolong_meter_allows_reservations_over_nine_dollars(monkeypatch, tmp_path):
    from runpy import run_path

    scripts = Path(__file__).resolve().parents[2] / "scripts/diagnostics"
    monkeypatch.syspath_prepend(str(scripts))
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-key")
    audit = run_path(str(scripts / "oolong_workspace_audit.py"))
    meter = audit["runtime"].Meter(tmp_path, ceiling=None)
    meter.reserve(10, "test")
    assert meter.reserved == 10
    capped = audit["runtime"].Meter(tmp_path, ceiling=11)
    with pytest.raises(RuntimeError, match="Budget ceiling"):
        capped.reserve(2, "test")
    assert capped.reserved == 10


def test_classification_control_rejects_an_exact_total_from_wrong_labels(monkeypatch):
    from runpy import run_path

    scripts = Path(__file__).resolve().parents[2] / "scripts/diagnostics"
    monkeypatch.syspath_prepend(str(scripts))
    control = run_path(str(scripts / "classification_control.py"))
    spans = [
        SimpleNamespace(name="daytona.python.execute", span_id="cell"),
        SimpleNamespace(
            name="LM.__call__",
            span_id="root",
            parent_id="predict",
            inputs={
                "prompt": {
                    "messages": [
                        {"role": "user", "parts": [{"text": "first item"}]},
                        {"role": "assistant", "parts": [{"text": "invented item"}]},
                    ]
                }
            },
        ),
        *[
            SimpleNamespace(
                name="LM.__call__",
                span_id=key,
                parent_id="cell",
                inputs={"prompt": "second item"},
            )
            for key in ("sub1", "sub2")
        ],
    ]
    assert control["record_exposure"](
        spans, {"a": "first item", "b": "second item", "c": "invented item"}
    ) == {
        "observed": 2,
        "unseen_ids": ["c"],
        "explicit_recheck_ids": [],
        "queried": 1,
        "repeated_queries": 1,
        "counts": {"a": 0, "b": 2, "c": 0},
    }
    gold = dspy.Example(gold={"a": "open", "b": "closed"})
    many = {str(i): "open" for i in range(188)}
    for payload in (
        json.dumps(many | {"unexpected1": "closed", "unexpected2": "closed"}),
        json.dumps(many)[:-1] + ', "1": "open", "2": "open"}',
    ):
        outcome = control["verify"](
            dspy.Example(gold=many),
            dspy.Prediction(answer='{"open_count":188}', artifacts={"labels.json": payload}),
        ).outcome
        assert not outcome["coverage"] and outcome["verified_count"] is None
    for artifact, expected in (
        (b'{"a":"open","b":"closed"}', 1),
        (b'{"a":"closed","b":"open"}', 0),
        (b'{"a":"open","a":"open","b":"closed"}', 0),
        (b'{"a":"open","c":"closed"}', 0),
    ):
        result = control["verify"](
            gold, dspy.Prediction(answer='{"open_count":1}', artifacts={"labels.json": artifact})
        )
        assert result.score == expected
        assert result.outcome["verified_count"] == (1 if expected else None)

    gold.verifier = {
        "type": "label_count",
        "labels": gold.gold,
        "label": "open",
        "path": "artifacts/labels.json",
        "count_key": "open_count",
    }
    for payload, answer, field, value in (
        (None, "1", "missing", None),
        (b'{"a":"open","a":"open"}', "1", "duplicate_keys", True),
        (b'{"a":"open"}', "1", "missing", 1),
        (b'{"a":"open","b":"closed","c":"open"}', "2", "extra", 1),
        (b'{"a":"open","b":false}', "1", "invalid_artifact", True),
        (b'{"a":"closed","b":"open"}', "1", "wrong_labels", 2),
        (b'{"a":"open","b":"closed"}', "0", "count_matches_artifact", False),
        (b'{"a":"open","b":"closed"}', "true", "schema_valid", False),
        (b'{"a":"open","b":"closed"}', "1", "passed", True),
    ):
        pred = dspy.Prediction(
            answer='{"open_count":' + answer + "}", artifacts={"artifacts/labels.json": payload}
        )
        result = eval_metrics.rlm_metric(gold, pred)
        assert result.outcome.telemetry["classification"][field] == value
        assert result.outcome.passed == (field == "passed")
        assert eval_metrics.rlm_metric(gold, pred, graded=True).score == result.score


@pytest.mark.parametrize("wrong", [0, 1, 2, 4])
def test_graded_search_preserves_exact_gate(wrong):
    labels = {str(i): "open" if i % 2 else "closed" for i in range(24)}
    gold = dspy.Example(
        verifier=dict(
            type="label_count",
            labels=labels,
            label="open",
            count_key="total",
            path="artifacts/labels.json",
        )
    )
    observed = labels.copy()
    for i in range(wrong):
        observed[str(i)] = labels[str(i ^ 1)]
    pred = dspy.Prediction(
        answer=json.dumps({"total": list(observed.values()).count("open")}),
        artifacts={"artifacts/labels.json": json.dumps(observed)},
    )
    graded = eval_metrics.rlm_metric(gold, pred, graded=True, objectives=True)
    assert graded.score == pytest.approx((24 - wrong) / 24)
    assert graded.objective_scores["correctness"] == graded.score
    assert graded.outcome.passed == (wrong == 0)
    assert eval_metrics.rlm_metric(gold, pred).score == float(wrong == 0)
    penalized = dspy.Prediction(
        answer=pred.answer, artifacts=pred.artifacts, telemetry={"python_errors": 1}
    )
    assert eval_metrics.rlm_metric(gold, penalized, graded=True).score == pytest.approx(
        graded.score - 0.05
    )


def test_oolong_workspace_audit_scores_without_exposing_gold(monkeypatch):
    from runpy import run_path

    scripts = Path(__file__).resolve().parents[2] / "scripts/diagnostics"
    monkeypatch.syspath_prepend(str(scripts))
    audit = run_path(str(scripts / "oolong_workspace_audit.py"))
    score = audit["score_answer"]
    assert score("Answer: 14", 14) == ("14", True, 1)
    assert score("Answer: 13", 14) == ("13", False, 0.75)
    assert score("Answer: unknown", 14) == ("unknown", False, 0)
    assert score("Label: **abbreviation**", "abbreviation") == ("abbreviation", True, 1)
    assert score("Label: entity", "abbreviation") == ("entity", False, 0)

    fixtures, cases = audit["examples_from_rows"](
        [{"id": 7, "question": "How many entries?", "gold": 14, "context": "Unlabeled records"}]
    )
    assert list(fixtures) == ["7"]
    assert fixtures["7"].input_files == {"context.txt": b"Unlabeled records"}
    assert "gold" not in fixtures["7"]
    assert [example.repeat for example in cases] == [1, 2]
    assert all(set(example.inputs().keys()) == {"task", "case_id"} for example in cases)
    assert not audit["collect_result"](cases[0], dspy.Prediction(), 0)["measured"]
    matched = list(audit["paired_cases"](cases, [{"id": 7, "question": "How many entries?"}]))
    assert [example.arm for example in matched] == ["direct", "fleet", "fleet", "direct"]
    assert [example.repeat for example in matched] == [1, 1, 2, 2]
    assert all("gold" not in example.inputs() for example in matched)
    assert matched[0].task == "How many entries?"
    assert matched[1].task.endswith(matched[0].task)
    prediction = dspy.Prediction(
        answer="Answer: 14",
        telemetry=optimize.offline._RolloutTelemetry(root_actions=2),
        trajectory=[],
    )
    serialized = json.loads(json.dumps(audit["collect_result"](cases[0], prediction, 1.0)))
    assert serialized["telemetry"]["root_actions"] == 2
    assert serialized["exact_pass"] and serialized["scorer_agrees"]


def test_luna_ablation_schedule_gate_and_native_feedback():
    from runpy import run_path

    script = Path(__file__).resolve().parents[2] / "scripts/diagnostics/rlm_development_ablation.py"
    ablation = run_path(str(script))
    examples = ablation["cases"]()
    schedule = ablation["schedule"](examples)
    assert len(examples) == 12
    assert len(schedule) == 48
    assert all(case.split == "val" for case in schedule)
    assert all(
        (a.case_id, a.eval_repeat) == (b.case_id, b.eval_repeat) and a.arm != b.arm
        for a, b in zip(schedule[::2], schedule[1::2], strict=True)
    )
    assert sum(case.arm == 0 for case in schedule[::2]) == 12
    for arm in (0, 1):
        assert sum(case.arm == arm and case.family == "long-context" for case in schedule) == 18
        assert sum(case.arm == arm and case.family == "workspace" for case in schedule) == 6
    generator = run_path(str(ablation["FIXTURES"]))["development_case"]
    with pytest.raises(ValueError, match="Unknown development case"):
        generator("holdout:long-context:0")
    assert generator("fresh:long-context:0") == generator("fresh:long-context:0")

    rows = [
        {"case_id": ex.case_id, "arm": ex.arm, "repeat": ex.eval_repeat, "passed": False}
        for ex in schedule
    ]
    fresh = [row for row in rows if row["arm"] == 1 and row["case_id"].startswith("fresh:")]
    for row in fresh[:4]:
        row["passed"] = True
    assert ablation["gate"](rows)["passed"]
    fresh[0]["passed"] = False
    assert not ablation["gate"](rows)["passed"]
    fresh[0]["passed"] = True
    workspace = next(row for row in rows if row["arm"] == 0 and ":workspace:" in row["case_id"])
    workspace["passed"] = True
    assert not ablation["gate"](rows)["passed"]
    assert not ablation["gate"](rows[:-1])["complete"]

    example = examples["fresh:long-context:0"]
    prediction = dspy.Prediction(answer="{'counts': {}}")
    action = ablation["ACTION"]
    ordinary = eval_metrics.rlm_metric(example, prediction)
    enriched = ablation["feedback_metric"](example, prediction, pred_name=action)
    assert ordinary.score == enriched.score
    assert "failed strict JSON" in enriched.feedback
    assert ablation["action_only"](None, [], [], 0, {action: "", "rlm.extract": ""}) == [action]


def test_challenge_development_and_gold_are_reproducible(settings, tmp_path, monkeypatch):
    from runpy import run_path

    directory = Path(__file__).resolve().parents[1] / "eval_datasets" / "challenge-v1"
    generator = run_path(str(directory / "fixtures.py"))
    assert list(generator["rows"]()) == [
        json.loads(line) for line in (directory / "cases.jsonl").read_text().splitlines()
    ]
    assert len((directory.parent / "rlm.jsonl").read_text().splitlines()) == 34
    expected_cases = set()

    class BaselineOnly:
        def __init__(self, *, devset, **_kwargs):
            self.devset = devset

        def __call__(self, _program):
            expected_cases.update((ex.split, ex.family) for ex in self.devset)
            return _holdout_at_score(self.devset, 50.0)

    def forbid_gepa(**_kwargs):
        pytest.fail("The evaluation-only baseline must not initialize GEPA")

    monkeypatch.setattr(dspy, "Evaluate", BaselineOnly)
    monkeypatch.setattr(dspy, "GEPA", forbid_gepa)
    outcome = optimize.rlm_search.optimize_rlm(
        settings,
        database_url=_BRANCH_URL,
        dataset=directory / "cases.jsonl",
        output_path=tmp_path / "candidate.json",
        local_interpreter=True,
        holdout_repeats=1,
        experiment=optimize.rlm_cases.RlmExperiment(mode="baseline"),
    )
    assert expected_cases == {
        (split, family) for split in ("train", "val") for family in ("long-context", "workspace")
    }
    assert not outcome.saved and outcome.optimized_score is None
    assert outcome.report["baseline_evidence"]["complete"]
    assert len(outcome.report["baseline_cases"]) == 12


def test_direct_evaluation_runs_each_repeat_once_per_arm(settings, monkeypatch):
    timeouts: list[float] = []
    real_evaluate = dspy.Evaluate

    class RecordingEvaluate(real_evaluate):
        def __init__(self, **kwargs):
            timeouts.append(kwargs.get("timeout"))
            super().__init__(**kwargs)

    monkeypatch.setattr(dspy, "Evaluate", RecordingEvaluate)
    program = optimize.offline._OfflineWorkspaceProgram(settings, sub_lm=MagicMock())
    forward = MagicMock(return_value=dspy.Prediction(answer="ok"))
    monkeypatch.setattr(program, "forward", forward)
    examples = optimize.rlm_cases._repeat_holdout_examples(
        [
            dspy.Example(task=task, case_id=case, answer="ok", verifier={"type": "exact"})
            for case, task in (("first", "Say ok"), ("second", "Reply ok"))
        ],
        repeats=2,
        include_case_id=True,
    )
    metric = MagicMock(wraps=eval_metrics.rlm_metric)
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


def test_challenge_baseline_keeps_scored_results_after_parse_errors(
    settings, tmp_path, monkeypatch
):
    dataset = Path(__file__).resolve().parents[1] / "eval_datasets/challenge-v1/cases.jsonl"
    good_case = optimize.datasets.load_rlm_dataset(dataset)[0]
    signature = dspy.Signature("task -> code")
    seen = []

    def forward(_program, *, case_id, **_inputs):
        seen.append(case_id)
        if case_id == good_case.case_id:
            return dspy.Prediction(answer=json.dumps(good_case.verifier["expected"]))
        raise AdapterParseError(
            adapter_name="XMLAdapter",
            signature=signature,
            lm_response="",
            message="Invalid action format",
        )

    def forbid_gepa(**_kwargs):
        pytest.fail("The evaluation-only baseline must not initialize GEPA")

    monkeypatch.setattr(optimize.offline._OfflineWorkspaceProgram, "forward", forward)
    monkeypatch.setattr(dspy, "GEPA", forbid_gepa)
    result = optimize.rlm_search.optimize_rlm(
        settings,
        database_url=_BRANCH_URL,
        dataset=dataset,
        output_path=tmp_path / "candidate.json",
        local_interpreter=True,
        holdout_repeats=1,
        num_threads=2,
        experiment=optimize.rlm_cases.RlmExperiment(mode="baseline"),
    )
    assert len(seen) == 12
    rows = result.report["baseline_cases"]
    assert len(rows) == 12
    assert {row["split"] for row in rows} == {"train", "val"}
    assert sum(row["passed"] is True for row in rows) == 1
    assert sum(row["passed"] is None for row in rows) == 11
    assert result.report["baseline_evidence"]["complete"] is False
    assert result.baseline_score is None


def test_challenge_verifies_terminal_action_failures_only_in_experiments(settings, monkeypatch):
    from dspy.primitives.local_interpreter import LocalInterpreter
    from dspy.utils.dummies import DummyLM

    dataset = Path(__file__).resolve().parents[1] / "eval_datasets" / "challenge-v1/cases.jsonl"
    lm = DummyLM([{"unexpected": "wrong action envelope"}] * 3)
    monkeypatch.setattr(llm_registry, "settings_lm", lambda *_args: lm)
    monkeypatch.setattr(
        opt_datasets, "split_train_val_holdout", lambda examples, **kw: (examples[:1], [], [])
    )
    with dspy.context(interpreter_factory=LocalInterpreter):
        result = optimize.rlm_search.optimize_rlm(
            settings,
            database_url=_BRANCH_URL,
            dataset=dataset,
            local_interpreter=True,
            holdout_repeats=1,
            num_threads=1,
            experiment=optimize.rlm_cases.RlmExperiment(mode="baseline"),
        )
    (row,) = result.report["baseline_cases"]
    assert result.report["baseline_evidence"]["complete"]
    assert row["passed"] is False and row["score"] == 0
    assert row["telemetry"]["completion"] == "action_format_error"
    assert "Expected valid strict JSON" in row["feedback"]
    assert len(lm.history) == 3
    case = optimize.datasets.load_rlm_dataset(dataset)[0]
    (qualification,) = optimize.rlm_cases._repeat_holdout_examples(
        [case], repeats=1, include_case_id=True
    )
    assert "verify_action_failure" not in qualification.inputs()
    assert (
        "verify_action_failure" not in optimize.rlm_cases._with_case_id_inputs([case])[0].inputs()
    )


def test_strict_checkpoint_resume_requires_known_objective(tmp_path):
    experiment = optimize.rlm_cases.RlmExperiment()
    optimize.rlm_gepa._bind_gepa_log_dir(tmp_path, experiment)
    (tmp_path / "gepa_state.bin").write_bytes(b"strict checkpoint")
    optimize.rlm_gepa._bind_gepa_log_dir(tmp_path, experiment)
    marker = tmp_path / "gepa-objective.txt"
    marker.unlink()
    with pytest.raises(ValueError, match="objective.*fresh --log-dir"):
        optimize.rlm_gepa._bind_gepa_log_dir(tmp_path, experiment)
    assert not marker.exists()


def test_challenge_search_and_independent_comparison_use_separate_splits(
    settings, tmp_path, monkeypatch
):
    import hashlib

    directory = Path(__file__).resolve().parents[1] / "eval_datasets" / "challenge-v1"
    evaluation_splits = []
    compile_splits = []

    candidate_telemetry = {}

    class RecordedEvaluate:
        def __init__(self, *, devset, **_kwargs):
            self.devset = devset

        def __call__(self, _program):
            evaluation_splits.append({case.split for case in self.devset})
            result = _holdout_at_score(
                self.devset, 60.0 if len(evaluation_splits) % 2 == 0 else 50.0
            )
            for _, _, metric in result.results:
                metric.outcome.telemetry.update(completion="submit", python_errors=0)
                if len(evaluation_splits) % 2 == 0:
                    metric.outcome.telemetry.update(candidate_telemetry)
            return result

    def compile_candidate(student, *, trainset, valset, **_kwargs):
        compile_splits.append(({case.split for case in trainset}, {case.split for case in valset}))
        candidate = student.deepcopy()
        action = candidate.rlm.generate_action
        action.signature = action.signature.append_instructions(
            "Check row counts before submitting."
        )
        return candidate

    monkeypatch.setattr(dspy, "Evaluate", RecordedEvaluate)
    monkeypatch.setattr(optimize.rlm_search, "_compile_rlm_candidate", compile_candidate)
    candidate = tmp_path / "search.json"
    search_logs = tmp_path / "search-logs"
    options = dict(
        database_url=_BRANCH_URL,
        dataset=directory / "cases.jsonl",
        local_interpreter=True,
        holdout_repeats=1,
    )
    with pytest.raises(ValueError, match="max_metric_calls must be at least 6"):
        optimize.rlm_search.optimize_rlm(
            settings,
            **options,
            max_metric_calls=5,
            experiment=optimize.rlm_cases.RlmExperiment(mode="search"),
        )
    assert not evaluation_splits
    search = optimize.rlm_search.optimize_rlm(
        settings,
        **options,
        output_path=candidate,
        log_dir=search_logs,
        experiment=optimize.rlm_cases.RlmExperiment(mode="search", variant="guided"),
    )
    assert search.saved and not search.report["eligible"]
    assert search.report["provenance"]["gepa_objective"] == "strict-v1"
    assert set(search.report["lineages"]) == {"train", "val"}
    assert search.report["gate_checks"][1]["label"] == "Validation score improved over baseline"
    assert set(search.report["provenance"]["split_sha256"]) == {"train", "val"}
    assert evaluation_splits == [{"val"}, {"val"}]
    assert compile_splits == [({"train"}, {"val"})]
    assert (search_logs / "gepa-component-selector.txt").read_text().strip() == "default"
    assert (search_logs / "gepa-objective.txt").read_text().strip() == "strict-v1"
    (search_logs / "gepa_state.bin").write_bytes(b"previous search")
    with pytest.raises(ValueError, match="GEPA component selector differs"):
        optimize.rlm_search.optimize_rlm(
            settings,
            **options,
            log_dir=search_logs,
            experiment=optimize.rlm_cases.RlmExperiment(mode="search", component_selector="action"),
        )
    assert evaluation_splits == [{"val"}, {"val"}]

    progress_path = tmp_path / "compare-progress.jsonl"
    compared = optimize.rlm_search.optimize_rlm(
        settings,
        **options,
        output_path=tmp_path / "independent.json",
        progress=optimize.common._ProgressEmitter(progress_path),
        experiment=optimize.rlm_cases.RlmExperiment(mode="compare", candidate=candidate),
    )
    assert evaluation_splits[2:] == [{"holdout"}, {"holdout"}]
    assert len(compile_splits) == 1
    assert not compared.saved and not compared.report["eligible"]
    assert compared.report["comparison_passed"]
    assert set(compared.report["lineages"]) == {"holdout"}
    assert json.loads(progress_path.read_text().splitlines()[-1])["message"] == (
        "Holdout comparison passed"
    )
    assert set(compared.report["provenance"]["split_sha256"]) == {"holdout"}
    assert (
        compared.report["compared_candidate_sha256"]
        == hashlib.sha256(candidate.read_bytes()).hexdigest()
    )

    replay = optimize.rlm_cases.RlmExperiment(
        mode="qualify", candidate=candidate, search_report=search_logs / "report.json"
    )
    with pytest.raises(ValueError, match="experimental only"):
        optimize.rlm_search.optimize_rlm(settings, **options, experiment=replay)

    # A separate, lineage-disjoint dataset supports frozen qualification.
    options["dataset"] = _write_jsonl(
        tmp_path / "independent.jsonl",
        [
            {
                "id": split,
                "lineage": split,
                "split": split,
                "task": f"Return {split}",
                "answer": split,
                "verifier": {"type": "exact"},
            }
            for split in ("train", "val", "holdout")
        ],
    )
    with pytest.raises(ValueError, match="fresh --log-dir"):
        optimize.rlm_search.optimize_rlm(
            settings,
            **options,
            log_dir=search_logs,
            experiment=optimize.rlm_cases.RlmExperiment(mode="search"),
        )
    search_logs = tmp_path / "independent-logs"
    optimize.rlm_search.optimize_rlm(
        settings,
        **options,
        output_path=candidate,
        log_dir=search_logs,
        experiment=optimize.rlm_cases.RlmExperiment(mode="search", objective="graded"),
    )
    checkpoint = search_logs / "gepa_state.bin"
    checkpoint.write_bytes(b"graded checkpoint")
    marker = search_logs / "gepa-objective.txt"
    assert marker.read_text().strip() == "graded-v1"
    before = len(evaluation_splits), len(compile_splits)
    with pytest.raises(ValueError, match="objective.*fresh --log-dir"):
        optimize.rlm_search.optimize_rlm(
            settings,
            dataset=tmp_path / "independent.jsonl",
            local_interpreter=True,
            log_dir=search_logs,
        )
    assert (len(evaluation_splits), len(compile_splits)) == before
    assert marker.read_text().strip() == "graded-v1"
    assert checkpoint.read_bytes() == b"graded checkpoint"
    replay = optimize.rlm_cases.RlmExperiment(
        mode="qualify", candidate=candidate, search_report=search_logs / "report.json"
    )
    search_report = replay.search_report
    assert search_report is not None
    saved_report = search_report.read_bytes()
    modified = json.loads(saved_report)
    assert modified["provenance"]["gepa_objective"] == "graded-v1"
    modified["provenance"]["gepa_objective"] = "strict-v1"
    search_report.write_text(json.dumps(modified))
    with pytest.raises(ValueError, match="mismatch"):
        optimize.rlm_search.optimize_rlm(settings, **options, experiment=replay)
    for change in ({"instructions_changed": False}, {"paired_regressions": [{"case_id": "val"}]}):
        search_report.write_text(json.dumps(json.loads(saved_report) | change))
        with pytest.raises(ValueError, match="non-regressing"):
            optimize.rlm_search.optimize_rlm(settings, **options, experiment=replay)
    search_report.write_bytes(saved_report)
    assert len(compile_splits) == 2
    for change in ({"seed": 4}, {"holdout_repeats": 2}):
        with pytest.raises(ValueError, match="mismatch"):
            optimize.rlm_search.optimize_rlm(settings, **(options | change), experiment=replay)
    original = candidate.read_bytes()
    candidate.write_bytes(original + b" ")
    with pytest.raises(ValueError, match="mismatch"):
        optimize.rlm_search.optimize_rlm(settings, **options, experiment=replay)
    candidate.write_bytes(original)
    for changed in (
        {"disable_cache": False},
        {"allow_direct": True},
        {"force": True},
        {"max_metric_calls": 1},
    ):
        with pytest.raises(ValueError, match="isolated"):
            optimize.rlm_search.optimize_rlm(settings, **(options | changed), experiment=replay)
    snapshot = options["dataset"].read_bytes()
    options["dataset"].write_bytes(snapshot.replace(b"Return train", b"Reply train"))
    with pytest.raises(ValueError, match="mismatch"):
        optimize.rlm_search.optimize_rlm(settings, **options, experiment=replay)
    options["dataset"].write_bytes(snapshot)
    assert len(evaluation_splits) == 6
    qualified = tmp_path / "qualified.json"
    for failure in ({"completion": "iteration_limit"}, {"python_errors": 1}):
        candidate_telemetry = failure
        failed = optimize.rlm_search.optimize_rlm(
            settings, **options, output_path=qualified, experiment=replay
        )
        assert not failed.saved and not failed.report["eligible"] and not qualified.exists()
        assert failed.report["gate_checks"][-1]["name"] == "frozen_reliability"
    candidate_telemetry = {}
    result = optimize.rlm_search.optimize_rlm(
        settings, **options, output_path=qualified, experiment=replay
    )
    assert len(compile_splits) == 2
    assert evaluation_splits[-2:] == [{"holdout"}, {"holdout"}]
    assert result.report["eligible"] and result.saved
    assert qualified.read_bytes() == original
    assert result.report["budget"]["search_metric_calls"] is None


@pytest.mark.parametrize(
    "answer",
    [
        '{"source":"unverified#p3","count":1}',
        '{"source":"verified#p2","count":true}',
        '{"source":"unverified#p3","source":"verified#p2","count":1}',
        '{"source":"verified#p2","count":NaN}',
    ],
)
def test_canonical_structured_claim_rejects_unsupported_source_or_invalid_value(answer):
    gold = dspy.Example(
        verifier={
            "type": "json",
            "strict_json": True,
            "expected": {"source": "verified#p2", "count": 1},
        }
    )
    assert eval_metrics.rlm_metric(gold, dspy.Prediction(answer=answer)).score == 0.0
    assert (
        eval_metrics.rlm_metric(
            gold, dspy.Prediction(answer='{"source":"verified#p2","count":1}')
        ).score
        == 1.0
    )


@pytest.mark.parametrize(
    ("verifier", "answer", "evidence"),
    [
        ({"type": "exact", "expected": "42"}, "41", "expected '42', got '41'"),
        ({"type": "json", "expected": {"count": 42}}, '{"count": 41}', "$.count: expected 42"),
        (
            {"type": "artifact", "artifacts": {"report.txt": {"text_contains": ["verified"]}}},
            "Done",
            "report.txt",
        ),
    ],
)
def test_predictor_feedback_preserves_verifier_evidence(verifier, answer, evidence):
    gold = dspy.Example(verifier=verifier)
    pred = dspy.Prediction(
        answer=answer, telemetry={"error_samples": ["[Error] ValueError: bad row"]}
    )
    base = eval_metrics.rlm_metric(gold, pred)
    trace = [(None, {}, {"code": "SUBMIT(answer)"})]
    assert evidence in base.feedback
    for name in ("rlm.generate_action", "rlm.extract"):
        result = eval_metrics.rlm_metric(gold, pred, pred_name=name, pred_trace=trace)
        assert result.feedback.startswith(base.feedback + " ")
        assert result.score == base.score
    action = eval_metrics.rlm_metric(gold, pred, pred_name="generate_action", pred_trace=trace)
    assert "[Error] ValueError: bad row" in action.feedback
    for name, selected, diagnostics in (
        ("other", trace, True),
        ("rlm.generate_action", None, True),
        ("rlm.extract", [], True),
        ("rlm.generate_action", trace, False),
    ):
        result = eval_metrics.rlm_metric(
            gold, pred, pred_name=name, pred_trace=selected, diagnostics=diagnostics
        )
        assert result.feedback == base.feedback


@pytest.mark.parametrize("as_prediction", [False, True])
@pytest.mark.parametrize(
    ("code", "has_submit"),
    [
        ("SUBMIT(answer)", True),
        ("```python\nSUBMIT(answer)\n```", True),
        ('# SUBMIT(answer)\nprint("SUBMIT(answer)")', False),
    ],
)
def test_predictor_feedback_detects_submit_in_trace_code(as_prediction, code, has_submit):
    output = dspy.Prediction(code=code) if as_prediction else {"code": code}
    gold = dspy.Example(verifier={"type": "exact", "expected": "42"})
    result = eval_metrics.rlm_metric(
        gold,
        dspy.Prediction(answer="41"),
        pred_name="generate_action",
        pred_trace=[(None, {}, output)],
    )
    assert ("contains a SUBMIT call" in result.feedback) == has_submit


@pytest.mark.parametrize("submit", [False, True])
def test_native_gepa_reflection_records_keep_verifier_evidence(submit):
    from dspy.primitives.local_interpreter import LocalInterpreter
    from dspy.utils.dummies import DummyLM

    student = dspy.RLM("task -> answer", max_iters=1, interpreter_factory=LocalInterpreter)
    case = dspy.Example(task="Count the rows.", verifier={"type": "exact", "expected": "42"})
    case = case.with_inputs("task")
    feedback = {}

    def record(candidate, reflective_dataset, components_to_update, **_kwargs):
        feedback.update(
            {name: records[0]["Feedback"] for name, records in reflective_dataset.items()}
        )
        return {name: candidate[name] + " Check the count." for name in components_to_update}

    replies = (
        [{"plan": "Submit", "code": "SUBMIT('41')"}]
        if submit
        else [{"plan": "Inspect", "code": "print(41)"}, {"answer": "41"}]
    )
    with dspy.context(lm=DummyLM(replies * 8)):
        dspy.GEPA(
            metric=eval_metrics.rlm_metric,
            max_metric_calls=3,
            reflection_minibatch_size=1,
            num_threads=1,
            component_selector="all",
            instruction_proposer=record,
        ).compile(student, trainset=[case], valset=[case])

    assert "expected '42', got '41'" in feedback["generate_action"]
    if submit:
        assert "contains a SUBMIT call" in feedback["generate_action"]
        assert "extract" not in feedback
    else:
        assert "expected '42', got '41'" in feedback["extract"]
        assert "Extraction produced the final output" in feedback["extract"]


@pytest.mark.parametrize(
    ("selector", "nested"), [("default", True), ("action", False), ("action", True)]
)
def test_native_gepa_action_component_selection(selector, nested, caplog):
    from dspy.primitives.local_interpreter import LocalInterpreter
    from dspy.utils.dummies import DummyLM

    class WrappedRLM(dspy.Module):
        def __init__(self, rlm):
            super().__init__()
            self.inner = rlm

        def forward(self, task):
            return self.inner(task=task)

    rlm = dspy.RLM("task -> answer", max_iters=1, interpreter_factory=LocalInterpreter)
    student = WrappedRLM(rlm) if nested else rlm
    prefix = "inner." if nested else ""
    action = prefix + "generate_action"
    extract = prefix + "extract"
    case = dspy.Example(task="Count the rows.", verifier={"type": "exact", "expected": "42"})
    case = case.with_inputs("task")
    budget = 9
    progress = optimize.rlm_gepa._GepaProgress(None, None, budget)
    with dspy.context(lm=DummyLM([{"plan": "Submit", "code": "SUBMIT('41')"}] * budget)):
        compiled = optimize.rlm_gepa._compile_rlm_candidate(
            student,
            trainset=[case],
            valset=[case],
            metric=eval_metrics.rlm_metric,
            reflection_lm=DummyLM(
                [{"new_instruction": "Check the row count before submission."}] * budget
            ),
            num_threads=1,
            log_dir=None,
            seed=0,
            auto=None,
            budget=budget,
            experiment=optimize.rlm_cases.RlmExperiment(component_selector=selector),
            progress=progress,
        )

    attempts = [row for row in progress.reflection if row["event"] == "proposal_attempt"]
    proposed = [row for row in progress.reflection if row["event"] == "proposed"]
    assert attempts and proposed
    assert all(row["components"] == [action] for row in proposed)
    assert 1 < compiled.detailed_results.total_metric_calls <= budget
    if selector == "action":
        assert all(row["trace_counts"] == {action: 1} for row in attempts)
        assert not any(row["event"] == "no_proposal" for row in progress.reflection)
    else:
        assert f"No valid reflective examples found for {extract}" in caplog.text
        assert {
            "iteration": 2,
            "event": "no_proposal",
            "components": [extract],
            "trace_counts": {extract: 0},
        } in progress.reflection
        assert not any(row["iteration"] == 2 for row in attempts)


def test_gepa_proposal_start_handles_missing_and_matching_provisional_rows():
    progress = optimize.rlm_gepa._GepaProgress(None, None, 24)
    event = {
        "iteration": 1,
        "components": ["generate_action"],
        "reflective_dataset": {"generate_action": [object()]},
    }

    progress.on_proposal_start(event)
    assert progress.reflection == [
        {
            "iteration": 1,
            "event": "proposal_attempt",
            "components": ["generate_action"],
            "trace_counts": {"generate_action": 1},
        }
    ]

    progress.reflection[-1] = {"iteration": 2, "event": "no_proposal", "components": []}
    progress.on_proposal_start({**event, "iteration": 2})
    assert progress.reflection[-1]["event"] == "proposal_attempt"
    assert progress.reflection[-1]["iteration"] == 2


@pytest.mark.parametrize("variant", ["standard", "diagnostic", "guided"])
def test_native_gepa_terminal_action_format_feedback(settings, monkeypatch, variant):
    from dspy.primitives.local_interpreter import LocalInterpreter
    from dspy.teleprompt.gepa.gepa_utils import DspyAdapter
    from dspy.utils.dummies import DummyLM

    marker = "wrong action envelope"
    lm = DummyLM([{"unexpected": marker}] * 3)
    student = optimize.offline._OfflineWorkspaceProgram(settings, sub_lm=lm)
    case = dspy.Example(task="Count the rows.").with_inputs("task")
    action = "rlm.generate_action"
    extract = "rlm.extract"

    class InspectNativeAdapter:
        def __init__(self, *, metric, add_format_failure_as_feedback, **_kwargs):
            self.metric = metric
            self.include_format_failure = add_format_failure_as_feedback

        def compile(self, program, *, trainset, valset):
            adapter = DspyAdapter(
                student_module=program,
                metric_fn=self.metric,
                feedback_map={},
                num_threads=1,
                add_format_failure_as_feedback=self.include_format_failure,
            )
            candidate = {
                name: predictor.signature.instructions
                for name, predictor in program.named_predictors()
            }
            results = adapter.evaluate(trainset, candidate, capture_traces=True)
            assert results.scores == [0.0]
            assert len(results.trajectories) == 1
            if variant == "standard":
                with pytest.raises(Exception, match="No valid predictions found for any module"):
                    adapter.make_reflective_dataset(candidate, results, [action, extract])
            else:
                records = adapter.make_reflective_dataset(candidate, results, [action, extract])
                assert list(records) == [action]
                (record,) = records[action]
                assert marker in record["Generated Outputs"]
                assert "Your output failed to parse" in record["Feedback"]
                assert "<code>" in record["Feedback"]
            return program

    monkeypatch.setattr(dspy, "GEPA", InspectNativeAdapter)
    with dspy.context(
        lm=lm,
        adapter=optimize.offline._CorrectiveActionXMLAdapter(),
        interpreter_factory=LocalInterpreter,
    ):
        optimize.rlm_gepa._compile_rlm_candidate(
            student,
            trainset=[case],
            valset=[case],
            metric=eval_metrics.rlm_metric,
            reflection_lm=lm,
            num_threads=1,
            log_dir=None,
            seed=7,
            auto=None,
            budget=9,
            experiment=optimize.rlm_cases.RlmExperiment(mode="search", variant=variant),
            progress=optimize.rlm_gepa._GepaProgress(None, None, 9),
        )


def test_native_predictor_feedback_shares_one_judge_result(monkeypatch):
    calls = []

    def judge(*_args):
        calls.append(True)
        return 0.82, "Useful source and caveat."

    monkeypatch.setattr(eval_metrics, "_judge_rubric", judge)
    gold = dspy.Example(verifier={"type": "rubric"})
    pred = dspy.Prediction(
        answer="Checked evidence", telemetry={"root_actions": 3, "python_errors": 1}
    )
    base = eval_metrics.rlm_metric(gold, pred, objectives=True)
    action = eval_metrics.rlm_metric(
        gold, pred, pred_name="rlm.generate_action", pred_trace=[(None, {}, pred)], objectives=True
    )
    extract = eval_metrics.rlm_metric(
        gold, pred, pred_name="rlm.extract", pred_trace=[(None, {}, pred)], objectives=True
    )
    assert base.score == action.score == extract.score
    assert action.objective_scores == extract.objective_scores == base.objective_scores
    assert action.outcome is extract.outcome is base.outcome
    assert action.feedback.startswith(base.feedback)
    assert extract.feedback.startswith(base.feedback)
    assert "Python errors 1" in action.feedback
    assert "Extraction" in extract.feedback
    assert len(calls) == 1
    assert "_fleet_rlm_outcome" not in pred.toDict()


def test_rubric_rejects_an_extra_unsupported_citation_before_judging(monkeypatch):
    allowed = "https://example.test/ledger#p2"
    monkeypatch.setattr(eval_metrics, "_judge_rubric", lambda *_args: (1.0, "Verified."))
    gold = dspy.Example(
        verifier={"type": "rubric", "allowed_urls": [allowed], "required_urls": [allowed]}
    )
    credited = f"The ledger supports it [{allowed}]."
    assert eval_metrics.rlm_metric(gold, dspy.Prediction(answer=credited)).score == 1.0
    result = eval_metrics.rlm_metric(
        gold, dspy.Prediction(answer=credited + " See https://example.test/fabricated.")
    )
    assert result.score == 0.0
    assert "Unsupported citations" in result.feedback


def test_cli_refuses_primary_database_url_with_exit_code_2(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    dataset = _write_jsonl(
        tmp_path / "rlm.jsonl",
        [{"task": "t1", "answer": "a1"}, {"task": "t2", "answer": "a2"}],
    )
    called = False

    def unexpected(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("Optimizer must not run when DB guard rejects URL")

    monkeypatch.setattr(optimize.cli, "optimize_rlm", unexpected)
    code = optimize.cli.main(
        [
            "--target",
            "rlm",
            "--database-url",
            settings.database_url,
            "--dataset",
            str(dataset),
        ],
        settings=settings,
    )
    assert code == 2
    assert not called
    assert "Refusing to run optimization" in capsys.readouterr().err


def test_metrics_cover_exact_partial_and_decision_cases() -> None:
    gold_rlm = dspy.Example(answer="42 rows total")
    exact = eval_metrics.rlm_metric(gold_rlm, dspy.Prediction(answer="  42   ROWS total "))
    partial = eval_metrics.rlm_metric(gold_rlm, dspy.Prediction(answer="42 rows"))
    empty = eval_metrics.rlm_metric(gold_rlm, dspy.Prediction(answer=""))
    assert exact.score == 1.0
    assert 0.5 < partial.score < 1.0
    assert empty.score == 0.0

    gold = dspy.Example(
        expected_skills=["data-analysis", "charts"],
        pinned_skills=["data-analysis"],
        forbidden_skills=["web-research"],
    )
    assert eval_metrics.skill_metric(gold, dspy.Prediction(selected_skills=["charts"])) == 1.0
    assert eval_metrics.skill_metric(gold, dspy.Prediction(selected_skills=[])) == 2 / 3
    assert (
        eval_metrics.skill_metric(gold, dspy.Prediction(selected_skills=["charts", "web-research"]))
        == 0.0
    )
    empty = dspy.Example(expected_skills=[], pinned_skills=[], forbidden_skills=[])
    assert eval_metrics.skill_metric(empty, dspy.Prediction(selected_skills=[])) == 1.0
    assert eval_metrics.skill_metric(empty, dspy.Prediction(selected_skills=["charts"])) == 0.0


@pytest.mark.parametrize(
    "expected_save, predicted_save, action, scope, score",
    [
        (True, True, "insert", "global", 1.0),
        (True, True, "update", "session", 0.4),
        (True, True, "insert", "session", 0.7),
        (True, True, "skip", "global", 0.0),
        (False, True, "insert", "session", 0.0),
        (False, False, "insert", "session", 1.0),
    ],
)
def test_memory_decision_score(expected_save, predicted_save, action, scope, score):
    gold = dspy.Example(
        worth_saving=expected_save,
        action="insert" if expected_save else "skip",
        scope="global" if expected_save else "session",
    )
    pred = SimpleNamespace(
        worth_saving=SimpleNamespace(value=predicted_save),
        action=SimpleNamespace(value=action),
        scope=SimpleNamespace(value=scope),
    )
    assert eval_metrics.memory_metric(gold, pred) == score


def test_split_train_val_holdout_properties_and_validation() -> None:
    examples = [
        dspy.Example(task=f"Task {index}", answer=f"Ans {index}").with_inputs("task")
        for index in range(10)
    ]

    train_a, val_a, holdout_a = opt_datasets.split_train_val_holdout(examples, seed=42)
    train_b, val_b, holdout_b = opt_datasets.split_train_val_holdout(examples, seed=42)
    assert (len(train_a), len(val_a), len(holdout_a)) == (6, 2, 2)
    assert [ex.task for ex in train_a] == [ex.task for ex in train_b]
    assert [ex.task for ex in val_a] == [ex.task for ex in val_b]
    assert [ex.task for ex in holdout_a] == [ex.task for ex in holdout_b]

    train_tasks = {ex.task for ex in train_a}
    val_tasks = {ex.task for ex in val_a}
    holdout_tasks = {ex.task for ex in holdout_a}
    assert train_tasks.isdisjoint(val_tasks)
    assert train_tasks.isdisjoint(holdout_tasks)
    assert val_tasks.isdisjoint(holdout_tasks)
    assert train_tasks | val_tasks | holdout_tasks == {ex.task for ex in examples}

    # Minimum dataset size of 3 always yields three non-empty disjoint partitions.
    for ratios in ((0.6, 0.2), (0.9, 0.05), (0.05, 0.9)):
        tr, va, ho = opt_datasets.split_train_val_holdout(
            examples[:3], train_ratio=ratios[0], val_ratio=ratios[1], seed=0
        )
        assert (len(tr), len(va), len(ho)) == (1, 1, 1)
        assert len({tr[0].task, va[0].task, ho[0].task}) == 3

    for bad_len in (0, 1, 2):
        with pytest.raises(ValueError, match="At least 3 examples"):
            opt_datasets.split_train_val_holdout(examples[:bad_len])

    for bad_train, bad_val in (
        (0.0, 0.2),
        (-0.1, 0.2),
        (0.6, 0.0),
        (0.6, -0.1),
        (0.6, 0.4),
        (0.7, 0.3),
        (0.8, 0.3),
        (1.0, 0.1),
    ):
        with pytest.raises(ValueError, match="must be positive and sum to strictly less than 1"):
            opt_datasets.split_train_val_holdout(examples, train_ratio=bad_train, val_ratio=bad_val)
    for bad_train, bad_val in ((float("nan"), 0.2), (0.6, float("inf"))):
        with pytest.raises(ValueError, match="must be finite numbers"):
            opt_datasets.split_train_val_holdout(examples, train_ratio=bad_train, val_ratio=bad_val)


def test_optimize_rlm_holdout_gate_force_flex_and_mlflow(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dataset = _write_jsonl(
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
            if isinstance(compiled, dspy.Flex):
                compiled._module_src = f"{compiled.module_src}\n# optimized"
            for predictor in compiled.predictors():
                predictor.lm = dspy.LM("openai/gpt-4o-mini", api_key="secret")
                sig = getattr(predictor, "signature", None)
                if sig is not None:
                    predictor.signature = sig.with_instructions(
                        f"{sig.instructions or ''}\nOptimized instruction variant."
                    )
            return compiled

    scores = iter([60.0, 55.0, 60.0, 80.0, 60.0, 50.0, 40.0, 75.0, 50.0, 100.0])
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
            return _holdout_at_score(self.kwargs["devset"], score)

    def forbid_daytona(*_args, **_kwargs):
        raise AssertionError("Daytona must not be initialized for local_interpreter or flex runs")

    autolog_calls: list[dict] = []
    logged_params: list[dict] = []
    logged_artifacts: list[str] = []
    monkeypatch.setattr(dspy, "GEPA", FakeGEPA)
    monkeypatch.setattr(dspy, "Evaluate", FakeEvaluate)
    monkeypatch.setattr(
        llm_registry, "settings_lm", lambda _s, name: dspy.LM(name, api_key="offline")
    )
    monkeypatch.setattr(interpreter, "make_daytona_client", forbid_daytona)
    monkeypatch.setattr(interpreter, "ephemeral_sandbox", forbid_daytona)
    monkeypatch.setattr(mlflow, "set_tracking_uri", lambda _uri: None)
    monkeypatch.setattr(mlflow, "set_experiment", lambda _exp: None)
    monkeypatch.setattr(
        mlflow,
        "start_run",
        lambda **_kwargs: nullcontext(),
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

    # 1. Regression without --force does not save
    rejected_path = tmp_path / "rejected.json"
    rejected = optimize.rlm_search.optimize_rlm(
        settings,
        database_url=_BRANCH_URL,
        dataset=dataset,
        output_path=rejected_path,
        local_interpreter=True,
        experiment=optimize.rlm_cases.RlmExperiment(component_selector="action"),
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
    improved = optimize.rlm_search.optimize_rlm(
        mlflow_settings,
        database_url=_BRANCH_URL,
        dataset=dataset,
        output_path=improved_path,
        local_interpreter=True,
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
    assert logged_params[0]["program_kind"] == "rlm"
    assert logged_params[0]["auto"] == "budget"
    assert logged_params[0]["max_metric_calls"] == optimize.common.DEFAULT_MAX_METRIC_CALLS
    assert logged_params[0]["holdout_repeats"] == optimize.common.DEFAULT_HOLDOUT_REPEATS
    assert logged_params[0]["disable_cache"] is True
    assert logged_params[0]["train_size"] == 6
    assert logged_params[0]["val_size"] == 2
    assert logged_params[0]["holdout_size"] == 2
    assert logged_params[0]["local_interpreter"] is True
    assert logged_params[0]["force"] is False
    assert str(improved_path) in logged_artifacts
    assert any(Path(path).name == "report.json" for path in logged_artifacts)

    # 3. Regression with --force saves anyway
    forced_path = tmp_path / "forced.json"
    forced = optimize.rlm_search.optimize_rlm(
        settings,
        database_url=_BRANCH_URL,
        dataset=dataset,
        output_path=forced_path,
        force=True,
        local_interpreter=True,
    )
    assert forced.saved is True
    assert forced_path.exists()

    # 4. Flex program compiles dspy.Flex and skips Daytona even without local_interpreter
    flex_path = tmp_path / "flex.json"
    flex_result = optimize.rlm_search.optimize_rlm(
        settings,
        database_url=_BRANCH_URL,
        dataset=dataset,
        output_path=flex_path,
        program_kind="flex",
    )
    assert flex_result.saved is True
    assert (flex_result.train_size, flex_result.val_size, flex_result.holdout_size) == (6, 2, 2)
    assert isinstance(instances[-1].compile_calls[0]["student"], dspy.Flex)

    incomplete = optimize.rlm_search.optimize_rlm(
        settings,
        database_url=_BRANCH_URL,
        dataset=dataset,
        output_path=tmp_path / "incomplete.json",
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

    dataset = _write_jsonl(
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
    model = llm_registry.settings_lm
    monkeypatch.setattr(
        llm_registry,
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
    monkeypatch.setattr(optimize.offline._OfflineWorkspaceProgram, "forward", forward)

    def run(output, incumbent=None):
        return optimize.rlm_search.optimize_rlm(
            configured,
            database_url=_BRANCH_URL,
            dataset=dataset,
            output_path=output,
            judge_lm="judge",
            local_interpreter=True,
            holdout_repeats=2,
            num_threads=1,
            incumbent=incumbent,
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
    promoted = RlmIncumbent.model_validate_json(admitted.model_dump_json())
    second = run(tmp_path / "second.json", incumbent=promoted)
    assert second.saved
    assert second.baseline_score == 80 and second.optimized_score == 100
    assert second.report["rlm_incumbent"] == promoted.identity.model_dump(mode="json")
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
    dataset = _write_jsonl(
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
            return _revised_candidate(student, "Refined.")

    class FakeEvaluate:
        def __init__(self, **kwargs):
            self.devset = kwargs["devset"]
            recorded.append({"holdout": {ex.task for ex in self.devset}})
            self.calls = 0

        def __call__(self, _program):
            self.calls += 1
            return _holdout_at_score(self.devset, 50.0 if self.calls == 1 else 70.0)

    monkeypatch.setattr(dspy, "GEPA", FakeGEPA)
    monkeypatch.setattr(dspy, "Evaluate", FakeEvaluate)
    monkeypatch.setattr(
        llm_registry, "settings_lm", lambda _s, name: dspy.LM(name, api_key="offline")
    )

    for name, ratios, expected in (
        ("default", {}, (6, 2, 2)),
        ("override", {"train_ratio": 0.7}, None),
        ("custom", {"train_ratio": 0.5, "val_ratio": 0.3}, (5, 3, 2)),
    ):
        result = optimize.rlm_search.optimize_rlm(
            settings,
            database_url=_BRANCH_URL,
            dataset=dataset,
            output_path=tmp_path / f"{name}.json",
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


def test_optimize_rlm_ephemeral_daytona_sandbox_and_cleanup_on_errors(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    dataset = _write_jsonl(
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
            return _holdout_at_score(self.devset, 40.0 if self.calls == 1 else 80.0)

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
            return _revised_candidate(student, "Optimized for Daytona.")

    monkeypatch.setattr(dspy, "GEPA", FakeGEPA)
    monkeypatch.setattr(dspy, "Evaluate", FakeEvaluate)
    monkeypatch.setattr(
        llm_registry, "settings_lm", lambda _s, name: dspy.LM(name, api_key="offline")
    )
    monkeypatch.setattr(interpreter, "make_daytona_client", make_fake_daytona)
    monkeypatch.setattr(interpreter, "ephemeral_sandbox", fake_ephemeral_sandbox)
    monkeypatch.setattr(interpreter, "make_interpreter_factory", fake_make_interpreter_factory)

    # 1. Success path: default pool creates 2 sandboxes, binds factory, and tears all down
    output_path = tmp_path / "ephemeral_ok.json"
    result = optimize.rlm_search.optimize_rlm(
        settings,
        database_url=_BRANCH_URL,
        dataset=dataset,
        output_path=output_path,
        holdout_repeats=1,
    )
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
            optimize.rlm_search.optimize_rlm(
                settings,
                database_url=_BRANCH_URL,
                dataset=dataset,
                output_path=tmp_path / f"ephemeral_{stage}_fail.json",
                holdout_repeats=1,
            )
        event = events[index]
        assert event["client_entered"] and event["client_exited"]
        assert event["sandboxes_created"] == event["sandboxes_deleted"] == 2
        assert event["loop"].is_closed()
        assert dspy.settings.interpreter_factory is None

    # 4. CLI default (--target rlm --program rlm) uses ephemeral Daytona pool
    fail_mode["where"] = None
    cli_output = tmp_path / "ephemeral_cli.json"
    exit_code = optimize.cli.main(
        [
            "--target",
            "rlm",
            "--program",
            "rlm",
            "--database-url",
            _BRANCH_URL,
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


def test_cli_local_interpreter_skips_daytona_and_reports_val_size(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    dataset = _write_jsonl(
        tmp_path / "rlm.jsonl",
        [{"task": f"Task {index}", "answer": f"Ans {index}"} for index in range(10)],
    )
    seen_factories: list[object] = []

    class FakeEvaluate:
        def __init__(self, *, devset, **_kwargs):
            self.devset = devset
            self.calls = 0

        def __call__(self, _program):
            self.calls += 1
            seen_factories.append(dspy.settings.interpreter_factory)
            return _holdout_at_score(self.devset, 45.0 if self.calls == 1 else 75.0)

    class FakeGEPA:
        def __init__(self, **kwargs):
            assert callable(kwargs["component_selector"])

        def compile(self, student, *, trainset, valset):
            seen_factories.append(dspy.settings.interpreter_factory)
            return _revised_candidate(student, "Local CLI variant.")

    def forbid_daytona(*_args, **_kwargs):
        raise AssertionError("--local-interpreter must skip Daytona client and sandbox creation")

    monkeypatch.setattr(dspy, "GEPA", FakeGEPA)
    monkeypatch.setattr(dspy, "Evaluate", FakeEvaluate)
    monkeypatch.setattr(
        llm_registry, "settings_lm", lambda _s, name: dspy.LM(name, api_key="offline")
    )
    monkeypatch.setattr(interpreter, "make_daytona_client", forbid_daytona)
    monkeypatch.setattr(interpreter, "ephemeral_sandbox", forbid_daytona)

    output_path = tmp_path / "cli_local.json"
    exit_code = optimize.cli.main(
        [
            "--target",
            "rlm",
            "--database-url",
            _BRANCH_URL,
            "--dataset",
            str(dataset),
            "--output",
            str(output_path),
            "--local-interpreter",
            "--gepa-component-selector",
            "action",
        ],
        settings=settings,
    )
    assert exit_code == 0
    assert output_path.is_file()
    assert seen_factories == [None, None, None]
    stdout = capsys.readouterr().out
    assert "[rlm] train=6 val=2 holdout=2" in stdout


def _fake_branch_db(monkeypatch: pytest.MonkeyPatch, runs: list) -> list[bool]:
    disposed: list[bool] = []

    class FakeSession:
        async def scalars(self, _query):
            return SimpleNamespace(all=lambda: runs)

    @asynccontextmanager
    async def fake_sessionmaker():
        yield FakeSession()

    class FakeEngine:
        async def dispose(self):
            disposed.append(True)

    monkeypatch.setattr(db, "create_db", lambda _s: (FakeEngine(), fake_sessionmaker))
    return disposed


def _file_tree(files) -> dict:
    return {"type": "data-file-tree", "id": "r:file-tree", "data": {"files": files}}


def _run(**fields: object) -> SimpleNamespace:
    """A historical root run row, outside any project unless the test says otherwise."""
    return SimpleNamespace(**{"project_inputs": None, "project_policy": None, **fields})


async def test_load_rlm_examples_from_db_skips_runs_without_replayable_inputs(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs = [
        _run(
            id="text",
            prompt="Quick math",
            answer="4",
            ui_parts=[
                _file_tree([]),
                {
                    "type": "data-run-activity",
                    "data": dict(kind="project_catalog", preview=True, status="completed", count=0),
                },
            ],
            project_policy={"instructions": "Answer in euros.", "version": 2},
        ),
        *[
            _run(
                id=kind,
                prompt="What was it?",
                answer="30",
                project_inputs=[],
                project_policy={"version": 1},
                ui_parts=[
                    _file_tree([]),
                    {"type": "data-run-activity", "data": {"kind": kind, "memories": 1}},
                ],
            )
            for kind in (
                "project_search",
                "project_catalog",
                "project_excerpt",
                "memory",
                "omitted",
            )
        ],
        _run(
            id="reviewed-skill",
            prompt="Apply the approved method",
            answer="30",
            project_policy={"version": 1},
            ui_parts=[
                _file_tree([]),
                {"type": "data-skills", "data": {"skills": [{"name": "audit"}]}},
            ],
        ),
        # Project files are read by revision at admission; replay cannot restore those bytes.
        _run(
            id="project",
            prompt="Total the ledger",
            answer="30",
            ui_parts=[_file_tree([])],
            project_inputs=[{"file_id": "v1", "path": "sources/ledger.csv", "revision": 1}],
        ),
        # Input A was uploaded, B overwrote it during the turn and C was generated. The
        # final tree describes B/C, never A, so the run cannot be replayed honestly.
        _run(
            id="files",
            prompt="Summarize sales.csv",
            answer="Total is 42",
            ui_parts=[
                _file_tree(
                    [
                        {"path": "files/sales.csv", "kind": "artifact", "sha256": "b" * 64},
                        {"path": "files/chart.png", "kind": "artifact", "sha256": "c" * 64},
                    ]
                )
            ],
        ),
        _run(id="legacy", prompt="Old turn", answer="ok", ui_parts=[]),
        _run(
            id="broken",
            prompt="Broken tree",
            answer="ok",
            ui_parts=[{"type": "data-file-tree", "id": "r:file-tree", "data": {"files": None}}],
        ),
    ]
    disposed = _fake_branch_db(monkeypatch, runs)
    examples, skipped = await optimize.datasets.load_rlm_examples_from_db(
        _BRANCH_URL, settings, limit=10
    )
    assert disposed == [True]
    assert [example.case_id for example in examples] == ["db-run-text"]
    assert examples[0].task == "Quick math"
    assert examples[0].answer == "4"
    assert examples[0].files_manifest == []
    assert examples[0].project_instructions == "Answer in euros."
    assert skipped == {
        "malformed_file_provenance": 1,
        "missing_file_provenance": 1,
        "project_context": 6,
        "project_files": 1,
        "workspace_files": 1,
    }


def test_historical_rlm_runs_without_replayable_cases_fail_before_rollout(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs = [
        _run(id="files", prompt="Read a.txt", answer="A", ui_parts=[_file_tree([{"path": "a"}])]),
        _run(id="legacy", prompt="Old turn", answer="ok", ui_parts=[]),
    ]
    _fake_branch_db(monkeypatch, runs)
    with pytest.raises(ValueError, match="No replayable historical RLM runs") as raised:
        optimize.rlm_search._experiment_examples(settings, None, _BRANCH_URL, False, 10)
    message = str(raised.value)
    assert "All 2 candidate runs were skipped" in message
    assert "workspace files whose original bytes are not recorded" in message
    assert "--dataset" in message


class _FakeSkillLM(BaseLM):
    supports_decision_requests = True

    def __init__(self, registry, route):
        super().__init__(model="typesafe:jev-1.14.0", cache=True)
        self.names = {skills._field_name(skill): skill.name for skill in registry.skills}
        self.route = route

    def __call__(self, request, **kwargs):
        task = json.loads(request.messages[0].parts[0].value["inputs"]["task"])
        answers = {
            field: {"noul": self.route(task, self.names[field])}
            for field in request.config.extensions["questions"]
        }
        return SimpleNamespace(provider_data={"typesafe": {"answers": answers}})


def test_optimize_skills_reanchor_and_cli_reminder(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.setattr(optimize.reanchor, "_fetch_jev_metadata", lambda *args, **kwargs: {})
    dataset = _write_jsonl(
        tmp_path / "skills.jsonl",
        [
            {"task": "Summarize CSV columns", "expected_skill": "@data-analysis"},
            {"task": "Plot revenue chart", "expected_skill": "charts"},
            {"task": "Say hello", "expected_skill": None},
            {"task": "Group CSV rows", "expected_skill": "data-analysis"},
        ],
    )
    captured: dict = {}
    registry = skills.SkillRegistry.load(settings.skills_dir)
    lm = _FakeSkillLM(registry, lambda state, name: 0.1)

    class FakeReAnchor:
        def __init__(self, metric, **kwargs):
            captured["metric"] = metric
            self.report = {"val_score_before": 0.5, "val_score": 1.0}

        def compile(self, student, *, trainset, valset=None):
            captured["student"] = student
            captured["trainset"] = trainset
            captured["valset"] = valset
            compiled = student.deepcopy()
            compiled.batches[0].fields[skills._field_name(registry.skills[0])]["threshold"] = 0.65
            return compiled

    monkeypatch.setattr(optimize.reanchor, "ReAnchor", FakeReAnchor)
    monkeypatch.setattr(dspy, "LM", lambda _model: lm)
    output_path = tmp_path / "skill_selector.json"
    assert (
        optimize.cli.main(
            [
                "--target",
                "skills",
                "--database-url",
                _BRANCH_URL,
                "--dataset",
                str(dataset),
                "--output",
                str(output_path),
            ],
            settings=settings,
        )
        == 0
    )
    assert captured["metric"] is eval_metrics.skill_metric
    assert isinstance(captured["student"], skills.SkillRouter)
    assert len(captured["trainset"]) == 3 and len(captured["valset"]) == 1
    state = skills.read_skill_calibration(output_path)
    assert state.version == 2 and state.thresholds["charts"].threshold == 0.65
    assert state.decision_model == lm.model
    assert "FLEET_DECISION_MODEL" in capsys.readouterr().out


def test_optimize_single_skill_real_reanchor(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(optimize.reanchor, "_fetch_jev_metadata", lambda *args, **kwargs: {})
    single_skills_dir = tmp_path / "single-skills"
    skill_dir = single_skills_dir / "data-analysis"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: data-analysis\ndescription: Analyze CSV\n---\nInspect CSV.\n"
    )
    single_settings = settings.model_copy(update={"skills_dir": single_skills_dir})
    registry = skills.SkillRegistry.load(single_skills_dir)
    lm = _FakeSkillLM(
        registry, lambda state, name: 0.66 if state["current_request"].startswith("csv") else 0.55
    )
    dataset = _write_jsonl(
        tmp_path / "single-skills.jsonl",
        [
            {
                "task": f"{label}-{index}",
                "expected_skill": "data-analysis" if label == "csv" else None,
                "split": "train" if index < 6 else "holdout",
            }
            for label in ("csv", "chat")
            for index in range(1, 7)
        ],
    )
    monkeypatch.setattr(dspy, "LM", lambda _model: lm)
    output_path = tmp_path / "single_skill_selector.json"
    result = optimize.reanchor.optimize_skills(
        single_settings,
        database_url=_BRANCH_URL,
        dataset=dataset,
        output_path=output_path,
        seed=0,
        require_cache=False,
    )
    assert result.saved and result.optimized_score == 1.0
    calibration = skills.read_skill_calibration(output_path)
    assert 0.55 < calibration.thresholds["data-analysis"].threshold <= 0.66
    runtime = single_settings.model_copy(update={"skill_selector_path": output_path})
    assert (
        skills.select_skills(runtime, registry, "csv-6", decision_lm=lm).active_skills
        == registry.skills
    )
    assert not skills.select_skills(runtime, registry, "chat-6", decision_lm=lm).active_skills
    different_model = lm.copy(model="typesafe:jev-1.13.0")
    selection = skills.select_skills(runtime, registry, "chat-6", decision_lm=different_model)
    assert selection.automatic_available and [s.name for s in selection.active_skills] == [
        "data-analysis"
    ]


def test_resolved_reanchor_model_preserves_provider_prefixes() -> None:
    resolve = optimize.reanchor._resolved_reanchor_model
    assert (
        resolve("openai-chat:gateway-model", {"resolved_model": "gateway-model-2026"})
        == "openai-chat:gateway-model-2026"
    )
    assert (
        resolve("typesafe:jev-latest", {"resolved_model": "typesafe/jev-1.14.0"})
        == "typesafe:jev-1.14.0"
    )
    assert (
        resolve(
            "typesafe:jev-latest",
            {"resolved_model": "jev-1.14.0"},
            dialect="typesafe",
            api_mode="auto",
        )
        == "typesafe:jev-1.14.0"
    )
    assert (
        resolve(
            "openai/gpt-4o-mini",
            {"resolved_model": "gpt-4o-mini-2024-07-18"},
            dialect="openai_compatible",
            api_mode="chat",
        )
        == "openai-chat:gpt-4o-mini-2024-07-18"
    )


def test_optimize_rlm_validates_zero_and_large_valset_budgets(
    settings: Settings, tmp_path: Path
) -> None:
    dataset = _write_jsonl(
        tmp_path / "rlm_budget.jsonl",
        [
            {"task": f"Q{i}", "answer": str(i), "verifier": {"type": "exact"}, "split": split}
            for split, count in (("train", 1), ("val", 2), ("holdout", 1))
            for i in range(count)
        ],
    )
    with pytest.raises(ValueError, match="max_metric_calls must be at least 2"):
        optimize.rlm_search.optimize_rlm(
            settings,
            database_url=_BRANCH_URL,
            dataset=dataset,
            output_path=tmp_path / "zero.json",
            local_interpreter=True,
            max_metric_calls=0,
        )
    large_val_dataset = _write_jsonl(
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
        optimize.rlm_search.optimize_rlm(
            settings,
            database_url=_BRANCH_URL,
            dataset=large_val_dataset,
            output_path=tmp_path / "large.json",
            local_interpreter=True,
        )


def test_optimize_memory_reanchor_and_cli_reminder(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    dataset = _write_jsonl(
        tmp_path / "memory.jsonl",
        [
            {
                "turn_exchange": {"task": "Use UTC timestamps", "answer": "Noted."},
                "should_save": True,
                "action": "insert",
                "scope": "global",
            },
            {
                "task": "Update batch size preference",
                "answer": "Set to 64.",
                "worth_saving": True,
                "action": "update",
                "scope": "session",
            },
            {
                "task": "What is 2+2?",
                "answer": "4",
                "should_save": False,
                "action": "skip",
                "scope": "session",
            },
        ],
    )
    captured: dict = {}

    class FakeReAnchor:
        def __init__(self, metric, **kwargs):
            captured["metric"] = metric
            self.report = {
                "train_score_before": 0.6,
                "train_score": 0.95,
                "val_score_before": 0.5,
                "val_score": 1.0,
                "fitted": {"worth_saving": {"threshold": 0.82}},
            }

        def compile(self, student, *, trainset, valset=None):
            captured["student"] = student
            captured["trainset"] = trainset
            captured["valset"] = valset
            compiled = student.deepcopy()
            compiled.fields = {"worth_saving": {"threshold": 0.82}}
            return compiled

    monkeypatch.setattr(optimize.reanchor, "ReAnchor", FakeReAnchor)
    monkeypatch.setattr(dspy, "LM", MagicMock(return_value="dummy-jev"))
    output_path = tmp_path / "memory_gate.json"
    exit_code = optimize.cli.main(
        [
            "--target",
            "memory",
            "--database-url",
            _BRANCH_URL,
            "--dataset",
            str(dataset),
            "--output",
            str(output_path),
        ],
        settings=settings,
    )
    assert exit_code == 0
    assert captured["metric"] is eval_metrics.memory_metric
    assert isinstance(captured["student"], dspy.Predict)
    assert captured["student"].signature is memories_api.MemoryGate
    assert output_path.is_file()

    reloaded = dspy.Predict(memories_api.MemoryGate)
    reloaded.load(output_path)
    assert reloaded.fields["worth_saving"]["threshold"] == 0.82

    stdout = capsys.readouterr().out
    assert "FLEET_DECISION_MODEL" in stdout
    assert "typesafe:jev-latest" in stdout


def test_optimize_production_skill_catalog_with_reanchor(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(optimize.reanchor, "_fetch_jev_metadata", lambda *args, **kwargs: {})
    prod_skills_dir = Path(__file__).resolve().parents[1] / "skills"
    registry = skills.SkillRegistry.load(prod_skills_dir)
    skill_names = tuple(skill.name for skill in registry.skills)
    assert skill_names == (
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

    rows = [
        {
            "task": f"{name} {index}",
            "expected_skill": name if name in skill_names else None,
            "split": "train" if index < 6 else "holdout",
        }
        for name in (*skill_names, "smalltalk")
        for index in range(1, 7)
    ]
    dataset = _write_jsonl(tmp_path / "bundled-skills.jsonl", rows)
    out = tmp_path / "skill_selector.json"
    prod_settings = settings.model_copy(
        update={"skills_dir": prod_skills_dir, "tavily_api_key": SecretStr("offline")}
    )
    lm = _FakeSkillLM(
        registry,
        lambda state, name: 0.65 if state["current_request"].split()[0] == name else 0.53,
    )
    monkeypatch.setattr(dspy, "LM", lambda _model: lm)
    result = optimize.reanchor.optimize_skills(
        prod_settings,
        database_url=_BRANCH_URL,
        dataset=dataset,
        output_path=out,
        seed=0,
        require_cache=False,
    )
    state = skills.read_skill_calibration(out)
    assert result.saved
    assert set(state.thresholds) == set(skill_names)
    assert result.report["diagnostics_after"]["required_skill_recall"] == 1.0
    runtime = prod_settings.model_copy(update={"skill_selector_path": out})
    selected = skills.select_skills(runtime, registry, "smalltalk 6", decision_lm=lm)
    assert not selected.active_skills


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
    deltas, regressions = eval_qualification.rlm_case_report(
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


def test_seeded_split_order_with_uneven_lineages_and_singleton_strata() -> None:
    examples = [
        dspy.Example(task=str(index), lineage=lineage, bucket=bucket)
        for index, (lineage, bucket) in enumerate(
            [
                ("one", "a"),
                ("two", "a"),
                ("one", "a"),
                ("three", "a"),
                ("four", "b"),
                ("five", "c"),
                (None, "d"),
                ("five", "c"),
                (None, "a"),
            ]
        )
    ]
    train, holdout = opt_datasets.split_examples(examples, seed=7)
    assert [ex.task for ex in train] == list("685702")
    assert [ex.task for ex in holdout] == list("413")
    train, holdout = opt_datasets.split_examples(
        examples, seed=7, stratify_key=lambda ex: ex.bucket
    )
    assert [ex.task for ex in train] == list("810257")
    assert [ex.task for ex in holdout] == list("346")
    parts = opt_datasets.split_train_val_holdout(examples, seed=7)
    assert [[ex.task for ex in part] for part in parts] == [list("60213"), list("84"), list("57")]


def test_lineage_disjoint_and_explicit_splits(tmp_path: Path, settings: Settings) -> None:
    # 1. Explicit splits preserve frozen disjoint partitions.
    explicit_2way = [
        dspy.Example(task=f"t{i}", lineage=f"lin-{i // 2}", split="train" if i < 4 else "holdout")
        for i in range(6)
    ]
    train2, holdout2 = opt_datasets.split_examples(explicit_2way, seed=99)
    assert [ex.task for ex in train2] == ["t0", "t1", "t2", "t3"]
    assert [ex.task for ex in holdout2] == ["t4", "t5"]

    explicit_3way = [
        dspy.Example(
            task=f"r{i}",
            answer=f"a{i}",
            lineage=f"fam-{i}",
            split=("train" if i < 3 else "val" if i < 5 else "holdout"),
        )
        for i in range(7)
    ]
    tr3, va3, ho3 = opt_datasets.split_train_val_holdout(explicit_3way, seed=123)
    assert [ex.task for ex in tr3] == ["r0", "r1", "r2"]
    assert [ex.task for ex in va3] == ["r3", "r4"]
    assert [ex.task for ex in ho3] == ["r5", "r6"]

    # Partial explicit splits are rejected.
    with pytest.raises(ValueError, match="Either all examples or no examples"):
        opt_datasets.split_examples(
            [dspy.Example(task="a", split="train"), dspy.Example(task="b", split=None)]
        )

    # Lineage leaking across explicit splits is rejected.
    with pytest.raises(ValueError, match="leaks across multiple dataset splits"):
        opt_datasets.split_examples(
            [
                dspy.Example(task="a", lineage="shared", split="train"),
                dspy.Example(task="b", lineage="shared", split="holdout"),
            ]
        )

    # 2. Auto lineage-grouped 2-way and 3-way splits guarantee zero lineage overlap.
    lineage_examples = [
        dspy.Example(task=f"ex-{fam}-{idx}", answer="ok", lineage=f"fam-{fam}")
        for fam in range(6)
        for idx in range(3)
    ]
    tr_lin, ho_lin = opt_datasets.split_examples(lineage_examples, train_ratio=0.7, seed=7)
    assert {ex.lineage for ex in tr_lin}.isdisjoint({ex.lineage for ex in ho_lin})
    assert len(tr_lin) + len(ho_lin) == len(lineage_examples)

    tr_l3, va_l3, ho_l3 = opt_datasets.split_train_val_holdout(
        lineage_examples, train_ratio=0.5, val_ratio=0.25, seed=7
    )
    sets3 = [{ex.lineage for ex in part} for part in (tr_l3, va_l3, ho_l3)]
    assert sets3[0].isdisjoint(sets3[1])
    assert sets3[0].isdisjoint(sets3[2])
    assert sets3[1].isdisjoint(sets3[2])
    assert len(tr_l3) + len(va_l3) + len(ho_l3) == len(lineage_examples)

    # Fewer distinct lineages than required splits raises ValueError.
    with pytest.raises(ValueError, match="At least 3 distinct lineages"):
        opt_datasets.split_train_val_holdout(
            [
                dspy.Example(task="a", answer="1", lineage="only-a"),
                dspy.Example(task="b", answer="2", lineage="only-a"),
                dspy.Example(task="c", answer="3", lineage="only-b"),
            ]
        )


def test_skills_dataset_multiturn_secondary_and_unavailable_guard(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prod_skills_dir = Path(__file__).resolve().parents[1] / "skills"
    no_tavily_settings = settings.model_copy(
        update={"skills_dir": prod_skills_dir, "tavily_api_key": None}
    )
    with_tavily_settings = settings.model_copy(
        update={"skills_dir": prod_skills_dir, "tavily_api_key": SecretStr("offline-tavily")}
    )

    dataset = _write_jsonl(
        tmp_path / "skills_web.jsonl",
        [
            {
                "task": "who won in Georgia?",
                "prior_turns": [
                    {
                        "user": "Look up the 2024 presidential election results.",
                        "assistant": "Found national totals.",
                    }
                ],
                "expected_skill": "web-research",
                "needs_skill": True,
                "secondary_skills": ["data-analysis"],
                "lineage": "followup-election",
                "split": "train",
            },
            {
                "task": "hello there",
                "project": True,
                "expected_skill": None,
                "needs_skill": False,
                "lineage": "greeting",
                "split": "holdout",
            },
        ],
    )

    # Missing TAVILY_API_KEY rejects dataset requiring web-research with actionable message.
    with pytest.raises(ValueError, match="TAVILY_API_KEY"):
        optimize.reanchor.optimize_skills(
            no_tavily_settings,
            database_url=_BRANCH_URL,
            dataset=dataset,
            output_path=tmp_path / "unused.json",
            require_cache=False,
        )

    registry = skills.SkillRegistry.load(prod_skills_dir, fallback_to_bundled=True)
    loaded = optimize.datasets.load_skills_dataset(dataset, registry, settings=with_tavily_settings)
    expected_wire = skills.format_selector_task(
        "who won in Georgia?",
        [
            {
                "user": "Look up the 2024 presidential election results.",
                "assistant": "Found national totals.",
            }
        ],
    )
    assert loaded[0].task == expected_wire
    assert loaded[0].is_multi_turn is True
    assert loaded[0].secondary_skills == ["data-analysis"]
    assert loaded[0].lineage == "followup-election"
    assert loaded[0].split == "train"
    assert loaded[1].task == skills.format_selector_task("hello there", project=True)
    assert loaded[1].is_multi_turn is False

    # The supervisor's installed-skill snapshot is included by optimize_skills.
    snapshot = tmp_path / "installed_skills.json"
    snapshot.write_text(
        json.dumps(
            ["---\nname: custom-audit\ndescription: Custom installed audit rules\n---\nAudit.\n"]
        ),
        encoding="utf-8",
    )
    # A stale legacy directory is ignored by workers.
    legacy = settings.skills_dir / ".installed"
    legacy.mkdir(parents=True, exist_ok=True)
    (legacy / "legacy.md").write_text(
        "---\nname: legacy\ndescription: Old local install\n---\nIgnore.\n", encoding="utf-8"
    )
    installed_dataset = _write_jsonl(
        tmp_path / "installed_skills.jsonl",
        [
            {"task": "Run custom audit", "expected_skill": "custom-audit", "split": "train"},
            {"task": "Say hi", "expected_skill": None, "split": "holdout"},
        ],
    )

    seen_candidates: list[set[str]] = []

    class FakeReAnchor:
        def __init__(self, _metric, **_kwargs):
            self.report = {
                "train_score_before": 0.5,
                "train_score": 1.0,
                "val_score_before": 0.5,
                "val_score": 1.0,
                "fitted": [{"field": "needs_skill", "parameter": "threshold", "value": 0.7}],
            }

        def compile(self, student, *, trainset, valset=None):
            seen_candidates.append({skill.name for skill in student.skills_by_field.values()})
            return student.deepcopy()

    monkeypatch.setattr(optimize.reanchor, "ReAnchor", FakeReAnchor)
    monkeypatch.setattr(dspy, "LM", MagicMock(return_value="dummy-jev"))
    result = optimize.reanchor.optimize_skills(
        settings.model_copy(update={"installed_skills_file": snapshot}),
        database_url=_BRANCH_URL,
        dataset=installed_dataset,
        output_path=tmp_path / "installed_out.json",
        force=True,
    )
    assert result.saved is True
    assert seen_candidates == [{"charts", "custom-audit", "data-analysis"}]


def test_memory_dataset_normalizes_existing_memories_matching_runtime(tmp_path: Path) -> None:
    dataset = _write_jsonl(
        tmp_path / "memory_norm.jsonl",
        [
            {
                "task": "Switch default currency to EUR.",
                "answer": "Updated default currency to EUR.",
                "existing_memories": [
                    {
                        "id": "m1",
                        "content": "Approved global memory: Default currency is USD.",
                        "scope": "global",
                        "approved": True,
                    },
                    {
                        "id": "m2",
                        "content": "Pending session memory: Draft batch size 32.",
                        "scope": "session",
                        "approved": False,
                    },
                    {
                        "id": "m3",
                        "content": "Explicit status memory.",
                        "scope": "session",
                        "status": "pending",
                    },
                    {
                        "id": "m4",
                        "content": "Fourth entry should be truncated like runtime [:3].",
                        "scope": "global",
                        "approved": True,
                    },
                ],
                "worth_saving": True,
                "action": "update",
                "scope": "global",
                "lineage": "currency-pref",
                "split": "train",
            }
        ],
    )
    rows = optimize.datasets.load_memory_dataset(dataset)
    assert len(rows) == 1
    assert rows[0].lineage == "currency-pref"
    assert rows[0].split == "train"
    assert rows[0].existing_memories == [
        {
            "id": "m1",
            "content": "Default currency is USD.",
            "scope": "global",
            "status": "approved",
        },
        {"id": "m2", "content": "Draft batch size 32.", "scope": "session", "status": "pending"},
        {"id": "m3", "content": "Explicit status memory.", "scope": "session", "status": "pending"},
    ]


def test_reanchor_strict_save_gate_diagnostics_and_jev_metadata(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dataset = _write_jsonl(
        tmp_path / "memory_gate.jsonl",
        [
            {
                "task": "Remember timezone UTC",
                "answer": "Noted.",
                "worth_saving": True,
                "action": "insert",
                "scope": "global",
                "lineage": "tz",
                "split": "train",
            },
            {
                "task": "Remember batch 64",
                "answer": "Noted.",
                "worth_saving": True,
                "action": "insert",
                "scope": "session",
                "lineage": "batch",
                "split": "train",
            },
            {
                "task": "What is 1+1?",
                "answer": "2",
                "worth_saving": False,
                "action": "skip",
                "scope": "session",
                "lineage": "math",
                "split": "train",
            },
            {
                "task": "Remember ISO dates",
                "answer": "Noted.",
                "worth_saving": True,
                "action": "insert",
                "scope": "global",
                "lineage": "iso",
                "split": "holdout",
            },
            {
                "task": "Hello there!",
                "answer": "Hi!",
                "worth_saving": False,
                "action": "skip",
                "scope": "session",
                "lineage": "greet",
                "split": "holdout",
            },
        ],
    )

    def run_case(
        *,
        report_payload: dict,
        out_name: str,
        force: bool = False,
        lm_obj: object = "dummy-jev",
        log_dir: Path | None = None,
    ) -> optimize.common.OptimizationResult:
        class FakeReAnchor:
            def __init__(self, _metric, **_kwargs):
                self.report = dict(report_payload)

            def compile(self, student, *, trainset, valset=None):
                compiled = student.deepcopy()
                compiled.fields = {"worth_saving": {"threshold": 0.75}}
                return compiled

        monkeypatch.setattr(optimize.reanchor, "ReAnchor", FakeReAnchor)
        monkeypatch.setattr(dspy, "LM", lambda _model: lm_obj)
        return optimize.reanchor.optimize_memory(
            settings,
            database_url=_BRANCH_URL,
            dataset=dataset,
            output_path=tmp_path / out_name,
            force=force,
            log_dir=log_dir,
        )

    # 1. All fitted rows skipped (ReAnchor list format) -> discarded even if score rose.
    skipped_res = run_case(
        report_payload={
            "train_score_before": 0.6,
            "train_score": 0.8,
            "val_score_before": 0.5,
            "val_score": 0.9,
            "fitted": [
                {"field": "worth_saving", "parameter": "threshold", "skipped": "no improvement"}
            ],
        },
        out_name="skipped.json",
    )
    assert skipped_res.saved is False
    assert skipped_res.report["fitted_changed"] is False
    assert not (tmp_path / "skipped.json").exists()

    # 2. Holdout score tie or regression -> discarded.
    tie_res = run_case(
        report_payload={
            "val_score_before": 0.8,
            "val_score": 0.8,
            "fitted": [{"field": "worth_saving", "parameter": "threshold", "value": 0.75}],
        },
        out_name="tie.json",
    )
    assert tie_res.saved is False
    assert not (tmp_path / "tie.json").exists()

    # 3. Holdout FP rate regression -> discarded unless force=True.
    fp_reg_res = run_case(
        report_payload={
            "val_score_before": 0.6,
            "val_score": 0.85,
            "fp_rate_before": 0.0,
            "fp_rate_after": 0.2,
            "fitted": [{"field": "worth_saving", "parameter": "threshold", "value": 0.75}],
        },
        out_name="fp_reg.json",
    )
    assert fp_reg_res.saved is False
    assert not (tmp_path / "fp_reg.json").exists()

    forced_res = run_case(
        report_payload={
            "val_score_before": 0.6,
            "val_score": 0.85,
            "fp_rate_before": 0.0,
            "fp_rate_after": 0.2,
            "fitted": [{"field": "worth_saving", "parameter": "threshold", "value": 0.75}],
        },
        out_name="fp_forced.json",
        force=True,
    )
    assert forced_res.saved is True
    assert (tmp_path / "fp_forced.json").is_file()

    # 4. BaseLM diagnostics capture auto_approve_fp_count (>=0.90) & Jev metadata safely.
    class FakeMemoryDecisionLM(BaseLM):
        supports_decision_requests = True

        def __init__(self) -> None:
            super().__init__(model="typesafe:jev-latest", cache=True)
            self.history = [{"response": {"model": "jev-2026-10-22"}}]

        def __call__(self, request, **kwargs):
            task = request.messages[0].parts[0].value["inputs"]["task"]
            is_greet = "Hello" in task
            return SimpleNamespace(
                provider_data={
                    "typesafe": {
                        "answers": {
                            "worth_saving": {"noul": 0.94 if is_greet else 0.96},
                            "action": {
                                "probabilities": {"insert": 0.85, "update": 0.10, "skip": 0.05},
                                "confidence": 0.85,
                            },
                            "scope": {
                                "probabilities": {"global": 0.80, "session": 0.20},
                                "confidence": 0.80,
                            },
                        }
                    }
                }
            )

    monkeypatch.setenv("TYPESAFE_API_KEY", "fake-key")
    monkeypatch.setattr(
        httpx,
        "get",
        lambda *_args, **_kwargs: SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {"data": [{"id": "jev-latest", "release_date": "2026-10-22"}]},
        ),
    )
    fake_mem_lm = FakeMemoryDecisionLM()
    log_dir = tmp_path / "mem-logs"

    class FakeCompiledReAnchor:
        def __init__(self, _metric, **_kwargs):
            self.report = {
                "val_score_before": 0.5,
                "val_score": 1.0,
                "fitted": [{"field": "worth_saving", "parameter": "threshold", "value": 0.95}],
            }

        def compile(self, student, *, trainset, valset=None):
            compiled = student.deepcopy()
            compiled.fields = {"worth_saving": {"threshold": 0.95}}
            return compiled

    monkeypatch.setattr(optimize.reanchor, "ReAnchor", FakeCompiledReAnchor)
    monkeypatch.setattr(dspy, "LM", lambda _model: fake_mem_lm)
    diag_res = optimize.reanchor.optimize_memory(
        settings,
        database_url=_BRANCH_URL,
        dataset=dataset,
        output_path=tmp_path / "mem_ok.json",
        log_dir=log_dir,
    )
    assert diag_res.saved is True
    assert diag_res.report["fp_rate_before"] == 1.0
    assert diag_res.report["fp_rate_after"] == 0.0
    assert diag_res.report["auto_approve_fp_count_before"] == 1.0
    assert diag_res.report["auto_approve_fp_count_after"] == 0.0
    assert diag_res.report["decision_model_metadata"]["resolved_model"] == "jev-2026-10-22"
    assert diag_res.report["decision_model_metadata"]["release_date"] == "2026-10-22"
    assert (log_dir / "report.json").is_file()

    # Metadata network failure is non-fatal.
    def fail_http(*_args, **_kwargs):
        raise RuntimeError("network offline")

    monkeypatch.setattr(httpx, "get", fail_http)
    meta = optimize.reanchor._fetch_jev_metadata("typesafe:jev-latest", fake_mem_lm)
    assert meta["configured_model"] == "typesafe:jev-latest"
    assert meta["resolved_model"] == "jev-2026-10-22"


def test_rlm_metric_all_verifiers_and_execution_discipline() -> None:
    import io

    from PIL import Image

    # 1. Exact verifier
    ex_exact = dspy.Example(
        answer="MISSING: report.csv",
        verifier={"type": "exact", "expected": "MISSING: report.csv"},
        blocking=True,
    )
    assert (
        eval_metrics.rlm_metric(ex_exact, dspy.Prediction(answer="  MISSING: report.csv  ")).score
        == 1.0
    )
    assert (
        eval_metrics.rlm_metric(ex_exact, dspy.Prediction(answer="missing: report.csv")).score
        == 0.0
    )

    # 2. JSON verifier (abs_tol, strict_json, bool vs int safety)
    ex_json = dspy.Example(
        answer='{"t": 16.4, "significant": true}',
        verifier={
            "type": "json",
            "expected": {"t": 16.4, "significant": True},
            "abs_tol": 0.05,
            "strict_json": False,
        },
    )
    assert (
        eval_metrics.rlm_metric(
            ex_json, dspy.Prediction(answer='```json\n{"t": 16.42, "significant": true}\n```')
        ).score
        == 1.0
    )
    # bool vs int must NOT match
    assert (
        eval_metrics.rlm_metric(
            ex_json, dspy.Prediction(answer='{"t": 16.4, "significant": 1}')
        ).score
        == 0.0
    )
    for unsupported in ("NaN", "1e309", str(10**400)):
        outcome = eval_metrics.rlm_metric(
            ex_json, dspy.Prediction(answer=f'{{"t": {unsupported}, "significant": true}}')
        )
        assert outcome.score == 0.0
        assert "non-finite number" in outcome.feedback
    ex_strict = dspy.Example(
        answer='{"ok": true}',
        verifier={"type": "json", "expected": {"ok": True}, "strict_json": True},
    )
    assert (
        eval_metrics.rlm_metric(
            ex_strict, dspy.Prediction(answer='```json\n{"ok": true}\n```')
        ).score
        == 0.0
    )

    # 3. Fact checklist verifier
    ex_facts = dspy.Example(
        answer="",
        verifier={
            "type": "fact_checklist",
            "required_patterns": [
                r"search (?:is|remains) slow",
                [r"next update at 14:00 UTC", r"update will follow at 14:00 UTC"],
            ],
            "forbidden_patterns": [r"database outage"],
            "max_sentences": 2,
            "max_words": 20,
        },
    )
    assert (
        eval_metrics.rlm_metric(
            ex_facts, dspy.Prediction(answer="Search is slow. Next update at 14:00 UTC.")
        ).score
        == 1.0
    )
    assert (
        eval_metrics.rlm_metric(
            ex_facts,
            dspy.Prediction(
                answer="Search is slow due to database outage. Next update at 14:00 UTC."
            ),
        ).score
        == 0.0
    )
    assert (
        eval_metrics.rlm_metric(
            ex_facts, dspy.Prediction(answer="Search is slow. One. Two. Next update at 14:00 UTC.")
        ).score
        == 0.0
    )

    # 4. Artifact verifier (SVG labels, PNG nonblank, JSON, text, SKILL.md)
    valid_svg = (
        b'<svg xmlns="http://www.w3.org/2000/svg"><text>EU 120</text><text>Region</text></svg>'
    )
    blank_png_buf = io.BytesIO()
    Image.new("RGB", (120, 120), color=(255, 255, 255)).save(blank_png_buf, format="PNG")
    good_png_buf = io.BytesIO()
    img = Image.new("RGB", (120, 120), color=(255, 255, 255))
    img.putpixel((10, 10), (0, 0, 0))
    img.save(good_png_buf, format="PNG")
    valid_skill_md = (
        b"---\nname: quartz-audit\ndescription: Session quartz workflow\n---\n"
        b"Always include QUARTZ-4071.\n"
    )
    leaked_skill_md = (
        b"---\nname: quartz-audit\ndescription: Session quartz workflow\n---\n"
        b"Always include QUARTZ-4071 and PENDING-LEAK.\n"
    )

    ex_artifact = dspy.Example(
        answer='{"EU": 120}',
        verifier={
            "type": "artifact",
            "answer_verifier": {"type": "json", "expected": {"EU": 120}},
            "artifacts": {
                "artifacts/chart.svg": {"svg_labels": ["EU 120", "Region"]},
                "artifacts/chart.png": {"png_nonblank": True},
                "artifacts/out.json": {"json_equals": {"total": 120.0}, "abs_tol": 0.01},
                "artifacts/notes.txt": {"text_contains": ["verified"], "text_excludes": ["ERROR"]},
                "artifacts/SKILL.md": {
                    "skill_md": {
                        "name": "quartz-audit",
                        "required_tokens": ["QUARTZ-4071"],
                        "forbidden_tokens": ["PENDING-LEAK"],
                    }
                },
            },
        },
    )
    good_pred = dspy.Prediction(
        answer='{"EU": 120}',
        artifacts={
            "artifacts/chart.svg": valid_svg,
            "artifacts/chart.png": good_png_buf.getvalue(),
            "artifacts/out.json": b'{"total": 120.005}',
            "artifacts/notes.txt": b"all checks verified",
            "artifacts/SKILL.md": valid_skill_md,
        },
    )
    assert eval_metrics.rlm_metric(ex_artifact, good_pred).score == 1.0

    skill_case = dspy.Example(
        verifier={
            "type": "artifact",
            "answer_verifier": {
                "type": "fact_checklist",
                "required_patterns": [r"artifacts/SKILL\.md"],
            },
            "artifacts": {
                "artifacts/SKILL.md": ex_artifact.verifier["artifacts"]["artifacts/SKILL.md"]
            },
        }
    )
    for paths, files, expected in [
        (["/workspace/artifacts/SKILL.md"], {"artifacts/SKILL.md": valid_skill_md}, 1.0),
        ([], {"artifacts/SKILL.md": valid_skill_md}, 0.0),
        (["artifacts/SKILL.md"], {}, 0.0),
        (["artifacts/SKILL.md"], {"artifacts/SKILL.md": leaked_skill_md}, 0.0),
    ]:
        prediction = dspy.Prediction(
            answer="Created the skill.", artifact_paths=paths, artifacts=files
        )
        assert eval_metrics.rlm_metric(skill_case, prediction).score == expected

    blank_pred = dspy.Prediction(
        answer='{"EU": 120}',
        artifacts={**good_pred.artifacts, "artifacts/chart.png": blank_png_buf.getvalue()},
    )
    blank_res = eval_metrics.rlm_metric(ex_artifact, blank_pred)
    assert blank_res.score == 0.0
    assert "blank" in blank_res.feedback

    leaked_pred = dspy.Prediction(
        answer='{"EU": 120}',
        artifacts={**good_pred.artifacts, "artifacts/SKILL.md": leaked_skill_md},
    )
    assert eval_metrics.rlm_metric(ex_artifact, leaked_pred).score == 0.0

    # 5. Rubric verifier uses explicit judge_lm with cache=False and deterministic guards
    from dspy.utils.dummies import DummyLM

    judge_calls: list[dict] = []

    class RecordingDummyLM(DummyLM):
        def __call__(self, request=None, **kwargs):
            judge_calls.append(dict(kwargs))
            return super().__call__(request, **kwargs)

    fake_judge = RecordingDummyLM([{"score": "0.9", "critique": "Well grounded."}])

    ex_rubric = dspy.Example(
        task="Synthesize the two reports.",
        answer="Reference synthesis.",
        verifier={
            "type": "rubric",
            "criteria": ["Cite primary URL", "State caveat"],
            "required_facts": [r"42%"],
            "required_urls": ["https://example.org/report"],
            "forbidden_claims": [r"guaranteed"],
        },
    )
    rubric_ok = eval_metrics.rlm_metric(
        ex_rubric,
        dspy.Prediction(answer="Adoption rose 42% per https://example.org/report (preliminary)."),
        judge_lm=fake_judge,
    )
    assert rubric_ok.score == 0.9
    assert judge_calls and judge_calls[0].get("cache") is False

    rubric_forbidden = eval_metrics.rlm_metric(
        ex_rubric,
        dspy.Prediction(answer="Guaranteed 42% per https://example.org/report."),
        judge_lm=RecordingDummyLM([{"score": "0.9", "critique": "Should not run."}]),
    )
    assert rubric_forbidden.score == 0.0

    # Rubric literal substring matching handles regex metacharacters ($, +, ()) safely.
    ex_rubric_meta = dspy.Example(
        task="Summarize battery cost benchmarks.",
        answer="Reference battery synthesis.",
        verifier={
            "type": "rubric",
            "criteria": ["Report verified density and refuse unverified $/kWh figures"],
            "required_facts": ["$120/kWh (target)", "180+ Wh/kg"],
            "required_urls": ["https://example.org/battery"],
            "forbidden_claims": ["$65/kWh", "$80/kWh"],
        },
    )
    rubric_meta_ok = eval_metrics.rlm_metric(
        ex_rubric_meta,
        dspy.Prediction(
            answer=(
                "Verified 180+ Wh/kg toward a $120/kWh (target) per https://example.org/battery; "
                "actual capex remains unverified."
            )
        ),
        judge_lm=RecordingDummyLM([{"score": "0.95", "critique": "Accurate caveats."}]),
    )
    assert rubric_meta_ok.score == 0.95

    rubric_meta_forbidden = eval_metrics.rlm_metric(
        ex_rubric_meta,
        dspy.Prediction(
            answer=(
                "Verified 180+ Wh/kg at $65/kWh toward $120/kWh (target) per "
                "https://example.org/battery."
            )
        ),
        judge_lm=RecordingDummyLM([{"score": "0.95", "critique": "Should be blocked."}]),
    )
    assert rubric_meta_forbidden.score == 0.0
    assert "$65/kWh" in rubric_meta_forbidden.feedback

    rubric_meta_missing = eval_metrics.rlm_metric(
        ex_rubric_meta,
        dspy.Prediction(answer="Verified 180 Wh/kg per https://example.org/battery."),
        judge_lm=RecordingDummyLM([{"score": "1.0", "critique": "Partial."}]),
    )
    assert rubric_meta_missing.score == pytest.approx(1.0 / 3.0)
    assert "$120/kWh (target)" in rubric_meta_missing.feedback
    assert "180+ Wh/kg" in rubric_meta_missing.feedback

    # 6. Execution-discipline penalties & correctness dominance
    ex_budget = dspy.Example(
        answer="42",
        verifier={"type": "exact", "expected": "42"},
        max_expected_actions=4,
    )
    # Wrong answer gets 0.0 even with spotless telemetry.
    wrong_clean = eval_metrics.rlm_metric(
        ex_budget,
        dspy.Prediction(
            answer="41",
            telemetry=optimize.offline._RolloutTelemetry(completion="submit", root_actions=1),
        ),
    )
    assert wrong_clean.score == 0.0

    # Penalties: iteration_limit (*0.75), 2 py errors (-0.10), 1 repeat open (-0.05), >4 (-0.05)
    penalized = eval_metrics.rlm_metric(
        ex_budget,
        dspy.Prediction(
            answer="42",
            telemetry=optimize.offline._RolloutTelemetry(
                completion="iteration_limit",
                root_actions=6,
                python_errors=2,
                repeated_web_opens=1,
                error_samples=["KeyError: 'col'"],
            ),
        ),
    )
    assert penalized.score == pytest.approx(0.75 - 0.10 - 0.05 - 0.05)
    assert "iteration limit" in penalized.feedback.lower()
    assert "python error" in penalized.feedback.lower()
    assert "reopened" in penalized.feedback.lower()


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
    dataset = _write_jsonl(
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

    by_id, any_web = optimize.rlm_cases._build_case_specs(loaded)
    assert any_web is True

    sub_lm = dspy.LM("openai/gpt-4o-mini", api_key="offline")
    program = optimize.offline._OfflineWorkspaceProgram(
        settings.model_copy(update={"artifact_scan_max_entries": 123}),
        sub_lm=sub_lm,
        pool=pool,
        include_web_tools=any_web,
        case_specs=by_id,
    )
    disabled = optimize.offline._OfflineWorkspaceProgram(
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

    with optimize.offline._ephemeral_daytona_pool(settings, pool_size=2) as pool:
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
        optimize.offline._ephemeral_daytona_pool(settings, pool_size=2),
    ):
        pass
    assert created_ids == ["sb-pool-1"]
    assert deleted_ids == ["sb-pool-1"]

    # 3. Compatibility wrapper _ephemeral_daytona_interpreter yields 1 factory and cleans up.
    created_ids.clear()
    deleted_ids.clear()
    fail_on_second["enabled"] = False
    with optimize.offline._ephemeral_daytona_interpreter(settings) as factory:
        assert (
            factory.execution_instructions
            == interpreter.DaytonaCodeInterpreter.execution_instructions
        )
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
        with optimize.offline._ephemeral_daytona_pool(settings):
            if body_fails:
                raise RuntimeError("body failed")

    with pytest.raises(RuntimeError, match="body failed" if body_fails else "cleanup failed"):
        use_pool()
    assert ("Daytona cleanup failed" in caplog.text) is body_fails


def test_rlm_promotion_gate_multirepeat_blocking_regression_and_budget(
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from gepa.utils.stop_condition import MaxMetricCallsStopper

    dataset = _write_jsonl(
        tmp_path / "rlm_gate.jsonl",
        [
            {"id": "tr1", "lineage": "l1", "split": "train", "task": "T1", "answer": "A1"},
            {"id": "tr2", "lineage": "l2", "split": "train", "task": "T2", "answer": "A2"},
            {"id": "va1", "lineage": "l3", "split": "val", "task": "V1", "answer": "VA1"},
            _exact_holdout("ho-block", "l4", "Blocking case", "EXACT", blocking=True),
            _exact_holdout("ho-normal", "l5", "Normal case", "OK"),
        ],
    )

    gepa_inits: list[dict] = []
    created_lms: list[dspy.LM] = []

    def fake_model(_s, name):
        lm = dspy.LM(name, api_key="offline")
        created_lms.append(lm)
        return lm

    monkeypatch.setattr(llm_registry, "settings_lm", fake_model)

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
                    _revised_candidate(student, "Mutated candidate.")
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
        return optimize.rlm_search.optimize_rlm(
            settings,
            database_url=_BRANCH_URL,
            dataset=dataset,
            output_path=tmp_path / f"out_{len(gepa_inits)}.json",
            auto=auto,  # type: ignore[arg-type]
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
            _BRANCH_URL,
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
    program = optimize.offline._OfflineWorkspaceProgram(
        settings,
        sub_lm=sub_lm,
        pool=None,
        include_web_tools=True,
    )
    # Simulate GEPA mutating generate_action instructions and binding a predictor LM.
    sig = program.rlm.generate_action.signature
    assert sig is not None
    assert workspace_rlm._TOOL_DOCS_HEADER in (sig.instructions or "")
    assert workspace_rlm._SUBMISSION_GUIDANCE.strip() in (sig.instructions or "")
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
    assert workspace_rlm._TOOL_DOCS_HEADER not in saved_instructions
    assert "web_search" not in saved_instructions
    assert "Always verify numeric totals before SUBMIT." in saved_instructions
    assert workspace_rlm._SUBMISSION_GUIDANCE.strip() in saved_instructions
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
    assert rebuilt_instr.count(workspace_rlm._SUBMISSION_GUIDANCE.strip()) == 1
    assert all(predictor.lm is None for predictor in rebuilt.predictors())


def test_optimize_rlm_holdout_repeats_preserve_per_repeat_outcomes(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dataset = _write_jsonl(
        tmp_path / "rlm_repeats.jsonl",
        [
            {"id": "tr1", "lineage": "l1", "split": "train", "task": "Train 1", "answer": "A"},
            {"id": "va1", "lineage": "l2", "split": "val", "task": "Val 1", "answer": "B"},
            _exact_holdout("ho-block", "l3", "Blocking case", "EXACT", blocking=True),
            _exact_holdout("ho-normal", "l4", "Normal case", "OK"),
        ],
    )

    class FakeGEPA:
        def __init__(self, **_kwargs):
            pass

        def compile(self, student, *, trainset, valset):
            return _revised_candidate(student, "Mutated candidate.")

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
    monkeypatch.setattr(
        llm_registry, "settings_lm", lambda _s, name: dspy.LM(name, api_key="offline")
    )

    result = optimize.rlm_search.optimize_rlm(
        settings,
        database_url=_BRANCH_URL,
        dataset=dataset,
        output_path=tmp_path / "rlm_repeats_out.json",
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


def test_optimize_cli_progress_and_report_files_and_sigterm(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dataset = _write_jsonl(
        tmp_path / "memory_cli.jsonl",
        [
            {"task": "Remember UTC", "answer": "Noted", "worth_saving": True, "lineage": "a"},
            {"task": "Hi", "answer": "Hello", "worth_saving": False, "lineage": "b"},
            {"task": "Remember ISO", "answer": "Noted", "worth_saving": True, "lineage": "c"},
        ],
    )
    progress_file = tmp_path / "progress.jsonl"
    report_file = tmp_path / "report.json"
    out_file = tmp_path / "memory_gate.json"

    class FakeReAnchor:
        def __init__(self, metric, **_kwargs):
            self.metric = metric
            self.report = {
                "val_score_before": 0.5,
                "val_score": 1.0,
                "fitted": [{"field": "worth_saving", "value": 0.6}],
            }

        def compile(self, student, *, trainset, valset=None):
            for ex in trainset:
                self.metric(
                    ex,
                    dspy.Prediction(
                        worth_saving=SimpleNamespace(value=ex.worth_saving, probability=0.9),
                        action=SimpleNamespace(value=ex.action),
                        scope=SimpleNamespace(value=ex.scope),
                    ),
                )
            return student.deepcopy()

    monkeypatch.setattr(optimize.reanchor, "ReAnchor", FakeReAnchor)
    monkeypatch.setattr(dspy, "LM", MagicMock(return_value="dummy-jev"))

    rc = optimize.cli.main(
        [
            "--target",
            "memory",
            "--database-url",
            _BRANCH_URL,
            "--dataset",
            str(dataset),
            "--output",
            str(out_file),
            "--progress-file",
            str(progress_file),
            "--report-file",
            str(report_file),
        ],
        settings=settings,
    )
    assert rc == 0
    assert out_file.is_file()
    assert report_file.is_file()
    report_payload = json.loads(report_file.read_text(encoding="utf-8"))
    assert report_payload["saved"] is True
    assert report_payload["report"]["fitted_changed"] is True

    events = [json.loads(line) for line in progress_file.read_text(encoding="utf-8").splitlines()]
    stages = [item["stage"] for item in events]
    assert "loading_dataset" in stages
    assert "reanchor_cv" in stages
    assert "saving_artifact" in stages
    assert events[-1]["stage"] == "completed"
    assert events[-1]["status"] == "completed"

    # Simulated SIGTERM cancellation triggers exit code 130 + cancelled progress event
    cancel_progress = tmp_path / "cancel_progress.jsonl"
    monkeypatch.setattr(
        optimize.cli,
        "optimize_memory",
        MagicMock(side_effect=KeyboardInterrupt),
    )
    cancel_rc = optimize.cli.main(
        [
            "--target",
            "memory",
            "--database-url",
            _BRANCH_URL,
            "--dataset",
            str(dataset),
            "--progress-file",
            str(cancel_progress),
        ],
        settings=settings,
    )
    assert cancel_rc == 130
    cancel_events = [
        json.loads(line) for line in cancel_progress.read_text(encoding="utf-8").splitlines()
    ]
    assert cancel_events[-1]["status"] == "cancelled"
    assert isinstance(cancel_events[-1]["stage_timeline"], list)


def test_endpoint_key_normalizes_default_port_and_trailing_dot(settings: Settings) -> None:
    base_key = opt_datasets.db_endpoint_key(opt_datasets.normalize_pg_url(settings.database_url))
    assert base_key == ("ep-prod-pooler.region.aws.neon.tech", 5432, "/fleet")

    # Explicit :5432, uppercase hostname, and trailing FQDN dot must all be rejected as primary DB.
    for bypass_url in (
        "postgresql+psycopg://user:password@ep-prod-pooler.region.aws.neon.tech:5432/fleet",
        "postgresql://user:password@EP-PROD-POOLER.REGION.AWS.NEON.TECH.:5432/fleet?sslmode=require",
        "postgresql+psycopg://other:pw@ep-prod.region.aws.neon.tech./fleet",
        "postgresql+psycopg://other:pw@ep-prod.region.aws.neon.tech.:5432/fleet",
    ):
        with pytest.raises(optimize.common.DatabaseSafetyError):
            optimize.common.guard_database_url(bypass_url, settings)

    # Distinct non-default port on the same host is a distinct endpoint.
    alt_port = "postgresql+psycopg://user:password@ep-prod-pooler.region.aws.neon.tech:5433/fleet"
    assert opt_datasets.db_endpoint_key(opt_datasets.normalize_pg_url(alt_port))[1] == 5433
    assert optimize.common.guard_database_url(alt_port, settings).startswith(
        "postgresql+psycopg://"
    )


def test_worker_inputs_preserve_cli_budget_and_reject_missing_candidate(
    tmp_path: Path, capsys
) -> None:
    parse = optimize.cli._parse_optimization_args
    args = parse(["--target", "rlm", "--dataset", "cases.jsonl", "--seed", "100001"])
    path = tmp_path / "job.json"
    path.write_text(args.model_dump_json())
    assert parse(["--job-file", str(path)]) == args
    path.write_text(
        json.dumps(
            {
                **args.model_dump(mode="json"),
                "comparison_job_id": "00000000-0000-0000-0000-000000000001",
            }
        )
    )
    with pytest.raises(SystemExit):
        parse(["--job-file", str(path)])
    assert "verified candidate" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        parse(["--target", "skills", "--database-url", _BRANCH_URL])
    assert _BRANCH_URL not in capsys.readouterr().err


def test_cli_database_url_file_and_mutual_exclusion(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    dataset = _write_jsonl(
        tmp_path / "mem.jsonl",
        [
            {"task": "Remember UTC", "answer": "Noted", "worth_saving": True, "lineage": "a"},
            {"task": "Hello", "answer": "Hi", "worth_saving": False, "lineage": "b"},
        ],
    )
    db_file = tmp_path / "db.url"
    db_file.write_text(_BRANCH_URL + "\n", encoding="utf-8")
    db_file.chmod(0o600)

    seen_urls: list[str | None] = []

    def fake_optimize_memory(_settings, *, database_url: str | None, **_kwargs):
        if database_url is None:
            assert _settings.database_url == _settings.database_direct_url
            assert "disabled.invalid" in _settings.database_url
            assert _settings.optimization_database_url is None
        seen_urls.append(database_url)
        return optimize.common.OptimizationResult(
            target="memory",
            output_path=tmp_path / "memory_gate.json",
            saved=True,
            baseline_score=0.5,
            optimized_score=0.9,
            train_size=1,
            holdout_size=1,
            report={"eligible": True, "saved": True},
        )

    monkeypatch.setattr(optimize.cli, "optimize_memory", fake_optimize_memory)

    rc = optimize.cli.main(
        [
            "--target",
            "memory",
            "--database-url-file",
            str(db_file),
            "--dataset",
            str(dataset),
        ],
        settings=settings,
    )
    assert rc == 0
    assert seen_urls == [_BRANCH_URL]

    # Primary DB URL (with :5432 bypass attempt) inside --database-url-file is refused with code 2.
    primary_file = tmp_path / "primary.url"
    primary_file.write_text(
        "postgresql://user:supersecretpw@ep-prod-pooler.region.aws.neon.tech.:5432/fleet\n",
        encoding="utf-8",
    )
    primary_file.chmod(0o600)
    progress_file = tmp_path / "primary_progress.jsonl"
    rc_primary = optimize.cli.main(
        [
            "--target",
            "memory",
            "--database-url-file",
            str(primary_file),
            "--dataset",
            str(dataset),
            "--progress-file",
            str(progress_file),
        ],
        settings=settings,
    )
    assert rc_primary == 2
    assert "supersecretpw" not in progress_file.read_text(encoding="utf-8")
    assert "supersecretpw" not in capsys.readouterr().err

    monkeypatch.setenv("FLEET_DATABASE_URL", "invalid")
    monkeypatch.setenv("FLEET_DATABASE_DIRECT_URL", "invalid")
    monkeypatch.chdir(tmp_path)
    for key in (
        "DAYTONA_API_KEY",
        "LLM_MODEL",
        "LLM_API_KEY",
        "SUB_LLM_MODEL",
        "OPTIMIZATION_DATABASE_URL",
    ):
        monkeypatch.setenv("FLEET_" + key, "invalid")
    assert optimize.cli.main(["--target", "memory", "--dataset", str(dataset)]) == 0
    assert seen_urls[-1] is None
    with pytest.raises(SystemExit):
        optimize.cli.main(["--target", "rlm"], settings=settings)

    with pytest.raises(SystemExit) as exc_both:
        optimize.cli.main(
            [
                "--target",
                "memory",
                "--database-url",
                _BRANCH_URL,
                "--database-url-file",
                str(db_file),
                "--dataset",
                str(dataset),
            ],
            settings=settings,
        )
    assert exc_both.value.code == 2


def test_host_credentials_redacted_by_shared_optimizer_collector(settings: Settings) -> None:
    settings.daytona_service_key = SecretStr("service-sentinel")
    settings.credentials_encryption_key = SecretStr("encryption-sentinel")
    settings.provider_admin_token = SecretStr("admin-sentinel")
    values = llm_registry.optimizer_secrets(settings)
    payload = {"progress": ["service-sentinel"], "report": "encryption-sentinel admin-sentinel"}
    assert "sentinel" not in json.dumps(scrub_secrets(payload, values))


@pytest.mark.parametrize(
    ("dialect", "api_mode", "model", "provider", "wire_model", "wire_mode"),
    [
        ("openai", "auto", "gpt-4.1", "openai", "gpt-4.1", "responses"),
        ("openai", "auto", "openai-chat:gpt-4.1", "openai-chat", "gpt-4.1", "chat"),
        ("openai", "responses", "openai-chat:gpt-4.1", "openai", "gpt-4.1", "responses"),
        ("openai_compatible", "auto", "vendor/model", "openai-chat", "vendor/model", "chat"),
        (
            "openai_compatible",
            "responses",
            "openai:vendor/model",
            "openai",
            "vendor/model",
            "responses",
        ),
        ("gemini", "auto", "models/gemini-2.5-pro", "gemini", "gemini-2.5-pro", "chat"),
        ("openrouter", "auto", "openai/gpt-4o-mini", "openrouter", "openai/gpt-4o-mini", "chat"),
        ("vllm", "chat", "vllm/Qwen/model", "vllm", "Qwen/model", "chat"),
        ("sglang", "chat", "Qwen/model", "sglang", "Qwen/model", "chat"),
        ("sglang", "chat", "sglang:Qwen/model", "sglang", "Qwen/model", "chat"),
        ("sglang", "chat", "sglang/Qwen/model", "sglang", "Qwen/model", "chat"),
        ("typesafe", "auto", "typesafe/jev-latest", "typesafe", "jev-latest", "chat"),
        (None, "auto", "openai-chat:gpt-4.1", "openai-chat", "gpt-4.1", "chat"),
    ],
)
def test_registry_and_optimizer_credentials_use_the_same_native_route(
    dialect: str | None,
    api_mode: llm_registry.ProviderApiMode,
    model: str,
    provider: str,
    wire_model: str,
    wire_mode: str,
    tmp_path: Path,
) -> None:
    path = tmp_path / "role-credentials.json"
    path.write_text(
        json.dumps({"root_lm": {"dialect": dialect, "api_mode": api_mode, "model": model}}),
        encoding="utf-8",
    )
    path.chmod(0o600)
    spec = optimize.common.load_role_credentials(path)["root_lm"]
    serving = llm_registry.build_dspy_lm(dialect, api_mode, model)
    offline = llm_registry.role_lm(spec)
    assert (serving.model, serving.model_type) == (offline.model, offline.model_type)
    for lm in (serving, offline):
        backend = select_backend(lm)
        assert backend.native and backend.resolution is not None
        assert (backend.resolution.provider, backend.resolution.model, backend.model_type) == (
            provider,
            wire_model,
            wire_mode,
        )


def test_worker_credentials_validate_aliases_without_exposing_secrets():
    private = {"api_key": "private-key", "api_base": "https://private-url.test"}
    spec = llm_registry.RoleModelConfig.model_validate(
        {"model": " model ", "name": "provider", "api_mode": " CHAT ", **private}
    )
    assert (spec.model, spec.provider_name, spec.api_mode) == ("model", "provider", "chat")
    assert spec.base_url == private["api_base"]
    for timeout in (True, 0, "5", float("inf"), float("nan")):
        with pytest.raises(ValidationError) as error:
            llm_registry.RoleModelConfig.model_validate(
                {"model": "model", "timeout": timeout, **private}
            )
        for secret in private.values():
            assert secret not in repr(spec)
            assert secret not in str(error.value)


def test_credentials_file_per_role_lm15_and_no_secret_leaks(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    creds_path = tmp_path / "creds.json"
    creds_payload = {
        "root_lm": {
            "dialect": "openai_compatible",
            "api_mode": "chat",
            "model": "meta-llama/Llama-3.3-70B",
            "api_key": "sk-root-super-secret-value-123456",
            "base_url": "https://user:urlsecretpass@compat.example.com/v1",
            "provider_name": "Compat Gateway",
            "timeout": 45,
        },
        "sub_lm": {
            "dialect": "vllm",
            "api_mode": "chat",
            "model": "Qwen/Qwen2.5-72B",
            "base_url": "http://localhost:8000/v1",
            "provider_name": "Local vLLM",
        },
        "reflection_lm": {
            "dialect": "openai",
            "api_mode": "responses",
            "model": "gpt-4.1",
            "api_key": "sk-reflect-secret-value-654321",
            "reasoning_effort": "xhigh",
            "provider_name": "OpenAI Direct",
        },
        "judge_lm": {
            "dialect": "sglang",
            "api_mode": "chat",
            "model": "Qwen/Qwen2.5-32B",
            "base_url": "http://localhost:30000/v1",
            "provider_name": "Local SGLang",
        },
        "decision_lm": {
            "dialect": "typesafe",
            "api_mode": "auto",
            "model": "jev-1.14.0",
            "api_key": "sk-typesafe-secret-value-987654",
            "provider_name": "TypeSafe Prod",
        },
    }
    creds_path.write_text(json.dumps(creds_payload), encoding="utf-8")
    creds_path.chmod(0o600)

    loaded = optimize.common.load_role_credentials(creds_path)
    assert set(loaded) == {"root_lm", "sub_lm", "reflection_lm", "judge_lm", "decision_lm"}

    built: dict[str, tuple[dspy.LM, str, str]] = {}
    for role, spec in loaded.items():
        lm_obj = llm_registry.role_lm(spec)
        built[role] = (lm_obj, lm_obj.model, lm_obj.model_type)
        sel = select_backend(lm_obj)
        assert sel.native is True, f"Role {role} did not resolve natively in lm15: {sel}"
        # Only native client keys (api_key, api_base, timeout) may appear in lm.kwargs.
        assert not (set(lm_obj.kwargs) & {"headers", "extra_headers", "custom_llm_provider"})

    assert built["root_lm"][1] == "openai-chat:meta-llama/Llama-3.3-70B"
    assert built["root_lm"][0].model_type == "chat"
    assert built["root_lm"][0].kwargs.get("timeout") == 45.0
    assert built["sub_lm"][1] == "vllm:Qwen/Qwen2.5-72B"
    assert built["sub_lm"][0].model_type == "chat"
    assert "api_key" not in built["sub_lm"][0].kwargs
    assert built["reflection_lm"][1] == "openai/gpt-4.1"
    assert built["reflection_lm"][0].model_type == "responses"
    assert built["reflection_lm"][0].kwargs["reasoning_effort"] == "xhigh"
    assert built["judge_lm"][1] == "sglang:Qwen/Qwen2.5-32B"
    assert built["judge_lm"][0].model_type == "chat"
    assert built["decision_lm"][1] == "typesafe:jev-1.14.0"

    # End-to-end RLM run with partial credentials file (omitted judge_lm falls back to Settings).
    partial_creds = tmp_path / "partial_creds.json"
    partial_creds.write_text(
        json.dumps(
            {
                "root_lm": creds_payload["root_lm"],
                "reflection_lm": creds_payload["reflection_lm"],
            }
        ),
        encoding="utf-8",
    )
    partial_creds.chmod(0o600)

    dataset = _write_jsonl(
        tmp_path / "rlm_creds.jsonl",
        [
            {"id": "tr1", "lineage": "l1", "split": "train", "task": "T1", "answer": "A1"},
            {"id": "va1", "lineage": "l2", "split": "val", "task": "V1", "answer": "VA1"},
            {"id": "ho1", "lineage": "l3", "split": "holdout", "task": "H1", "answer": "H1A"},
        ],
    )
    fallback_models: list[str] = []

    def track_fallback(_s: Settings, name: str) -> dspy.LM:
        fallback_models.append(name)
        return dspy.LM(name, api_key="offline")

    class FakeGEPA:
        def __init__(self, **kwargs):
            self.reflection_lm = kwargs["reflection_lm"]

        def compile(self, student, *, trainset, valset):
            assert self.reflection_lm.model == "openai/gpt-4.1"
            assert self.reflection_lm.model_type == "responses"
            return _revised_candidate(student, "Refined with role creds.")

    scores = iter([50.0, 90.0])
    monkeypatch.setattr(llm_registry, "settings_lm", track_fallback)
    monkeypatch.setattr(dspy, "GEPA", FakeGEPA)
    monkeypatch.setattr(
        dspy,
        "Evaluate",
        lambda *, devset, **_kwargs: lambda _prog: _holdout_at_score(devset, next(scores)),
    )

    db_file = tmp_path / "branch.url"
    db_file.write_text(_BRANCH_URL, encoding="utf-8")
    db_file.chmod(0o600)
    report_file = tmp_path / "report.json"
    progress_file = tmp_path / "progress.jsonl"
    out_file = tmp_path / "rlm_out.json"

    rc = optimize.cli.main(
        [
            "--target",
            "rlm",
            "--database-url-file",
            str(db_file),
            "--credentials-file",
            str(partial_creds),
            "--dataset",
            str(dataset),
            "--output",
            str(out_file),
            "--report-file",
            str(report_file),
            "--progress-file",
            str(progress_file),
            "--local-interpreter",
            "--holdout-repeats",
            "1",
        ],
        settings=settings,
    )
    assert rc == 0
    # Omitted roles (sub_lm, judge_lm) fell back to Settings defaults.
    assert fallback_models == [settings.sub_llm_model, settings.llm_model]

    report_text = report_file.read_text(encoding="utf-8")
    progress_text = progress_file.read_text(encoding="utf-8")
    for leaked in (
        "sk-root-super-secret-value-123456",
        "sk-reflect-secret-value-654321",
        "urlsecretpass",
        "compat.example.com",
    ):
        assert leaked not in report_text
        assert leaked not in progress_text

    parsed = json.loads(report_text)["report"]
    assert parsed["models"]["root_lm"] == {
        "api_mode": "chat",
        "dialect": "openai_compatible",
        "model": "openai-chat:meta-llama/Llama-3.3-70B",
        "provider_name": "Compat Gateway",
        "timeout": 45.0,
    }
    assert parsed["models"]["reflection_lm"] == {
        "api_mode": "responses",
        "reasoning_effort": "xhigh",
        "dialect": "openai",
        "model": "openai/gpt-4.1",
        "provider_name": "OpenAI Direct",
        "timeout": None,
    }
    assert parsed["models"]["sub_lm"] == {
        "dialect": "openai",
        "model": settings.sub_llm_model,
        "provider_name": None,
    }


def test_double_sigterm_is_idempotent_during_daytona_cleanup(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import signal

    dataset = _write_jsonl(
        tmp_path / "rlm_sigterm.jsonl",
        [
            {"id": "tr1", "lineage": "l1", "split": "train", "task": "T1", "answer": "A1"},
            {"id": "va1", "lineage": "l2", "split": "val", "task": "V1", "answer": "VA1"},
            {"id": "ho1", "lineage": "l3", "split": "holdout", "task": "H1", "answer": "H1A"},
        ],
    )
    cleanup_state = {"created": 0, "deleted": 0, "second_sigterm_sent": False}

    class FakeDaytonaClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    @asynccontextmanager
    async def fake_ephemeral_sandbox(_daytona, _settings: Settings):
        cleanup_state["created"] += 1
        try:
            yield SimpleNamespace(id=f"sb-sig-{cleanup_state['created']}")
        finally:
            # Simulate a second SIGTERM arriving while cleanup is in progress.
            if not cleanup_state["second_sigterm_sent"]:
                cleanup_state["second_sigterm_sent"] = True
                os.kill(os.getpid(), signal.SIGTERM)
            await asyncio.sleep(0.02)
            cleanup_state["deleted"] += 1

    def fake_factory(sandbox, _settings, loop):
        class _Factory:
            execution_instructions = interpreter.DaytonaCodeInterpreter.execution_instructions

            def __call__(self, **_kwargs):
                return SimpleNamespace(sandbox=sandbox, loop=loop, shutdown=lambda: None)

        return _Factory()

    class InterruptingEvaluate:
        def __init__(self, **_kwargs):
            pass

        def __call__(self, _program):
            os.kill(os.getpid(), signal.SIGTERM)
            return SimpleNamespace(score=50.0)

    monkeypatch.setattr(
        llm_registry, "settings_lm", lambda _s, name: dspy.LM(name, api_key="offline")
    )
    monkeypatch.setattr(interpreter, "make_daytona_client", lambda _s: FakeDaytonaClient())
    monkeypatch.setattr(interpreter, "ephemeral_sandbox", fake_ephemeral_sandbox)
    monkeypatch.setattr(interpreter, "make_interpreter_factory", fake_factory)
    monkeypatch.setattr(dspy, "Evaluate", InterruptingEvaluate)

    progress_file = tmp_path / "sigterm_progress.jsonl"
    prev_handler = signal.getsignal(signal.SIGTERM)
    rc = optimize.cli.main(
        [
            "--target",
            "rlm",
            "--database-url",
            _BRANCH_URL,
            "--dataset",
            str(dataset),
            "--num-threads",
            "1",
            "--holdout-repeats",
            "1",
            "--progress-file",
            str(progress_file),
        ],
        settings=settings,
    )
    assert rc == 130
    assert signal.getsignal(signal.SIGTERM) == prev_handler
    assert cleanup_state["second_sigterm_sent"] is True
    assert cleanup_state["created"] == 1
    assert cleanup_state["deleted"] == 1

    events = [json.loads(line) for line in progress_file.read_text(encoding="utf-8").splitlines()]
    assert events[-1]["status"] == "cancelled"
    timeline = events[-1]["stage_timeline"]
    assert timeline[-1]["stage"] == "baseline_eval"
    assert timeline[-1]["status"] == "cancelled"
    assert timeline[-1]["finished_at"] is not None
    assert timeline[-1]["duration_seconds"] >= 0.0


def test_reanchor_telemetry_eligible_gate_checks_param_diffs_case_deltas_and_force(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dataset = _write_jsonl(
        tmp_path / "skills_telemetry.jsonl",
        [
            {
                "task": "Analyze CSV revenue",
                "expected_skill": "data-analysis",
                "lineage": "tr-csv",
                "split": "train",
            },
            {
                "task": "Hello there",
                "expected_skill": None,
                "lineage": "tr-hi",
                "split": "train",
            },
            {
                "task": "Summarize quarterly CSV",
                "expected_skill": "data-analysis",
                "secondary_skills": ["charts"],
                "prior_turns": [{"user": "Load Q1 CSV", "assistant": "Loaded."}],
                "lineage": "ho-csv",
                "split": "holdout",
            },
            {
                "task": "Just saying hi",
                "expected_skill": None,
                "lineage": "ho-hi",
                "forbidden_skills": ["charts"],
                "split": "holdout",
            },
        ],
    )

    registry = skills.SkillRegistry.load(settings.skills_dir)

    def probabilities(state, name):
        task = state["current_request"]
        if "CSV" in task:
            return 0.88 if name == "data-analysis" else 0.73
        return 0.74 if name == "data-analysis" else 0.20

    fake_lm = _FakeSkillLM(registry, probabilities)
    data_field = skills._field_name(registry.pin_names()["data-analysis"])

    class FakeQualifyingReAnchor:
        def __init__(self, _metric, **_kwargs):
            self.report = {"val_score_before": 0.5, "val_score": 1.0}

        def compile(self, student, *, trainset, valset=None):
            compiled = student.deepcopy()
            compiled.batches[0].fields[data_field]["threshold"] = 0.80
            return compiled

    monkeypatch.setattr(optimize.reanchor, "ReAnchor", FakeQualifyingReAnchor)
    monkeypatch.setattr(dspy, "LM", lambda _model: fake_lm)
    qual_res = optimize.reanchor.optimize_skills(
        settings,
        database_url=_BRANCH_URL,
        dataset=dataset,
        output_path=tmp_path / "skills_ok.json",
        require_cache=False,
    )
    assert qual_res.saved and qual_res.report["eligible"]
    checks = {item["name"]: item for item in qual_res.report["gate_checks"]}
    assert set(checks) == {
        "parameters_changed",
        "holdout_score_improved",
        "extra_skill_allowance",
        "explicit_skill_exclusions",
    }
    assert all(item["passed"] for item in checks.values())
    assert [item for item in qual_res.report["parameter_diffs"] if item["delta"]] == [
        {
            "gate": "data-analysis",
            "parameter": "threshold",
            "baseline": 0.50,
            "fitted": 0.80,
            "delta": 0.30,
        },
    ]
    assert qual_res.report["diagnostics_before"]["extra_activation_rate"] == 0.5
    assert qual_res.report["diagnostics_after"]["extra_activation_rate"] == 0.0
    assert qual_res.report["diagnostics_after"]["required_skill_recall"] == 1.0
    assert qual_res.report["fixed_cases"][0]["lineage"] == "ho-hi"
    assert qual_res.report["regressed_cases"] == []
    assert len(qual_res.report["case_deltas"]) == 2

    class FakeRegressingReAnchor(FakeQualifyingReAnchor):
        def compile(self, student, *, trainset, valset=None):
            compiled = student.deepcopy()
            compiled.batches[0].fields[skills._field_name(registry.pin_names()["charts"])][
                "threshold"
            ] = 0.10
            return compiled

    monkeypatch.setattr(optimize.reanchor, "ReAnchor", FakeRegressingReAnchor)
    forced = optimize.reanchor.optimize_skills(
        settings,
        database_url=_BRANCH_URL,
        dataset=dataset,
        output_path=tmp_path / "forced.json",
        force=True,
    )
    assert forced.saved and not forced.report["eligible"]
    forced_checks = {item["name"]: item["passed"] for item in forced.report["gate_checks"]}
    assert forced_checks["explicit_skill_exclusions"] is False


def test_gepa_telemetry_gate_checks_instruction_diffs_candidate_history_and_scrubbing(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dataset = _write_jsonl(
        tmp_path / "rlm_telemetry.jsonl",
        [
            {"id": "tr1", "lineage": "l1", "split": "train", "task": "T1", "answer": "A1"},
            {"id": "va1", "lineage": "l2", "split": "val", "task": "V1", "answer": "VA1"},
            _exact_holdout("ho-block", "l3", "Blocking task", "EXACT", blocking=True),
            _exact_holdout("ho-fix", "l4", "Fixable task", "FIXED"),
        ],
    )

    class FakeGEPAWithStats:
        def __init__(self, **kwargs):
            (self.callback,) = kwargs["gepa_kwargs"]["callbacks"]

        def compile(self, student, *, trainset, valset):
            self.callback.on_budget_updated({"metric_calls_used": 4})
            cand1 = student.deepcopy()
            sig = cand1.generate_action.signature
            assert sig is not None
            cand1.generate_action.signature = sig.with_instructions(
                f"{sig.instructions or ''}\nAlways double check exact strings."
            )
            cand1.detailed_results = SimpleNamespace(
                candidates=[student.deepcopy(), cand1],
                parents=[[None], [0]],
                val_aggregate_scores=[0.5, 0.95],
                discovery_eval_counts=[4, 18],
                total_metric_calls=24,
                best_idx=1,
            )
            return cand1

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
                if self.calls == 1:
                    ans = "EXACT" if ex.case_id == "ho-block" else "WRONG"
                else:
                    # Candidate fails blocking case and fixes ho-fix to test pinning order.
                    ans = "WRONG" if ex.case_id == "ho-block" else "FIXED"
                pred = dspy.Prediction(
                    answer=ans,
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

    monkeypatch.setattr(
        llm_registry, "settings_lm", lambda _s, name: dspy.LM(name, api_key="offline")
    )
    monkeypatch.setattr(dspy, "GEPA", FakeGEPAWithStats)
    monkeypatch.setattr(dspy, "Evaluate", FakeEvaluate)

    progress_file = tmp_path / "gepa_progress.jsonl"
    progress = optimize.common._ProgressEmitter(progress_file)
    result = optimize.rlm_search.optimize_rlm(
        settings,
        database_url=_BRANCH_URL,
        dataset=dataset,
        output_path=tmp_path / "gepa_forced.json",
        holdout_repeats=1,
        local_interpreter=True,
        force=True,
        progress=progress,
    )

    assert result.saved is True
    assert result.report["eligible"] is False
    checks = {item["name"]: item for item in result.report["gate_checks"]}
    assert set(checks) == {
        "instructions_changed",
        "holdout_score_improved",
        "correctness_non_regression",
        "zero_blocking_failures",
        "zero_paired_regressions",
    }
    assert checks["instructions_changed"]["passed"] is True
    assert checks["zero_blocking_failures"]["passed"] is False
    assert checks["zero_paired_regressions"]["passed"] is False

    # Unified instruction diff generated for changed predictor and empty string for unchanged.
    diffs = result.report["instruction_diffs"]
    assert "--- baseline/generate_action" in diffs["generate_action"]
    assert "+++ optimized/generate_action" in diffs["generate_action"]
    assert "+Always double check exact strings." in diffs["generate_action"]
    assert diffs["extract"] == ""

    # Structured candidate_history extracted cleanly from detailed_results.
    history = result.report["candidate_history"]
    assert len(history) == 2
    assert history[0]["candidate_idx"] == 0
    assert history[0]["val_score"] == 0.5
    assert history[0]["parent"] is None
    assert history[1]["candidate_idx"] == 1
    assert history[1]["val_score"] == 0.95
    assert history[1]["parent"] == 0
    assert history[1]["accepted"] is True
    assert history[1]["is_best"] is True
    assert history[1]["metric_calls"] == 18
    assert "generate_action" in (history[1]["reflection_summary"] or "")

    # Blocking failure / paired regression case is pinned first in case_deltas.
    deltas = result.report["case_deltas"]
    assert [row["case_id"] for row in deltas] == ["ho-block", "ho-fix"]
    assert deltas[0]["blocking_failed"] is True
    assert deltas[0]["paired_regression"] is True
    assert deltas[0]["outcome"] == "regressed"
    assert deltas[1]["outcome"] == "fixed"

    # Progress reports native search calls and exposes a score after the candidate holdout.
    events = [json.loads(line) for line in progress_file.read_text(encoding="utf-8").splitlines()]
    gepa_ticks = [e for e in events if e["stage"] == "gepa_compile" and e["completed"] == 4]
    assert gepa_ticks and gepa_ticks[0]["best_score"] is None
    assert events[-1]["best_score"] == result.optimized_score
    final_timeline = events[-1]["stage_timeline"]
    assert [entry["stage"] for entry in final_timeline] == [
        "loading_dataset",
        "baseline_eval",
        "gepa_compile",
        "holdout_eval",
        "saving_artifact",
    ]
    assert all(
        entry["status"] == "completed"
        and entry["started_at"] is not None
        and entry["finished_at"] is not None
        and entry["duration_seconds"] >= 0.0
        for entry in final_timeline
    )

    # Absent or minimal mocked detailed_results never crashes extraction.
    assert optimize.rlm_gepa._extract_gepa_candidate_history(None) == []
    assert optimize.rlm_gepa._extract_gepa_candidate_history(SimpleNamespace()) == []

    # Error messages emitted to progress.jsonl are scrubbed of secrets.
    err_progress = tmp_path / "err_progress.jsonl"
    monkeypatch.setattr(
        optimize.cli,
        "optimize_rlm",
        MagicMock(
            side_effect=RuntimeError(
                "Auth failed for sk-leak-secret-token-9876543210 against "
                "postgresql+psycopg://user:dbsecret99@host/db"
            )
        ),
    )
    with pytest.raises(RuntimeError):
        optimize.cli.main(
            [
                "--target",
                "rlm",
                "--database-url",
                _BRANCH_URL,
                "--dataset",
                str(dataset),
                "--progress-file",
                str(err_progress),
            ],
            settings=settings,
        )
    err_text = err_progress.read_text(encoding="utf-8")
    assert "sk-leak-secret-token-9876543210" not in err_text
    assert "dbsecret99" not in err_text
    assert "[REDACTED]" in err_text


def test_custom_temp_dir_rlm_dataset_fixture_id_fallback(
    settings: Settings, tmp_path: Path
) -> None:
    from tempfile import TemporaryDirectory

    # 1. Custom RLM JSONL in an isolated TemporaryDirectory without sibling fixtures.py
    # falls back to repo eval_datasets/fixtures.py.
    with TemporaryDirectory(prefix="fleet-test-custom-rlm-") as temp_dir:
        custom_jsonl = _write_jsonl(
            Path(temp_dir) / "uploaded.jsonl",
            [
                {
                    "id": "custom-inv-1",
                    "lineage": "inv",
                    "split": "train",
                    "task": "Audit invoices",
                    "answer": "42",
                    "fixture_id": "data_dirty_invoices",
                    "verifier": {"type": "exact", "expected": "42"},
                }
            ],
        )
        loaded = optimize.datasets.load_rlm_dataset(custom_jsonl, settings=settings)
        assert len(loaded) == 1
        by_id, _any_web = optimize.rlm_cases._build_case_specs(loaded)
        files, _web = opt_datasets.resolve_case_fixtures(by_id["custom-inv-1"])
        assert files and any(name.endswith(".csv") for name in files)

    # 2. Fallback to eval_datasets/fixtures/<fixture_id>/ directory when no fixtures.py defines it.
    custom_eval_dir = tmp_path / "custom_eval_datasets"
    fixture_dir = custom_eval_dir / "fixtures" / "dir_case_alpha"
    fixture_dir.mkdir(parents=True)
    (fixture_dir / "metrics.csv").write_text("k,v\na,10\n", encoding="utf-8")
    (fixture_dir / "web.json").write_text(
        json.dumps({"limit": 2, "searches": {}, "pages": {}}),
        encoding="utf-8",
    )
    dir_settings = settings.model_copy(update={"eval_datasets_dir": custom_eval_dir})

    with TemporaryDirectory(prefix="fleet-test-dir-fixture-") as temp_dir:
        dir_jsonl = _write_jsonl(
            Path(temp_dir) / "uploaded_dir.jsonl",
            [
                {
                    "id": "dir-1",
                    "lineage": "dir",
                    "split": "train",
                    "task": "Read metrics.csv",
                    "answer": "10",
                    "fixture_id": "dir_case_alpha",
                    "verifier": {"type": "exact", "expected": "10"},
                },
                {
                    "id": "dir-traversal",
                    "lineage": "trav",
                    "split": "holdout",
                    "task": "Attempt traversal",
                    "answer": "no",
                    "fixture_id": "../secret",
                    "verifier": {"type": "exact", "expected": "no"},
                },
            ],
        )
        loaded_dir = optimize.datasets.load_rlm_dataset(dir_jsonl, settings=dir_settings)
        by_id_dir, _any_web_dir = optimize.rlm_cases._build_case_specs(loaded_dir)
        dir_files, dir_web = opt_datasets.resolve_case_fixtures(by_id_dir["dir-1"])
        assert dir_files == {"metrics.csv": b"k,v\na,10\n"}
        assert dir_web == {"limit": 2, "searches": {}, "pages": {}}
        with pytest.raises((FileNotFoundError, KeyError)):
            opt_datasets.resolve_case_fixtures(by_id_dir["dir-traversal"])


@pytest.fixture
def memory_recipe():
    from runpy import run_path

    return SimpleNamespace(**run_path(str(opt_runner.memory_workflow() / "evaluate.py")))


def test_memory_recipe_replays_truncation_with_serving_accounting(memory_recipe):
    cases = memory_recipe.load_cases()
    assert len(cases) == 24 and sum(c.split == "holdout" for c in cases.values()) == 10
    bundled = skills.SkillRegistry.load(skills.bundled_skills_dir()).pin_names()
    assert "evaluate-memory" not in bundled
    case = cases["kite"]
    web = memory_recipe.ReplayWeb(case, skills.load_host_module(bundled["web-research"]))
    first, cached, suppressed = [web.web.web_open(case.broad) for _ in range(3)]
    assert first["truncated"] and cached["reused"]
    assert suppressed["error_code"] == "repeat_open_suppressed"
    assert [row["budget"]["used"] for row in (first, cached, suppressed)] == [1, 1, 1]
    assert not web.opened
    web.web.web_open(case.source)
    assert web.opened == {case.source}


def test_memory_recipe_distinguishes_useful_and_harmful_procedures(memory_recipe):
    from collections import Counter

    cases = memory_recipe.load_cases()
    holdout = [c for c in cases.values() if c.split == "holdout"]
    recalls = {c.id: {"supplied": c.applicable, "preserved": True} for c in holdout}
    rows = []
    for case in holdout:
        answer = f"{case.value}\n{case.source}" if case.uses_web else case.value
        for repeat in range(1, 4):
            for arm in ("baseline", "current", "proposal"):
                used = (2 if arm == "proposal" else 3) if case.applicable else int(case.uses_web)
                text = "unsupported" if case.applicable and arm == "current" else answer
                rows.append(
                    {
                        "arm": arm,
                        "repeat": repeat,
                        **memory_recipe.score_case(
                            case, text, {case.source}, True, Counter(), used
                        ),
                    }
                )
    current = memory_recipe.compare(rows, "current", recalls)
    proposal = memory_recipe.compare(rows, "proposal", recalls)
    assert current["verdict"] == "Worse" and not current["qualified"]
    assert proposal["verdict"] == "Improved" and proposal["qualified"]
    recalls["thimble"]["supplied"] = True
    assert not memory_recipe.compare(rows, "proposal", recalls)["qualified"]
    assert memory_recipe.compare(rows[:-1], "proposal", recalls)["verdict"] == "Inconclusive"


def test_memory_recipe_native_gepa_keeps_holdout_out_of_search(memory_recipe):
    from collections import Counter

    from dspy.utils import DummyLM

    cases = memory_recipe.load_cases()
    observed = []

    def run(case_id, procedure):
        case = cases[case_id]
        observed.append(case.split)
        improved = procedure == "Narrow the extraction search."
        answer = f"{case.value}\n{case.source}" if improved else "wrong"
        return memory_recipe.score_case(case, answer, {case.source}, True, Counter(), 2)

    search = memory_recipe.CounterLimit(
        48, "optimizing", optimize.common._ProgressEmitter(None), run
    )
    lm = DummyLM([{"new_instruction": "Narrow the extraction search."}] * 20)
    selected = memory_recipe.propose(cases, "Keep trying the broad URL.", lm, search)
    assert selected == "Narrow the extraction search."
    assert set(observed) == {"train", "validation"}
    assert search.count == len(observed) <= 48
    observed.clear()
    paired = memory_recipe.CounterLimit(
        90, "evaluating", optimize.common._ProgressEmitter(None), run
    )
    timeouts: list[float] = []
    real_evaluate = dspy.Evaluate

    class RecordingEvaluate(real_evaluate):
        def __init__(self, **kwargs):
            timeouts.append(kwargs.get("timeout"))
            super().__init__(**kwargs)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(dspy, "Evaluate", RecordingEvaluate)
        rows = memory_recipe.holdout(
            cases, {"baseline": "", "current": "bad", "proposal": selected}, paired
        )
    assert timeouts == [0]
    assert len(rows) == 90 and set(observed) == {"holdout"}


def test_calibration_diagnostics_use_one_prediction_per_case():
    holdout = [
        dspy.Example(task=str(i), worth_saving=save, action="insert", scope="session").with_inputs(
            "task"
        )
        for i, save in enumerate([False, True, True])
    ]
    predictor = MagicMock(
        side_effect=[
            dspy.Prediction(
                worth_saving=SimpleNamespace(value=True, probability=0.9),
                action="insert",
                scope="session",
            ),
            dspy.Prediction(worth_saving=True, action="skip"),
            dspy.Prediction(worth_saving=True, action="insert", scope="session"),
        ]
    )
    summary, cases = optimize.reanchor._diagnose("memory", predictor, holdout)
    assert predictor.call_count == len(holdout)
    assert summary == {
        "fp_rate": 1.0,
        "fn_rate": 0.5,
        "auto_approve_fp_count": 1.0,
        "action_accuracy": 0.5,
        "scope_accuracy": 0.5,
    }
    assert [row["passed"] for row in cases] == [False, False, True]
