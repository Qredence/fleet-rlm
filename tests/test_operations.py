"""Operator flows for setup, serving, upgrades and maintenance."""

from __future__ import annotations

import os
import stat
from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager
from importlib.metadata import version as installed_version
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from daytona.v2.errors import ImageNameTakenError
from dotenv import dotenv_values
from packaging.requirements import Requirement
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from support.workspace import OfflineStore
from typer.testing import CliRunner

from fleet_rlm.cli import main as cli
from fleet_rlm.cli import maintenance, onboarding
from fleet_rlm.cli.maintenance import resume_session_deletes
from fleet_rlm.config import Settings, image_name
from fleet_rlm.db import models, sessions
from fleet_rlm.llm import gateway
from fleet_rlm.runtime import Services
from fleet_rlm.sandbox import daytona as daytona_host
from fleet_rlm.storage import StorageError


@pytest.fixture
def workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.chdir(tmp_path)
    for key in list(os.environ):
        if key.startswith(("FLEET_", "DAYTONA_", "TAVILY_", "TYPESAFE_", "NEON_AI_GATEWAY_")):
            monkeypatch.delenv(key)
    # `serve` loads ./.env into os.environ, which monkeypatch does not track.
    saved = dict(os.environ)
    yield tmp_path
    os.environ.clear()
    os.environ.update(saved)


runner = CliRunner()


def _configure(**extra: str) -> None:
    onboarding.write_env(
        {
            "FLEET_DATABASE_URL": "postgresql://u:p@db/a",
            "FLEET_DATABASE_DIRECT_URL": "postgresql://u:p@db/b",
            "FLEET_DAYTONA_API_KEY": "key",
            "FLEET_LLM_MODEL": "openai/m",
            "FLEET_SUB_LLM_MODEL": "openai/m",
            "FLEET_LLM_API_KEY": "key",
            **extra,
        }
    )


def test_init_needs_a_terminal(workdir: Path) -> None:
    result = runner.invoke(cli.app, ["init"])
    assert result.exit_code == 1
    assert "interactive terminal" in result.output
    assert not (workdir / ".env").exists()


def _newer_release(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(cli.sys.stdout, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(cli, "_version", lambda: "0.16.0")
    response = httpx.Response(
        200, json={"info": {"version": "0.17.0"}}, request=httpx.Request("GET", cli.PYPI_URL)
    )
    monkeypatch.setattr(httpx, "get", lambda *args, **kwargs: response)


def test_accepted_update_runs_uv_and_asks_for_a_rerun(monkeypatch: pytest.MonkeyPatch) -> None:
    _newer_release(monkeypatch)
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/bin/uv")
    monkeypatch.setattr(cli, "update_command", lambda uv: [uv, "tool", "upgrade", "fleet-rlm"])
    ran: list[list[str]] = []

    def run(command: list[str], **kwargs: object) -> SimpleNamespace:
        ran.append(command)
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(cli.subprocess, "run", run)
    tk = onboarding.toolkit()
    monkeypatch.setattr(tk, "confirm", lambda *args, **kwargs: True)

    assert cli.offer_update(tk) is True
    assert ran == [["/bin/uv", "tool", "upgrade", "fleet-rlm"]]


def test_serve_exports_provider_keys_from_the_env_file(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import uvicorn

    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.setenv("TAVILY_API_KEY", "from-shell")
    _configure(TYPESAFE_API_KEY="from-env-file", TAVILY_API_KEY="from-env-file")
    monkeypatch.setattr(cli, "offer_update", lambda tk: False)
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: None)

    result = runner.invoke(cli.app, ["serve"])

    assert result.exit_code == 0, result.output
    assert os.environ["TYPESAFE_API_KEY"] == "from-env-file"
    assert os.environ["TAVILY_API_KEY"] == "from-shell"


def test_image_name_includes_python_314_suffix() -> None:
    expected = f"fleet-rlm-{installed_version('fleet-rlm')}-dspy-{installed_version('dspy')}-py314"
    assert image_name() == expected


@pytest.mark.parametrize(
    ("configured", "expects_warning"),
    [
        ("fleet-rlm-0.15.0", True),
        ("fleet-rlm-0.16.0rc1-dspy-3.5.0", True),
        (
            f"fleet-rlm-{installed_version('fleet-rlm')}-dspy-{installed_version('dspy')}",
            True,
        ),
        (
            f"fleet-rlm-{installed_version('fleet-rlm')}-dspy-{installed_version('dspy')}-py313",
            True,
        ),
        (image_name(), False),
        ("img_operator_123", False),
    ],
)
def test_serve_starts_uvicorn_when_no_update_is_taken(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, configured: str, expects_warning: bool
) -> None:
    import uvicorn

    served: list[dict] = []
    _configure(FLEET_DAYTONA_IMAGE=configured)
    monkeypatch.setattr(cli, "_version", lambda: "0.16.0")
    monkeypatch.setattr(cli, "offer_update", lambda tk: False)
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: served.append(kwargs))

    result = runner.invoke(cli.app, ["serve", "--port", "9000"])

    assert result.exit_code == 0, result.output
    assert served[0]["port"] == 9000
    output = " ".join(result.output.split())
    if expects_warning:
        assert f"Sandboxes use {configured}" in output
        assert image_name() in output
    else:
        assert "Sandboxes use" not in output
        assert Settings().daytona_image == configured
        assert dotenv_values(workdir / ".env")["FLEET_DAYTONA_IMAGE"] == configured
    assert "http://127.0.0.1:9000" in output


def test_image_context_matches_the_dockerfile_paths(tmp_path: Path) -> None:
    root = cli.image_context(tmp_path / "context")
    dockerfile = (root / cli.IMAGE_DOCKERFILE).read_text()
    assert "COPY backend/snapshot/requirements.lock" in dockerfile
    assert "COPY backend/skills/" in dockerfile
    assert (root / "backend/snapshot/requirements.lock").is_file()
    assert (root / "backend/skills/xlsx/SKILL.md").is_file()
    assert not list((root / "backend/skills").glob(".*"))


def test_sandbox_lock_satisfies_its_requirements() -> None:
    snapshot = Path(__file__).resolve().parents[1] / "snapshot"
    lock_lines = (snapshot / "requirements.lock").read_text().splitlines()
    assert any(line.startswith("#") and "--python-version 3.14" in line for line in lock_lines)
    pins = dict(
        line.split(" ")[0].split("==")
        for line in lock_lines
        if "==" in line and not line.startswith((" ", "#"))
    )
    stale = [
        line
        for line in (snapshot / "requirements.in").read_text().splitlines()
        if line and not line.startswith("#")
        for requirement in [Requirement(line)]
        if not requirement.specifier.contains(pins[requirement.name])
    ]
    assert not stale, "Refresh requirements.lock as described in the operating runbook"
    for package in ("dspy", "pydantic"):
        assert pins[package] == installed_version(package)

    dockerfile = (snapshot / "Dockerfile").read_text()
    assert "python:3.14-slim@sha256:" in dockerfile
    assert "/usr/local/bin/pip3.14" in dockerfile
    assert "ln -s pip /usr/local/bin/pip3.14" in dockerfile
    assert "pip3.13" not in dockerfile


@pytest.mark.parametrize(
    ("status", "built"),
    [("ready", False), ("failed", True), ("error", True)],
)
def test_sandbox_reuses_a_ready_image_rebuilds_a_broken_one_and_records_it(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, status: str, built: bool
) -> None:
    calls: list[str] = []
    deleted: set[str] = set()

    class Images:
        async def get(self, name: str, **kwargs: object) -> SimpleNamespace:
            calls.append(f"get {name}")
            first = len(calls) == 1
            return SimpleNamespace(id="img_1", status=status if first else "ready", error=None)

        async def delete(self, image_id: str) -> None:
            calls.append(f"delete {image_id}")
            deleted.add(image_id)

        async def build_from_context(self, *args: object, **kwargs: object) -> SimpleNamespace:
            if status in {"failed", "error"} and "img_1" not in deleted:
                raise ImageNameTakenError(
                    "Image name already exists", status_code=409, code="IMAGE_NAME_TAKEN"
                )
            calls.append(f"build {kwargs['name']}")
            return SimpleNamespace(id="img_1")

    @asynccontextmanager
    async def client(settings: Settings):
        yield SimpleNamespace(v2=SimpleNamespace(images=Images()))

    async def run(**kwargs: object) -> SimpleNamespace:
        calls.append(" ".join(kwargs["argv"]))  # type: ignore[arg-type]
        return SimpleNamespace(exit_code=0)

    @asynccontextmanager
    async def box(daytona: object, settings: Settings):
        calls.append(f"sandbox from {settings.daytona_image}")
        yield SimpleNamespace(process=SimpleNamespace(run=run))

    monkeypatch.setattr(daytona_host, "make_daytona_client", client)
    monkeypatch.setattr(daytona_host, "ephemeral_sandbox", box)
    name = image_name()
    assert name.endswith("-py314")
    _configure()

    result = runner.invoke(cli.app, ["sandbox"])
    assert result.exit_code == 0, result.output
    assert calls == [
        f"get {name}",
        *(["delete img_1", f"build {name}"] if built else []),
        "get img_1",
        f"sandbox from {name}",
    ]
    assert dotenv_values(workdir / ".env")["FLEET_DAYTONA_IMAGE"] == name


def test_commands_without_configuration_point_to_init(workdir: Path) -> None:
    result = runner.invoke(cli.app, ["sandbox"])
    assert result.exit_code == 1
    assert "FLEET_DATABASE_URL" in result.output
    assert "fleet-rlm init" in result.output


@pytest.mark.parametrize(
    ("kind", "scores", "headline"),
    [
        ("optimize", {"before": 50.0, "after": 100.0}, "Held-out score: 50.0 -> 100.0 (2 cases)"),
        ("optimize", {"before": 50.0}, "Held-out score: 50.0. DSPy found no better version."),
        ("evaluate", {"before": 50.0}, "Held-out score: 50.0 (2 cases)"),
    ],
)
def test_optimize_shows_the_score_and_the_cases_that_matter(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, kind, scores, headline
) -> None:
    _configure()
    after = {"after": 100.0} if "after" in scores else {}
    cases = [
        {"task": "wrong", "before": 0.0, "feedback": "Expected insert. Chose skip."} | after,
        {"task": "right", "before": 100.0, "feedback": "Fine"} | after,
    ]

    async def run(settings, request, log):
        assert (request.program, request.kind, request.dataset) == (
            "memory",
            kind,
            "Built-in cases",
        )
        assert len(request.rows) == 100 and request.model == "typesafe:jev-1.14.0"
        log("Improving: 3 cases")
        return SimpleNamespace(status="completed", kind=kind, scores=scores, cases=cases)

    monkeypatch.setattr(cli, "_optimize", run)
    flags = ["--evaluate"] if kind == "evaluate" else []
    result = runner.invoke(
        cli.app, ["optimize", "memory", "--model", "typesafe:jev-1.14.0", *flags]
    )
    assert result.exit_code == 0, result.output
    assert headline in result.output and "Improving: 3 cases" in result.output
    assert "'wrong': Expected insert" in result.output and "right" not in result.output


async def test_resuming_session_deletes_sweeps_once_after_the_pass(settings, monkeypatch):
    db = OfflineStore()
    marked = [models.Session(id=uuid4(), deleting=True) for _ in range(2)]
    db.sessions.update((session.id, session) for session in marked)
    monkeypatch.setattr(sessions, "list_deleting_sessions", AsyncMock(return_value=(marked, 2)))

    async def unused_objects(*_args):
        assert all(session.id not in db.sessions for session in marked)
        return []

    scan = AsyncMock(side_effect=unused_objects)
    monkeypatch.setattr(sessions, "delete_unused_objects", scan)
    runtime = Services(settings, db, SimpleNamespace(), SimpleNamespace())  # type: ignore[arg-type]

    report = await resume_session_deletes(runtime, limit=2)

    assert report.completed == [str(session.id) for session in marked]
    scan.assert_awaited_once()


async def test_resuming_session_deletes_sweeps_incomplete_cleanup_with_no_marked_rows(
    settings, monkeypatch
):
    monkeypatch.setattr(sessions, "list_deleting_sessions", AsyncMock(return_value=([], 0)))
    scan = AsyncMock(return_value=["objects/left-by-interrupted-delete"])
    monkeypatch.setattr(sessions, "delete_unused_objects", scan)
    storage = AsyncMock()
    runtime = Services(settings, OfflineStore(), SimpleNamespace(), storage)  # type: ignore[arg-type]

    report = await resume_session_deletes(runtime, limit=2)

    assert report.ok and report.completed == []
    scan.assert_awaited_once()
    storage.delete.assert_awaited_once_with(["objects/left-by-interrupted-delete"])


async def test_resuming_session_deletes_sweeps_when_an_unexpected_error_stops_it(
    settings, monkeypatch
):
    marked = [models.Session(id=uuid4(), deleting=True) for _ in range(2)]
    monkeypatch.setattr(sessions, "list_deleting_sessions", AsyncMock(return_value=(marked, 2)))
    release = AsyncMock(side_effect=[True, SQLAlchemyError("connection lost")])
    monkeypatch.setattr(maintenance, "release_deleting_session", release)
    sweep = AsyncMock(return_value=True)
    monkeypatch.setattr(maintenance, "sweep_objects", sweep)
    runtime = Services(settings, OfflineStore(), SimpleNamespace(), SimpleNamespace())  # type: ignore[arg-type]

    with pytest.raises(SQLAlchemyError):
        await resume_session_deletes(runtime, limit=2)

    sweep.assert_awaited_once_with(runtime)


async def test_resuming_session_deletes_reports_a_sweep_that_did_not_finish(settings, monkeypatch):
    monkeypatch.setattr(sessions, "list_deleting_sessions", AsyncMock(return_value=([], 0)))
    monkeypatch.setattr(
        sessions, "delete_unused_objects", AsyncMock(return_value=["objects/unused"])
    )
    storage = AsyncMock()
    storage.delete.side_effect = StorageError("storage down")
    runtime = Services(settings, OfflineStore(), SimpleNamespace(), storage)  # type: ignore[arg-type]

    report = await resume_session_deletes(runtime, limit=2)

    assert not report.swept and not report.ok and report.failed == []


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


def test_onboarding_neon_ai_gateway_prompts_and_preserves_untruncated_recovery_url(
    workdir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:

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
    err = gateway.GatewayBillingError("paid_plan_required", long_url)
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
    with pytest.raises(gateway.GatewayBillingError) as caught:
        onboarding._check_neon_gateway(host, "opaque-credential")
    assert caught.value.recovery_url is None
    assert "opaque" not in onboarding.reason(caught.value)
