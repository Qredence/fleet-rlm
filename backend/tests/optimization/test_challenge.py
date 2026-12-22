"""The challenge dataset, its experiments and the diagnostic scripts."""

import json
from types import SimpleNamespace

import dspy
import pytest
from dspy.utils.exceptions import AdapterParseError
from support.optimizer import holdout_at_score, run_optimizer, tuned, write_jsonl

from fleet_rlm import datasets, evals, llm, optimize
from fleet_rlm.resources import BACKEND_ROOT


def test_oolong_meter_allows_reservations_over_nine_dollars(monkeypatch, tmp_path):
    from runpy import run_path

    scripts = BACKEND_ROOT.parent / "scripts/diagnostics"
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

    scripts = BACKEND_ROOT.parent / "scripts/diagnostics"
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
        result = evals.rlm_metric(gold, pred)
        assert result.outcome.telemetry["classification"][field] == value
        assert result.outcome.passed == (field == "passed")
        assert evals.rlm_metric(gold, pred, graded=True).score == result.score


def test_oolong_workspace_audit_scores_without_exposing_gold(monkeypatch):
    from runpy import run_path

    scripts = BACKEND_ROOT.parent / "scripts/diagnostics"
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

    script = BACKEND_ROOT.parent / "scripts/diagnostics/rlm_development_ablation.py"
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
    ordinary = evals.rlm_metric(example, prediction)
    enriched = ablation["feedback_metric"](example, prediction, pred_name=action)
    assert ordinary.score == enriched.score
    assert "failed strict JSON" in enriched.feedback
    assert ablation["action_only"](None, [], [], 0, {action: "", "rlm.extract": ""}) == [action]


def test_challenge_development_and_gold_are_reproducible(settings, tmp_path, monkeypatch):
    from runpy import run_path

    directory = BACKEND_ROOT / "eval_datasets" / "challenge-v1"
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
            return holdout_at_score(self.devset, 50.0)

    def forbid_gepa(**_kwargs):
        pytest.fail("The evaluation-only baseline must not initialize GEPA")

    monkeypatch.setattr(dspy, "Evaluate", BaselineOnly)
    monkeypatch.setattr(dspy, "GEPA", forbid_gepa)
    outcome = run_optimizer(
        "rlm",
        settings,
        dataset=directory / "cases.jsonl",
        output=tmp_path / "candidate.json",
        local_interpreter=True,
        holdout_repeats=1,
        rlm_experiment="baseline",
    )
    assert expected_cases == {
        (split, family) for split in ("train", "val") for family in ("long-context", "workspace")
    }
    assert not outcome.saved and outcome.optimized_score is None
    assert outcome.report["baseline_evidence"]["complete"]
    assert len(outcome.report["baseline_cases"]) == 12


def test_challenge_baseline_keeps_scored_results_after_parse_errors(
    settings, tmp_path, monkeypatch
):
    dataset = BACKEND_ROOT / "eval_datasets/challenge-v1/cases.jsonl"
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

    monkeypatch.setattr(optimize.offline.OfflineWorkspaceProgram, "forward", forward)
    monkeypatch.setattr(dspy, "GEPA", forbid_gepa)
    result = run_optimizer(
        "rlm",
        settings,
        dataset=dataset,
        output=tmp_path / "candidate.json",
        local_interpreter=True,
        holdout_repeats=1,
        num_threads=2,
        rlm_experiment="baseline",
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

    dataset = BACKEND_ROOT / "eval_datasets" / "challenge-v1/cases.jsonl"
    lm = DummyLM([{"unexpected": "wrong action envelope"}] * 3)
    monkeypatch.setattr(llm, "settings_lm", lambda *_args: lm)
    monkeypatch.setattr(
        datasets, "split_train_val_holdout", lambda examples, **kw: (examples[:1], [], [])
    )
    with dspy.context(interpreter_factory=LocalInterpreter):
        result = run_optimizer(
            "rlm",
            settings,
            dataset=dataset,
            local_interpreter=True,
            holdout_repeats=1,
            num_threads=1,
            rlm_experiment="baseline",
        )
    (row,) = result.report["baseline_cases"]
    assert result.report["baseline_evidence"]["complete"]
    assert row["passed"] is False and row["score"] == 0
    assert row["telemetry"]["completion"] == "action_format_error"
    assert "Expected valid strict JSON" in row["feedback"]
    assert len(lm.history) == 3
    case = optimize.datasets.load_rlm_dataset(dataset)[0]
    (qualification,) = optimize.rlm_cases.repeat_holdout_examples([case], repeats=1)
    assert "verify_action_failure" not in qualification.inputs()
    assert "verify_action_failure" not in optimize.rlm_cases.with_case_id_inputs([case])[0].inputs()


def test_challenge_search_and_independent_comparison_use_separate_splits(
    settings, tmp_path, monkeypatch
):
    import hashlib

    directory = BACKEND_ROOT / "eval_datasets" / "challenge-v1"
    evaluation_splits = []
    compile_splits = []

    candidate_telemetry = {}

    class RecordedEvaluate:
        def __init__(self, *, devset, **_kwargs):
            self.devset = devset

        def __call__(self, _program):
            evaluation_splits.append({case.split for case in self.devset})
            result = holdout_at_score(
                self.devset, 60.0 if len(evaluation_splits) % 2 == 0 else 50.0
            )
            for _, _, metric in result.results:
                metric.outcome.telemetry.update(completion="submit", python_errors=0)
                if len(evaluation_splits) % 2 == 0:
                    metric.outcome.telemetry.update(candidate_telemetry)
            return result

    def compile_candidate(student, _spec, *, trainset, valset, **_kwargs):
        compile_splits.append(({case.split for case in trainset}, {case.split for case in valset}))
        return tuned(student)

    monkeypatch.setattr(dspy, "Evaluate", RecordedEvaluate)
    monkeypatch.setattr(optimize.rlm_search, "compile_rlm_candidate", compile_candidate)
    candidate = tmp_path / "search.json"
    search_logs = tmp_path / "search-logs"
    search_options = {"rlm_experiment": "search", "max_metric_calls": 80}
    options = dict(
        dataset=directory / "cases.jsonl",
        local_interpreter=True,
        holdout_repeats=1,
    )
    with pytest.raises(ValueError, match="max_metric_calls must be at least 6"):
        run_optimizer("rlm", settings, **options, max_metric_calls=5, rlm_experiment="search")
    assert not evaluation_splits
    search = run_optimizer(
        "rlm",
        settings,
        **options,
        output=candidate,
        log_dir=search_logs,
        **search_options,
        gepa_variant="guided",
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
        run_optimizer(
            "rlm",
            settings,
            **options,
            log_dir=search_logs,
            **search_options,
            gepa_component_selector="action",
        )
    assert evaluation_splits == [{"val"}, {"val"}]

    progress_path = tmp_path / "compare-progress.jsonl"
    compared = run_optimizer(
        "rlm",
        settings,
        **options,
        output=tmp_path / "independent.json",
        progress_file=progress_path,
        rlm_experiment="compare",
        candidate=candidate,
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

    replay = {"candidate": candidate, "search_report": search_logs / "report.json"}
    with pytest.raises(ValueError, match="experimental only"):
        run_optimizer("rlm", settings, **options, **replay)

    # A separate, lineage-disjoint dataset supports frozen qualification.
    options["dataset"] = write_jsonl(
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
        run_optimizer("rlm", settings, **options, log_dir=search_logs, **search_options)
    search_logs = tmp_path / "independent-logs"
    run_optimizer(
        "rlm",
        settings,
        **options,
        output=candidate,
        log_dir=search_logs,
        **search_options,
        gepa_objective="graded",
    )
    checkpoint = search_logs / "gepa_state.bin"
    checkpoint.write_bytes(b"graded checkpoint")
    marker = search_logs / "gepa-objective.txt"
    assert marker.read_text().strip() == "graded-v1"
    before = len(evaluation_splits), len(compile_splits)
    with pytest.raises(ValueError, match="objective.*fresh --log-dir"):
        run_optimizer(
            "rlm",
            settings,
            dataset=tmp_path / "independent.jsonl",
            local_interpreter=True,
            log_dir=search_logs,
        )
    assert (len(evaluation_splits), len(compile_splits)) == before
    assert marker.read_text().strip() == "graded-v1"
    assert checkpoint.read_bytes() == b"graded checkpoint"
    replay = {"candidate": candidate, "search_report": search_logs / "report.json"}
    search_report = replay["search_report"]
    saved_report = search_report.read_bytes()
    modified = json.loads(saved_report)
    assert modified["provenance"]["gepa_objective"] == "graded-v1"
    modified["provenance"]["gepa_objective"] = "strict-v1"
    search_report.write_text(json.dumps(modified))
    with pytest.raises(ValueError, match="mismatch"):
        run_optimizer("rlm", settings, **options, **replay)
    for change in ({"instructions_changed": False}, {"paired_regressions": [{"case_id": "val"}]}):
        search_report.write_text(json.dumps(json.loads(saved_report) | change))
        with pytest.raises(ValueError, match="non-regressing"):
            run_optimizer("rlm", settings, **options, **replay)
    search_report.write_bytes(saved_report)
    assert len(compile_splits) == 2
    for change in ({"seed": 4}, {"holdout_repeats": 2}):
        with pytest.raises(ValueError, match="mismatch"):
            run_optimizer("rlm", settings, **(options | change), **replay)
    original = candidate.read_bytes()
    candidate.write_bytes(original + b" ")
    with pytest.raises(ValueError, match="mismatch"):
        run_optimizer("rlm", settings, **options, **replay)
    candidate.write_bytes(original)
    for changed in (
        {"disable_cache": False},
        {"allow_direct": True},
        {"force": True},
        {"max_metric_calls": 1},
    ):
        with pytest.raises(ValueError, match="isolated"):
            run_optimizer("rlm", settings, **(options | changed), **replay)
    snapshot = options["dataset"].read_bytes()
    options["dataset"].write_bytes(snapshot.replace(b"Return train", b"Reply train"))
    with pytest.raises(ValueError, match="mismatch"):
        run_optimizer("rlm", settings, **options, **replay)
    options["dataset"].write_bytes(snapshot)
    assert len(evaluation_splits) == 6
    qualified = tmp_path / "qualified.json"
    for failure in ({"completion": "iteration_limit"}, {"python_errors": 1}):
        candidate_telemetry = failure
        failed = run_optimizer("rlm", settings, **options, output=qualified, **replay)
        assert not failed.saved and not failed.report["eligible"] and not qualified.exists()
        assert failed.report["gate_checks"][-1]["name"] == "frozen_reliability"
    candidate_telemetry = {}
    result = run_optimizer("rlm", settings, **options, output=qualified, **replay)
    assert len(compile_splits) == 2
    assert evaluation_splits[-2:] == [{"holdout"}, {"holdout"}]
    assert result.report["eligible"] and result.saved
    assert qualified.read_bytes() == original
    assert result.report["budget"]["search_metric_calls"] is None
