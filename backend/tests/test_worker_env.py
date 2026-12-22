"""What an optimizer worker process may see of the host's environment and settings."""

import os

import pytest

from fleet_rlm.config import Settings
from fleet_rlm.opt_runner import ResolvedRoleCredential, build_subprocess_env

_SETTINGS = Settings(  # type: ignore[call-arg]
    _env_file=None,
    database_url="postgresql://owner:serving-password@serving-host:6432/neondb?sslmode=require",
    database_direct_url="postgresql://owner:serving-password@direct-host/neondb",
    daytona_api_key="daytona-secret",
    daytona_image="offline",
    s3_access_key_id="s3-id-secret",
    s3_secret_access_key="s3-key-secret",
    llm_model="openai/gpt-4o-mini",
    sub_llm_model="openai/gpt-4o-mini",
    llm_api_key="workspace-secret",
    api_bearer_token="bearer-secret",
    neon_api_key="neon-secret",
    TAVILY_API_KEY="tavily-secret",
)


def test_worker_inherits_only_allowlisted_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    monkeypatch.setenv("PYTHONPATH", "/opt/extra")
    for name in ("OPENAI_API_KEY", "DAYTONA_API_KEY", "AWS_SECRET_ACCESS_KEY", "FLEET_S3_BUCKET"):
        monkeypatch.setenv(name, "host-secret")

    env = build_subprocess_env(
        _SETTINGS, target="skills", local_interpreter=False, database_required=True
    )

    assert env["HTTPS_PROXY"] == "http://proxy.example:3128"
    assert env["PYTHONPATH"].split(os.pathsep)[1:] == ["/opt/extra"]
    assert env["TAVILY_API_KEY"] == "available"
    # The worker checks the serving endpoint, so it gets the hosts without the credentials.
    assert env["FLEET_DATABASE_URL"] == ("postgresql+psycopg://redacted@serving-host:6432/neondb")
    assert env["FLEET_DATABASE_DIRECT_URL"] == "postgresql+psycopg://redacted@direct-host/neondb"
    assert not [name for name, value in env.items() if "secret" in value or "password" in value]


@pytest.mark.parametrize(
    ("target", "local_interpreter", "daytona_key", "llm_key"),
    [
        ("rlm", False, "daytona-secret", "workspace-secret"),
        ("rlm", True, "disabled", "workspace-secret"),
        ("skill_revision", False, "daytona-secret", "disabled"),
        ("procedure_memory", False, "daytona-secret", "disabled"),
        ("skills", False, "disabled", "disabled"),
        ("memory", False, "disabled", "disabled"),
    ],
)
def test_worker_gets_only_the_keys_its_target_uses(
    target, local_interpreter: bool, daytona_key: str, llm_key: str
) -> None:
    env = build_subprocess_env(_SETTINGS, target=target, local_interpreter=local_interpreter)

    assert env["FLEET_DAYTONA_API_KEY"] == daytona_key
    assert env["FLEET_LLM_API_KEY"] == llm_key
    assert ("FLEET_ARTIFACT_MAX_FILES" in env) is (daytona_key != "disabled")
    assert "FLEET_DATABASE_URL" not in env


def test_registered_decision_provider_replaces_the_host_typesafe_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TYPESAFE_API_KEY", "host-typesafe-key")
    registered = ResolvedRoleCredential(
        model="jev-1.14.0", provider_id="01900000-0000-7000-8000-000000000001"
    )

    def key(target, credential=None):
        env = build_subprocess_env(
            _SETTINGS, target=target, local_interpreter=False, decision_credential=credential
        )
        return env.get("TYPESAFE_API_KEY")

    assert key("skills") == key("rlm", registered) == "host-typesafe-key"
    assert key("skills", registered) is None
