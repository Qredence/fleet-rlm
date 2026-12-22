"""Build the DSPy LMs for settings, optimization roles and decisions."""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any, Literal
from urllib.parse import urlsplit

import dspy
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator

from ..config import ProviderApiMode, Settings, optimizer_settings_secrets
from .dialects import format_model_and_type


class RoleModelConfig(BaseModel):
    """Host-only credentials shared by the worker and job supervisor."""

    model_config = ConfigDict(frozen=True, hide_input_in_errors=True, str_strip_whitespace=True)

    model: str = Field(min_length=1)
    dialect: str | None = None
    api_mode: ProviderApiMode = "auto"
    api_key: str | None = Field(default=None, repr=False)
    base_url: str | None = Field(
        default=None, repr=False, validation_alias=AliasChoices("base_url", "api_base")
    )
    provider_name: str | None = Field(
        default=None, validation_alias=AliasChoices("provider_name", "name")
    )
    timeout: float | None = Field(default=None, strict=True, gt=0, allow_inf_nan=False)
    reasoning_effort: Literal["low", "medium", "high", "xhigh"] | None = None

    @field_validator("dialect", "api_mode", mode="before")
    @classmethod
    def normalize_provider(cls, value, info):
        if isinstance(value, str):
            value = value.strip().lower()
        if value is None or value == "":
            return "auto" if info.field_name == "api_mode" else None
        return value

    @field_validator("api_key", "base_url", "provider_name")
    @classmethod
    def empty_as_none(cls, value):
        return value or None


def optimizer_secrets[K: str](
    settings: Settings,
    database_url: str | None = None,
    roles: Mapping[K, RoleModelConfig] | None = None,
) -> list[str]:
    """Collect provider secrets for redaction in both supervisor and worker outputs."""
    secrets = optimizer_settings_secrets(settings, database_url)
    for spec in (roles or {}).values():
        if spec.api_key:
            secrets.append(spec.api_key)
        if spec.base_url:
            try:
                parsed = urlsplit(spec.base_url)
                if parsed.password or parsed.username:
                    secrets.append(spec.base_url)
                    if parsed.password:
                        secrets.append(parsed.password)
            except ValueError:
                continue
    for env_key in (
        "TYPESAFE_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "OPENROUTER_API_KEY",
        "XAI_API_KEY",
        "GROQ_API_KEY",
        "DEEPSEEK_API_KEY",
    ):
        env_val = os.environ.get(env_key)
        if env_val:
            secrets.append(env_val)
    return list(dict.fromkeys(s for s in secrets if len(s) >= 4))


# Registered providers without a stored key send this placeholder so DSPy never falls
# back to a host provider environment key.
KEYLESS_API_KEY = "fleet-keyless"


FLOATING_DECISION_MODELS: frozenset[str] = frozenset(
    {"typesafe:jev-latest", "typesafe:jev-preview"}
)
_FLOATING_JEV_ALIASES: frozenset[str] = frozenset({"jev-latest", "jev-preview"})


def normalize_decision_model(
    model: str | None,
    *,
    dialect: str | None = None,
    api_mode: ProviderApiMode = "auto",
) -> str | None:
    if not isinstance(model, str):
        return None
    cleaned = model.strip()
    if not cleaned:
        return None
    if dialect:
        try:
            normalized, _ = format_model_and_type(dialect, api_mode, cleaned)
        except ValueError:
            return None
        return normalized
    lower = cleaned.lower()
    if lower.startswith(("typesafe:", "typesafe/")):
        bare = cleaned[9:].strip()
        return f"typesafe:{bare}" if bare else None
    return cleaned


def is_floating_decision_model(model: str | None, *, dialect: str | None = None) -> bool:
    cleaned = normalize_decision_model(model, dialect=dialect)
    if cleaned is None:
        return False
    lower = cleaned.lower()
    if lower.startswith("provider/"):
        parts = cleaned.split("/", 2)
        return len(parts) == 3 and is_floating_decision_model(parts[2])
    if lower in FLOATING_DECISION_MODELS or lower in _FLOATING_JEV_ALIASES:
        return True
    tail = lower.rsplit(":", 1)[-1].rsplit("/", 1)[-1]
    return tail in _FLOATING_JEV_ALIASES


def build_dspy_lm(
    dialect: str | None,
    api_mode: ProviderApiMode,
    model: str,
    api_key: str | None = None,
    base_url: str | None = None,
    **kwargs: Any,
) -> dspy.LM:
    """Construct a native lm15 `dspy.LM` from a Fleet provider record or role credential.

    Fleet only normalizes stored model ids into DSPy's `provider:model` route; a missing
    key is left to DSPy's provider credential chain, so registry callers pass a key.
    """
    full_model, resolved_model_type = format_model_and_type(dialect, api_mode, model)
    lm_kwargs = {key: value for key, value in kwargs.items() if value is not None}

    resolved_key = api_key.strip() if isinstance(api_key, str) and api_key.strip() else None
    if resolved_key is not None:
        lm_kwargs["api_key"] = resolved_key

    resolved_base = base_url.strip() if isinstance(base_url, str) and base_url.strip() else None
    if resolved_base is not None:
        lm_kwargs["api_base"] = resolved_base

    return dspy.LM(full_model, model_type=resolved_model_type, **lm_kwargs)


def resolve_decision_lm(
    settings: Settings,
    decision_lm: dspy.BaseLM | None = None,
) -> dspy.BaseLM:
    if decision_lm is not None:
        return decision_lm
    current = getattr(dspy.settings, "lm", None)
    if current is not None and getattr(current, "model", None) == settings.decision_model:
        return current
    return dspy.LM(settings.decision_model)


def settings_lm(settings: Settings, name: str) -> dspy.LM:
    # An explicit empty key prevents DSPy from falling back to provider environment keys.
    api_key = settings.llm_api_key.get_secret_value()
    if settings.llm_base_url:
        # OpenAI-compatible gateways reject Responses history, so multi-step RLM turns use Chat.
        model_type = "chat" if name.lower().startswith(("openai/", "openai:")) else "auto"
        return dspy.LM(name, api_key=api_key, api_base=settings.llm_base_url, model_type=model_type)
    return dspy.LM(name, api_key=api_key)


def role_lm(spec: RoleModelConfig) -> dspy.LM:
    return build_dspy_lm(
        spec.dialect,
        spec.api_mode,
        spec.model,
        api_key=spec.api_key,
        base_url=spec.base_url,
        timeout=spec.timeout,
        **({"reasoning_effort": spec.reasoning_effort} if spec.reasoning_effort else {}),
    )
