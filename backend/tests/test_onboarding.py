"""The init wizard's flow, driven by a scripted toolkit instead of a terminal."""

import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from dotenv import dotenv_values
from pydantic import SecretStr, ValidationError

from fleet_rlm import onboarding


class ScriptedToolkit:
    """Answers prompts by label prefix, in order; unanswered prompts take their default."""

    def __init__(self, answers: dict[str, list[Any]]) -> None:
        self.answers = answers
        self.asked: list[str] = []
        self.shown: list[str] = []
        self.validators: dict[str, Any] = {}

    def _answer(self, label: str, fallback: Any) -> Any:
        self.asked.append(label)
        for prefix, queue in self.answers.items():
            if label.startswith(prefix) and queue:
                return queue.pop(0)
        return fallback

    def input(self, label: str, default: str = "", **kwargs: Any) -> str:
        if kwargs.get("validator") is not None:
            self.validators[label] = kwargs["validator"]
        # Like rich-toolkit's Input, an empty answer takes the default.
        return self._answer(label, default) or default

    def ask(
        self, label: str, options: list, default: Any = None, multiple: bool = False, **kwargs: Any
    ) -> Any:
        return self._answer(label, [] if multiple else default or options[0]["value"])

    def confirm(self, label: str, default: bool = True, **kwargs: Any) -> bool:
        return self._answer(label, default)

    def print(self, *renderables: Any, **kwargs: Any) -> None:
        self.shown.append(" ".join(map(str, renderables)))

    print_title = print

    def print_line(self) -> None:
        pass

    @contextmanager
    def progress(self, title: str, **kwargs: Any) -> Iterator[SimpleNamespace]:
        yield SimpleNamespace(log=self.shown.append, set_error=self.shown.append)


@pytest.fixture
def workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    for key in list(os.environ):
        if key.startswith(
            ("FLEET_", "DAYTONA_", "TAVILY_", "TYPESAFE_", "NEON_AI_GATEWAY_", "NEON_AUTH_")
        ):
            monkeypatch.delenv(key)
    return tmp_path


@pytest.fixture
def services(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Replace each service check with a recorder."""
    checked: list[str] = []

    async def daytona(settings: object) -> None:
        checked.append("daytona")

    monkeypatch.setattr(onboarding, "_check_postgres", lambda s: checked.append("postgres"))
    monkeypatch.setattr(onboarding, "_check_storage", lambda s: checked.append("storage"))
    monkeypatch.setattr(onboarding, "_check_daytona", daytona)
    monkeypatch.setattr(onboarding, "_check_typesafe", lambda key: checked.append("typesafe"))
    monkeypatch.setattr(onboarding, "_check_llm", lambda s: checked.append("llm"))
    return checked


FIRST_RUN = {
    "Postgres pooled URL": ["postgresql://u:p@db/pooled"],
    "Postgres direct URL": ["postgresql://u:p@db/direct"],
    "Object storage endpoint": ["https://storage.example"],
    "Access key ID": ["akid"],
    "Secret access key": ["secret"],
    "Daytona API key": ["dtn"],
    "Which provider": ["anthropic"],
    "Model": ["claude-sonnet-5-5"],
    "Sub-model": [""],
    "Anthropic API key": ["sk-ant"],
    "Send a short test request": [False],
    "Enable web research": [False],
}


def test_first_run_saves_each_step_and_checks_its_services(
    workdir: Path, services: list[str]
) -> None:
    tk = ScriptedToolkit({k: list(v) for k, v in FIRST_RUN.items()})
    actions: list[str] = []

    onboarding.run(tk, "0.16.0", {"migrate": lambda: actions.append("migrate")})  # type: ignore[arg-type]

    values = dotenv_values(workdir / ".env")
    assert stat.S_IMODE((workdir / ".env").stat().st_mode) == 0o600
    assert values["FLEET_S3_BUCKET"] == "fleet-workspaces"
    assert values["FLEET_LLM_MODEL"] == "anthropic/claude-sonnet-5-5"
    assert values["FLEET_SUB_LLM_MODEL"] == "anthropic/claude-sonnet-5-5"
    assert values["FLEET_LLM_BASE_URL"] == ""
    assert values["TAVILY_API_KEY"] == ""
    assert services == ["postgres", "storage", "daytona"]
    assert actions == []
    assert any("fleet-rlm migrate" in line for line in tk.shown)


def test_failed_check_can_edit_the_step(
    workdir: Path, services: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    attempts: list[str] = []

    def postgres(settings: Any) -> None:
        attempts.append(settings.database_direct_url)
        if len(attempts) == 1:
            raise ConnectionError("refused")

    monkeypatch.setattr(onboarding, "_check_postgres", postgres)
    answers = {k: list(v) for k, v in FIRST_RUN.items()}
    answers["Postgres direct URL"] = ["postgresql://u:p@db/wrong", "postgresql://u:p@db/right"]
    answers["How do you want to continue?"] = ["edit"]
    tk = ScriptedToolkit(answers)

    onboarding.run(tk, "0.16.0", {})

    assert attempts == ["postgresql://u:p@db/wrong", "postgresql://u:p@db/right"]
    assert any("Postgres failed · ConnectionError: refused" in line for line in tk.shown)
    assert (
        dotenv_values(workdir / ".env")["FLEET_DATABASE_DIRECT_URL"] == "postgresql://u:p@db/right"
    )


def test_rerun_summarizes_then_runs_the_chosen_finish_actions(
    workdir: Path, services: list[str]
) -> None:
    onboarding.write_env(
        {"KEEP_ME": "yes", "FLEET_LLM_MODEL": "openai/m", "FLEET_SUB_LLM_MODEL": "openai/m"}
    )
    tk = ScriptedToolkit(
        {"What would you like to do?": ["finish"], "Your configuration is saved": [["migrate"]]}
    )
    actions: list[str] = []

    onboarding.run(
        tk,
        "0.16.0",
        {
            name: (lambda name=name: actions.append(name))
            for name in ("sandbox", "migrate", "serve")
        },
    )

    assert actions == ["migrate"]
    assert any("Database and storage" in line and "incomplete" in line for line in tk.shown)
    assert any("Models" in line and "saved" in line for line in tk.shown)
    assert dotenv_values(workdir / ".env")["KEEP_ME"] == "yes"


def test_changing_provider_does_not_reuse_the_old_key(workdir: Path) -> None:
    values = {
        "FLEET_LLM_MODEL": "openai/gpt-4.1",
        "FLEET_LLM_API_KEY": "sk-openai",
        "TYPESAFE_API_KEY": "ts",
    }
    tk = ScriptedToolkit({"Which provider": ["ollama"], "Model": ["llama3"]})

    answers = onboarding._ask_model(tk, values)  # type: ignore[arg-type]

    assert answers["FLEET_LLM_MODEL"] == "ollama/llama3"
    assert answers["FLEET_LLM_API_KEY"] == ""
    assert answers["FLEET_LLM_BASE_URL"] == "http://localhost:11434/v1"
    assert answers["TYPESAFE_API_KEY"] == "ts"
    assert "Ollama API key" in tk.asked


def test_draft_types_secrets_like_settings() -> None:
    settings = onboarding.draft(
        {
            "FLEET_DATABASE_URL": "postgresql://u:p@db/a",
            "FLEET_LLM_API_KEY": "k",
            "TAVILY_API_KEY": "t",
        }
    )
    assert settings.database_url == "postgresql://u:p@db/a"
    assert isinstance(settings.llm_api_key, SecretStr)
    assert isinstance(settings.tavily_api_key, SecretStr)


async def test_check_daytona_validates_sandbox_write_permission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import asynccontextmanager

    from fleet_rlm import interpreter

    permissions: tuple[str, ...] = ("read:sandboxes", "write:sandboxes")

    @asynccontextmanager
    async def client(_settings: object):
        async def current_api_key():
            return SimpleNamespace(project_permissions=permissions)

        yield SimpleNamespace(v2=SimpleNamespace(current_api_key=current_api_key))

    monkeypatch.setattr(interpreter, "make_daytona_client", client)
    settings = onboarding.draft({"FLEET_DAYTONA_API_KEY": "dtn_test"})
    await onboarding._check_daytona(settings)

    permissions = ()
    await onboarding._check_daytona(settings)

    permissions = ("read:sandboxes",)
    with pytest.raises(PermissionError, match="write:sandboxes"):
        await onboarding._check_daytona(settings)


def test_check_typesafe_uses_llm_list_models(monkeypatch: pytest.MonkeyPatch) -> None:
    from fleet_rlm import llm

    seen: list[tuple[str, str | None, str | None]] = []

    async def fake_list_models(dialect: str, base_url: str | None, api_key: str | None):
        seen.append((dialect, base_url, api_key))
        return []

    monkeypatch.setattr(llm, "list_models", fake_list_models)
    onboarding._check_typesafe("ts-key")
    assert seen == [("typesafe", None, "ts-key")]


def test_onboarding_neon_ai_gateway_prompts_and_preserves_untruncated_recovery_url(
    workdir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fleet_rlm import llm

    host = "https://br-branch-123-api.ai.us-east-2.aws.neon.tech"
    token = "nt_live_onboardingtesttoken12345"
    tk = ScriptedToolkit(
        {
            "Which provider": ["neon_ai_gateway"],
            "Neon AI Gateway base URL": [f"{host}/v1"],
            "Neon AI Gateway token": [token],
            "Model": ["claude-sonnet-4-6"],
            "Sub-model": [""],
            "Send a short test request": [False],
        }
    )

    answers = onboarding._ask_model(tk, {"TYPESAFE_API_KEY": "stale-ts-key"})  # type: ignore[arg-type]

    assert tk.validators["Neon AI Gateway base URL"] is onboarding.NEON_GATEWAY_URL
    assert onboarding.NEON_GATEWAY_URL.validate_python(f"{host}/v1") == host
    with pytest.raises(ValidationError):
        onboarding.NEON_GATEWAY_URL.validate_python("not-a-gateway-url")

    assert answers["NEON_AI_GATEWAY_BASE_URL"] == host
    assert answers["NEON_AI_GATEWAY_TOKEN"] == token
    assert answers["FLEET_LLM_MODEL"] == "claude-sonnet-4-6"
    assert answers["FLEET_SUB_LLM_MODEL"] == "claude-sonnet-4-6"
    assert answers["FLEET_LLM_API_KEY"] == ""
    assert answers["FLEET_LLM_BASE_URL"] == ""
    assert answers["TYPESAFE_API_KEY"] == ""

    # Switching away from Neon AI Gateway clears stale gateway credentials.
    switched = onboarding._ask_model(
        ScriptedToolkit({"Which provider": ["ollama"], "Model": ["llama3"]}),  # type: ignore[arg-type]
        {
            "NEON_AI_GATEWAY_BASE_URL": host,
            "NEON_AI_GATEWAY_TOKEN": token,
            "FLEET_LLM_MODEL": "claude-sonnet-4-6",
        },
    )
    assert switched["NEON_AI_GATEWAY_BASE_URL"] == ""
    assert switched["NEON_AI_GATEWAY_TOKEN"] == ""
    assert switched["FLEET_LLM_MODEL"] == "ollama/llama3"

    long_url = "https://console.neon.tech/app/projects/org-very-long-id/billing?next=" + ("x" * 160)
    err = llm.GatewayBillingError("paid_plan_required", long_url)
    formatted = onboarding.reason(err)
    assert long_url in formatted
    assert "prepaid AI Gateway credits" in formatted

    import httpx

    async def denied(*args, **kwargs):
        return httpx.Response(
            403,
            json={
                "unavailable_reason": "paid_plan_required",
                "recovery_url": "https://console.neon.tech/billing?next=opaque%2Dcredential",
            },
        )

    monkeypatch.setattr(httpx.AsyncClient, "get", denied)
    with pytest.raises(llm.GatewayBillingError) as caught:
        onboarding._check_neon_gateway(host, "opaque-credential")
    assert caught.value.recovery_url is None
    assert "opaque" not in onboarding.reason(caught.value)


def test_onboarding_neon_gateway_preserves_ids_normalizes_aliases_and_resets_decision_model(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fleet_rlm.config import Settings

    old_host = "https://br-old-111-api.ai.us-east-2.aws.neon.tech"
    new_host = "https://br-new-222-api.ai.us-east-2.aws.neon.tech"
    old_token = "nt_live_oldtoken123456"
    new_token = "nt_live_newtoken654321"

    # Reopening Neon gateway preserves slash-namespaced IDs when accepting prompt defaults.
    reopen_values = {
        "NEON_AI_GATEWAY_BASE_URL": old_host,
        "NEON_AI_GATEWAY_TOKEN": old_token,
        "FLEET_LLM_MODEL": "openai/gpt-oss-120b",
        "FLEET_SUB_LLM_MODEL": "vendor/sub-model",
    }
    reopened = onboarding._ask_model(ScriptedToolkit({}), reopen_values)  # type: ignore[arg-type]
    assert reopened["FLEET_LLM_MODEL"] == "openai/gpt-oss-120b"
    assert reopened["FLEET_SUB_LLM_MODEL"] == "vendor/sub-model"

    # Migrating from a direct provider strips only recognized provider prefixes.
    migrated = onboarding._ask_model(
        ScriptedToolkit(
            {
                "Which provider": ["neon_ai_gateway"],
                "Neon AI Gateway base URL": [new_host],
                "Neon AI Gateway token": [new_token],
            }
        ),  # type: ignore[arg-type]
        {
            "FLEET_LLM_MODEL": "anthropic/claude-sonnet-4-6",
            "FLEET_SUB_LLM_MODEL": "anthropic/claude-haiku-4-5",
            "FLEET_LLM_API_KEY": "sk-ant-old",
        },
    )
    assert migrated["FLEET_LLM_MODEL"] == "claude-sonnet-4-6"
    assert migrated["FLEET_SUB_LLM_MODEL"] == "claude-haiku-4-5"

    # Existing FLEET_NEON_AI_GATEWAY_* aliases seed defaults and are unset when saving a branch.
    monkeypatch.setattr(onboarding, "_check_neon_gateway", lambda _u, _t: None)
    onboarding.write_env(
        {
            "FLEET_DATABASE_URL": "postgresql://u:p@db/pooled",
            "FLEET_DATABASE_DIRECT_URL": "postgresql://u:p@db/direct",
            "FLEET_DAYTONA_API_KEY": "dtn",
            "FLEET_NEON_AI_GATEWAY_BASE_URL": old_host,
            "FLEET_NEON_AI_GATEWAY_TOKEN": old_token,
            "FLEET_LLM_MODEL": "openai/gpt-oss-120b",
            "FLEET_SUB_LLM_MODEL": "vendor/sub-model",
            "FLEET_DECISION_MODEL": "typesafeai-jev-1-16-0",
        }
    )
    env_values = onboarding.read_env()
    assert onboarding.draft(env_values).neon_ai_gateway_base_url == old_host

    # Saving a new branch unsets FLEET_ aliases so Settings loads the new branch credentials.
    step_tk = ScriptedToolkit(
        {
            "Neon AI Gateway base URL": [new_host],
            "Neon AI Gateway token": [new_token],
            "Send a short test request": [False],
        }
    )
    onboarding.run_step(step_tk, 2, env_values)  # type: ignore[arg-type]
    saved = dotenv_values(workdir / ".env")
    assert "FLEET_NEON_AI_GATEWAY_BASE_URL" not in saved
    assert "FLEET_NEON_AI_GATEWAY_TOKEN" not in saved
    assert saved["NEON_AI_GATEWAY_BASE_URL"] == new_host
    assert saved["NEON_AI_GATEWAY_TOKEN"] == new_token
    loaded = Settings(_env_file=workdir / ".env")
    assert loaded.neon_ai_gateway_base_url == new_host
    assert loaded.neon_ai_gateway_token is not None
    assert loaded.neon_ai_gateway_token.get_secret_value() == new_token

    # Switching to a direct provider clears both gateway forms and resets bare gateway Jev ID.
    onboarding.write_env(
        {
            "FLEET_NEON_AI_GATEWAY_BASE_URL": old_host,
            "FLEET_NEON_AI_GATEWAY_TOKEN": old_token,
        }
    )
    env_values = onboarding.read_env()
    switch_tk = ScriptedToolkit(
        {
            "Which provider": ["ollama"],
            "Model": ["llama3"],
            "Send a short test request": [False],
        }
    )
    onboarding.run_step(switch_tk, 2, env_values)  # type: ignore[arg-type]
    switched_env = dotenv_values(workdir / ".env")
    assert "FLEET_NEON_AI_GATEWAY_BASE_URL" not in switched_env
    assert "FLEET_NEON_AI_GATEWAY_TOKEN" not in switched_env
    assert switched_env["NEON_AI_GATEWAY_BASE_URL"] == ""
    assert switched_env["NEON_AI_GATEWAY_TOKEN"] == ""
    assert switched_env["FLEET_DECISION_MODEL"] == "typesafe:jev-latest"
