"""The checks a dataset row can declare for its answer and files."""

from typing import Annotated, Any, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    Field,
    PlainValidator,
    SerializerFunctionWrapHandler,
    TypeAdapter,
    model_serializer,
    model_validator,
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
type _CheckText = Annotated[str, Field(coerce_numbers_to_str=True), AfterValidator(nonblank)]
type _Alternatives = Annotated[
    list[_CheckText],
    Field(min_length=1),
    BeforeValidator(lambda value: value if isinstance(value, list) else [value]),
]


class _Check(BaseModel, extra="forbid"):
    pass


class SkillCheck(_Check):
    name: str | None = None
    max_bytes: int = MAX_SKILL_BYTES
    required_tokens: list[_CheckText] = []
    forbidden_tokens: list[_CheckText] = []


class SvgBar(_Check):
    x: float
    value: float


class SvgBars(_Check):
    """The bars of a simple chart, by axis label."""

    bars: dict[NonBlank, SvgBar] = Field(min_length=1)
    baseline: float
    units_per_value: float


class ArtifactCheck(_Check):
    """What one file must contain. Without any field the file only has to exist."""

    svg_labels: list[_CheckText] = []
    svg_bars: SvgBars | None = None
    png_nonblank: bool = False
    min_size: int = 100
    json_equals: Any = None
    abs_tol: float = 0.0
    text_contains: list[_CheckText] = []
    text_excludes: list[_CheckText] = []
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


type _FileCheck = Annotated[
    ArtifactCheck, BeforeValidator(lambda value: {} if value is True else value)
]


class _Verifier(_Check):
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
    required_patterns: list[_Alternatives] = Field(min_length=1)
    forbidden_patterns: list[_CheckText] = []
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
    artifacts: dict[NonBlank, _FileCheck] = Field(min_length=1)
    answer_verifier: Annotated["Verifier | None", Field(discriminator="type")] = None


type Verifier = (
    ExactVerifier | JsonVerifier | FactChecklistVerifier | RubricVerifier | ArtifactVerifier
)
_VERIFIER: TypeAdapter[Verifier | None] = TypeAdapter(
    Annotated[Verifier | None, Field(discriminator="type")]
)


def parse_verifier(raw: object) -> Verifier | None:
    """Read a case's checks. A case without any is compared with its reference answer."""
    return _VERIFIER.validate_python(raw)
