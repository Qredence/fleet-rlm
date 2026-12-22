"""The checks a dataset row can declare for its answer and files.

Unknown keys are ignored. Examples keep the raw mapping, because dataset fingerprints cover it.
"""

from collections.abc import Mapping
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    Field,
    PlainValidator,
    TypeAdapter,
    ValidationError,
)

from ..skills import MAX_SKILL_BYTES


def nonblank(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("must be a nonempty string")
    return value


type NonBlank = Annotated[str, PlainValidator(nonblank)]
type AnyText = Annotated[str, PlainValidator(str)]
type Flag = Annotated[bool, PlainValidator(bool)]
type _Texts = Annotated[list[AnyText], BeforeValidator(lambda value: value or [])]
type _Alternatives = Annotated[
    list[AnyText], BeforeValidator(lambda value: value if isinstance(value, list) else [value])
]


class SkillCheck(BaseModel):
    name: str | None = None
    max_bytes: int = MAX_SKILL_BYTES
    required_tokens: _Texts = []
    forbidden_tokens: _Texts = []


class SvgBar(BaseModel):
    x: float
    value: float


class SvgBars(BaseModel):
    """The bars of a simple chart, by axis label."""

    bars: dict[str, SvgBar]
    baseline: float
    units_per_value: float


class ArtifactCheck(BaseModel):
    """What one file must contain. Without any field the file only has to exist."""

    svg_labels: _Texts = []
    svg_bars: SvgBars | None = None
    png_nonblank: Flag = False
    min_size: int = 100
    json_equals: Any = None
    abs_tol: float = 0.0
    text_contains: _Texts = []
    text_excludes: _Texts = []
    skill_md: SkillCheck | None = None


def _file_check(value: object) -> object:
    """Anything but an object, such as true, only asks for the file to exist."""
    return value if isinstance(value, (Mapping, ArtifactCheck)) else {}


class _Verifier(BaseModel):
    allowed_urls: list[AnyText] | None = None


class ExactVerifier(_Verifier):
    type: Literal["exact"]
    expected: Any = None


class JsonVerifier(_Verifier):
    type: Literal["json"]
    expected: Any = None
    strict_json: Flag = False
    abs_tol: float = 0.0


class FactChecklistVerifier(_Verifier):
    type: Literal["fact_checklist"]
    required_patterns: Annotated[
        list[_Alternatives], BeforeValidator(lambda value: value or [])
    ] = []
    forbidden_patterns: _Texts = []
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
        dict[str, Annotated[ArtifactCheck, BeforeValidator(_file_check)]],
        BeforeValidator(lambda value: value or {}),
    ] = {}
    answer_verifier: Annotated["AnswerVerifier | None", Field(discriminator="type")] = None


class LabelCountVerifier(_Verifier):
    type: Literal["label_count"]
    labels: dict[NonBlank, NonBlank] = Field(min_length=1)
    path: NonBlank
    label: NonBlank
    count_key: NonBlank


AnswerVerifier = (
    ExactVerifier | JsonVerifier | FactChecklistVerifier | RubricVerifier | ArtifactVerifier
)
Verifier = AnswerVerifier | LabelCountVerifier
_VERIFIER: TypeAdapter[Verifier | None] = TypeAdapter(
    Annotated[Verifier | None, Field(discriminator="type")]
)


def parse_verifier(raw: object) -> Verifier | None:
    """Read a case's checks. A case without any is compared with its reference answer."""
    return _VERIFIER.validate_python(raw)


def known_verifier(raw: dict) -> dict:
    """Require a known type, and a complete label count. Loading a run checks the rest."""
    try:
        parse_verifier(raw)
    except ValidationError as error:
        where = error.errors()[0]["loc"]
        if not where or where[0] == "label_count":
            raise
    return raw
