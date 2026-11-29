"""Per-turn limits charged before entering DSPy's instrumented LM calls."""

from collections import Counter
from threading import Lock
from typing import Literal

import dspy

BudgetRole = Literal["skill", "action", "submodel", "memory_gate", "memory_distill"]
_ROLE_LIMITS: dict[BudgetRole, int] = {
    "skill": 1,
    "action": 2,
    "submodel": 0,
    "memory_gate": 1,
    "memory_distill": 1,
}


class ModelBudgetExceeded(RuntimeError):
    pass


class ModelCallBudget:
    limit = 3

    def __init__(self):
        self._lock = Lock()
        self._calls: Counter[BudgetRole] = Counter()
        self._skipped: set[BudgetRole] = set()

    def _available(self, role: BudgetRole) -> bool:
        return self._calls.total() < self.limit and self._calls[role] < _ROLE_LIMITS[role]

    def allows(self, role: BudgetRole) -> bool:
        with self._lock:
            if self._available(role):
                return True
            self._skipped.add(role)
            return False

    def claim(self, role: BudgetRole) -> None:
        with self._lock:
            if not self._available(role):
                self._skipped.add(role)
                raise ModelBudgetExceeded("The dispatch model-call budget is exhausted")
            self._calls[role] += 1

    def attributes(self) -> dict:
        with self._lock:
            return {
                "fleet.model_budget.limit": self.limit,
                "fleet.model_budget.used": self._calls.total(),
                "fleet.model_budget.foreground": sum(
                    self._calls[r] for r in ("skill", "action", "submodel")
                ),
                "fleet.model_budget.background": sum(
                    self._calls[r] for r in ("memory_gate", "memory_distill")
                ),
                "fleet.model_budget.skipped": sorted(self._skipped),
            }


class _BudgetedModel(dspy.BaseLM):
    """Forward to the selected LM so its adapter capabilities and native spans stay intact."""

    def __init__(self, lm: dspy.BaseLM, budget: ModelCallBudget, role: BudgetRole):
        self._lm = lm
        self._budget = budget
        self._role = role

    def __getattr__(self, name: str):
        return getattr(self._lm, name)

    @property
    def supports_decision_requests(self):
        return self._lm.supports_decision_requests

    @property
    def supports_function_calling(self):
        return self._lm.supports_function_calling

    @property
    def supports_reasoning(self):
        return self._lm.supports_reasoning

    @property
    def supports_response_schema(self):
        return self._lm.supports_response_schema

    @property
    def supported_params(self):
        return self._lm.supported_params

    @property
    def supported_tool_result_media(self):
        return self._lm.supported_tool_result_media

    def __call__(self, prompt=None, **options):
        self._budget.claim(self._role)
        return self._lm(prompt, **options)

    async def acall(self, prompt=None, **options):
        self._budget.claim(self._role)
        return await self._lm.acall(prompt, **options)

    def copy(self, **kwargs):
        return _BudgetedModel(self._lm.copy(**kwargs), self._budget, self._role)

    def dump_state(self):
        return self._lm.dump_state()


def budgeted_model(
    lm: dspy.BaseLM, budget: ModelCallBudget | None, role: BudgetRole
) -> dspy.BaseLM:
    return lm if budget is None else _BudgetedModel(lm, budget, role)
