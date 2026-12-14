"""The fleet-rlm command: onboarding, sandbox image, migrations, serving, and operator tasks.

Heavy modules are imported inside commands so that `fleet-rlm --help` stays fast.
"""

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from importlib.metadata import version as installed_version
from pathlib import Path
from typing import Annotated

import typer
from dotenv import dotenv_values, set_key
from pydantic import ValidationError

from .config import Settings

ENV_FILE = Path(".env")
PYPI_URL = "https://pypi.org/pypi/fleet-rlm/json"
IMAGE_DOCKERFILE = "backend/snapshot/Dockerfile"

# Variable, prompt, secret, required.
PROMPTS = (
    ("FLEET_DATABASE_URL", "Postgres pooled URL", True, True),
    ("FLEET_DATABASE_DIRECT_URL", "Postgres direct URL (migrations)", True, True),
    ("FLEET_DAYTONA_API_KEY", "Daytona API key", True, True),
    ("FLEET_LLM_MODEL", "LLM model, e.g. openai/gpt-4.1", False, True),
    ("FLEET_SUB_LLM_MODEL", "Sub-LLM model", False, True),
    ("FLEET_LLM_API_KEY", "LLM API key", True, True),
    ("FLEET_LLM_BASE_URL", "LLM base URL", False, False),
    ("FLEET_S3_ENDPOINT_URL", "S3 endpoint URL", False, False),
    ("FLEET_S3_BUCKET", "S3 bucket", False, False),
    ("FLEET_S3_REGION", "S3 region", False, False),
    ("FLEET_S3_ACCESS_KEY_ID", "S3 access key ID", True, False),
    ("FLEET_S3_SECRET_ACCESS_KEY", "S3 secret access key", True, False),
    ("TAVILY_API_KEY", "Tavily API key for web research", True, False),
)

# MLflow logs a coding-agent hint on import, which interrupts interactive onboarding.
os.environ.setdefault("MLFLOW_DISABLE_AGENT_HINT", "1")

app = typer.Typer(help="Fleet RLM backend", no_args_is_help=True, add_completion=False)


def _version() -> str:
    return installed_version("fleet-rlm")


def image_name() -> str:
    return f"fleet-rlm-{_version()}"


def _show_version(value: bool) -> None:
    if value:
        typer.echo(f"fleet-rlm {_version()}")
        raise typer.Exit


@app.callback()
def _root(
    version: Annotated[
        bool, typer.Option("--version", callback=_show_version, is_eager=True)
    ] = False,
) -> None:
    """Fleet RLM backend."""


def _settings() -> Settings:
    try:
        return Settings()  # type: ignore[call-arg]
    except ValidationError as error:
        typer.echo(f"{error}\nRun `fleet-rlm init` to complete the configuration.", err=True)
        raise typer.Exit(1) from error


def _ask(label: str, secret: bool, required: bool, current: str | None) -> str:
    if current:
        label += " [saved]" if secret else f" [{current}]"
    elif not required:
        label += " (optional)"
    # A default lets Enter keep a saved value or skip an optional one; required prompts repeat.
    default = current or (None if required else "")
    value = typer.prompt(label, default=default, hide_input=secret, show_default=False)
    return value.strip()


def write_env(values: dict[str, str]) -> None:
    """Set values in ./.env, keeping other lines, with owner-only permissions."""
    ENV_FILE.touch(mode=0o600)
    ENV_FILE.chmod(0o600)
    for key, value in values.items():
        set_key(ENV_FILE, key, value, quote_mode="always")


def _check(name: str, check: Callable[[], object]) -> bool:
    try:
        check()
    except Exception as error:  # Each check reports its own failure and init continues.
        typer.echo(f"  {name}: failed ({type(error).__name__}: {error})")
        return False
    typer.echo(f"  {name}: ok")
    return True


def _check_postgres(settings: Settings) -> None:
    from sqlalchemy import create_engine, text
    from sqlalchemy.pool import NullPool

    engine = create_engine(settings.database_direct_url, poolclass=NullPool)
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    finally:
        engine.dispose()


async def _check_daytona(settings: Settings) -> None:
    from .interpreter import make_daytona_client

    async with make_daytona_client(settings) as daytona:
        await daytona.v2.images.list(limit=1)


def _check_llm(settings: Settings) -> None:
    from .llm_registry import settings_lm

    settings_lm(settings, settings.llm_model)("Reply with OK.")


@app.command()
def init() -> None:
    """Write ./.env interactively and check each service."""
    existing = {k: v for k, v in dotenv_values(ENV_FILE).items() if v} if ENV_FILE.exists() else {}
    if existing:
        typer.confirm(f"Update {ENV_FILE.resolve()}?", default=True, abort=True)
    typer.echo("Press Enter to keep a saved value or skip an optional one.")
    values = {
        key: value
        for key, label, secret, required in PROMPTS
        if (value := _ask(label, secret, required, existing.get(key)))
    }
    write_env(values)
    typer.echo(f"Saved {ENV_FILE.resolve()}\nChecking configuration:")
    settings = _settings()
    checks = [
        ("Postgres", lambda: _check_postgres(settings)),
        ("Daytona", lambda: asyncio.run(_check_daytona(settings))),
    ]
    if typer.confirm(f"Send a short test request to {settings.llm_model}?", default=True):
        checks.append(("LLM", lambda: _check_llm(settings)))
    if not all([_check(name, check) for name, check in checks]):
        typer.echo("Fix the failed checks, then run `fleet-rlm init` again.")
        raise typer.Exit(1)
    if typer.confirm(
        "Build the Daytona sandbox image and dataset volume now (several minutes)?", default=True
    ):
        sandbox()
    if typer.confirm("Apply database migrations now?", default=True):
        migrate()
    typer.echo("Start the API with `fleet-rlm serve`.")


def image_context(root: Path) -> Path:
    """Lay out the build inputs at the repository paths the Dockerfile copies from."""
    from .skills import bundled_skills_dir

    # The wheel packages snapshot/ inside fleet_rlm; a checkout keeps it in backend/.
    source = Path(__file__).with_name("snapshot")
    if not source.is_dir():
        source = Path(__file__).resolve().parents[2] / "snapshot"
    snapshot = root / "backend/snapshot"
    snapshot.mkdir(parents=True)
    for name in ("Dockerfile", "requirements.lock"):
        shutil.copy2(source / name, snapshot / name)
    shutil.copytree(
        bundled_skills_dir(),
        root / "backend/skills",
        ignore=shutil.ignore_patterns(".*", "__pycache__"),
    )
    return root


async def setup_sandbox(settings: Settings, name: str) -> None:
    from .interpreter import (
        NotFoundError,
        ensure_dataset_volume,
        ephemeral_sandbox,
        make_daytona_client,
    )

    async with make_daytona_client(settings) as daytona:
        images = daytona.v2.images
        try:
            image = await images.get(name)
        except NotFoundError:
            image = None
        if image is None or image.status == "failed":
            typer.echo(f"Building Daytona image {name}...")
            with tempfile.TemporaryDirectory() as tmp:
                image = await images.build_from_context(
                    image_context(Path(tmp)),
                    dockerfile=IMAGE_DOCKERFILE,
                    name=name,
                    region=settings.daytona_region,
                    cpu_arch="amd64",
                )
        image = await images.get(image.id, wait="ready", timeout=3600)
        if image.status != "ready":
            raise RuntimeError(
                f"Image {name} is {image.status}: {image.error}. "
                "Read its build logs in the Daytona dashboard."
            )
        typer.echo(f"  Image {name}: ready")
        ready = settings.model_copy(update={"daytona_image": name})
        _, volume_type = await ensure_dataset_volume(ready, daytona=daytona)
        typer.echo(f"  Volume {ready.daytona_dataset_volume}: ready ({volume_type})")
        async with ephemeral_sandbox(daytona, ready) as box:
            result = await box.process.run(
                argv=["python", "-c", "import dspy"], timeout=60, execution_timeout=60
            )
        if result.exit_code != 0:
            raise RuntimeError("A sandbox from the image could not import dspy")
        typer.echo("  Test sandbox: ok")


@app.command()
def sandbox() -> None:
    """Build the Daytona image and dataset volume Fleet uses."""
    settings = _settings()
    name = image_name()
    try:
        asyncio.run(setup_sandbox(settings, name))
    except Exception as error:
        typer.echo(f"Sandbox setup failed: {type(error).__name__}: {error}", err=True)
        raise typer.Exit(1) from error
    write_env({"FLEET_DAYTONA_IMAGE": name})
    typer.echo(f"Set FLEET_DAYTONA_IMAGE={name} in {ENV_FILE.resolve()}")


@app.command()
def migrate() -> None:
    """Apply database migrations through head."""
    from alembic import command
    from alembic.config import Config

    from .db import alembic_config_path

    command.upgrade(Config(str(alembic_config_path())), "head")
    typer.echo("Database migrated to head.")


def _release(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in text.split("."))


def offer_update() -> bool:
    """Ask to install a newer PyPI release. True means the caller should exit and rerun."""
    if os.environ.get("FLEET_NO_UPDATE_CHECK") or not (sys.stdin.isatty() and sys.stdout.isatty()):
        return False
    import httpx

    current = _version()
    try:
        response = httpx.get(PYPI_URL, timeout=2, follow_redirects=True)
        latest = response.raise_for_status().json()["info"]["version"]
        newer = _release(latest) > _release(current)
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return False  # Offline, prerelease, or an unexpected answer never blocks startup.
    if not newer or not typer.confirm(
        f"fleet-rlm {latest} is available (installed {current}). Update?", default=True
    ):
        return False
    uv = shutil.which("uv")
    command = (
        [uv, "pip", "install", "--python", sys.executable, "-U", "fleet-rlm"]
        if uv
        else [sys.executable, "-m", "pip", "install", "-U", "fleet-rlm"]
    )
    if subprocess.run(command, check=False).returncode != 0:
        typer.echo("Update failed; starting the installed version.")
        return False
    typer.echo("Updated. Run `fleet-rlm sandbox` to build the matching image, then serve again.")
    return True


@app.command()
def serve(
    host: str = "127.0.0.1",
    port: int = 8000,
    reload: Annotated[bool, typer.Option(help="Restart on code changes")] = False,
) -> None:
    """Start the API, offering an update when PyPI has a newer release."""
    if offer_update():
        return
    configured, expected = _settings().daytona_image, image_name()
    # `fleet-rlm sandbox` names images by release; other names and img_ IDs are operator-managed.
    if re.fullmatch(r"fleet-rlm-\d+\.\d+\.\d+", configured) and configured != expected:
        typer.echo(f"FLEET_DAYTONA_IMAGE is {configured}. Run `fleet-rlm sandbox` for {expected}.")
    import uvicorn

    uvicorn.run(
        "fleet_rlm.api:app",
        host=host,
        port=port,
        reload=reload,
        timeout_graceful_shutdown=15,
    )


def _report(ok: bool, report: dict) -> None:
    typer.echo(json.dumps(report, indent=2))
    if not ok:
        raise typer.Exit(1)


@app.command()
def import_installed_skills() -> None:
    """Import FLEET_SKILLS_DIR/.installed files into Postgres without changing them."""
    from .maintenance import import_command

    _report(*asyncio.run(import_command(_settings())))


@app.command()
def resume_session_deletes(
    limit: Annotated[int, typer.Option(min=1, max=500, help="Most sessions in this pass")] = 20,
) -> None:
    """Finish sessions whose deletion was interrupted."""
    from .maintenance import delete_command

    _report(*asyncio.run(delete_command(_settings(), limit)))
