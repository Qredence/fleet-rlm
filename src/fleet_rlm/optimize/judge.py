"""Score an answer against a rubric with a model."""

import json
from functools import partial
from typing import Annotated, cast

import dspy
from dspy import AdapterParseError
from pydantic import Field, TypeAdapter

from fleet_rlm.optimize.datasets import RubricVerifier

type RubricScore = Annotated[float, Field(strict=True, ge=0, le=1, allow_inf_nan=False)]


class _RubricJudge(dspy.Signature):
    """Evaluate a workspace agent's answer against explicit rubric criteria.

    Score strictly on groundedness, completeness, citation/evidence fidelity, and caveat handling.
    """

    task: str = dspy.InputField()
    reference_answer: str = dspy.InputField()
    criteria: list[str] = dspy.InputField()
    candidate_answer: str = dspy.InputField()
    critique: str = dspy.OutputField(desc="Concise diagnostic critique naming strengths and gaps.")
    score: RubricScore = dspy.OutputField(desc="Numeric quality score between 0.0 and 1.0.")


class _RubricAdapter(dspy.JSONAdapter):
    def parse(self, signature: type[dspy.Signature], completion: str) -> dict[str, str | float]:
        # DSPy's JSONAdapter coerces JSON strings before field validation.
        try:
            fields = json.loads(completion)
            if not isinstance(fields, dict):
                raise ValueError("Expected a JSON object")
            score = _SCORE.validate_python(fields["score"])
            return {"score": score, "critique": str(fields["critique"])}
        except (ValueError, KeyError) as error:
            raise AdapterParseError(
                type(self).__name__,
                # DSPy's adapter signatures are classes despite this constructor's annotation.
                cast(dspy.Signature, signature),
                completion,
                message="Expected a numeric rubric score",
            ) from error


_SCORE = TypeAdapter(RubricScore)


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

    call = partial(
        dspy.Predict(_RubricJudge),
        task=task,
        reference_answer=expected_raw,
        criteria=criteria or ["Groundedness, completeness, citation fidelity, and caveats."],
        candidate_answer=actual_raw,
        lm=resolved_judge,
        config={"cache": False},
    )
    with dspy.context(lm=resolved_judge, adapter=_RubricAdapter(), disable_history=True):
        try:
            judged = call()
        except AdapterParseError:
            try:
                judged = call()
            except AdapterParseError:
                return 0.0, "Judge output could not be parsed"
    judge_score = float(judged.score)
    critique = str(getattr(judged, "critique", "") or "").strip()
    return judge_score, critique


def verify_rubric(
    gold: dspy.Example,
    verifier: RubricVerifier,
    expected_raw: str,
    actual_raw: str,
    judge_lm: dspy.BaseLM | None,
) -> tuple[float, bool, str]:
    if not actual_raw:
        return 0.0, False, "Rubric check failed: empty answer."
    actual_folded = actual_raw.casefold()
    for claim in verifier.forbidden_claims:
        if claim.casefold() in actual_folded:
            return 0.0, False, f"Rubric check failed: matched forbidden claim {claim!r}."

    missing_facts = [
        fact for fact in verifier.required_facts if fact.casefold() not in actual_folded
    ]
    missing_urls = [url for url in verifier.required_urls if url not in actual_raw]

    total_guards = len(verifier.required_facts) + len(verifier.required_urls)
    missing = len(missing_facts) + len(missing_urls)
    guard_ratio = (total_guards - missing) / total_guards if total_guards else 1.0
    judge_score, critique = (
        _judge_rubric(
            str(getattr(gold, "task", "")), expected_raw, actual_raw, verifier.criteria, judge_lm
        )
        if guard_ratio
        else (0.0, "Judge skipped because no required evidence matched.")
    )
    combined = round(judge_score * guard_ratio, 6)

    notes: list[str] = [f"Rubric score={combined:.2f} (judge={judge_score:.2f})."]
    if critique:
        notes.append(critique)
    if missing_facts:
        notes.append(f"Missing required facts: {missing_facts[:4]}.")
    if missing_urls:
        notes.append(f"Missing required URLs: {missing_urls[:4]}.")
    passed = combined >= 0.7 and not missing_facts and not missing_urls
    return combined, passed, " ".join(notes)
