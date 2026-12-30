"""LLM providers: their dialects, stored keys, endpoint checks, model lists and DSPy LMs."""

from .catalog import (
    ModelRoleKind,
    ProviderModel,
    ProviderProbeError,
    discover_gateway_decision_model_sync,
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
    OwnedLMs,
    RoleModelConfig,
    build_dspy_lm,
    close_lm,
    drain_pending_lm_closes,
    is_ambient_lm,
    is_floating_decision_model,
    is_timeout_error,
    iter_error_chain,
    optimizer_secrets,
    parse_provider_model,
    resolve_decision_lm,
    resolve_env_gateway_route,
    resolve_lm15_route,
    role_lm,
    settings_lm,
)
from .gateway import (
    NEON_GATEWAY_PROVIDERS,
    GatewayBillingError,
    cached_gateway_decision_model,
    compile_gateway_route,
    ensure_neon_gateway_providers,
    extract_gateway_billing_error,
    invalidate_gateway_cache,
    is_neon_jev_model,
    record_gateway_models,
    uses_env_neon_gateway,
)
from .resolution import (
    EDITABLE_SETTINGS_FIELDS,
    ProviderSpec,
    is_valid_decision_model_name,
    merge_settings,
    resolve_branch_gateway_credentials,
    resolve_env_role_config,
    resolve_provider_credentials,
    resolve_provider_role_config,
    sanitize_overrides,
)
