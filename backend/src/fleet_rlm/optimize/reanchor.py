"""ReAnchor calibration for the skill selector and memory gate."""

import logging
import os
import threading
from collections import Counter
from collections.abc import Mapping, Sequence
from functools import partial
from pathlib import Path
from typing import Any, Literal

import dspy
import httpx
import mlflow
import mlflow.dspy
from dspy.experimental import ReAnchor

from .. import (
    llm_registry,
    opt_datasets,
    rlm,
    skills,
)
from .. import memory as memories_api
from ..config import Settings
from ..eval_metrics import (
    decision_probability,
    decision_value,
    memory_metric,
    skill_metric,
    skill_sets,
)
from ..llm_registry import RoleModelConfig
from ..opt_datasets import (
    example_lineage,
)
from ..opt_spec import (
    RoleName,
)
from .common import (
    DEFAULT_OUTPUTS,
    OptimizationResult,
    _active_mlflow_run_id,
    _mlflow_tracking,
    _ProgressEmitter,
    _role_provenance,
    _write_json_atomic,
    _write_report_artifact,
    guard_database_url,
)
from .datasets import load_memory_dataset, load_skills_dataset

_LOG = logging.getLogger(__name__)

_AUTO_APPROVE_THRESHOLD = 0.90
_MAX_CASE_DELTAS = 50


def _extract_reanchor_parameters(predictor: Any) -> dict[str, Any]:
    if isinstance(predictor, skills.SkillRouter):
        return predictor.threshold_parameters()
    fields = getattr(predictor, "fields", None)
    if not isinstance(fields, Mapping):
        return {}
    extracted: dict[str, Any] = {}
    for field_name, cfg in fields.items():
        if not isinstance(cfg, Mapping):
            continue
        item: dict[str, Any] = {}
        if "threshold" in cfg and isinstance(cfg["threshold"], (int, float)):
            item["threshold"] = float(cfg["threshold"])
        if "weights" in cfg and isinstance(cfg["weights"], Mapping):
            item["weights"] = {
                str(option): float(weight)
                for option, weight in cfg["weights"].items()
                if isinstance(weight, (int, float)) and not isinstance(weight, bool)
            }
        if "cuts" in cfg and isinstance(cfg["cuts"], Sequence) and not isinstance(cfg["cuts"], str):
            item["cuts"] = [
                float(cut)
                for cut in cfg["cuts"]
                if isinstance(cut, (int, float)) and not isinstance(cut, bool)
            ]
        if item:
            extracted[str(field_name)] = item
    return extracted


def _build_reanchor_parameter_diffs(
    baseline_params: Mapping[str, Any],
    fitted_params: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Compare normalized gate parameters against the native defaults."""
    diffs = []

    def record(gate: str, parameter: str, before: float, after: float) -> None:
        diffs.append(
            {
                "gate": gate,
                "parameter": parameter,
                "baseline": round(before, 6),
                "fitted": round(after, 6),
                "delta": round(after - before, 6),
            }
        )

    for gate in sorted(baseline_params.keys() | fitted_params.keys()):
        base = baseline_params.get(gate, {})
        fitted = fitted_params.get(gate, {})
        if "threshold" in base or "threshold" in fitted:
            threshold = base.get("threshold", 0.5)
            record(gate, "threshold", threshold, fitted.get("threshold", threshold))
        defaults = base.get("weights", {})
        weights = fitted.get("weights", {})
        for option in sorted(defaults.keys() | weights.keys()):
            weight = defaults.get(option, 1.0)
            record(gate, f"weight:{option}", weight, weights.get(option, weight))
    return diffs


def _build_reanchor_gate_checks(
    *,
    fitted_changed: bool,
    fitted_fields: Sequence[str],
    baseline_score: float | None,
    optimized_score: float | None,
) -> list[dict[str, Any]]:
    score_improved = False
    if baseline_score is None or optimized_score is None:
        score_reason = "Missing baseline or candidate holdout score"
    elif optimized_score > baseline_score:
        score_improved = True
        score_reason = f"Holdout score improved from {baseline_score:.4f} to {optimized_score:.4f}"
    else:
        score_reason = (
            f"Holdout score {optimized_score:.4f} did not exceed baseline {baseline_score:.4f}"
        )

    return [
        {
            "name": "parameters_changed",
            "label": "Parameters changed from baseline",
            "passed": bool(fitted_changed),
            "actual": len(fitted_fields),
            "threshold": ">= 1 fitted field",
            "reason": (
                f"Calibrated {len(fitted_fields)} field(s): {', '.join(fitted_fields)}"
                if fitted_changed
                else "ReAnchor kept baseline defaults (all candidate fields skipped)"
            ),
        },
        {
            "name": "holdout_score_improved",
            "label": "Holdout score improved over baseline",
            "passed": score_improved,
            "actual": optimized_score,
            "threshold": f"> {baseline_score:.4f}" if baseline_score is not None else "> baseline",
            "reason": score_reason,
        },
    ]


def _memory_false_positive_check(
    before: float | None, after: float | None, *, has_holdout: bool
) -> dict[str, Any]:
    passed = True
    threshold = "n/a"
    reason = "No holdout FP rate available; check waived"
    if has_holdout and before is not None and after is not None:
        passed = after <= before
        threshold = f"<= {before:.4f}"
        reason = (
            f"FP rate {after:.4f} <= baseline {before:.4f}"
            if passed
            else f"FP rate regressed from {before:.4f} to {after:.4f}"
        )
    return {
        "name": "fp_rate_non_regression",
        "label": "False-positive rate did not regress",
        "passed": passed,
        "actual": after,
        "threshold": threshold,
        "reason": reason,
    }


def _build_reanchor_case_deltas(
    before_records: Sequence[Mapping[str, Any]],
    after_records: Sequence[Mapping[str, Any]],
    *,
    limit: int = _MAX_CASE_DELTAS,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Pair baseline vs candidate ReAnchor holdout evaluations into bounded delta lists."""
    groups: dict[str, list[dict[str, Any]]] = {"regressed": [], "fixed": [], "unchanged": []}
    for before, after in zip(before_records, after_records, strict=False):
        b_score = float(before.get("score", 0.0))
        a_score = float(after.get("score", 0.0))
        b_passed = bool(before.get("passed", False))
        a_passed = bool(after.get("passed", False))
        if a_score > b_score or (not b_passed and a_passed):
            outcome: Literal["fixed", "regressed", "unchanged"] = "fixed"
        elif a_score < b_score or (b_passed and not a_passed):
            outcome = "regressed"
        else:
            outcome = "unchanged"
        row = {
            "case_id": before.get("case_id"),
            "lineage": before.get("lineage"),
            "input_preview": before.get("input_preview", ""),
            "expected": before.get("expected"),
            "baseline_pred": before.get("pred_label"),
            "baseline_prob": before.get("pred_prob"),
            "baseline_score": round(b_score, 6),
            "candidate_pred": after.get("pred_label"),
            "candidate_prob": after.get("pred_prob"),
            "candidate_score": round(a_score, 6),
            "delta": round(a_score - b_score, 6),
            "outcome": outcome,
        }
        groups[outcome].append(row)
    combined = [case for group in groups.values() for case in group]
    return combined[:limit], groups["fixed"][:limit], groups["regressed"][:limit]


def _pin_reminder(env_var: str, output_path: Path, decision_model: str) -> str:
    return (
        f"IMPORTANT: Chat serving ignores local gate files such as {output_path} ({env_var}). "
        "To serve this calibration, promote it in Optimization with a registered provider and "
        f"exact model snapshot (currently {decision_model!r}; do not keep floating "
        "'typesafe:jev-latest'). For offline CLI or acceptance checks, pin the same snapshot "
        "in FLEET_DECISION_MODEL."
    )


def _reanchor_fitted_changed(report: Mapping[str, Any]) -> tuple[bool, list[str]]:
    fitted = report.get("fitted")
    if isinstance(fitted, list):
        accepted = [
            row
            for row in fitted
            if isinstance(row, Mapping) and "skipped" not in row and "value" in row
        ]
        fields = [str(row.get("field", "")) for row in accepted if row.get("field")]
        return bool(accepted), fields
    if isinstance(fitted, Mapping):
        fields = [
            str(key)
            for key, value in fitted.items()
            if value and not (isinstance(value, Mapping) and value.get("skipped"))
        ]
        return bool(fields), fields
    return False, []


def _fetch_jev_metadata(
    decision_model: str,
    decision_lm: Any,
    *,
    api_key: str | None = None,
    base_url: str | None = None,
) -> dict[str, Any]:
    metadata: dict[str, Any] = {"configured_model": decision_model}
    history = getattr(decision_lm, "history", None)
    if isinstance(history, list) and history:
        last = history[-1]
        if isinstance(last, Mapping):
            response = last.get("response")
            resolved = (
                response.get("model")
                if isinstance(response, Mapping)
                else getattr(response, "model", None)
            )
            if isinstance(resolved, str) and resolved.strip():
                metadata["resolved_model"] = resolved.strip()

    resolved_key = api_key or os.environ.get("TYPESAFE_API_KEY")
    if (
        not decision_model.startswith("typesafe:")
        or not resolved_key
        or not isinstance(decision_lm, dspy.BaseLM)
    ):
        return metadata

    requested_id = decision_model.removeprefix("typesafe:").strip()
    models_url = "https://api.typesafe.ai/v1/models"
    if base_url and base_url.strip():
        trimmed = base_url.strip().rstrip("/")
        models_url = trimmed if trimmed.endswith("/models") else f"{trimmed}/models"
    try:
        response = httpx.get(
            models_url,
            headers={"Authorization": f"Bearer {resolved_key}"},
            timeout=5.0,
        )
        response.raise_for_status()
        payload = response.json()
        models = payload.get("data") if isinstance(payload, Mapping) else None
        if isinstance(models, list):
            for entry in models:
                if isinstance(entry, Mapping) and entry.get("id") == requested_id:
                    if "release_date" in entry:
                        metadata["release_date"] = str(entry["release_date"])
                    if "id" in entry:
                        metadata["catalog_id"] = str(entry["id"])
                    break
    except Exception as error:
        _LOG.debug("Skipping non-fatal TypeSafe model metadata lookup: %s", error)
    return metadata


def _resolved_reanchor_model(
    configured: str,
    metadata: Mapping[str, Any],
    *,
    dialect: str | None = None,
    api_mode: llm_registry.ProviderApiMode = "auto",
) -> str:
    resolved = str(metadata.get("resolved_model") or configured).strip()
    if dialect:
        return (
            llm_registry.normalize_decision_model(resolved, dialect=dialect, api_mode=api_mode)
            or configured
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


def _save_reanchor(predictor: dspy.Module, path: Path, model: str) -> None:
    if isinstance(predictor, skills.SkillRouter):
        _write_json_atomic(path, predictor.calibration(model).model_dump())
    else:
        rlm.save_program(predictor, path)


def _reanchor_scores(
    report: Mapping[str, Any], *, use_holdout: bool
) -> tuple[float | None, float | None]:
    prefix = "val" if use_holdout else "train"
    before = report.get(f"{prefix}_score_before")
    after = report.get(f"{prefix}_score")
    return (
        float(before) if isinstance(before, (int, float)) else None,
        float(after) if isinstance(after, (int, float)) else None,
    )


def _skill_calibration_gates(
    before: dict[str, float],
    after: dict[str, float],
    before_records: list[dict[str, Any]],
    after_records: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    max_extra = before.get("extra_activation_rate", 0.0) + 0.05
    extra = after.get("extra_activation_rate")
    new_violations = sum(
        bool(set(candidate["forbidden_selected"]) - set(baseline["forbidden_selected"]))
        for baseline, candidate in zip(before_records, after_records, strict=True)
    )
    return [
        {
            "name": "extra_skill_allowance",
            "label": "Extra skill activations within allowance",
            "passed": extra is not None and extra <= max_extra + 1e-9,
            "actual": extra,
            "threshold": f"<= {max_extra:.1%}",
            "reason": "At most five percentage points above the uncalibrated router.",
        },
        {
            "name": "explicit_skill_exclusions",
            "label": "No new explicit exclusion violations",
            "passed": bool(after_records) and new_violations == 0,
            "actual": new_violations,
            "threshold": "0 new violations",
            "reason": "Compare forbidden activations on each held-out request.",
        },
    ]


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
    expected = bool(getattr(ex, "worth_saving", False))
    action = getattr(ex, "action", None)
    scope = getattr(ex, "scope", None)
    worth = getattr(pred, "worth_saving", False)
    probability = decision_probability(worth)
    pred_action = decision_value(getattr(pred, "action", None))
    pred_scope = decision_value(getattr(pred, "scope", None))
    saved = bool(decision_value(worth)) and pred_action != "skip"
    counts["positive"] += expected
    if expected and saved:
        counts["action"] += pred_action == action
        counts["scope"] += pred_scope == scope
    elif saved:
        counts["fp"] += 1
        counts["auto"] += probability is not None and probability >= _AUTO_APPROVE_THRESHOLD
    elif expected:
        counts["fn"] += 1

    score = float(memory_metric(ex, pred))
    return {
        "input_preview": str(getattr(ex, "task", "") or "")[:180],
        "expected": f"{action or 'insert'}:{scope or 'session'}" if expected else "skip",
        "pred_label": f"{pred_action}:{pred_scope}" if saved else "skip",
        "pred_prob": round(probability, 6) if probability is not None else None,
        "score": score,
        "passed": score >= 1.0,
    }


def _diagnose(target, predictor, holdout):
    counts: Counter[str] = Counter()
    diagnostic = _skill_diagnostic if target == "skills" else _memory_diagnostic
    records = [
        {
            "case_id": str(getattr(ex, "case_id", None) or f"holdout-{index}"),
            "lineage": example_lineage(ex),
            **diagnostic(ex, predictor(**ex.inputs()), counts),
        }
        for index, ex in enumerate(holdout, 1)
    ]
    total = len(records)
    if target == "skills":
        required = counts["required"]
        return {
            "required_skill_recall": counts["found"] / required if required else 1.0,
            "extra_activation_rate": counts["extra"] / total,
            "exact_set_accuracy": counts["exact"] / total,
            "exclusion_violations": float(counts["violations"]),
        }, records
    positives = counts["positive"]
    return {
        "fp_rate": round(counts["fp"] / max(1, total - positives), 6),
        "fn_rate": round(counts["fn"] / max(1, positives), 6),
        "auto_approve_fp_count": float(counts["auto"]),
        "action_accuracy": round(counts["action"] / positives, 6) if positives else 1.0,
        "scope_accuracy": round(counts["scope"] / positives, 6) if positives else 1.0,
    }, records


def _skill_calibration_inputs(settings: Settings, dataset: Path):
    registry = skills.SkillRegistry.discover(settings)
    if not registry.skills:
        raise ValueError(f"No skills found in {settings.skills_dir}")
    available = registry.available_skills(settings)
    if not available:
        raise ValueError(f"No available skills in {settings.skills_dir} under current settings")
    examples = load_skills_dataset(dataset, registry, settings=settings)
    return examples, skills.build_skill_selector(available)


def _calibration_data(settings, target, dataset, train_ratio, seed):
    if target == "skills":
        examples, predictor = _skill_calibration_inputs(settings, dataset)
        metric, env_var = skill_metric, "FLEET_SKILL_SELECTOR_PATH"
    else:
        examples, predictor = load_memory_dataset(dataset), dspy.Predict(memories_api.MemoryGate)
        metric, env_var = memory_metric, "FLEET_MEMORY_GATE_PATH"
    if not examples:
        raise ValueError(f"No {target} examples found in {dataset}")

    def stratify(ex: dspy.Example) -> Any:
        if target == "skills":
            return (bool(getattr(ex, "needs_skill", True)), getattr(ex, "expected_skill", None))
        return (
            bool(getattr(ex, "worth_saving", False)),
            getattr(ex, "action", None),
            getattr(ex, "scope", None),
        )

    if len(examples) >= 2:
        trainset, holdout = opt_datasets.split_examples(
            examples, train_ratio=train_ratio, seed=seed, stratify_key=stratify
        )
    else:
        trainset, holdout = list(examples), None

    return predictor, metric, env_var, trainset, holdout


def _calibration_metric(metric, progress):
    if not progress.enabled:
        return metric
    reanchor_lock = threading.Lock()
    reanchor_calls = 0

    def tracked_metric(gold: dspy.Example, pred: Any, trace: Any = None) -> float:
        nonlocal reanchor_calls
        score = float(metric(gold, pred, trace))
        with reanchor_lock:
            reanchor_calls += 1
            calls = reanchor_calls
        if calls == 1 or calls % 10 == 0:
            progress.emit(
                "reanchor_cv",
                "Calibrating decision thresholds via ReAnchor CV",
                completed=calls,
                total=None,
            )
        return score

    return tracked_metric


def _run_reanchor(
    settings: Settings,
    *,
    database_url: str | None = None,
    target: Literal["skills", "memory"],
    dataset: Path,
    output_path: Path | None = None,
    train_ratio: float = 0.7,
    seed: int = 0,
    num_threads: int | None = None,
    allow_direct: bool = False,
    log_dir: Path | None = None,
    require_cache: bool = True,
    force: bool = False,
    progress: _ProgressEmitter | None = None,
    role_models: Mapping[RoleName, RoleModelConfig] | None = None,
) -> OptimizationResult:
    output_path = output_path or DEFAULT_OUTPUTS[target]
    extra_secrets = llm_registry.optimizer_secrets(settings, database_url, role_models)
    progress = progress or _ProgressEmitter(None)
    progress.add_secrets(extra_secrets)
    guard_database_url(database_url, settings, allow_direct=allow_direct)

    progress.emit("loading_dataset", f"Loading labeled {target} dataset")
    predictor, metric, env_var, trainset, holdout = _calibration_data(
        settings, target, dataset, train_ratio, seed
    )

    decision_spec = (role_models or {}).get("decision_lm")
    decision_lm = (
        llm_registry.role_lm(decision_spec) if decision_spec else dspy.LM(settings.decision_model)
    )
    effective_decision_model = getattr(decision_lm, "model", settings.decision_model)
    decision_prov = _role_provenance(effective_decision_model, decision_spec, extra_secrets)

    mlflow_run_id: str | None = None
    with (
        _mlflow_tracking(settings, target) as mlflow_active,
        dspy.context(lm=decision_lm),
    ):
        mlflow_run_id = _active_mlflow_run_id()
        baseline_parameters = _extract_reanchor_parameters(predictor)
        if progress.enabled:
            progress.emit(
                "reanchor_cv",
                "Calibrating decision thresholds via ReAnchor CV",
                message=f"train={len(trainset)} holdout={len(holdout) if holdout else 0}",
            )
        reanchor = ReAnchor(
            _calibration_metric(metric, progress),
            num_threads=num_threads,
            log_dir=log_dir,
            require_cache=require_cache,
        )
        compiled = reanchor.compile(predictor, trainset=trainset, valset=holdout)
        report = dict(reanchor.report)

        baseline_score_num, optimized_score_num = _reanchor_scores(
            report, use_holdout=bool(holdout)
        )

        fitted_changed, fitted_fields = _reanchor_fitted_changed(report)
        fitted_parameters = _extract_reanchor_parameters(compiled)
        parameter_diffs = _build_reanchor_parameter_diffs(baseline_parameters, fitted_parameters)
        if target == "skills":
            fitted_fields = [item["gate"] for item in parameter_diffs if item["delta"]]
            fitted_changed = bool(fitted_fields)

        if holdout and isinstance(decision_lm, dspy.BaseLM):
            progress.emit(
                "holdout_eval",
                "Evaluating holdout diagnostics",
                baseline_score=baseline_score_num,
                best_score=optimized_score_num,
            )
            diag_before, before_records = _diagnose(target, predictor, holdout)
            diag_after, after_records = _diagnose(target, compiled, holdout)
        else:
            diag_before, before_records = {}, []
            diag_after, after_records = {}, []
        case_deltas, fixed_cases, regressed_cases = _build_reanchor_case_deltas(
            before_records, after_records
        )

        fp_rate_before: float | None = diag_before.get(
            "fp_rate",
            float(report["fp_rate_before"]) if "fp_rate_before" in report else None,
        )
        fp_rate_after: float | None = diag_after.get(
            "fp_rate",
            float(report["fp_rate_after"]) if "fp_rate_after" in report else None,
        )
        gate_checks = _build_reanchor_gate_checks(
            fitted_changed=fitted_changed,
            fitted_fields=fitted_fields,
            baseline_score=baseline_score_num,
            optimized_score=optimized_score_num,
        )
        if target == "skills":
            gate_checks.extend(
                _skill_calibration_gates(diag_before, diag_after, before_records, after_records)
            )
        else:
            gate_checks.append(
                _memory_false_positive_check(
                    fp_rate_before, fp_rate_after, has_holdout=bool(holdout)
                )
            )
        eligible = all(check["passed"] for check in gate_checks)
        saved = bool(eligible or force)
        progress.emit(
            "saving_artifact",
            "Verifying ReAnchor save gate",
            baseline_score=baseline_score_num,
            best_score=optimized_score_num,
            message="Saved" if saved else "Discarded by save gate",
        )
        jev_metadata = _fetch_jev_metadata(
            effective_decision_model,
            decision_lm,
            api_key=decision_spec.api_key if decision_spec is not None else None,
            base_url=decision_spec.base_url if decision_spec is not None else None,
        )
        resolved_decision_model = _resolved_reanchor_model(
            effective_decision_model,
            jev_metadata,
            dialect=decision_spec.dialect if decision_spec is not None else None,
            api_mode=decision_spec.api_mode if decision_spec is not None else "auto",
        )
        if saved:
            _save_reanchor(compiled, output_path, resolved_decision_model)
        report.update(
            {
                "target": target,
                "eligible": eligible,
                "gate_checks": gate_checks,
                "fitted_changed": fitted_changed,
                "fitted_fields": fitted_fields,
                "fitted_parameters": fitted_parameters,
                "parameter_diffs": parameter_diffs,
                "fp_rate_before": fp_rate_before,
                "fp_rate_after": fp_rate_after,
                "diagnostics_before": diag_before,
                "diagnostics_after": diag_after,
                "case_deltas": case_deltas,
                "fixed_cases": fixed_cases,
                "regressed_cases": regressed_cases,
                "models": {"decision_lm": decision_prov},
                "decision_model_metadata": jev_metadata,
                "resolved_decision_model": resolved_decision_model,
                "mlflow_run_id": mlflow_run_id,
                "mlflow_experiment": settings.mlflow_experiment if mlflow_active else None,
                "saved": saved,
                "force": force,
            }
        )
        if "auto_approve_fp_count" in diag_after:
            report["auto_approve_fp_count_before"] = diag_before.get("auto_approve_fp_count", 0.0)
            report["auto_approve_fp_count_after"] = diag_after["auto_approve_fp_count"]

        _write_report_artifact(report, log_dir=log_dir, mlflow_active=mlflow_active)

        if mlflow_active:
            params: dict[str, Any] = {
                "target": target,
                "decision_model": effective_decision_model,
                "train_size": len(trainset),
                "holdout_size": len(holdout) if holdout else 0,
                "fitted_fields": ",".join(fitted_fields),
                "force": force,
            }
            if "resolved_model" in jev_metadata:
                params["decision_model_resolved"] = jev_metadata["resolved_model"]
            if "release_date" in jev_metadata:
                params["decision_model_release_date"] = jev_metadata["release_date"]
            mlflow.log_params(params)

            metrics = {
                "saved": float(saved),
                "eligible": float(eligible),
                "baseline_score": baseline_score_num,
                "optimized_score": optimized_score_num,
                "fp_rate_before": fp_rate_before,
                "fp_rate_after": fp_rate_after,
            }
            for arm, diagnostics in (("before", diag_before), ("after", diag_after)):
                metrics.update({f"{key}_{arm}": value for key, value in diagnostics.items()})
            mlflow.log_metrics({key: value for key, value in metrics.items() if value is not None})
            if saved:
                mlflow.log_artifact(str(output_path))

    progress.emit(
        "completed",
        "Optimization complete",
        status="completed",
        baseline_score=baseline_score_num,
        best_score=optimized_score_num,
        message="Artifact saved" if saved else "Discarded by save gate",
    )

    return OptimizationResult(
        target=target,
        output_path=output_path,
        saved=saved,
        baseline_score=baseline_score_num,
        optimized_score=optimized_score_num,
        train_size=len(trainset),
        holdout_size=len(holdout) if holdout else 0,
        reminder=_pin_reminder(env_var, output_path, resolved_decision_model),
        mlflow_run_id=mlflow_run_id,
        report=report,
    )


optimize_skills = partial(_run_reanchor, target="skills")
optimize_memory = partial(_run_reanchor, target="memory")
