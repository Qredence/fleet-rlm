"""Score an answer against a rubric with a model."""

import math
from collections.abc import Mapping
from typing import Any

import dspy


class _RubricJudge(dspy.Signature):
    """Evaluate a workspace agent's answer against explicit rubric criteria.

    Score strictly on groundedness, completeness, citation/evidence fidelity, and caveat handling.
    """

    task: str = dspy.InputField()
    reference_answer: str = dspy.InputField()
    criteria: list[str] = dspy.InputField()
    candidate_answer: str = dspy.InputField()
    score: float = dspy.OutputField(desc="Numeric quality score between 0.0 and 1.0.")
    critique: str = dspy.OutputField(desc="Concise diagnostic critique naming strengths and gaps.")


def _judge_rubric(
    task: str,
    expected_raw: str,
    actual_raw: str,
    criteria: list[str],
    judge_lm: dspy.BaseLM | None,
) -> tuple[float, str]:
    resolved_judge = judge_lm if judge_lm is not None else getattr(dspy.settings, "lm", None)
    if resolved_judge is None:
        raise ValueError(
            "Rubric verifier requires a configured judge_lm or active dspy.settings.lm"
        )

    judge = dspy.Predict(_RubricJudge)
    with dspy.context(lm=resolved_judge):
        judged = judge(
            task=task,
            reference_answer=expected_raw,
            criteria=criteria or ["Groundedness, completeness, citation fidelity, and caveats."],
            candidate_answer=actual_raw,
            lm=resolved_judge,
            config={"cache": False},
        )
    raw_score = getattr(judged, "score", 0.0)
    try:
        judge_score = float(raw_score)
    except (TypeError, ValueError):
        judge_score = 0.0
    if not math.isfinite(judge_score):
        judge_score = 0.0
    judge_score = max(0.0, min(1.0, judge_score))
    critique = str(getattr(judged, "critique", "") or "").strip()
    return judge_score, critique


def verify_rubric(
    gold: dspy.Example,
    verifier: Mapping[str, Any],
    expected_raw: str,
    actual_raw: str,
    judge_lm: dspy.BaseLM | None,
) -> tuple[float, bool, str]:
    if not actual_raw:
        return 0.0, False, "Rubric check failed: empty answer."
    required_facts = [str(p) for p in verifier.get("required_facts") or ()]
    required_urls = [str(u) for u in verifier.get("required_urls") or ()]
    forbidden_claims = [str(p) for p in verifier.get("forbidden_claims") or ()]
    criteria = [str(c) for c in verifier.get("criteria") or ()]

    actual_folded = actual_raw.casefold()
    for claim in forbidden_claims:
        if claim.casefold() in actual_folded:
            return 0.0, False, f"Rubric check failed: matched forbidden claim {claim!r}."

    missing_facts = [fact for fact in required_facts if fact.casefold() not in actual_folded]
    missing_urls = [u for u in required_urls if u not in actual_raw]

    judge_score, critique = _judge_rubric(
        str(getattr(gold, "task", "")), expected_raw, actual_raw, criteria, judge_lm
    )

    total_guards = len(required_facts) + len(required_urls)
    if total_guards > 0:
        matched_guards = total_guards - len(missing_facts) - len(missing_urls)
        guard_ratio = matched_guards / total_guards
        combined = round(judge_score * guard_ratio, 6)
    else:
        combined = round(judge_score, 6)

    notes: list[str] = [f"Rubric score={combined:.2f} (judge={judge_score:.2f})."]
    if critique:
        notes.append(critique)
    if missing_facts:
        notes.append(f"Missing required facts: {missing_facts[:4]}.")
    if missing_urls:
        notes.append(f"Missing required URLs: {missing_urls[:4]}.")
    passed = combined >= 0.7 and not missing_facts and not missing_urls
    return combined, passed, " ".join(notes)
