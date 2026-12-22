"""What GEPA sees of a rollout, and how it picks components."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import dspy
import pytest
from support.optimizer import BRANCH_URL, exact_holdout, run_optimizer, write_jsonl

from fleet_rlm import evals, llm, optimize
from fleet_rlm.config import Settings
from fleet_rlm.evals import judge
from fleet_rlm.opt_spec import WorkerSpec


def test_strict_checkpoint_resume_requires_known_objective(tmp_path):
    spec = WorkerSpec(target="rlm", database_url=BRANCH_URL)
    optimize.rlm_gepa.bind_gepa_log_dir(tmp_path, spec)
    (tmp_path / "gepa_state.bin").write_bytes(b"strict checkpoint")
    optimize.rlm_gepa.bind_gepa_log_dir(tmp_path, spec)
    marker = tmp_path / "gepa-objective.txt"
    marker.unlink()
    with pytest.raises(ValueError, match="objective.*fresh --log-dir"):
        optimize.rlm_gepa.bind_gepa_log_dir(tmp_path, spec)
    assert not marker.exists()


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
    base = evals.rlm_metric(gold, pred)
    trace = [(None, {}, {"code": "SUBMIT(answer)"})]
    assert evidence in base.feedback
    for name in ("rlm.generate_action", "rlm.extract"):
        result = evals.rlm_metric(gold, pred, pred_name=name, pred_trace=trace)
        assert result.feedback.startswith(base.feedback + " ")
        assert result.score == base.score
    action = evals.rlm_metric(gold, pred, pred_name="generate_action", pred_trace=trace)
    assert "[Error] ValueError: bad row" in action.feedback
    for name, selected, diagnostics in (
        ("other", trace, True),
        ("rlm.generate_action", None, True),
        ("rlm.extract", [], True),
        ("rlm.generate_action", trace, False),
    ):
        result = evals.rlm_metric(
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
    result = evals.rlm_metric(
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
            metric=evals.rlm_metric,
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
    progress = optimize.rlm_gepa.GepaProgress(None, None, budget)
    with dspy.context(lm=DummyLM([{"plan": "Submit", "code": "SUBMIT('41')"}] * budget)):
        compiled = optimize.rlm_gepa.compile_rlm_candidate(
            student,
            WorkerSpec(
                target="rlm",
                database_url=BRANCH_URL,
                gepa_component_selector=selector,
                num_threads=1,
            ),
            trainset=[case],
            valset=[case],
            judge_lm=None,
            reflection_lm=DummyLM(
                [{"new_instruction": "Check the row count before submission."}] * budget
            ),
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
    progress = optimize.rlm_gepa.GepaProgress(None, None, 24)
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
    student = optimize.offline.OfflineWorkspaceProgram(settings, sub_lm=lm)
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
        optimize.rlm_gepa.compile_rlm_candidate(
            student,
            WorkerSpec(
                target="rlm",
                database_url=BRANCH_URL,
                gepa_variant=variant,
                num_threads=1,
                seed=7,
            ),
            trainset=[case],
            valset=[case],
            judge_lm=None,
            reflection_lm=lm,
            progress=optimize.rlm_gepa.GepaProgress(None, None, 9),
        )


def test_native_predictor_feedback_shares_one_judge_result(monkeypatch):
    calls = []

    def judged(*_args):
        calls.append(True)
        return 0.82, "Useful source and caveat."

    monkeypatch.setattr(judge, "_judge_rubric", judged)
    gold = dspy.Example(verifier={"type": "rubric"})
    pred = dspy.Prediction(
        answer="Checked evidence", telemetry={"root_actions": 3, "python_errors": 1}
    )
    base = evals.rlm_metric(gold, pred, objectives=True)
    action = evals.rlm_metric(
        gold, pred, pred_name="rlm.generate_action", pred_trace=[(None, {}, pred)], objectives=True
    )
    extract = evals.rlm_metric(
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


def test_gepa_telemetry_gate_checks_instruction_diffs_candidate_history_and_scrubbing(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dataset = write_jsonl(
        tmp_path / "rlm_telemetry.jsonl",
        [
            {"id": "tr1", "lineage": "l1", "split": "train", "task": "T1", "answer": "A1"},
            {"id": "va1", "lineage": "l2", "split": "val", "task": "V1", "answer": "VA1"},
            exact_holdout("ho-block", "l3", "Blocking task", "EXACT", blocking=True),
            exact_holdout("ho-fix", "l4", "Fixable task", "FIXED"),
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

    monkeypatch.setattr(llm, "settings_lm", lambda _s, name: dspy.LM(name, api_key="offline"))
    monkeypatch.setattr(dspy, "GEPA", FakeGEPAWithStats)
    monkeypatch.setattr(dspy, "Evaluate", FakeEvaluate)

    progress_file = tmp_path / "gepa_progress.jsonl"
    result = run_optimizer(
        "rlm",
        settings,
        dataset=dataset,
        output=tmp_path / "gepa_forced.json",
        holdout_repeats=1,
        local_interpreter=True,
        force=True,
        progress_file=progress_file,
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
    assert optimize.rlm_gepa.extract_gepa_candidate_history(None) == []
    assert optimize.rlm_gepa.extract_gepa_candidate_history(SimpleNamespace()) == []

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
                BRANCH_URL,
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
