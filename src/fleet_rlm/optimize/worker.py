"""Score one of Fleet's programs, or improve it, in a process of its own.

The job arrives as JSON on stdin. Progress and the result leave as JSON lines on stdout.
This process has no address or key for the database or the file storage.
"""

import json
import os
import signal
import sys
import traceback
from collections.abc import Generator
from contextlib import contextmanager
from threading import RLock
from time import monotonic
from typing import Any, NoReturn, TextIO

import dspy
import mlflow
from dspy.evaluate import EvaluationResult
from mlflow.environment_variables import (
    MLFLOW_HTTP_REQUEST_MAX_RETRIES,
    MLFLOW_HTTP_REQUEST_TIMEOUT,
)

from fleet_rlm.config import Settings
from fleet_rlm.llm import factory
from fleet_rlm.optimize.programs import THREADS, Work, prepare
from fleet_rlm.optimize.specs import Job
from fleet_rlm.rlm import module
from fleet_rlm.tracing import (
    capture,
    drop_stock_callback,
    record,
    telemetry_operation,
    without_tracing,
)

_NO_DATABASE = "postgresql://worker@localhost/none"


class Reporter:
    """Tell the parent process how far the work is."""

    def __init__(self, stream: TextIO) -> None:
        self._stream, self._lock = stream, RLock()
        self._stage: dict[str, Any] = {}
        self._cases, self._sent = 0, 0.0

    def send(self, **line: Any) -> None:
        with self._lock:
            try:
                self._stream.write(json.dumps(line) + "\n")
                self._stream.flush()
            except BrokenPipeError:  # The parent is gone, so nobody can use or stop this work.
                os.kill(os.getpid(), signal.SIGTERM)

    def stage(self, name: str, total: int | None = None) -> None:
        with self._lock:
            self._stage, self._cases = {"stage": name, "total": total}, 0
            self._send_progress()

    def case(self) -> None:
        """Count one scored case. Called from the evaluation's threads."""
        with self._lock:
            self._cases += 1
            if self._cases == self._stage["total"] or monotonic() - self._sent > 0.5:
                self._send_progress()

    def _send_progress(self) -> None:
        self._sent = monotonic()
        self.send(progress=self._stage | {"cases": self._cases})


def run_job(job: Job, reporter: Reporter) -> dict[str, Any]:
    """Score the version in use. For an optimization, also improve it and score the new one."""
    dspy.configure_cache(enable_disk_cache=False, enable_memory_cache=True)
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        database_url=_NO_DATABASE,
        database_direct_url=_NO_DATABASE,
        **job.settings,
    )
    with (
        _tracked(settings, job) as mlflow_run_id,
        prepare(job, settings, reporter.case) as work,
        dspy.context(
            lm=work.lm,
            **({"adapter": module.default_agent_adapter()} if job.program == "agent" else {}),
        ),
    ):
        reporter.stage("Scoring the version in use", len(work.held_out))
        before = _evaluate(work, work.program)
        after, state, changes = None, None, []
        if job.kind == "optimize":
            reporter.stage("Improving")
            improved = work.optimizer.compile(
                work.program, trainset=work.train, valset=work.validation or None
            )
            changes = _changes(work.parameters(work.program), work.parameters(improved))
            if changes:
                state = work.state(improved)
                reporter.stage("Scoring the new version", len(work.held_out))
                after = _evaluate(work, improved)
        return {
            "scores": {"cases": len(work.held_out), "before": before.score}
            | ({"after": after.score} if after else {}),
            "cases": _case_reports(work, before, after),
            "changes": changes,
            "state": state,
            "mlflow_run_id": mlflow_run_id,
        }


def _evaluate(work: Work, program: dspy.Module) -> EvaluationResult:
    return dspy.Evaluate(
        devset=work.held_out,
        metric=work.metric,
        num_threads=THREADS,
        max_errors=len(work.held_out),  # A failed case scores zero. Stop when all fail.
        timeout=0,  # DSPy would run a slow case a second time.
        provide_traceback=True,
    )(program)


def _changes(before: dict[str, Any], after: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {"name": name, "before": before.get(name), "after": value}
        for name, value in after.items()
        if value != before.get(name)
    ]


def _case_reports(
    work: Work, before: EvaluationResult, after: EvaluationResult | None
) -> list[dict[str, Any]]:
    reports = []
    for index, (example, prediction, score) in enumerate(before.results):
        report = {
            "id": example.get("case_id") or f"case-{index + 1}",
            "task": (example.get("raw_task") or example.task)[:300],
            "before": _percent(score),
        }
        if after is not None:
            _, prediction, score = after.results[index]
            report["after"] = _percent(score)
        # DSPy answers a case that raised an error with an empty prediction.
        failed = not prediction.keys()
        report["feedback"] = (
            "The case stopped with an error."
            if failed
            else work.explain(example, prediction, score)[:2000]
        )
        reports.append(report)
    return reports


def _percent(score: Any) -> float:
    return round(100 * float(getattr(score, "score", score)), 1)


@contextmanager
def _tracked(settings: Settings, job: Job) -> Generator[str | None]:
    """Keep the run in MLflow with secrets removed, or go on without MLflow when it is away."""
    active = None
    autologged = False
    if settings.mlflow_tracking_uri:
        with telemetry_operation("start run"):
            MLFLOW_HTTP_REQUEST_TIMEOUT.set(10)
            MLFLOW_HTTP_REQUEST_MAX_RETRIES.set(1)
            mlflow.set_tracking_uri(settings.mlflow_tracking_uri)
            mlflow.set_experiment(settings.mlflow_experiment)
            active = mlflow.start_run(run_name=f"{job.kind}-{job.program}")
            mlflow.dspy.autolog(log_compiles=True, log_evals=True, log_traces_from_compile=True)
            autologged = True
        drop_stock_callback()  # Also after a partial failure, which can leave it installed.
    if active is None or not autologged:
        if active is not None:
            record(mlflow.dspy.autolog, disable=True)
            record(mlflow.end_run, "FAILED")
        with without_tracing(process_wide=True):
            yield None
        return
    status = "FAILED"
    try:
        with capture(
            settings,
            secrets=factory.optimizer_secrets(settings, job.providers),
            worker=True,
        ):
            yield active.info.run_id
        status = "FINISHED"
    except KeyboardInterrupt:
        status = "KILLED"
        raise
    finally:
        record(mlflow.flush_trace_async_logging)
        record(mlflow.end_run, status)
        record(mlflow.dspy.autolog, disable=True)


def _cancel(_signal: int, _frame: object) -> NoReturn:
    """The first request to stop unwinds the work. Later ones must not interrupt the cleanup."""
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise KeyboardInterrupt


def main() -> NoReturn:
    # Libraries may print. Only this module's lines belong on the parent's end of stdout.
    reporter = Reporter(os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8"))
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    signal.signal(signal.SIGTERM, _cancel)
    code = 0
    try:
        job = Job.model_validate_json(sys.stdin.buffer.read())
        reporter.send(result=run_job(job, reporter))
    except KeyboardInterrupt:
        code = 130
    except Exception as error:
        traceback.print_exc()
        reporter.send(error=str(error) or type(error).__name__)
        code = 1
    sys.stderr.flush()
    # A cancelled evaluation leaves threads with queued cases. A normal exit would run them.
    os._exit(code)


if __name__ == "__main__":
    main()
