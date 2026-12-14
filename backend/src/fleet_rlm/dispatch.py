"""Recognize the bounded, explicitly specified battery dispatch workflow."""

import ast
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Literal, override

import dspy
from dspy.primitives.code_interpreter import CodeExecutionError

from .dispatch_solver import _validate_dispatch

DISPATCH_SKILL = "scientific-computing"
DISPATCH_ACTION = "SUBMIT(*solve_dispatch(dispatch_inputs))"
DISPATCH_INSTRUCTIONS = (
    "This task has validated inputs bound as dispatch_inputs and a checked workspace solver. "
    f"For your action return the normal XML action fields with exactly {DISPATCH_ACTION} "
    "as the code field. The solver runs both algorithms, checks the files, and builds the answer."
)
_ACTION = ast.dump(ast.parse(DISPATCH_ACTION))
_VECTOR = r"\[\s*\d+(?:\s*,\s*\d+){0,9}\s*\]"
_REQUEST = re.compile(
    r"Analyze (?:this|the) (?:synthetic )?[a-z\d]+-hour microgrid scheduling problem "
    r"using Python in the workspace\. "
    rf"Demand by hour is (?P<demand>{_VECTOR}), solar generation is (?P<solar>{_VECTOR}), "
    rf"and grid prices in cents per energy unit are (?P<prices>{_VECTOR})\. "
    r"A battery holds 0[–-](?P<capacity>\d+) units, "
    r"(?:starts and ends at (?P<same>\d+) units?|"
    r"starts at (?P<start>\d+) units? and ends at (?P<end>\d+) units?), "
    r"and can charge 1, idle, or discharge 1 each hour\. "
    r"For action a in \{-1,\s*0,\s*1\}, with positive values charging, "
    r"hourly cost is price\s*[×*]\s*max\(0,\s*demand\s*[−-]\s*solar\s*\+\s*a\)"
    r"\s*\+\s*(?P<fee>\d+)\s*[×*]\s*abs\(a\)\. "
    r"Excess energy can be spilled, and there is no export revenue\. "
    r"Use dynamic programming to find the minimum-cost dispatch for the base case and for a "
    r"sensitivity case where hour (?P<hour>\d+) grid price (?:drops|rises|changes) from "
    r"(?P<old>\d+) to (?P<new>\d+)\. "
    r"Break cost ties by taking the lexicographically smallest action sequence, "
    r"using -1\s*<\s*0\s*<\s*1\. "
    r"Independently verify each optimum by exhaustive enumeration of all "
    r"3\^(?P<horizon>\d+) action sequences\. "
    r"Compare both with their no-battery baselines, report savings in cents and percent, "
    r"and explain what changed in the dispatch\. "
    r"Save the per-hour results for both scenarios to (?P<csv>artifacts/[a-z\d_-]+\.csv) and "
    r"the short findings and validation to (?P<report>artifacts/[a-z\d_-]+\.md)\. "
    r"Use only the supplied data and standard-library Python, "
    r"and link both artifacts in the chat response\.",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class DispatchRequest:
    demand: tuple[int, ...]
    solar: tuple[int, ...]
    prices: tuple[int, ...]
    capacity: int
    start: int
    end: int
    fee: int
    hour: int
    new_price: int
    csv_path: str
    report_path: str

    def bootstrap(self) -> str:
        source = Path(__file__).with_name("dispatch_solver.py").read_text(encoding="utf-8")
        inputs = (
            self.demand,
            self.solar,
            self.prices,
            self.capacity,
            self.start,
            self.end,
            self.fee,
            self.hour,
            self.new_price,
            self.csv_path,
            self.report_path,
        )
        return f"{source}\ndispatch_inputs = {inputs!r}\n"


def parse_dispatch_request(task: str) -> DispatchRequest | None:
    """Use a complete match so other workspace goals stay in the open-ended RLM."""
    if len(task) > 4000 or not (match := _REQUEST.fullmatch(" ".join(task.split()))):
        return None
    values = match.groupdict()
    demand, solar, prices = (
        tuple(map(int, values[key][1:-1].split(","))) for key in ("demand", "solar", "prices")
    )
    capacity, fee, hour, old, new, horizon = (
        int(values[key]) for key in ("capacity", "fee", "hour", "old", "new", "horizon")
    )
    start, end = (int(values["same"] or values[key]) for key in ("start", "end"))
    try:
        _validate_dispatch(demand, solar, prices, capacity, start, end, fee, hour, new)
    except ValueError:
        return None
    if len(prices) != horizon or prices[hour - 1] != old or abs(end - start) > horizon:
        return None
    return DispatchRequest(
        demand, solar, prices, capacity, start, end, fee, hour, new, values["csv"], values["report"]
    )


def validate_dispatch_action(code: str) -> None:
    code = code.strip()
    if fenced := re.fullmatch(r"```(?:python|py)?\s*\n(.*?)\n```", code, re.DOTALL):
        code = fenced[1].strip()
    try:
        action = ast.dump(ast.parse(code))
    except SyntaxError:
        action = ""
    if action != _ACTION:
        raise CodeExecutionError(f"Use the checked dispatch action exactly: {DISPATCH_ACTION}")


def action_options(request: DispatchRequest | None) -> dict:
    if request is None:
        return {}
    return {
        "adapter": dspy.XMLAdapter(use_native_function_calling=True),
        "validate_action": validate_dispatch_action,
    }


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

    @override
    def __call__(self, prompt=None, **options):
        self._budget.claim(self._role)
        return self._lm(prompt, **options)

    @override
    async def acall(self, prompt=None, **options):
        self._budget.claim(self._role)
        return await self._lm.acall(prompt, **options)

    @override
    def copy(self, **kwargs):
        return _BudgetedModel(self._lm.copy(**kwargs), self._budget, self._role)

    @override
    def dump_state(self):
        return self._lm.dump_state()


def budgeted_model(
    lm: dspy.BaseLM, budget: ModelCallBudget | None, role: BudgetRole
) -> dspy.BaseLM:
    return lm if budget is None else _BudgetedModel(lm, budget, role)
