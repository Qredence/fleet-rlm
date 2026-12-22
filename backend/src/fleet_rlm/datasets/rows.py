"""Read and check the rows of an optimization dataset."""

import base64
import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, Literal, NamedTuple, Self

from pydantic import (
    AfterValidator,
    AliasChoices,
    BaseModel,
    BeforeValidator,
    Field,
    PlainValidator,
    StrictBool,
    ValidationError,
    model_validator,
)

from ..config import contains_secret
from ..opt_spec import OptimizationTarget
from ..skills import SkillLabelNames, leading_skill_pins
from .verifiers import AnyText, Flag, NonBlank, known_verifier, nonblank

type SplitKind = Literal["train", "val", "holdout"]

VALID_OPT_TARGETS: tuple[OptimizationTarget, ...] = ("skills", "memory", "rlm")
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


def checked[T](validate: Callable[[Any], T], raw: object, *, location: str) -> T:
    """Validate one value. `location` names its line or file in the error."""
    try:
        return validate(raw)
    except ValidationError as error:
        problem = error.errors(include_url=False)[0]
        where = ".".join(map(str, problem["loc"]))
        message = problem["msg"].removeprefix("Value error, ")
        raise DatasetValidationError(": ".join(filter(None, (location, where, message)))) from error


def _text(value: object) -> str:
    return nonblank(value).strip()


def _skill_name(value: object) -> str:
    return _text(value).removeprefix("@").strip()


def _string_or_null(value: object) -> str | None:
    if value is not None and not isinstance(value, str):
        raise ValueError("must be a string or null")
    return value


def _project_instructions(value: object) -> str:
    """Bounded project guidance. Null means a standalone case."""
    text = _string_or_null(value) or ""
    if len(text.encode()) > 2048:
        raise ValueError("must be at most 2 KiB")
    return text


def _inline_file(value: object) -> bytes:
    match value:
        case bytes():
            return value
        case str():
            return value.encode()
        case {"encoding": "base64", "data": str(data)}:
            return base64.b64decode(data, validate=True)
    raise ValueError("must be text, or an object with Base64 data and its encoding")


type _Text = Annotated[str, PlainValidator(_text)]
type _LooseText = Annotated[str, PlainValidator(lambda value: str(value or ""))]
type _SkillName = Annotated[str, PlainValidator(_skill_name)]
type _OptionalText = Annotated[
    str | None,
    PlainValidator(lambda value: value.strip() or None if isinstance(value, str) else None),
]
type _List[T] = Annotated[list[T], BeforeValidator(lambda value: [] if value is None else value)]
type InlineFiles = Annotated[
    dict[NonBlank, Annotated[bytes, PlainValidator(_inline_file)]],
    BeforeValidator(lambda value: {} if value is None else value),
]
_stripped = BeforeValidator(lambda value: value.strip() if isinstance(value, str) else value)
_empty_is_unset = BeforeValidator(lambda value: None if value == "" else value)


class PriorTurn(BaseModel):
    user: _LooseText = ""
    assistant: _LooseText = ""
    runtime: AnyText | None = None


class WorkspaceFile(BaseModel, extra="forbid"):
    path: NonBlank
    kind: Literal["input", "artifact"]


class ExistingMemory(BaseModel):
    id: _LooseText = ""
    content: _LooseText = ""
    scope: Annotated[Literal["global", "session"] | None, _stripped] = None
    status: Annotated[Literal["approved", "pending"] | None, _stripped] = None
    approved: Flag = True


class DatasetRow(BaseModel):
    split: Annotated[SplitKind | None, _stripped, _empty_is_unset] = None
    lineage: Annotated[_Text | None, _empty_is_unset] = None


class MemoryRow(DatasetRow):
    task: _Text
    answer: _LooseText = ""
    worth_saving: Flag
    action: Literal["insert", "update", "skip"] | None = None
    scope: Literal["global", "session"] | None = None
    existing_memories: _List[ExistingMemory] = []


class SkillLabels(NamedTuple):
    primary: str | None
    secondary: list[str]
    pinned: list[str]
    forbidden: list[str]


class SkillRow(DatasetRow):
    task: _Text
    prior_turns: _List[PriorTurn] = []
    workspace_files: _List[WorkspaceFile] = []
    project: StrictBool = False
    expected_skill: Annotated[_SkillName | None, _empty_is_unset, _stripped] = Field(
        default=None, validation_alias=AliasChoices("expected_skill", "primary_skill")
    )
    needs_skill: Annotated[bool | None, PlainValidator(bool)] = None
    secondary_skills: _List[_SkillName] = []
    pinned_skills: _List[_SkillName] = []
    forbidden_skills: _List[_SkillName] = []

    def labels(self, known: SkillLabelNames | None, *, location: str) -> SkillLabels:
        """Resolve the row's skill names against the current catalog."""

        def resolve(name: str, *, require_available: bool = True) -> str:
            if known is None:
                return name
            if name not in known:
                raise DatasetValidationError(f"{location}: unknown skill {name!r}")
            canonical, unavailable_reason = known[name]
            if require_available and unavailable_reason:
                raise DatasetValidationError(
                    f"{location}: skill {name!r} is unavailable under current settings: "
                    f"{unavailable_reason}"
                )
            return canonical

        primary = None if self.expected_skill is None else resolve(self.expected_skill)
        secondary = [resolve(name) for name in self.secondary_skills]
        needed = primary is not None if self.needs_skill is None else self.needs_skill
        if needed and primary is None:
            raise DatasetValidationError(
                f"{location}: rows with needs_skill=true require 'expected_skill'"
            )
        if not needed:
            primary, secondary = None, []
        pins = [*self.pinned_skills, *leading_skill_pins(self.task, known or ())]
        pinned = list(dict.fromkeys(map(resolve, pins)))
        forbidden = list(
            dict.fromkeys(resolve(name, require_available=False) for name in self.forbidden_skills)
        )
        if {primary, *secondary, *pinned}.intersection(forbidden):
            raise DatasetValidationError(f"{location}: expected and forbidden skills overlap")
        secondary = [name for name in dict.fromkeys(secondary) if name != primary]
        return SkillLabels(primary, secondary, pinned, forbidden)


class RlmRow(DatasetRow):
    """A case for the workspace agent. Only the first group of fields can reject an upload."""

    task: _Text
    answer: Annotated[str | None, PlainValidator(_string_or_null)] = None
    verifier: Annotated[dict, AfterValidator(known_verifier)] | None = None
    skill_names: _List[_SkillName] = []
    prior_turns: _List[PriorTurn] = []
    project_instructions: Annotated[str, PlainValidator(_project_instructions)] = ""
    input_files: InlineFiles = {}
    web_fixtures: dict | None = None
    max_expected_actions: Annotated[int, Field(strict=True, ge=1)] | None = None

    id: _OptionalText = None
    benchmark: Any = None
    family: Any = None
    blocking: Flag = False
    fixture_id: _OptionalText = None
    active_skills: Any = None
    files_manifest: Any = None
    memories: Any = None
    artifact_paths: Any = None
    enable_web_tools: Flag | None = None
    enable_spawn_agent: Flag | None = None

    @model_validator(mode="after")
    def _check_answer(self) -> Self:
        if self.verifier is None and not (self.answer or "").strip():
            raise ValueError("'answer' must be a nonempty string unless the row has a verifier")
        return self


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


def _read_row(
    target: OptimizationTarget,
    raw: dict[str, Any],
    skill_names: SkillLabelNames | None,
    *,
    location: str,
) -> tuple[DatasetRow, bool]:
    """Return the row, and whether the summary counts it as positive or blocking."""
    if target == "memory":
        memory = checked(MemoryRow.model_validate, raw, location=location)
        return memory, memory.worth_saving
    if target == "skills":
        skill = checked(SkillRow.model_validate, raw, location=location)
        labels = skill.labels(skill_names, location=location)
        return skill, bool(labels.primary or labels.pinned)
    case = checked(RlmRow.model_validate, raw, location=location)
    available = {canonical for canonical, reason in (skill_names or {}).values() if not reason}
    unknown = [name for name in case.skill_names if name not in available]
    if available and unknown:
        raise DatasetValidationError(f"{location}: unknown skill {unknown[0]!r} in 'skill_names'")
    return case, case.blocking


@dataclass
class _Tally:
    """Counts the rows, splits and lineages of one dataset."""

    target: OptimizationTarget
    splits: dict[str, int] = field(
        default_factory=lambda: dict.fromkeys(("train", "val", "holdout", "unspecified"), 0)
    )
    lineages: dict[str, str | None] = field(default_factory=dict)
    used: set[str] = field(default_factory=set)
    rows: int = 0
    groups: int = 0
    flagged: int = 0

    def add(self, row: DatasetRow, *, flagged: bool, location: str) -> None:
        self.rows += 1
        self.flagged += flagged
        self.splits[row.split or "unspecified"] += 1
        # Skills and memory have one held-out set, so their val rows count as holdout.
        split = "holdout" if row.split == "val" and self.target != "rlm" else row.split
        if split:
            self.used.add(split)
        if row.lineage is None:
            self.groups += 1
            return
        self.groups += row.lineage not in self.lineages
        earlier = self.lineages.get(row.lineage)
        if split and earlier and split != earlier:
            raise DatasetValidationError(
                f"{location}: lineage {row.lineage!r} leaks across multiple dataset splits"
            )
        self.lineages[row.lineage] = split or earlier

    def check_splits(self, *, enforce_min_rows: bool) -> None:
        """A run needs a row, and a lineage of its own, for each of its splits."""
        needed = ("train", "val", "holdout") if self.target == "rlm" else ("train", "holdout")
        if enforce_min_rows and self.rows < len(needed):
            raise DatasetValidationError(
                f"{self.target.upper()} datasets require at least {len(needed)} rows "
                f"(found {self.rows})"
            )
        if self.used and self.splits["unspecified"]:
            raise DatasetValidationError("Either all rows or no rows may specify 'split'")
        if enforce_min_rows and self.used and not self.used.issuperset(needed):
            raise DatasetValidationError(
                f"Explicit splits need at least one row each for {', '.join(needed)}"
            )
        if enforce_min_rows and not self.used and self.groups < len(needed):
            raise DatasetValidationError(
                f"At least {len(needed)} distinct lineages/groups are required "
                f"for '{self.target}' splits"
            )

    def summary(self) -> dict[str, Any]:
        summary = {
            "row_count": self.rows,
            "splits": self.splits,
            "lineage_count": len(self.lineages),
        }
        if self.target == "rlm":
            return {**summary, "blocking_count": self.flagged}
        return {
            **summary,
            "positive_count": self.flagged,
            "negative_count": self.rows - self.flagged,
        }


def validate_and_summarize_jsonl(
    raw_bytes: bytes,
    target: OptimizationTarget,
    skill_names: SkillLabelNames | None = None,
    *,
    strict_secrets: bool = True,
    enforce_min_rows: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Validate an optimization JSONL payload and return its raw rows plus summary metadata."""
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

    rows = []
    tally = _Tally(target)
    for line_no, raw in _jsonl_rows(text_body, limit=MAX_DATASET_ROWS):
        location = f"Line {line_no}"
        row, flagged = _read_row(target, raw, skill_names, location=location)
        tally.add(row, flagged=flagged, location=location)
        rows.append(raw)

    if not rows:
        raise DatasetValidationError("Dataset contains zero JSONL rows")
    tally.check_splits(enforce_min_rows=enforce_min_rows)
    return rows, tally.summary()
