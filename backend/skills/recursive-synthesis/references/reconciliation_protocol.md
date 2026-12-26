# Multi-Source Reconciliation & Delegation Protocol

## 1. Claim Ledger & Reconciliation Rules

Record every extracted figure in a normalized ledger before reconciling:

```python
claim = {
    "metric": "units_shipped",
    "value": 42,
    "unit": "units",
    "period": "Q1",
    "scope": "gross_before_returns",
    "source": "shipping.txt",
    "location": "line 1",
}
```

Classify cross-source differences strictly:
1. **Agreed**: Same scope, period, unit, and value across sources.
2. **Scope-reconciled**: Different values explained by a documented adjustment linking scopes (e.g., `gross 42 - documented returns 2 = net 40`). Report both raw figures and the documented bridge.
3. **Unresolved conflict**: Conflicting figures for the same scope/period with no corroborating inspection or tie-breaking evidence (e.g., damage count `2` in `shipping.txt` vs `4` in `returns.txt` with no inspection). Keep the resolved field as Python `None` (JSON `null`) and state the conflicting values and sources explicitly.

## 2. Bounded `llm_query_batched` Chunking & Selective Retry

For large archives (dozens of memos, transcripts, or interviews):

```python
import json


def chunk_text(text: str, max_chars: int = 6000) -> list[tuple[int, str]]:
    chunks, start, idx = [], 0, 1
    while start < len(text):
        end = min(len(text), start + max_chars)
        if end < len(text):
            split = text.rfind("\n", start, end)
            if split > start + max_chars // 2:
                end = split
        chunks.append((idx, text[start:end]))
        start = end
        idx += 1
    return chunks


prompts = [
    f"Chunk {cid}. Extract JSON list of {{source_id, claim, value, unit, date}} only from this text:\n{body}"
    for cid, body in chunks
]
# Keep batch sizes bounded (e.g. 6-10 chunks per call) to stay readable and debuggable.
responses = llm_query_batched(prompts)

parsed, failed_indices = [], []
for i, raw in enumerate(responses):
    try:
        parsed.append(json.loads(raw))
    except Exception:
        failed_indices.append(i)

# Retry only failed items once with a stricter formatting prompt; record remaining gaps.
```

## 3. Child-Agent Delegation (`dspy.RLM`) & Parent Verification Gate

When subtasks require independent multi-step file reading or policy checks, delegate them with `dspy.RLM("task -> summary", max_iters=6)(task=...)`:
1. Assign each child a **unique output path** under `/workspace/artifacts` (e.g. `artifacts/east_summary.json`, `artifacts/west_summary.json`) and exact JSON schema so children never overwrite each other.
2. Remember children share workspace files and the turn's LLM call budget — keep child prompts concise and scoped to their own input files.
3. **Always verify every child artifact in the parent before merging**:

```python
import json
from pathlib import Path

east = json.loads(Path("/workspace/artifacts/east_summary.json").read_text(encoding="utf-8"))
west = json.loads(Path("/workspace/artifacts/west_summary.json").read_text(encoding="utf-8"))
# Cross-check against raw inputs or policy rules before computing merged fields:
raw_total = east["east_minutes"] + west["west_minutes"]
merged = {
    "east_minutes": east["east_minutes"],
    "west_minutes": west["west_minutes"],
    "raw_total_minutes": raw_total,
    "summary_reported_minutes": summary_reported,
    "conflict_minutes": raw_total - summary_reported,
}
Path("/workspace/artifacts/reconciled_outages.json").write_text(
    json.dumps(merged, indent=2) + "\n", encoding="utf-8"
)
# Pass json.dumps(merged) to SUBMIT when JSON-only output is requested.
```
