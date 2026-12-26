"""Everything Fleet uses from DSPy that DSPy doesn't export.

Any release can change these names, so tests/test_dspy_contract.py checks them here.
"""

import copy
import functools
import importlib
import sys
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from typing import Any

import dspy
from dspy.clients.backend_selection import select_backend
from dspy.clients.model_metadata import model_info
from dspy.predict.rlm import SUB_AGENT_INSTRUCTIONS, parse_value
from dspy.primitives.facade import BOOTSTRAP, HostValues
from dspy.primitives.repl_types import REPL_ENTRY_KEY, ExtractFallbackMarker, REPLEntry
from dspy.primitives.sandbox_guest import (
    _COLLECTIONS,
    CALL_TOOL,
    INTERPRETER_TOOL,
    LM_TOOL,
    TAG,
    WIRE,
    Wire,
)
from dspy.utils.usage_tracker import UsageTracker

__all__ = [
    "BOOTSTRAP",
    "CALL_TOOL",
    "INTERPRETER_TOOL",
    "LM_TOOL",
    "REPL_ENTRY_KEY",
    "SUB_AGENT_INSTRUCTIONS",
    "TAG",
    "WIRE_COLLECTIONS",
    "ExtractFallbackMarker",
    "REPLEntry",
    "UsageTracker",
    "decode_wire",
    "disable_evaluate_straggler_retry",
    "interpreter_rules",
    "is_media",
    "is_wire_envelope",
    "model_info",
    "parse_value",
    "preload_wire_types",
    "replace_sub_agent_instructions",
    "replace_tools",
    "rewrite_sub_agent_instructions",
    "select_backend",
    "tool_docs",
    "try_decode_wire",
    "unwrap",
]

# The tags of the collections that cross the sandbox boundary as a list of items.
WIRE_COLLECTIONS = frozenset(_COLLECTIONS)


def preload_wire_types() -> None:
    """Eagerly load DSPy media types so HostValues.find_class resolves them from sys.modules."""
    for cls in (dspy.Image, dspy.File, dspy.Audio):
        if cls.__module__ not in sys.modules:
            importlib.import_module(cls.__module__)


@contextmanager
def disable_evaluate_straggler_retry() -> Generator[None]:
    """Default omitted dspy.Evaluate(timeout=...) to 0 during isolated GEPA runs."""
    original = dspy.Evaluate.__init__

    @functools.wraps(original)
    def init_without_straggler_retry(self: dspy.Evaluate, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("timeout", 0)
        original(self, *args, **kwargs)

    dspy.Evaluate.__init__ = init_without_straggler_retry  # ty: ignore[invalid-assignment]
    try:
        yield
    finally:
        dspy.Evaluate.__init__ = original


_MEDIA_IMPORTS = {
    "dspy.adapters.types.image.Image": "Image",
    "dspy.adapters.types.file.File": "File",
    "dspy.adapters.types.audio.Audio": "Audio",
}


def is_media(value: Any) -> bool:
    """Whether a value is a DSPy image, file or audio, by name in case its module loaded twice."""
    return any(
        f"{base.__module__}.{base.__qualname__}" in _MEDIA_IMPORTS for base in type(value).__mro__
    )


class _StatelessHostValues(HostValues):
    """Decode sandbox wire payloads on the host without importing modules or session refs."""

    def find_class(self, node: dict[str, Any]) -> Any:
        cls = super().find_class(node)
        if cls is not None:
            return cls
        media_attr = _MEDIA_IMPORTS.get(node["import"])
        return getattr(dspy, media_attr) if media_attr is not None else None

    def decode_object(self, node: dict[str, Any]) -> Any:
        return Wire.decode_object(self, node)

    def decode_tool(self, node: dict[str, Any]) -> dspy.Tool:
        if "host" not in node:
            return Wire.decode_tool(self, node)
        host = node["host"]
        if not isinstance(host, str) or not host:
            raise ValueError(f"Invalid host tool name {host!r}.")
        return Wire.decode_tool(
            self,
            {
                "name": host,
                "desc": None,
                "args": {},
                "arg_desc": None,
                "has_kwargs": False,
            },
        )


_HOST_WIRE = _StatelessHostValues()


def is_wire_envelope(value: Any) -> bool:
    """Whether a value is a top-level DSPy sandbox wire envelope."""
    return (
        isinstance(value, Mapping)
        and value.keys() == {TAG, "session", "value"}
        and value[TAG] == WIRE
    )


def unwrap(value: Any) -> Any:
    """Take a value out of the wire form that typed sandbox code sends."""
    return value["value"] if is_wire_envelope(value) else value


def try_decode_wire(value: Any) -> tuple[Any, bool]:
    """Decode a DSPy sandbox wire envelope, returning ``(decoded_or_inner, ok)``."""
    if not is_wire_envelope(value):
        return value, True
    inner = value["value"]
    try:
        return _HOST_WIRE.decode(inner), True
    except Exception:
        return inner, False


def decode_wire(value: Any) -> Any:
    """Decode a DSPy sandbox wire envelope into host Python values safely."""
    decoded, _ = try_decode_wire(value)
    return decoded


def interpreter_rules(program: dspy.RLM) -> tuple[str, str]:
    """The environment rules in a stock prompt, then those of this program's interpreter."""
    stock = program._format_interpreter_rules(dspy.PythonInterpreter.execution_instructions, "")
    current = program._format_interpreter_rules(program._initial_execution_instructions, "")
    return stock, current


def tool_docs(program: dspy.RLM, tools: dict[str, dspy.Tool]) -> str:
    """The tool list DSPy ends its action instructions with."""
    return program._format_tool_docs(tools)


def replace_sub_agent_instructions(text: str, rules: str) -> str:
    """Swap DSPy's stock sub-agent prompt block for Fleet's rules."""
    return text.replace(SUB_AGENT_INSTRUCTIONS.strip(), rules.strip())


def rewrite_sub_agent_instructions(program: dspy.RLM, rules: str) -> None:
    """Replace DSPy's stock sub-agent prompt block and keep runtime rule swaps aligned."""
    signature = program.generate_action.signature
    assert signature is not None
    instructions = signature.instructions or ""
    updated = replace_sub_agent_instructions(instructions, rules)
    if updated != instructions:
        program.generate_action.signature = signature.with_instructions(updated)
    program._initial_interpreter_rules = program._format_interpreter_rules(
        program._initial_execution_instructions, rules
    )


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
