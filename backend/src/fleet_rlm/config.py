"""Environment configuration for the Fleet backend."""

import re
from collections.abc import Sequence
from importlib.metadata import version as installed_version
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote, unquote_plus, urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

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
]
type ProviderApiMode = Literal["auto", "chat", "responses"]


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


def image_name() -> str:
    return f"fleet-rlm-{installed_version('fleet-rlm')}-dspy-{installed_version('dspy')}"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="FLEET_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    database_url: str = Field(repr=False)
    database_direct_url: str = Field(repr=False)
    db_pool_size: int = 2
    db_max_overflow: int = 5
    db_pool_recycle_seconds: int = 300

    shared_deployment: bool = False
    provider_admin_token: SecretStr | None = None
    api_bearer_token: SecretStr | None = None
    chatgpt_plan_enabled: bool = False
    cors_origins: list[str] = Field(default_factory=lambda: ["http://localhost:5173"])
    max_concurrent_turns_per_worker: int = Field(default=16, ge=1, le=256)
    stale_run_timeout_seconds: int = Field(default=900, ge=30, le=86_400)

    daytona_api_key: SecretStr
    daytona_service_key: SecretStr | None = Field(
        default=None, validation_alias="DAYTONA_API_SERVICE_KEY", repr=False
    )
    daytona_image: str = Field(default_factory=image_name)
    daytona_region: str | None = None
    daytona_idle_timeout_minutes: int = Field(default=15, ge=1, le=1440)
    daytona_max_lifetime_minutes: int = Field(default=480, ge=1, le=1440)
    daytona_network_allow_domains: list[str] = Field(default_factory=list)
    daytona_optimize_spot: bool = False
    daytona_otel_enabled: bool = False
    daytona_exec_timeout_seconds: int = Field(default=120, ge=5, le=600)
    daytona_dataset_volume: str = Field(default="fleet-eval-datasets", min_length=1)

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
    llm_api_key: SecretStr
    decision_model: str = "typesafe:jev-latest"
    credentials_encryption_key: SecretStr | None = Field(default=None, repr=False)
    allow_private_llm_endpoints: bool = False
    allow_local_interpreter: bool = False

    rlm_max_iters: int = Field(default=20, ge=1, le=100)
    rlm_max_llm_calls: int = Field(default=50, ge=1, le=500)
    rlm_max_output_chars: int = Field(default=10_000, ge=500, le=200_000)
    rlm_max_depth: int = Field(default=4, ge=1, le=7)
    history_max_turns: int = Field(default=8, ge=0, le=100)
    history_max_chars: int = Field(default=16_000, ge=1_000, le=200_000)

    skills_dir: Path = Path("skills")
    # Set only for offline optimization workers: a snapshot of the installed skills in Postgres.
    installed_skills_file: Path | None = None
    optimized_program_path: Path | None = None
    skill_selector_path: Path | None = None
    memory_gate_path: Path | None = None

    optimization_database_url: SecretStr | None = Field(default=None, repr=False)
    neon_api_key: SecretStr | None = Field(default=None, repr=False)
    neon_project_id: str | None = None
    neon_parent_branch_id: str | None = None
    optimization_stale_timeout_seconds: int = Field(default=3600, ge=60, le=86_400)
    optimization_heartbeat_stale_seconds: int = Field(default=300, ge=30, le=86_400)
    eval_datasets_dir: Path = Path("eval_datasets")
    artifact_cache_dir: Path | None = None

    mlflow_tracking_uri: str | None = None
    mlflow_experiment: str = "fleet-rlm"
    mlflow_full_trace_capture: bool = False

    @model_validator(mode="after")
    def require_shared_credentials(self) -> "Settings":
        if self.shared_deployment:
            workspace = self.api_bearer_token.get_secret_value() if self.api_bearer_token else ""
            admin = (
                self.provider_admin_token.get_secret_value() if self.provider_admin_token else ""
            )
            if not workspace.strip() or not admin.strip() or workspace == admin:
                raise ValueError(
                    "Shared deployments require distinct FLEET_API_BEARER_TOKEN and "
                    "FLEET_PROVIDER_ADMIN_TOKEN values"
                )
            if self.chatgpt_plan_enabled:
                raise ValueError("ChatGPT plan usage requires a local deployment")
        return self

    @model_validator(mode="after")
    def require_named_fixture_experiment(self) -> "Settings":
        if self.mlflow_full_trace_capture and self.mlflow_experiment.strip() in {
            "",
            "Default",
            "fleet-rlm",
        }:
            raise ValueError("Full MLflow trace capture requires a dedicated fixture experiment")
        return self

    @field_validator("database_url", "database_direct_url")
    @classmethod
    def use_psycopg(cls, value: str) -> str:
        if value.startswith("postgresql://"):
            return value.replace("postgresql://", "postgresql+psycopg://", 1)
        if not value.startswith("postgresql+psycopg://"):
            raise ValueError("Expected a PostgreSQL URL using psycopg")
        return value

    @field_validator("optimization_database_url")
    @classmethod
    def use_psycopg_optional(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None:
            return None
        raw = value.get_secret_value().strip()
        if not raw:
            return None
        if raw.startswith("postgresql://"):
            return SecretStr(raw.replace("postgresql://", "postgresql+psycopg://", 1))
        if not raw.startswith("postgresql+psycopg://"):
            raise ValueError("Expected a PostgreSQL URL using psycopg")
        return SecretStr(raw)

    @field_validator("credentials_encryption_key")
    @classmethod
    def normalize_encryption_key(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None:
            return None
        raw = value.get_secret_value().strip()
        return SecretStr(raw) if raw else None

    @field_validator("daytona_dataset_volume")
    @classmethod
    def validate_dataset_volume(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("daytona_dataset_volume must not be empty")
        return cleaned


_SECRET_SCAN_RE = re.compile(
    r"(?:"
    r"sk-[A-Za-z0-9_-]{16,}"
    r"|dtn_[A-Za-z0-9_-]{12,}"
    r"|tvly-[A-Za-z0-9_-]{12,}"
    r"|napi_[A-Za-z0-9_-]{12,}"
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


def database_url_secrets(settings: Settings, *urls: str | None) -> list[str]:
    """Collect PostgreSQL DSNs and password values for exact-match redaction."""
    secrets = []
    optimization_url = settings.optimization_database_url
    for url in (
        settings.database_url,
        settings.database_direct_url,
        optimization_url.get_secret_value() if optimization_url is not None else None,
        *urls,
    ):
        if not url:
            continue
        secrets.append(url)
        try:
            parts = urlsplit(url)
            if password := parts.password:
                secrets.extend((password, unquote(password)))
            for pair in parts.query.split("&"):
                key, _, value = pair.partition("=")
                if value and unquote_plus(key) == "password":
                    secrets.extend((value, unquote_plus(value)))
        except ValueError:
            continue
    return secrets


def optimizer_settings_secrets(settings: Settings, *urls: str | None) -> list[str]:
    """Collect typed host credentials and database URL fragments for optimizer sinks."""
    values = database_url_secrets(settings, *urls)
    values.extend(value.get_secret_value() for _, value in settings if isinstance(value, SecretStr))
    return values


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
