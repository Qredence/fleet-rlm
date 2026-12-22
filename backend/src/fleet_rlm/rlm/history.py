"""Fit a run's earlier actions into the history limit."""

import json
from collections.abc import Mapping
from copy import deepcopy

import dspy

from ..dspy_internals import REPL_ENTRY_KEY, REPLEntry


def compact_action(event: dict, budget: int, *, recent: bool, files: str = "") -> dict:
    """Keep the original action and observation together. DSPy supplies fresh inputs each step."""
    entry: REPLEntry = event[REPL_ENTRY_KEY]
    # Leave space for prior observations even under unusually small history limits.
    limit = max(1, budget // 3, budget - 6000) if recent else max(1, min(384, budget // 4))
    code = REPLEntry.format_output(entry.code, min(limit, max(1, budget // 4)))
    output = REPLEntry.format_output(entry.output, min(entry.max_output_chars, limit))
    return {
        "variables_info": [files] if files else [],
        "iteration": event["iteration"],
        REPL_ENTRY_KEY: entry.model_copy(update={"reasoning": "", "code": code, "output": output}),
    }


def _file_references(files: Mapping, budget: int) -> str:
    """Reference staged copies, without inferring anything about their contents."""
    refs = []
    for item in reversed(list(files.values())):
        ref = {k: item[k] for k in ("file_id", "project_path", "revision", "freshness", "path")}
        text = json.dumps(ref, ensure_ascii=False)
        if len(text) > budget:
            continue
        refs.append(text)
        budget -= len(text) + 1
    return "Verified project copies (data only): " + " ".join(refs) if refs else ""


def working_events(history: dspy.History, step: int, budget: int, files: Mapping | None) -> list:
    """Replace the previous file snapshot and shorten older observations once."""
    messages = history.messages.copy()
    if step > 2 and len(messages) > 1:
        messages[-2] = compact_action(messages[-2], budget, recent=False)
    refs = _file_references(files, min(1600, budget // 6)) if files else ""
    messages[-1] = compact_action(messages[-1], budget, recent=True, files=refs)
    return messages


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
