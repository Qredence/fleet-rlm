"""Retry an action that DSPy could not parse."""

import dspy
import mlflow
from dspy import AdapterParseError

from ..dspy_internals import adapter_fallback_scope

_CORRECTIVE_XML_INSTRUCTIONS = (
    "The previous action could not be parsed. Regenerate the same action using the exact "
    "XML output fields described below. Put Python, including any workspace tool or SUBMIT "
    "call, inside <code> and </code>. Do not emit provider tool-call markup or an outer "
    "Markdown fence."
)


def _is_deepseek_v41_flash(model: str) -> bool:
    return model.rsplit(":", 1)[-1].rsplit("/", 1)[-1] == "deepseek-v4.1-flash"


class WorkspaceAdapter(dspy.XMLAdapter):
    """Keep normal DSPy fallback and correct only terminal native action parse failures."""

    def __init__(self) -> None:
        super().__init__(use_native_function_calling=True)
        self._correction = dspy.XMLAdapter(
            use_native_function_calling=True, use_json_adapter_fallback=False
        )

    def __call__(self, lm, lm_kwargs, signature, demos, inputs):
        if signature.input_fields.keys() != {"history", "variables_info", "iteration"} or (
            signature.output_fields.keys() != {"reasoning", "code"}
        ):
            return super().__call__(lm, lm_kwargs, signature, demos, inputs)

        with adapter_fallback_scope() as progress:
            try:
                return super().__call__(lm, lm_kwargs.copy(), signature, demos, inputs)
            except AdapterParseError as failure:
                if progress.emitted:
                    raise
                # DeepSeek can emit DSML even after the ordinary JSON fallback.
                # Request constrained JSON only on that observed terminal failure.
                dsml = (
                    _is_deepseek_v41_flash(lm.model)
                    and "response_format" not in (getattr(lm, "supported_params", None) or ())
                    and isinstance(failure.lm_response, str)
                    and "<｜DSML｜" in failure.lm_response
                )
                span = mlflow.get_current_active_span()
                key = (
                    "fleet.rlm.corrective_json_retry" if dsml else "fleet.rlm.corrective_xml_retry"
                )
                if span is not None:
                    span.set_attribute(key, "attempted")
                try:
                    if dsml:
                        result = dspy.JSONAdapter()(
                            lm,
                            {**lm_kwargs, "response_format": {"type": "json_object"}},
                            signature,
                            demos,
                            inputs,
                        )
                    else:
                        result = self._correction(
                            lm,
                            lm_kwargs,
                            signature.append_instructions(_CORRECTIVE_XML_INSTRUCTIONS),
                            demos,
                            inputs,
                        )
                except AdapterParseError as error:
                    self.on_action_error(error, signature, inputs)
                    raise
                if span is not None:
                    span.set_attribute(key, "recovered")
                return result

    def on_action_error(self, error, signature, inputs) -> None:
        """Attach terminal action evidence in offline evaluation."""
