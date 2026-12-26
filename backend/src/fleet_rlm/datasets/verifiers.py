"""The checks a dataset row can declare for its answer and files."""

from collections.abc import Callable, Mapping
from typing import Annotated, Any, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    Field,
    PlainValidator,
    SerializerFunctionWrapHandler,
    TypeAdapter,
    ValidationInfo,
    WrapValidator,
    model_serializer,
    model_validator,
)

from ..skills import MAX_SKILL_BYTES

# The validation context for a row of a saved dataset. Up to 0.17.0 Fleet saved checks that an
# upload may no longer have, such as one with an unknown field. There they keep their old meaning.
SAVED = object()


def nonblank(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("must be a nonempty string")
    return value


type NonBlank = Annotated[str, PlainValidator(nonblank)]
type AnyText = Annotated[str, PlainValidator(str)]
type Flag = Annotated[bool, PlainValidator(bool)]
type _Listed[T] = Annotated[list[T], BeforeValidator(lambda value: value or [])]
type _Texts = _Listed[AnyText]


def _or_saved(read: Callable[[Any], object]) -> WrapValidator:
    """Skip the rules listed before this one in a saved row, and `read` its value instead."""
    return WrapValidator(
        lambda value, check, info: read(value) if info.context is SAVED else check(value)
    )


def _nonempty[T](value: T, info: ValidationInfo) -> T:
    if not value and info.context is not SAVED:
        raise ValueError("must not be empty")
    return value


type _CheckText = Annotated[
    str, Field(coerce_numbers_to_str=True), AfterValidator(nonblank), _or_saved(str)
]
type _Alternatives = Annotated[
    list[_CheckText],
    AfterValidator(_nonempty),
    BeforeValidator(lambda value: value if isinstance(value, list) else [value]),
]


class _Check(BaseModel, extra="forbid"):
    @model_validator(mode="before")
    @classmethod
    def _skip_unknown(cls, value: Any, info: ValidationInfo) -> Any:
        if info.context is SAVED and isinstance(value, Mapping):
            return {key: value[key] for key in cls.model_fields if key in value}
        return value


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
    png_nonblank: Annotated[bool, Field(strict=True), _or_saved(bool)] = False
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
    def _check_content(self, info: ValidationInfo) -> Self:
        if self.model_fields_set and not self._has_content_check() and info.context is not SAVED:
            raise ValueError("specify a content check or use true for file existence")
        return self

    @model_serializer(mode="wrap")
    def _serialize(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        if not self._has_content_check():
            return {}
        return handler(self)


def _file_check(value: object, info: ValidationInfo) -> object:
    """True only asks for the file to exist. In a saved row, so does anything but an object."""
    if value is True or (info.context is SAVED and not isinstance(value, Mapping)):
        return {}
    return value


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
    answer_verifier: Annotated["Verifier | None", Field(discriminator="type")] = None


type Verifier = (
    ExactVerifier | JsonVerifier | FactChecklistVerifier | RubricVerifier | ArtifactVerifier
)
_VERIFIER: TypeAdapter[Verifier | None] = TypeAdapter(
    Annotated[Verifier | None, Field(discriminator="type")]
)


def parse_verifier(raw: object, *, saved: bool = False) -> Verifier | None:
    """Read a case's checks. A case without any is compared with its reference answer."""
    return _VERIFIER.validate_python(raw, context=SAVED if saved else None)
