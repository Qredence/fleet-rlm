"""The fleet-rlm command without network, database, or Daytona access."""

import os
from collections.abc import Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
from daytona.v2.errors import ImageNameTakenError
from dotenv import dotenv_values
from packaging.requirements import Requirement
from typer.testing import CliRunner

from fleet_rlm import cli, interpreter, onboarding, sandbox_image
from fleet_rlm import db as store
from fleet_rlm.config import Settings, image_name
from fleet_rlm.db.projects import ProjectError


@pytest.fixture
def workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.chdir(tmp_path)
    for key in list(os.environ):
        if key.startswith(("FLEET_", "DAYTONA_", "TAVILY_", "NEON_AUTH_")):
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
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/bin/uv")
    monkeypatch.setattr(cli.subprocess, "run", _unexpected)
    asked: list[str] = []
    tk = SimpleNamespace(confirm=lambda text, **kwargs: asked.append(text) or False)

    assert cli.offer_update(tk) is False  # type: ignore[arg-type]
    assert asked == ["fleet-rlm [bold]0.17.0[/] is available (installed 0.16.0). Update now?"]


def _newer_release(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(cli.sys.stdout, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(cli, "_version", lambda: "0.16.0")
    response = httpx.Response(
        200, json={"info": {"version": "0.17.0"}}, request=httpx.Request("GET", cli.PYPI_URL)
    )
    monkeypatch.setattr(httpx, "get", lambda *args, **kwargs: response)


def test_update_without_uv_only_points_to_uv(monkeypatch: pytest.MonkeyPatch) -> None:
    _newer_release(monkeypatch)
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    monkeypatch.setattr(cli.subprocess, "run", _unexpected)
    printed: list[str] = []
    tk = SimpleNamespace(confirm=_unexpected, print=lambda text, **kwargs: printed.append(text))

    assert cli.offer_update(tk) is False  # type: ignore[arg-type]
    assert "Install uv" in printed[0]


@pytest.mark.parametrize(
    ("tool_dir", "expected"),
    [
        ("{prefix_parent}", ["/bin/uv", "tool", "upgrade", "fleet-rlm"]),
        ("/elsewhere", ["/bin/uv", "pip", "install", "--python", "{python}", "-U", "fleet-rlm"]),
        ("", ["/bin/uv", "pip", "install", "--python", "{python}", "-U", "fleet-rlm"]),
    ],
)
def test_update_command_upgrades_uv_tool_installs_through_uv_tool(
    monkeypatch: pytest.MonkeyPatch, tool_dir: str, expected: list[str]
) -> None:
    tool_dir = tool_dir.format(prefix_parent=Path(cli.sys.prefix).resolve().parent)
    monkeypatch.setattr(
        cli.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(stdout=tool_dir + "\n")
    )
    assert cli.update_command("/bin/uv") == [
        part.format(python=cli.sys.executable) for part in expected
    ]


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


@pytest.mark.parametrize(
    "configured",
    ["fleet-rlm-0.15.0", "fleet-rlm-0.16.0rc1-dspy-3.5.0"],
)
def test_serve_starts_uvicorn_when_no_update_is_taken(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, configured: str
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
    assert f"Sandboxes use {configured}" in result.output
    assert "http://127.0.0.1:9000" in result.output


def test_unreachable_pypi_never_blocks_serving(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(cli.sys.stdout, "isatty", lambda: True, raising=False)

    def offline(*args: object, **kwargs: object) -> None:
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(httpx, "get", offline)
    assert cli.offer_update(onboarding.toolkit()) is False


def test_image_context_matches_the_dockerfile_paths(tmp_path: Path) -> None:
    root = sandbox_image.image_context(tmp_path / "context")
    dockerfile = (root / sandbox_image.IMAGE_DOCKERFILE).read_text()
    assert "COPY backend/snapshot/requirements.lock" in dockerfile
    assert "COPY backend/skills/" in dockerfile
    assert (root / "backend/snapshot/requirements.lock").is_file()
    assert (root / "backend/skills/xlsx/SKILL.md").is_file()
    assert not list((root / "backend/skills").glob(".*"))


def test_sandbox_lock_satisfies_its_requirements() -> None:
    snapshot = Path(__file__).resolve().parents[1] / "snapshot"
    pins = dict(
        line.split(" ")[0].split("==")
        for line in (snapshot / "requirements.lock").read_text().splitlines()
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


@pytest.mark.parametrize(
    ("last_build", "expected"),
    [
        (SimpleNamespace(cause="image_too_large"), "the image is too large: raw provider error"),
        (SimpleNamespace(cause="unknown"), "raw provider error"),
        (None, "raw provider error"),
    ],
)
async def test_failed_image_build_reports_its_cause(
    workdir: Path,
    monkeypatch: pytest.MonkeyPatch,
    last_build: SimpleNamespace | None,
    expected: str,
) -> None:
    class Images:
        async def get(self, name: str, **kwargs: object) -> SimpleNamespace:
            return SimpleNamespace(
                id="img_1", status="failed", error="raw provider error", last_build=last_build
            )

        async def delete(self, image_id: str) -> None:
            assert image_id == "img_1"

        async def build_from_context(self, *args: object, **kwargs: object) -> SimpleNamespace:
            return SimpleNamespace(id="img_1")

    @asynccontextmanager
    async def client(settings: Settings):
        yield SimpleNamespace(v2=SimpleNamespace(images=Images()))

    monkeypatch.setattr(interpreter, "make_daytona_client", client)
    _configure()
    settings = Settings(_env_file=workdir / ".env")
    with pytest.raises(RuntimeError, match=expected):
        await cli.setup_sandbox(settings, "fleet-rlm-test", lambda message: None)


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

    monkeypatch.setattr(interpreter, "make_daytona_client", client)
    monkeypatch.setattr(interpreter, "ephemeral_sandbox", box)
    name = image_name()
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


@pytest.mark.parametrize("name", ["NEON_AI_GATEWAY_BASE_URL", "FLEET_NEON_AI_GATEWAY_BASE_URL"])
def test_invalid_gateway_url_reports_accepted_names(workdir: Path, name: str) -> None:
    _configure(**{name: "invalid-url"})
    result = runner.invoke(cli.app, ["sandbox"])
    assert result.exit_code == 1
    assert name in result.output
    assert "FLEET_FLEET_" not in result.output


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


def test_optimize_says_why_it_stopped(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _configure()
    (workdir / "bad.jsonl").write_text('{"task": "No label"}\n')
    result = runner.invoke(cli.app, ["optimize", "memory", "--dataset", "bad.jsonl"])
    assert result.exit_code == 1 and "worth_saving" in result.output

    async def run(*_args):
        return SimpleNamespace(status="failed", error="The model refused the key")

    monkeypatch.setattr(cli, "_optimize", run)
    result = runner.invoke(cli.app, ["optimize", "memory"])
    assert result.exit_code == 1 and "The model refused the key" in result.output

    async def cancelled(*_args):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "_optimize", cancelled)
    result = runner.invoke(cli.app, ["optimize", "memory"])
    assert result.exit_code == 1 and "Cancelled" in result.output


@pytest.mark.parametrize(
    ("field_name", "expected"),
    [
        ("NEON_AUTH_BASE_URL", "NEON_AUTH_BASE_URL or FLEET_NEON_AUTH_BASE_URL"),
        ("FLEET_NEON_AUTH_BASE_URL", "NEON_AUTH_BASE_URL or FLEET_NEON_AUTH_BASE_URL"),
        ("NEON_AUTH_JWKS_URL", "NEON_AUTH_JWKS_URL or FLEET_NEON_AUTH_JWKS_URL"),
        ("FLEET_NEON_AUTH_JWKS_URL", "NEON_AUTH_JWKS_URL or FLEET_NEON_AUTH_JWKS_URL"),
        ("neon_auth_require_email_verification", "FLEET_NEON_AUTH_REQUIRE_EMAIL_VERIFICATION"),
        ("FLEET_NEON_AI_GATEWAY_TOKEN", "NEON_AI_GATEWAY_TOKEN or FLEET_NEON_AI_GATEWAY_TOKEN"),
        ("TAVILY_API_KEY", "TAVILY_API_KEY"),
        ("database_url", "FLEET_DATABASE_URL"),
    ],
)
def test_setting_env_label_formats_neon_auth_aliases(field_name: str, expected: str) -> None:
    assert cli._setting_env_label(field_name) == expected


@pytest.mark.parametrize(
    "name",
    [
        "NEON_AUTH_BASE_URL",
        "FLEET_NEON_AUTH_BASE_URL",
        "NEON_AUTH_JWKS_URL",
        "FLEET_NEON_AUTH_JWKS_URL",
    ],
)
def test_invalid_neon_auth_url_reports_accepted_names(workdir: Path, name: str) -> None:
    _configure(**{name: "http://example.com/auth"})
    result = runner.invoke(cli.app, ["sandbox"])
    assert result.exit_code == 1
    assert name in result.output
    assert "FLEET_FLEET_" not in result.output


def _fake_db(
    monkeypatch: pytest.MonkeyPatch,
    *,
    matched_ids: list[UUID],
    active_run: UUID | None = None,
) -> dict[str, object]:
    state: dict[str, object] = {
        "disposed": False,
        "checked": False,
        "begins": 0,
        "statements": [],
        "executions": [],
    }

    class Engine:
        async def dispose(self) -> None:
            state["disposed"] = True

    class Connection:
        async def scalars(self, statement: object) -> list[UUID]:
            statements: list[object] = state["statements"]  # type: ignore[assignment]
            statements.append(statement)
            return list(matched_ids)

        async def scalar(self, statement: object) -> UUID | None:
            statements: list[object] = state["statements"]  # type: ignore[assignment]
            statements.append(statement)
            return active_run

        async def execute(self, statement: object) -> None:
            executions: list[object] = state["executions"]  # type: ignore[assignment]
            executions.append(statement)

    class DB:
        @asynccontextmanager
        async def begin(self):
            state["begins"] = int(state["begins"]) + 1  # type: ignore[arg-type]
            yield Connection()

    async def check_revision(_engine: object) -> None:
        state["checked"] = True

    monkeypatch.setattr(store, "create_db", lambda _settings: (Engine(), DB()))
    monkeypatch.setattr(store, "check_schema_revision", check_revision)
    return state


def test_auth_transfer_projects_normalizes_and_runs_one_transaction_including_archived(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure()
    p1, p2 = uuid4(), uuid4()
    state = _fake_db(monkeypatch, matched_ids=[p1, p2])

    result = runner.invoke(
        cli.app,
        ["auth", "transfer-projects", "--from", "fleet:workspace", "--to", "alice_123"],
    )

    assert result.exit_code == 0, result.output
    assert result.output.strip() == "Transferred 2 project(s)"
    assert state["checked"] is True
    assert state["disposed"] is True
    assert state["begins"] == 1
    statements: list[object] = state["statements"]  # type: ignore[assignment]
    select_sql = str(statements[0])
    assert "archived_at" not in select_sql
    executions: list[object] = state["executions"]  # type: ignore[assignment]
    assert len(executions) == 2
    insert_stmt, delete_stmt = executions
    assert "INSERT INTO project_members" in str(insert_stmt)
    assert "ON CONFLICT" in str(insert_stmt)
    assert "DELETE FROM project_members" in str(delete_stmt)
    params = insert_stmt.compile().params  # type: ignore[attr-defined]
    assert params["user_id_m0"] == "neon:alice_123"
    assert params["user_id_m1"] == "neon:alice_123"
    assert delete_stmt.compile().params["user_id_1"] == "fleet:workspace"  # type: ignore[attr-defined]


def test_auth_transfer_projects_zero_projects_exits_zero(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure()
    state = _fake_db(monkeypatch, matched_ids=[])

    result = runner.invoke(
        cli.app,
        ["auth", "transfer-projects", "--from", "neon:bob", "--to", "alice"],
    )

    assert result.exit_code == 0, result.output
    assert result.output.strip() == "Transferred 0 project(s)"
    assert state["begins"] == 1
    assert state["executions"] == []
    assert state["disposed"] is True


@pytest.mark.parametrize(
    ("from_user", "to_user"),
    [
        ("fleet:workspace", "fleet:workspace"),
        ("alice", "neon:alice"),
        ("fleet:admin-token", "alice"),
        ("alice", "fleet:other"),
        ("bad/id", "alice"),
    ],
)
def test_auth_transfer_projects_rejects_invalid_or_equal_ids(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, from_user: str, to_user: str
) -> None:
    def fail_create_db(_settings: object) -> None:
        raise AssertionError("Database must not be opened for invalid or equal user IDs")

    monkeypatch.setattr(store, "create_db", fail_create_db)
    result = runner.invoke(
        cli.app,
        ["auth", "transfer-projects", "--from", from_user, "--to", to_user],
    )
    assert result.exit_code == 1


def test_auth_transfer_projects_missing_or_unowned_project_id_exits_one(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure()
    missing = uuid4()
    state = _fake_db(monkeypatch, matched_ids=[])

    result = runner.invoke(
        cli.app,
        [
            "auth",
            "transfer-projects",
            "--from",
            "fleet:workspace",
            "--to",
            "alice",
            "--project-id",
            str(missing),
        ],
    )

    assert result.exit_code == 1
    assert "Project not found for source user" in result.output
    assert state["executions"] == []
    assert state["disposed"] is True


def test_auth_transfer_projects_active_run_refusal_exits_one(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure()
    state = _fake_db(monkeypatch, matched_ids=[uuid4()], active_run=uuid4())

    result = runner.invoke(
        cli.app,
        ["auth", "transfer-projects", "--from", "fleet:workspace", "--to", "alice"],
    )

    assert result.exit_code == 1
    assert "Project still has active work" in result.output
    assert state["executions"] == []
    assert state["disposed"] is True


def test_auth_transfer_projects_handles_project_error(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure()
    state = _fake_db(monkeypatch, matched_ids=[])

    async def boom(*_args: object, **_kwargs: object) -> int:
        raise ProjectError("Refused by store", 409)

    monkeypatch.setattr(store, "transfer_projects", boom)
    result = runner.invoke(
        cli.app,
        ["auth", "transfer-projects", "--from", "fleet:workspace", "--to", "alice"],
    )
    assert result.exit_code == 1
    assert "Refused by store" in result.output
    assert state["disposed"] is True


def test_auth_delete_keys_reports_what_it_erased_or_why_not(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fleet_rlm import maintenance

    _configure()
    erased: list[str] = []

    async def erase(_settings: Settings, user_id: str) -> int:
        if erased:
            raise store.AccountConflictError("Wait for the running turn to finish, then try again.")
        erased.append(user_id)
        return 2

    monkeypatch.setattr(maintenance, "erase_keys_command", erase)
    first = runner.invoke(cli.app, ["auth", "delete-keys", "--user", "alice"])
    assert first.exit_code == 0, first.output
    assert erased == ["neon:alice"] and "2 model provider(s)" in first.output
    busy = runner.invoke(cli.app, ["auth", "delete-keys", "--user", "alice"])
    assert busy.exit_code == 1 and "running turn" in busy.output
    shared = runner.invoke(cli.app, ["auth", "delete-keys", "--user", "fleet:workspace"])
    assert shared.exit_code == 1
