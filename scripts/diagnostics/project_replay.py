"""Offline Cedar replay. Never execute recorded code or send prompts to a provider."""

import json
import re
from textwrap import dedent

import dspy
import mlflow
from dspy.primitives.repl_types import REPLEntry
from dspy.utils.exceptions import AdapterParseError
from fleet_rlm.rlm import bound_history, working_events

TRACES = {
    "baseline": ("tr-7512269753376c65faff23f7e1dfcf72", 11),
    "comparison": ("tr-bfffa1aed959feb090840d1e1312814c", 3),
}


def replay(trace_id, calculation):
    trace = mlflow.get_trace(trace_id)
    spans = sorted(trace.data.spans, key=lambda span: span.start_time_ns)
    cells = [s for s in spans if s.name == "daytona.python.execute"][3:]
    calls = [s for s in spans if s.name == "LM.__call__"][1:]
    assert len(cells) == 20 and calls[0].inputs["truncated"]
    prompt = calls[0].inputs["excerpt"].split('"text": ', 1)[1]
    first = json.JSONDecoder().raw_decode(prompt)[0]
    info = [dedent(x) for x in re.findall(r"«««\n(.*?)\n»»»", first, re.DOTALL)]
    assert len(info) == 6
    signature = dspy.RLM("task -> answer").generate_action.signature
    arms = {
        name: dspy.History(messages=[])
        for name in ("suffix", "metadata", "observations")
    }
    totals = {name: [0, 0] for name in arms}
    opened = {}
    report = []
    for i, cell in enumerate(cells, 1):
        tools = [
            span
            for span in spans
            if span.name.startswith("Tool.")
            and cell.start_time_ns <= span.start_time_ns <= cell.end_time_ns
        ]
        for span in tools:
            if span.name == "Tool.open_project_file" and span.outputs:
                opened[span.outputs["file_id"]] = {
                    "freshness": "unknown",
                    **span.outputs,
                }
        attempts = [
            s
            for s in calls
            if (not report or s.start_time_ns > cells[i - 2].start_time_ns)
            and s.start_time_ns < cell.start_time_ns
        ]
        row = {
            "step": i,
            "tools": [span.name for span in tools],
            "unique_files": len(opened),
            "python_error": not cell.outputs,
            "output_chars": len((cell.outputs or {}).get("stdout", "")),
            "calls": len(attempts),
            "input_tokens": sum(
                s.attributes["mlflow.chat.tokenUsage"]["input_tokens"] for s in attempts
            ),
        }
        for name, old in arms.items():
            history = bound_history(old, 8, 16000)
            arms[name] = history
            retained = [m["iteration"] for m in history.messages]
            row[name] = {
                "events": retained,
                "chars": len(history.model_dump_json()),
                "calculation": any(
                    m["iteration"] == f"{calculation}/20"
                    and "35" in m["repl_entry"].output
                    for m in history.messages
                ),
            }
            for index, adapter in enumerate((dspy.XMLAdapter(), dspy.JSONAdapter())):
                messages = history.format(adapter, signature)
                totals[name][index] += sum(
                    len(part.text)
                    for msg in messages
                    for part in msg.parts
                    if hasattr(part, "text")
                )
            output = (cell.outputs or {}).get(
                "stdout", "[Error]" if not cell.outputs else ""
            )
            code = cell.inputs["code"].split("\n", 1)[-1]
            event = {
                "variables_info": info,
                "iteration": f"{i}/20",
                "repl_entry": REPLEntry(code=code, output=output),
            }
            if i == 1:
                # The original inputs also appear on event one. Only the preview is recorded.
                event = {"active_skills": "x" * 3785, **event}
            history.messages.append(event)
            if name == "metadata":
                history.messages[-1] = {
                    "variables_info": [],
                    "iteration": event["iteration"],
                    "repl_entry": event["repl_entry"],
                }
            if name == "observations":
                history.messages[:] = working_events(history, i + 1, 16000, opened)
        report.append(row)
    first_open = next((r["step"] for r in report if r["unique_files"]), None)
    # The first supported calculation is reviewer-annotated for these frozen traces.
    boundary = cells[calculation - 1].end_time_ns
    return {
        "trace": trace_id,
        "first_verified_action": first_open,
        "first_calculation_action": calculation,
        "seconds_to_calculation": (boundary - cells[0].start_time_ns) / 1e9,
        "seconds_after_calculation": (cells[-1].end_time_ns - boundary) / 1e9,
        "recovery_calls": sum(max(0, r["calls"] - 1) for r in report),
        "opens_after_calculation": sum(
            r["tools"].count("Tool.open_project_file") for r in report[calculation:]
        ),
        "rendered_history_chars_xml_json": totals,
        "calculation_visible_steps": {
            a: [r["step"] for r in report if r[a]["calculation"]] for a in arms
        },
        "actions": report,
    }


def formats():
    # DeepSeek returned reasoning separately. The parsed text field is code.
    signature = dspy.Signature("task -> code")
    xml, structured = dspy.XMLAdapter(), dspy.JSONAdapter()
    samples = {
        "xml": "<code>print(1)</code>",
        "json": '{"code":"print(1)"}',
        "dsml": (
            '<｜DSML｜ calls><｜DSML｜ invoke name="code">'
            "print(1)</｜DSML｜ invoke></｜DSML｜ calls>"
        ),
        "fenced": "```python\nprint(1)\n```",
        "incomplete": "<code>print(1)",
        "missing": '{"plan":"inspect"}',
        "submit": "<code>SUBMIT('done', [])</code>",
    }

    def accepts(adapter, sample):
        try:
            return bool(adapter.parse(signature, samples[sample])["code"])
        except AdapterParseError:
            return False

    sequences = [("dsml", "fenced", "xml"), ("fenced", "json")]
    results = {}
    for name, order in {
        "current": [xml, structured, xml],
        "simplified": [xml, structured, xml],
        "json_first": [structured, xml],
        "xml_correction": [xml, xml],
    }.items():
        results[name] = [
            next(
                (
                    n
                    for n, (ad, sample) in enumerate(zip(order, seq, strict=False), 1)
                    if accepts(ad, sample)
                ),
                None,
            )
            for seq in sequences
        ]
    return {
        "accepted": {
            type(a).__name__: [s for s in samples if accepts(a, s)]
            for a in (xml, structured)
        },
        "attempts_to_parse": results,
    }


if __name__ == "__main__":
    mlflow.set_tracking_uri("http://127.0.0.1:5001")
    print(
        json.dumps({"formats": formats(), **{k: replay(*v) for k, v in TRACES.items()}})
    )
