"""Read an action's Python when the model puts it in the wrong wrapper."""

import inspect
import re

import dspy
from dspy import AdapterParseError

# DeepSeek's tool-call markup around the code field. Other tool names, such as an invented
# `repl_output`, and other parameters, such as a shell `command`, are not Python to run.
_DSML_OPEN = re.compile(
    r'\A[^<]*<｜+DSML｜+ ?calls>\s*<｜+DSML｜+ ?invoke name="code"[^>]*>\s*'
    r'(?:<｜+DSML｜+ ?parameter name="(?:code|content|input)"[^>]*>)?'
)
_DSML_CLOSE = re.compile(r"(?:</code>\s*)?(?:</｜+DSML｜+ ?(?:parameter|invoke|calls)>\s*){1,3}\Z")
# Only a reply that is one Python block. Prose around a block can claim a result nobody computed.
_FENCE = re.compile(r"\A\s*```(?:python|py)[ \t]*\n((?:(?!```).)*)```\s*\Z", re.DOTALL)
_XML_PARSE = inspect.unwrap(dspy.XMLAdapter.parse)
_JSON_PARSE = inspect.unwrap(dspy.JSONAdapter.parse)


def _as_xml(signature, reply: str) -> str:
    """Put wrapped code in the <code> field, or return the reply unchanged."""
    if "code" not in signature.output_fields:
        return reply
    if fence := _FENCE.match(reply):
        return f"<code>\n{fence[1].rstrip()}\n</code>"
    text = _DSML_CLOSE.sub("\n</code>", _DSML_OPEN.sub("<code>\n", reply))
    return reply if "｜DSML｜" in text else text


class _JSONFallback(dspy.JSONAdapter):
    def parse(self, signature, completion):
        try:
            return _JSON_PARSE(self, signature, completion)
        except AdapterParseError:
            return _XML_PARSE(dspy.XMLAdapter(), signature, _as_xml(signature, completion))


class WorkspaceAdapter(dspy.XMLAdapter):
    """DSPy's XML adapter and its JSON fallback, both able to read wrapped code."""

    def __init__(self) -> None:
        super().__init__(use_native_function_calling=True)

    def parse(self, signature, completion):
        return _XML_PARSE(self, signature, _as_xml(signature, completion))

    def _make_json_adapter_fallback(self) -> dspy.JSONAdapter:
        return _JSONFallback(use_native_function_calling=True)
