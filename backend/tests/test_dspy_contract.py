"""A DSPy upgrade that moves a private name fails here, in one place."""

import ast
import importlib
from pathlib import Path

import dspy
import pytest
from dspy.primitives.sandbox_guest import Wire, bind
from dspy.utils import DummyLM

from fleet_rlm import dspy_internals
from fleet_rlm.resources import PACKAGE_ROOT

RUNTIME = "Files persist between cells."
RLM_PRIVATE = {
    "_action_signature_for_current_factory",
    "_format_interpreter_rules",
    "_format_tool_docs",
    "_initial_execution_instructions",
    "_user_tools",
}


class _Submits:
    """An interpreter whose every cell submits an answer."""

    execution_instructions = RUNTIME

    def __init__(self):
        self.tools = {}

    def start(self):
        pass

    def execute(self, code, variables=None):
        return dspy.FinalOutput({"answer": "7"})

    def shutdown(self):
        pass


def lookup(name: str) -> str:
    """Look up one name."""
    return name


def remove(name: str) -> str:
    """Remove one name."""
    return name


@pytest.fixture
def program():
    with dspy.context(interpreter_factory=_Submits):
        yield dspy.RLM("task -> answer", tools=[lookup, remove], sub_lm=DummyLM([]))


def test_prompt_fragments_match_what_dspy_writes(program):
    stock, current = dspy_internals.interpreter_rules(program)
    instructions = program.generate_action.signature.instructions
    assert RUNTIME in current
    assert current in instructions
    assert stock != current
    assert stock not in instructions
    assert instructions.endswith(dspy_internals.tool_docs(program, program.tools))


def test_replaced_tools_reach_the_run(program):
    kept = {"lookup": program.tools["lookup"]}
    scoped = dspy_internals.replace_tools(program, kept, lambda text: f"{text}\nREWRITTEN")
    lm = DummyLM([{"plan": "Answer", "code": "SUBMIT('7')"}])
    with dspy.context(lm=lm, adapter=dspy.XMLAdapter()):
        result = scoped(task="Add 2 and 5")

    assert result.answer == "7"
    assert "REWRITTEN" in lm.history[-1]["messages"][0]["content"]
    entry = result.history.messages[-1][dspy_internals.REPL_ENTRY_KEY]
    assert isinstance(entry, dspy_internals.REPLEntry)
    assert entry.code == "SUBMIT('7')"
    assert set(scoped.tools) == {"lookup"}
    assert set(program.tools) == {"lookup", "remove"}
    assert scoped.generate_action is program.generate_action


def test_unwrap_reads_what_sandbox_code_sends():
    sent = []
    namespace = {
        "__dspy_guest_spec": {"tools": {}, "session": "session"},
        "__dspy_values": Wire(),
        "__dspy_types": {},
        "llm_query": lambda prompt: sent.append(prompt),
    }
    bind(namespace)
    namespace["llm_query"]("Summarize")
    assert sent != ["Summarize"]
    assert dspy_internals.unwrap(sent[0]) == "Summarize"
    for plain in ("Summarize", {"value": 1}, {**sent[0], "extra": 1}):
        assert dspy_internals.unwrap(plain) is plain


def test_variable_preview_appears_in_the_prompt_text():
    variable = dspy_internals.REPLVariable.from_value("task", "Count the rows")
    assert variable.format().startswith("Variable: `task`")
    assert variable.preview in variable.format()


def test_backend_selection_reports_the_route():
    base = "https://models.example/v1"
    lm = dspy.LM("openai/gpt-test", api_key="offline", api_base=base)
    selection = dspy_internals.select_backend(lm)
    assert selection.native
    assert selection.resolution.model == "gpt-test"
    assert selection.resolution.provider.removesuffix("-chat") == "openai"
    assert selection.clients["api_base"] == base


def test_model_calls_report_usage_to_the_tracker():
    tracker = dspy_internals.UsageTracker()
    with dspy.context(lm=DummyLM([{"answer": "7"}]), usage_tracker=tracker):
        dspy.Predict("task -> answer")(task="Add 2 and 5")
    assert tracker.get_total_tokens()["dummy"]["total_tokens"] == 0


def _private_uses(path: Path):
    """DSPy names a module takes that DSPy does not export."""
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names if alias.name.startswith("dspy.")]
        elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "dspy":
            exported = getattr(importlib.import_module(node.module), "__all__", ())
            names = [alias.name for alias in node.names if alias.name not in exported]
        elif isinstance(node, ast.Attribute) and node.attr in RLM_PRIVATE:
            names = [node.attr]
        else:
            continue
        yield from (f"{path.relative_to(PACKAGE_ROOT)}:{node.lineno} {name}" for name in names)


def test_only_dspy_internals_uses_private_names():
    owner = PACKAGE_ROOT / "dspy_internals.py"
    assert list(_private_uses(owner))
    others = [path for path in sorted(PACKAGE_ROOT.rglob("*.py")) if path != owner]
    assert [use for path in others for use in _private_uses(path)] == []
