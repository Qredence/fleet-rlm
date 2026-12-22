"""The environment that an optimizer worker process receives."""

import json
import os
from urllib.parse import urlsplit

from .. import db as store
from ..config import ARTIFACT_LIMITS, RLM_LIMITS, Settings, psycopg_url
from ..resources import BACKEND_ROOT
from .common import (
    ResolvedRoleCredential,
    optimization_experiment,
    resolve_eval_datasets_dir,
    resolve_skills_dir,
)

_SUBPROCESS_ENV_PASSTHROUGH: tuple[str, ...] = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "TMPDIR",
    "TEMP",
    "TMP",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TZ",
    "TERM",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "HTTPX_CA_BUNDLE",
    "NO_PROXY",
    "no_proxy",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "http_proxy",
    "https_proxy",
    "PYTHONPATH",
    "VIRTUAL_ENV",
    "UV_CACHE_DIR",
    "XDG_CACHE_HOME",
    "XDG_CONFIG_HOME",
    "DSPY_CACHEDIR",
    "LITELLM_LOCAL_MODEL_COST_MAP",
)


def _credential_free_pg_url(raw_url: str) -> str:
    """Return a psycopg URL retaining host/port/db for guard_database_url without credentials."""
    try:
        parsed = urlsplit(psycopg_url(raw_url))
    except ValueError:
        return "postgresql+psycopg://redacted@blocked.invalid/blocked"
    host = parsed.hostname or "blocked.invalid"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port = f":{parsed.port}" if parsed.port is not None else ""
    path = parsed.path or "/neondb"
    return f"postgresql+psycopg://redacted@{host}{port}{path}"


def build_subprocess_env(
    effective: Settings,
    *,
    target: store.OptimizationJobTarget,
    local_interpreter: bool,
    decision_credential: ResolvedRoleCredential | None = None,
    database_required: bool = False,
) -> dict[str, str]:
    """Build an explicit allowlisted environment for the optimizer subprocess."""
    env = {key: os.environ[key] for key in _SUBPROCESS_ENV_PASSTHROUGH if key in os.environ}

    src_dir = str(BACKEND_ROOT / "src")
    existing_pythonpath = env.get("PYTHONPATH", "")
    pythonpath_parts = [part for part in existing_pythonpath.split(os.pathsep) if part]
    if src_dir not in pythonpath_parts:
        pythonpath_parts.insert(0, src_dir)
    env["PYTHONPATH"] = os.pathsep.join(pythonpath_parts)
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    if database_required:
        # Keep endpoint checks active without sharing the serving credentials.
        env["FLEET_DATABASE_URL"] = _credential_free_pg_url(effective.database_url)
        env["FLEET_DATABASE_DIRECT_URL"] = _credential_free_pg_url(effective.database_direct_url)

    # Workspace LLM / Decision model config
    env["FLEET_LLM_MODEL"] = effective.llm_model
    env["FLEET_SUB_LLM_MODEL"] = effective.sub_llm_model
    env["FLEET_LLM_API_KEY"] = (
        effective.llm_api_key.get_secret_value() if target == "rlm" else "disabled"
    )
    if effective.llm_base_url:
        env["FLEET_LLM_BASE_URL"] = effective.llm_base_url
    env["FLEET_DECISION_MODEL"] = effective.decision_model
    if (typesafe_key := os.environ.get("TYPESAFE_API_KEY")) and (
        target == "rlm" or not decision_credential or decision_credential.provider_id is None
    ):
        env["TYPESAFE_API_KEY"] = typesafe_key
    # Offline tools replay fixtures. Only skill availability depends on this key.
    if target in {"rlm", "skills", "skill_revision"} and effective.tavily_api_key:
        env["TAVILY_API_KEY"] = "available"

    env["FLEET_SKILLS_DIR"] = str(resolve_skills_dir(effective))
    env["FLEET_EVAL_DATASETS_DIR"] = str(resolve_eval_datasets_dir(effective))

    # MLflow tracking configuration
    if effective.mlflow_tracking_uri:
        env["FLEET_MLFLOW_TRACKING_URI"] = effective.mlflow_tracking_uri
    env["FLEET_MLFLOW_EXPERIMENT"] = optimization_experiment(effective)

    # Daytona credentials ONLY for non-local dspy.RLM runs
    needs_daytona = target in {"procedure_memory", "skill_revision"} or (
        target == "rlm" and not local_interpreter
    )
    limits = RLM_LIMITS | ARTIFACT_LIMITS if needs_daytona else RLM_LIMITS
    for key, value in effective.model_dump(include=limits).items():
        env[f"FLEET_{key.upper()}"] = str(value)
    if needs_daytona:
        env["FLEET_DAYTONA_API_KEY"] = effective.daytona_api_key.get_secret_value()
        env["FLEET_DAYTONA_IMAGE"] = effective.daytona_image
        if effective.daytona_region:
            env["FLEET_DAYTONA_REGION"] = effective.daytona_region
        env["FLEET_DAYTONA_IDLE_TIMEOUT_MINUTES"] = str(effective.daytona_idle_timeout_minutes)
        env["FLEET_DAYTONA_MAX_LIFETIME_MINUTES"] = str(effective.daytona_max_lifetime_minutes)
        env["FLEET_DAYTONA_NETWORK_ALLOW_DOMAINS"] = json.dumps(
            effective.daytona_network_allow_domains
        )
        env["FLEET_DAYTONA_OPTIMIZE_SPOT"] = json.dumps(effective.daytona_optimize_spot)
        env["FLEET_DAYTONA_OTEL_ENABLED"] = json.dumps(effective.daytona_otel_enabled)
    else:
        # Satisfy required Settings field without exposing the host Daytona key.
        env["FLEET_DAYTONA_API_KEY"] = "disabled"

    return env
