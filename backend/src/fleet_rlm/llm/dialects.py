"""What Fleet knows about each provider's API and model ids."""

from __future__ import annotations

from dataclasses import dataclass

from fleet_rlm.config import ProviderApiMode, ProviderDialect

# Providers without a key send this placeholder, because DSPy refuses an empty key and would
# otherwise read one from the host environment.
KEYLESS_API_KEY = "fleet-keyless"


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
    def hosted(self) -> bool:
        """A provider at one official address. Users can add these with their own key."""
        return self.requires_api_key and self.default_base_url is not None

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
        ProviderDialectSpec(
            "neon_ai_gateway",
            "Neon AI Gateway",
            None,
            default_api_mode="auto",
            requires_api_key=False,
            requires_base_url=False,
            supports_api_mode=True,
        ),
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
