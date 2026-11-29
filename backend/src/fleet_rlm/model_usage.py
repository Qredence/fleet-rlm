"""Per-call DSPy usage shared by chat activity and MLflow tracing."""

from collections.abc import Mapping
from contextvars import ContextVar
from typing import Any

import dspy
from dspy.utils.usage_tracker import UsageTracker


def _reported_usage(response: Any) -> dict[str, int]:
    usage = (
        response.get("usage") if isinstance(response, Mapping) else getattr(response, "usage", None)
    )
    fields = {
        "input_tokens": "prompt_tokens",
        "output_tokens": "completion_tokens",
        "total_tokens": "total_tokens",
        "cache_read_input_tokens": "cache_read_tokens",
        "cache_creation_input_tokens": "cache_write_tokens",
    }
    totals = {}
    for name, alias in fields.items():
        value = (
            usage.get(name, usage.get(alias))
            if isinstance(usage, Mapping)
            else getattr(usage, name, getattr(usage, alias, None))
        )
        if type(value) is int and value >= 0:
            totals[name] = value
    if "total_tokens" not in totals and {"input_tokens", "output_tokens"} <= totals.keys():
        totals["total_tokens"] = totals["input_tokens"] + totals["output_tokens"]
    return totals


class _ModelUsage(UsageTracker):
    def __init__(self, parent: UsageTracker | None):
        super().__init__()
        self.parent = parent
        self.provider_called = False

    def add_usage(self, lm: str, usage_entry: dict[str, Any]) -> None:
        self.provider_called = True
        super().add_usage(lm, usage_entry)
        if self.parent is not None:
            self.parent.add_usage(lm, usage_entry)


class ModelCallUsage:
    def __init__(self, instance: dspy.BaseLM, cache: bool | None):
        self.model = instance.model
        self.tracker = _ModelUsage(dspy.settings.usage_tracker)
        self.context = dspy.context(usage_tracker=self.tracker)
        self.uses_dspy_cache = type(instance) is dspy.LM and (
            instance.cache if cache is None else cache
        )

    def result(self, outputs: Any, exception: BaseException | None) -> tuple[dict[str, int], bool]:
        response = outputs if outputs is not None else getattr(exception, "partial", None)
        recorded = self.tracker.get_total_tokens().get(self.model)
        usage = _reported_usage({"usage": recorded}) if recorded else _reported_usage(response)
        cached = getattr(response, "cache_hit", False) is True or (
            self.uses_dspy_cache and exception is None and not self.tracker.provider_called
        )
        return usage, cached


model_call_usage: ContextVar[tuple[str, ModelCallUsage] | None] = ContextVar(
    "model_call_usage", default=None
)
