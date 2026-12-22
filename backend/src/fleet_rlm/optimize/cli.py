"""Command-line entry point for offline optimization workers."""

import argparse
import signal
import sys
import threading
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from .. import llm
from ..config import Settings
from ..opt_spec import WorkerSpec
from .common import (
    DEFAULT_HOLDOUT_REPEATS,
    DEFAULT_MAX_METRIC_CALLS,
    DatabaseSafetyError,
    OptimizationResult,
    ProgressEmitter,
    file_worker_settings,
    prepare_run,
    write_json_atomic,
)
from .reanchor import optimize_reanchor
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


@contextmanager
def _sigterm_cancels() -> Generator[None]:
    """Turn the first SIGTERM into KeyboardInterrupt and ignore repeats, so cleanup finishes."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def cancel(_signum: int, _frame: Any) -> None:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGTERM, cancel)
    try:
        yield
    finally:
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)


def _print_summary(result: OptimizationResult) -> None:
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


def main(argv: Sequence[str] | None = None, *, settings: Settings | None = None) -> int:
    spec = _parse_optimization_args(argv)
    if settings is None:
        named = spec.database_url or spec.database_url_file
        settings = Settings.model_validate({}) if named else file_worker_settings()
    progress = ProgressEmitter(spec.progress_file, extra_secrets=llm.optimizer_secrets(settings))
    with _sigterm_cancels():
        try:
            run = prepare_run(spec, settings, progress)
            result = optimize_rlm(run) if spec.target == "rlm" else optimize_reanchor(run)
        except DatabaseSafetyError as error:
            message = str(error)
            progress.emit(
                "failed", "Database safety check failed", status="failed", message=message
            )
            print(f"Error: {message}", file=sys.stderr)
            return 2
        except KeyboardInterrupt:
            progress.emit("cancelled", "Optimization cancelled", status="cancelled")
            print("Optimization cancelled", file=sys.stderr)
            return 130
        except Exception as error:
            message = progress.scrub(str(error) or type(error).__name__)
            progress.emit("failed", "Optimization failed", status="failed", message=message)
            raise RuntimeError(message) from None

    if spec.report_file is not None:
        write_json_atomic(spec.report_file, asdict(result))
    _print_summary(result)
    return 0
