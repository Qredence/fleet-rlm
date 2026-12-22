"""What Fleet knows about each provider's API, model ids and reasoning efforts."""

from __future__ import annotations

from dataclasses import dataclass
from typing import cast

from ..config import ProviderApiMode, ProviderDialect


@dataclass(frozen=True, slots=True)
class ProviderDialectSpec:
    dialect: ProviderDialect
    label: str
    default_base_url: str | None
    default_api_mode: ProviderApiMode = "auto"
    requires_api_key: bool = True
    requires_base_url: bool = False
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
        ProviderDialectSpec("anthropic", "Anthropic", "https://api.anthropic.com/v1"),
        ProviderDialectSpec(
            "gemini", "Google Gemini", "https://generativelanguage.googleapis.com/v1beta"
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
        ProviderDialectSpec("typesafe", "TypeSafe (Jev)", "https://api.typesafe.ai"),
    )
}


# Prefixes that name the route, or that a provider adds in front of its own model IDs.
_OPENAI_PREFIXES = ("openai:", "openai-chat:")
_ROUTE_PREFIXES = {
    "openai": _OPENAI_PREFIXES,
    "openai-chat": _OPENAI_PREFIXES,
    "gemini": ("gemini:", "models/"),
    "typesafe": ("typesafe:", "typesafe/"),
}


def format_model_and_type(
    dialect: str | None, api_mode: ProviderApiMode, model: str
) -> tuple[str, ProviderApiMode]:
    """Name a model as DSPy's `provider:model`, which sends IDs with slashes unchanged."""
    model = model.strip()
    provider = dialect
    if dialect in {"openai", "openai_compatible"}:
        prefers_chat = dialect == "openai_compatible" or model.startswith("openai-chat:")
        if api_mode == "auto" and prefers_chat:
            api_mode = "chat"
        provider = "openai-chat" if api_mode == "chat" else "openai"
    elif dialect and api_mode == "responses":
        api_mode = "auto"
    if provider:
        for prefix in _ROUTE_PREFIXES.get(provider, (f"{provider}:",)):
            model = model.removeprefix(prefix)
    if not model:
        raise ValueError("model must include a non-empty model identifier")
    # Without a dialect, CLI credentials already name a complete DSPy route.
    return (f"{provider}:{model}" if provider else model), api_mode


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
