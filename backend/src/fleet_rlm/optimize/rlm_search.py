"""GEPA search and holdout comparison for the RLM program."""

import asyncio
import hashlib
import json
import logging
import threading
from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from functools import partial
from importlib.metadata import version
from typing import Any, NamedTuple

import dspy

from .. import datasets, evals, llm, rlm
from ..config import ARTIFACT_LIMITS, RLM_LIMITS, Settings
from ..datasets import example_lineage, parse_verifier
from ..evals import (
    GateCheck,
    HoldoutEvidence,
    has_verified_ground_truth,
    rlm_case_report,
    rlm_gate_checks,
    rlm_metric,
    summarize_families,
    summarize_holdout,
)
from ..opt_spec import RlmIncumbent, RoleName, WorkerSpec, canonical_json_sha256, snapshot
from ..resources import source_files
from .common import (
    DEFAULT_MAX_METRIC_CALLS,
    OptimizationResult,
    Outcome,
    WorkerRun,
    run_tracked,
)
from .datasets import HISTORICAL_SKIP_REASONS, load_rlm_dataset, load_rlm_examples_from_db
from .offline import OfflineWorkspaceProgram, rlm_execution_context
from .rlm_cases import (
    SPLIT_USE,
    FrozenCandidate,
    build_case_specs,
    check_experiment,
    dataset_provenance,
    program_changed,
    read_candidate,
    repeat_holdout_examples,
    runs_gepa,
    with_case_id_inputs,
)
from .rlm_gepa import (
    GepaProgress,
    bind_gepa_log_dir,
    build_instruction_diffs,
    compile_rlm_candidate,
    extract_gepa_candidate_history,
    extract_predictor_instructions,
    save_candidate,
)

_LOG = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _Plan:
    """Everything an RLM run settles before it pays for a rollout."""

    splits: dict[str, list[dspy.Example]]
    opened: dict[str, list[dspy.Example]]
    cases: list[dspy.Example]
    split_label: str
    budget: int | None
    models: dict[str, dspy.BaseLM]
    routes: dict[str, dict[str, Any]]
    incumbent: RlmIncumbent
    candidate: FrozenCandidate | None
    case_specs: dict[str, datasets.CaseSpec]
    web_tools: bool
    provenance: dict[str, Any]
    verified_ground_truth: bool

    @property
    def frozen_sha256(self) -> str | None:
        return self.candidate.sha256 if self.candidate else None


class _Arm(NamedTuple):
    program: dspy.Module
    evidence: HoldoutEvidence


@dataclass(frozen=True, slots=True)
class _Comparison:
    """Both arms on the same cases, and the checks that decide between them."""

    complete: bool
    baseline: dict[str, Any]
    candidate: dict[str, Any]
    blocking_failures: list[dict[str, Any]]
    case_deltas: list[dict[str, Any]]
    regressions: list[dict[str, Any]]
    checks: list[GateCheck]


def _source_sha256(*names: str) -> str:
    return hashlib.sha256(b"".join(source_files(*names).values())).hexdigest()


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


def _experiment_models(
    run: WorkerRun,
) -> tuple[dict[str, dspy.BaseLM], dict[str, dict[str, Any]]]:
    spec, settings = run.spec, run.settings
    defaults: dict[RoleName, str] = {
        "root_lm": settings.llm_model,
        "sub_lm": settings.sub_llm_model,
        "reflection_lm": spec.reflection_lm or settings.llm_model,
        "judge_lm": spec.judge_lm or settings.llm_model,
    }
    models: dict[str, dspy.BaseLM] = {}
    routes: dict[str, dict[str, Any]] = {}
    for role, name in defaults.items():
        credential = run.role_models.get(role)
        lm = llm.role_lm(credential) if credential else llm.settings_lm(settings, name)
        if spec.disable_cache or role == "judge_lm":
            lm.cache = False
        models[role] = lm
        routes[role] = run.route(role, lm.model if credential else name)
        if credential:
            routes[role].update(api_mode=credential.api_mode, timeout=credential.timeout)
            if credential.reasoning_effort:
                routes[role]["reasoning_effort"] = credential.reasoning_effort
    return models, routes


def _experiment_examples(run: WorkerRun) -> tuple[list[dspy.Example], dict[str, int]]:
    """Load the labeled dataset, or unverified past runs with a count of the unusable ones."""
    spec = run.spec
    skipped: dict[str, int] = {}
    if spec.dataset is not None:
        examples = load_rlm_dataset(spec.dataset, settings=run.settings)
        if not examples:
            raise ValueError("No labeled RLM examples found")
    else:
        _LOG.warning(
            "Running --target rlm without --dataset falls back to unverified past DB runs "
            "(missing ground-truth verifiers, memories, skills, and prior_turns). "
            "Pass --dataset <path.jsonl> for reliable optimization."
        )
        examples, skipped = asyncio.run(
            load_rlm_examples_from_db(run.database_url, run.settings, limit=spec.limit)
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
    return [
        example if getattr(example, "case_id", None) else example.copy(case_id=f"row-{index}")
        for index, example in enumerate(examples, 1)
    ], skipped


def _describe_skipped(skipped: Mapping[str, int]) -> str:
    return "; ".join(
        f"{count} because {HISTORICAL_SKIP_REASONS.get(reason, reason)}"
        for reason, count in skipped.items()
    )


def _split_examples(
    spec: WorkerSpec, examples: list[dspy.Example]
) -> dict[str, list[dspy.Example]]:
    train_ratio = 0.6 if spec.train_ratio is None else spec.train_ratio
    val_ratio = (1.0 - train_ratio) / 2.0 if spec.val_ratio is None else spec.val_ratio
    train, val, holdout = datasets.split_train_val_holdout(
        examples, train_ratio=train_ratio, val_ratio=val_ratio, seed=spec.seed
    )
    return {"train": train, "val": val, "holdout": holdout}


def _metric_budget(spec: WorkerSpec, val_size: int) -> int | None:
    """Return GEPA's metric call limit, or None if it picks its own or does not run."""
    if spec.auto is not None:
        return None
    budget = DEFAULT_MAX_METRIC_CALLS if spec.max_metric_calls is None else spec.max_metric_calls
    minimum = max(1, val_size) if runs_gepa(spec) else 1
    if budget < minimum:
        raise ValueError(f"max_metric_calls must be at least {minimum} for this run")
    return budget if runs_gepa(spec) else None


def _configured_incumbent(settings: Settings, sub_lm: dspy.BaseLM) -> RlmIncumbent:
    path = settings.optimized_program_path
    configured = rlm.read_rlm_state(path, settings, sub_lm) if path is not None else None
    return snapshot(
        rlm.canonical_rlm_state(settings, sub_lm, configured),
        source="configured" if configured is not None else "default",
    )


def _run_provenance(
    run: WorkerRun, examples: list[dspy.Example], skipped: Mapping[str, int]
) -> dict[str, Any]:
    """Record the versions, sources and limits that two comparable runs must share."""
    spec, settings = run.spec, run.settings
    local = spec.local_interpreter
    return {
        "daytona_version": version("daytona"),
        "runtime_sha256": canonical_json_sha256(
            {
                path: hashlib.sha256(content).hexdigest()
                for path, content in source_files(
                    "agent",
                    "memory",
                    "tools",
                    "rlm",
                    "dspy_internals",
                    "interpreter",
                    "guest",
                    "workspace_files",
                    "optimize",
                    "datasets",
                    "opt_spec",
                    "skills",
                    "llm",
                ).items()
            }
        ),
        "dspy_version": version("dspy"),
        "gepa_version": version("gepa"),
        "metric_sha256": _source_sha256(
            "datasets/verifiers", "evals/judge", "evals/metrics", "evals/verifiers"
        ),
        "qualification_sha256": _source_sha256("evals/gates"),
        "dataset_source": "jsonl" if spec.dataset is not None else "db_runs",
        **({"skipped_cases": skipped} if spec.dataset is None else {}),
        "benchmarks": sorted({ex.benchmark for ex in examples if getattr(ex, "benchmark", None)}),
        "execution": {
            "seed": spec.seed,
            "num_threads": spec.num_threads or dspy.settings.num_threads,
            "local_interpreter": local,
            "daytona_pool_size": 0 if local else max(1, min(spec.num_threads or 2, 4)),
            "daytona_image": None if local else settings.daytona_image,
            "daytona_region": settings.daytona_region,
            "network_allow_domains": sorted(settings.daytona_network_allow_domains),
            "daytona_optimize_spot": settings.daytona_optimize_spot,
            **settings.model_dump(include=RLM_LIMITS | ARTIFACT_LIMITS),
        },
    }


def _bind_frozen_search(spec: WorkerSpec, plan: _Plan) -> _Plan:
    """Bind the same development inputs and runtime before opening either evaluation arm."""
    if spec.rlm_experiment != "search" and not spec.search_report:
        return plan
    if spec.dataset is None:
        raise ValueError("Frozen search requires an explicit dataset")
    incumbent = plan.incumbent.identity.model_dump(mode="json")
    development = {name: plan.splits[name] for name in ("train", "val")}
    dev_cases = [*development["train"], *development["val"]]
    case_specs = plan.case_specs
    if spec.rlm_experiment == "compare":
        # Only the holdout is open. Every other run already froze its development fixtures.
        case_specs, _ = build_case_specs(dev_cases, freeze_fixtures=True)
    search = json.loads(spec.search_report.read_bytes()) if spec.search_report else None
    objective = spec.gepa_objective_version
    if search is not None:
        objective = search.get("provenance", {}).get("gepa_objective")
        if objective not in ("strict-v1", "graded-v1"):
            raise ValueError("Unsupported search objective")
    binding = {
        "gepa_objective": objective,
        "dataset_file": hashlib.sha256(spec.dataset.read_bytes()).hexdigest(),
        "development": dataset_provenance(dev_cases, development, case_specs),
        "incumbent": incumbent,
        "models": plan.routes,
        "holdout_repeats": spec.holdout_repeats,
        "disable_cache": spec.disable_cache,
        **{
            name: plan.provenance[name]
            for name in (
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
    provenance = plan.provenance | {
        "gepa_objective": objective,
        "search_binding": canonical_json_sha256(binding),
    }
    if search is None:
        return replace(plan, provenance=provenance)
    evals.verify_frozen_search(
        search,
        candidate_sha256=plan.frozen_sha256,
        provenance=provenance,
        incumbent=incumbent,
        models=plan.routes,
    )
    if spec.rlm_experiment == "qualify":
        evals.verify_independence(plan.splits, provenance, plan.verified_ground_truth, search)
    return replace(plan, provenance=provenance | {"search_run_id": search.get("mlflow_run_id")})


def _plan_run(run: WorkerRun) -> _Plan:
    """Settle the cases, models and provenance, so that a refusal costs no rollout."""
    spec = run.spec
    incumbent = (
        RlmIncumbent.model_validate_json(spec.incumbent_file.read_bytes())
        if spec.incumbent_file
        else None
    )
    check_experiment(spec)
    if spec.log_dir is not None and runs_gepa(spec):
        bind_gepa_log_dir(spec.log_dir, spec)

    run.progress.emit("loading_dataset", "Loading evaluation dataset")
    examples, skipped = _experiment_examples(run)
    splits = _split_examples(spec, examples)
    budget = _metric_budget(spec, len(splits["val"]))
    models, routes = _experiment_models(run)
    if incumbent is None:
        incumbent = _configured_incumbent(run.settings, models["sub_lm"])
    if len({ex.case_id for ex in examples}) != len(examples):
        raise ValueError("RLM case IDs must be unique across splits")

    use = SPLIT_USE[spec.rlm_experiment]
    opened = {name: splits[name] for name in use.opened}
    opened_ids = {ex.case_id for cases in opened.values() for ex in cases}
    active = [ex for ex in examples if ex.case_id in opened_ids]
    case_specs, web_tools = build_case_specs(active, freeze_fixtures=True)
    plan = _Plan(
        splits=splits,
        opened=opened,
        cases=repeat_holdout_examples(
            [ex for name in use.scored for ex in splits[name]],
            repeats=spec.holdout_repeats,
            experimental=spec.rlm_experiment != "qualify",
        ),
        split_label=use.label,
        budget=budget,
        models=models,
        routes=routes,
        incumbent=incumbent,
        candidate=read_candidate(spec.candidate) if spec.candidate else None,
        case_specs=case_specs,
        web_tools=web_tools,
        provenance=dataset_provenance(active, opened, case_specs)
        | _run_provenance(run, active, skipped),
        verified_ground_truth=spec.dataset is not None
        and all(has_verified_ground_truth(parse_verifier(ex.verifier), ex.answer) for ex in active),
    )
    return _bind_frozen_search(spec, plan)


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

    def grade(gold, pred, trace=None):
        nonlocal completed
        result = metric(gold, pred, trace)
        with lock:
            completed += 1
            report()
        return result

    evaluator = dspy.Evaluate(
        devset=cases,
        metric=grade,
        timeout=0,
        num_threads=num_threads,
        max_errors=total + 1 if mode == "baseline" else None,
        display_progress=False,
    )

    def evaluate(program, label, score=None):
        nonlocal completed, arm, baseline_score
        completed, arm, baseline_score = 0, label, score
        report()
        return evals.holdout_evidence(cases, evaluator(program))

    return evaluate


def _outcome(
    run: WorkerRun,
    plan: _Plan,
    report: dict[str, Any],
    scores: tuple[float | None, float | None],
    **recorded: Any,
) -> Outcome:
    train, val, holdout = (len(cases) for cases in plan.splits.values())
    result = OptimizationResult(
        target="rlm",
        output_path=run.output_path,
        saved=report["saved"],
        baseline_score=scores[0],
        optimized_score=scores[1],
        train_size=train,
        holdout_size=holdout,
        val_size=val,
        mlflow_run_id=report["mlflow_run_id"],
        report=report,
    )
    return Outcome(result, **recorded)


def _baseline_outcome(
    run: WorkerRun, plan: _Plan, report: dict[str, Any], baseline: HoldoutEvidence
) -> Outcome:
    families = summarize_families(baseline.rows)
    score = baseline.score if baseline.complete else None
    report |= {
        "saved": False,
        "eligible": False,
        "model_usage": {role: _reported_model_usage(lm) for role, lm in plan.models.items()},
        "baseline_cases": baseline.rows,
        "baseline_evidence": {"complete": baseline.complete, "issues": baseline.issues},
        "baseline_families": families,
    }
    metrics = {
        f"{family}.{name}": value
        for family, summary in families.items()
        for name, value in summary.items()
        if isinstance(value, (int, float))
    }
    return _outcome(
        run,
        plan,
        report,
        (score, None),
        params={"target": "rlm", "evaluation_mode": "baseline", "evaluation_split": "development"},
        metrics=metrics | {"baseline_development_score": score},
        label="Incumbent evaluation complete",
    )


def _compare(
    spec: WorkerSpec,
    plan: _Plan,
    baseline: HoldoutEvidence,
    candidate: HoldoutEvidence,
    changed: bool,
) -> _Comparison:
    before = summarize_holdout(baseline.rows) if baseline.complete else {}
    after = summarize_holdout(candidate.rows) if candidate.complete else {}
    blocking = [row for row in candidate.rows if row["blocking"] and row["passed"] is False]
    if not (baseline.complete and candidate.complete):
        missing = GateCheck(
            name="complete_holdout_evidence",
            label=f"All {plan.split_label} repeats produced evidence",
            passed=False,
            actual=False,
            threshold=True,
            reason=f"A {plan.split_label} arm has missing or invalid evaluation evidence.",
        )
        return _Comparison(False, before, after, blocking, [], [], [missing])

    assert baseline.score is not None and candidate.score is not None
    deltas, regressions = rlm_case_report(
        baseline.rows, candidate.rows, plan.cases, blocking_failures=blocking
    )
    checks = rlm_gate_checks(
        instructions_changed=changed,
        baseline_score=baseline.score,
        optimized_score=candidate.score,
        baseline_correctness=before["correctness"],
        candidate_correctness=after["correctness"],
        blocking_failure_count=len(blocking),
        paired_regression_count=len(regressions),
        split_label=plan.split_label,
    )
    if plan.candidate and spec.rlm_experiment == "qualify":
        reliable = (
            after["pass_rate"] == after["submit_rate"] == 1
            and after["py_errors"] <= before["py_errors"]
        )
        checks.append(
            GateCheck(
                name="frozen_reliability",
                label="All repeats pass by submission without added Python errors",
                passed=reliable,
                actual=reliable,
                threshold=True,
                reason="Require full passes, submission and no added Python errors.",
            )
        )
    return _Comparison(True, before, after, blocking, deltas, regressions, checks)


def _comparison_outcome(
    run: WorkerRun,
    plan: _Plan,
    report: dict[str, Any],
    baseline: _Arm,
    candidate: _Arm,
    reflection: list[dict[str, Any]],
) -> Outcome:
    spec = run.spec
    before, after = baseline.evidence, candidate.evidence
    scores = before.score, after.score
    changed = program_changed(baseline.program, candidate.program)
    comparison = _compare(spec, plan, before, after, changed)
    passed = all(check.passed for check in comparison.checks)
    saved = comparison.complete and (passed or spec.force) and spec.rlm_experiment != "compare"
    verdict = f"{plan.split_label.capitalize()} comparison {'passed' if passed else 'failed'}"
    run.progress.emit(
        "saving_artifact",
        f"Checking {plan.split_label} results",
        baseline_score=scores[0],
        best_score=scores[1],
        message=verdict,
    )
    frozen = plan.candidate.artifact if plan.candidate else None
    candidate_sha256 = save_candidate(candidate.program, run.output_path, frozen) if saved else None

    instructions = extract_predictor_instructions(baseline.program)
    optimized = extract_predictor_instructions(candidate.program)
    detailed = getattr(candidate.program, "detailed_results", None)
    search_options: dict[str, Any] = {
        "gepa_variant": spec.gepa_variant,
        "gepa_frontier": spec.gepa_frontier,
        "gepa_component_selector": spec.gepa_component_selector,
    }
    if plan.candidate:
        search_options = dict.fromkeys(search_options)
    metrics: dict[str, Any] = {
        "baseline_holdout_score": scores[0],
        "optimized_holdout_score": scores[1],
        **{
            f"{arm}_{key}": summary.get(key)
            for arm, summary in (
                ("baseline", comparison.baseline),
                ("optimized", comparison.candidate),
            )
            for key in ("correctness", "pass_rate", "submit_rate", "mean_actions", "py_errors")
        },
        "paired_regressions": len(comparison.regressions),
        "blocking_failures": len(comparison.blocking_failures),
    }
    report |= {
        "instructions_changed": changed,
        "baseline_instructions": instructions,
        "optimized_instructions": optimized,
        "instruction_diffs": build_instruction_diffs(instructions, optimized),
        "eligible": passed and plan.verified_ground_truth and spec.rlm_experiment == "qualify",
        "comparison_passed": passed,
        "verified_ground_truth": plan.verified_ground_truth,
        **search_options,
        "reflection_outcomes": reflection,
        "compared_candidate_sha256": plan.frozen_sha256,
        "model_usage": {role: _reported_model_usage(lm) for role, lm in plan.models.items()},
        "baseline_families": summarize_families(before.rows),
        "candidate_families": summarize_families(after.rows),
        "validation_objectives": getattr(detailed, "val_aggregate_subscores", None),
        "gate_checks": [asdict(check) for check in comparison.checks],
        "saved": saved,
        "force": spec.force,
        "candidate_sha256": candidate_sha256,
        "mlflow_experiment": run.settings.mlflow_experiment if report["mlflow_run_id"] else None,
        "holdout_repeats": spec.holdout_repeats,
        "disable_cache": spec.disable_cache,
        "budget": {
            "auto": None if plan.candidate else spec.auto,
            "max_metric_calls": plan.budget,
            "search_metric_calls": getattr(detailed, "total_metric_calls", None),
        },
        "candidate_history": extract_gepa_candidate_history(detailed),
        "lineages": {
            split: sorted({name for ex in cases if (name := example_lineage(ex))})
            for split, cases in plan.opened.items()
        },
        "metrics": metrics,
        "blocking_failures": comparison.blocking_failures,
        "paired_regressions": comparison.regressions,
        "case_deltas": comparison.case_deltas,
        "baseline_cases": before.rows,
        "candidate_cases": after.rows,
        "holdout_evidence": {
            "complete": comparison.complete,
            "baseline_issues": before.issues,
            "candidate_issues": after.issues,
        },
    }
    sizes = {f"{name}_size": len(cases) for name, cases in plan.splits.items()}
    return _outcome(
        run,
        plan,
        report,
        scores,
        params={
            "target": "rlm",
            "evaluation_mode": spec.rlm_experiment,
            **search_options,
            "auto": spec.auto or "budget",
            "max_metric_calls": plan.budget,
            "holdout_repeats": spec.holdout_repeats,
            "disable_cache": spec.disable_cache,
            "reflection_lm": plan.routes["reflection_lm"]["model"],
            "judge_lm": plan.routes["judge_lm"]["model"],
            **sizes,
            "local_interpreter": spec.local_interpreter,
            "force": spec.force,
        },
        metrics=metrics | {"instructions_changed": float(changed), "saved": float(saved)},
        message="Artifact saved" if saved else verdict,
    )


def _evaluate_arms(run: WorkerRun, plan: _Plan, mlflow_run_id: str | None) -> Outcome:
    """Score the incumbent, obtain a candidate, and score that on the same cases."""
    spec, models = run.spec, plan.models
    report = {
        "target": "rlm",
        "evaluation_mode": spec.rlm_experiment,
        "evaluation_split": "val" if spec.rlm_experiment == "search" else plan.split_label,
        "rlm_incumbent": plan.incumbent.identity.model_dump(mode="json"),
        "provenance": plan.provenance,
        "models": plan.routes,
        "mlflow_run_id": mlflow_run_id,
    }
    if not spec.local_interpreter:
        run.progress.emit(
            "provisioning_sandboxes",
            "Provisioning ephemeral Daytona sandboxes",
            message=" ".join(f"{name}={len(cases)}" for name, cases in plan.splits.items()),
        )
    with rlm_execution_context(
        run.settings,
        models["root_lm"],
        local_interpreter=spec.local_interpreter,
        num_threads=spec.num_threads,
    ) as pool:
        workspace_program = partial(
            OfflineWorkspaceProgram,
            run.settings,
            sub_lm=models["sub_lm"],
            pool=pool,
            include_web_tools=plan.web_tools,
            case_specs=plan.case_specs,
        )
        evaluate = _arm_evaluator(
            plan.cases,
            partial(rlm_metric, judge_lm=models["judge_lm"]),
            run.progress,
            plan.split_label,
            spec.num_threads,
            spec.rlm_experiment,
        )
        student = workspace_program(optimized_state=plan.incumbent.state)
        baseline = _Arm(student, evaluate(student, "baseline"))
        baseline_score = baseline.evidence.score
        if spec.rlm_experiment == "baseline":
            return _baseline_outcome(run, plan, report, baseline.evidence)
        search = GepaProgress(run.progress, baseline_score, plan.budget)
        if plan.candidate is not None:
            compiled = workspace_program(optimized_state=plan.candidate.state)
        else:
            compiled = compile_rlm_candidate(
                student,
                spec,
                trainset=with_case_id_inputs(plan.splits["train"]),
                valset=with_case_id_inputs(plan.splits["val"]),
                judge_lm=models["judge_lm"],
                reflection_lm=models["reflection_lm"],
                progress=search,
            )
        candidate = _Arm(compiled, evaluate(compiled, "candidate", baseline_score))
    return _comparison_outcome(run, plan, report, baseline, candidate, search.reflection)


def optimize_rlm(run: WorkerRun) -> OptimizationResult:
    """Compare native GEPA's candidate against a frozen incumbent on paired holdout cases."""
    return run_tracked(run, partial(_evaluate_arms, run, _plan_run(run)))
