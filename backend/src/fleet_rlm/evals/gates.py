"""Decide whether holdout evidence qualifies a candidate."""

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

import dspy

from ..datasets import example_lineage
from ..dspy_internals import ScoreWithFeedback
from .metrics import RlmCaseOutcome


@dataclass(frozen=True, slots=True)
class HoldoutEvidence:
    score: float | None
    rows: list[dict[str, Any]]
    issues: list[str]

    @property
    def complete(self) -> bool:
        return self.score is not None and not self.issues


def _holdout_key(example: dspy.Example) -> tuple[str, int]:
    return example.case_id, example.eval_repeat


def holdout_evidence(examples: Sequence[dspy.Example], result: Any) -> HoldoutEvidence:
    """Project native results onto the expected cases without re-running a metric."""
    expected = {_holdout_key(example): example for example in examples}
    issues = []
    if len(expected) != len(examples):
        issues.append("Duplicate case and repeat in the holdout dataset")
    scores = defaultdict(list)
    for item in getattr(result, "results", None) or ():
        if not isinstance(item, (tuple, list)) or len(item) != 3:
            issues.append("Malformed result from DSPy Evaluate")
            continue
        example, _, score = item
        if not isinstance(example, dspy.Example):
            issues.append("DSPy Evaluate result is missing its example")
            continue
        key = (getattr(example, "case_id", None), getattr(example, "eval_repeat", None))
        if key in expected:
            scores[key].append(score)
        else:
            issues.append(f"Unexpected holdout result for {key[0]} repeat {key[1]}")

    rows: list[dict[str, Any]] = []
    for (case_id, repeat), example in expected.items():
        metrics = scores[(case_id, repeat)]
        metric = metrics[0] if len(metrics) == 1 else None
        outcome = metric.get("outcome") if isinstance(metric, ScoreWithFeedback) else None
        row = {
            "case_id": case_id,
            "lineage": example_lineage(example),
            "family": getattr(example, "family", None),
            "split": getattr(example, "split", None),
            "repeat": repeat,
            "blocking": bool(getattr(example, "blocking", False)),
        }
        if (
            not isinstance(metric, ScoreWithFeedback)
            or not isinstance(outcome, RlmCaseOutcome)
            or not 0 <= outcome.score <= 1
            or not 0 <= outcome.correctness <= 1
            or outcome.score != metric.score
        ):
            issue = "duplicate" if len(metrics) > 1 else "missing or invalid"
            issues.append(f"Holdout evidence is {issue} for {case_id} repeat {repeat}")
            rows.append(
                dict(row, evidence=issue, score=None, correctness=None, passed=None, telemetry={})
            )
            continue
        rows.append(
            dict(
                row,
                evidence="measured",
                score=outcome.score,
                correctness=outcome.correctness,
                passed=outcome.passed,
                feedback=outcome.feedback,
                telemetry=outcome.telemetry,
            )
        )
    score = getattr(result, "score", None)
    if not isinstance(score, (int, float)) or isinstance(score, bool) or not 0 <= score <= 100:
        issues.append("DSPy did not return a valid holdout score")
        score = None
    return HoldoutEvidence(score, rows, issues)


def summarize_holdout(rows: Sequence[Mapping[str, Any]]) -> dict[str, float]:
    total = len(rows)
    telemetry = [row["telemetry"] for row in rows]
    return {
        "pass_rate": round(sum(row["passed"] is True for row in rows) / total, 6),
        "correctness": round(sum(float(row["correctness"]) for row in rows) / total, 6),
        "submit_rate": round(
            sum(item.get("completion") == "submit" for item in telemetry) / total, 6
        ),
        "mean_actions": round(
            sum(int(item.get("root_actions") or 0) for item in telemetry) / total, 6
        ),
        "py_errors": float(sum(int(item.get("python_errors") or 0) for item in telemetry)),
    }


def summarize_families(rows: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    grouped = defaultdict(list)
    for row in rows:
        family = f"{row.get('split') or 'eval'}.{row.get('family') or 'general'}"
        grouped[family].append(row)
    summaries = {}
    for family, members in grouped.items():
        measured = [row for row in members if row["passed"] is not None]
        latencies = [
            elapsed
            for row in measured
            if (elapsed := row["telemetry"].get("elapsed_ms")) is not None
        ]
        summaries[family] = {
            "expected": len(members),
            "measured": len(measured),
            "failed": [row["case_id"] for row in measured if row["passed"] is False],
            "mean_elapsed_ms": sum(latencies) / len(latencies) if latencies else None,
            **(summarize_holdout(measured) if measured else {}),
        }
    return summaries


def verify_frozen_search(
    search: Mapping[str, Any],
    *,
    candidate_sha256: str | None,
    provenance: Mapping[str, Any],
    incumbent: Mapping[str, Any],
    models: Mapping[str, Any],
) -> None:
    if (
        search.get("evaluation_mode") != "search"
        or search.get("saved") is not True
        or search.get("candidate_sha256") != candidate_sha256
        or search.get("rlm_incumbent") != incumbent
        or search.get("models") != models
        or search.get("holdout_evidence", {}).get("complete") is not True
        or search.get("provenance", {}).get("search_binding") != provenance["search_binding"]
    ):
        raise ValueError("Frozen candidate or search configuration mismatch")


def verify_independence(
    splits: Mapping[str, Sequence[dspy.Example]],
    provenance: Mapping[str, Any],
    verified_ground_truth: bool,
    search: Mapping[str, Any],
) -> None:
    """The splitter already rejects shared lineages. Also check actual fixture bytes."""
    if "fleet-challenge-v1" in provenance["benchmarks"]:
        raise ValueError("Fleet Challenge v1 is experimental only")
    if not verified_ground_truth or any(
        not example_lineage(ex) for cases in splits.values() for ex in cases
    ):
        raise ValueError("Frozen qualification requires verified, lineage-separated examples")
    if (
        search.get("instructions_changed") is not True
        or search.get("paired_regressions") != []
        or search.get("verified_ground_truth") is not True
    ):
        raise ValueError(
            "Frozen qualification requires a changed, non-regressing validation candidate"
        )
    fixtures = provenance["fixtures_sha256"]
    development = {
        fixtures.get(ex.case_id) for split in ("train", "val") for ex in splits[split]
    } - {None}
    if any(fixtures.get(ex.case_id) in development for ex in splits["holdout"]):
        raise ValueError("Frozen qualification reuses development fixtures")


@dataclass(frozen=True, slots=True)
class GateCheck:
    """One condition a candidate must meet, with the values that decided it."""

    name: str
    label: str
    passed: bool
    actual: Any
    threshold: Any
    reason: str


def rlm_gate_checks(
    *,
    instructions_changed: bool,
    baseline_score: float,
    optimized_score: float,
    baseline_correctness: float,
    candidate_correctness: float,
    blocking_failure_count: int,
    paired_regression_count: int,
    split_label: str,
) -> list[GateCheck]:
    score_label = f"{split_label.capitalize()} score"
    score_improved = optimized_score > baseline_score
    correctness_ok = candidate_correctness >= baseline_correctness
    zero_blocking = blocking_failure_count == 0
    zero_regressions = paired_regression_count == 0
    return [
        GateCheck(
            name="instructions_changed",
            label="Instructions changed from baseline",
            passed=instructions_changed,
            actual=instructions_changed,
            threshold=True,
            reason=(
                "Compiled program modified instructions or module source"
                if instructions_changed
                else "Compiled program instructions are identical to baseline"
            ),
        ),
        GateCheck(
            name="holdout_score_improved",
            label=f"{score_label} improved over baseline",
            passed=score_improved,
            actual=optimized_score,
            threshold=f"> {baseline_score:.2f}",
            reason=(
                f"{score_label} improved from {baseline_score:.2f} to {optimized_score:.2f}"
                if score_improved
                else f"{score_label} {optimized_score:.2f} did not beat "
                f"baseline {baseline_score:.2f}"
            ),
        ),
        GateCheck(
            name="correctness_non_regression",
            label="Correctness did not regress",
            passed=correctness_ok,
            actual=candidate_correctness,
            threshold=f">= {baseline_correctness:.4f}",
            reason=(
                f"Correctness {candidate_correctness:.4f} >= baseline {baseline_correctness:.4f}"
                if correctness_ok
                else f"Correctness regressed from {baseline_correctness:.4f} "
                f"to {candidate_correctness:.4f}"
            ),
        ),
        GateCheck(
            name="zero_blocking_failures",
            label="Zero blocking case failures",
            passed=zero_blocking,
            actual=blocking_failure_count,
            threshold=0,
            reason=(
                f"All blocking {split_label} cases passed"
                if zero_blocking
                else f"{blocking_failure_count} blocking {split_label} failure(s) detected"
            ),
        ),
        GateCheck(
            name="zero_paired_regressions",
            label="Zero paired case regressions",
            passed=zero_regressions,
            actual=paired_regression_count,
            threshold=0,
            reason=(
                f"No {split_label} case pass rate regressed vs baseline"
                if zero_regressions
                else f"{paired_regression_count} {split_label} case(s) regressed vs baseline"
            ),
        ),
    ]


def _group_case_rows(
    rows: Sequence[Mapping[str, Any]],
) -> dict[str, list[Mapping[str, Any]]]:
    grouped: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for row in rows:
        grouped[str(row["case_id"])].append(row)
    return grouped


def _case_rates(rows: Sequence[Mapping[str, Any]]) -> tuple[float, float, float]:
    count = len(rows)
    return (
        sum(float(row["score"]) for row in rows) / count,
        sum(float(row["correctness"]) for row in rows) / count,
        sum(bool(row["passed"]) for row in rows) / count,
    )


def rlm_case_report(
    baseline_rows: Sequence[Mapping[str, Any]],
    candidate_rows: Sequence[Mapping[str, Any]],
    holdout_examples: Sequence[dspy.Example],
    *,
    blocking_failures: Sequence[Mapping[str, Any]],
    limit: int = 50,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Summarize two complete arms measured on the same case-and-repeat schedule."""
    examples_by_id = {str(ex.case_id): ex for ex in holdout_examples}
    base_by_id = _group_case_rows(baseline_rows)
    cand_by_id = _group_case_rows(candidate_rows)

    blocking_failed_ids = {str(row.get("case_id")) for row in blocking_failures}
    regressions: list[dict[str, Any]] = []
    deltas: list[dict[str, Any]] = []
    for case_id, b_rows in sorted(base_by_id.items()):
        c_rows = cand_by_id[case_id]
        b_score, b_corr, b_pass = _case_rates(b_rows)
        c_score, c_corr, c_pass = _case_rates(c_rows)
        paired_regression = c_pass < b_pass
        if paired_regression:
            regressions.append(
                {
                    "case_id": case_id,
                    "baseline_pass_rate": round(b_pass, 6),
                    "candidate_pass_rate": round(c_pass, 6),
                }
            )

        preview = str(examples_by_id[case_id].task or "")[:180]
        blocking_failed = case_id in blocking_failed_ids

        if paired_regression or blocking_failed or c_score < b_score:
            outcome: Literal["fixed", "regressed", "unchanged"] = "regressed"
        elif c_pass > b_pass or c_score > b_score:
            outcome = "fixed"
        else:
            outcome = "unchanged"

        b_fb = next((str(r.get("feedback") or "") for r in b_rows if r.get("feedback")), "")
        c_fb = next(
            (
                str(r.get("feedback") or "")
                for r in c_rows
                if not r.get("passed") and r.get("feedback")
            ),
            next((str(r.get("feedback") or "") for r in c_rows if r.get("feedback")), ""),
        )
        deltas.append(
            {
                "case_id": case_id,
                "lineage": b_rows[0]["lineage"],
                "input_preview": preview,
                "blocking": b_rows[0]["blocking"],
                "blocking_failed": blocking_failed,
                "paired_regression": paired_regression,
                "baseline_score": round(b_score, 6),
                "candidate_score": round(c_score, 6),
                "baseline_correctness": round(b_corr, 6),
                "candidate_correctness": round(c_corr, 6),
                "baseline_pass_rate": round(b_pass, 6),
                "candidate_pass_rate": round(c_pass, 6),
                "delta": round(c_score - b_score, 6),
                "repeats": len(c_rows),
                "outcome": outcome,
                "baseline_feedback": b_fb[:240],
                "candidate_feedback": c_fb[:240],
            }
        )

    def sort_key(item: Mapping[str, Any]) -> tuple[int, float, str]:
        if item["blocking_failed"]:
            rank = 0
        elif item["paired_regression"]:
            rank = 1
        elif item["outcome"] == "regressed":
            rank = 2
        elif item["outcome"] == "fixed":
            rank = 3
        else:
            rank = 4
        return (rank, -abs(float(item["delta"])), str(item["case_id"]))

    deltas.sort(key=sort_key)
    return deltas[:limit], regressions
