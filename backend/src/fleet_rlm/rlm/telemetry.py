"""Count a turn's model calls and share its budget with delegated runs."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from threading import Lock
from typing import Any, Literal

import dspy
from dspy import CodeExecutionError

from ..dspy_internals import (
    LM_TOOL,
    REPL_ENTRY_KEY,
    TAG,
    ExtractFallbackMarker,
    REPLEntry,
    unwrap,
)

_WIRE_BATCH_COLLECTIONS = frozenset({"tuple", "set", "frozenset"})


def _batched_call_count(argument: Any) -> int:
    if isinstance(argument, (list, tuple, set, frozenset)):
        return len(argument)
    if (
        isinstance(argument, Mapping)
        and argument.keys() == {TAG, "items"}
        and argument[TAG] in _WIRE_BATCH_COLLECTIONS
        and isinstance(argument["items"], list)
    ):
        return len(argument["items"])
    return 1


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
    max_child_depth: int = 0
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
        if not getattr(getattr(result, "history", None), "messages", None):
            return
        final = result.history.messages[-1]
        entry = final.get(REPL_ENTRY_KEY)
        if isinstance(entry, ExtractFallbackMarker):
            self.completion = "iteration_limit"
        elif isinstance(entry, REPLEntry) and "answer" in final and "artifact_paths" in final:
            self.completion = "submit"


class DelegationBudget:
    """Thread-safe shared sub-LM / child-agent call budget across a rollout tree."""

    def __init__(self, remaining: int) -> None:
        self._remaining = remaining
        self._lock = Lock()

    def reserve(self, count: int) -> None:
        with self._lock:
            if count > self._remaining:
                raise CodeExecutionError("Shared sub-LM call limit reached")
            self._remaining -= count

    def child(self, depth: int, limit: int, telemetry: TurnTelemetry) -> None:
        if depth >= limit:
            raise CodeExecutionError("Maximum spawn_agent depth reached")
        self.reserve(1)
        telemetry.child_rlms += 1
        telemetry.max_child_depth = max(telemetry.max_child_depth, depth + 1)

    def observe(
        self, name: str, args: list, kwargs: dict, telemetry: TurnTelemetry
    ) -> tuple[int, Any]:
        argument = None
        if name == LM_TOOL and (args[0] if args else kwargs.get("op")) != "request":
            options = args[2] if len(args) > 2 else kwargs.get("options")
            calls = max(1, int((options or {}).get("n") or 1))
        elif name in {"llm_query", "llm_query_batched"}:
            batched = name == "llm_query_batched"
            argument = unwrap(args[0] if args else kwargs.get("prompts" if batched else "prompt"))
            calls = _batched_call_count(argument) if batched else 1
        else:
            return 0, None
        self.reserve(calls)
        telemetry.sub_lm_queries += calls
        return calls, argument
