"""ReAnchor calibration for the skill selector and memory gate."""

import logging
import os
import threading
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
from functools import partial
from pathlib import Path
from typing import Any, NamedTuple

import dspy
import httpx
from dspy.experimental import ReAnchor

from .. import datasets, llm, rlm, skills
from .. import memory as memories_api
from ..config import ProviderApiMode
from ..datasets import example_lineage
from ..evals import (
    GateCheck,
    decision_probability,
    decision_value,
    memory_metric,
    skill_metric,
    skill_sets,
)
from ..llm import RoleModelConfig
from .common import (
    OptimizationResult,
    Outcome,
    ProgressEmitter,
    WorkerRun,
    run_tracked,
    write_json_atomic,
)
from .datasets import load_memory_dataset, load_skills_dataset

_LOG = logging.getLogger(__name__)

_AUTO_APPROVE_THRESHOLD = 0.90
_MAX_CASE_DELTAS = 50


class _Gate(NamedTuple):
    """An uncalibrated gate with its labeled cases and the setting that would load its artifact."""

    predictor: skills.SkillRouter | dspy.Predict
    metric: Callable[..., float]
    env_var: str
    trainset: list[dspy.Example]
    holdout: list[dspy.Example]


class _Diagnosis(NamedTuple):
    """One version of a gate on the held-out cases. Both parts are empty without a holdout."""

    rates: dict[str, float]
    cases: list[dict[str, Any]]


class _Fit(NamedTuple):
    """A calibrated copy of a gate with ReAnchor's report and both versions' diagnoses."""

    predictor: skills.SkillRouter | dspy.Predict
    report: dict[str, Any]
    before: _Diagnosis
    after: _Diagnosis

    @property
    def scores(self) -> tuple[float, float]:
        split = "val" if self.after.cases else "train"
        return self.report[f"{split}_score_before"], self.report[f"{split}_score"]


def _load_gate(run: WorkerRun) -> _Gate:
    spec, settings = run.spec, run.settings
    assert spec.dataset is not None  # WorkerSpec requires one for both gates.
    if spec.target == "skills":
        registry = skills.SkillRegistry.discover(settings)
        available = registry.available_skills(settings)
        if not available:
            raise ValueError(f"No available skills in {settings.skills_dir} under current settings")
        examples = load_skills_dataset(spec.dataset, registry, settings=settings)
        predictor = skills.build_skill_selector(available)
        metric, env_var = skill_metric, "FLEET_SKILL_SELECTOR_PATH"
        strata = ("needs_skill", "expected_skill")
    else:
        examples = load_memory_dataset(spec.dataset)
        predictor = dspy.Predict(memories_api.MemoryGate)
        metric, env_var = memory_metric, "FLEET_MEMORY_GATE_PATH"
        strata = ("worth_saving", "action", "scope")
    if not examples:
        raise ValueError(f"No {spec.target} examples found in {spec.dataset}")
    trainset, holdout = examples, []
    if len(examples) > 1:
        trainset, holdout = datasets.split_examples(
            examples,
            train_ratio=0.7 if spec.train_ratio is None else spec.train_ratio,
            seed=spec.seed,
            stratify_key=lambda example: tuple(example[name] for name in strata),
        )
    return _Gate(predictor, metric, env_var, trainset, holdout)


def _gate_parameters(predictor: skills.SkillRouter | dspy.Predict) -> dict[str, dict[str, Any]]:
    if isinstance(predictor, skills.SkillRouter):
        return predictor.threshold_parameters()
    return predictor.fields


def _parameter_diffs(
    baseline: Mapping[str, Mapping[str, Any]], fitted: Mapping[str, Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """Compare fitted parameters with the original ones, or with DSPy's defaults."""

    def flat(parameters: Mapping[str, Mapping[str, Any]]) -> dict[tuple[str, str], float]:
        values = {}
        for gate, config in parameters.items():
            if "threshold" in config:
                values[gate, "threshold"] = config["threshold"]
            for option, weight in config.get("weights", {}).items():
                values[gate, f"weight:{option}"] = weight
        return values

    original, changed = flat(baseline), flat(fitted)
    diffs = []
    for gate, parameter in sorted(original.keys() | changed.keys()):
        before = original.get((gate, parameter), 0.5 if parameter == "threshold" else 1.0)
        after = changed.get((gate, parameter), before)
        diffs.append(
            {
                "gate": gate,
                "parameter": parameter,
                "baseline": round(before, 6),
                "fitted": round(after, 6),
                "delta": round(after - before, 6),
            }
        )
    return diffs


def _calibration_checks(
    fitted_fields: Sequence[str], baseline_score: float, optimized_score: float
) -> list[GateCheck]:
    improved = optimized_score > baseline_score
    return [
        GateCheck(
            name="parameters_changed",
            label="Parameters changed from baseline",
            passed=bool(fitted_fields),
            actual=len(fitted_fields),
            threshold=">= 1 fitted field",
            reason=(
                f"Calibrated {len(fitted_fields)} field(s): {', '.join(fitted_fields)}"
                if fitted_fields
                else "ReAnchor kept baseline defaults (all candidate fields skipped)"
            ),
        ),
        GateCheck(
            name="holdout_score_improved",
            label="Holdout score improved over baseline",
            passed=improved,
            actual=optimized_score,
            threshold=f"> {baseline_score:.4f}",
            reason=(
                f"Holdout score improved from {baseline_score:.4f} to {optimized_score:.4f}"
                if improved
                else f"Holdout score {optimized_score:.4f} did not exceed "
                f"baseline {baseline_score:.4f}"
            ),
        ),
    ]


def _memory_check(before: _Diagnosis, after: _Diagnosis) -> GateCheck:
    baseline, fitted = before.rates.get("fp_rate"), after.rates.get("fp_rate")
    passed = True
    threshold = "n/a"
    reason = "No holdout FP rate available; check waived"
    if baseline is not None and fitted is not None:
        passed = fitted <= baseline
        threshold = f"<= {baseline:.4f}"
        reason = (
            f"FP rate {fitted:.4f} <= baseline {baseline:.4f}"
            if passed
            else f"FP rate regressed from {baseline:.4f} to {fitted:.4f}"
        )
    return GateCheck(
        name="fp_rate_non_regression",
        label="False-positive rate did not regress",
        passed=passed,
        actual=fitted,
        threshold=threshold,
        reason=reason,
    )


def _skill_checks(before: _Diagnosis, after: _Diagnosis) -> list[GateCheck]:
    max_extra = before.rates.get("extra_activation_rate", 0.0) + 0.05
    extra = after.rates.get("extra_activation_rate")
    new_violations = sum(
        bool(set(candidate["forbidden_selected"]) - set(baseline["forbidden_selected"]))
        for baseline, candidate in zip(before.cases, after.cases, strict=True)
    )
    return [
        GateCheck(
            name="extra_skill_allowance",
            label="Extra skill activations within allowance",
            passed=extra is not None and extra <= max_extra + 1e-9,
            actual=extra,
            threshold=f"<= {max_extra:.1%}",
            reason="At most five percentage points above the uncalibrated router.",
        ),
        GateCheck(
            name="explicit_skill_exclusions",
            label="No new explicit exclusion violations",
            passed=bool(after.cases) and new_violations == 0,
            actual=new_violations,
            threshold="0 new violations",
            reason="Compare forbidden activations on each held-out request.",
        ),
    ]


def _case_deltas(before: _Diagnosis, after: _Diagnosis) -> dict[str, list[dict[str, Any]]]:
    """Pair both versions of the gate on every held-out case, with regressions first."""
    groups: dict[str, list[dict[str, Any]]] = {"regressed": [], "fixed": [], "unchanged": []}
    for old, new in zip(before.cases, after.cases, strict=True):
        delta = new["score"] - old["score"]
        if delta > 0 or (new["passed"] and not old["passed"]):
            outcome = "fixed"
        elif delta < 0 or (old["passed"] and not new["passed"]):
            outcome = "regressed"
        else:
            outcome = "unchanged"
        groups[outcome].append(
            {
                "case_id": old["case_id"],
                "lineage": old["lineage"],
                "input_preview": old["input_preview"],
                "expected": old["expected"],
                "baseline_pred": old["pred_label"],
                "baseline_prob": old.get("pred_prob"),
                "baseline_score": round(old["score"], 6),
                "candidate_pred": new["pred_label"],
                "candidate_prob": new.get("pred_prob"),
                "candidate_score": round(new["score"], 6),
                "delta": round(delta, 6),
                "outcome": outcome,
            }
        )
    combined = [case for group in groups.values() for case in group]
    return {
        "case_deltas": combined[:_MAX_CASE_DELTAS],
        "fixed_cases": groups["fixed"][:_MAX_CASE_DELTAS],
        "regressed_cases": groups["regressed"][:_MAX_CASE_DELTAS],
    }


def _pin_reminder(env_var: str, output_path: Path, decision_model: str) -> str:
    return (
        f"IMPORTANT: Chat serving ignores local gate files such as {output_path} ({env_var}). "
        "To serve this calibration, promote it in Optimization with a registered provider and "
        f"exact model snapshot (currently {decision_model!r}; do not keep floating "
        "'typesafe:jev-latest'). For offline CLI or acceptance checks, pin the same snapshot "
        "in FLEET_DECISION_MODEL."
    )


def _typesafe_catalog_entry(model: str, credential: RoleModelConfig | None) -> dict[str, str]:
    """Look up when TypeSafe released a model. A failed lookup must not fail the job."""
    key, url = (credential.api_key, credential.base_url) if credential else (None, None)
    api_key = key or os.environ.get("TYPESAFE_API_KEY")
    if not model.startswith("typesafe:") or not api_key:
        return {}
    model_id = model.removeprefix("typesafe:").strip()
    base_url = (url or "https://api.typesafe.ai/v1").rstrip("/").removesuffix("/models")
    try:
        response = httpx.get(
            f"{base_url}/models",
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=5.0,
        )
        response.raise_for_status()
        listed = llm.listed_models(response.json())
    except Exception as error:
        _LOG.debug("Skipping non-fatal TypeSafe model metadata lookup: %s", error)
        return {}
    entry = next((entry for entry in listed if entry.id == model_id), None)
    if entry is None:
        return {}
    released = {"release_date": entry.release_date} if entry.release_date else {}
    return released | {"catalog_id": model_id}


def _decision_model_metadata(
    decision_lm: dspy.BaseLM, credential: RoleModelConfig | None
) -> dict[str, str]:
    """Name the configured model, the one that answered, and its catalog entry."""
    metadata = {"configured_model": decision_lm.model}
    if decision_lm.history and (answered_by := decision_lm.history[-1].get("response_model")):
        metadata["resolved_model"] = answered_by
    return metadata | _typesafe_catalog_entry(decision_lm.model, credential)


def _resolved_reanchor_model(
    configured: str,
    metadata: Mapping[str, str],
    *,
    dialect: str | None = None,
    api_mode: ProviderApiMode = "auto",
) -> str:
    resolved = metadata.get("resolved_model", configured).strip()
    if dialect:
        return (
            llm.normalize_decision_model(resolved, dialect=dialect, api_mode=api_mode) or configured
        )
    if configured.startswith("typesafe:"):
        bare = resolved
        if bare.lower().startswith(("typesafe:", "typesafe/")):
            bare = bare[9:].strip()
        return f"typesafe:{bare}" if bare else configured
    if ":" not in resolved and "/" not in resolved:
        for separator in (":", "/"):
            if separator in configured:
                prefix, _ = configured.split(separator, 1)
                return f"{prefix}{separator}{resolved}"
    return resolved


def _save_gate(predictor: skills.SkillRouter | dspy.Predict, path: Path, model: str) -> None:
    if isinstance(predictor, skills.SkillRouter):
        write_json_atomic(path, predictor.calibration(model).model_dump())
    else:
        rlm.save_program(predictor, path)


def _skill_diagnostic(ex, pred, counts):
    expected, actual, forbidden = skill_sets(ex, pred)
    counts["required"] += len(expected)
    counts["found"] += len(expected & actual)
    counts["extra"] += bool(actual - expected)
    counts["exact"] += expected == actual
    counts["violations"] += bool(forbidden)
    return {
        "input_preview": ex.raw_task[:180],
        "expected": ", ".join(sorted(expected)) or "none",
        "pred_label": ", ".join(sorted(actual)) or "none",
        "forbidden_selected": sorted(forbidden),
        "score": float(skill_metric(ex, pred)),
        "passed": expected == actual,
    }


def _memory_diagnostic(ex, pred, counts):
    probability = decision_probability(pred.worth_saving)
    action, scope = decision_value(pred.action), decision_value(pred.scope)
    saved = bool(decision_value(pred.worth_saving)) and action != "skip"
    counts["positive"] += ex.worth_saving
    if ex.worth_saving and saved:
        counts["action"] += action == ex.action
        counts["scope"] += scope == ex.scope
    elif saved:
        counts["fp"] += 1
        counts["auto"] += probability is not None and probability >= _AUTO_APPROVE_THRESHOLD
    elif ex.worth_saving:
        counts["fn"] += 1

    score = float(memory_metric(ex, pred))
    return {
        "input_preview": ex.task[:180],
        "expected": f"{ex.action}:{ex.scope}" if ex.worth_saving else "skip",
        "pred_label": f"{action}:{scope}" if saved else "skip",
        "pred_prob": round(probability, 6) if probability is not None else None,
        "score": score,
        "passed": score >= 1.0,
    }


def _diagnose(predictor: dspy.Module, holdout: Sequence[dspy.Example]) -> _Diagnosis:
    counts: Counter[str] = Counter()
    routing = isinstance(predictor, skills.SkillRouter)
    diagnostic = _skill_diagnostic if routing else _memory_diagnostic
    cases = [
        {
            "case_id": f"holdout-{index}",
            "lineage": example_lineage(ex),
            **diagnostic(ex, predictor(**ex.inputs()), counts),
        }
        for index, ex in enumerate(holdout, 1)
    ]
    total = len(cases)
    if routing:
        required = counts["required"]
        return _Diagnosis(
            {
                "required_skill_recall": counts["found"] / required if required else 1.0,
                "extra_activation_rate": counts["extra"] / total,
                "exact_set_accuracy": counts["exact"] / total,
                "exclusion_violations": float(counts["violations"]),
            },
            cases,
        )
    positives = counts["positive"]
    return _Diagnosis(
        {
            "fp_rate": round(counts["fp"] / max(1, total - positives), 6),
            "fn_rate": round(counts["fn"] / max(1, positives), 6),
            "auto_approve_fp_count": float(counts["auto"]),
            "action_accuracy": round(counts["action"] / positives, 6) if positives else 1.0,
            "scope_accuracy": round(counts["scope"] / positives, 6) if positives else 1.0,
        },
        cases,
    )


def _tracked_metric(
    metric: Callable[..., float], progress: ProgressEmitter
) -> Callable[..., float]:
    if not progress.enabled:
        return metric
    lock = threading.Lock()
    calls = 0

    def tracked(gold: dspy.Example, pred: Any, trace: Any = None) -> float:
        nonlocal calls
        score = float(metric(gold, pred, trace))
        with lock:
            calls += 1
            completed = calls
        if completed == 1 or completed % 10 == 0:
            progress.emit(
                "reanchor_cv",
                "Calibrating decision thresholds via ReAnchor CV",
                completed=completed,
            )
        return score

    return tracked


def _fit(run: WorkerRun, gate: _Gate, decision_lm: dspy.BaseLM) -> _Fit:
    spec, progress = run.spec, run.progress
    progress.emit(
        "reanchor_cv",
        "Calibrating decision thresholds via ReAnchor CV",
        message=f"train={len(gate.trainset)} holdout={len(gate.holdout)}",
    )
    reanchor = ReAnchor(
        _tracked_metric(gate.metric, progress),
        num_threads=spec.num_threads,
        log_dir=spec.log_dir,
    )
    with dspy.context(lm=decision_lm):
        compiled = reanchor.compile(gate.predictor, trainset=gate.trainset, valset=gate.holdout)
        report = dict(reanchor.report)
        if not gate.holdout:
            return _Fit(compiled, report, _Diagnosis({}, []), _Diagnosis({}, []))
        progress.emit(
            "holdout_eval",
            "Evaluating holdout diagnostics",
            baseline_score=report["val_score_before"],
            best_score=report["val_score"],
        )
        return _Fit(
            compiled,
            report,
            before=_diagnose(gate.predictor, gate.holdout),
            after=_diagnose(compiled, gate.holdout),
        )


def _calibrate(
    run: WorkerRun, gate: _Gate, decision_lm: dspy.BaseLM, mlflow_run_id: str | None
) -> Outcome:
    """Fit the gate, compare it with the original on held-out cases, and save it if it won."""
    spec, output_path = run.spec, run.output_path
    fit = _fit(run, gate, decision_lm)
    baseline_score, optimized_score = fit.scores
    parameters = _gate_parameters(fit.predictor)
    diffs = _parameter_diffs(_gate_parameters(gate.predictor), parameters)
    if spec.target == "skills":
        fitted_fields = [diff["gate"] for diff in diffs if diff["delta"]]
        target_checks = _skill_checks(fit.before, fit.after)
    else:
        fitted_fields = [row["field"] for row in fit.report["fitted"] if "value" in row]
        target_checks = [_memory_check(fit.before, fit.after)]
    checks = [*_calibration_checks(fitted_fields, baseline_score, optimized_score), *target_checks]
    eligible = all(check.passed for check in checks)
    saved = eligible or spec.force
    run.progress.emit(
        "saving_artifact",
        "Verifying ReAnchor save gate",
        baseline_score=baseline_score,
        best_score=optimized_score,
        message="Saved" if saved else "Discarded by save gate",
    )

    credential = run.role_models.get("decision_lm")
    metadata = _decision_model_metadata(decision_lm, credential)
    snapshot = _resolved_reanchor_model(
        decision_lm.model,
        metadata,
        dialect=credential.dialect if credential else None,
        api_mode=credential.api_mode if credential else "auto",
    )
    if saved:
        _save_gate(fit.predictor, output_path, snapshot)

    before, after = fit.before.rates, fit.after.rates
    report = fit.report | {
        "target": spec.target,
        "eligible": eligible,
        "gate_checks": [asdict(check) for check in checks],
        "fitted_changed": bool(fitted_fields),
        "fitted_fields": fitted_fields,
        "fitted_parameters": parameters,
        "parameter_diffs": diffs,
        "fp_rate_before": before.get("fp_rate"),
        "fp_rate_after": after.get("fp_rate"),
        "diagnostics_before": before,
        "diagnostics_after": after,
        **_case_deltas(fit.before, fit.after),
        "models": {"decision_lm": run.route("decision_lm", decision_lm.model)},
        "decision_model_metadata": metadata,
        "resolved_decision_model": snapshot,
        "mlflow_run_id": mlflow_run_id,
        "mlflow_experiment": run.settings.mlflow_experiment if mlflow_run_id else None,
        "saved": saved,
        "force": spec.force,
    }
    if "auto_approve_fp_count" in after:
        report["auto_approve_fp_count_before"] = before["auto_approve_fp_count"]
        report["auto_approve_fp_count_after"] = after["auto_approve_fp_count"]
    sizes = {"train_size": len(gate.trainset), "holdout_size": len(gate.holdout)}
    answered_by = {
        "decision_model_resolved": metadata.get("resolved_model"),
        "decision_model_release_date": metadata.get("release_date"),
    }
    return Outcome(
        OptimizationResult(
            target=spec.target,
            output_path=output_path,
            saved=saved,
            baseline_score=baseline_score,
            optimized_score=optimized_score,
            **sizes,
            reminder=_pin_reminder(gate.env_var, output_path, snapshot),
            mlflow_run_id=mlflow_run_id,
            report=report,
        ),
        params={
            "target": spec.target,
            "decision_model": decision_lm.model,
            **sizes,
            "fitted_fields": ",".join(fitted_fields),
            "force": spec.force,
            **{name: value for name, value in answered_by.items() if value},
        },
        metrics={
            "saved": float(saved),
            "eligible": float(eligible),
            "baseline_score": baseline_score,
            "optimized_score": optimized_score,
            **{f"{name}_before": value for name, value in before.items()},
            **{f"{name}_after": value for name, value in after.items()},
        },
        message="Artifact saved" if saved else "Discarded by save gate",
    )


def optimize_reanchor(run: WorkerRun) -> OptimizationResult:
    """Calibrate one gate with native ReAnchor against the exact model that will serve it."""
    run.progress.emit("loading_dataset", f"Loading labeled {run.spec.target} dataset")
    gate = _load_gate(run)
    credential = run.role_models.get("decision_lm")
    decision_lm = llm.role_lm(credential) if credential else dspy.LM(run.settings.decision_model)
    return run_tracked(run, partial(_calibrate, run, gate, decision_lm))
