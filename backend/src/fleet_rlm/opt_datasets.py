"""Shared optimization dataset validation, secret scanning/scrubbing, and DB endpoint guards."""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal, cast, overload
from urllib.parse import unquote, unquote_plus, urlsplit

from pydantic import SecretStr

from .config import Settings
from .skill_names import SkillLabelNames, leading_skill_pins

type OptimizationTarget = Literal["rlm", "skills", "memory"]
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

_SECRET_SCAN_RE = re.compile(
    r"(?:"
    r"sk-[A-Za-z0-9_-]{16,}"
    r"|dtn_[A-Za-z0-9_-]{12,}"
    r"|tvly-[A-Za-z0-9_-]{12,}"
    r"|napi_[A-Za-z0-9_-]{12,}"
    r"|xai-[A-Za-z0-9_-]{12,}"
    r"|gsk_[A-Za-z0-9_-]{16,}"
    r"|AIza[0-9A-Za-z_-]{20,}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|(?:AKIA|ASIA)[0-9A-Z]{16}"
    r"|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----(?:[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----)?"
    r"|postgres(?:ql)?(?:\+psycopg)?://[^\s\"'<>]+"
    r"|https?://[^/\s\"'@:]+:[^/\s\"'@]+@[^\s\"'<>]+"
    r"|Bearer\s+[A-Za-z0-9._~+/-]{16,}=*"
    r"|[?&](?:api_?key|access_?token|auth_?token|token|secret|password|key)=[^\s&\"'#<>]+"
    r")",
    re.IGNORECASE,
)
SECRET_SCAN_RE = _SECRET_SCAN_RE
# Logs also contain CLI-style assignments that are valid text inside a dataset.
_LOG_SECRET_RE = re.compile(
    _SECRET_SCAN_RE.pattern + r"|gsk_[A-Za-z0-9_-]{12,}"
    r"|(?:api[_-]?key|token|secret|password)=[^\s&\"']{6,}",
    re.IGNORECASE,
)


class DatasetValidationError(ValueError):
    """Raised when an optimization JSONL dataset fails schema, split, size, or secret validation."""


def contains_secret(text: str) -> bool:
    """Return True if *text* matches any raw credential or secret pattern."""
    return bool(_SECRET_SCAN_RE.search(text))


def database_url_secrets(settings: Settings, *urls: str | None) -> list[str]:
    """Collect PostgreSQL DSNs and password values for exact-match redaction."""
    secrets = []
    optimization_url = settings.optimization_database_url
    for url in (
        settings.database_url,
        settings.database_direct_url,
        optimization_url.get_secret_value() if optimization_url is not None else None,
        *urls,
    ):
        if not url:
            continue
        secrets.append(url)
        try:
            parts = urlsplit(url)
            if password := parts.password:
                secrets.extend((password, unquote(password)))
            for pair in parts.query.split("&"):
                key, _, value = pair.partition("=")
                if value and unquote_plus(key) == "password":
                    secrets.extend((value, unquote_plus(value)))
        except ValueError:
            continue
    return secrets


def optimizer_settings_secrets(settings: Settings, *urls: str | None) -> list[str]:
    """Collect typed host credentials and database URL fragments for optimizer sinks."""
    values = database_url_secrets(settings, *urls)
    values.extend(value.get_secret_value() for _, value in settings if isinstance(value, SecretStr))
    return values


@overload
def scrub_secrets(value: str, extra_secrets: Sequence[str] = ()) -> str:
    pass


@overload
def scrub_secrets(value: dict[str, Any], extra_secrets: Sequence[str] = ()) -> dict[str, Any]:
    pass


@overload
def scrub_secrets(value: list[Any], extra_secrets: Sequence[str] = ()) -> list[Any]:
    pass


@overload
def scrub_secrets(value: Any, extra_secrets: Sequence[str] = ()) -> Any:
    pass


def scrub_secrets(value: Any, extra_secrets: Sequence[str] = ()) -> Any:
    """Recursively redact secrets in strings, dicts, lists, and tuples."""
    ordered_extras = sorted({s for s in extra_secrets if s}, key=len, reverse=True)
    return _scrub_recursive(value, ordered_extras)


def _scrub_string(text: str, ordered_extras: Sequence[str]) -> str:
    cleaned = _LOG_SECRET_RE.sub("[REDACTED]", text)
    for secret in ordered_extras:
        cleaned = cleaned.replace(secret, "[REDACTED]")
    return cleaned


def _scrub_recursive(value: Any, ordered_extras: Sequence[str]) -> Any:
    if isinstance(value, str):
        return _scrub_string(value, ordered_extras)
    if isinstance(value, dict):
        return {
            (_scrub_string(k, ordered_extras) if isinstance(k, str) else k): _scrub_recursive(
                v, ordered_extras
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_scrub_recursive(item, ordered_extras) for item in value]
    if isinstance(value, tuple):
        return tuple(_scrub_recursive(item, ordered_extras) for item in value)
    return value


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
        scope = mem.get("scope")
        if scope is not None:
            if not isinstance(scope, str) or scope.strip() not in {"global", "session"}:
                raise DatasetValidationError(
                    f"Line {line_no}: existing_memories[{idx}] has invalid scope {scope!r}"
                )
        status = mem.get("status")
        if status is not None:
            if not isinstance(status, str) or status.strip() not in {"approved", "pending"}:
                raise DatasetValidationError(
                    f"Line {line_no}: existing_memories[{idx}] has invalid status {status!r}"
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


def _validate_memory_row(row, line_no):
    exchange = row.get("turn_exchange")
    has_task = isinstance(row.get("task"), str) and bool(row["task"].strip())
    has_exchange = (isinstance(exchange, str) and bool(exchange.strip())) or (
        isinstance(exchange, dict)
        and isinstance(exchange.get("task"), str)
        and bool(exchange["task"].strip())
    )
    if not (has_task or has_exchange):
        raise DatasetValidationError(
            f"Line {line_no}: memory rows require 'task' or 'turn_exchange'"
        )
    if "worth_saving" not in row and "should_save" not in row:
        raise DatasetValidationError(
            f"Line {line_no}: memory rows require 'worth_saving' or 'should_save'"
        )
    worth = bool(row.get("worth_saving", row.get("should_save")))
    action = row.get("action")
    if action is not None and action not in {"insert", "update", "skip"}:
        raise DatasetValidationError(f"Line {line_no}: invalid action {action!r}")
    scope = row.get("scope")
    if scope is not None and scope not in {"global", "session"}:
        raise DatasetValidationError(f"Line {line_no}: invalid scope {scope!r}")
    _validate_existing_memories(row.get("existing_memories"), line_no=line_no)
    return worth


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
                else _validate_memory_row(row, line_no)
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
