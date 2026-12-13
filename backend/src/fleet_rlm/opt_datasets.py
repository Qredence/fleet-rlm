"""Optimization dataset validation and database endpoint guards."""

from __future__ import annotations

import base64
import json
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import urlsplit

from .config import Settings, contains_secret
from .opt_spec import OptimizationTarget
from .skills import SkillLabelNames, leading_skill_pins

type SplitKind = Literal["train", "val", "holdout"]

VALID_OPT_TARGETS: tuple[OptimizationTarget, ...] = ("skills", "memory", "rlm")
VALID_SPLITS: frozenset[str] = frozenset({"train", "val", "holdout"})
VALID_VERIFIER_TYPES: frozenset[str] = frozenset(
    {"exact", "json", "fact_checklist", "artifact", "rubric", "label_count"}
)
CHALLENGE_DATASET_ID = "builtin:rlm:challenge-v1"
CHALLENGE_DATASET_NAME = "Fleet Challenge v1"
BUILTIN_DATASETS: dict[str, tuple[OptimizationTarget, str]] = {
    "builtin:skills": ("skills", "skills.jsonl"),
    "builtin:memory": ("memory", "memory.jsonl"),
    "builtin:rlm": ("rlm", "rlm.jsonl"),
    CHALLENGE_DATASET_ID: ("rlm", "challenge-v1/cases.jsonl"),
}
MAX_DATASET_BYTES = 10 * 1024 * 1024
MAX_DATASET_ROWS = 2000


class DatasetValidationError(ValueError):
    """Raised when an optimization JSONL dataset fails schema, split, size, or secret validation."""


def normalize_pg_url(url: str) -> str:
    """Normalize a PostgreSQL URL to use the psycopg driver prefix."""
    raw = url.strip()
    if raw.startswith("postgresql://"):
        raw = raw.replace("postgresql://", "postgresql+psycopg://", 1)
    if not raw.startswith("postgresql+psycopg://"):
        raise ValueError("Database URL must start with postgresql:// or postgresql+psycopg://")
    return raw


def db_endpoint_key(url: str) -> tuple[str | None, int, str]:
    """Return canonical (host, port, path) normalizing default port 5432 and trailing '.'."""
    parsed = urlsplit(normalize_pg_url(url))
    host = parsed.hostname.lower().rstrip(".") if parsed.hostname else None
    port = parsed.port if parsed.port is not None else 5432
    path = parsed.path.rstrip("/") or "/"
    return (host, port, path)


def same_db_endpoint(a: str, b: str | Settings) -> bool:
    """Compare two Postgres endpoints, normalizing default port 5432 and trailing DNS dots."""
    key_a = db_endpoint_key(a)
    if isinstance(b, Settings):
        return key_a in {db_endpoint_key(b.database_url), db_endpoint_key(b.database_direct_url)}
    return key_a == db_endpoint_key(b)


def redact_db_label(url: str) -> str:
    """Format a credential-free host/database label for UI display."""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return "configured-branch"
    host = parsed.hostname or "branch"
    dbname = parsed.path.lstrip("/") or "neondb"
    return f"{host}/{dbname}"


def parse_prior_turns(raw: object, *, location: str) -> list[dict[str, str]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise DatasetValidationError(f"{location}: 'prior_turns' must be a list of objects")
    turns: list[dict[str, str]] = []
    for index, turn in enumerate(raw, 1):
        if not isinstance(turn, Mapping):
            raise DatasetValidationError(f"{location}: prior_turns[{index}] must be an object")
        normalized = {role: str(turn.get(role) or "") for role in ("user", "assistant")}
        if (runtime := turn.get("runtime")) is not None:
            normalized["runtime"] = str(runtime)
        turns.append(normalized)
    return turns


def _validate_existing_memories(raw: Any, *, line_no: int) -> None:
    if raw is None or raw == []:
        return
    if not isinstance(raw, list):
        raise DatasetValidationError(f"Line {line_no}: 'existing_memories' must be a list")
    for idx, mem in enumerate(raw, 1):
        if not isinstance(mem, Mapping):
            raise DatasetValidationError(
                f"Line {line_no}: existing_memories[{idx}] must be an object"
            )
        for field, allowed in (
            ("scope", ("global", "session")),
            ("status", ("approved", "pending")),
        ):
            value = mem.get(field)
            if value is not None and (not isinstance(value, str) or value.strip() not in allowed):
                raise DatasetValidationError(
                    f"Line {line_no}: existing_memories[{idx}] has invalid {field} {value!r}"
                )


def _read_skill_list(
    raw: Any,
    *,
    field_name: str,
    location: str,
) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise DatasetValidationError(f"{location}: '{field_name}' must be a list of strings")
    names = []
    for idx, item in enumerate(raw, 1):
        if not isinstance(item, str) or not item.strip():
            raise DatasetValidationError(
                f"{location}: {field_name}[{idx}] must be a nonempty string"
            )
        names.append(item.strip().removeprefix("@").strip())
    return names


def _validate_skill_list(raw: Any, *, field_name: str, line_no: int, available: set[str]) -> None:
    for name in _read_skill_list(raw, field_name=field_name, location=f"Line {line_no}"):
        if available and name not in available:
            raise DatasetValidationError(
                f"Line {line_no}: unknown skill {name!r} in '{field_name}'"
            )


def _jsonl_rows(
    text: str, *, source: Path | None = None, limit: int | None = None
) -> Iterator[tuple[int, dict[str, Any]]]:
    count = 0
    for line_no, raw in enumerate(text.splitlines(), 1):
        if not raw.strip():
            continue
        if limit is not None and count >= limit:
            raise DatasetValidationError(f"Dataset cannot exceed {limit} rows")
        location = f"{source}:{line_no}" if source is not None else f"Line {line_no}"
        try:
            row = json.loads(raw)
        except json.JSONDecodeError as error:
            raise DatasetValidationError(f"{location}: invalid JSON ({error.msg})") from error
        if not isinstance(row, dict):
            raise DatasetValidationError(f"{location}: each JSONL line must be a JSON object")
        count += 1
        yield line_no, row


def read_jsonl(path: Path) -> Iterator[tuple[int, dict[str, Any]]]:
    if not path.is_file():
        raise FileNotFoundError(f"Dataset file not found: {path}")
    return _jsonl_rows(path.read_text(encoding="utf-8"), source=path)


def parse_split(raw: object, *, location: str) -> SplitKind | None:
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str) or raw.strip() not in VALID_SPLITS:
        raise DatasetValidationError(
            f"{location}: invalid split {raw!r} (expected train, val, or holdout)"
        )
    return cast(SplitKind, raw.strip())


def parse_lineage(raw: object, *, location: str) -> str | None:
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str) or not raw.strip():
        raise DatasetValidationError(f"{location}: 'lineage' must be a nonempty string when set")
    return raw.strip()


def parse_skill_workspace(raw: object, *, location: str) -> list[dict[str, str]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise DatasetValidationError(f"{location}: workspace_files must be a list")
    files = []
    for item in raw:
        if not isinstance(item, dict) or set(item) != {"path", "kind"}:
            raise DatasetValidationError(f"{location}: workspace_files entries need path and kind")
        path, kind = item["path"], item["kind"]
        if not isinstance(path, str) or not path.strip() or kind not in ("input", "artifact"):
            raise DatasetValidationError(f"{location}: invalid workspace file path or kind")
        files.append({"path": path, "kind": kind})
    return files


def parse_skill_labels(
    row: Mapping[str, Any],
    *,
    task: str,
    location: str,
    skill_names: SkillLabelNames | None,
) -> tuple[str | None, list[str], list[str], list[str]]:
    def resolve(name: str, *, require_available: bool = True) -> str:
        if skill_names is None:
            return name
        if name not in skill_names:
            raise DatasetValidationError(f"{location}: unknown skill {name!r}")
        canonical, unavailable_reason = skill_names[name]
        if require_available and unavailable_reason:
            raise DatasetValidationError(
                f"{location}: skill {name!r} is unavailable under current settings: "
                f"{unavailable_reason}"
            )
        return canonical

    def labels(field: str, *, require_available: bool = True) -> list[str]:
        return [
            resolve(name, require_available=require_available)
            for name in _read_skill_list(row.get(field), field_name=field, location=location)
        ]

    raw_primary = row.get("expected_skill", row.get("primary_skill"))
    if raw_primary is not None and not isinstance(raw_primary, str):
        raise DatasetValidationError(f"{location}: expected_skill must be a string or null")
    primary = (
        resolve(raw_primary.strip().removeprefix("@").strip())
        if isinstance(raw_primary, str) and raw_primary.strip()
        else None
    )
    secondaries = labels("secondary_skills")
    if not bool(row.get("needs_skill", primary is not None)):
        primary = None
        secondaries = []
    elif primary is None:
        raise DatasetValidationError(
            f"{location}: rows with needs_skill=true require 'expected_skill'"
        )
    pins = labels("pinned_skills")
    pins.extend(resolve(name) for name in leading_skill_pins(task, skill_names or ()))
    pins = list(dict.fromkeys(pins))
    forbidden = list(dict.fromkeys(labels("forbidden_skills", require_available=False)))
    if {primary, *secondaries, *pins}.intersection(forbidden):
        raise DatasetValidationError(f"{location}: expected and forbidden skills overlap")
    return (
        primary,
        [name for name in dict.fromkeys(secondaries) if name != primary],
        pins,
        forbidden,
    )


def _validate_skill_row(row, line_no, skill_names: SkillLabelNames | None):
    location = f"Line {line_no}"
    task = row.get("task")
    if not isinstance(task, str) or not task.strip():
        raise DatasetValidationError(f"{location}: skill rows require a nonempty 'task'")
    parse_prior_turns(row.get("prior_turns"), location=location)
    parse_skill_workspace(row.get("workspace_files"), location=location)

    primary, _, pins, _ = parse_skill_labels(
        row, task=task, location=location, skill_names=skill_names
    )
    return bool(primary or pins)


def parse_memory_row(row: Mapping[str, Any], line_no: int) -> dict[str, Any]:
    """Read legacy exchanges and current labels identically at admission and evaluation."""
    location = f"Line {line_no}"
    exchange = row.get("turn_exchange")
    if "task" in row or "answer" in row:
        exchange = row
    if isinstance(exchange, str):
        exchange = {"task": exchange}
    if not isinstance(exchange, Mapping):
        exchange = {}
    task = exchange.get("task")
    if not isinstance(task, str) or not task.strip():
        raise DatasetValidationError(f"{location}: memory rows require 'task' or 'turn_exchange'")
    if "worth_saving" not in row and "should_save" not in row:
        raise DatasetValidationError(
            f"{location}: memory rows require 'worth_saving' or 'should_save'"
        )
    worth = bool(row.get("worth_saving", row.get("should_save")))
    action = row.get("action")
    if action is not None and action not in ("insert", "update", "skip"):
        raise DatasetValidationError(f"{location}: invalid action {action!r}")
    scope = row.get("scope")
    if scope is not None and scope not in ("global", "session"):
        raise DatasetValidationError(f"{location}: invalid scope {scope!r}")
    _validate_existing_memories(row.get("existing_memories"), line_no=line_no)
    return {
        "task": task.strip()[:2000],
        "answer": str(exchange.get("answer") or "").strip()[:4000],
        "worth_saving": worth,
        "action": action or ("insert" if worth else "skip"),
        "scope": scope or "session",
    }


def decode_inline_files(raw: object, *, location: str) -> dict[str, bytes]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise DatasetValidationError(f"{location}: 'input_files' must be a mapping")
    files: dict[str, bytes] = {}
    for name, value in raw.items():
        if not isinstance(name, str) or not name.strip():
            raise DatasetValidationError(f"{location}: input_files keys must be nonempty strings")
        files[name] = _decode_inline_file(value, name=name, location=location)
    return files


def _decode_inline_file(value: object, *, name: str, location: str) -> bytes:
    if isinstance(value, bytes):
        return value
    if isinstance(value, str):
        try:
            return value.encode("utf-8")
        except UnicodeEncodeError as error:
            raise DatasetValidationError(
                f"{location}: invalid UTF-8 text for input file {name!r}"
            ) from error
    if isinstance(value, Mapping) and value.get("encoding") == "base64":
        data = value.get("data")
        if not isinstance(data, str):
            raise DatasetValidationError(
                f"{location}: base64 input file {name!r} requires string data"
            )
        try:
            return base64.b64decode(data, validate=True)
        except ValueError as error:
            raise DatasetValidationError(
                f"{location}: invalid Base64 for input file {name!r}"
            ) from error
    raise DatasetValidationError(f"{location}: unsupported input_files value for {name!r}")


def parse_rlm_fixtures(
    row: Mapping[str, Any], *, location: str
) -> tuple[dict[str, bytes], dict[str, Any] | None, int | None]:
    files = decode_inline_files(row.get("input_files"), location=location)
    web = row.get("web_fixtures")
    if web is not None and not isinstance(web, Mapping):
        raise DatasetValidationError(f"{location}: 'web_fixtures' must be a mapping or null")
    max_actions = row.get("max_expected_actions")
    if max_actions is not None and (
        isinstance(max_actions, bool) or not isinstance(max_actions, int) or max_actions < 1
    ):
        raise DatasetValidationError(
            f"{location}: 'max_expected_actions' must be a positive integer"
        )
    return files, dict(web) if web is not None else None, max_actions


def valid_label_count(spec: Mapping[str, Any]) -> bool:
    labels = spec.get("labels")
    return (
        isinstance(labels, dict)
        and bool(labels)
        and all(isinstance(v, str) and v.strip() for v in labels.values())
        and all(isinstance(key, str) and key.strip() for key in labels)
        and all(
            isinstance(spec.get(key), str) and spec[key].strip()
            for key in ("path", "label", "count_key")
        )
    )


def parse_rlm_answer(
    row: Mapping[str, Any], *, location: str
) -> tuple[str, str, dict[str, Any] | None]:
    task = row.get("task")
    if not isinstance(task, str) or not task.strip():
        raise DatasetValidationError(f"{location}: RLM rows require a nonempty 'task'")
    verifier = row.get("verifier")
    answer = row.get("answer")
    if verifier is not None:
        kind = verifier.get("type") if isinstance(verifier, dict) else None
        if not isinstance(kind, str) or kind not in VALID_VERIFIER_TYPES:
            raise DatasetValidationError(
                f"{location}: invalid verifier {verifier!r} "
                f"(expected type in {sorted(VALID_VERIFIER_TYPES)})"
            )
        if kind == "label_count" and not valid_label_count(verifier):
            raise DatasetValidationError(
                f"{location}: label_count requires labels, path, label and count_key"
            )
        if answer is not None and not isinstance(answer, str):
            raise DatasetValidationError(f"{location}: 'answer' must be a string when provided")
    else:
        if not isinstance(answer, str) or not answer.strip():
            raise DatasetValidationError(
                f"{location}: RLM rows require a nonempty string 'answer' "
                "or a valid 'verifier' object"
            )
    return task.strip(), answer if answer is not None else "", verifier


def _validate_rlm_row(row, line_no, available):
    parse_rlm_answer(row, location=f"Line {line_no}")
    _validate_skill_list(
        row.get("skill_names"),
        field_name="skill_names",
        line_no=line_no,
        available=available,
    )
    parse_prior_turns(row.get("prior_turns"), location=f"Line {line_no}")
    parse_rlm_fixtures(row, location=f"Line {line_no}")


def validate_and_summarize_jsonl(
    raw_bytes: bytes,
    target: OptimizationTarget,
    skill_names: SkillLabelNames | None = None,
    *,
    strict_secrets: bool = True,
    enforce_min_rows: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Validate an optimization JSONL payload and return parsed rows plus summary metadata."""
    if target not in VALID_OPT_TARGETS:
        raise DatasetValidationError(f"Unsupported optimization target: {target!r}")
    if len(raw_bytes) > MAX_DATASET_BYTES:
        raise DatasetValidationError("Dataset exceeds 10 MiB limit")

    try:
        text_body = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as error:
        raise DatasetValidationError("Dataset must be UTF-8 encoded JSONL") from error

    if strict_secrets and contains_secret(text_body):
        raise DatasetValidationError(
            "Dataset appears to contain raw credentials or API keys; "
            "remove secrets before uploading"
        )

    available = {canonical for canonical, reason in (skill_names or {}).values() if not reason}
    rows: list[dict[str, Any]] = []
    splits: dict[str, int] = {"train": 0, "val": 0, "holdout": 0, "unspecified": 0}
    lineages: set[str] = set()
    lineage_to_split: dict[str, str] = {}
    group_keys: set[str] = set()
    positive_count = 0
    negative_count = 0
    blocking_count = 0

    for line_no, row in _jsonl_rows(text_body, limit=MAX_DATASET_ROWS):
        location = f"Line {line_no}"
        norm_split = parse_split(row.get("split"), location=location)
        norm_lineage = parse_lineage(row.get("lineage"), location=location)
        splits[norm_split or "unspecified"] += 1
        if norm_lineage is not None:
            lineages.add(norm_lineage)
            group_keys.add(f"lineage:{norm_lineage}")
        else:
            group_keys.add(f"row:{len(rows)}")

        if norm_lineage is not None and norm_split is not None:
            effective_split = (
                "holdout"
                if (target in {"skills", "memory"} and norm_split == "val")
                else norm_split
            )
            previous_split = lineage_to_split.get(norm_lineage)
            if previous_split is not None and previous_split != effective_split:
                raise DatasetValidationError(
                    f"Line {line_no}: lineage {norm_lineage!r} leaks across multiple dataset splits"
                )
            lineage_to_split[norm_lineage] = effective_split

        if target == "rlm":
            _validate_rlm_row(row, line_no, available)
            blocking_count += bool(row.get("blocking"))
        else:
            positive = (
                _validate_skill_row(row, line_no, skill_names)
                if target == "skills"
                else parse_memory_row(row, line_no)["worth_saving"]
            )
            positive_count += positive
            negative_count += not positive

        rows.append(row)

    if not rows:
        raise DatasetValidationError("Dataset contains zero JSONL rows")

    min_rows = 3 if target == "rlm" else 2
    if enforce_min_rows and len(rows) < min_rows:
        raise DatasetValidationError(
            f"{target.upper()} datasets require at least {min_rows} rows (found {len(rows)})"
        )

    specified_count = splits["train"] + splits["val"] + splits["holdout"]
    if specified_count > 0 and splits["unspecified"] > 0:
        raise DatasetValidationError("Either all rows or no rows may specify 'split'")

    if specified_count > 0 and enforce_min_rows:
        if target in {"skills", "memory"}:
            if splits["train"] < 1 or (splits["holdout"] + splits["val"]) < 1:
                raise DatasetValidationError(
                    "Explicit splits must contain at least one 'train' and one 'holdout' row"
                )
        else:
            if splits["train"] < 1 or splits["val"] < 1 or splits["holdout"] < 1:
                raise DatasetValidationError(
                    "Explicit RLM splits must include non-empty 'train', 'val', and 'holdout' sets"
                )
    elif specified_count == 0 and enforce_min_rows and lineages and len(group_keys) < min_rows:
        raise DatasetValidationError(
            f"At least {min_rows} distinct lineages/groups are required for '{target}' splits"
        )

    summary: dict[str, Any] = {
        "row_count": len(rows),
        "splits": splits,
        "lineage_count": len(lineages),
    }
    if target in {"skills", "memory"}:
        summary["positive_count"] = positive_count
        summary["negative_count"] = negative_count
    else:
        summary["blocking_count"] = blocking_count
    return rows, summary


def example_lineage(example: object) -> str | None:
    raw = getattr(example, "lineage", None)
    return raw.strip() if isinstance(raw, str) and raw.strip() else None
