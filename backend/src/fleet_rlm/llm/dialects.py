"""What Fleet knows about each provider's API, model ids and reasoning efforts."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, cast

from ..config import ProviderApiMode, ProviderDialect


@dataclass(frozen=True, slots=True)
class ProviderDialectSpec:
    dialect: ProviderDialect
    label: str
    default_base_url: str | None
    default_api_mode: ProviderApiMode = "auto"
    auth_scheme: Literal["bearer", "x-api-key", "x-goog-api-key"] = "bearer"
    requires_api_key: bool = True
    requires_base_url: bool = False
    models_path: str = "/models"
    supports_api_mode: bool = False

    @property
    def dspy_prefix(self) -> str:
        return "openai" if self.dialect == "openai_compatible" else self.dialect


PROVIDER_DIALECTS: dict[ProviderDialect, ProviderDialectSpec] = {
    spec.dialect: spec
    for spec in (
        ProviderDialectSpec(
            "openai", "OpenAI", "https://api.openai.com/v1", supports_api_mode=True
        ),
        ProviderDialectSpec(
            "openai_compatible",
            "OpenAI-Compatible Gateway",
            None,
            default_api_mode="chat",
            requires_api_key=False,
            requires_base_url=True,
            supports_api_mode=True,
        ),
        ProviderDialectSpec(
            "anthropic", "Anthropic", "https://api.anthropic.com/v1", auth_scheme="x-api-key"
        ),
        ProviderDialectSpec(
            "gemini",
            "Google Gemini",
            "https://generativelanguage.googleapis.com/v1beta",
            auth_scheme="x-goog-api-key",
        ),
        ProviderDialectSpec("openrouter", "OpenRouter", "https://openrouter.ai/api/v1"),
        ProviderDialectSpec("xai", "xAI", "https://api.x.ai/v1"),
        ProviderDialectSpec("groq", "Groq", "https://api.groq.com/openai/v1"),
        ProviderDialectSpec("deepseek", "DeepSeek", "https://api.deepseek.com"),
        ProviderDialectSpec(
            "ollama",
            "Ollama",
            "http://localhost:11434/v1",
            default_api_mode="chat",
            requires_api_key=False,
        ),
        ProviderDialectSpec(
            "vllm",
            "vLLM",
            "http://localhost:8000/v1",
            default_api_mode="chat",
            requires_api_key=False,
        ),
        ProviderDialectSpec(
            "typesafe",
            "TypeSafe (Jev)",
            "https://api.typesafe.ai",
            models_path="/v1/models",
        ),
    )
}


_OPENAI_COMPAT_DIALECTS = frozenset({"openai_compatible", "openai-compatible", "openai-chat"})
_OPENAI_MODEL_PREFIXES = ("openai-chat:", "openai-chat/", "openai:", "openai/")


def _model_id_without_prefix(model: str, prefixes: Sequence[str]) -> str:
    for prefix in prefixes:
        if model.lower().startswith(prefix):
            model = model[len(prefix) :]
            break
    if not model:
        raise ValueError("model must include a non-empty model identifier")
    return model


def _openai_model_and_type(
    model: str, api_mode: ProviderApiMode, *, compatible: bool
) -> tuple[str, ProviderApiMode]:
    bare = _model_id_without_prefix(model, _OPENAI_MODEL_PREFIXES)
    chat_prefix = model.lower().startswith(("openai-chat:", "openai-chat/"))
    if api_mode == "chat" or (api_mode == "auto" and (compatible or chat_prefix)):
        return f"openai-chat:{bare}", "chat"
    # Colon-qualified routing keeps a namespaced model ID intact for native Responses.
    separator = ":" if "/" in bare else "/"
    return f"openai{separator}{bare}", api_mode


def format_model_and_type(
    dialect: str | None, api_mode: ProviderApiMode, model: str
) -> tuple[str, ProviderApiMode]:
    cleaned = model.strip()
    if not cleaned:
        raise ValueError("model must be a non-empty string")

    normalized = (dialect or "").strip().lower()
    if not normalized:
        # CLI credentials may already identify a native or configured DSPy route.
        return cleaned, api_mode
    if normalized == "openai" or normalized in _OPENAI_COMPAT_DIALECTS:
        return _openai_model_and_type(cleaned, api_mode, compatible=normalized != "openai")

    if normalized == "sglang":
        # DSPy requires the colon form for this CLI-only dialect.
        bare = _model_id_without_prefix(cleaned, ("sglang:", "sglang/"))
        return f"sglang:{bare}", api_mode

    if normalized not in PROVIDER_DIALECTS:
        # The standalone CLI also accepts lm15/custom provider aliases outside the registry.
        if cleaned.lower().startswith((f"{normalized}:", f"{normalized}/")):
            return cleaned, api_mode
        return f"{normalized}/{cleaned}", api_mode

    spec = PROVIDER_DIALECTS[cast(ProviderDialect, normalized)]
    prefix = spec.dspy_prefix
    bare = _model_id_without_prefix(cleaned, (f"{prefix}:", f"{prefix}/"))
    if normalized == "gemini":
        bare = _model_id_without_prefix(bare, ("models/",))
    mode = "auto" if api_mode == "responses" and not spec.supports_api_mode else api_mode
    # lm15 resolves `provider:model` for every built-in provider; vLLM, SGLang and
    # TypeSafe do not resolve the slash form natively.
    return f"{prefix}:{bare}", mode


_STANDARD_EFFORTS = ("low", "medium", "high")
_EXTENDED_EFFORTS = (*_STANDARD_EFFORTS, "xhigh", "max")
_OPENAI_EFFORTS = {
    "gpt-6-luna": ("none", *_EXTENDED_EFFORTS),
    "gpt-6-sol": ("none", *_EXTENDED_EFFORTS),
    "gpt-6-astra": _EXTENDED_EFFORTS,
    "gpt-6.1-terra": ("none", *_EXTENDED_EFFORTS),
    "gpt-6.1-sol": _EXTENDED_EFFORTS,
    "gpt-6.2-sol": _EXTENDED_EFFORTS,
    "gpt-6.2-astra": _EXTENDED_EFFORTS,
    "gpt-5.4": ("none", *_STANDARD_EFFORTS, "xhigh"),
    "gpt-5.4-mini": ("none", *_STANDARD_EFFORTS, "xhigh"),
    "gpt-5.4-nano": ("none", *_STANDARD_EFFORTS, "xhigh"),
}
# Exact model levels, intersected with the wire formats supported by DSPy 3.5.
_REASONING_EFFORTS = {
    "openai": _OPENAI_EFFORTS,
    "anthropic": {
        "claude-sonnet-4-6": (*_STANDARD_EFFORTS, "max"),
        "claude-opus-4-6": (*_STANDARD_EFFORTS, "max"),
        "claude-opus-4-7": _EXTENDED_EFFORTS,
        "claude-opus-4-8": _EXTENDED_EFFORTS,
    },
    "gemini": {
        "gemini-3-flash-preview": ("minimal", *_STANDARD_EFFORTS),
        "gemini-3-pro-preview": ("low", "high"),
        "gemini-3.1-pro-preview": _STANDARD_EFFORTS,
        "gemini-3.1-flash-lite": ("minimal", *_STANDARD_EFFORTS),
    },
    "xai": {
        # The installed adapter rewrites "none" to "low" for Grok 4.3.
        "grok-4.3": ("low", "medium"),
        "grok-4.5": _STANDARD_EFFORTS,
        "grok-4.6": (*_STANDARD_EFFORTS, "xhigh"),
        "grok-4.7": (*_STANDARD_EFFORTS, "xhigh"),
    },
    "deepseek": {
        "deepseek-flash": ("none", "low", "high", "max"),
        "deepseek-v4-pro": ("none", "low", "high", "max"),
        "deepseek-v4-flash": ("none", "low", "high", "max"),
        "deepseek-v4.1-flash": ("none", "low", "high", "max"),
    },
    "openrouter": {
        "openai/gpt-5.4": ("none", *_STANDARD_EFFORTS, "xhigh"),
    },
}


def chat_reasoning_efforts(
    dialect: str, model: str, base_url: str | None = None
) -> tuple[str, ...]:
    if dialect == "chatgpt":
        return _OPENAI_EFFORTS.get(model, ())
    if dialect not in _REASONING_EFFORTS:
        return ()
    default_url = PROVIDER_DIALECTS[cast(ProviderDialect, dialect)].default_base_url or ""
    if base_url and base_url.rstrip("/") != default_url.rstrip("/"):
        return ()
    bare = model.removeprefix(f"{dialect}/").removeprefix("models/")
    if dialect == "openai":
        bare = bare.removeprefix("openai-chat:")
    return _REASONING_EFFORTS[dialect].get(bare, ())
