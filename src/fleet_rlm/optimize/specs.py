"""Shared optimization types and the worker's stdin contract."""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from fleet_rlm.llm.factory import RoleModelConfig

type ProgramName = Literal["agent", "skills", "memory"]
type OptimizationKind = Literal["evaluate", "optimize"]
type Budget = Literal["quick", "light", "medium", "heavy"]
type ModelRole = Literal["llm_model", "sub_llm_model", "decision_model"]

BUILTIN = "Built-in cases"


class Request(BaseModel):
    """What to score or improve, and with which cases."""

    program: ProgramName
    kind: OptimizationKind
    budget: Budget = "light"
    model: str | None = None  # Instead of the one chats use.
    dataset: str = BUILTIN
    rows: list[dict[str, Any]] = Field(repr=False)


class Job(Request):
    """All a worker knows. It travels over stdin, so no key reaches a file or a command line."""

    model_config = ConfigDict(hide_input_in_errors=True)

    state: dict[str, Any] | None = Field(default=None, repr=False)
    settings: dict[str, Any] = Field(repr=False)
    providers: dict[ModelRole, RoleModelConfig] = {}
    installed_skills: list[bytes] = Field(default=[], repr=False)
