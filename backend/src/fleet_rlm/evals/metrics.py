"""Turn one evaluated case into the score and feedback DSPy uses."""

import ast
import json
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any

import dspy

from ..datasets import LabelCountVerifier, parse_verifier
from ..dspy_internals import ScoreWithFeedback
from .verifiers import (
    DuplicateKeyError,
    evaluate_verifier,
    load_strict_json,
    normalize_artifact_key,
)

_ITERATION_LIMIT_MULTIPLIER = 0.75
_PYTHON_ERROR_PENALTY = 0.05
_MAX_PYTHON_ERROR_PENALTY = 0.15
_REPEATED_OPEN_PENALTY = 0.05
_MAX_REPEATED_OPEN_PENALTY = 0.10
_ACTION_BUDGET_PENALTY = 0.05


@dataclass(frozen=True, slots=True)
class RlmCaseOutcome:
    score: float
    correctness: float
    passed: bool
    feedback: str
    blocking: bool
    telemetry: dict[str, Any]


def telemetry_dict(pred: Any) -> dict[str, Any]:
    raw = getattr(pred, "telemetry", None)
    telemetry: dict[str, Any] = {}
    if isinstance(raw, Mapping):
        telemetry = dict(raw)
    elif hasattr(raw, "__dataclass_fields__"):
        telemetry = asdict(raw)
    elif raw is not None:
        telemetry = {
            key: getattr(raw, key)
            for key in (
                "root_actions",
                "child_rlms",
                "sub_lm_queries",
                "python_errors",
                "web_calls",
                "repeated_web_opens",
                "web_exhausted",
                "completion",
                "error_samples",
                "elapsed_ms",
            )
            if hasattr(raw, key)
        }
    if isinstance(pred, dspy.Prediction) and (usage := pred.get_lm_usage()):
        telemetry["lm_usage"] = usage
    return telemetry


def label_count_evidence(
    expected: Mapping[str, str],
    payload: bytes | str | None,
    answer: str,
    *,
    label: str,
    count_key: str,
) -> dict[str, Any]:
    """Reconcile the observed artifact with source IDs independently of the final answer."""
    duplicate = False
    try:
        labels = load_strict_json(payload) if payload else None
    except (ValueError, RecursionError) as error:
        duplicate = isinstance(error, DuplicateKeyError)
        labels = None
    try:
        result = load_strict_json(answer)
    except (ValueError, RecursionError):
        result = None
    submitted = (
        result[count_key] if isinstance(result, dict) and set(result) == {count_key} else None
    )
    schema = type(submitted) is int
    valid = isinstance(labels, dict) and all(
        isinstance(v, str) and v.strip() for v in labels.values()
    )
    missing = extra = wrong = counted = accuracy = None
    if isinstance(labels, dict):
        missing = len(expected.keys() - labels.keys())
        extra = len(labels.keys() - expected.keys())
        wrong = sum(labels[k] != expected[k] for k in expected.keys() & labels.keys())
        accuracy = (len(expected) - missing - wrong) / len(expected)
        if valid and missing == extra == 0:
            counted = sum(v == label for v in labels.values())
    coverage = counted is not None
    matches = submitted == counted if coverage and schema else None
    return {
        "passed": coverage and wrong == 0 and matches is True,
        "rows": len(expected),
        "coverage": coverage,
        "invalid_artifact": not valid,
        "duplicate_keys": duplicate,
        "missing": missing,
        "extra": extra,
        "wrong_labels": wrong,
        "row_accuracy": accuracy,
        "schema_valid": schema,
        "count_matches_artifact": matches,
        "verified_count": counted if wrong == 0 else None,
        "submitted_count": submitted if schema else None,
    }


def _evaluate_rlm_case(
    gold: dspy.Example,
    pred: Any,
    *,
    judge_lm: dspy.BaseLM | None = None,
    graded: bool = False,
) -> RlmCaseOutcome:
    verifier = parse_verifier(getattr(gold, "verifier", None))
    blocking = bool(getattr(gold, "blocking", False))
    telemetry = telemetry_dict(pred)
    if isinstance(verifier, LabelCountVerifier):
        path = normalize_artifact_key(verifier.path)
        artifacts = getattr(pred, "artifacts", {}) or {}
        evidence = label_count_evidence(
            verifier.labels,
            artifacts.get(path),
            str(getattr(pred, "answer", "")),
            label=verifier.label,
            count_key=verifier.count_key,
        )
        telemetry["classification"] = evidence
        passed = evidence["passed"]
        correctness = (
            evidence["row_accuracy"]
            if graded and evidence["count_matches_artifact"]
            else float(passed)
        )
        correctness_feedback = f"Label reconciliation: {json.dumps(evidence)}"
    else:
        correctness, passed, correctness_feedback = evaluate_verifier(
            gold, pred, verifier, judge_lm=judge_lm
        )

    if correctness <= 0.0:
        return RlmCaseOutcome(
            score=0.0,
            correctness=0.0,
            passed=False,
            feedback=correctness_feedback,
            blocking=blocking,
            telemetry=telemetry,
        )

    score = correctness
    notes: list[str] = [correctness_feedback]

    completion = telemetry.get("completion")
    if completion == "iteration_limit":
        score *= _ITERATION_LIMIT_MULTIPLIER
        notes.append(
            "Hit iteration limit instead of calling SUBMIT cleanly; budget actions earlier."
        )

    python_errors = int(telemetry.get("python_errors") or 0)
    if python_errors > 0:
        py_penalty = min(_MAX_PYTHON_ERROR_PENALTY, _PYTHON_ERROR_PENALTY * python_errors)
        score -= py_penalty
        samples = telemetry.get("error_samples") or []
        sample_hint = f" (e.g. {samples[0]})" if samples else ""
        notes.append(
            f"Encountered {python_errors} avoidable Python error(s) "
            f"(-{py_penalty:.2f}){sample_hint}."
        )

    repeated_web_opens = int(telemetry.get("repeated_web_opens") or 0)
    if repeated_web_opens > 0:
        web_penalty = min(_MAX_REPEATED_OPEN_PENALTY, _REPEATED_OPEN_PENALTY * repeated_web_opens)
        score -= web_penalty
        notes.append(
            f"Reopened {repeated_web_opens} previously opened URL(s) (-{web_penalty:.2f}); "
            "reuse extracted content."
        )

    if telemetry.get("web_exhausted") and completion == "iteration_limit":
        notes.append("Web allowance ran out without a clean SUBMIT synthesis.")

    max_expected_actions = getattr(gold, "max_expected_actions", None)
    root_actions = int(telemetry.get("root_actions") or 0)
    if isinstance(max_expected_actions, int) and root_actions > max_expected_actions:
        score -= _ACTION_BUDGET_PENALTY
        notes.append(
            f"Used {root_actions} root actions "
            f"(target <= {max_expected_actions}, -{_ACTION_BUDGET_PENALTY:.2f})."
        )

    final_score = max(0.0, min(1.0, round(score, 6)))
    return RlmCaseOutcome(
        score=final_score,
        correctness=round(correctness, 6),
        passed=passed,
        feedback=" ".join(notes),
        blocking=blocking,
        telemetry=telemetry,
    )


def rlm_metric(
    gold: dspy.Example,
    pred: Any,
    trace: Any = None,
    pred_name: str | None = None,
    pred_trace: Any = None,
    program_trace: Any = None,
    *,
    judge_lm: dspy.BaseLM | None = None,
    diagnostics: bool = True,
    objectives: bool = False,
    graded: bool = False,
) -> ScoreWithFeedback:
    """Verifier-first hybrid GEPA metric combining correctness with execution discipline."""
    cached = getattr(pred, "_fleet_rlm_outcome", None)
    if cached is not None and cached[0] is gold and cached[1] is judge_lm and cached[3] == graded:
        outcome = cached[2]
    else:
        outcome = _evaluate_rlm_case(gold, pred, judge_lm=judge_lm, graded=graded)
        if isinstance(pred, dspy.Prediction):
            # Native GEPA reuses this prediction when requesting component feedback.
            pred._fleet_rlm_outcome = (gold, judge_lm, outcome, graded)
    feedback = (
        _predictor_feedback(pred_name, pred_trace, outcome) if diagnostics else outcome.feedback
    )
    scores = {
        "correctness": outcome.correctness,
        "verified_efficiency": outcome.correctness
        / (1 + (outcome.telemetry.get("root_actions") or 0) / 10),
    }
    return ScoreWithFeedback(
        score=outcome.score,
        feedback=feedback,
        outcome=outcome,
        objective_scores=scores if objectives else None,
    )


def _predictor_feedback(pred_name: str | None, pred_trace: Any, outcome: RlmCaseOutcome) -> str:
    component = (pred_name or "").rpartition(".")[-1]
    if not pred_trace:
        return outcome.feedback
    if component == "extract":
        return (
            f"{outcome.feedback} Extraction produced the final output "
            "after the action loop reached its iteration limit."
        )
    if component != "generate_action":
        return outcome.feedback

    output = pred_trace[-1][2]
    code = output.get("code") if isinstance(output, (Mapping, dspy.Prediction)) else None
    notes = []
    if isinstance(code, str):
        fenced = re.search(r"```(?:python|py)?[^\S\n]*\n(.*?)```", code, re.IGNORECASE | re.DOTALL)
        try:
            syntax = ast.parse((fenced[1] if fenced else code).strip())
        except (SyntaxError, ValueError):
            pass
        else:
            if any(
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "SUBMIT"
                for node in ast.walk(syntax)
            ):
                notes.append("The generated action contains a SUBMIT call.")
    telemetry = outcome.telemetry
    counts = [
        f"{label} {telemetry[key]}"
        for key, label in (("root_actions", "Root actions"), ("python_errors", "Python errors"))
        if telemetry.get(key) is not None
    ]
    if counts:
        notes.append(", ".join(counts) + ".")
    samples = telemetry.get("error_samples")
    if samples and samples[0] not in outcome.feedback:
        notes.append(f"Recorded execution error: {samples[0]}")
    return " ".join([outcome.feedback, *notes])


def decision_value(value: Any) -> Any:
    return getattr(value, "value", value)


def decision_probability(value: Any) -> float | None:
    prob = getattr(value, "probability", None)
    if isinstance(prob, (int, float)) and not isinstance(prob, bool):
        return float(prob)
    return None


def skill_sets(gold: dspy.Example, pred: Any) -> tuple[set[str], set[str], set[str]]:
    expected = set(gold.expected_skills)
    actual = {*gold.pinned_skills, *pred.selected_skills}
    return expected, actual, actual.intersection(gold.forbidden_skills)


def skill_metric(gold: dspy.Example, pred: Any, trace: Any = None) -> float:
    """Full-set F1, with explicit exclusions scoring zero."""
    expected, actual, forbidden = skill_sets(gold, pred)
    if forbidden:
        return 0.0
    count = len(expected) + len(actual)
    return 2 * len(expected & actual) / count if count else 1.0


def memory_metric(gold: dspy.Example, pred: Any, trace: Any = None) -> float:
    """Precision-tilted score in [0.0, 1.0] for MemoryGate (worth_saving, action, scope)."""
    pred_worth = bool(decision_value(getattr(pred, "worth_saving", False)))
    pred_action = decision_value(getattr(pred, "action", None))
    pred_scope = decision_value(getattr(pred, "scope", None))
    gold_worth = bool(getattr(gold, "worth_saving", False))

    if not gold_worth:
        return 1.0 if (not pred_worth or pred_action == "skip") else 0.0
    if not pred_worth or pred_action == "skip":
        return 0.0
    score = 0.4
    if pred_action == getattr(gold, "action", None):
        score += 0.3
    if pred_scope == getattr(gold, "scope", None):
        score += 0.3
    return round(score, 6)
