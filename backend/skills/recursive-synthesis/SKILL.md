---
name: recursive-synthesis
description: Compare conflicting text/log sources to explain incompatible counts, reconcile scope differences, or flag unresolvable claims; also decompose multi-file investigations or large archives via child agents or batched chunks. Not for recomputing single-table totals against a saved report.
---

## Claim ledger & reconciliation
Do not print `references/` files unless stuck; keep root actions minimal. Record each claim as `(source, location, unit, period, scope, value)` before comparing. Compare like quantities only. Reconcile gross vs net counts only through documented adjustments (e.g., returns); incompatible counts without corroborating evidence remain unresolved — never average or guess.

## Batched chunking (`llm_query_batched`)
Split large archives into bounded semantic chunks with source/chunk IDs. Call `llm_query_batched` with compact structured prompts, retry failed or malformed items selectively when worthwhile, and report any remaining evidence gaps.

## Child delegation (`spawn_agent`) & verification
Use `spawn_agent(task)` for subtasks needing independent multi-step workspace investigations. Children share workspace files and the turn call budget, so assign each child a **distinct artifact path** under `/workspace/artifacts` and explicit JSON schema. In the parent, open and independently verify every child artifact against raw inputs and policy rules before merging or submitting.

## Output & unresolved values
For JSON deliverables, build a Python dict with the exact requested keys, keep unresolved claims as Python `None` (JSON `null`), save any requested merged artifact under `/workspace/artifacts`, and pass `json.dumps(result)` to `SUBMIT`.
