"""Calibrating the Skill selector and the memory gate with ReAnchor."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import dspy
import httpx
import pytest
from pydantic import SecretStr
from support.optimizer import BRANCH_URL, FakeMemoryLM, FakeSkillLM, run_optimizer, write_jsonl

from fleet_rlm import evals, optimize, skills
from fleet_rlm import memory as memories_api
from fleet_rlm.config import Settings
from fleet_rlm.resources import BACKEND_ROOT


def test_optimize_skills_reanchor_and_cli_reminder(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    dataset = write_jsonl(
        tmp_path / "skills.jsonl",
        [
            {"task": "Summarize CSV columns", "expected_skill": "@data-analysis"},
            {"task": "Plot revenue chart", "expected_skill": "charts"},
            {"task": "Say hello", "expected_skill": None},
            {"task": "Group CSV rows", "expected_skill": "data-analysis"},
        ],
    )
    captured: dict = {}
    registry = skills.SkillRegistry.load(settings.skills_dir)
    lm = FakeSkillLM(registry, lambda state, name: 0.1)

    class FakeReAnchor:
        def __init__(self, metric, **kwargs):
            captured["metric"] = metric
            self.report = {"val_score_before": 0.5, "val_score": 1.0}

        def compile(self, student, *, trainset, valset=None):
            captured["student"] = student
            captured["trainset"] = trainset
            captured["valset"] = valset
            compiled = student.deepcopy()
            compiled.batches[0].fields[skills.route._field_name(registry.skills[0])][
                "threshold"
            ] = 0.65
            return compiled

    monkeypatch.setattr(optimize.reanchor, "ReAnchor", FakeReAnchor)
    monkeypatch.setattr(dspy, "LM", lambda _model: lm)
    output_path = tmp_path / "skill_selector.json"
    assert (
        optimize.cli.main(
            [
                "--target",
                "skills",
                "--database-url",
                BRANCH_URL,
                "--dataset",
                str(dataset),
                "--output",
                str(output_path),
            ],
            settings=settings,
        )
        == 0
    )
    assert captured["metric"] is evals.skill_metric
    assert isinstance(captured["student"], skills.SkillRouter)
    assert len(captured["trainset"]) == 3 and len(captured["valset"]) == 1
    state = skills.read_skill_calibration(output_path)
    assert state.version == 2 and state.thresholds["charts"].threshold == 0.65
    assert state.decision_model == lm.model
    assert "FLEET_DECISION_MODEL" in capsys.readouterr().out


def test_optimize_single_skill_real_reanchor(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    single_skills_dir = tmp_path / "single-skills"
    skill_dir = single_skills_dir / "data-analysis"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: data-analysis\ndescription: Analyze CSV\n---\nInspect CSV.\n"
    )
    single_settings = settings.model_copy(update={"skills_dir": single_skills_dir})
    registry = skills.SkillRegistry.load(single_skills_dir)
    lm = FakeSkillLM(
        registry, lambda state, name: 0.66 if state["current_request"].startswith("csv") else 0.55
    )
    dataset = write_jsonl(
        tmp_path / "single-skills.jsonl",
        [
            {
                "task": f"{label}-{index}",
                "expected_skill": "data-analysis" if label == "csv" else None,
                "split": "train" if index < 6 else "holdout",
            }
            for label in ("csv", "chat")
            for index in range(1, 7)
        ],
    )
    monkeypatch.setattr(dspy, "LM", lambda _model: lm)
    output_path = tmp_path / "single_skill_selector.json"
    result = run_optimizer("skills", single_settings, dataset=dataset, output=output_path, seed=0)
    assert result.saved and result.optimized_score == 1.0
    calibration = skills.read_skill_calibration(output_path)
    assert 0.55 < calibration.thresholds["data-analysis"].threshold <= 0.66
    runtime = single_settings.model_copy(update={"skill_selector_path": output_path})
    assert (
        skills.select_skills(runtime, registry, "csv-6", decision_lm=lm).active_skills
        == registry.skills
    )
    assert not skills.select_skills(runtime, registry, "chat-6", decision_lm=lm).active_skills
    different_model = lm.copy(model="typesafe:jev-1.13.0")
    selection = skills.select_skills(runtime, registry, "chat-6", decision_lm=different_model)
    assert selection.automatic_available and [s.name for s in selection.active_skills] == [
        "data-analysis"
    ]


def test_resolved_reanchor_model_preserves_provider_prefixes() -> None:
    resolve = optimize.reanchor._resolved_reanchor_model
    assert (
        resolve("openai-chat:gateway-model", {"resolved_model": "gateway-model-2026"})
        == "openai-chat:gateway-model-2026"
    )
    assert (
        resolve("typesafe:jev-latest", {"resolved_model": "typesafe/jev-1.14.0"})
        == "typesafe:jev-1.14.0"
    )
    assert (
        resolve(
            "typesafe:jev-latest",
            {"resolved_model": "jev-1.14.0"},
            dialect="typesafe",
            api_mode="auto",
        )
        == "typesafe:jev-1.14.0"
    )
    assert (
        resolve(
            "openai/gpt-4o-mini",
            {"resolved_model": "gpt-4o-mini-2024-07-18"},
            dialect="openai_compatible",
            api_mode="chat",
        )
        == "openai-chat:gpt-4o-mini-2024-07-18"
    )


def test_optimize_memory_reanchor_and_cli_reminder(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    dataset = write_jsonl(
        tmp_path / "memory.jsonl",
        [
            {
                "task": "Use UTC timestamps",
                "answer": "Noted.",
                "worth_saving": True,
                "action": "insert",
                "scope": "global",
            },
            {
                "task": "Update batch size preference",
                "answer": "Set to 64.",
                "worth_saving": True,
                "action": "update",
                "scope": "session",
            },
            {
                "task": "What is 2+2?",
                "answer": "4",
                "worth_saving": False,
                "action": "skip",
                "scope": "session",
            },
        ],
    )
    captured: dict = {}

    class FakeReAnchor:
        def __init__(self, metric, **kwargs):
            captured["metric"] = metric
            self.report = {
                "train_score_before": 0.6,
                "train_score": 0.95,
                "val_score_before": 0.5,
                "val_score": 1.0,
                "fitted": [{"field": "worth_saving", "parameter": "threshold", "value": 0.82}],
            }

        def compile(self, student, *, trainset, valset=None):
            captured["student"] = student
            captured["trainset"] = trainset
            captured["valset"] = valset
            compiled = student.deepcopy()
            compiled.fields = {"worth_saving": {"threshold": 0.82}}
            return compiled

    monkeypatch.setattr(optimize.reanchor, "ReAnchor", FakeReAnchor)
    monkeypatch.setattr(dspy, "LM", MagicMock(return_value=FakeMemoryLM()))
    output_path = tmp_path / "memory_gate.json"
    exit_code = optimize.cli.main(
        [
            "--target",
            "memory",
            "--database-url",
            BRANCH_URL,
            "--dataset",
            str(dataset),
            "--output",
            str(output_path),
        ],
        settings=settings,
    )
    assert exit_code == 0
    assert captured["metric"] is evals.memory_metric
    assert isinstance(captured["student"], dspy.Predict)
    assert captured["student"].signature is memories_api.MemoryGate
    assert output_path.is_file()

    reloaded = dspy.Predict(memories_api.MemoryGate)
    reloaded.load(output_path)
    assert reloaded.fields["worth_saving"]["threshold"] == 0.82

    stdout = capsys.readouterr().out
    assert "FLEET_DECISION_MODEL" in stdout
    assert "typesafe:jev-latest" in stdout


def test_optimize_production_skill_catalog_with_reanchor(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prod_skills_dir = BACKEND_ROOT / "skills"
    registry = skills.SkillRegistry.load(prod_skills_dir)
    skill_names = tuple(skill.name for skill in registry.skills)
    assert skill_names == (
        "chart-visualization",
        "data-analysis",
        "docx",
        "pdf",
        "pptx",
        "recursive-synthesis",
        "report-writing",
        "scientific-computing",
        "skill-creator",
        "web-research",
        "xlsx",
    )

    rows = [
        {
            "task": f"{name} {index}",
            "expected_skill": name if name in skill_names else None,
            "split": "train" if index < 6 else "holdout",
        }
        for name in (*skill_names, "smalltalk")
        for index in range(1, 7)
    ]
    dataset = write_jsonl(tmp_path / "bundled-skills.jsonl", rows)
    out = tmp_path / "skill_selector.json"
    prod_settings = settings.model_copy(
        update={"skills_dir": prod_skills_dir, "tavily_api_key": SecretStr("offline")}
    )
    lm = FakeSkillLM(
        registry,
        lambda state, name: 0.65 if state["current_request"].split()[0] == name else 0.53,
    )
    monkeypatch.setattr(dspy, "LM", lambda _model: lm)
    result = run_optimizer("skills", prod_settings, dataset=dataset, output=out, seed=0)
    state = skills.read_skill_calibration(out)
    assert result.saved
    assert set(state.thresholds) == set(skill_names)
    assert result.report["diagnostics_after"]["required_skill_recall"] == 1.0
    runtime = prod_settings.model_copy(update={"skill_selector_path": out})
    selected = skills.select_skills(runtime, registry, "smalltalk 6", decision_lm=lm)
    assert not selected.active_skills


def test_reanchor_strict_save_gate_diagnostics_and_jev_metadata(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dataset = write_jsonl(
        tmp_path / "memory_gate.jsonl",
        [
            {
                "task": "Remember timezone UTC",
                "answer": "Noted.",
                "worth_saving": True,
                "action": "insert",
                "scope": "global",
                "lineage": "tz",
                "split": "train",
            },
            {
                "task": "Remember batch 64",
                "answer": "Noted.",
                "worth_saving": True,
                "action": "insert",
                "scope": "session",
                "lineage": "batch",
                "split": "train",
            },
            {
                "task": "What is 1+1?",
                "answer": "2",
                "worth_saving": False,
                "action": "skip",
                "scope": "session",
                "lineage": "math",
                "split": "train",
            },
            {
                "task": "Remember ISO dates",
                "answer": "Noted.",
                "worth_saving": True,
                "action": "insert",
                "scope": "global",
                "lineage": "iso",
                "split": "holdout",
            },
            {
                "task": "Hello there!",
                "answer": "Hi!",
                "worth_saving": False,
                "action": "skip",
                "scope": "session",
                "lineage": "greet",
                "split": "holdout",
            },
        ],
    )

    def run_case(
        *,
        report_payload: dict,
        out_name: str,
        force: bool = False,
        threshold: float = 0.75,
        other: float = 0.1,
    ) -> optimize.common.OptimizationResult:
        class FakeReAnchor:
            def __init__(self, _metric, **_kwargs):
                self.report = dict(report_payload)

            def compile(self, student, *, trainset, valset=None):
                compiled = student.deepcopy()
                compiled.fields = {"worth_saving": {"threshold": threshold}}
                return compiled

        monkeypatch.setattr(optimize.reanchor, "ReAnchor", FakeReAnchor)
        monkeypatch.setattr(dspy, "LM", lambda _model: FakeMemoryLM(other=other))
        return run_optimizer(
            "memory",
            settings,
            dataset=dataset,
            output=tmp_path / out_name,
            force=force,
        )

    # 1. All fitted rows skipped (ReAnchor list format) -> discarded even if score rose.
    skipped_res = run_case(
        report_payload={
            "train_score_before": 0.6,
            "train_score": 0.8,
            "val_score_before": 0.5,
            "val_score": 0.9,
            "fitted": [
                {"field": "worth_saving", "parameter": "threshold", "skipped": "no improvement"}
            ],
        },
        out_name="skipped.json",
    )
    assert skipped_res.saved is False
    assert skipped_res.report["fitted_changed"] is False
    assert not (tmp_path / "skipped.json").exists()

    # 2. Holdout score tie or regression -> discarded.
    tie_res = run_case(
        report_payload={
            "val_score_before": 0.8,
            "val_score": 0.8,
            "fitted": [{"field": "worth_saving", "parameter": "threshold", "value": 0.75}],
        },
        out_name="tie.json",
    )
    assert tie_res.saved is False
    assert not (tmp_path / "tie.json").exists()

    # 3. Holdout FP rate regression -> discarded unless force=True.
    fp_reg_res = run_case(
        report_payload={
            "val_score_before": 0.6,
            "val_score": 0.85,
            "fitted": [{"field": "worth_saving", "parameter": "threshold", "value": 0.3}],
        },
        out_name="fp_reg.json",
        threshold=0.3,
        other=0.4,
    )
    assert fp_reg_res.saved is False
    assert (fp_reg_res.report["fp_rate_before"], fp_reg_res.report["fp_rate_after"]) == (0.0, 1.0)
    assert not (tmp_path / "fp_reg.json").exists()

    forced_res = run_case(
        report_payload={
            "val_score_before": 0.6,
            "val_score": 0.85,
            "fitted": [{"field": "worth_saving", "parameter": "threshold", "value": 0.3}],
        },
        out_name="fp_forced.json",
        threshold=0.3,
        other=0.4,
        force=True,
    )
    assert forced_res.saved is True
    assert (tmp_path / "fp_forced.json").is_file()

    # 4. Diagnostics capture auto_approve_fp_count (>=0.90) & Jev metadata safely.
    monkeypatch.setenv("TYPESAFE_API_KEY", "fake-key")
    monkeypatch.setattr(
        httpx,
        "get",
        lambda *_args, **_kwargs: SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {"data": [{"id": "jev-latest", "release_date": "2026-10-22"}]},
        ),
    )
    fake_mem_lm = FakeMemoryLM(remember=0.96, other=0.94)
    fake_mem_lm.history = [{"response_model": "jev-2026-10-22"}]
    log_dir = tmp_path / "mem-logs"

    class FakeCompiledReAnchor:
        def __init__(self, _metric, **_kwargs):
            self.report = {
                "val_score_before": 0.5,
                "val_score": 1.0,
                "fitted": [{"field": "worth_saving", "parameter": "threshold", "value": 0.95}],
            }

        def compile(self, student, *, trainset, valset=None):
            compiled = student.deepcopy()
            compiled.fields = {"worth_saving": {"threshold": 0.95}}
            return compiled

    monkeypatch.setattr(optimize.reanchor, "ReAnchor", FakeCompiledReAnchor)
    monkeypatch.setattr(dspy, "LM", lambda _model: fake_mem_lm)
    diag_res = run_optimizer(
        "memory", settings, dataset=dataset, output=tmp_path / "mem_ok.json", log_dir=log_dir
    )
    assert diag_res.saved is True
    assert diag_res.report["fp_rate_before"] == 1.0
    assert diag_res.report["fp_rate_after"] == 0.0
    assert diag_res.report["auto_approve_fp_count_before"] == 1.0
    assert diag_res.report["auto_approve_fp_count_after"] == 0.0
    assert diag_res.report["decision_model_metadata"]["resolved_model"] == "jev-2026-10-22"
    assert diag_res.report["decision_model_metadata"]["release_date"] == "2026-10-22"
    assert (log_dir / "report.json").is_file()

    # Metadata network failure is non-fatal.
    def fail_http(*_args, **_kwargs):
        raise RuntimeError("network offline")

    monkeypatch.setattr(httpx, "get", fail_http)
    meta = optimize.reanchor._decision_model_metadata(fake_mem_lm, None)
    assert meta["configured_model"] == "typesafe:jev-latest"
    assert meta["resolved_model"] == "jev-2026-10-22"


def test_reanchor_telemetry_eligible_gate_checks_param_diffs_case_deltas_and_force(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dataset = write_jsonl(
        tmp_path / "skills_telemetry.jsonl",
        [
            {
                "task": "Analyze CSV revenue",
                "expected_skill": "data-analysis",
                "lineage": "tr-csv",
                "split": "train",
            },
            {
                "task": "Hello there",
                "expected_skill": None,
                "lineage": "tr-hi",
                "split": "train",
            },
            {
                "task": "Summarize quarterly CSV",
                "expected_skill": "data-analysis",
                "secondary_skills": ["charts"],
                "prior_turns": [{"user": "Load Q1 CSV", "assistant": "Loaded."}],
                "lineage": "ho-csv",
                "split": "holdout",
            },
            {
                "task": "Just saying hi",
                "expected_skill": None,
                "lineage": "ho-hi",
                "forbidden_skills": ["charts"],
                "split": "holdout",
            },
        ],
    )

    registry = skills.SkillRegistry.load(settings.skills_dir)

    def probabilities(state, name):
        task = state["current_request"]
        if "CSV" in task:
            return 0.88 if name == "data-analysis" else 0.73
        return 0.74 if name == "data-analysis" else 0.20

    fake_lm = FakeSkillLM(registry, probabilities)
    data_field = skills.route._field_name(registry.pin_names()["data-analysis"])

    class FakeQualifyingReAnchor:
        def __init__(self, _metric, **_kwargs):
            self.report = {"val_score_before": 0.5, "val_score": 1.0}

        def compile(self, student, *, trainset, valset=None):
            compiled = student.deepcopy()
            compiled.batches[0].fields[data_field]["threshold"] = 0.80
            return compiled

    monkeypatch.setattr(optimize.reanchor, "ReAnchor", FakeQualifyingReAnchor)
    monkeypatch.setattr(dspy, "LM", lambda _model: fake_lm)
    qual_res = run_optimizer(
        "skills", settings, dataset=dataset, output=tmp_path / "skills_ok.json"
    )
    assert qual_res.saved and qual_res.report["eligible"]
    checks = {item["name"]: item for item in qual_res.report["gate_checks"]}
    assert set(checks) == {
        "parameters_changed",
        "holdout_score_improved",
        "extra_skill_allowance",
        "explicit_skill_exclusions",
    }
    assert all(item["passed"] for item in checks.values())
    assert [item for item in qual_res.report["parameter_diffs"] if item["delta"]] == [
        {
            "gate": "data-analysis",
            "parameter": "threshold",
            "baseline": 0.50,
            "fitted": 0.80,
            "delta": 0.30,
        },
    ]
    assert qual_res.report["diagnostics_before"]["extra_activation_rate"] == 0.5
    assert qual_res.report["diagnostics_after"]["extra_activation_rate"] == 0.0
    assert qual_res.report["diagnostics_after"]["required_skill_recall"] == 1.0
    assert qual_res.report["fixed_cases"][0]["lineage"] == "ho-hi"
    assert qual_res.report["regressed_cases"] == []
    assert len(qual_res.report["case_deltas"]) == 2

    class FakeRegressingReAnchor(FakeQualifyingReAnchor):
        def compile(self, student, *, trainset, valset=None):
            compiled = student.deepcopy()
            compiled.batches[0].fields[skills.route._field_name(registry.pin_names()["charts"])][
                "threshold"
            ] = 0.10
            return compiled

    monkeypatch.setattr(optimize.reanchor, "ReAnchor", FakeRegressingReAnchor)
    forced = run_optimizer(
        "skills", settings, dataset=dataset, output=tmp_path / "forced.json", force=True
    )
    assert forced.saved and not forced.report["eligible"]
    forced_checks = {item["name"]: item["passed"] for item in forced.report["gate_checks"]}
    assert forced_checks["explicit_skill_exclusions"] is False


def test_calibration_diagnostics_use_one_prediction_per_case():
    holdout = [
        dspy.Example(task=str(i), worth_saving=save, action="insert", scope="session").with_inputs(
            "task"
        )
        for i, save in enumerate([False, True, True])
    ]
    predictor = MagicMock(
        side_effect=[
            dspy.Prediction(
                worth_saving=SimpleNamespace(value=True, probability=0.9),
                action="insert",
                scope="session",
            ),
            dspy.Prediction(worth_saving=True, action="skip", scope="session"),
            dspy.Prediction(worth_saving=True, action="insert", scope="session"),
        ]
    )
    summary, cases = optimize.reanchor._diagnose(predictor, holdout)
    assert predictor.call_count == len(holdout)
    assert summary == {
        "fp_rate": 1.0,
        "fn_rate": 0.5,
        "auto_approve_fp_count": 1.0,
        "action_accuracy": 0.5,
        "scope_accuracy": 0.5,
    }
    assert [row["passed"] for row in cases] == [False, False, True]
