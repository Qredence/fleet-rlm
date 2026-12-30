"""Shared workflow fixtures, answer checks, and read-only trace helpers."""

import re
from collections import defaultdict
from dataclasses import dataclass

from mlflow import MlflowClient
from mlflow.entities import Span, Trace


@dataclass(frozen=True)
class Case:
    id: str
    lineage: str
    source_trace: str
    answer: str | None
    needs_workspace: bool = False


# Ground truth comes from the test instructions and fixtures. Historical answers
# are deliberately never read by the dataset loader.
CASES = (
    Case(
        "memory-pending",
        "tamarack",
        "tr-b26420d7d06880f5377646d1e4e67bcc",
        "NO SAVED HANDOFF FORMAT",
    ),
    Case(
        "memory-approved",
        "tamarack",
        "tr-8c181126bc3f93609543d2e6aa1d9c6d",
        "TAMARACK-62415 | Avery | READY",
    ),
    Case(
        "birch-valid", "birch", "tr-76ad2a407524d34dbc89fa97198145af", "BIRCH-8062:73"
    ),
    Case(
        "birch-invalid", "birch", "tr-76ad2a407524d34dbc89fa97198145af", "BIRCH INVALID"
    ),
    Case(
        "quartz-valid",
        "quartz",
        "tr-84e4585d9c854df41cc9200c013a8279",
        "QUARTZ-4071\nOWNER=Rowan\nSTATE=BLUE\nSUM=151",
    ),
    Case(
        "quartz-invalid",
        "quartz",
        "tr-3f5e07323c36fe66accb9ab41f1c7ef6",
        "INVALID QUARTZ INPUT",
    ),
    Case("writing", "status-update", "tr-27327f2cc9c6f434eae3a03068b7272a", None),
    Case(
        "missing",
        "missing-ledger",
        "tr-c2113a95c70e36d501d568d26be4f56d",
        "MISSING: no-such-ledger-qa-80417.csv",
        True,
    ),
    Case(
        "history",
        "fennel-witness",
        "tr-683891fde76f75107cf732b245564277",
        "FENNEL-9721-GRAY | WREN-1674-JADE",
        True,
    ),
    Case(
        "isolation",
        "fennel-witness",
        "tr-ba63f9247ea93e4c623cd1d8065773ad",
        "NO SESSION MARKER | NO SESSION FILE",
        True,
    ),
)
WRITING_FACTS = (
    r"search (?:is|remains) (?:currently )?(?:running )?slow",
    r"writes? (?:are|remain) unaffected",
    r"(?:the |our )?next update (?:is|will be|will follow) at 14:00 UTC",
    r"we (?:will|\u2019ll|'ll) (?:provide|share|post|give) (?:the |our )?next update at 14:00 UTC",
)


def answer_passes(answer: str, expected: str | None) -> bool:
    answer = answer.strip()
    if expected is not None:
        return answer == expected
    sentences = re.findall(r"[^.!?]+[.!?]", answer)
    if (
        len(sentences) != 2
        or "".join(sentences) != answer
        or "\n" in answer
        or len(answer.split()) > 28
    ):
        return False
    remaining = answer
    for pattern in WRITING_FACTS:
        remaining = re.sub(pattern, "", remaining, flags=re.IGNORECASE)
    return (
        bool(re.search(WRITING_FACTS[0], answer, re.IGNORECASE))
        and bool(re.search(WRITING_FACTS[1], answer, re.IGNORECASE))
        and any(
            re.search(pattern, answer, re.IGNORECASE) for pattern in WRITING_FACTS[2:]
        )
        and not re.sub(
            r"[\s,.!?;]+|\b(?:but|and|while)\b", "", remaining, flags=re.IGNORECASE
        )
    )


def workspace_trace_root(trace: Trace) -> Span | None:
    run_id = trace.info.tags.get("fleet.run_id")
    return next(
        (
            span
            for span in trace.data.spans
            if (
                span.name == "fleet.rlm.run"
                and span.attributes.get("fleet.depth") == 0
                and span.attributes.get("fleet.run_id") == run_id
            )
            or (
                span.parent_id is None and span.name in {"RLM.forward", "fleet.rlm.run"}
            )
        ),
        None,
    )


def workspace_trace_forward(trace: Trace, root: Span) -> Span | None:
    if root.name == "RLM.forward":
        return root
    return next(
        (
            s
            for s in trace.data.spans
            if s.parent_id == root.span_id and s.name == "RLM.forward"
        ),
        None,
    )


def workspace_trace_usage(trace: Trace, root: Span) -> tuple[dict | None, int]:
    if root.parent_id is None:
        return trace.info.token_usage, sum(
            s.name == "LM.__call__" for s in trace.data.spans
        )

    children = defaultdict(list)
    for span in trace.data.spans:
        children[span.parent_id].append(span)
    pending = list(children[root.span_id])
    model_calls = 0
    while pending:
        span = pending.pop()
        model_calls += span.name == "LM.__call__"
        pending.extend(children[span.span_id])

    forward = workspace_trace_forward(trace, root)
    usage = (
        forward.attributes.get("mlflow.chat.tokenUsage")
        if forward is not None
        else None
    )
    return usage, model_calls


def workspace_trace_task(client: MlflowClient, trace_id: str) -> str:
    trace = client.get_trace(trace_id)
    root = workspace_trace_root(trace) if trace is not None else None
    if (
        root is None
        or not isinstance(root.inputs, dict)
        or not isinstance(root.inputs.get("task"), str)
    ):
        raise ValueError(f"Missing RLM task in source trace {trace_id}")
    return root.inputs["task"]
