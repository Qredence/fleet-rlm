"""Record a turn's RLM actions, completion mode, and Python error counts."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal

import dspy

_TRAJECTORY_ERROR_PREFIXES = (
    "[Error] SyntaxError",
    "[Error] Missing output fields",
    "[Error] FINAL returned",
    "[Type Error]",
)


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

    def record_completion(self, result: dspy.Prediction, *, local: bool = False) -> None:
        trajectory = getattr(result, "trajectory", []) or []
        self.root_actions = len(trajectory)
        # Syntax errors and rejected SUBMITs occur outside the interpreter callback.
        # Local runs have no callback, so all [Error] and [Type Error] steps are counted here.
        prefixes = ("[Error]", "[Type Error]") if local else _TRAJECTORY_ERROR_PREFIXES
        for step in trajectory:
            output = str(step.get("output", "")) if isinstance(step, Mapping) else ""
            if output.startswith(prefixes):
                self.python_error(output)
        if trajectory and isinstance(trajectory[-1], Mapping):
            final_output = str(trajectory[-1].get("output", ""))
            if final_output.startswith("FINAL: "):
                self.completion = "submit"
                return
        if getattr(result, "final_reasoning", None) == "Extract forced final output":
            self.completion = "iteration_limit"
