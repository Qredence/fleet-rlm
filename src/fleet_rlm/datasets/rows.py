"""Read and check the rows of an optimization dataset."""

import base64
import json
from collections.abc import Callable
from typing import Annotated, Any, Literal, NamedTuple, Self

from pydantic import (
    AliasChoices,
    BaseModel,
    BeforeValidator,
    Field,
    PlainValidator,
    StrictBool,
    ValidationError,
    field_validator,
    model_validator,
)

from fleet_rlm.config import contains_secret
from fleet_rlm.datasets.splits import split_cases
from fleet_rlm.datasets.verifiers import AnyText, NonBlank, nonblank, parse_verifier
from fleet_rlm.optimize.specs import ProgramName
from fleet_rlm.skills.registry import SkillLabelNames, leading_skill_pins

type SplitKind = Literal["train", "val", "holdout"]

MAX_DATASET_BYTES = 10 * 1024 * 1024
MAX_DATASET_ROWS = 2000


class DatasetValidationError(ValueError):
    """Raised when an optimization JSONL dataset fails schema, split, size, or secret validation."""


def checked[T](validate: Callable[[Any], T], raw: object, *, location: str) -> T:
    """Validate one value. `location` names its line or file in the error."""
    try:
        return validate(raw)
    except ValidationError as error:
        problems = error.errors(include_url=False)
        problem = problems[0]
        if problem["loc"][:1] == ("verifier",):
            # Prefer the misspelled key to the missing field it was meant to supply.
            problem = next((p for p in problems if p["type"] == "extra_forbidden"), problem)
        path = list(problem["loc"])
        # Discriminated unions insert the selected type after each verifier field.
        index = 0
        while index + 1 < len(path) and path[index] in ("verifier", "answer_verifier"):
            path.pop(index + 1)
            index += 1
        where = ".".join(map(str, path))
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
    """Bounded project guidance."""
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
    status: Annotated[Literal["approved", "pending"] | None, _stripped] = None
    approved: StrictBool = True


class DatasetRow(BaseModel):
    split: Annotated[SplitKind | None, _stripped, _empty_is_unset] = None
    lineage: Annotated[_Text | None, _empty_is_unset] = None


class MemoryRow(DatasetRow):
    task: _Text
    answer: _LooseText = ""
    worth_saving: StrictBool
    action: Literal["insert", "update", "skip"] | None = None
    existing_memories: _List[ExistingMemory] = []

    @model_validator(mode="after")
    def _check_action(self) -> Self:
        if self.action is not None and (self.action != "skip") != self.worth_saving:
            raise ValueError("action conflicts with worth_saving")
        if self.action == "update" and not self.existing_memories:
            raise ValueError("update requires an existing memory")
        return self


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
    needs_skill: StrictBool | None = None
    secondary_skills: _List[_SkillName] = []
    pinned_skills: _List[_SkillName] = []
    forbidden_skills: _List[_SkillName] = []

    @field_validator("needs_skill", mode="before")
    @classmethod
    def _require_boolean_label(cls, value: object) -> object:
        if value is None:
            raise ValueError("needs_skill must be a boolean when supplied")
        return value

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
    """A case for the workspace agent."""

    task: _Text
    answer: Annotated[str | None, PlainValidator(_string_or_null)] = None
    verifier: dict | None = None
    skill_names: _List[_SkillName] = []
    prior_turns: _List[PriorTurn] = []
    project_instructions: Annotated[str, PlainValidator(_project_instructions)] = ""
    input_files: InlineFiles = {}
    web_fixtures: dict | None = None
    max_expected_actions: Annotated[int, Field(strict=True, ge=1)] | None = None
    memories: _List[_Text] = []

    id: _Text | None = None
    fixture_id: _OptionalText = None

    def case_id(self, number: int) -> str:
        return self.id or f"row-{number}"

    @field_validator("verifier")
    @classmethod
    def _check_verifier(cls, value: dict | None) -> dict | None:
        parse_verifier(value)
        return value

    @model_validator(mode="after")
    def _check_answer(self) -> Self:
        if self.verifier is None and not (self.answer or "").strip():
            raise ValueError("'answer' must be a nonempty string unless the row has a verifier")
        return self


def _json_object(line: str, location: str) -> dict[str, Any]:
    try:
        value = json.loads(line)
    except json.JSONDecodeError as error:
        raise DatasetValidationError(f"{location}: invalid JSON ({error.msg})") from error
    if not isinstance(value, dict):
        raise DatasetValidationError(f"{location}: each JSONL line must be a JSON object")
    return value


_ROWS: dict[ProgramName, type[DatasetRow]] = {
    "agent": RlmRow,
    "skills": SkillRow,
    "memory": MemoryRow,
}


def read_dataset(raw: bytes, program: ProgramName) -> list[dict[str, Any]]:
    """Check an upload and return its rows. A row's own names, such as skills, wait for a run."""
    if len(raw) > MAX_DATASET_BYTES:
        raise DatasetValidationError("Dataset exceeds 10 MiB limit")
    try:
        text = raw.decode()
    except UnicodeDecodeError as error:
        raise DatasetValidationError("Dataset must be UTF-8 encoded JSONL") from error
    if contains_secret(text):
        raise DatasetValidationError(
            "Dataset appears to contain raw credentials or API keys; "
            "remove secrets before uploading"
        )
    lines = [(n, line) for n, line in enumerate(text.splitlines(), 1) if line.strip()]
    if len(lines) > MAX_DATASET_ROWS:
        raise DatasetValidationError(f"Dataset cannot exceed {MAX_DATASET_ROWS} rows")
    values, rows = [], []
    agent_ids: set[str] = set()
    for number, line in lines:
        location = f"Line {number}"
        values.append(_json_object(line, location))
        row = checked(_ROWS[program].model_validate, values[-1], location=location)
        if isinstance(row, SkillRow):
            row.labels(None, location=location)
        elif isinstance(row, RlmRow):
            case_id = row.case_id(len(values))
            if case_id in agent_ids:
                raise DatasetValidationError(f"{location}: id {case_id!r} is used twice")
            agent_ids.add(case_id)
        rows.append(row)
    try:
        split_cases(program, rows)
    except ValueError as error:
        raise DatasetValidationError(str(error)) from error
    return values
