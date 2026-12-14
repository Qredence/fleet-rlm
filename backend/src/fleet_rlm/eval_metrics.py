"""Fleet evaluation metrics and task-specific verifiers for native DSPy programs."""

import ast
import io
import json
import math
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

import dspy
from dspy.teleprompt.gepa.gepa_utils import ScoreWithFeedback

from . import skills
from .opt_datasets import valid_label_count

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


def _normalize_text(text: str) -> str:
    return " ".join(text.split()).casefold()


def _strip_json_fences(raw: str) -> str:
    text = raw.strip()
    match = re.fullmatch(r"```(?:json)?\s*\n?(.*?)\n?```", text, flags=re.DOTALL | re.IGNORECASE)
    return match.group(1).strip() if match else text


def _json_equal(actual: Any, expected: Any, *, abs_tol: float = 0.0, path: str = "$") -> list[str]:
    if isinstance(expected, bool):
        if isinstance(actual, bool) and actual == expected:
            return []
        return [f"{path}: expected bool {expected!r}, got {actual!r}"]
    if isinstance(expected, (int, float)):
        return _json_number_diffs(actual, expected, abs_tol, path)
    if isinstance(expected, dict):
        return _json_object_diffs(actual, expected, abs_tol, path)
    if isinstance(expected, list):
        if not isinstance(actual, list):
            return [f"{path}: expected list, got {type(actual).__name__}"]
        if len(actual) != len(expected):
            return [f"{path}: expected list of length {len(expected)}, got {len(actual)}"]
        diffs = []
        for idx, (actual_item, expected_item) in enumerate(zip(actual, expected, strict=True)):
            diffs.extend(
                _json_equal(actual_item, expected_item, abs_tol=abs_tol, path=f"{path}[{idx}]")
            )
        return diffs
    return [] if actual == expected else [f"{path}: expected {expected!r}, got {actual!r}"]


def _json_number_diffs(actual: Any, expected: int | float, abs_tol: float, path: str) -> list[str]:
    if isinstance(actual, bool) or not isinstance(actual, (int, float)):
        return [f"{path}: expected number {expected!r}, got {actual!r}"]
    try:
        finite = math.isfinite(actual) and math.isfinite(expected)
    except OverflowError:
        finite = False
    if not finite:
        return [f"{path}: non-finite number (expected {expected!r}, got {actual!r})"]
    if math.isclose(actual, expected, rel_tol=0.0, abs_tol=abs_tol):
        return []
    return [f"{path}: expected {expected!r} (±{abs_tol}), got {actual!r}"]


def _json_object_diffs(
    actual: Any, expected: dict[str, Any], abs_tol: float, path: str
) -> list[str]:
    if not isinstance(actual, dict):
        return [f"{path}: expected object, got {type(actual).__name__}"]
    diffs: list[str] = []
    missing = sorted(expected.keys() - actual.keys())
    extra = sorted(actual.keys() - expected.keys())
    if missing:
        diffs.append(f"{path}: missing keys {missing}")
    if extra:
        diffs.append(f"{path}: unexpected keys {extra}")
    for key in sorted(expected.keys() & actual.keys()):
        diffs.extend(_json_equal(actual[key], expected[key], abs_tol=abs_tol, path=f"{path}.{key}"))
    return diffs


def _count_sentences(text: str) -> int:
    cleaned = text.strip()
    if not cleaned:
        return 0
    segments = [seg.strip() for seg in re.split(r"(?<=[.!?])(?:\s+|$)", cleaned) if seg.strip()]
    return len(segments)


def _normalize_artifact_key(path: str) -> str:
    cleaned = path.strip().removeprefix("/workspace/").lstrip("/")
    return cleaned


def _verify_png_nonblank(payload: bytes, *, min_size: int = 100) -> tuple[bool, str]:
    from PIL import Image

    try:
        with Image.open(io.BytesIO(payload)) as image:
            if image.format != "PNG":
                return False, f"expected PNG image, got {image.format!r}"
            if min(image.size) < min_size:
                return False, f"PNG dimensions {image.size} smaller than {min_size}px"
            image.verify()
        with Image.open(io.BytesIO(payload)) as image:
            extrema = image.convert("RGB").getextrema()
            nonblank = any(
                isinstance(channel, tuple) and channel[0] != channel[1] for channel in extrema
            )
            if not nonblank:
                return False, "PNG image is blank (uniform pixel values)"
    except Exception as error:
        return False, f"invalid PNG payload ({type(error).__name__}: {error})"
    return True, "valid non-blank PNG"


def _verify_svg_labels(payload: bytes, required_labels: Sequence[str]) -> tuple[bool, str]:
    try:
        root = ElementTree.fromstring(payload)
    except ElementTree.ParseError as error:
        return False, f"invalid SVG XML ({error})"
    labels = {"".join(node.itertext()).strip() for node in root.findall(".//{*}text")}
    missing = [
        label
        for label in required_labels
        if label not in labels and not any(label in text for text in labels)
    ]
    if missing:
        return (
            False,
            f"SVG missing required <text> labels {missing} (found {sorted(labels)[:12]})",
        )
    return True, "all required SVG text labels present"


def _svg_number(node: ElementTree.Element, key: str) -> float:
    value = float(node.attrib[key])
    if not math.isfinite(value):
        raise ValueError(f"Non-finite {key}")
    return value


def _svg_viewport(root: ElementTree.Element) -> tuple[float, float, float, float]:
    dimensions = tuple(
        float(root.get(key, default))
        for key, default in (
            ("width", "300"),
            ("height", "150"),
        )
    )
    if not all(math.isfinite(value) and value > 0 for value in dimensions):
        raise ValueError("Invalid SVG dimensions")
    if "viewBox" in root.attrib:
        x, y, width, height = map(float, re.split(r"[\s,]+", root.attrib["viewBox"].strip()))
    else:
        x, y = 0.0, 0.0
        width, height = dimensions
    if not all(map(math.isfinite, (x, y, width, height))) or min(width, height) <= 0:
        raise ValueError("Invalid SVG viewport")
    return x, y, x + width, y + height


def _svg_bar_bounds(bar: ElementTree.Element) -> tuple[float, float, float, float]:
    x, y, width, height = (_svg_number(bar, key) for key in ("x", "y", "width", "height"))
    return x, y, x + width, y + height


def _verify_svg_bars(payload: bytes, spec: Mapping[str, Any]) -> list[str]:
    """Verify a simple, fixed-axis SVG against independent category/value labels."""
    root = ElementTree.fromstring(payload)
    if root.tag.split("}")[-1] != "svg" or any(
        attr in node.attrib
        for node in root.iter()
        for attr in (
            "transform",
            "clip-path",
            "style",
            "display",
            "visibility",
            "opacity",
            "fill-opacity",
            "mask",
            "filter",
        )
    ):
        return ["unsupported SVG bar geometry"]
    if root.findall(".//{*}style"):
        return ["unsupported SVG stylesheet"]
    bars = root.findall("{*}rect")
    expected = spec["bars"]
    if len(bars) != len(expected):
        return ["incorrect number of plotted bars"]
    labels = {"".join(node.itertext()).strip(): node for node in root.findall("{*}text")}
    if any(bar.get("fill", root.get("fill", "black")) in {"none", "transparent"} for bar in bars):
        return ["bars must have visible fill"]
    left, top, right, bottom = _svg_viewport(root)
    by_x = sorted(map(_svg_bar_bounds, bars))
    if any(not (left <= x < x2 <= right and top <= y <= y2 <= bottom) for x, y, x2, y2 in by_x):
        return ["plotted bars must fit inside the viewport"]
    if any(a[2] > b[0] for a, b in zip(by_x, by_x[1:], strict=False)):
        return ["plotted bars must not overlap"]
    failures = []
    for (x, y, x2, y2), (category, bar_spec) in zip(
        by_x, sorted(expected.items(), key=lambda item: item[1]["x"]), strict=True
    ):
        label = labels.get(category)
        if label is None or not x <= _svg_number(label, "x") <= x2:
            failures.append(f"{category}: wrong or misplaced axis label")
        if not (
            abs(x - bar_spec["x"]) <= 1
            and abs(y2 - spec["baseline"]) <= 1
            and abs(y2 - y - bar_spec["value"] * spec["units_per_value"]) <= 1
        ):
            failures.append(f"{category}: plotted geometry disagrees with source values")
    return failures


def _verify_skill_md(payload: bytes, spec: Mapping[str, Any]) -> tuple[bool, str]:
    max_bytes = int(spec.get("max_bytes", skills.MAX_SKILL_BYTES))
    if len(payload) > max_bytes:
        return False, f"SKILL.md size {len(payload)} exceeds max_bytes={max_bytes}"
    try:
        parsed = skills._parse_skill(payload, Path("SKILL.md"), strict=True)
    except Exception as error:
        return False, f"invalid SKILL.md ({error})"
    expected_name = spec.get("name")
    if isinstance(expected_name, str) and parsed.name != expected_name:
        return False, f"SKILL.md name {parsed.name!r} != expected {expected_name!r}"
    decoded = payload.decode("utf-8", errors="replace")
    required_tokens = [str(token) for token in spec.get("required_tokens") or ()]
    missing = [token for token in required_tokens if token not in decoded]
    if missing:
        return False, f"SKILL.md missing required tokens {missing}"
    forbidden_tokens = [str(token) for token in spec.get("forbidden_tokens") or ()]
    present_forbidden = [token for token in forbidden_tokens if token in decoded]
    if present_forbidden:
        return False, f"SKILL.md contains forbidden tokens {present_forbidden}"
    return True, "valid SKILL.md"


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


def _legacy_token_f1(expected_raw: str, actual_raw: str) -> tuple[float, bool, str]:
    expected = _normalize_text(expected_raw)
    actual = _normalize_text(actual_raw)
    if expected == actual and expected:
        return 1.0, True, "Exact answer match."
    if not expected or not actual:
        return (
            0.0,
            False,
            f"Expected {expected_raw!r}, got {actual_raw!r} (empty answer).",
        )
    expected_tokens = expected.split()
    actual_tokens = actual.split()
    overlap = sum((Counter(expected_tokens) & Counter(actual_tokens)).values())
    if overlap == 0:
        score = 0.0
    else:
        precision = overlap / len(actual_tokens)
        recall = overlap / len(expected_tokens)
        score = 2 * precision * recall / (precision + recall)
    return (
        score,
        score >= 1.0,
        f"Expected {expected_raw!r}, got {actual_raw!r} (token F1={score:.2f}).",
    )


def _verify_json_answer(
    verifier: Mapping[str, Any], expected_raw: str, actual_raw: str
) -> tuple[float, bool, str]:
    strict_json = bool(verifier.get("strict_json", False))
    abs_tol = float(verifier.get("abs_tol", 0.0))
    expected_obj = verifier.get("expected")
    if expected_obj is None:
        expected_obj = json.loads(expected_raw)
    candidate_text = actual_raw if strict_json else _strip_json_fences(actual_raw)
    try:
        actual_obj = load_strict_json(candidate_text)
    except (ValueError, RecursionError) as error:
        mode = "strict JSON" if strict_json else "JSON"
        return (
            0.0,
            False,
            f"Expected valid {mode} answer, failed to parse ({error}).",
        )
    diffs = _json_equal(actual_obj, expected_obj, abs_tol=abs_tol)
    if not diffs:
        return 1.0, True, "JSON verification passed."
    summary = "; ".join(diffs[:6])
    return 0.0, False, f"JSON verification failed: {summary}."


class DuplicateKeyError(ValueError):
    """An object contains repeated keys."""


def load_strict_json(raw: str | bytes) -> Any:
    def unique_object(pairs):
        values = dict(pairs)
        if len(values) != len(pairs):
            raise DuplicateKeyError("duplicate object keys")
        return values

    def reject_constant(value):
        raise ValueError(f"non-finite number {value}")

    def finite_float(value):
        number = float(value)
        if not math.isfinite(number):
            reject_constant(value)
        return number

    return json.loads(
        raw,
        object_pairs_hook=unique_object,
        parse_constant=reject_constant,
        parse_float=finite_float,
    )


def _checklist_constraints(verifier: Mapping[str, Any], actual_raw: str) -> list[str]:
    forbidden = list(verifier.get("forbidden_patterns") or ())
    max_sentences = verifier.get("max_sentences")
    max_words = verifier.get("max_words")
    failures: list[str] = []

    for pattern in forbidden:
        if re.search(str(pattern), actual_raw, re.IGNORECASE):
            failures.append(f"matched forbidden pattern {pattern!r}")
    if max_sentences is not None:
        sentence_count = _count_sentences(actual_raw)
        if sentence_count > int(max_sentences):
            failures.append(f"sentence count {sentence_count} > max_sentences {max_sentences}")
    if max_words is not None:
        word_count = len(actual_raw.split())
        if word_count > int(max_words):
            failures.append(f"word count {word_count} > max_words {max_words}")

    return failures


def _verify_fact_checklist(gold, verifier, actual_raw, attachment_paths):
    required = list(verifier.get("required_patterns") or ())
    if not actual_raw and not (required and attachment_paths):
        return 0.0, False, "Fact checklist failed: empty answer."

    failures = _checklist_constraints(verifier, actual_raw)

    matched = 0
    missing_patterns: list[str] = []
    for item in required:
        alternatives = item if isinstance(item, list) else [item]
        if any(
            re.search(str(pattern), actual_raw, re.IGNORECASE)
            or any(re.fullmatch(str(pattern), path) for path in attachment_paths)
            for pattern in alternatives
        ):
            matched += 1
        else:
            missing_patterns.append(" | ".join(str(pattern) for pattern in alternatives))

    if failures:
        if missing_patterns:
            failures.append(f"missing required patterns {missing_patterns[:4]}")
        return 0.0, False, "Fact checklist failed: " + "; ".join(failures) + "."
    if not required:
        return 1.0, True, "Fact checklist passed."
    if matched == len(required):
        return 1.0, True, "Fact checklist passed."
    if bool(getattr(gold, "blocking", False)):
        return (
            0.0,
            False,
            f"Blocking fact checklist failed: missing {missing_patterns[:4]}.",
        )
    score = matched / len(required)
    return (
        score,
        False,
        f"Fact checklist partial ({matched}/{len(required)}): missing {missing_patterns[:4]}.",
    )


def _check_artifact_media(norm_path, payload, check_spec) -> list[str]:
    artifact_failures: list[str] = []
    if check_spec.get("svg_labels"):
        ok, msg = _verify_svg_labels(payload, list(check_spec["svg_labels"]))
        if not ok:
            artifact_failures.append(f"{norm_path}: {msg}")
    if check_spec.get("png_nonblank"):
        ok, msg = _verify_png_nonblank(payload, min_size=int(check_spec.get("min_size", 100)))
        if not ok:
            artifact_failures.append(f"{norm_path}: {msg}")
    if chart := check_spec.get("svg_bars"):
        try:
            failures = _verify_svg_bars(payload, chart)
        except (ElementTree.ParseError, KeyError, TypeError, ValueError):
            failures = ["invalid SVG bar geometry"]
        artifact_failures.extend(f"{norm_path}: {failure}" for failure in failures)
    return artifact_failures


def _check_artifact_json(norm_path, payload, check_spec) -> list[str]:
    artifact_failures: list[str] = []
    if "json_equals" in check_spec and check_spec["json_equals"] is not None:
        try:
            parsed_json = load_strict_json(payload)
        except (ValueError, RecursionError) as error:
            artifact_failures.append(f"{norm_path}: invalid JSON ({error})")
        else:
            diffs = _json_equal(
                parsed_json,
                check_spec["json_equals"],
                abs_tol=float(check_spec.get("abs_tol", 0.0)),
            )
            if diffs:
                artifact_failures.append(f"{norm_path}: {'; '.join(diffs[:4])}")
    return artifact_failures


def _check_artifact_document(norm_path, payload, check_spec) -> list[str]:
    artifact_failures: list[str] = []
    if check_spec.get("text_contains"):
        decoded = payload.decode("utf-8", errors="replace")
        for needle in check_spec["text_contains"]:
            if str(needle) not in decoded:
                artifact_failures.append(f"{norm_path}: missing text {needle!r}")
    if check_spec.get("text_excludes"):
        decoded = payload.decode("utf-8", errors="replace")
        for needle in check_spec["text_excludes"]:
            if str(needle) in decoded:
                artifact_failures.append(f"{norm_path}: contains forbidden text {needle!r}")
    if "skill_md" in check_spec and isinstance(check_spec["skill_md"], Mapping):
        ok, msg = _verify_skill_md(payload, check_spec["skill_md"])
        if not ok:
            artifact_failures.append(f"{norm_path}: {msg}")
    return artifact_failures


def _artifact_failures(specs, artifact_map) -> list[str]:
    artifact_failures: list[str] = []
    for raw_path, check_spec in specs.items():
        norm_path = _normalize_artifact_key(str(raw_path))
        payload = artifact_map.get(norm_path)
        if payload is None:
            artifact_failures.append(f"missing artifact {norm_path!r}")
            continue
        if not isinstance(check_spec, Mapping):
            continue
        for check in (_check_artifact_media, _check_artifact_json, _check_artifact_document):
            artifact_failures.extend(check(norm_path, payload, check_spec))

    return artifact_failures


def _verify_artifacts(gold, pred, verifier, judge_lm):
    answer_verifier = verifier.get("answer_verifier")
    answer_score = 1.0
    answer_passed = True
    feedback_parts: list[str] = []
    raw_artifacts = getattr(pred, "artifacts", None)
    artifact_map: dict[str, bytes] = {}
    if isinstance(raw_artifacts, Mapping):
        for key, value in raw_artifacts.items():
            artifact_map[_normalize_artifact_key(str(key))] = (
                value if isinstance(value, bytes) else str(value).encode("utf-8")
            )

    specs = verifier.get("artifacts") or {}
    if not isinstance(specs, Mapping):
        raise ValueError("Artifact verifier requires an 'artifacts' mapping")
    if isinstance(answer_verifier, Mapping):
        # WorkspaceTask submits the answer and its attachments in separate fields.
        # Only a declared, collected artifact can supply a checklist path.
        reported = getattr(pred, "artifact_paths", None)
        declared = {_normalize_artifact_key(str(path)) for path in specs}
        attachments = (
            {_normalize_artifact_key(path) for path in reported if isinstance(path, str)}
            if isinstance(reported, (list, tuple))
            else set()
        )
        answer_score, answer_passed, ans_fb = _evaluate_verifier(
            gold,
            pred,
            answer_verifier,
            judge_lm=judge_lm,
            attachment_paths=sorted(attachments.intersection(declared, artifact_map)),
        )
        feedback_parts.append(ans_fb)
    artifact_failures = _artifact_failures(specs, artifact_map)
    if artifact_failures:
        feedback_parts.append("Artifact checks failed: " + "; ".join(artifact_failures) + ".")
        return 0.0, False, " ".join(feedback_parts)
    if answer_score <= 0.0:
        return 0.0, False, " ".join(feedback_parts)
    feedback_parts.append("All artifact checks passed.")
    return answer_score, answer_passed, " ".join(feedback_parts)


def _evaluate_verifier(
    gold: dspy.Example,
    pred: Any,
    verifier: Mapping[str, Any] | None,
    *,
    judge_lm: dspy.BaseLM | None = None,
    attachment_paths: Sequence[str] = (),
) -> tuple[float, bool, str]:
    actual_raw = str(getattr(pred, "answer", "") or "").strip()
    expected_raw = str(getattr(gold, "answer", "") or "").strip()

    if not verifier:
        return _legacy_token_f1(expected_raw, actual_raw)

    if "allowed_urls" in verifier:
        cited = {
            url.rstrip(".,;:!?") for url in re.findall(r"https?://[^\s<>()\[\]\"']+", actual_raw)
        }
        unsupported = cited - set(verifier["allowed_urls"])
        if unsupported:
            return 0.0, False, "Unsupported citations: " + ", ".join(sorted(unsupported)[:4])

    vtype = str(verifier.get("type", "")).strip()
    if vtype == "exact":
        expected = str(
            verifier["expected"] if verifier.get("expected") is not None else expected_raw
        ).strip()
        if actual_raw == expected:
            return 1.0, True, "Exact match passed."
        return 0.0, False, f"Exact match failed: expected {expected!r}, got {actual_raw!r}."

    if vtype == "json":
        return _verify_json_answer(verifier, expected_raw, actual_raw)

    if vtype == "fact_checklist":
        return _verify_fact_checklist(gold, verifier, actual_raw, attachment_paths)

    if vtype == "artifact":
        return _verify_artifacts(gold, pred, verifier, judge_lm)

    if vtype == "rubric":
        return _verify_rubric(gold, verifier, expected_raw, actual_raw, judge_lm)

    raise ValueError(f"Unsupported verifier type: {vtype!r}")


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


def _verify_rubric(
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


def _telemetry_dict(pred: Any) -> dict[str, Any]:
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
    verifier = getattr(gold, "verifier", None)
    blocking = bool(getattr(gold, "blocking", False))
    telemetry = _telemetry_dict(pred)
    if verifier and verifier.get("type") == "label_count":
        path = _normalize_artifact_key(verifier["path"])
        artifacts = getattr(pred, "artifacts", {}) or {}
        evidence = label_count_evidence(
            verifier["labels"],
            artifacts.get(path),
            str(getattr(pred, "answer", "")),
            label=verifier["label"],
            count_key=verifier["count_key"],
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
        correctness, passed, correctness_feedback = _evaluate_verifier(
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


def _has_artifact_checks(spec: Any, *, answer_verified: bool) -> bool:
    if not isinstance(spec, Mapping):
        return False
    skill_spec = spec.get("skill_md")
    return bool(
        spec.get("json_equals") is not None
        or any(spec.get(key) for key in ("text_contains", "svg_bars", "svg_labels"))
        or (isinstance(skill_spec, Mapping) and skill_spec.get("required_tokens"))
        or (answer_verified and spec.get("png_nonblank"))
    )


def has_verified_ground_truth(verifier: Mapping[str, Any] | None, answer: str = "") -> bool:
    if not isinstance(verifier, Mapping):
        return False
    match verifier.get("type"):
        case "label_count":
            return valid_label_count(verifier)
        case "artifact":
            artifacts = verifier.get("artifacts")
            answer_verified = has_verified_ground_truth(verifier.get("answer_verifier"), answer)
            return (
                isinstance(artifacts, Mapping)
                and bool(artifacts)
                and all(
                    _has_artifact_checks(spec, answer_verified=answer_verified)
                    for spec in artifacts.values()
                )
                and ("answer_verifier" not in verifier or answer_verified)
            )
        case "fact_checklist":
            return bool(verifier.get("required_patterns"))
        case "rubric":
            return bool(verifier.get("required_facts") or verifier.get("required_urls"))
        case "exact":
            expected = verifier.get("expected")
            return bool(str(expected if expected is not None else answer).strip())
        case "json":
            if verifier.get("expected") is not None:
                return True
            try:
                load_strict_json(answer)
            except (ValueError, RecursionError):
                return False
            return True
    return False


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
