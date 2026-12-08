"""Pinned public OOLONG cases and official answer scoring."""

import ast
import hashlib
import io
import re
from collections import Counter

import httpx
import pyarrow.parquet as pq

REPO = "oolongbench/oolong-synth"
REVISION = "81d2f8d9349f6ff329d695f9be494051e9f05cb9"
# One categorical and one numeric question for each source and length.
# The eight questions use distinct context windows.
ROW_IDS = {
    113010009,
    113010038,
    114010015,
    114010038,
    13000023,
    13000034,
    14000012,
    14000055,
}
FILE = "context.txt"


def score_answer(answer: str, gold: int | str) -> tuple[str, bool, float]:
    """Apply the upstream OOLONG-synth parser and scorer for labels and counts."""
    if ":" in answer:
        parsed = (
            answer.rsplit(":", 1)[1].strip().translate(str.maketrans("", "", "*[]"))
        )
    else:
        parsed = (
            answer if len(answer) < 20 else answer.split()[-1] if answer.split() else ""
        )
    if parsed == str(gold):
        return parsed, True, 1.0
    if isinstance(gold, int):
        try:
            error = abs(int(parsed) - gold)
        except ValueError:
            return parsed, False, 0.0
        return parsed, error == 0, 0.75**error
    return parsed, False, 0.0


def verify_gold(row):
    # Recompute from the labeled records and compare each stripped record to the model input.
    context = row["context_window_text"]
    raw_records = [
        line.strip() for line in context.splitlines() if line.startswith("Date: ")
    ]
    labeled = [
        line.rsplit(" || Label: ", 1)
        for line in row["context_window_text_with_labels"].splitlines()
        if line.startswith("Date: ")
    ]
    expected_count = re.search(r"across all (\d+) examples", context)
    if (
        expected_count is None
        or len(labeled) != int(expected_count[1])
        or [record.strip() for record, _ in labeled] != raw_records
    ):
        raise ValueError(f"OOLONG source alignment failed for row {row['id']}")
    counts = Counter(label.strip() for _, label in labeled)
    question = row["question"]
    task = row["task"]
    if task == "TASK_TYPE.NUMERIC_ONE_CLASS":
        label = re.search(r"classified as label '([^']+)'", question)
        if label is None or label[1] not in counts:
            raise ValueError(f"Unknown count task for row {row['id']}")
        recalculated = counts[label[1]]
    elif task in {"TASK_TYPE.MOST_FREQ", "TASK_TYPE.LEAST_FREQ"}:
        extreme = (
            max(counts.values()) if task.endswith("MOST_FREQ") else min(counts.values())
        )
        labels = [label for label, count in counts.items() if count == extreme]
        if len(labels) != 1:
            raise ValueError(f"Ambiguous label task for row {row['id']}")
        recalculated = labels[0]
    else:
        raise ValueError(f"Unsupported task {task}")
    gold = ast.literal_eval(row["answer"])
    if gold != [recalculated]:
        raise ValueError(f"OOLONG source answer mismatch for row {row['id']}")
    return recalculated, dict(counts)


def freeze():
    rows = []
    for shard in (1, 3):
        file = f"data/validation-{shard:05d}-of-00009.parquet"
        url = f"https://huggingface.co/datasets/{REPO}/resolve/{REVISION}/{file}"
        response = httpx.get(url, follow_redirects=True, timeout=30)
        response.raise_for_status()
        table = pq.read_table(
            io.BytesIO(response.content), filters=[("id", "in", list(ROW_IDS))]
        )
        for row in table.to_pylist():
            expected, counts = verify_gold(row)
            context = row["context_window_text"]
            rows.append(
                {
                    "id": row["id"],
                    "dataset": row["dataset"],
                    "context_len": row["context_len"],
                    "window_id": row["context_window_id"],
                    "question": row["question"],
                    "gold": expected,
                    "source_counts": counts,
                    "context_sha256": hashlib.sha256(context.encode()).hexdigest(),
                    "context": context,
                }
            )
    if (
        len(rows) != 8
        or {row["id"] for row in rows} != ROW_IDS
        or len({(row["dataset"], row["window_id"]) for row in rows}) != 8
        or Counter((row["context_len"], isinstance(row["gold"], int)) for row in rows)
        != Counter(
            {(size, numeric): 2 for size in (8192, 16384) for numeric in (True, False)}
        )
    ):
        raise ValueError("Frozen OOLONG sample does not match the eight-case design")
    return sorted(rows, key=lambda row: row["id"])
