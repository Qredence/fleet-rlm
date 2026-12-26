"""A DSPy upgrade that moves a private name fails here, in one place."""

import ast
import datetime
import decimal
import enum
import importlib
import json
import subprocess
import sys
import uuid
from pathlib import Path

import dspy
import pydantic
import pytest
from dspy.lm15 import Message, Response, Usage
from dspy.predict.rlm import parse_value as dspy_parse_value
from dspy.primitives.facade import HostValues
from dspy.primitives.sandbox_guest import TAG, WIRE, GuestValues, HostTool, Wire, bind
from dspy.utils import DummyLM

from fleet_rlm import dspy_internals
from fleet_rlm.agent import _summarize_query_argument
from fleet_rlm.resources import PACKAGE_ROOT
from fleet_rlm.rlm.telemetry import _batched_call_count

RUNTIME = "Files persist between cells."
RLM_PRIVATE = {
    "_action_signature_for_current_factory",
    "_format_interpreter_rules",
    "_format_tool_docs",
    "_initial_execution_instructions",
    "_initial_interpreter_rules",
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
    assert not hasattr(dspy_internals, "ScoreWithFeedback")
    others = [path for path in sorted(PACKAGE_ROOT.rglob("*.py")) if path != owner]
    assert [use for path in others for use in _private_uses(path)] == []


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


def test_disable_evaluate_straggler_retry_sets_default_timeout_zero():
    baseline = dspy.Evaluate(devset=[])
    assert baseline.timeout > 0

    with dspy_internals.disable_evaluate_straggler_retry():
        assert dspy.Evaluate(devset=[]).timeout == 0
        assert dspy.Evaluate(devset=[], timeout=30).timeout == 30

    assert dspy.Evaluate(devset=[]).timeout == baseline.timeout

    def fail_inside() -> None:
        with dspy_internals.disable_evaluate_straggler_retry():
            assert dspy.Evaluate(devset=[]).timeout == 0
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        fail_inside()

    assert dspy.Evaluate(devset=[]).timeout == baseline.timeout


def test_preload_wire_types_loads_media_classes_for_host_values():
    dspy_internals.preload_wire_types()
    values = HostValues()
    for cls in (dspy.Image, dspy.File, dspy.Audio):
        assert values.find_class({"import": f"{cls.__module__}.{cls.__qualname__}"}) is cls


@pytest.mark.parametrize("kind", [tuple, set, frozenset])
def test_collections_on_the_wire_are_counted_and_shown_as_their_items(kind):
    encoded = Wire().encode(kind(["a", "b"]))
    assert encoded[TAG] in dspy_internals.WIRE_COLLECTIONS
    assert _batched_call_count(encoded) == 2
    assert sorted(_summarize_query_argument(encoded)) == ["a", "b"]


def test_media_is_known_by_the_names_dspy_sends():
    class Chart(dspy.Image):
        """A user's own kind of image."""

    data = "iVBORw0KGgo="
    media = [
        dspy.Image(url=f"data:image/png;base64,{data}"),
        dspy.File(file_data=f"data:application/pdf;base64,{data}"),
        dspy.Audio(data=data, audio_format="wav"),
    ]
    sent = {Wire().encode(value)["import"] for value in media}
    assert sent == dspy_internals._MEDIA_IMPORTS.keys()
    second_import = type("Image", (), {"__module__": dspy.Image.__module__})
    for value in (*media, Chart(url=media[0].url), second_import()):
        assert dspy_internals.is_media(value)
        assert data not in json.dumps(_summarize_query_argument([value]))
    for value in (None, "text", {"url": "x"}, dspy.Example(url="x"), dspy.Image):
        assert not dspy_internals.is_media(value)


def test_rewrite_sub_agent_instructions_keeps_factory_swap_aligned(program):
    custom = "\nSub-agents (custom):\nUse spawn_agent.\n"
    assert (
        dspy_internals.replace_sub_agent_instructions(
            f"Head\n{dspy_internals.SUB_AGENT_INSTRUCTIONS}\nTail", custom
        )
        == f"Head\n\n{custom.strip()}\n\nTail"
    )
    dspy_internals.rewrite_sub_agent_instructions(program, custom)
    instructions = program.generate_action.signature.instructions
    assert custom in instructions
    assert dspy_internals.SUB_AGENT_INSTRUCTIONS not in instructions
    cloned = program.deepcopy()
    assert cloned.generate_action.signature.instructions == instructions

    class OtherRuntime(_Submits):
        execution_instructions = "Other runtime."

    swapped = program._action_signature_for_current_factory(
        OtherRuntime, dspy_internals.SUB_AGENT_INSTRUCTIONS
    )
    assert "Other runtime." in swapped.instructions
    assert RUNTIME not in swapped.instructions


def test_parse_value_matches_dspy_contract():
    assert dspy_internals.parse_value is dspy_parse_value
    assert dspy_internals.parse_value(42, str) == "42"
    assert dspy_internals.parse_value(3.14, str) == "3.14"
    assert dspy_internals.parse_value(("a.csv",), list[str]) == ["a.csv"]
    assert dspy_internals.parse_value({"a.csv"}, list[str]) == ["a.csv"]
    assert dspy_internals.parse_value(frozenset({"a.csv"}), list[str]) == ["a.csv"]
    assert dspy_internals.parse_value('["a.csv"]', list[str]) == ["a.csv"]
    for invalid in ("not-a-list", [123], None):
        with pytest.raises(pydantic.ValidationError):
            dspy_internals.parse_value(invalid, list[str])


def test_decode_wire_matches_dspy_wire_protocol_and_falls_back_safely():
    class _LocalPath(enum.StrEnum):
        A = "artifacts/a.csv"

    dspy_internals.preload_wire_types()
    wire = Wire()

    def wrap(value):
        return {TAG: WIRE, "session": "s1", "value": wire.encode(value)}

    sample_uuid = uuid.UUID("12345678-1234-5678-1234-567812345678")
    sample_date = datetime.date(2026, 1, 2)
    sample_dt = datetime.datetime(2026, 1, 2, 3, 4, 5)
    img = dspy.Image(url="data:image/png;base64,iVBORw0KGgo=")

    assert dspy_internals.is_wire_envelope(wrap("hi")) is True
    assert dspy_internals.is_wire_envelope({"value": "hi"}) is False
    assert dspy_internals.decode_wire(wrap(decimal.Decimal("1.50"))) == decimal.Decimal("1.50")
    assert dspy_internals.decode_wire(wrap(sample_uuid)) == sample_uuid
    assert dspy_internals.decode_wire(wrap(sample_date)) == sample_date
    assert dspy_internals.decode_wire(wrap(sample_dt)) == sample_dt
    assert dspy_internals.decode_wire(wrap(("a", "b"))) == ("a", "b")
    assert dspy_internals.decode_wire(wrap({"a"})) == {"a"}
    assert dspy_internals.decode_wire(wrap(frozenset({"a"}))) == frozenset({"a"})
    assert dspy_internals.decode_wire(wrap(b"abc")) == b"abc"
    assert dspy_internals.decode_wire(wrap({1: "a"})) == {1: "a"}
    assert dspy_internals.decode_wire(wrap([_LocalPath.A])) == ["artifacts/a.csv"]

    # Decodes preloaded media even when an echoed host "ref" tag is present.
    encoded_img = {**wire.encode(img), "ref": 99}
    decoded_img = dspy_internals.decode_wire({TAG: WIRE, "session": "s1", "value": encoded_img})
    assert isinstance(decoded_img, dspy.Image) and decoded_img.url == img.url

    # Malformed/unknown wire tags fall back to inner payload without raising.
    bad_inner = {TAG: "unknown_future_tag", "payload": 1}
    assert dspy_internals.decode_wire({TAG: WIRE, "session": "s1", "value": bad_inner}) == bad_inner

    # Non-envelope plain JSON (even if it looks like a tagged dict) stays untouched.
    plain_tagged = {TAG: "decimal", "value": "1.50"}
    assert dspy_internals.decode_wire(plain_tagged) is plain_tagged


def test_stateless_host_values_decodes_tools_reports_wire_failures_and_blocks_imports():
    class _BinaryCodec(dspy.SandboxSerializable):
        def __init__(self, payload: bytes) -> None:
            self.payload = payload

        def sandbox_setup(self) -> str:
            return "import base64"

        def to_sandbox(self) -> bytes:
            return self.payload

        def sandbox_assignment(self, var_name: str, data_expr: str) -> str:
            return f"{var_name} = base64.b64decode({data_expr})"

        def rlm_preview(self, max_chars: int = 500) -> str:
            return "_BinaryCodec"

    def wrap(inner):
        return {TAG: WIRE, "session": "s1", "value": inner}

    host_tool = dspy.Tool(lookup)
    guest_wire = GuestValues()
    guest_tool = HostTool(Wire().encode(host_tool), lambda **_kw: None, guest_wire)
    secret_b64 = "U0VDUkVUUEFZTE9BRDEyMzQ1Njc4OTA="
    aud = dspy.Audio(data=secret_b64, audio_format="wav")

    # HostTool and non-host Tool decode to harmless dspy.Tool stubs.
    decoded_host_tool, ok = dspy_internals.try_decode_wire(wrap(guest_wire.encode(guest_tool)))
    assert ok is True
    assert isinstance(decoded_host_tool, dspy.Tool) and decoded_host_tool.name == "lookup"
    with pytest.raises(RuntimeError, match="other side of the sandbox boundary"):
        decoded_host_tool.func()

    decoded_plain_tool, ok = dspy_internals.try_decode_wire(wrap(Wire().encode(host_tool)))
    assert ok is True
    assert isinstance(decoded_plain_tool, dspy.Tool) and decoded_plain_tool.name == "lookup"

    # Mixed container with Audio + HostTool decodes cleanly without leaking raw base64 or __dspy__.
    decoded_pair, ok = dspy_internals.try_decode_wire(wrap(guest_wire.encode([aud, guest_tool])))
    assert ok is True
    assert isinstance(decoded_pair[0], dspy.Audio)
    assert isinstance(decoded_pair[1], dspy.Tool) and decoded_pair[1].name == "lookup"
    rendered_pair = str(decoded_pair)
    assert TAG not in rendered_pair and secret_b64 not in rendered_pair

    # Wire payloads that fail decoding return (inner, False) so callers never accept them.
    codec_inner = guest_wire.encode(_BinaryCodec(b"\x80\xffSECRET_CODEC_BYTES"))
    for bad_inner in (
        codec_inner,
        {TAG: "ref", "ref": 0},
        wrap("nested"),
        {TAG: "unknown_future_tag", "payload": 1},
        {TAG: "tool", "host": ""},
        {TAG: "tool", "host": 123},
    ):
        decoded_bad, ok = dspy_internals.try_decode_wire(wrap(bad_inner))
        assert ok is False and decoded_bad == bad_inner
        assert dspy_internals.decode_wire(wrap(bad_inner)) == bad_inner

    # Plain non-envelope values report ok=True untouched.
    plain = {TAG: "codec", "payload": 1}
    assert dspy_internals.try_decode_wire(plain) == (plain, True)

    # Untrusted module paths never trigger imports or instantiate non-Pydantic host/stdlib classes.
    assert "antigravity" not in sys.modules
    unloaded, ok = dspy_internals.try_decode_wire(
        wrap({TAG: "object", "import": "antigravity.Exploit", "fields": {"x": 1}})
    )
    assert ok is True and unloaded == {"x": 1}
    assert "antigravity" not in sys.modules

    popen_fields, ok = dspy_internals.try_decode_wire(
        wrap(
            {
                TAG: "object",
                "import": f"{subprocess.Popen.__module__}.{subprocess.Popen.__qualname__}",
                "fields": {"args": ["echo", "nope"]},
            }
        )
    )
    assert ok is True and popen_fields == {"args": ["echo", "nope"]}
