"""Check an answer and its files against a dataset row's verifier."""

import io
import json
import math
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

import dspy

from .. import skills
from ..datasets import (
    AnswerVerifier,
    ArtifactCheck,
    ArtifactVerifier,
    ExactVerifier,
    FactChecklistVerifier,
    JsonVerifier,
    LabelCountVerifier,
    RubricVerifier,
    SkillCheck,
    SvgBars,
    Verifier,
)
from .judge import verify_rubric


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


def normalize_artifact_key(path: str) -> str:
    cleaned = path.strip().removeprefix("/workspace/").lstrip("/")
    return cleaned


def _png_problems(payload: bytes, min_size: int) -> list[str]:
    from PIL import Image

    try:
        with Image.open(io.BytesIO(payload)) as image:
            if image.format != "PNG":
                return [f"expected PNG image, got {image.format!r}"]
            if min(image.size) < min_size:
                return [f"PNG dimensions {image.size} smaller than {min_size}px"]
            image.verify()
        with Image.open(io.BytesIO(payload)) as image:
            extrema = image.convert("RGB").getextrema()
    except Exception as error:
        return [f"invalid PNG payload ({type(error).__name__}: {error})"]
    if any(isinstance(channel, tuple) and channel[0] != channel[1] for channel in extrema):
        return []
    return ["PNG image is blank (uniform pixel values)"]


def _svg_label_problems(payload: bytes, required_labels: Sequence[str]) -> list[str]:
    try:
        root = ElementTree.fromstring(payload)
    except ElementTree.ParseError as error:
        return [f"invalid SVG XML ({error})"]
    labels = {"".join(node.itertext()).strip() for node in root.findall(".//{*}text")}
    missing = [label for label in required_labels if not any(label in text for text in labels)]
    if missing:
        return [f"SVG missing required <text> labels {missing} (found {sorted(labels)[:12]})"]
    return []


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


def _svg_bar_problems(payload: bytes, chart: SvgBars) -> list[str]:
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
    if len(bars) != len(chart.bars):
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
    for (x, y, x2, y2), (category, bar) in zip(
        by_x, sorted(chart.bars.items(), key=lambda item: item[1].x), strict=True
    ):
        label = labels.get(category)
        if label is None or not x <= _svg_number(label, "x") <= x2:
            failures.append(f"{category}: wrong or misplaced axis label")
        if not (
            abs(x - bar.x) <= 1
            and abs(y2 - chart.baseline) <= 1
            and abs(y2 - y - bar.value * chart.units_per_value) <= 1
        ):
            failures.append(f"{category}: plotted geometry disagrees with source values")
    return failures


def _skill_problems(payload: bytes, check: SkillCheck) -> list[str]:
    if len(payload) > check.max_bytes:
        return [f"SKILL.md size {len(payload)} exceeds max_bytes={check.max_bytes}"]
    try:
        parsed = skills.parse_skill(payload, Path("SKILL.md"))
    except Exception as error:
        return [f"invalid SKILL.md ({error})"]
    if check.name is not None and parsed.name != check.name:
        return [f"SKILL.md name {parsed.name!r} != expected {check.name!r}"]
    decoded = payload.decode("utf-8", errors="replace")
    missing = [token for token in check.required_tokens if token not in decoded]
    if missing:
        return [f"SKILL.md missing required tokens {missing}"]
    present_forbidden = [token for token in check.forbidden_tokens if token in decoded]
    if present_forbidden:
        return [f"SKILL.md contains forbidden tokens {present_forbidden}"]
    return []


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
    verifier: JsonVerifier, expected_raw: str, actual_raw: str
) -> tuple[float, bool, str]:
    expected_obj = verifier.expected
    if expected_obj is None:
        expected_obj = json.loads(expected_raw)
    candidate_text = actual_raw if verifier.strict_json else _strip_json_fences(actual_raw)
    try:
        actual_obj = load_strict_json(candidate_text)
    except (ValueError, RecursionError) as error:
        mode = "strict JSON" if verifier.strict_json else "JSON"
        return (
            0.0,
            False,
            f"Expected valid {mode} answer, failed to parse ({error}).",
        )
    diffs = _json_equal(actual_obj, expected_obj, abs_tol=verifier.abs_tol)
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


def _checklist_constraints(verifier: FactChecklistVerifier, actual_raw: str) -> list[str]:
    failures = [
        f"matched forbidden pattern {pattern!r}"
        for pattern in verifier.forbidden_patterns
        if re.search(pattern, actual_raw, re.IGNORECASE)
    ]
    for unit, count, limit in (
        ("sentence", _count_sentences(actual_raw), verifier.max_sentences),
        ("word", len(actual_raw.split()), verifier.max_words),
    ):
        if limit is not None and count > limit:
            failures.append(f"{unit} count {count} > max_{unit}s {limit}")
    return failures


def _verify_fact_checklist(
    gold: dspy.Example,
    verifier: FactChecklistVerifier,
    actual_raw: str,
    attachment_paths: Sequence[str],
) -> tuple[float, bool, str]:
    required = verifier.required_patterns
    if not actual_raw and not (required and attachment_paths):
        return 0.0, False, "Fact checklist failed: empty answer."

    failures = _checklist_constraints(verifier, actual_raw)

    missing_patterns = [
        " | ".join(alternatives)
        for alternatives in required
        if not any(
            re.search(pattern, actual_raw, re.IGNORECASE)
            or any(re.fullmatch(pattern, path) for path in attachment_paths)
            for pattern in alternatives
        )
    ]

    if failures:
        if missing_patterns:
            failures.append(f"missing required patterns {missing_patterns[:4]}")
        return 0.0, False, "Fact checklist failed: " + "; ".join(failures) + "."
    if not missing_patterns:
        return 1.0, True, "Fact checklist passed."
    if bool(getattr(gold, "blocking", False)):
        return (
            0.0,
            False,
            f"Blocking fact checklist failed: missing {missing_patterns[:4]}.",
        )
    matched = len(required) - len(missing_patterns)
    return (
        matched / len(required),
        False,
        f"Fact checklist partial ({matched}/{len(required)}): missing {missing_patterns[:4]}.",
    )


def _json_problems(payload: bytes, expected: Any, abs_tol: float) -> list[str]:
    try:
        parsed_json = load_strict_json(payload)
    except (ValueError, RecursionError) as error:
        return [f"invalid JSON ({error})"]
    diffs = _json_equal(parsed_json, expected, abs_tol=abs_tol)
    return ["; ".join(diffs[:4])] if diffs else []


def _artifact_problems(payload: bytes, check: ArtifactCheck) -> list[str]:
    problems: list[str] = []
    if check.svg_labels:
        problems += _svg_label_problems(payload, check.svg_labels)
    if check.png_nonblank:
        problems += _png_problems(payload, check.min_size)
    if check.svg_bars:
        try:
            problems += _svg_bar_problems(payload, check.svg_bars)
        except (ElementTree.ParseError, KeyError, ValueError):
            problems.append("invalid SVG bar geometry")
    if check.json_equals is not None:
        problems += _json_problems(payload, check.json_equals, check.abs_tol)
    decoded = payload.decode("utf-8", errors="replace")
    problems += [f"missing text {text!r}" for text in check.text_contains if text not in decoded]
    problems += [
        f"contains forbidden text {text!r}" for text in check.text_excludes if text in decoded
    ]
    if check.skill_md:
        problems += _skill_problems(payload, check.skill_md)
    return problems


def _artifact_failures(
    checks: Mapping[str, ArtifactCheck], collected: Mapping[str, bytes]
) -> list[str]:
    failures: list[str] = []
    for raw_path, check in checks.items():
        path = normalize_artifact_key(raw_path)
        payload = collected.get(path)
        if payload is None:
            failures.append(f"missing artifact {path!r}")
        else:
            failures += [f"{path}: {problem}" for problem in _artifact_problems(payload, check)]
    return failures


def _collected_artifacts(pred: Any) -> dict[str, bytes]:
    artifacts = getattr(pred, "artifacts", None)
    if not isinstance(artifacts, Mapping):
        return {}
    return {
        normalize_artifact_key(str(path)): (
            payload if isinstance(payload, bytes) else str(payload).encode("utf-8")
        )
        for path, payload in artifacts.items()
    }


def _verify_artifacts(
    gold: dspy.Example, pred: Any, verifier: ArtifactVerifier, judge_lm: dspy.BaseLM | None
) -> tuple[float, bool, str]:
    collected = _collected_artifacts(pred)
    score, passed = 1.0, True
    feedback: list[str] = []
    if verifier.answer_verifier is not None:
        # WorkspaceTask submits the answer and its attachments in separate fields.
        # Only a declared, collected artifact can supply a checklist path.
        reported = getattr(pred, "artifact_paths", None)
        attachments = (
            {normalize_artifact_key(path) for path in reported if isinstance(path, str)}
            if isinstance(reported, (list, tuple))
            else set()
        )
        attachments.intersection_update(map(normalize_artifact_key, verifier.artifacts), collected)
        score, passed, answer_feedback = evaluate_verifier(
            gold,
            pred,
            verifier.answer_verifier,
            judge_lm=judge_lm,
            attachment_paths=sorted(attachments),
        )
        feedback.append(answer_feedback)
    failures = _artifact_failures(verifier.artifacts, collected)
    if failures:
        feedback.append("Artifact checks failed: " + "; ".join(failures) + ".")
        return 0.0, False, " ".join(feedback)
    if score <= 0.0:
        return 0.0, False, " ".join(feedback)
    feedback.append("All artifact checks passed.")
    return score, passed, " ".join(feedback)


def evaluate_verifier(
    gold: dspy.Example,
    pred: Any,
    verifier: AnswerVerifier | None,
    *,
    judge_lm: dspy.BaseLM | None = None,
    attachment_paths: Sequence[str] = (),
) -> tuple[float, bool, str]:
    actual_raw = str(getattr(pred, "answer", "") or "").strip()
    expected_raw = str(getattr(gold, "answer", "") or "").strip()
    if verifier is None:
        return _legacy_token_f1(expected_raw, actual_raw)

    if verifier.allowed_urls is not None:
        cited = {
            url.rstrip(".,;:!?") for url in re.findall(r"https?://[^\s<>()\[\]\"']+", actual_raw)
        }
        unsupported = cited.difference(verifier.allowed_urls)
        if unsupported:
            return 0.0, False, "Unsupported citations: " + ", ".join(sorted(unsupported)[:4])

    match verifier:
        case ExactVerifier(expected=declared):
            expected = str(expected_raw if declared is None else declared).strip()
            if actual_raw == expected:
                return 1.0, True, "Exact match passed."
            return 0.0, False, f"Exact match failed: expected {expected!r}, got {actual_raw!r}."
        case JsonVerifier():
            return _verify_json_answer(verifier, expected_raw, actual_raw)
        case FactChecklistVerifier():
            return _verify_fact_checklist(gold, verifier, actual_raw, attachment_paths)
        case RubricVerifier():
            return verify_rubric(gold, verifier, expected_raw, actual_raw, judge_lm)
        case ArtifactVerifier():
            return _verify_artifacts(gold, pred, verifier, judge_lm)


def _checks_content(check: ArtifactCheck, *, answer_verified: bool) -> bool:
    return bool(
        check.json_equals is not None
        or check.text_contains
        or check.svg_bars
        or check.svg_labels
        or (check.skill_md and check.skill_md.required_tokens)
        or (check.png_nonblank and answer_verified)
    )


def has_verified_ground_truth(verifier: Verifier | None, answer: str = "") -> bool:
    """Whether a case states what a correct result contains."""
    match verifier:
        case None:
            return False
        case LabelCountVerifier():
            return True
        case ArtifactVerifier(artifacts=artifacts, answer_verifier=nested):
            answer_verified = has_verified_ground_truth(nested, answer)
            return (
                bool(artifacts)
                and all(
                    _checks_content(check, answer_verified=answer_verified)
                    for check in artifacts.values()
                )
                and (nested is None or answer_verified)
            )
        case FactChecklistVerifier():
            return bool(verifier.required_patterns)
        case RubricVerifier():
            return bool(verifier.required_facts or verifier.required_urls)
        case ExactVerifier(expected=expected):
            return bool(str(answer if expected is None else expected).strip())
        case JsonVerifier(expected=None):
            try:
                load_strict_json(answer)
            except (ValueError, RecursionError):
                return False
            return True
        case JsonVerifier():
            return True
