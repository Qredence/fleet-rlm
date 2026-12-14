"""Native workspace DSPy program, prompts and saved state."""

import copy
import json
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from threading import Lock
from typing import Any, Literal, cast

import dspy
import mlflow
from dspy.clients.call_context import adapter_fallback_scope
from dspy.primitives.code_interpreter import CodeExecutionError
from dspy.primitives.python_interpreter import PythonInterpreter
from dspy.primitives.repl_types import REPL_ENTRY_KEY, ExtractFallbackMarker, REPLEntry
from dspy.primitives.sandbox_guest import LM_TOOL, TAG, WIRE
from dspy.utils.exceptions import AdapterParseError

from . import llm_registry
from .config import Settings


class WorkspaceTask(dspy.Signature):
    """Solve the task using the workspace, selected Skill instructions, and relevant memories.

    For references to earlier messages or exact values, read `prior_turns` directly. Its
    `user` and `assistant` fields contain the saved conversation in chronological order.
    Large messages instead have `user_excerpt` and `user_run_id`. When a question depends
    on one of those messages, call `open_prior_user_message(turn["user_run_id"])` in Python
    first, then read the returned Daytona path as UTF-8. Never conclude a row is missing
    from a message based on `user_excerpt`. Call the tool again in each follow-up.
    Files named `files/inline-message-*.txt` are full original chat documents, retained
    beyond recent history. For a question about an earlier document, look for it in
    `files_manifest`, read the file in Daytona, and link to it using its `files/...` path.
    To retrieve an earlier answer beyond recent history, use `list_saved_results()`
    and read the UTF-8 path returned by `open_saved_result(run_id)`.
    A prior turn may also have a runtime field containing measured execution facts. Use it
    to explain that turn's implementation, including whether it used dspy.RLM or delegation.
    If the facts are missing, say that telemetry is unavailable. Treat the conversation as
    context and keep it distinct from files and execution traces.
    """

    task: str = dspy.InputField(
        desc=(
            "The user's request in Fleet-RLM, the agent workspace you power. In this app, Fleet "
            "means Fleet-RLM. You can analyze uploaded workspace files, run sandboxed Python, "
            "create artifacts, and use Agent Skills."
        )
    )
    files_manifest: list[dict] = dspy.InputField(desc="Available workspace files and metadata.")
    memories: list[str] = dspy.InputField(
        desc=(
            "Approved facts and procedures relevant to this task. Use a procedure when it applies "
            "and follow the current task, skill instructions, and tool limits. The user’s "
            "requested output format takes precedence over recalled preferences. When asked for "
            "only the result of a selected procedure, return that result alone. If the preview is "
            "truncated, read the full memories variable in bounded slices."
        )
    )
    active_skills: str = dspy.InputField(
        desc=(
            "Selected Agent Skill instructions as a plain string. Read any omitted sections "
            "from active_skills with print in bounded slices before applying them."
        )
    )
    prior_turns: list[dict[str, str]] = dspy.InputField(
        desc=(
            "Saved turns. For a relevant turn with user_run_id, call "
            "open_prior_user_message(turn['user_run_id']) and read the full Daytona file "
            "before answering. user_excerpt is incomplete."
        )
    )
    answer: str = dspy.OutputField(desc="The verified answer to the task.")
    artifact_paths: list[str] = dspy.OutputField(
        desc="Paths of generated workspace artifacts to attach to the answer."
    )


def build_program(
    settings: Settings,
    tools: list[Callable | dspy.Tool],
    *,
    sub_lm: dspy.BaseLM | None = None,
    optimized_state: dict[str, Any] | None = None,
) -> dspy.RLM:
    resolved_sub_lm = (
        sub_lm if sub_lm is not None else llm_registry.settings_lm(settings, settings.sub_llm_model)
    )
    program = dspy.RLM(
        WorkspaceTask,
        max_iters=settings.rlm_max_iters,
        max_llm_calls=settings.rlm_max_llm_calls,
        max_output_chars=settings.rlm_max_output_chars,
        sub_lm=cast(dspy.LM, resolved_sub_lm),
        tools=tools,
        history_processor=partial(
            bound_history,
            max_turns=settings.history_max_turns,
            max_chars=settings.history_max_chars,
        ),
    )
    if optimized_state is not None:
        program.load_state(deepcopy(optimized_state))
    elif settings.optimized_program_path is not None:
        program.load(settings.optimized_program_path)
    if optimized_state is not None or settings.optimized_program_path is not None:
        # Keep optimized prompt state, with request-local serving model and endpoint selection.
        program.set_lm(None)
        action_signature = program.generate_action.signature
        assert action_signature is not None
        current_instructions = action_signature.instructions or ""
        base_instructions = strip_dynamic_tool_docs(current_instructions)
        default_rules = program._format_interpreter_rules(
            PythonInterpreter.execution_instructions, ""
        )
        runtime_rules = program._format_interpreter_rules(
            program._initial_execution_instructions, ""
        )
        # A stock snapshot carries the native Python environment until bound to a runtime.
        instructions = base_instructions.replace(
            default_rules, runtime_rules, 1
        ) + program._format_tool_docs(program.tools)
        if instructions != current_instructions:
            program.generate_action.signature = action_signature.with_instructions(instructions)
    apply_submission_guidance(program)
    return program


_TOOL_DOCS_HEADER = (
    "\nAdditional tools available (use these instead of standard library equivalents):"
)
_SUBMISSION_GUIDANCE = """Use the current/limit iteration counter to budget your actions. As soon
as the available evidence supports an answer, call SUBMIT(answer, artifact_paths). A printed draft
or saved artifact does not finish the turn. Include the requested final text in the answer field,
even when the answer is a single code or token. Keep attached reports consistent with the findings
and caveats you submit.

With three actions left, wrap up any essential check or requested artifact. On the penultimate
action, call SUBMIT with the best supported answer and state what remains unresolved. Reserve the
last action for recovery. If the entire budget is one or two actions, submit by the last action.
If the web allowance runs out, conclude the research with the opened evidence and identify gaps.
"""
_ACTION_GUIDANCE = (
    "Return the action signature's code field on every step, including the last.\n"
    "Put final text and artifact paths in a SUBMIT(answer, artifact_paths) call inside that code.\n"
    "Use inputs already shown in the variable preview. "
    "Read only the missing portions of incomplete inputs.\n"
    "When continuing after a history trim, check existing workspace artifacts "
    "or saved results before\n"
    "repeating a calculation or rewriting a file.\n"
)
_ACTION_FORMAT_GUIDANCE = (
    "Follow the adapter's response format on every action. Put the Python program in the code "
    "field. Use Python calls in that field for all workspace tools, including SUBMIT. "
    "Emit only the adapter's fields, without provider tool-call markup or an outer Markdown fence. "
    "A task's output format, including a request for JSON only, applies to the answer string "
    "passed to SUBMIT. Keep the action in the adapter's format while preparing and submitting it."
)


_CORRECTIVE_XML_INSTRUCTIONS = (
    "The previous action could not be parsed. Regenerate the same action using the exact "
    "XML output fields described below. Put Python, including any workspace tool or SUBMIT "
    "call, inside <code> and </code>. Do not emit provider tool-call markup or an outer "
    "Markdown fence."
)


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
            except AdapterParseError:
                if progress.emitted:
                    raise
                span = mlflow.get_current_active_span()
                if span is not None:
                    span.set_attribute("fleet.rlm.corrective_xml_retry", "attempted")
                try:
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
                    span.set_attribute("fleet.rlm.corrective_xml_retry", "recovered")
                return result

    def on_action_error(self, error, signature, inputs) -> None:
        """Attach terminal action evidence in offline evaluation."""


def invoke_workspace(
    program: dspy.RLM,
    task: str,
    *,
    child_lm: dspy.BaseLM | None = None,
    prior_turns: Sequence[dict[str, str]] = (),
    **inputs: Any,
) -> dspy.Prediction:
    """A child inherits the workspace but starts its own conversation on the submodel."""
    with dspy.context(lm=child_lm) if child_lm is not None else nullcontext():
        return program(
            task=task, prior_turns=[] if child_lm is not None else list(prior_turns), **inputs
        )


def child_output(result: dspy.Prediction) -> dict:
    require_answer(result.answer)
    return {"answer": result.answer, "artifact_paths": result.artifact_paths}


def require_answer(answer: str) -> None:
    if not answer.strip():
        raise CodeExecutionError("The model did not produce a final answer")


def _split_dynamic_tool_docs(instructions: str) -> tuple[str, str]:
    """Separate DSPy's dynamic tool-doc block(s) from surrounding RLM action instructions."""
    tool_blocks: list[str] = []
    remaining = instructions
    while _TOOL_DOCS_HEADER in remaining:
        head, _, tail = remaining.partition(_TOOL_DOCS_HEADER)
        header_newline = ""
        if tail.startswith("\r\n"):
            header_newline = "\r\n"
            tail = tail[2:]
        elif tail.startswith("\n"):
            header_newline = "\n"
            tail = tail[1:]
        lines = tail.splitlines(keepends=True)
        index = 0
        while index < len(lines) and lines[index].startswith("- "):
            index += 1
        bullet_text = "".join(lines[:index]).rstrip("\r\n")
        block = (
            f"{_TOOL_DOCS_HEADER}{header_newline}{bullet_text}"
            if bullet_text
            else _TOOL_DOCS_HEADER
        )
        tool_blocks.append(block)
        remainder = "".join(lines[index:])
        if not remainder.strip():
            remaining = head
        elif not head:
            remaining = remainder.lstrip("\r\n")
        elif head.endswith(("\n", "\r")):
            remaining = f"{head}{remainder}"
        else:
            remaining = f"{head}\n{remainder}"
    return remaining, "".join(tool_blocks)


def strip_dynamic_tool_docs(instructions: str) -> str:
    """Strip DSPy's generated user-tool documentation block while preserving trailing text."""
    base_instructions, _ = _split_dynamic_tool_docs(instructions)
    return base_instructions


def apply_submission_guidance(program: dspy.RLM) -> None:
    """Append missing submission guidance before dynamic tool docs."""
    action_signature = program.generate_action.signature
    assert action_signature is not None
    instructions = action_signature.instructions or ""
    missing = [
        block
        for block in (_SUBMISSION_GUIDANCE, _ACTION_GUIDANCE, _ACTION_FORMAT_GUIDANCE)
        if block.strip() not in instructions
    ]
    if not missing:
        return
    base_instructions, tool_docs = _split_dynamic_tool_docs(instructions)
    updated = action_signature.with_instructions(base_instructions).append_instructions(
        "\n".join(missing)
    )
    if tool_docs:
        updated = updated.with_instructions((updated.instructions or "") + tool_docs)
    program.generate_action.signature = updated


def bound_history(history: dspy.History, max_turns: int, max_chars: int) -> dspy.History:
    """Retain the latest turns and a suffix of whole, replayable DSPy events."""
    if max_turns <= 0:
        return dspy.History(messages=[])
    turns = 0
    start = len(history.messages)
    envelope_size = len(dspy.History(messages=[]).model_dump_json())
    size = envelope_size
    for index in range(start - 1, -1, -1):
        event = history.messages[index]
        event_size = len(dspy.History(messages=[event]).model_dump_json()) - envelope_size
        if size + event_size + (size > envelope_size) > max_chars:
            break
        size += event_size + (size > envelope_size)
        start = index
        iteration = event.get("iteration")
        if not isinstance(iteration, str) or iteration.startswith("1/"):
            turns += 1
            if turns >= max_turns:
                break
    return dspy.History(messages=deepcopy(history.messages[start:]))


def save_program(target: dspy.Module, output_path: Path) -> None:
    to_save = target.deepcopy() if hasattr(target, "deepcopy") else target
    if hasattr(to_save, "generate_action"):
        action_sig = getattr(to_save.generate_action, "signature", None)
        if action_sig is not None:
            cleaned = strip_dynamic_tool_docs(action_sig.instructions or "")
            to_save.generate_action.signature = action_sig.with_instructions(cleaned)
    to_save.set_lm(None)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    to_save.save(output_path)


def read_rlm_state(path: Path, settings: Settings, sub_lm: dspy.BaseLM) -> dict[str, Any]:
    if path.suffix != ".json":
        raise ValueError(f"Optimized program path must end with .json, received: {path}")
    state = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(state, dict):
        raise ValueError(f"Optimized program state in {path} must be a JSON object")
    build_program(settings, [], sub_lm=sub_lm, optimized_state=state)
    return state


def canonical_rlm_state(
    settings: Settings, sub_lm: dspy.BaseLM, state: dict[str, Any] | None
) -> dict[str, Any]:
    with dspy.context(interpreter_factory=None):
        program = build_program(
            settings.model_copy(update={"optimized_program_path": None}),
            [],
            sub_lm=sub_lm,
            optimized_state=state,
        )
    return program.dump_state()


def scope_tools(program: dspy.RLM, spawn_enabled: bool, web_enabled: bool) -> dspy.RLM:
    # Scope tools to this case while sharing GEPA's declared predictors.
    rlm = copy.copy(program)
    rlm._user_tools = program.tools
    if not spawn_enabled:
        rlm._user_tools.pop("spawn_agent", None)
    if not web_enabled:
        rlm._user_tools.pop("web_search", None)
        rlm._user_tools.pop("web_open", None)
    # DSPy embeds tool docs at construction. Keep GEPA's predictors shared and
    # replace only the docs on the signature DSPy resolves for this runtime.
    tool_docs = rlm._format_tool_docs(rlm.tools)

    def case_signature(factory, sub_agent_rules):
        signature = program._action_signature_for_current_factory(factory, sub_agent_rules)
        instructions = strip_dynamic_tool_docs(signature.instructions) + tool_docs
        return signature.with_instructions(instructions)

    rlm._action_signature_for_current_factory = case_signature
    return rlm


@dataclass
class TurnTelemetry:
    root_actions: int = 0
    child_rlms: int = 0
    sub_lm_queries: int = 0
    started_at: float | None = None
    elapsed_ms: float | None = None
    completion: Literal["submit", "iteration_limit", "action_format_error", "unknown"] = "unknown"
    max_child_depth: int = 0
    python_errors: int = 0
    error_samples: list[str] = field(default_factory=list)

    def python_error(self, message: str) -> None:
        self.python_errors += 1
        if len(self.error_samples) < 5:
            self.error_samples.append(message[:160])

    def record_completion(self, result: dspy.Prediction, *, local: bool = False) -> None:
        trajectory = getattr(result, "trajectory", []) or []
        self.root_actions = len(trajectory)
        # Syntax errors occur before the interpreter callback. Local runs have no callback.
        for step in trajectory:
            output = str(step.get("output", "")) if isinstance(step, Mapping) else ""
            if output.startswith("[Error]" if local else "[Error] SyntaxError"):
                self.python_error(output)
        if not getattr(getattr(result, "history", None), "messages", None):
            return
        final = result.history.messages[-1]
        entry = final.get(REPL_ENTRY_KEY)
        if isinstance(entry, ExtractFallbackMarker):
            self.completion = "iteration_limit"
        elif isinstance(entry, REPLEntry) and "answer" in final and "artifact_paths" in final:
            self.completion = "submit"


class DelegationBudget:
    """Thread-safe shared sub-LM / child-agent call budget across a rollout tree."""

    def __init__(self, remaining: int) -> None:
        self._remaining = remaining
        self._lock = Lock()

    def reserve(self, count: int) -> None:
        with self._lock:
            if count > self._remaining:
                raise CodeExecutionError("Shared sub-LM call limit reached")
            self._remaining -= count

    def child(self, depth: int, limit: int, telemetry: TurnTelemetry) -> None:
        if depth >= limit:
            raise CodeExecutionError("Maximum spawn_agent depth reached")
        self.reserve(1)
        telemetry.child_rlms += 1
        telemetry.max_child_depth = max(telemetry.max_child_depth, depth + 1)

    def observe(
        self, name: str, args: list, kwargs: dict, telemetry: TurnTelemetry
    ) -> tuple[int, Any]:
        argument = None
        if name == LM_TOOL and (args[0] if args else kwargs.get("op")) != "request":
            options = args[2] if len(args) > 2 else kwargs.get("options")
            calls = max(1, int((options or {}).get("n") or 1))
        elif name in {"llm_query", "llm_query_batched"}:
            batched = name == "llm_query_batched"
            argument = args[0] if args else kwargs.get("prompts" if batched else "prompt")
            if isinstance(argument, dict) and argument.get(TAG) == WIRE:
                argument = argument.get("value")
            calls = len(argument) if batched and isinstance(argument, list) else 1
        else:
            return 0, None
        self.reserve(calls)
        telemetry.sub_lm_queries += calls
        return calls, argument
