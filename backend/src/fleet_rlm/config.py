"""Environment configuration for the Fleet backend."""

import json
import re
from collections.abc import Sequence
from contextlib import suppress
from importlib.metadata import version as installed_version
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import unquote, unquote_plus, urlsplit

from pydantic import (
    AliasChoices,
    BaseModel,
    Field,
    SecretStr,
    StringConstraints,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

type ProviderDialect = Literal[
    "openai",
    "openai_compatible",
    "anthropic",
    "gemini",
    "openrouter",
    "xai",
    "groq",
    "deepseek",
    "ollama",
    "vllm",
    "typesafe",
    "neon_ai_gateway",
]
type ProviderCredentialSource = Literal["explicit", "branch_env"]
type ProviderApiMode = Literal["auto", "chat", "responses"]
type ReasoningEffort = Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"]
type AuthMode = Literal["local", "bearer", "neon_auth"]

WORKSPACE_USER_ID = "fleet:workspace"
ADMIN_TOKEN_USER_ID = "fleet:admin-token"  # noqa: S105  # Synthetic principal ID, not a secret
_NEON_SUB_RE = re.compile(r"^[A-Za-z0-9._:@-]{1,128}$")

_NEON_GATEWAY_PATH_SUFFIXES = frozenset(
    {
        "/openai/v1",
        "/anthropic/v1",
        "/gemini/v1beta",
        "/typesafe/v1",
        "/openai",
        "/anthropic",
        "/gemini",
        "/typesafe",
        "/v1",
    }
)


def _has_unsafe_url_chars(raw: str, cleaned: str) -> bool:
    return (
        not cleaned
        or any(ch in "\r\n\t" or not ch.isprintable() for ch in raw)
        or any(ch.isspace() for ch in cleaned)
    )


def secure_endpoint_scheme(scheme: str, host: str) -> bool:
    return scheme == "https" or (scheme == "http" and host in {"localhost", "127.0.0.1", "::1"})


def normalize_neon_ai_gateway_base_url(url: str) -> str:
    """Normalize a Neon AI Gateway host URL by stripping known dialect suffixes."""
    cleaned = url.strip().rstrip("/")
    if _has_unsafe_url_chars(url, cleaned):
        raise ValueError("Neon AI Gateway base URL must be a valid URL without whitespace")
    try:
        parts = urlsplit(cleaned)
        _ = parts.port
    except ValueError as error:
        raise ValueError("Neon AI Gateway base URL has an invalid port") from error
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ValueError("Neon AI Gateway base URL must include scheme and host")
    if not secure_endpoint_scheme(parts.scheme, parts.hostname):
        raise ValueError("Neon AI Gateway base URL must use HTTPS except on loopback")
    if parts.username is not None or parts.password is not None:
        raise ValueError("Neon AI Gateway base URL must not include credentials")
    if parts.query or parts.fragment:
        raise ValueError("Neon AI Gateway base URL must not include query or fragment")
    path = parts.path.rstrip("/")
    if path and path.lower() not in _NEON_GATEWAY_PATH_SUFFIXES:
        raise ValueError(
            "Neon AI Gateway base URL must be the bare branch host without an extra path"
        )
    return f"{parts.scheme}://{parts.netloc}"


def format_jwt_sub(raw_sub: str) -> str:
    """Strictly validate a raw JWT ``sub`` claim without trimming or prefix stripping."""
    if (
        not raw_sub
        or raw_sub.startswith(("fleet:", "neon:"))
        or not _NEON_SUB_RE.fullmatch(raw_sub)
    ):
        raise ValueError("Invalid Neon Auth JWT subject")
    return f"neon:{raw_sub}"


def normalize_neon_user_id(raw: str) -> str:
    """Normalize a Neon Auth subject ID (bare or ``neon:``-prefixed) to ``neon:<sub>``."""
    cleaned = raw.strip()
    if not cleaned or cleaned.startswith("fleet:"):
        raise ValueError("Invalid Neon Auth user ID")
    try:
        return format_jwt_sub(cleaned.removeprefix("neon:"))
    except ValueError as error:
        raise ValueError("Invalid Neon Auth subject ID") from error


def normalize_member_user_id(raw: str) -> str:
    """Normalize a project member ID (``fleet:workspace`` or ``neon:<sub>``)."""
    cleaned = raw.strip()
    if cleaned == WORKSPACE_USER_ID:
        return WORKSPACE_USER_ID
    if cleaned.startswith("fleet:"):
        raise ValueError("Reserved principal cannot own projects")
    return normalize_neon_user_id(cleaned)


def _validate_neon_auth_url(url: str, *, label: str, strip_trailing_slash: bool) -> str:
    cleaned = url.strip().rstrip("/") if strip_trailing_slash else url.strip()
    if _has_unsafe_url_chars(url, cleaned):
        raise ValueError(f"{label} must be a valid URL without whitespace")
    try:
        parts = urlsplit(cleaned)
        _ = parts.port
    except ValueError as error:
        raise ValueError(f"{label} has an invalid port") from error
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ValueError(f"{label} must include scheme and host")
    if not secure_endpoint_scheme(parts.scheme, parts.hostname):
        raise ValueError(f"{label} must use HTTPS except on loopback")
    if parts.username is not None or parts.password is not None:
        raise ValueError(f"{label} must not include credentials")
    if parts.query or parts.fragment:
        raise ValueError(f"{label} must not include query or fragment")
    return cleaned


def _normalize_admin_items(items: Sequence[Any]) -> frozenset[str]:
    result: set[str] = set()
    for item in items:
        if not isinstance(item, str):
            raise ValueError("FLEET_ADMIN_USER_IDS entries must be strings")
        stripped = item.strip()
        if stripped:
            result.add(normalize_neon_user_id(stripped))
    return frozenset(result)


def _parse_admin_user_ids(value: Any) -> frozenset[str]:
    if value is None:
        return frozenset()
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return frozenset()
        if cleaned.startswith("["):
            try:
                parsed = json.loads(cleaned)
            except json.JSONDecodeError as error:
                raise ValueError("FLEET_ADMIN_USER_IDS must be valid JSON or CSV") from error
            if not isinstance(parsed, list):
                raise ValueError("FLEET_ADMIN_USER_IDS JSON value must be a list of strings")
            return _normalize_admin_items(parsed)
        return _normalize_admin_items(cleaned.split(","))
    if isinstance(value, (list, tuple, set, frozenset)):
        return _normalize_admin_items(tuple(value))
    raise ValueError("FLEET_ADMIN_USER_IDS must be a CSV string or list of strings")


def psycopg_url(url: str) -> str:
    """Select the psycopg driver in a PostgreSQL URL."""
    scheme, _, rest = url.strip().partition("://")
    if scheme not in {"postgresql", "postgresql+psycopg"}:
        raise ValueError("Database URL must start with postgresql:// or postgresql+psycopg://")
    return f"postgresql+psycopg://{rest}"


# Limits a workspace can change. Settings and the settings API check the same ranges.
RlmMaxIters = Annotated[int, Field(ge=1, le=100)]
RlmMaxLlmCalls = Annotated[int, Field(ge=1, le=500)]
RlmMaxOutputChars = Annotated[int, Field(ge=500, le=200_000)]
RlmMaxDepth = Annotated[int, Field(ge=1, le=7)]
HistoryMaxTurns = Annotated[int, Field(ge=0, le=100)]
HistoryMaxChars = Annotated[int, Field(ge=1_000, le=200_000)]
ExecTimeoutSeconds = Annotated[int, Field(ge=5, le=600)]

# Non-secret settings shared by worker environments and evaluation fingerprints.
RLM_LIMITS = {
    "rlm_max_iters",
    "rlm_max_llm_calls",
    "rlm_max_output_chars",
    "rlm_max_depth",
    "history_max_turns",
    "history_max_chars",
    "daytona_exec_timeout_seconds",
}
ARTIFACT_LIMITS = {
    "artifact_max_files",
    "artifact_max_file_bytes",
    "artifact_max_total_bytes",
    "artifact_scan_max_entries",
    "artifact_scan_max_bytes",
}
LM_LIMITS = {
    "lm_connect_timeout_seconds",
    "lm_read_timeout_seconds",
    "lm_write_timeout_seconds",
    "lm_pool_timeout_seconds",
    "lm_num_retries",
    "gate_read_timeout_seconds",
    "gate_num_retries",
    "turn_cancel_grace_seconds",
}
DAYTONA_EXECUTION_INSTRUCTIONS = (
    "Execute Python in /workspace. Inputs are under /workspace/files. "
    "Place generated files under /workspace/artifacts and clone repositories under /tmp. "
    "For high-precision arithmetic, "
    "prefer gmpy2 (MPFR) or mpmath when available. Prefer preinstalled packages: the "
    "network is usually blocked. To install a package, run "
    "'uv pip install --system <package>'; never use pip or python -m pip. "
    "Keep each Python cell well within the "
    "execution timeout; once an answer is verified with a trusted library or two independent "
    "checks, call SUBMIT rather than re-implementing heavy algorithms from scratch."
)


def image_name() -> str:
    fleet, dspy = installed_version("fleet-rlm"), installed_version("dspy")
    return f"fleet-rlm-{fleet}-dspy-{dspy}-py314"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="FLEET_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
        populate_by_name=True,
    )

    database_url: str = Field(repr=False)
    database_direct_url: str = Field(repr=False)
    db_pool_size: int = 2
    db_max_overflow: int = 5
    db_pool_recycle_seconds: int = 300

    shared_deployment: bool = False
    provider_admin_token: SecretStr | None = None
    api_bearer_token: SecretStr | None = None
    neon_auth_base_url: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "FLEET_NEON_AUTH_BASE_URL",
            "NEON_AUTH_BASE_URL",
        ),
    )
    neon_auth_jwks_url: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "FLEET_NEON_AUTH_JWKS_URL",
            "NEON_AUTH_JWKS_URL",
        ),
    )
    neon_auth_require_email_verification: bool = False
    admin_user_ids: Annotated[frozenset[str], NoDecode] = frozenset()
    max_concurrent_turns_per_user: int = Field(default=0, ge=0)
    max_concurrent_turns_per_worker: int = Field(default=16, ge=1, le=256)
    stale_run_timeout_seconds: int = Field(default=900, ge=30, le=86_400)

    daytona_api_key: SecretStr
    daytona_image: str = Field(default_factory=image_name)
    daytona_region: str | None = None
    daytona_cpu: float = Field(default=1.0, ge=0.5, le=64)
    daytona_memory_gib: float = Field(default=2.0, ge=0.5, le=128)
    daytona_disk_gib: int = Field(default=10, ge=10, le=512)
    daytona_idle_timeout_minutes: int = Field(default=15, ge=1, le=1440)
    daytona_max_lifetime_minutes: int = Field(default=480, ge=1, le=1440)
    daytona_network_allow_domains: list[str] = Field(default_factory=list)
    daytona_optimize_spot: bool = False
    daytona_otel_enabled: bool = False
    daytona_exec_timeout_seconds: ExecTimeoutSeconds = 120

    tavily_api_key: SecretStr | None = Field(
        default=None, validation_alias="TAVILY_API_KEY", repr=False
    )

    artifact_scan_max_entries: int = Field(default=10_000, ge=1)
    artifact_scan_max_bytes: int = Field(default=2 * 1024**3, ge=1)
    artifact_max_files: int = Field(default=32, ge=0)
    artifact_max_file_bytes: int = Field(default=64 * 1024**2, ge=0)
    artifact_max_total_bytes: int = Field(default=128 * 1024**2, ge=0)

    s3_bucket: str = "fleet-workspaces"
    s3_endpoint_url: str | None = None
    s3_region: str = "eu-central-1"
    s3_access_key_id: SecretStr | None = None
    s3_secret_access_key: SecretStr | None = None

    llm_model: str
    sub_llm_model: str
    llm_base_url: str | None = None
    llm_api_key: SecretStr | None = None
    neon_ai_gateway_base_url: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "FLEET_NEON_AI_GATEWAY_BASE_URL",
            "NEON_AI_GATEWAY_BASE_URL",
        ),
    )
    neon_ai_gateway_token: SecretStr | None = Field(
        default=None,
        repr=False,
        validation_alias=AliasChoices(
            "FLEET_NEON_AI_GATEWAY_TOKEN",
            "NEON_AI_GATEWAY_TOKEN",
        ),
    )
    decision_model: str = "typesafe:jev-latest"
    lm_connect_timeout_seconds: float = Field(default=10.0, gt=0, le=120)
    lm_read_timeout_seconds: float = Field(default=180.0, gt=0, le=600)
    lm_write_timeout_seconds: float = Field(default=30.0, gt=0, le=120)
    lm_pool_timeout_seconds: float = Field(default=10.0, gt=0, le=120)
    lm_num_retries: int = Field(default=1, ge=0, le=5)
    gate_read_timeout_seconds: float = Field(default=30.0, gt=0, le=120)
    gate_num_retries: int = Field(default=0, ge=0, le=3)
    turn_cancel_grace_seconds: float = Field(default=5.0, gt=0, le=60)
    credentials_encryption_key: SecretStr | None = Field(default=None, repr=False)
    allow_private_llm_endpoints: bool = False

    rlm_max_iters: RlmMaxIters = 20
    rlm_max_llm_calls: RlmMaxLlmCalls = 50
    rlm_max_output_chars: RlmMaxOutputChars = 10_000
    rlm_max_depth: RlmMaxDepth = 4
    history_max_turns: HistoryMaxTurns = 8
    history_max_chars: HistoryMaxChars = 16_000

    skills_dir: Path = Path("skills")

    mlflow_tracking_uri: str | None = None
    mlflow_experiment: str = "fleet-rlm"
    mlflow_full_trace_capture: bool = False

    @field_validator("api_bearer_token", "provider_admin_token")
    @classmethod
    def normalize_auth_token(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None:
            return None
        raw = value.get_secret_value().strip()
        return SecretStr(raw) if raw else None

    @field_validator("neon_auth_base_url")
    @classmethod
    def normalize_neon_auth_base_url(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        return _validate_neon_auth_url(value, label="Neon Auth base URL", strip_trailing_slash=True)

    @field_validator("neon_auth_jwks_url")
    @classmethod
    def normalize_neon_auth_jwks_url(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        return _validate_neon_auth_url(
            value, label="Neon Auth JWKS URL", strip_trailing_slash=False
        )

    @field_validator("admin_user_ids", mode="before")
    @classmethod
    def parse_admin_user_ids(cls, value: Any) -> frozenset[str]:
        return _parse_admin_user_ids(value)

    @property
    def auth_mode(self) -> AuthMode:
        if self.neon_auth_base_url:
            return "neon_auth"
        if self.api_bearer_token is not None:
            return "bearer"
        return "local"

    @property
    def neon_auth_issuer_origin(self) -> str | None:
        if not self.neon_auth_base_url:
            return None
        parts = urlsplit(self.neon_auth_base_url)
        return f"{parts.scheme}://{parts.netloc}"

    def _validate_bearer_tokens(self) -> None:
        workspace = self.api_bearer_token.get_secret_value() if self.api_bearer_token else ""
        admin = self.provider_admin_token.get_secret_value() if self.provider_admin_token else ""
        if self.shared_deployment and (not admin or workspace == admin):
            raise ValueError(
                "Shared deployments require distinct FLEET_API_BEARER_TOKEN and "
                "FLEET_PROVIDER_ADMIN_TOKEN values"
            )
        if admin and workspace == admin:
            raise ValueError(
                "FLEET_PROVIDER_ADMIN_TOKEN must be distinct from FLEET_API_BEARER_TOKEN"
            )

    @model_validator(mode="after")
    def validate_turn_budget(self) -> Settings:
        if self.stale_run_timeout_seconds < self.turn_cancel_grace_seconds + 2 + 5:
            raise ValueError("Reserve 5 seconds for execution after cancellation grace and cleanup")
        return self

    @model_validator(mode="after")
    def require_shared_credentials(self) -> Settings:
        if self.neon_auth_jwks_url and not self.neon_auth_base_url:
            raise ValueError("NEON_AUTH_JWKS_URL requires NEON_AUTH_BASE_URL")
        if self.neon_auth_base_url and self.api_bearer_token is not None:
            raise ValueError(
                "Configure either NEON_AUTH_BASE_URL or FLEET_API_BEARER_TOKEN, not both"
            )
        if self.neon_auth_base_url and not self.neon_auth_jwks_url:
            self.neon_auth_jwks_url = f"{self.neon_auth_base_url}/.well-known/jwks.json"
        if self.auth_mode == "local" and self.shared_deployment:
            raise ValueError(
                "Shared deployments require NEON_AUTH_BASE_URL or distinct "
                "FLEET_API_BEARER_TOKEN and FLEET_PROVIDER_ADMIN_TOKEN values"
            )
        if self.auth_mode == "bearer":
            self._validate_bearer_tokens()
        return self

    @model_validator(mode="after")
    def require_llm_credentials(self) -> Settings:
        has_key = self.llm_api_key is not None
        has_base = bool(self.llm_base_url and self.llm_base_url.strip())
        has_gateway_url = bool(self.neon_ai_gateway_base_url)
        has_gateway_token = bool(
            self.neon_ai_gateway_token and self.neon_ai_gateway_token.get_secret_value().strip()
        )
        if has_gateway_url != has_gateway_token:
            raise ValueError(
                "Configure both NEON_AI_GATEWAY_BASE_URL and NEON_AI_GATEWAY_TOKEN together"
            )
        if not (has_key or has_base or (has_gateway_url and has_gateway_token)):
            raise ValueError(
                "Configure FLEET_LLM_API_KEY, NEON_AI_GATEWAY_BASE_URL + NEON_AI_GATEWAY_TOKEN, "
                "or a keyless FLEET_LLM_BASE_URL"
            )
        return self

    @field_validator("neon_ai_gateway_base_url")
    @classmethod
    def normalize_gateway_url(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        return normalize_neon_ai_gateway_base_url(value)

    @field_validator("neon_ai_gateway_token")
    @classmethod
    def normalize_gateway_token(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None:
            return None
        raw = value.get_secret_value().strip()
        return SecretStr(raw) if raw else None

    @property
    def has_neon_ai_gateway(self) -> bool:
        return bool(
            self.neon_ai_gateway_base_url
            and self.neon_ai_gateway_token
            and self.neon_ai_gateway_token.get_secret_value().strip()
        )

    @property
    def llm_api_key_value(self) -> str:
        return self.llm_api_key.get_secret_value() if self.llm_api_key is not None else ""

    @model_validator(mode="after")
    def require_named_fixture_experiment(self) -> Settings:
        if self.mlflow_full_trace_capture and self.mlflow_experiment.strip() in {
            "",
            "Default",
            "fleet-rlm",
        }:
            raise ValueError("Full MLflow trace capture requires a dedicated fixture experiment")
        return self

    @field_validator("daytona_cpu", "daytona_memory_gib")
    @classmethod
    def require_half_step(cls, value: float) -> float:
        if round(value * 2) != value * 2:
            raise ValueError("Must be a multiple of 0.5")
        return value

    @field_validator("database_url", "database_direct_url")
    @classmethod
    def use_psycopg(cls, value: str) -> str:
        return psycopg_url(value)

    @field_validator("credentials_encryption_key")
    @classmethod
    def normalize_encryption_key(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None:
            return None
        raw = value.get_secret_value().strip()
        return SecretStr(raw) if raw else None

    def secrets(self) -> tuple[str, ...]:
        """Every credential to remove from what Fleet shows, logs or traces."""
        values = [value.get_secret_value() for _, value in self if isinstance(value, SecretStr)]
        for url in filter(None, (self.database_url, self.database_direct_url)):
            values.append(url)
            with suppress(ValueError):
                parts = urlsplit(url)
                passwords = [parts.password or ""]
                for pair in parts.query.split("&"):
                    key, _, value = pair.partition("=")
                    if unquote_plus(key) == "password":
                        passwords.append(value)
                for password in passwords:
                    values += (password, unquote(password), unquote_plus(password))
        return tuple(filter(None, values))


_SECRET_SCAN_RE = re.compile(
    r"(?:"
    r"sk-[A-Za-z0-9_-]{16,}"
    r"|dtn_[A-Za-z0-9_-]{12,}"
    r"|tvly-[A-Za-z0-9_-]{12,}"
    r"|napi_[A-Za-z0-9_-]{12,}"
    r"|nt_(?:live|test)_[A-Za-z0-9_-]{12,}"
    r"|xai-[A-Za-z0-9_-]{12,}"
    r"|gsk_[A-Za-z0-9_-]{16,}"
    r"|AIza[0-9A-Za-z_-]{20,}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|(?:AKIA|ASIA)[0-9A-Z]{16}"
    r"|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----(?:[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----)?"
    r"|postgres(?:ql)?(?:\+psycopg)?://[^\s\"'<>]+"
    r"|https?://[^/\s\"'@:]+:[^/\s\"'@]+@[^\s\"'<>]+"
    r"|Bearer\s+[A-Za-z0-9._~+/-]{16,}=*"
    r"|[?&](?:api_?key|access_?token|auth_?token|token|secret|password|key)=[^\s&\"'#<>]+"
    r")",
    re.IGNORECASE,
)
# Logs also contain CLI-style assignments that are valid text inside a dataset.
_LOG_SECRET_RE = re.compile(
    _SECRET_SCAN_RE.pattern + r"|gsk_[A-Za-z0-9_-]{12,}"
    r"|(?:api[_-]?key|token|secret|password)=[^\s&\"']{6,}",
    re.IGNORECASE,
)


def contains_secret(text: str) -> bool:
    """Return True if *text* matches any raw credential or secret pattern."""
    return bool(_SECRET_SCAN_RE.search(text))


def scrub_secrets[T](value: T, extra_secrets: Sequence[str] = ()) -> T:
    """Recursively redact secrets in strings, dicts, lists, and tuples."""
    ordered_extras = sorted({s for s in extra_secrets if s}, key=len, reverse=True)
    return _scrub_recursive(value, ordered_extras)


def _scrub_string(text: str, ordered_extras: Sequence[str]) -> str:
    cleaned = _LOG_SECRET_RE.sub("[REDACTED]", text)
    for secret in ordered_extras:
        cleaned = cleaned.replace(secret, "[REDACTED]")
    return cleaned


def _scrub_recursive(value: Any, ordered_extras: Sequence[str]) -> Any:
    if isinstance(value, str):
        return _scrub_string(value, ordered_extras)
    if isinstance(value, dict):
        return {
            (_scrub_string(k, ordered_extras) if isinstance(k, str) else k): _scrub_recursive(
                v, ordered_extras
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_scrub_recursive(item, ordered_extras) for item in value]
    if isinstance(value, tuple):
        return tuple(_scrub_recursive(item, ordered_extras) for item in value)
    return value


ModelName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class WorkspaceSettingsPatch(BaseModel, extra="forbid"):
    """Fields to override. Null removes an override."""

    llm_model: ModelName | None = None
    sub_llm_model: ModelName | None = None
    decision_model: ModelName | None = None
    rlm_max_iters: RlmMaxIters | None = None
    rlm_max_llm_calls: RlmMaxLlmCalls | None = None
    rlm_max_depth: RlmMaxDepth | None = None
    rlm_max_output_chars: RlmMaxOutputChars | None = None
    history_max_turns: HistoryMaxTurns | None = None
    history_max_chars: HistoryMaxChars | None = None
    daytona_exec_timeout_seconds: ExecTimeoutSeconds | None = None

    @field_validator(
        "rlm_max_iters",
        "rlm_max_llm_calls",
        "rlm_max_depth",
        "rlm_max_output_chars",
        "history_max_turns",
        "history_max_chars",
        "daytona_exec_timeout_seconds",
        mode="before",
    )
    @classmethod
    def _reject_bool_limits(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("must be an integer, not a boolean")
        return value
