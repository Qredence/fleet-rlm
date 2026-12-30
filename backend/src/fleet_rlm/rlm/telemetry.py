"""Record a turn's RLM actions, completion mode, and Python error counts."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal

import dspy

_TRAJECTORY_ERROR_PREFIXES = ("[Error]", "[Type Error]")


@dataclass
class TurnTelemetry:
    root_actions: int = 0
    child_rlms: int = 0
    sub_lm_queries: int = 0
    started_at: float | None = None
    elapsed_ms: float | None = None
    completion: Literal["submit", "iteration_limit", "unknown"] = "unknown"
    python_errors: int = 0
    error_samples: list[str] = field(default_factory=list)

    def python_error(self, message: str) -> None:
        self.python_errors += 1
        if len(self.error_samples) < 5:
            self.error_samples.append(message[:160])

    def record_completion(
        self,
        result: dspy.Prediction,
        *,
        used_extract: bool | None = None,
    ) -> None:
        trajectory = getattr(result, "trajectory", []) or []
        self.root_actions = len(trajectory)
        self.python_errors = 0
        self.error_samples = []
        for step in trajectory:
            output = str(step.get("output", "")) if isinstance(step, Mapping) else ""
            if output.startswith(_TRAJECTORY_ERROR_PREFIXES):
                self.python_error(output)
        if used_extract is True:
            self.completion = "iteration_limit"
            return
        if trajectory and isinstance(trajectory[-1], Mapping):
            final_output = str(trajectory[-1].get("output", ""))
            if final_output.startswith("FINAL: "):
                self.completion = "submit"
                return
        if used_extract is None and trajectory:
            self.completion = "iteration_limit"
