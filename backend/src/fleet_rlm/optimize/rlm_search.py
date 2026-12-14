"""GEPA search and holdout comparison for the RLM program."""

import asyncio
import hashlib
import json
import logging
import threading
from collections.abc import Mapping
from functools import partial
from importlib.metadata import version
from pathlib import Path
from typing import Any, Literal

import dspy
import mlflow
import mlflow.dspy

from .. import eval_metrics, eval_qualification, llm_registry, opt_datasets, rlm
from ..config import ARTIFACT_LIMITS, RLM_LIMITS, Settings
from ..eval_metrics import has_verified_ground_truth, rlm_metric
from ..eval_qualification import (
    HoldoutEvidence,
    rlm_case_report,
    rlm_gate_checks,
    summarize_families,
    summarize_holdout,
)
from ..llm_registry import RoleModelConfig
from ..opt_datasets import example_lineage
from ..opt_spec import ProgramKind, RlmIncumbent, RoleName, canonical_json_sha256, snapshot
from .common import (
    DEFAULT_HOLDOUT_REPEATS,
    DEFAULT_MAX_METRIC_CALLS,
    DEFAULT_OUTPUTS,
    OptimizationResult,
    _active_mlflow_run_id,
    _mlflow_tracking,
    _ProgressEmitter,
    _role_provenance,
    _write_report_artifact,
    guard_database_url,
)
from .datasets import HISTORICAL_SKIP_REASONS, load_rlm_dataset, load_rlm_examples_from_db
from .offline import (
    _evaluate_arm,
    _OfflineWorkspaceProgram,
    _rlm_execution_context,
    _scheduled_call,
)
from .rlm_cases import (
    RlmExperiment,
    _build_case_specs,
    _dataset_provenance,
    _program_changed,
    _repeat_holdout_examples,
    _with_case_id_inputs,
)
from .rlm_gepa import (
    _bind_gepa_log_dir,
    _build_instruction_diffs,
    _compile_rlm_candidate,
    _extract_gepa_candidate_history,
    _extract_predictor_instructions,
    _GepaProgress,
    _save_candidate,
)

_LOG = logging.getLogger(__name__)


_PACKAGE = Path(__file__).resolve().parents[1]


def _finish_rlm_baseline(
    baseline: HoldoutEvidence,
    *,
    models: dict[str, dspy.BaseLM],
    splits: Mapping[str, list[dspy.Example]],
    report: dict[str, Any],
    target_path: Path,
    log_dir: Path | None,
    mlflow_active: bool,
    progress: _ProgressEmitter,
) -> OptimizationResult:
    families = summarize_families(baseline.rows)
    score = baseline.score if baseline.complete else None
    report.update(
        saved=False,
        eligible=False,
        model_usage={role: _reported_model_usage(lm) for role, lm in models.items()},
        baseline_cases=baseline.rows,
        baseline_evidence={"complete": baseline.complete, "issues": baseline.issues},
        baseline_families=families,
    )
    _write_report_artifact(report, log_dir=log_dir, mlflow_active=mlflow_active)
    if mlflow_active:
        mlflow.log_params(
            {"target": "rlm", "evaluation_mode": "baseline", "evaluation_split": "development"}
        )
        metrics = {
            f"{family}.{name}": value
            for family, summary in families.items()
            for name, value in summary.items()
            if isinstance(value, (int, float))
        }
        if score is not None:
            metrics["baseline_development_score"] = score
        mlflow.log_metrics(metrics)
    progress.emit(
        "completed",
        "Incumbent evaluation complete",
        status="completed",
        baseline_score=score,
    )
    return OptimizationResult(
        target="rlm",
        output_path=target_path,
        saved=False,
        baseline_score=score,
        optimized_score=None,
        train_size=len(splits["train"]),
        val_size=len(splits["val"]),
        holdout_size=len(splits["holdout"]),
        mlflow_run_id=report["mlflow_run_id"],
        report=report,
    )


def _reported_model_usage(lm: dspy.BaseLM) -> dict[str, int | float | None]:
    history = getattr(lm, "history", ())
    usage = [entry["usage"] for entry in history if entry.get("usage")]
    costs = [entry["cost"] for entry in history if entry.get("cost") is not None]
    return {
        "calls_in_history": len(history),
        "input_tokens": sum(item.get("prompt_tokens") or 0 for item in usage),
        "output_tokens": sum(item.get("completion_tokens") or 0 for item in usage),
        "reported_cost_usd": sum(costs) if costs else None,
    }


def _bind_frozen_search(
    experiment: RlmExperiment,
    provenance: dict[str, Any],
    splits: dict[str, list[dspy.Example]],
    case_specs_by_id: dict[str, opt_datasets.CaseSpec],
    *,
    dataset: Path | None,
    incumbent: RlmIncumbent | None,
    model_roles: dict[str, Any],
    holdout_repeats: int,
    disable_cache: bool,
    verified_ground_truth: bool,
    compared_candidate_sha256: str | None,
) -> None:
    """Bind the same development inputs and runtime before opening either evaluation arm."""
    if experiment.mode != "search" and not experiment.search_report:
        return
    if dataset is None or incumbent is None:
        raise ValueError("Frozen search requires an explicit dataset and incumbent")
    development = {k: splits[k] for k in ("train", "val")}
    dev_cases = [*splits["train"], *splits["val"]]
    dev_specs = case_specs_by_id
    if experiment.mode == "compare":
        dev_specs, _ = _build_case_specs(dev_cases, freeze_fixtures=True)
    search = json.loads(experiment.search_report.read_bytes()) if experiment.search_report else None
    objective = experiment.objective_version
    if search is not None:
        objective = search.get("provenance", {}).get("gepa_objective")
        if objective not in ("strict-v1", "graded-v1"):
            raise ValueError("Unsupported search objective")
    provenance["gepa_objective"] = objective
    binding = {
        "gepa_objective": objective,
        "dataset_file": hashlib.sha256(dataset.read_bytes()).hexdigest(),
        "development": _dataset_provenance(dev_cases, development, dev_specs),
        "incumbent": incumbent.identity.model_dump(mode="json"),
        "models": model_roles,
        "holdout_repeats": holdout_repeats,
        "disable_cache": disable_cache,
        **{
            k: provenance[k]
            for k in (
                "execution",
                "runtime_sha256",
                "metric_sha256",
                "qualification_sha256",
                "dspy_version",
                "gepa_version",
                "daytona_version",
            )
        },
    }
    provenance["search_binding"] = canonical_json_sha256(binding)
    if search is not None:
        eval_qualification.verify_frozen_search(
            search,
            candidate_sha256=compared_candidate_sha256,
            provenance=provenance,
            incumbent=incumbent.identity.model_dump(mode="json"),
            models=model_roles,
        )
        provenance["search_run_id"] = search.get("mlflow_run_id")
        if experiment.mode == "qualify":
            eval_qualification.verify_independence(
                splits, provenance, verified_ground_truth, search
            )


def _experiment_models(
    settings, role_models, reflection_lm, judge_lm, disable_cache, extra_secrets
):
    defaults: dict[RoleName, str] = {
        "root_lm": settings.llm_model,
        "sub_lm": settings.sub_llm_model,
        "reflection_lm": reflection_lm or settings.llm_model,
        "judge_lm": judge_lm or settings.llm_model,
    }
    active_models: dict[str, dspy.BaseLM] = {}
    model_roles: dict[str, dict[str, Any]] = {}
    for role, name in defaults.items():
        spec = (role_models or {}).get(role)
        lm = llm_registry.role_lm(spec) if spec else llm_registry.settings_lm(settings, name)
        if disable_cache or role == "judge_lm":
            lm.cache = False
        active_models[role] = lm
        route = _role_provenance(lm.model if spec else name, spec, extra_secrets)
        if spec:
            route.update(api_mode=spec.api_mode, timeout=spec.timeout)
            if spec.reasoning_effort:
                route["reasoning_effort"] = spec.reasoning_effort
        model_roles[role] = route

    return active_models, model_roles


def _experiment_examples(settings, dataset, database_url, allow_direct, limit):
    database_url = guard_database_url(
        database_url, settings, allow_direct=allow_direct and dataset is not None
    )
    if dataset is None:
        _LOG.warning(
            "Running --target rlm without --dataset falls back to unverified past DB runs "
            "(missing ground-truth verifiers, memories, skills, and prior_turns). "
            "Pass --dataset <path.jsonl> for reliable optimization."
        )
        examples, skipped = asyncio.run(
            load_rlm_examples_from_db(database_url, settings, limit=limit)
        )
        if skipped:
            _LOG.warning(
                "Skipped %d historical runs that cannot be replayed exactly: %s",
                sum(skipped.values()),
                _describe_skipped(skipped),
            )
        if not examples:
            detail = (
                f" All {sum(skipped.values())} candidate runs were skipped: "
                f"{_describe_skipped(skipped)}."
                if skipped
                else ""
            )
            raise ValueError(
                f"No replayable historical RLM runs found.{detail} "
                "Pass --dataset <path.jsonl> with explicit fixtures instead."
            )
    else:
        examples = load_rlm_dataset(dataset, settings=settings)
        skipped = {}

    if not examples:
        raise ValueError("No labeled RLM examples found")
    examples = [
        example if getattr(example, "case_id", None) else example.copy(case_id=f"row-{index}")
        for index, example in enumerate(examples, 1)
    ]

    return examples, skipped


def _describe_skipped(skipped: Mapping[str, int]) -> str:
    return "; ".join(
        f"{count} because {HISTORICAL_SKIP_REASONS.get(reason, reason)}"
        for reason, count in skipped.items()
    )


def _arm_evaluator(cases, metric, progress, split_label, num_threads, mode):
    total = len(cases)
    lock = threading.Lock()

    completed = 0
    arm = "baseline"
    baseline_score = None

    def report():
        progress.emit(
            "baseline_eval" if arm == "baseline" else "holdout_eval",
            f"Evaluating {arm} on {split_label}",
            completed=completed,
            total=total,
            baseline_score=baseline_score,
        )

    def grade(gold, pred, trace):
        nonlocal completed
        result = metric(gold, pred, trace)
        with lock:
            completed += 1
            report()
        return result

    def tracked(gold, pred, trace=None):
        return _scheduled_call(
            ("grade", gold.case_id, gold.eval_repeat), lambda: grade(gold, pred, trace)
        )

    evaluator = dspy.Evaluate(
        devset=cases,
        metric=tracked,
        num_threads=num_threads,
        max_errors=total + 1 if mode == "baseline" else None,
        display_progress=False,
    )

    def evaluate(program, label, score=None):
        nonlocal completed, arm, baseline_score
        completed, arm, baseline_score = 0, label, score
        report()
        return _evaluate_arm(evaluator, program, cases)

    return evaluate


def _configured_incumbent(settings, sub_lm):
    path = settings.optimized_program_path
    configured = rlm.read_rlm_state(path, settings, sub_lm) if path is not None else None
    return snapshot(
        rlm.canonical_rlm_state(settings, sub_lm, configured),
        source="configured" if configured is not None else "default",
    )


def optimize_rlm(
    settings: Settings,
    *,
    database_url: str | None = None,
    dataset: Path | None = None,
    output_path: Path | None = None,
    program_kind: ProgramKind = "rlm",
    train_ratio: float = 0.6,
    val_ratio: float | None = None,
    seed: int = 0,
    auto: Literal["light", "medium", "heavy"] | None = None,
    max_metric_calls: int | None = None,
    reflection_lm: str | None = None,
    judge_lm: str | None = None,
    holdout_repeats: int = DEFAULT_HOLDOUT_REPEATS,
    disable_cache: bool = True,
    num_threads: int | None = None,
    limit: int = 200,
    force: bool = False,
    allow_direct: bool = False,
    local_interpreter: bool = False,
    log_dir: Path | None = None,
    progress: _ProgressEmitter | None = None,
    role_models: Mapping[RoleName, RoleModelConfig] | None = None,
    incumbent: RlmIncumbent | None = None,
    experiment: RlmExperiment = RlmExperiment(),
) -> OptimizationResult:
    """Compare native GEPA's candidate against a frozen incumbent on paired holdout cases."""
    experiment.validate(
        program_kind,
        incumbent,
        holdout_repeats,
        auto,
        max_metric_calls,
        force,
        disable_cache,
        allow_direct,
    )
    frozen = experiment.candidate is not None
    if log_dir is not None and not frozen and experiment.mode in {"search", "qualify"}:
        _bind_gepa_log_dir(log_dir, experiment)

    extra_secrets = llm_registry.optimizer_secrets(settings, database_url, role_models)
    progress = progress or _ProgressEmitter(None)
    progress.add_secrets(extra_secrets)
    progress.emit("loading_dataset", "Loading evaluation dataset")
    examples, skipped_cases = _experiment_examples(
        settings, dataset, database_url, allow_direct, limit
    )

    resolved_val_ratio = val_ratio if val_ratio is not None else (1.0 - train_ratio) / 2.0
    trainset, valset, holdout = opt_datasets.split_train_val_holdout(
        examples,
        train_ratio=train_ratio,
        val_ratio=resolved_val_ratio,
        seed=seed,
    )
    minimum_budget = len(valset) if experiment.mode == "search" else 1
    if max_metric_calls is not None and max_metric_calls < minimum_budget:
        raise ValueError(f"max_metric_calls must be at least {minimum_budget} for this run")

    target_path = output_path or DEFAULT_OUTPUTS["rlm"]
    active_models, model_roles = _experiment_models(
        settings, role_models, reflection_lm, judge_lm, disable_cache, extra_secrets
    )

    root_lm, sub_lm = active_models["root_lm"], active_models["sub_lm"]
    if incumbent is None and program_kind == "rlm":
        incumbent = _configured_incumbent(settings, sub_lm)
    resolved_max_metric_calls = (
        (max_metric_calls or DEFAULT_MAX_METRIC_CALLS) if auto is None else None
    )

    splits = {"train": trainset, "val": valset, "holdout": holdout}
    active_splits = experiment.fixture_splits(splits)
    if len({ex.case_id for ex in examples}) != len(examples):
        raise ValueError("RLM case IDs must be unique across splits")
    active_ids = {id(example) for members in active_splits.values() for example in members}
    active_examples = [example for example in examples if id(example) in active_ids]
    case_specs_by_id, any_web_tools = _build_case_specs(
        active_examples, freeze_fixtures=program_kind == "rlm"
    )
    provenance = _dataset_provenance(active_examples, active_splits, case_specs_by_id)
    provenance.update(
        daytona_version=version("daytona"),
        runtime_sha256=canonical_json_sha256(
            {
                path.relative_to(_PACKAGE).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
                for name in (
                    "agent.py",
                    "memory.py",
                    "tools.py",
                    "rlm.py",
                    "interpreter",
                    "workspace_files.py",
                    "optimize",
                    "opt_datasets.py",
                    "opt_spec.py",
                    "skills.py",
                    "llm_registry.py",
                )
                for path in sorted((_PACKAGE / name).glob("*.py")) or [_PACKAGE / name]
            }
        ),
        dspy_version=version("dspy"),
        gepa_version=version("gepa"),
        metric_sha256=hashlib.sha256(Path(eval_metrics.__file__).read_bytes()).hexdigest(),
        qualification_sha256=hashlib.sha256(
            Path(eval_qualification.__file__).read_bytes()
        ).hexdigest(),
        dataset_source="jsonl" if dataset is not None else "db_runs",
        **({"skipped_cases": skipped_cases} if dataset is None else {}),
        benchmarks=sorted(
            {ex.benchmark for ex in active_examples if getattr(ex, "benchmark", None)}
        ),
        execution={
            "seed": seed,
            "num_threads": num_threads or dspy.settings.num_threads,
            "local_interpreter": local_interpreter,
            "daytona_pool_size": (
                max(1, min(num_threads or 2, 4))
                if program_kind == "rlm" and not local_interpreter
                else 0
            ),
            "daytona_image": (
                settings.daytona_image if program_kind == "rlm" and not local_interpreter else None
            ),
            "daytona_region": settings.daytona_region,
            "network_allow_domains": sorted(settings.daytona_network_allow_domains),
            "daytona_optimize_spot": settings.daytona_optimize_spot,
            **settings.model_dump(include=RLM_LIMITS | ARTIFACT_LIMITS),
        },
    )
    verified_ground_truth = dataset is not None and all(
        has_verified_ground_truth(getattr(example, "verifier", None), example.answer)
        for example in active_examples
    )
    metric = partial(rlm_metric, judge_lm=active_models["judge_lm"])
    search_metric = partial(
        rlm_metric,
        judge_lm=active_models["judge_lm"],
        diagnostics=experiment.variant != "standard",
        objectives=experiment.frontier == "hybrid",
        graded=experiment.objective == "graded",
    )
    candidate_state, candidate_bytes, compared_candidate_sha256 = experiment.read_candidate()
    _bind_frozen_search(
        experiment,
        provenance,
        splits,
        case_specs_by_id,
        dataset=dataset,
        incumbent=incumbent,
        model_roles=model_roles,
        holdout_repeats=holdout_repeats,
        disable_cache=disable_cache,
        verified_ground_truth=verified_ground_truth,
        compared_candidate_sha256=compared_candidate_sha256,
    )
    eval_cases = experiment.cases(splits)
    split_label = {"baseline": "development", "search": "validation"}.get(
        experiment.mode, "holdout"
    )

    gepa_trainset = _with_case_id_inputs(trainset) if program_kind == "rlm" else list(trainset)
    gepa_valset = _with_case_id_inputs(valset) if program_kind == "rlm" else list(valset)
    repeated_holdout = _repeat_holdout_examples(
        eval_cases,
        repeats=holdout_repeats,
        include_case_id=(program_kind == "rlm"),
        experimental=experiment.mode != "qualify",
    )
    mlflow_run_id: str | None = None
    with _mlflow_tracking(settings, "rlm") as mlflow_active:
        mlflow_run_id = _active_mlflow_run_id()
        if program_kind == "rlm" and not local_interpreter:
            progress.emit(
                "provisioning_sandboxes",
                "Provisioning ephemeral Daytona sandboxes",
                message=f"train={len(trainset)} val={len(valset)} holdout={len(holdout)}",
            )
        with _rlm_execution_context(
            settings,
            root_lm,
            program_kind=program_kind,
            local_interpreter=local_interpreter,
            num_threads=num_threads,
        ) as pool:
            workspace_program = partial(
                _OfflineWorkspaceProgram,
                settings,
                sub_lm=sub_lm,
                pool=pool,
                include_web_tools=any_web_tools,
                case_specs=case_specs_by_id,
            )
            student: dspy.Module = (
                dspy.Flex(rlm.WorkspaceTask)
                if program_kind == "flex"
                else workspace_program(optimized_state=incumbent.state if incumbent else None)
            )
            evaluate = _arm_evaluator(
                repeated_holdout, metric, progress, split_label, num_threads, experiment.mode
            )
            baseline = evaluate(student, "baseline")
            baseline_score = baseline.score

            report: dict[str, Any] = {
                "target": "rlm",
                "evaluation_mode": experiment.mode,
                "evaluation_split": "val" if experiment.mode == "search" else split_label,
                "rlm_incumbent": incumbent.identity.model_dump(mode="json") if incumbent else None,
                "provenance": provenance,
                "models": model_roles,
                "mlflow_run_id": mlflow_run_id,
            }
            if experiment.mode == "baseline":
                return _finish_rlm_baseline(
                    baseline,
                    splits=splits,
                    target_path=target_path,
                    log_dir=log_dir,
                    mlflow_active=mlflow_active,
                    progress=progress,
                    report=report,
                    models=active_models,
                )
            search_progress = _GepaProgress(progress, baseline_score, resolved_max_metric_calls)
            if candidate_state is not None:
                compiled = workspace_program(optimized_state=candidate_state)
            else:
                compiled = _compile_rlm_candidate(
                    student,
                    trainset=gepa_trainset,
                    valset=gepa_valset,
                    metric=search_metric,
                    reflection_lm=active_models["reflection_lm"],
                    num_threads=num_threads,
                    log_dir=log_dir,
                    seed=seed,
                    auto=auto,
                    budget=resolved_max_metric_calls,
                    experiment=experiment,
                    progress=search_progress,
                )

            candidate = evaluate(compiled, "candidate", baseline_score)
            optimized_score = candidate.score

        instructions_changed = _program_changed(student, compiled)
        baseline_instructions = _extract_predictor_instructions(student)
        optimized_instructions = _extract_predictor_instructions(compiled)
        instruction_diffs = _build_instruction_diffs(baseline_instructions, optimized_instructions)
        complete = baseline.complete and candidate.complete
        baseline_summary = summarize_holdout(baseline.rows) if baseline.complete else {}
        candidate_summary = summarize_holdout(candidate.rows) if candidate.complete else {}
        blocking_failures = [
            row for row in candidate.rows if row["blocking"] and row["passed"] is False
        ]
        if complete:
            assert baseline_score is not None and optimized_score is not None
            case_deltas, paired_regressions = rlm_case_report(
                baseline.rows, candidate.rows, eval_cases, blocking_failures=blocking_failures
            )
            gate_checks = rlm_gate_checks(
                instructions_changed=instructions_changed,
                baseline_score=baseline_score,
                optimized_score=optimized_score,
                baseline_correctness=baseline_summary["correctness"],
                candidate_correctness=candidate_summary["correctness"],
                blocking_failure_count=len(blocking_failures),
                paired_regression_count=len(paired_regressions),
                split_label=split_label,
            )
        else:
            case_deltas, paired_regressions = [], []
            gate_checks = [
                {
                    "name": "complete_holdout_evidence",
                    "label": f"All {split_label} repeats produced evidence",
                    "passed": False,
                    "actual": False,
                    "threshold": True,
                    "reason": f"A {split_label} arm has missing or invalid evaluation evidence.",
                }
            ]
        if complete and frozen and experiment.mode == "qualify":
            reliable = (
                candidate_summary["pass_rate"] == candidate_summary["submit_rate"] == 1
                and candidate_summary["py_errors"] <= baseline_summary["py_errors"]
            )
            gate_checks.append(
                {
                    "name": "frozen_reliability",
                    "label": "All repeats pass by submission without added Python errors",
                    "passed": reliable,
                    "actual": reliable,
                    "threshold": True,
                    "reason": "Require full passes, submission and no added Python errors.",
                }
            )
        comparison_passed = all(check["passed"] for check in gate_checks)
        eligible = comparison_passed and verified_ground_truth and experiment.mode == "qualify"
        saved = complete and (comparison_passed or force) and experiment.mode != "compare"
        comparison_message = (
            f"{split_label.capitalize()} comparison {'passed' if comparison_passed else 'failed'}"
        )
        progress.emit(
            "saving_artifact",
            f"Checking {split_label} results",
            baseline_score=baseline_score,
            best_score=optimized_score,
            message=comparison_message,
        )
        candidate_sha256 = (
            _save_candidate(compiled, target_path, candidate_bytes) if saved else None
        )

        detailed = getattr(compiled, "detailed_results", None)
        search_metric_calls = getattr(detailed, "total_metric_calls", None)
        search_metric_calls = (
            search_metric_calls
            if isinstance(search_metric_calls, int) and not isinstance(search_metric_calls, bool)
            else None
        )
        candidate_history = _extract_gepa_candidate_history(detailed)
        report |= {
            "program_kind": program_kind,
            "instructions_changed": instructions_changed,
            "baseline_instructions": baseline_instructions,
            "optimized_instructions": optimized_instructions,
            "instruction_diffs": instruction_diffs,
            "eligible": eligible,
            "comparison_passed": comparison_passed,
            "verified_ground_truth": verified_ground_truth,
            "gepa_variant": experiment.variant if not frozen else None,
            "gepa_frontier": experiment.frontier if not frozen else None,
            "gepa_component_selector": (experiment.component_selector if not frozen else None),
            "reflection_outcomes": search_progress.reflection,
            "compared_candidate_sha256": compared_candidate_sha256,
            "model_usage": {role: _reported_model_usage(lm) for role, lm in active_models.items()},
            "baseline_families": summarize_families(baseline.rows),
            "candidate_families": summarize_families(candidate.rows),
            "validation_objectives": getattr(detailed, "val_aggregate_subscores", None),
            "gate_checks": gate_checks,
            "saved": saved,
            "force": force,
            "candidate_sha256": candidate_sha256,
            "mlflow_experiment": settings.mlflow_experiment if mlflow_active else None,
            "holdout_repeats": holdout_repeats,
            "disable_cache": disable_cache,
            "budget": {
                "auto": auto if not frozen else None,
                "max_metric_calls": resolved_max_metric_calls if not frozen else None,
                "search_metric_calls": search_metric_calls,
            },
            "candidate_history": candidate_history,
            "lineages": {
                split: sorted({name for ex in cases if (name := example_lineage(ex))})
                for split, cases in active_splits.items()
            },
            "metrics": {
                "baseline_holdout_score": baseline_score,
                "optimized_holdout_score": optimized_score,
                **{
                    f"{arm}_{key}": summary.get(key)
                    for arm, summary in (
                        ("baseline", baseline_summary),
                        ("optimized", candidate_summary),
                    )
                    for key in (
                        "correctness",
                        "pass_rate",
                        "submit_rate",
                        "mean_actions",
                        "py_errors",
                    )
                },
                "paired_regressions": len(paired_regressions),
                "blocking_failures": len(blocking_failures),
            },
            "blocking_failures": blocking_failures,
            "paired_regressions": paired_regressions,
            "case_deltas": case_deltas,
            "baseline_cases": baseline.rows,
            "candidate_cases": candidate.rows,
            "holdout_evidence": {
                "complete": complete,
                "baseline_issues": baseline.issues,
                "candidate_issues": candidate.issues,
            },
        }

        _write_report_artifact(report, log_dir=log_dir, mlflow_active=mlflow_active)

        if mlflow_active:
            mlflow.log_params(
                {
                    "target": "rlm",
                    "program_kind": program_kind,
                    "evaluation_mode": experiment.mode,
                    "gepa_variant": report["gepa_variant"],
                    "gepa_frontier": report["gepa_frontier"],
                    "gepa_component_selector": report["gepa_component_selector"],
                    "auto": auto if auto is not None else "budget",
                    "max_metric_calls": report["budget"]["max_metric_calls"],
                    "holdout_repeats": holdout_repeats,
                    "disable_cache": disable_cache,
                    "reflection_lm": model_roles["reflection_lm"]["model"],
                    "judge_lm": model_roles["judge_lm"]["model"],
                    "train_size": len(trainset),
                    "val_size": len(valset),
                    "holdout_size": len(holdout),
                    "local_interpreter": local_interpreter,
                    "force": force,
                }
            )
            mlflow.log_metrics(
                {key: value for key, value in report["metrics"].items() if value is not None}
                | {"instructions_changed": float(instructions_changed), "saved": float(saved)}
            )
            if saved:
                mlflow.log_artifact(str(target_path))

    progress.emit(
        "completed",
        "Optimization complete",
        status="completed",
        baseline_score=baseline_score,
        best_score=optimized_score,
        message="Artifact saved" if saved else comparison_message,
    )

    return OptimizationResult(
        target="rlm",
        output_path=target_path,
        saved=saved,
        baseline_score=baseline_score,
        optimized_score=optimized_score,
        train_size=len(trainset),
        holdout_size=len(holdout),
        val_size=len(valset),
        mlflow_run_id=mlflow_run_id,
        report=report,
    )
