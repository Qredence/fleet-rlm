"""Build the DSPy LMs for settings, optimization roles and decisions."""

from __future__ import annotations

import os
import re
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


# Providers without a key send this placeholder, because DSPy refuses an empty key and would
# otherwise read one from the host environment.
KEYLESS_API_KEY = "fleet-keyless"


def normalize_decision_model(
    model: str | None,
    *,
    dialect: str | None = None,
    api_mode: ProviderApiMode = "auto",
) -> str | None:
    cleaned = (model or "").strip()
    if dialect is None and cleaned.lower().startswith(("typesafe:", "typesafe/")):
        dialect, cleaned = "typesafe", cleaned[9:].strip()
    try:
        return format_model_and_type(dialect, api_mode, cleaned)[0]
    except ValueError:
        return None


def is_floating_decision_model(model: str | None) -> bool:
    """Whether a model name follows new Jev releases instead of pinning one."""
    return re.search(r"(^|[:/])\s*jev-(latest|preview)\s*$", (model or "").lower()) is not None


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
    # An explicit key, even an empty one, stops DSPy from reading provider environment keys.
    options: dict[str, Any] = {"api_key": settings.llm_api_key.get_secret_value()}
    if settings.llm_base_url:
        options["api_base"] = settings.llm_base_url
        options["api_key"] = options["api_key"] or KEYLESS_API_KEY
        if name.lower().startswith(("openai/", "openai:")):
            # OpenAI-compatible gateways reject Responses history, so multi-step RLM turns use
            # Chat. DSPy applies the model type to the slash form only.
            name, options["model_type"] = f"openai/{name[7:]}", "chat"
    if name.startswith("vllm/"):
        name = f"vllm:{name[5:]}"  # DSPy has no slash form for vLLM.
    return dspy.LM(name, **options)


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
