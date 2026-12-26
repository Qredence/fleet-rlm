"""Ask a provider which models it offers and how hard each can think."""

from __future__ import annotations

import asyncio
from typing import Annotated, Any, get_args

from dspy.lm15 import AsyncLMRouter, LM15Error, RouterConfig
from pydantic import AliasChoices, AliasPath, BaseModel, BeforeValidator, Field

from ..config import ProviderDialect, ReasoningEffort
from ..dspy_internals import model_info
from .dialects import PROVIDER_DIALECTS, format_model_and_type
from .factory import KEYLESS_API_KEY

_EFFORTS: tuple[str, ...] = get_args(ReasoningEffort.__value__)
_TIMEOUT_SECONDS = 8.0


class ProviderProbeError(RuntimeError):
    """Raised when a provider can't list its models."""


def _read_efforts(value: Any) -> tuple[str, ...]:
    if isinstance(value, dict):  # Anthropic says for each level whether it is supported.
        value = [k for k, v in value.items() if isinstance(v, dict) and v.get("supported") is True]
    return tuple(level for level in _EFFORTS if isinstance(value, list | tuple) and level in value)


# Providers disagree on optional fields, so an unexpected type counts as missing.
_Text = Annotated[
    str | None, BeforeValidator(lambda v: v.strip() or None if isinstance(v, str) else None)
]
_List = Annotated[list[Any], BeforeValidator(lambda v: v if isinstance(v, list) else [])]
_Efforts = Annotated[tuple[str, ...], BeforeValidator(_read_efforts)]


class ProviderModel(BaseModel):
    """A chat model, as Fleet saves it."""

    id: str
    label: str | None = None
    owned_by: str | None = None
    efforts: _Efforts = ()


class ListedModel(BaseModel):
    """What Fleet reads from one entry of a provider's model list."""

    id: str
    name: _Text = None
    display_name: _Text = Field(None, validation_alias=AliasChoices("display_name", "displayName"))
    owned_by: _Text = None
    type: _Text = None
    outputs: _List = Field([], validation_alias=AliasPath("architecture", "output_modalities"))
    methods: _List = Field([], validation_alias="supportedGenerationMethods")
    release_date: _Text = None
    efforts: _Efforts = Field(
        (),
        validation_alias=AliasChoices(
            AliasPath("capabilities", "effort"),  # Anthropic
            AliasPath("capabilities", "reasoning_effort"),  # xAI
            AliasPath("reasoning", "supported_efforts"),  # OpenRouter
            AliasPath("effort", "supported_levels"),  # DeepSeek
        ),
    )

    def answers_in_text(self) -> bool:
        return (
            " " not in self.id
            and self.id.isprintable()
            and self.type in {None, "model", "language", "chat", "text"}
            and (not self.outputs or "text" in self.outputs)
            and (not self.methods or "generateContent" in self.methods)
        )


async def listed_models(
    dialect: ProviderDialect, base_url: str | None, api_key: str | None
) -> list[ListedModel]:
    """Read a provider's model list. The caller checks an address it doesn't trust first."""
    route, _ = format_model_and_type(dialect, "auto", "_")
    provider = route.partition(":")[0]
    base = (base_url or PROVIDER_DIALECTS[dialect].default_base_url or "").rstrip("/")
    if dialect == "typesafe":
        base = base.removesuffix("/v1")
    # An empty environment and a key of our own keep host keys away from the provider.
    router = AsyncLMRouter(
        RouterConfig(
            api_keys={provider: api_key or KEYLESS_API_KEY}, base_urls={provider: base}, env={}
        )
    )
    try:
        async with asyncio.timeout(_TIMEOUT_SECONDS):
            models = await router.lm(route).list_models()
    except (LM15Error, TimeoutError, ValueError) as error:
        # The message can quote the provider's reply, so name only the kind and status.
        status = getattr(error, "status", None)
        reason = f"HTTP {status}" if status else type(error).__name__
        raise ProviderProbeError(f"Could not list the provider's models ({reason})") from error
    finally:
        await router.aclose()
    if not models:
        raise ProviderProbeError("The provider listed no models")
    return [ListedModel.model_validate(m.origin.provider_data | {"id": m.id}) for m in models]


async def list_models(
    dialect: ProviderDialect, base_url: str | None, api_key: str | None
) -> list[ProviderModel]:
    """Read a provider's chat models, sorted by ID."""
    models = {
        entry.id: ProviderModel(
            id=entry.id,
            label=entry.display_name or entry.name or entry.id,
            owned_by=entry.owned_by,
            # DSPy can't turn Grok's thinking off: it sends "none" as "low".
            efforts=tuple(e for e in entry.efforts if dialect != "xai" or e != "none"),
        )
        for entry in await listed_models(dialect, base_url, api_key)
        if entry.answers_in_text()
    }
    return sorted(models.values(), key=lambda model: (model.id.casefold(), model.id))


def catalog_efforts(provider: str, model: str) -> tuple[str, ...]:
    """The levels DSPy's catalog lists for a model. The first call may download the catalog."""
    info = model_info(provider, model)
    levels = {level: info.get(f"supports_{level}_reasoning_effort") for level in _EFFORTS}
    if not info.get("supports_reasoning") or set(levels.values()) == {None}:
        return ()
    # The catalog names only the levels that differ from the usual three.
    usual = {"low", "medium", "high"}
    return tuple(e for e, known in levels.items() if (e in usual if known is None else known))
