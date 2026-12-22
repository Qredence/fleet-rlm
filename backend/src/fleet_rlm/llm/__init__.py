"""LLM providers: their dialects, stored keys, endpoint checks, model lists and DSPy LMs."""

from .catalog import (
    ProviderModel,
    ProviderProbeError,
    fetch_provider_models,
    listed_models,
    parse_models,
)
from .credentials import (
    CredentialEncryptionError,
    decrypt_secret,
    encrypt_secret,
    encryption_configured,
    mask_secret_hint,
)
from .dialects import PROVIDER_DIALECTS, chat_reasoning_efforts
from .endpoints import EndpointValidationError, validate_database_url, validate_endpoint_url
from .factory import (
    FLOATING_DECISION_MODELS,
    KEYLESS_API_KEY,
    RoleModelConfig,
    build_dspy_lm,
    is_floating_decision_model,
    normalize_decision_model,
    optimizer_secrets,
    resolve_decision_lm,
    role_lm,
    settings_lm,
)
