"""Public DSPy 3.5.1 contract checks and zero-private-import guardrails."""

import ast
import importlib
from pathlib import Path

import dspy
from dspy.lm15 import LMRouter, Message, Response, RouterConfig, Usage, registered_providers
from dspy.utils import DummyLM

from fleet_rlm.resources import PACKAGE_ROOT
from fleet_rlm.rlm import build_program, scoped_program

RUNTIME = "Files persist between cells."
RLM_PRIVATE = frozenset(
    {
        "_action_signature_for_current_factory",
        "_format_interpreter_rules",
        "_format_tool_docs",
        "_initial_execution_instructions",
        "_initial_interpreter_rules",
        "_user_tools",
    }
)


class _Submits:
    """An interpreter whose every cell submits an answer."""

    execution_instructions = RUNTIME

    def __init__(self) -> None:
        self.tools: dict = {}

    def start(self) -> None:
        pass

    def execute(self, code, variables=None):
        return dspy.FinalOutput({"answer": "7", "artifact_paths": []})

    def shutdown(self) -> None:
        pass


def lookup(name: str) -> str:
    """Look up one name."""
    return name


def remove(name: str) -> str:
    """Remove one name."""
    return name


def _private_dspy_uses(path: Path):
    """Yield any private DSPy import or private RLM attribute access in a source file."""
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("dspy."):
                    yield f"{path.relative_to(PACKAGE_ROOT)}:{node.lineno} import {alias.name}"
        elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "dspy":
            assert node.module is not None
            module = importlib.import_module(node.module)
            exported = getattr(module, "__all__", None)
            if exported is None:
                yield f"{path.relative_to(PACKAGE_ROOT)}:{node.lineno} {node.module} (no __all__)"
                continue
            for alias in node.names:
                if alias.name not in exported:
                    yield (
                        f"{path.relative_to(PACKAGE_ROOT)}:{node.lineno} {node.module}.{alias.name}"
                    )
        elif isinstance(node, ast.Attribute) and node.attr in RLM_PRIVATE:
            yield f"{path.relative_to(PACKAGE_ROOT)}:{node.lineno} .{node.attr}"


def test_no_private_dspy_imports_or_rlm_private_accesses():
    assert not (PACKAGE_ROOT / "dspy_internals.py").exists()
    uses = [use for path in sorted(PACKAGE_ROOT.rglob("*.py")) for use in _private_dspy_uses(path)]
    assert uses == []


def test_public_rlm_and_scoped_program_contract(settings):
    with dspy.context(interpreter_factory=_Submits):
        program = build_program(settings, [lookup, remove], sub_lm=DummyLM([]))
    instructions = program.generate_action.signature.instructions
    assert RUNTIME in instructions
    assert dspy.PythonInterpreter.execution_instructions not in instructions
    assert "lookup(name: string)" in instructions and "remove(name: string)" in instructions

    lm = DummyLM([{"plan": "Answer", "code": "SUBMIT('7', [])"}])
    with dspy.context(lm=lm, adapter=dspy.XMLAdapter(), interpreter_factory=_Submits):
        with scoped_program(program, [dspy.Tool(lookup)]) as scoped:
            result = scoped(
                task="Add 2 and 5",
                files_manifest=[],
                memories=[],
                active_skills="",
                prior_turns=[],
                project_instructions="",
            )
            assert set(scoped.tools) == {"lookup"}
        assert scoped.generate_action.signature.equals(program.generate_action.signature)
        assert scoped.extract.signature.equals(program.extract.signature)

    assert result.answer == "7"
    assert result.trajectory[-1]["output"].startswith("FINAL: ")
    assert set(program.tools) == {"lookup", "remove"}


def test_public_track_usage_rolls_up_and_wraps_add_usage():
    with dspy.track_usage() as outer, dspy.track_usage() as inner:
        called = False
        orig_add = inner.add_usage

        def wrapped_add(lm: str, entry: dict) -> None:
            nonlocal called
            called = True
            orig_add(lm, entry)

        inner.add_usage = wrapped_add
        with dspy.context(lm=DummyLM([{"answer": "7"}])):
            dspy.Predict("task -> answer")(task="Add 2 and 5")

    assert called is True
    assert outer.get_total_tokens()["dummy"]["total_tokens"] == 0


def test_public_lm15_router_and_lm_capabilities():
    providers = tuple(provider.definition for provider in registered_providers())
    router = LMRouter(RouterConfig(env={}, providers=providers))
    route = router.resolve_openai_chat("openai/gpt-6-luna")
    assert route.provider == "openai-chat" and route.model == "gpt-6-luna"
    assert router.resolve_openai_chat("gpt-6-luna").model == "gpt-6-luna"
    assert dspy.LM("openai/gpt-6-luna").supports_reasoning is True
    assert dspy.LM("openai/gpt-4.1").supports_reasoning is False
    assert dspy.LM("typesafe:jev-latest").supports_decision_requests is True
    assert dspy.LM("openai/gpt-5.4").supports_decision_requests is False


def test_xml_adapter_uses_make_json_adapter_fallback():
    called = []

    class CustomFallback(dspy.JSONAdapter):
        def __call__(self, *args, **kwargs):
            called.append(True)
            return super().__call__(*args, **kwargs)

    class CustomXML(dspy.XMLAdapter):
        def _make_json_adapter_fallback(self):
            return CustomFallback()

    replies = iter(["not xml", '{"answer": "7"}'])

    class StubEngine:
        def complete(self, request):
            return Response(
                id=None,
                model=request.model,
                message=Message.assistant(next(replies)),
                finish_reason="stop",
                usage=Usage(),
            )

    lm = dspy.BaseLM(model="openai/stub", model_type="chat", cache=False, engine=StubEngine())
    out = CustomXML()(lm, {}, dspy.Signature("task -> answer"), [], {"task": "Add"})
    assert called == [True]
    assert out == [{"answer": "7"}]
