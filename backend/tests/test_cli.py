"""The fleet-rlm command without network, database, or Daytona access."""

import os
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from dotenv import dotenv_values
from typer.testing import CliRunner

from fleet_rlm import cli, interpreter, onboarding
from fleet_rlm.config import Settings


@pytest.fixture
def workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    for key in list(os.environ):
        if key.startswith(("FLEET_", "DAYTONA_", "TAVILY_")):
            monkeypatch.delenv(key)
    return tmp_path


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


def test_update_check_is_skipped_without_a_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(httpx, "get", _unexpected)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False, raising=False)
    assert cli.offer_update(onboarding.toolkit()) is False
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(cli.sys.stdout, "isatty", lambda: True, raising=False)
    monkeypatch.setenv("FLEET_NO_UPDATE_CHECK", "1")
    assert cli.offer_update(onboarding.toolkit()) is False


def _unexpected(*args: object, **kwargs: object) -> None:
    raise AssertionError("The update check must not reach PyPI")


def test_declined_update_installs_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(cli.sys.stdout, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(cli, "_version", lambda: "0.16.0")
    response = httpx.Response(
        200, json={"info": {"version": "0.17.0"}}, request=httpx.Request("GET", cli.PYPI_URL)
    )
    monkeypatch.setattr(httpx, "get", lambda *args, **kwargs: response)
    monkeypatch.setattr(cli.subprocess, "run", _unexpected)
    asked: list[str] = []
    tk = SimpleNamespace(confirm=lambda text, **kwargs: asked.append(text) or False)

    assert cli.offer_update(tk) is False  # type: ignore[arg-type]
    assert asked == ["fleet-rlm [bold]0.17.0[/] is available (installed 0.16.0). Update now?"]


def test_serve_starts_uvicorn_when_no_update_is_taken(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import uvicorn

    served: list[dict] = []
    _configure(FLEET_DAYTONA_IMAGE="fleet-rlm-0.15.0")
    monkeypatch.setattr(cli, "_version", lambda: "0.16.0")
    monkeypatch.setattr(cli, "offer_update", lambda tk: False)
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: served.append(kwargs))

    result = runner.invoke(cli.app, ["serve", "--port", "9000"])

    assert result.exit_code == 0, result.output
    assert served[0]["port"] == 9000
    assert "Sandboxes use fleet-rlm-0.15.0" in result.output
    assert "http://127.0.0.1:9000" in result.output


def test_unreachable_pypi_never_blocks_serving(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(cli.sys.stdout, "isatty", lambda: True, raising=False)

    def offline(*args: object, **kwargs: object) -> None:
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(httpx, "get", offline)
    assert cli.offer_update(onboarding.toolkit()) is False


def test_image_context_matches_the_dockerfile_paths(tmp_path: Path) -> None:
    root = cli.image_context(tmp_path / "context")
    dockerfile = (root / cli.IMAGE_DOCKERFILE).read_text()
    assert "COPY backend/snapshot/requirements.lock" in dockerfile
    assert "COPY backend/skills/" in dockerfile
    assert (root / "backend/snapshot/requirements.lock").is_file()
    assert (root / "backend/skills/xlsx/SKILL.md").is_file()
    assert not list((root / "backend/skills").glob(".*"))


def test_sandbox_reuses_a_ready_image_and_records_it(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    class Images:
        async def get(self, name: str, **kwargs: object) -> SimpleNamespace:
            calls.append(f"get {name}")
            return SimpleNamespace(id="img_1", status="ready", error=None)

        async def build_from_context(self, *args: object, **kwargs: object) -> None:
            raise AssertionError("A ready image must be reused")

    @asynccontextmanager
    async def client(settings: Settings):
        yield SimpleNamespace(v2=SimpleNamespace(images=Images()))

    async def volume(settings: Settings, *, daytona: object) -> tuple[str, str]:
        calls.append(f"volume with {settings.daytona_image}")
        return "vol_1", "bucket"

    async def run(**kwargs: object) -> SimpleNamespace:
        calls.append(" ".join(kwargs["argv"]))  # type: ignore[arg-type]
        return SimpleNamespace(exit_code=0)

    @asynccontextmanager
    async def box(daytona: object, settings: Settings):
        yield SimpleNamespace(process=SimpleNamespace(run=run))

    monkeypatch.setattr(interpreter, "make_daytona_client", client)
    monkeypatch.setattr(interpreter, "ensure_dataset_volume", volume)
    monkeypatch.setattr(interpreter, "ephemeral_sandbox", box)
    monkeypatch.setattr(cli, "_version", lambda: "0.16.0")
    _configure()

    result = runner.invoke(cli.app, ["sandbox"])
    assert result.exit_code == 0, result.output
    assert calls == [
        "get fleet-rlm-0.16.0",
        "get img_1",
        "volume with fleet-rlm-0.16.0",
        "python -c import dspy",
    ]
    assert dotenv_values(workdir / ".env")["FLEET_DAYTONA_IMAGE"] == "fleet-rlm-0.16.0"


def test_commands_without_configuration_point_to_init(workdir: Path) -> None:
    result = runner.invoke(cli.app, ["sandbox"])
    assert result.exit_code == 1
    assert "FLEET_DATABASE_URL" in result.output
    assert "fleet-rlm init" in result.output
