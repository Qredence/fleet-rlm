"""Command-line entry point for offline optimization workers."""

import argparse
import signal
import sys
import threading
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from .. import (
    llm_registry,
)
from ..config import Settings, scrub_secrets
from ..llm_registry import RoleModelConfig
from ..opt_spec import (
    RlmIncumbent,
    RoleName,
    WorkerSpec,
)
from .common import (
    _DATABASE_SAFETY_MESSAGE,
    DEFAULT_HOLDOUT_REPEATS,
    DEFAULT_MAX_METRIC_CALLS,
    DatabaseSafetyError,
    _ProgressEmitter,
    _warn_if_permissive,
    _write_json_atomic,
    file_worker_settings,
    guard_database_url,
    load_role_credentials,
)
from .reanchor import optimize_memory, optimize_skills
from .rlm_cases import RlmExperiment
from .rlm_search import optimize_rlm


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fleet_rlm.optimize",
        description="Offline GEPA and ReAnchor optimizer for Fleet-RLM artifacts.",
    )
    parser.add_argument("--target", required=True, choices=("rlm", "skills", "memory"))
    database = parser.add_mutually_exclusive_group()
    database.add_argument(
        "--database-url", help="Isolated Neon branch URL. Prefer --database-url-file."
    )
    database.add_argument(
        "--database-url-file", type=Path, help="Private (0600) file with the branch URL."
    )
    parser.add_argument(
        "--credentials-file",
        type=Path,
        help="Private (0600) JSON mapping optimizer roles to provider credentials.",
    )
    parser.add_argument(
        "--allow-direct",
        action="store_true",
        help="Allow the configured database URL for file-backed evaluation.",
    )
    parser.add_argument("--dataset", type=Path, help="JSONL input, required for skills and memory.")
    parser.add_argument(
        "--output", type=Path, help="Artifact path (default artifacts/<target>.json)."
    )
    parser.add_argument(
        "--program",
        dest="program_kind",
        choices=("rlm", "flex"),
        default="rlm",
        help="Program for the rlm target.",
    )
    parser.add_argument(
        "--train-ratio", type=float, help="Training fraction (0.6 for RLM, 0.7 otherwise)."
    )
    parser.add_argument(
        "--val-ratio", type=float, help="RLM validation fraction (default half the remainder)."
    )
    parser.add_argument("--seed", type=int, default=0, help="Split and GEPA seed.")
    budget = parser.add_mutually_exclusive_group()
    budget.add_argument(
        "--auto", choices=("light", "medium", "heavy"), help="GEPA automatic budget."
    )
    budget.add_argument(
        "--max-metric-calls",
        type=int,
        help=f"GEPA metric call limit (default {DEFAULT_MAX_METRIC_CALLS}).",
    )
    parser.add_argument(
        "--reflection-lm", help="GEPA reflection model (default settings.llm_model)."
    )
    parser.add_argument("--judge-lm", help="Rubric judge (default settings.llm_model).")
    parser.add_argument(
        "--holdout-repeats",
        type=int,
        default=DEFAULT_HOLDOUT_REPEATS,
        help="Uncached RLM holdout repeats (default %(default)s).",
    )
    parser.add_argument(
        "--disable-cache",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Disable DSPy caching for RLM rollouts and holdout (default on).",
    )
    parser.add_argument("--num-threads", type=int, help="Evaluation thread count.")
    parser.add_argument("--limit", type=int, default=200, help="Maximum historical Neon root runs.")
    parser.add_argument(
        "--force", action="store_true", help="Save even if promotion or ReAnchor gates fail."
    )
    parser.add_argument(
        "--local-interpreter",
        action="store_true",
        help="Use DSPy's local interpreter for native RLM in place of Daytona.",
    )
    parser.add_argument("--log-dir", type=Path, help="GEPA or ReAnchor logs and reports.")
    parser.add_argument("--progress-file", type=Path, help="Live JSONL progress.")
    parser.add_argument("--report-file", type=Path, help="OptimizationResult JSON.")
    parser.add_argument("--incumbent-file", type=Path, help=argparse.SUPPRESS)
    experiment = parser.add_mutually_exclusive_group()
    experiment.add_argument(
        "--baseline-only",
        dest="rlm_experiment",
        action="store_const",
        const="baseline",
        default="qualify",
        help="Evaluate RLM train and validation without compiling.",
    )
    experiment.add_argument(
        "--search-only",
        dest="rlm_experiment",
        action="store_const",
        const="search",
        default="qualify",
        help="Compare on validation while keeping holdout sealed.",
    )
    experiment.add_argument(
        "--compare-candidate",
        type=Path,
        help="Independently compare an exported RLM candidate on holdout.",
    )
    experiment.add_argument(
        "--qualify-candidate",
        type=Path,
        help="Qualify a frozen search artifact without recompiling.",
    )
    parser.add_argument(
        "--search-report", type=Path, help="Original search report for frozen evaluation."
    )
    parser.add_argument(
        "--gepa-variant", choices=("standard", "diagnostic", "guided"), default="diagnostic"
    )
    parser.add_argument("--gepa-objective", choices=("strict", "graded"), default="strict")
    parser.add_argument("--gepa-frontier", choices=("instance", "hybrid"), default="instance")
    parser.add_argument(
        "--gepa-component-selector",
        choices=("default", "action"),
        default="default",
        help="GEPA selection for native RLM (action targets generate_action).",
    )
    return parser


def _read_database_url_file(path: Path) -> str:
    if not path.is_file():
        raise FileNotFoundError(f"Database URL file not found: {path}")
    _warn_if_permissive(path, "Database URL")
    value = path.read_text(encoding="utf-8").strip()
    if not value:
        raise ValueError(f"Database URL file is empty: {path}")
    return value


def _parse_optimization_args(argv: Sequence[str] | None) -> WorkerSpec:
    parser = build_parser()
    values = sys.argv[1:] if argv is None else argv
    try:
        match values:
            case ["--job-file", path]:
                return WorkerSpec.model_validate_json(Path(path).read_bytes())
        options = vars(parser.parse_args(values))
        compare = options.pop("compare_candidate")
        if compare:
            options["rlm_experiment"] = "compare"
        candidate = options.pop("qualify_candidate")
        args = WorkerSpec(candidate=compare or candidate, **options)
    except ValidationError as error:
        parser.error(error.errors(include_input=False)[0]["msg"])
    if args.target == "rlm" and args.dataset is None:
        print(
            "Warning: running --target rlm without --dataset uses unverified past DB runs "
            "(missing ground-truth verifiers, memories, skills, and prior_turns). "
            "Pass --dataset <path.jsonl> for reliable optimization.",
            file=sys.stderr,
        )

    return args


def main(argv: Sequence[str] | None = None, *, settings: Settings | None = None) -> int:
    args = _parse_optimization_args(argv)
    progress = _ProgressEmitter(args.progress_file)
    resolved_settings = settings or (
        Settings.model_validate({})
        if args.database_url or args.database_url_file
        else file_worker_settings()
    )
    extra_secrets = llm_registry.optimizer_secrets(resolved_settings)

    prev_sigterm = None
    sigterm_received = False
    if threading.current_thread() is threading.main_thread():
        prev_sigterm = signal.getsignal(signal.SIGTERM)

        def _handle_sigterm(_signum: int, _frame: Any) -> None:
            nonlocal sigterm_received
            if sigterm_received:
                return
            sigterm_received = True
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            raise KeyboardInterrupt

        signal.signal(signal.SIGTERM, _handle_sigterm)

    try:
        database_url = (
            _read_database_url_file(args.database_url_file)
            if args.database_url_file is not None
            else args.database_url
        )
        role_models: dict[RoleName, RoleModelConfig] | None = (
            load_role_credentials(args.credentials_file)
            if args.credentials_file is not None
            else None
        )
        extra_secrets = llm_registry.optimizer_secrets(resolved_settings, database_url, role_models)
        guard_database_url(
            database_url,
            resolved_settings,
            allow_direct=args.allow_direct and args.dataset is not None,
        )
        options = args.model_dump(
            include={"train_ratio", "num_threads", "allow_direct", "force", "log_dir", "seed"},
            exclude_none=True,
        )
        options.update(
            database_url=database_url,
            output_path=args.output,
            progress=progress,
            role_models=role_models,
        )
        if args.target == "rlm":
            incumbent = (
                RlmIncumbent.model_validate_json(args.incumbent_file.read_bytes())
                if args.incumbent_file is not None
                else None
            )
            result = optimize_rlm(
                resolved_settings,
                dataset=args.dataset,
                incumbent=incumbent,
                **options,
                **args.model_dump(
                    include={
                        "program_kind",
                        "val_ratio",
                        "auto",
                        "max_metric_calls",
                        "reflection_lm",
                        "judge_lm",
                        "holdout_repeats",
                        "disable_cache",
                        "limit",
                        "local_interpreter",
                    }
                ),
                experiment=RlmExperiment(
                    mode=args.rlm_experiment,
                    objective=args.gepa_objective,
                    variant=args.gepa_variant,
                    frontier=args.gepa_frontier,
                    candidate=args.candidate,
                    search_report=args.search_report,
                    component_selector=args.gepa_component_selector,
                ),
            )
        else:
            assert args.dataset is not None
            optimize_reanchor = optimize_skills if args.target == "skills" else optimize_memory
            result = optimize_reanchor(resolved_settings, dataset=args.dataset, **options)
    except DatabaseSafetyError:
        safe_err = _DATABASE_SAFETY_MESSAGE
        progress.emit("failed", "Database safety check failed", status="failed", message=safe_err)
        print(f"Error: {safe_err}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        progress.emit("cancelled", "Optimization cancelled", status="cancelled")
        print("Optimization cancelled", file=sys.stderr)
        return 130
    except Exception as error:
        safe_err = scrub_secrets(str(error) or type(error).__name__, extra_secrets)
        progress.emit("failed", "Optimization failed", status="failed", message=safe_err)
        raise RuntimeError(safe_err) from None
    finally:
        if prev_sigterm is not None and threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGTERM, prev_sigterm)

    if args.report_file is not None:
        payload = asdict(result)
        payload["output_path"] = str(result.output_path)
        _write_json_atomic(args.report_file, payload)

    status = f"saved to {result.output_path}" if result.saved else "discarded (gate rejected)"
    if result.report.get("evaluation_mode") in {"baseline", "compare"}:
        status = "evaluation only"
    val_segment = f" val={result.val_size}" if result.val_size else ""
    print(
        f"[{result.target}] train={result.train_size}{val_segment} holdout={result.holdout_size} "
        f"baseline={result.baseline_score} optimized={result.optimized_score} -> {status}"
    )
    if result.reminder:
        print(result.reminder)
    return 0
