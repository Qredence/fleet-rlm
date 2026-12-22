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
from ..opt_datasets import valid_label_count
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
        parsed = skills.parse_skill(payload, Path("SKILL.md"))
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
        norm_path = normalize_artifact_key(str(raw_path))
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
            artifact_map[normalize_artifact_key(str(key))] = (
                value if isinstance(value, bytes) else str(value).encode("utf-8")
            )

    specs = verifier.get("artifacts") or {}
    if not isinstance(specs, Mapping):
        raise ValueError("Artifact verifier requires an 'artifacts' mapping")
    if isinstance(answer_verifier, Mapping):
        # WorkspaceTask submits the answer and its attachments in separate fields.
        # Only a declared, collected artifact can supply a checklist path.
        reported = getattr(pred, "artifact_paths", None)
        declared = {normalize_artifact_key(str(path)) for path in specs}
        attachments = (
            {normalize_artifact_key(path) for path in reported if isinstance(path, str)}
            if isinstance(reported, (list, tuple))
            else set()
        )
        answer_score, answer_passed, ans_fb = evaluate_verifier(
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


def evaluate_verifier(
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
        return verify_rubric(gold, verifier, expected_raw, actual_raw, judge_lm)

    raise ValueError(f"Unsupported verifier type: {vtype!r}")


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
