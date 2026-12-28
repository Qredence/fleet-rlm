"""LLM providers: their dialects, stored keys, endpoint checks, model lists and DSPy LMs."""

from .catalog import (
    ProviderModel,
    ProviderProbeError,
    list_models,
)
from .credentials import (
    CredentialEncryptionError,
    decrypt_secret,
    encrypt_secret,
    encryption_configured,
    mask_secret_hint,
)
from .dialects import PROVIDER_DIALECTS
from .endpoints import EndpointValidationError, validate_endpoint_url
from .factory import (
    KEYLESS_API_KEY,
    RoleModelConfig,
    build_dspy_lm,
    close_lm,
    is_floating_decision_model,
    optimizer_secrets,
    parse_provider_model,
    resolve_decision_lm,
    resolve_lm15_route,
    role_lm,
    settings_lm,
)
