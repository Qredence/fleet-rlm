"""Optimization dataset rows, the checks they declare and their splits."""

import base64
import json
from collections.abc import Callable, Sequence
from random import Random
from typing import Annotated, Any, Literal, NamedTuple, Self

from pydantic import (
    AfterValidator,
    AliasChoices,
    BaseModel,
    BeforeValidator,
    Field,
    PlainValidator,
    SerializerFunctionWrapHandler,
    StrictBool,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_serializer,
    model_validator,
)

from fleet_rlm.config import contains_secret
from fleet_rlm.optimize.specs import ProgramName
from fleet_rlm.skills.registry import MAX_SKILL_BYTES, SkillLabelNames, leading_skill_pins

_GATE = {"train": 0.7, "holdout": 0.3}
_SHARES: dict[ProgramName, dict[str, float]] = {
    "agent": {"train": 0.6, "val": 0.2, "holdout": 0.2},
    "skills": _GATE,
    "memory": _GATE,
}


def split_cases[T](
    program: ProgramName, cases: Sequence[T], *, kind: Callable[[T], Any] = lambda _: None
) -> list[list[T]]:
    """Follow each case's own `split`, or share the cases out. A lineage stays in one part.

    Cases of each `kind` are spread over the parts. A gate has no val part, so its val cases score.
    """
    shares = _SHARES[program]
    parts: dict[str, list[T]] = {name: [] for name in shares}
    declared = [getattr(case, "split", None) for case in cases]
    lineages = [getattr(case, "lineage", None) for case in cases]
    if any(declared):
        if not all(declared):
            raise ValueError("Either all rows or no rows may specify 'split'")
        homes: dict[str, str] = {}
        for case, split, lineage in zip(cases, declared, lineages, strict=True):
            part = split if split in parts else "holdout"
            if lineage and homes.setdefault(lineage, part) != part:
                raise ValueError(f"The lineage {lineage!r} appears in more than one split")
            parts[part].append(case)
    else:
        groups: dict[object, list[T]] = {}
        for index, (case, lineage) in enumerate(zip(cases, lineages, strict=True)):
            groups.setdefault(lineage or index, []).append(case)
        order = list(groups.values())
        Random(0).shuffle(order)  # noqa: S311  # Deterministic non-cryptographic dataset split
        order.sort(key=lambda group: repr(kind(group[0])))
        for group in order:
            parts[min(parts, key=lambda name: len(parts[name]) / shares[name])].extend(group)
    if empty := [name for name, part in parts.items() if not part]:
        raise ValueError(f"The dataset needs more rows. Nothing is left for {', '.join(empty)}")
    return list(parts.values())


def nonblank(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("must be a nonempty string")
    return value


type NonBlank = Annotated[str, PlainValidator(nonblank)]
type AnyText = Annotated[str, PlainValidator(str)]

type _Listed[T] = Annotated[list[T], BeforeValidator(lambda value: value or [])]
type _Texts = _Listed[AnyText]


def _nonempty[T](value: T) -> T:
    if not value:
        raise ValueError("must not be empty")
    return value


type _CheckText = Annotated[str, Field(coerce_numbers_to_str=True), AfterValidator(nonblank)]
type _Alternatives = Annotated[
    list[_CheckText],
    AfterValidator(_nonempty),
    BeforeValidator(lambda value: value if isinstance(value, list) else [value]),
]


class _Check(BaseModel, extra="forbid"):
    pass


class SkillCheck(_Check):
    name: str | None = None
    max_bytes: int = MAX_SKILL_BYTES
    required_tokens: _Listed[_CheckText] = []
    forbidden_tokens: _Listed[_CheckText] = []


class SvgBar(_Check):
    x: float
    value: float


class SvgBars(_Check):
    """The bars of a simple chart, by axis label."""

    bars: Annotated[dict[_CheckText, SvgBar], AfterValidator(_nonempty)]
    baseline: float
    units_per_value: float


class ArtifactCheck(_Check):
    """What one file must contain. Without any field the file only has to exist."""

    svg_labels: _Listed[_CheckText] = []
    svg_bars: SvgBars | None = None
    png_nonblank: Annotated[bool, Field(strict=True)] = False
    min_size: int = 100
    json_equals: Any = None
    abs_tol: float = 0.0
    text_contains: _Listed[_CheckText] = []
    text_excludes: _Listed[_CheckText] = []
    skill_md: SkillCheck | None = None

    def _has_content_check(self) -> bool:
        return bool(
            self.svg_labels
            or self.svg_bars
            or self.png_nonblank
            or self.json_equals is not None
            or self.text_contains
            or self.text_excludes
            or self.skill_md
        )

    @model_validator(mode="after")
    def _check_content(self) -> Self:
        if self.model_fields_set and not self._has_content_check():
            raise ValueError("specify a content check or use true for file existence")
        return self

    @model_serializer(mode="wrap")
    def _serialize(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        if not self._has_content_check():
            return {}
        return handler(self)


def _file_check(value: object) -> object:
    """True only asks for the file to exist."""
    return {} if value is True else value


class _Verifier(_Check):
    allowed_urls: list[AnyText] | None = None


class ExactVerifier(_Verifier):
    type: Literal["exact"]
    expected: Any = None


class JsonVerifier(_Verifier):
    type: Literal["json"]
    expected: Any = None
    strict_json: StrictBool = False
    abs_tol: float = 0.0


class FactChecklistVerifier(_Verifier):
    type: Literal["fact_checklist"]
    required_patterns: Annotated[_Listed[_Alternatives], AfterValidator(_nonempty)] = Field(
        default=[], validate_default=True
    )
    forbidden_patterns: _Listed[_CheckText] = []
    max_sentences: int | None = None
    max_words: int | None = None


class RubricVerifier(_Verifier):
    type: Literal["rubric"]
    required_facts: _Texts = []
    required_urls: _Texts = []
    forbidden_claims: _Texts = []
    criteria: _Texts = []


class ArtifactVerifier(_Verifier):
    type: Literal["artifact"]
    artifacts: Annotated[
        dict[_CheckText, Annotated[ArtifactCheck, BeforeValidator(_file_check)]],
        AfterValidator(_nonempty),
        BeforeValidator(lambda value: value or {}),
    ] = Field(default={}, validate_default=True)
    answer_verifier: Annotated[Verifier | None, Field(discriminator="type")] = None


type Verifier = (
    ExactVerifier | JsonVerifier | FactChecklistVerifier | RubricVerifier | ArtifactVerifier
)
_VERIFIER: TypeAdapter[Verifier | None] = TypeAdapter(
    Annotated[Verifier | None, Field(discriminator="type")]
)


def parse_verifier(raw: object) -> Verifier | None:
    """Read a case's checks. A case without any is compared with its reference answer."""
    return _VERIFIER.validate_python(raw)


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
