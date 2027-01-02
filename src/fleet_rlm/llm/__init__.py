"""LLM providers: their dialects, stored keys, endpoint checks, model lists and DSPy LMs."""

from fleet_rlm.llm.catalog import (
    ModelRoleKind,
    ProviderModel,
    ProviderProbeError,
    discover_gateway_decision_model_sync,
    list_models,
)
from fleet_rlm.llm.credentials import (
    CredentialEncryptionError,
    decrypt_secret,
    encrypt_secret,
    encryption_configured,
    mask_secret_hint,
)
from fleet_rlm.llm.dialects import KEYLESS_API_KEY, PROVIDER_DIALECTS
from fleet_rlm.llm.endpoints import EndpointValidationError, validate_endpoint_url
from fleet_rlm.llm.factory import (
    OwnedLMs,
    RoleModelConfig,
    close_lm,
    drain_pending_lm_closes,
    is_ambient_lm,
    is_floating_decision_model,
    is_timeout_error,
    iter_error_chain,
    optimizer_secrets,
    parse_provider_model,
    resolve_lm15_route,
    role_lm,
)
from fleet_rlm.llm.gateway import (
    NEON_GATEWAY_PROVIDERS,
    GatewayBillingError,
    WorkspaceModelRole,
    cached_gateway_chat_models,
    cached_gateway_decision_model,
    compile_gateway_route,
    ensure_neon_gateway_providers,
    extract_gateway_billing_error,
    invalidate_gateway_cache,
    is_neon_jev_model,
    record_gateway_models,
    uses_env_neon_gateway,
)
from fleet_rlm.llm.resolution import (
    InvalidWorkspaceSettings,
    ProviderRow,
    cached_models,
    env_model_dialect,
    is_valid_decision_model_name,
    merge_settings,
    resolve_branch_gateway_credentials,
    resolve_decision_lm,
    resolve_env_role_config,
    resolve_provider_credentials,
    resolve_provider_role_config,
    sanitize_overrides,
    settings_lm,
    settings_object,
    validate_env_model,
)
