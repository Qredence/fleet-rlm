"""Everything Fleet uses from DSPy that DSPy doesn't export.

Any release can change these names, so tests/test_dspy_contract.py checks them here.
"""

import copy
from collections.abc import Callable, Mapping
from typing import Any

import dspy
from dspy.clients.backend_selection import select_backend
from dspy.clients.call_context import adapter_fallback_scope
from dspy.clients.model_metadata import model_info
from dspy.primitives.repl_types import (
    REPL_ENTRY_KEY,
    ExtractFallbackMarker,
    REPLEntry,
    REPLVariable,
)
from dspy.primitives.sandbox_guest import CALL_TOOL, INTERPRETER_TOOL, LM_TOOL, TAG, WIRE
from dspy.teleprompt.gepa.gepa_utils import ScoreWithFeedback
from dspy.utils.usage_tracker import UsageTracker

__all__ = [
    "CALL_TOOL",
    "INTERPRETER_TOOL",
    "LM_TOOL",
    "REPL_ENTRY_KEY",
    "ExtractFallbackMarker",
    "REPLEntry",
    "REPLVariable",
    "ScoreWithFeedback",
    "UsageTracker",
    "adapter_fallback_scope",
    "interpreter_rules",
    "model_info",
    "replace_tools",
    "select_backend",
    "tool_docs",
    "unwrap",
]


def unwrap(value: Any) -> Any:
    """Take a value out of the wire form that typed sandbox code sends."""
    if (
        isinstance(value, Mapping)
        and value.keys() == {TAG, "session", "value"}
        and value[TAG] == WIRE
    ):
        return value["value"]
    return value


def interpreter_rules(program: dspy.RLM) -> tuple[str, str]:
    """The environment rules in a stock prompt, then those of this program's interpreter."""
    stock = program._format_interpreter_rules(dspy.PythonInterpreter.execution_instructions, "")
    current = program._format_interpreter_rules(program._initial_execution_instructions, "")
    return stock, current


def tool_docs(program: dspy.RLM, tools: dict[str, dspy.Tool]) -> str:
    """The tool list DSPy ends its action instructions with."""
    return program._format_tool_docs(tools)


def replace_tools(
    program: dspy.RLM, tools: dict[str, dspy.Tool], rewrite: Callable[[str], str]
) -> dspy.RLM:
    """Copy a program with other tools, sharing its predictors.

    DSPy documents tools once, at construction. `rewrite` corrects the instructions it
    resolves for each run, so the shared predictors stay as they are.
    """
    scoped = copy.copy(program)
    scoped._user_tools = tools

    def action_signature(factory, sub_agent_rules):
        signature = program._action_signature_for_current_factory(factory, sub_agent_rules)
        return signature.with_instructions(rewrite(signature.instructions))

    scoped._action_signature_for_current_factory = action_signature
    return scoped
