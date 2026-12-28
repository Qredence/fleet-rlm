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
from contextlib import suppress
from importlib.metadata import version as installed_version
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal
from uuid import UUID

import typer
from dotenv import load_dotenv
from pydantic import ValidationError
from rich_toolkit import RichToolkit

from . import onboarding
from .config import Settings, image_name, normalize_member_user_id
from .onboarding import ENV_FILE, toolkit, write_env
from .resources import bundled

if TYPE_CHECKING:
    from .db import OptimizationRun
    from .optimize_runs import Request

PYPI_URL = "https://pypi.org/pypi/fleet-rlm/json"
IMAGE_DOCKERFILE = "backend/snapshot/Dockerfile"

# MLflow logs a coding-agent hint on import, which interrupts interactive onboarding.
os.environ.setdefault("MLFLOW_DISABLE_AGENT_HINT", "1")

app = typer.Typer(help="Fleet RLM backend", no_args_is_help=True, add_completion=False)
auth_app = typer.Typer(
    help="Authentication and project ownership commands",
    no_args_is_help=True,
)
app.add_typer(auth_app, name="auth")


def _version() -> str:
    return installed_version("fleet-rlm")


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


def _fail(tk: RichToolkit, message: str, hint: str = "") -> typer.Exit:
    tk.print(f"[error]✗[/] {message}", tag="error")
    if hint:
        tk.print(f"[dim]{hint}[/]")
    return typer.Exit(1)


_UNPREFIXED_ALIAS_SETTINGS = frozenset({"NEON_AUTH_BASE_URL", "NEON_AUTH_JWKS_URL"})


def _setting_env_label(field_name: str) -> str:
    name = field_name.upper().removeprefix("FLEET_")
    if name.startswith("NEON_AI_GATEWAY_") or name in _UNPREFIXED_ALIAS_SETTINGS:
        # Pydantic reports the first alias even when the other spelling was used.
        return f"{name} or FLEET_{name}"
    return name if name == "TAVILY_API_KEY" else f"FLEET_{name}"


def _settings(tk: RichToolkit) -> Settings:
    try:
        return Settings()  # type: ignore[call-arg]
    except ValidationError as error:
        names = sorted(
            {_setting_env_label(str(item["loc"][0])) for item in error.errors() if item["loc"]}
        )
        messages = [
            item["msg"].removeprefix("Value error, ") for item in error.errors() if not item["loc"]
        ]
        detail = ", ".join(names or messages) or "check your .env configuration"
        raise _fail(tk, f"Missing or invalid settings: {detail}", "Run `fleet-rlm init`.") from None


@app.command()
def init() -> None:
    """Set up ./.env step by step and check each service."""
    tk = toolkit()
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise _fail(tk, "init needs an interactive terminal.", "Write ./.env by hand instead.")
    with tk:
        onboarding.run(
            tk,
            _version(),
            {
                "sandbox": lambda: _sandbox(tk),
                "migrate": lambda: _migrate(tk),
                "serve": lambda: _serve(tk, "127.0.0.1", 8000, reload=False),
            },
        )


_BUILD_FAILURES = {
    "build_command": "a Dockerfile command failed",
    "build_deadline": "the build ran out of time",
    "image_too_large": "the image is too large",
    "platform": "Daytona had a platform failure, so run this command again",
}


def image_context(root: Path) -> Path:
    """Lay out the build inputs at the repository paths the Dockerfile copies from."""
    from .skills import bundled_skills_dir

    source = bundled("snapshot")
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


async def setup_sandbox(settings: Settings, name: str, log: Callable[[str], None]) -> None:
    from .interpreter import (
        NotFoundError,
        ephemeral_sandbox,
        make_daytona_client,
    )

    async with make_daytona_client(settings) as daytona:
        images = daytona.v2.images
        try:
            image = await images.get(name)
        except NotFoundError:
            image = None
        if image is None or image.status in {"failed", "error"}:
            if image is not None:
                with suppress(NotFoundError):
                    await images.delete(image.id)
            log(f"Building image {name}. This takes several minutes the first time…")
            with tempfile.TemporaryDirectory() as tmp:
                image = await images.build_from_context(
                    image_context(Path(tmp)),
                    dockerfile=IMAGE_DOCKERFILE,
                    name=name,
                    region=settings.daytona_region,
                    cpu_arch="amd64",
                )
        else:
            log(f"Reusing image {name}…")
        image = await images.get(image.id, wait="ready", timeout=3600)
        if image.status != "ready":
            cause = _BUILD_FAILURES.get(image.last_build.cause or "") if image.last_build else None
            detail = ": ".join(filter(None, (cause, image.error))) or "no reason given"
            raise RuntimeError(
                f"Image {name} is {image.status}: {detail}. "
                "Read its build logs in the Daytona dashboard."
            )
        log(f"Image {name} ready. Starting a test sandbox…")
        ready = settings.model_copy(update={"daytona_image": name})
        async with ephemeral_sandbox(daytona, ready):
            pass


def _sandbox(tk: RichToolkit) -> None:
    settings, name = _settings(tk), image_name()
    with tk.progress("Connecting to Daytona…", tag="sandbox") as progress:
        try:
            asyncio.run(setup_sandbox(settings, name, progress.log))
        except Exception as error:
            progress.set_error(f"Sandbox setup failed · {onboarding.reason(error)}")
            raise typer.Exit(1) from error
        write_env({"FLEET_DAYTONA_IMAGE": name})
        progress.log(f"Sandbox ready · FLEET_DAYTONA_IMAGE={name} saved to {ENV_FILE}")


@app.command()
def sandbox() -> None:
    """Build the Daytona image Fleet uses, then test a sandbox."""
    tk = toolkit()
    with tk:
        _sandbox(tk)


def _migrate(tk: RichToolkit) -> None:
    from alembic import command
    from alembic.config import Config

    from .db import alembic_config_path

    with tk.progress("Applying database migrations…", tag="migrate") as progress:
        try:
            command.upgrade(Config(str(alembic_config_path())), "head")
        except Exception as error:
            progress.set_error(f"Migration failed · {onboarding.reason(error)}")
            raise typer.Exit(1) from error
        progress.log("Database is at the latest revision")


@app.command()
def migrate() -> None:
    """Apply database migrations through head."""
    tk = toolkit()
    with tk:
        _migrate(tk)


def _release(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in text.split("."))


def update_command(uv: str) -> list[str]:
    """Upgrade through `uv tool` when this is a uv tool install, so its receipt stays current."""
    tools = subprocess.run(
        [uv, "tool", "dir"], capture_output=True, text=True, check=False
    ).stdout.strip()
    if tools and Path(sys.prefix).resolve().is_relative_to(Path(tools).resolve()):
        return [uv, "tool", "upgrade", "fleet-rlm"]
    return [uv, "pip", "install", "--python", sys.executable, "-U", "fleet-rlm"]


def offer_update(tk: RichToolkit) -> bool:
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
    if not newer:
        return False
    uv = shutil.which("uv")
    if uv is None:
        tk.print(
            f"fleet-rlm [bold]{latest}[/] is available (installed {current}). "
            "Install uv to update it.",
            tag="update",
        )
        return False
    if not tk.confirm(
        f"fleet-rlm [bold]{latest}[/] is available (installed {current}). Update now?",
        tag="update",
    ):
        return False
    command = update_command(uv)
    with tk.progress(f"Installing fleet-rlm {latest}…", tag="update") as progress:
        result = subprocess.run(command, capture_output=True, text=True, check=False)
        if result.returncode != 0:
            progress.set_error(f"Update failed; starting {current}. {result.stderr.strip()[-200:]}")
            return False
        progress.log(f"Installed fleet-rlm {latest}")
    tk.print("Run [bold]fleet-rlm sandbox[/] for the matching image, then serve again.")
    return True


def _serve(tk: RichToolkit, host: str, port: int, reload: bool) -> None:
    if offer_update(tk):
        return
    # Settings reads only FLEET_ fields from ./.env; provider keys such as TYPESAFE_API_KEY
    # are read from the process environment. Variables already set take precedence.
    load_dotenv(ENV_FILE, override=False)
    configured, expected = _settings(tk).daytona_image, image_name()
    tk.print_title(f"Fleet RLM · v{_version()}", tag="fleet-rlm")
    tk.print(f"Serving at [link=http://{host}:{port}]http://{host}:{port}[/]")
    if not bundled("web").is_dir():
        tk.print("This is the API only. Run [bold]pnpm build[/] in frontend/ to add the web app.")
    tk.print(f"[dim]API docs at http://{host}:{port}/docs · stop with Ctrl+C[/]")
    # `fleet-rlm sandbox` names images by release; other names and img_ IDs are operator-managed.
    if (
        re.fullmatch(
            r"fleet-rlm-\d+\.\d+\.\d+(?:(?:a|b|rc|dev|post)\d+)?"
            r"(?:-dspy-\d+\.\d+\.\d+(?:(?:a|b|rc|dev|post)\d+)?)?",
            configured,
        )
        and configured != expected
    ):
        tk.print(
            f"Sandboxes use {configured}. Run [bold]fleet-rlm sandbox[/] for {expected}.",
            tag="sandbox",
        )
    tk.print_line()
    import uvicorn

    uvicorn.run(
        "fleet_rlm.api:app",
        host=host,
        port=port,
        reload=reload,
        timeout_graceful_shutdown=15,
    )


@app.command()
def serve(
    host: str = "127.0.0.1",
    port: int = 8000,
    reload: Annotated[bool, typer.Option(help="Restart on code changes")] = False,
) -> None:
    """Start Fleet, offering an update when PyPI has a newer release."""
    tk = toolkit()
    with tk:
        _serve(tk, host, port, reload)


def _report(ok: bool, report: dict) -> None:
    typer.echo(json.dumps(report, indent=2))
    if not ok:
        raise typer.Exit(1)


@auth_app.command("transfer-projects")
def transfer_projects(
    from_user: Annotated[
        str,
        typer.Option("--from", help="Source user ID (fleet:workspace, neon:<sub>, or <sub>)"),
    ],
    to_user: Annotated[
        str,
        typer.Option("--to", help="Target user ID (fleet:workspace, neon:<sub>, or <sub>)"),
    ],
    project_id: Annotated[
        UUID | None,
        typer.Option("--project-id", help="Transfer only this project UUID"),
    ] = None,
) -> None:
    """Reassign owned projects (including archived) from one principal to another."""
    from .db.projects import ProjectError

    tk = toolkit()
    load_dotenv(ENV_FILE, override=False)
    try:
        source = normalize_member_user_id(from_user)
        target = normalize_member_user_id(to_user)
        if source == target:
            raise ValueError("Source and target user IDs must differ")
        settings = _settings(tk)
        count = asyncio.run(_transfer_projects(settings, source, target, project_id))
    except (ProjectError, ValueError) as error:
        raise _fail(tk, str(error)) from None
    typer.echo(f"Transferred {count} project(s)")


async def _transfer_projects(
    settings: Settings,
    from_user_id: str,
    to_user_id: str,
    project_id: UUID | None,
) -> int:
    from . import db as store

    engine, db = store.create_db(settings)
    try:
        await store.check_schema_revision(engine)
        return await store.transfer_projects(
            db,
            from_user_id,
            to_user_id,
            project_id=project_id,
        )
    finally:
        await engine.dispose()


@app.command()
def resume_session_deletes(
    limit: Annotated[int, typer.Option(min=1, max=500, help="Most sessions in this pass")] = 20,
) -> None:
    """Finish sessions whose deletion was interrupted."""
    from .maintenance import delete_command

    _report(*asyncio.run(delete_command(_settings(toolkit()), limit)))


@app.command()
def optimize(
    program: Annotated[
        Literal["agent", "skills", "memory"],
        typer.Argument(help="The agent, the skill selector or the memory gate"),
    ],
    evaluate: Annotated[
        bool, typer.Option("--evaluate", help="Score the version in use and stop there")
    ] = False,
    budget: Annotated[
        Literal["quick", "light", "medium", "heavy"],
        typer.Option(help="How long the agent's search runs"),
    ] = "light",
    dataset: Annotated[
        Path | None,
        typer.Option(exists=True, dir_okay=False, help="A JSONL file instead of Fleet's own cases"),
    ] = None,
    model: Annotated[str | None, typer.Option(help="Use this model instead of yours")] = None,
) -> None:
    """Score or improve a program with DSPy."""
    from .datasets import read_dataset
    from .db import OptimizationBusyError
    from .optimize_runs import BUILTIN, Request, builtin_rows

    tk = toolkit()
    load_dotenv(ENV_FILE, override=False)  # DSPy reads TYPESAFE_API_KEY from the environment.
    settings = _settings(tk)
    run = None  # The toolkit ends its block quietly on Ctrl+C.
    try:
        request = Request(
            program=program,
            kind="evaluate" if evaluate else "optimize",
            budget=budget,
            model=model,
            dataset=dataset.name if dataset else BUILTIN,
            rows=read_dataset(dataset.read_bytes(), program) if dataset else builtin_rows(program),
        )
        with tk, tk.progress("Starting…", tag="optimize") as progress:
            run = asyncio.run(_optimize(settings, request, progress.log))
    except (OptimizationBusyError, ValueError) as error:
        raise _fail(tk, str(error)) from None
    if run is None or run.status != "completed":
        raise _fail(tk, run.error if run and run.error else "Cancelled")
    _show_optimization(run)


async def _optimize(
    settings: Settings, request: "Request", log: Callable[[str], None]
) -> "OptimizationRun":
    from sqlalchemy.orm import undefer

    from . import db as store
    from . import llm, optimize_runs

    def show(progress: dict[str, Any]) -> None:
        total = f" of {progress['total']}" if progress["total"] else ""
        log(f"{progress['stage']}: {progress['cases']}{total} cases")

    engine, db = store.create_db(settings)
    try:
        await store.check_schema_revision(engine)
        effective = llm.merge_settings(settings, await store.get_workspace_settings_overrides(db))
        run_id, job = await optimize_runs.start(db, effective, request)
        await optimize_runs.supervise(db, effective, run_id, job, show)
        async with db() as session:
            return await session.get_one(
                store.OptimizationRun,
                run_id,
                options=[undefer(store.OptimizationRun.cases)],
            )
    finally:
        await engine.dispose()


def _show_optimization(run: "OptimizationRun") -> None:
    before, after = run.scores["before"], run.scores.get("after")
    if after is not None:
        typer.echo(f"Held-out score: {before} -> {after} ({len(run.cases)} cases)")
    elif run.kind == "optimize":
        typer.echo(f"Held-out score: {before}. DSPy found no better version.")
    else:
        typer.echo(f"Held-out score: {before} ({len(run.cases)} cases)")
    for case in run.cases:
        score = case["before"]
        if after is None and score < 100:
            typer.echo(f"  {score}  {case['task'][:60]!r}: {case['feedback']}")
        elif case.get("after", score) != score:
            typer.echo(f"  {score} -> {case['after']}  {case['task'][:60]!r}: {case['feedback']}")
