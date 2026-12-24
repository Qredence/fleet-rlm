"""The optimizer command: arguments, private files, credentials and signals."""

import asyncio
import json
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import dspy
import mlflow
import pytest
from dspy.clients.backend_selection import select_backend
from pydantic import SecretStr, ValidationError
from support.optimizer import (
    BRANCH_URL,
    FakeMemoryLM,
    holdout_at_score,
    revised_candidate,
    write_jsonl,
)

from fleet_rlm import (
    datasets,
    interpreter,
    llm,
    optimize,
)
from fleet_rlm.config import ProviderApiMode, Settings, scrub_secrets
from fleet_rlm.opt_spec import WorkerSpec


def test_guard_database_url_rejects_configured_urls_unless_allowed(settings: Settings) -> None:
    with pytest.raises(optimize.common.DatabaseSafetyError):
        optimize.common.guard_database_url(settings.database_url, settings)
    with pytest.raises(optimize.common.DatabaseSafetyError):
        optimize.common.guard_database_url(settings.database_direct_url, settings)
    with pytest.raises(optimize.common.DatabaseSafetyError):
        optimize.common.guard_database_url(
            "postgresql://other:pw@ep-prod-pooler.region.aws.neon.tech/fleet?application_name=x&sslmode=require",
            settings,
        )

    assert optimize.common.guard_database_url(BRANCH_URL, settings) == BRANCH_URL
    assert (
        optimize.common.guard_database_url(settings.database_url, settings, allow_direct=True)
        == settings.database_url
    )


def test_cli_refuses_primary_database_url_with_exit_code_2(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    dataset = write_jsonl(
        tmp_path / "rlm.jsonl",
        [{"task": "t1", "answer": "a1"}, {"task": "t2", "answer": "a2"}],
    )
    called = False

    def unexpected(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("Optimizer must not run when DB guard rejects URL")

    monkeypatch.setattr(optimize.cli, "optimize_rlm", unexpected)
    code = optimize.cli.main(
        [
            "--target",
            "rlm",
            "--database-url",
            settings.database_url,
            "--dataset",
            str(dataset),
        ],
        settings=settings,
    )
    assert code == 2
    assert not called
    assert "Refusing to run optimization" in capsys.readouterr().err


def test_cli_local_interpreter_skips_daytona_and_reports_val_size(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    dataset = write_jsonl(
        tmp_path / "rlm.jsonl",
        [{"task": f"Task {index}", "answer": f"Ans {index}"} for index in range(10)],
    )
    seen_factories: list[object] = []

    class FakeEvaluate:
        def __init__(self, *, devset, **_kwargs):
            self.devset = devset
            self.calls = 0

        def __call__(self, _program):
            self.calls += 1
            seen_factories.append(dspy.settings.interpreter_factory)
            return holdout_at_score(self.devset, 45.0 if self.calls == 1 else 75.0)

    class FakeGEPA:
        def __init__(self, **kwargs):
            assert callable(kwargs["component_selector"])

        def compile(self, student, *, trainset, valset):
            seen_factories.append(dspy.settings.interpreter_factory)
            return revised_candidate(student, "Local CLI variant.")

    def forbid_daytona(*_args, **_kwargs):
        raise AssertionError("--local-interpreter must skip Daytona client and sandbox creation")

    monkeypatch.setattr(dspy, "GEPA", FakeGEPA)
    monkeypatch.setattr(dspy, "Evaluate", FakeEvaluate)
    monkeypatch.setattr(llm, "settings_lm", lambda _s, name: dspy.LM(name, api_key="offline"))
    monkeypatch.setattr(interpreter, "make_daytona_client", forbid_daytona)
    monkeypatch.setattr(interpreter, "ephemeral_sandbox", forbid_daytona)

    output_path = tmp_path / "cli_local.json"
    exit_code = optimize.cli.main(
        [
            "--target",
            "rlm",
            "--database-url",
            BRANCH_URL,
            "--dataset",
            str(dataset),
            "--output",
            str(output_path),
            "--local-interpreter",
            "--gepa-component-selector",
            "action",
        ],
        settings=settings,
    )
    assert exit_code == 0
    assert output_path.is_file()
    assert seen_factories == [None, None, None]
    stdout = capsys.readouterr().out
    assert "[rlm] train=6 val=2 holdout=2" in stdout


def test_optimize_cli_progress_and_report_files_and_sigterm(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dataset = write_jsonl(
        tmp_path / "memory_cli.jsonl",
        [
            {"task": "Remember UTC", "answer": "Noted", "worth_saving": True, "lineage": "a"},
            {"task": "Hi", "answer": "Hello", "worth_saving": False, "lineage": "b"},
            {"task": "Remember ISO", "answer": "Noted", "worth_saving": True, "lineage": "c"},
        ],
    )
    progress_file = tmp_path / "progress.jsonl"
    report_file = tmp_path / "report.json"
    out_file = tmp_path / "memory_gate.json"

    class FakeReAnchor:
        def __init__(self, metric, **_kwargs):
            self.metric = metric
            self.report = {
                "val_score_before": 0.5,
                "val_score": 1.0,
                "fitted": [{"field": "worth_saving", "value": 0.6}],
            }

        def compile(self, student, *, trainset, valset=None):
            for ex in trainset:
                self.metric(
                    ex,
                    dspy.Prediction(
                        worth_saving=SimpleNamespace(value=ex.worth_saving, probability=0.9),
                        action=SimpleNamespace(value=ex.action),
                        scope=SimpleNamespace(value=ex.scope),
                    ),
                )
            return student.deepcopy()

    monkeypatch.setattr(optimize.reanchor, "ReAnchor", FakeReAnchor)
    monkeypatch.setattr(dspy, "LM", MagicMock(return_value=FakeMemoryLM()))

    rc = optimize.cli.main(
        [
            "--target",
            "memory",
            "--database-url",
            BRANCH_URL,
            "--dataset",
            str(dataset),
            "--output",
            str(out_file),
            "--progress-file",
            str(progress_file),
            "--report-file",
            str(report_file),
        ],
        settings=settings,
    )
    assert rc == 0
    assert out_file.is_file()
    assert report_file.is_file()
    report_payload = json.loads(report_file.read_text(encoding="utf-8"))
    assert report_payload["saved"] is True
    assert report_payload["report"]["fitted_changed"] is True

    events = [json.loads(line) for line in progress_file.read_text(encoding="utf-8").splitlines()]
    stages = [item["stage"] for item in events]
    assert "loading_dataset" in stages
    assert "reanchor_cv" in stages
    assert "saving_artifact" in stages
    assert events[-1]["stage"] == "completed"
    assert events[-1]["status"] == "completed"

    # Simulated SIGTERM cancellation triggers exit code 130 + cancelled progress event
    cancel_progress = tmp_path / "cancel_progress.jsonl"
    monkeypatch.setattr(
        optimize.cli,
        "optimize_reanchor",
        MagicMock(side_effect=KeyboardInterrupt),
    )
    cancel_rc = optimize.cli.main(
        [
            "--target",
            "memory",
            "--database-url",
            BRANCH_URL,
            "--dataset",
            str(dataset),
            "--progress-file",
            str(cancel_progress),
        ],
        settings=settings,
    )
    assert cancel_rc == 130
    cancel_events = [
        json.loads(line) for line in cancel_progress.read_text(encoding="utf-8").splitlines()
    ]
    assert cancel_events[-1]["status"] == "cancelled"
    assert isinstance(cancel_events[-1]["stage_timeline"], list)


@pytest.mark.parametrize("started", [False, True])
def test_a_job_finishes_without_its_mlflow_server(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog, request, started
) -> None:
    request.addfinalizer(partial(mlflow.set_tracking_uri, mlflow.get_tracking_uri()))
    for name in ("MLFLOW_HTTP_REQUEST_TIMEOUT", "MLFLOW_HTTP_REQUEST_MAX_RETRIES"):
        monkeypatch.setenv(name, "1")  # The job changes both, and this restores them.
    if started:
        active = SimpleNamespace(info=SimpleNamespace(run_id="run-1"))
        monkeypatch.setattr(mlflow, "set_experiment", lambda _name: None)
        monkeypatch.setattr(mlflow, "start_run", lambda **_kwargs: active)
        monkeypatch.setattr(mlflow.dspy, "autolog", lambda **_kwargs: None)
    program = tmp_path / "program.json"
    program.write_text("{}")
    run = optimize.common.WorkerRun(
        WorkerSpec(target="rlm", dataset=program, output=program, log_dir=tmp_path / "logs"),
        settings.model_copy(update={"mlflow_tracking_uri": "http://127.0.0.1:1"}),
        optimize.common.ProgressEmitter(tmp_path / "progress.jsonl"),
        None,
        {},
    )
    result = optimize.common.OptimizationResult(
        "rlm", program, True, 60.0, 80.0, 6, 2, report={"verdict": "better"}
    )
    seen = []

    def work(run_id: str | None) -> optimize.common.Outcome:
        seen.append(run_id)
        return optimize.common.Outcome(result, {"target": "rlm"}, {"score": 80.0})

    assert optimize.common.run_tracked(run, work) is result
    assert seen == ["run-1" if started else None]
    assert json.loads((tmp_path / "logs/report.json").read_text()) == {"verdict": "better"}
    last = json.loads((tmp_path / "progress.jsonl").read_text().splitlines()[-1])
    assert last["status"] == "completed"
    failed = "report" if started else "start run"
    assert f"MLflow {failed} failed (MlflowException)" in caplog.messages


def test_endpoint_key_normalizes_default_port_and_trailing_dot(settings: Settings) -> None:
    base_key = datasets.db_endpoint_key(settings.database_url)
    assert base_key == ("ep-prod-pooler.region.aws.neon.tech", 5432, "/fleet")

    # Explicit :5432, uppercase hostname, and trailing FQDN dot must all be rejected as primary DB.
    for bypass_url in (
        "postgresql+psycopg://user:password@ep-prod-pooler.region.aws.neon.tech:5432/fleet",
        "postgresql://user:password@EP-PROD-POOLER.REGION.AWS.NEON.TECH.:5432/fleet?sslmode=require",
        "postgresql+psycopg://other:pw@ep-prod.region.aws.neon.tech./fleet",
        "postgresql+psycopg://other:pw@ep-prod.region.aws.neon.tech.:5432/fleet",
    ):
        with pytest.raises(optimize.common.DatabaseSafetyError):
            optimize.common.guard_database_url(bypass_url, settings)

    # Distinct non-default port on the same host is a distinct endpoint.
    alt_port = "postgresql+psycopg://user:password@ep-prod-pooler.region.aws.neon.tech:5433/fleet"
    assert datasets.db_endpoint_key(alt_port)[1] == 5433
    assert optimize.common.guard_database_url(alt_port, settings).startswith(
        "postgresql+psycopg://"
    )


def test_worker_inputs_preserve_cli_budget_and_reject_missing_candidate(
    tmp_path: Path, capsys
) -> None:
    parse = optimize.cli._parse_optimization_args
    args = parse(["--target", "rlm", "--dataset", "cases.jsonl", "--seed", "100001"])
    path = tmp_path / "job.json"
    path.write_text(args.model_dump_json())
    assert parse(["--job-file", str(path)]) == args
    path.write_text(
        json.dumps(
            {
                **args.model_dump(mode="json"),
                "comparison_job_id": "00000000-0000-0000-0000-000000000001",
            }
        )
    )
    with pytest.raises(SystemExit):
        parse(["--job-file", str(path)])
    assert "verified candidate" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        parse(["--target", "skills", "--database-url", BRANCH_URL])
    assert BRANCH_URL not in capsys.readouterr().err


def test_cli_database_url_file_and_mutual_exclusion(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    dataset = write_jsonl(
        tmp_path / "mem.jsonl",
        [
            {"task": "Remember UTC", "answer": "Noted", "worth_saving": True, "lineage": "a"},
            {"task": "Hello", "answer": "Hi", "worth_saving": False, "lineage": "b"},
        ],
    )
    db_file = tmp_path / "db.url"
    db_file.write_text(BRANCH_URL + "\n", encoding="utf-8")
    db_file.chmod(0o600)

    seen_urls: list[str | None] = []

    def fake_optimize_reanchor(run: optimize.common.WorkerRun):
        if run.database_url is None:
            assert run.settings.database_url == run.settings.database_direct_url
            assert "disabled.invalid" in run.settings.database_url
            assert run.settings.optimization_database_url is None
        seen_urls.append(run.database_url)
        return optimize.common.OptimizationResult(
            target="memory",
            output_path=tmp_path / "memory_gate.json",
            saved=True,
            baseline_score=0.5,
            optimized_score=0.9,
            train_size=1,
            holdout_size=1,
            report={"eligible": True, "saved": True},
        )

    monkeypatch.setattr(optimize.cli, "optimize_reanchor", fake_optimize_reanchor)

    rc = optimize.cli.main(
        [
            "--target",
            "memory",
            "--database-url-file",
            str(db_file),
            "--dataset",
            str(dataset),
        ],
        settings=settings,
    )
    assert rc == 0
    assert seen_urls == [BRANCH_URL]

    # Primary DB URL (with :5432 bypass attempt) inside --database-url-file is refused with code 2.
    primary_file = tmp_path / "primary.url"
    primary_file.write_text(
        "postgresql://user:supersecretpw@ep-prod-pooler.region.aws.neon.tech.:5432/fleet\n",
        encoding="utf-8",
    )
    primary_file.chmod(0o600)
    progress_file = tmp_path / "primary_progress.jsonl"
    rc_primary = optimize.cli.main(
        [
            "--target",
            "memory",
            "--database-url-file",
            str(primary_file),
            "--dataset",
            str(dataset),
            "--progress-file",
            str(progress_file),
        ],
        settings=settings,
    )
    assert rc_primary == 2
    assert "supersecretpw" not in progress_file.read_text(encoding="utf-8")
    assert "supersecretpw" not in capsys.readouterr().err

    monkeypatch.setenv("FLEET_DATABASE_URL", "invalid")
    monkeypatch.setenv("FLEET_DATABASE_DIRECT_URL", "invalid")
    monkeypatch.chdir(tmp_path)
    for key in (
        "DAYTONA_API_KEY",
        "LLM_MODEL",
        "LLM_API_KEY",
        "SUB_LLM_MODEL",
        "OPTIMIZATION_DATABASE_URL",
    ):
        monkeypatch.setenv("FLEET_" + key, "invalid")
    assert optimize.cli.main(["--target", "memory", "--dataset", str(dataset)]) == 0
    assert seen_urls[-1] is None
    with pytest.raises(SystemExit):
        optimize.cli.main(["--target", "rlm"], settings=settings)

    with pytest.raises(SystemExit) as exc_both:
        optimize.cli.main(
            [
                "--target",
                "memory",
                "--database-url",
                BRANCH_URL,
                "--database-url-file",
                str(db_file),
                "--dataset",
                str(dataset),
            ],
            settings=settings,
        )
    assert exc_both.value.code == 2


def test_host_credentials_redacted_by_shared_optimizer_collector(settings: Settings) -> None:
    settings.daytona_api_key = SecretStr("daytona-sentinel")
    settings.credentials_encryption_key = SecretStr("encryption-sentinel")
    settings.provider_admin_token = SecretStr("admin-sentinel")
    values = llm.optimizer_secrets(settings)
    payload = {"progress": ["daytona-sentinel"], "report": "encryption-sentinel admin-sentinel"}
    assert "sentinel" not in json.dumps(scrub_secrets(payload, values))


@pytest.mark.parametrize(
    ("dialect", "api_mode", "model", "provider", "wire_model", "wire_mode"),
    [
        ("openai", "auto", "gpt-4.1", "openai", "gpt-4.1", "responses"),
        ("openai", "auto", "openai-chat:gpt-4.1", "openai-chat", "gpt-4.1", "chat"),
        ("openai", "responses", "openai-chat:gpt-4.1", "openai", "gpt-4.1", "responses"),
        ("openai_compatible", "auto", "vendor/model", "openai-chat", "vendor/model", "chat"),
        (
            "openai_compatible",
            "responses",
            "openai:vendor/model",
            "openai",
            "vendor/model",
            "responses",
        ),
        ("gemini", "auto", "models/gemini-2.5-pro", "gemini", "gemini-2.5-pro", "chat"),
        ("openrouter", "auto", "openai/gpt-4o-mini", "openrouter", "openai/gpt-4o-mini", "chat"),
        ("vllm", "chat", "vllm:Qwen/model", "vllm", "Qwen/model", "chat"),
        ("sglang", "chat", "Qwen/model", "sglang", "Qwen/model", "chat"),
        ("sglang", "chat", "sglang:Qwen/model", "sglang", "Qwen/model", "chat"),
        ("typesafe", "auto", "typesafe/jev-latest", "typesafe", "jev-latest", "chat"),
        (None, "auto", "openai-chat:gpt-4.1", "openai-chat", "gpt-4.1", "chat"),
    ],
)
def test_registry_and_optimizer_credentials_use_the_same_native_route(
    dialect: str | None,
    api_mode: ProviderApiMode,
    model: str,
    provider: str,
    wire_model: str,
    wire_mode: str,
    tmp_path: Path,
) -> None:
    path = tmp_path / "role-credentials.json"
    path.write_text(
        json.dumps({"root_lm": {"dialect": dialect, "api_mode": api_mode, "model": model}}),
        encoding="utf-8",
    )
    path.chmod(0o600)
    spec = optimize.common.load_role_credentials(path)["root_lm"]
    serving = llm.build_dspy_lm(dialect, api_mode, model)
    offline = llm.role_lm(spec)
    assert (serving.model, serving.model_type) == (offline.model, offline.model_type)
    for lm in (serving, offline):
        backend = select_backend(lm)
        assert backend.native and backend.resolution is not None
        assert (backend.resolution.provider, backend.resolution.model, backend.model_type) == (
            provider,
            wire_model,
            wire_mode,
        )


def test_worker_credentials_validate_aliases_without_exposing_secrets():
    private = {"api_key": "private-key", "api_base": "https://private-url.test"}
    spec = llm.RoleModelConfig.model_validate(
        {"model": " model ", "name": "provider", "api_mode": " CHAT ", **private}
    )
    assert (spec.model, spec.provider_name, spec.api_mode) == ("model", "provider", "chat")
    assert spec.base_url == private["api_base"]
    for timeout in (True, 0, "5", float("inf"), float("nan")):
        with pytest.raises(ValidationError) as error:
            llm.RoleModelConfig.model_validate({"model": "model", "timeout": timeout, **private})
        for secret in private.values():
            assert secret not in repr(spec)
            assert secret not in str(error.value)


def test_credentials_file_per_role_lm15_and_no_secret_leaks(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    creds_path = tmp_path / "creds.json"
    creds_payload = {
        "root_lm": {
            "dialect": "openai_compatible",
            "api_mode": "chat",
            "model": "meta-llama/Llama-3.3-70B",
            "api_key": "sk-root-super-secret-value-123456",
            "base_url": "https://user:urlsecretpass@compat.example.com/v1",
            "provider_name": "Compat Gateway",
            "timeout": 45,
        },
        "sub_lm": {
            "dialect": "vllm",
            "api_mode": "chat",
            "model": "Qwen/Qwen2.5-72B",
            "base_url": "http://localhost:8000/v1",
            "provider_name": "Local vLLM",
        },
        "reflection_lm": {
            "dialect": "openai",
            "api_mode": "responses",
            "model": "gpt-4.1",
            "api_key": "sk-reflect-secret-value-654321",
            "reasoning_effort": "xhigh",
            "provider_name": "OpenAI Direct",
        },
        "judge_lm": {
            "dialect": "sglang",
            "api_mode": "chat",
            "model": "Qwen/Qwen2.5-32B",
            "base_url": "http://localhost:30000/v1",
            "provider_name": "Local SGLang",
        },
        "decision_lm": {
            "dialect": "typesafe",
            "api_mode": "auto",
            "model": "jev-1.14.0",
            "api_key": "sk-typesafe-secret-value-987654",
            "provider_name": "TypeSafe Prod",
        },
    }
    creds_path.write_text(json.dumps(creds_payload), encoding="utf-8")
    creds_path.chmod(0o600)

    loaded = optimize.common.load_role_credentials(creds_path)
    assert set(loaded) == {"root_lm", "sub_lm", "reflection_lm", "judge_lm", "decision_lm"}

    built: dict[str, tuple[dspy.LM, str, str]] = {}
    for role, spec in loaded.items():
        lm_obj = llm.role_lm(spec)
        built[role] = (lm_obj, lm_obj.model, lm_obj.model_type)
        sel = select_backend(lm_obj)
        assert sel.native is True, f"Role {role} did not resolve natively in lm15: {sel}"
        # Only native client keys (api_key, api_base, timeout) may appear in lm.kwargs.
        assert not (set(lm_obj.kwargs) & {"headers", "extra_headers", "custom_llm_provider"})

    assert built["root_lm"][1] == "openai-chat:meta-llama/Llama-3.3-70B"
    assert built["root_lm"][0].model_type == "chat"
    assert built["root_lm"][0].kwargs.get("timeout") == 45.0
    assert built["sub_lm"][1] == "vllm:Qwen/Qwen2.5-72B"
    assert built["sub_lm"][0].model_type == "chat"
    assert "api_key" not in built["sub_lm"][0].kwargs
    assert built["reflection_lm"][1] == "openai:gpt-4.1"
    assert built["reflection_lm"][0].model_type == "responses"
    assert built["reflection_lm"][0].kwargs["reasoning_effort"] == "xhigh"
    assert built["judge_lm"][1] == "sglang:Qwen/Qwen2.5-32B"
    assert built["judge_lm"][0].model_type == "chat"
    assert built["decision_lm"][1] == "typesafe:jev-1.14.0"

    # End-to-end RLM run with partial credentials file (omitted judge_lm falls back to Settings).
    partial_creds = tmp_path / "partial_creds.json"
    partial_creds.write_text(
        json.dumps(
            {
                "root_lm": creds_payload["root_lm"],
                "reflection_lm": creds_payload["reflection_lm"],
            }
        ),
        encoding="utf-8",
    )
    partial_creds.chmod(0o600)

    dataset = write_jsonl(
        tmp_path / "rlm_creds.jsonl",
        [
            {"id": "tr1", "lineage": "l1", "split": "train", "task": "T1", "answer": "A1"},
            {"id": "va1", "lineage": "l2", "split": "val", "task": "V1", "answer": "VA1"},
            {"id": "ho1", "lineage": "l3", "split": "holdout", "task": "H1", "answer": "H1A"},
        ],
    )
    fallback_models: list[str] = []

    def track_fallback(_s: Settings, name: str) -> dspy.LM:
        fallback_models.append(name)
        return dspy.LM(name, api_key="offline")

    class FakeGEPA:
        def __init__(self, **kwargs):
            self.reflection_lm = kwargs["reflection_lm"]

        def compile(self, student, *, trainset, valset):
            assert self.reflection_lm.model == "openai:gpt-4.1"
            assert self.reflection_lm.model_type == "responses"
            return revised_candidate(student, "Refined with role creds.")

    scores = iter([50.0, 90.0])
    monkeypatch.setattr(llm, "settings_lm", track_fallback)
    monkeypatch.setattr(dspy, "GEPA", FakeGEPA)
    monkeypatch.setattr(
        dspy,
        "Evaluate",
        lambda *, devset, **_kwargs: lambda _prog: holdout_at_score(devset, next(scores)),
    )

    db_file = tmp_path / "branch.url"
    db_file.write_text(BRANCH_URL, encoding="utf-8")
    db_file.chmod(0o600)
    report_file = tmp_path / "report.json"
    progress_file = tmp_path / "progress.jsonl"
    out_file = tmp_path / "rlm_out.json"

    rc = optimize.cli.main(
        [
            "--target",
            "rlm",
            "--database-url-file",
            str(db_file),
            "--credentials-file",
            str(partial_creds),
            "--dataset",
            str(dataset),
            "--output",
            str(out_file),
            "--report-file",
            str(report_file),
            "--progress-file",
            str(progress_file),
            "--local-interpreter",
            "--holdout-repeats",
            "1",
        ],
        settings=settings,
    )
    assert rc == 0
    # Omitted roles (sub_lm, judge_lm) fell back to Settings defaults.
    assert fallback_models == [settings.sub_llm_model, settings.llm_model]

    report_text = report_file.read_text(encoding="utf-8")
    progress_text = progress_file.read_text(encoding="utf-8")
    for leaked in (
        "sk-root-super-secret-value-123456",
        "sk-reflect-secret-value-654321",
        "urlsecretpass",
        "compat.example.com",
    ):
        assert leaked not in report_text
        assert leaked not in progress_text

    parsed = json.loads(report_text)["report"]
    assert parsed["models"]["root_lm"] == {
        "api_mode": "chat",
        "dialect": "openai_compatible",
        "model": "openai-chat:meta-llama/Llama-3.3-70B",
        "provider_name": "Compat Gateway",
        "timeout": 45.0,
    }
    assert parsed["models"]["reflection_lm"] == {
        "api_mode": "responses",
        "reasoning_effort": "xhigh",
        "dialect": "openai",
        "model": "openai:gpt-4.1",
        "provider_name": "OpenAI Direct",
        "timeout": None,
    }
    assert parsed["models"]["sub_lm"] == {
        "dialect": "openai",
        "model": settings.sub_llm_model,
        "provider_name": None,
    }


def test_double_sigterm_is_idempotent_during_daytona_cleanup(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import signal

    dataset = write_jsonl(
        tmp_path / "rlm_sigterm.jsonl",
        [
            {"id": "tr1", "lineage": "l1", "split": "train", "task": "T1", "answer": "A1"},
            {"id": "va1", "lineage": "l2", "split": "val", "task": "V1", "answer": "VA1"},
            {"id": "ho1", "lineage": "l3", "split": "holdout", "task": "H1", "answer": "H1A"},
        ],
    )
    cleanup_state = {"created": 0, "deleted": 0, "second_sigterm_sent": False}

    class FakeDaytonaClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    @asynccontextmanager
    async def fake_ephemeral_sandbox(_daytona, _settings: Settings):
        cleanup_state["created"] += 1
        try:
            yield SimpleNamespace(id=f"sb-sig-{cleanup_state['created']}")
        finally:
            # Simulate a second SIGTERM arriving while cleanup is in progress.
            if not cleanup_state["second_sigterm_sent"]:
                cleanup_state["second_sigterm_sent"] = True
                os.kill(os.getpid(), signal.SIGTERM)
            await asyncio.sleep(0.02)
            cleanup_state["deleted"] += 1

    def fake_factory(sandbox, _settings, loop):
        class _Factory:
            execution_instructions = interpreter.DaytonaCodeInterpreter.execution_instructions

            def __call__(self, **_kwargs):
                return SimpleNamespace(sandbox=sandbox, loop=loop, shutdown=lambda: None)

        return _Factory()

    class InterruptingEvaluate:
        def __init__(self, **_kwargs):
            pass

        def __call__(self, _program):
            os.kill(os.getpid(), signal.SIGTERM)
            return SimpleNamespace(score=50.0)

    monkeypatch.setattr(llm, "settings_lm", lambda _s, name: dspy.LM(name, api_key="offline"))
    monkeypatch.setattr(interpreter, "make_daytona_client", lambda _s: FakeDaytonaClient())
    monkeypatch.setattr(interpreter, "ephemeral_sandbox", fake_ephemeral_sandbox)
    monkeypatch.setattr(interpreter, "make_interpreter_factory", fake_factory)
    monkeypatch.setattr(dspy, "Evaluate", InterruptingEvaluate)

    progress_file = tmp_path / "sigterm_progress.jsonl"
    prev_handler = signal.getsignal(signal.SIGTERM)
    rc = optimize.cli.main(
        [
            "--target",
            "rlm",
            "--database-url",
            BRANCH_URL,
            "--dataset",
            str(dataset),
            "--num-threads",
            "1",
            "--holdout-repeats",
            "1",
            "--progress-file",
            str(progress_file),
        ],
        settings=settings,
    )
    assert rc == 130
    assert signal.getsignal(signal.SIGTERM) == prev_handler
    assert cleanup_state["second_sigterm_sent"] is True
    assert cleanup_state["created"] == 1
    assert cleanup_state["deleted"] == 1

    events = [json.loads(line) for line in progress_file.read_text(encoding="utf-8").splitlines()]
    assert events[-1]["status"] == "cancelled"
    timeline = events[-1]["stage_timeline"]
    assert timeline[-1]["stage"] == "baseline_eval"
    assert timeline[-1]["status"] == "cancelled"
    assert timeline[-1]["finished_at"] is not None
    assert timeline[-1]["duration_seconds"] >= 0.0
