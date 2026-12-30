# Evaluation and optimization

Fleet can score and improve three programs with DSPy: the agent, the skill selector and the
memory gate. The **Optimization** page and `fleet-rlm optimize` run the same code and list
their runs together.

## Score or improve a program

From `backend/`, with a configured `.env`:

```bash
uv run fleet-rlm optimize agent --evaluate   # score the version in use
uv run fleet-rlm optimize memory             # tune it, then compare on held-out cases
```

The programs are `agent`, `skills` and `memory`. `--dataset FILE.jsonl` replaces Fleet's own
cases, `--model` picks another model, and `--budget` sets how long the agent's search runs:
`quick` scores about 150 answers with 10 validation cases, and `light`, the default, about 790.
Ctrl+C stops the run and deletes its sandboxes. Open a run on the page to see which cases got
better or worse and what changed. Chats use a new version once you choose **Use this version**.

Training cases teach, validation cases pick the winner, and held-out cases give the score you
see. The agent uses `dspy.GEPA`. The two gates use DSPy's ReAnchor, need no validation cases,
and keep their thresholds only for the exact decision model they were tuned with. Editing a
skill's description also resets that skill to the default threshold until you run **Optimize**
for the **Skill selector** and choose the new version. `MemoryGate` v2 calibration checks its
criteria digest as well, so legacy v1 rows or changed gate criteria fall back to defaults until
you re-tune and choose the new version. If chats use none of a version's thresholds, the page
explains why. Fleet compares the resolved decision model with the one saved during tuning.
The built-in agent set has 11 held-out cases, so one case moves the score by 9 points.
Read the case list before you trust a small change.

## Write a dataset

A dataset is a JSONL file of up to 10 MiB with one case per line. Fleet's own are in
[`eval_datasets/`](../backend/eval_datasets/): `agent.jsonl`, `skills.jsonl` and `memory.jsonl`.
[The row models](../backend/src/fleet_rlm/datasets/rows.py) define the fields.

| Program | A case needs | It can also have |
| --- | --- | --- |
| `agent` | `task`, and an `answer` or a `verifier` | `input_files`, `web_fixtures`, `skill_names`, `memories`, `prior_turns`, `project_instructions`, `max_expected_actions` |
| `skills` | `task` and `expected_skill` (`null` for none) | `secondary_skills`, `pinned_skills`, `forbidden_skills`, `workspace_files`, `prior_turns`, `project` |
| `memory` | `task`, `answer` and `worth_saving` | `action`, `existing_memories` |

Give every case a `split` (`train`, `val` or `holdout`) or none, and Fleet shares them out the
same way each time. Cases with the same `lineage` stay in one split. Fleet checks the whole file
before a run starts and names the first line that is wrong. It refuses files that contain keys.

Dataset rows use strict input validation on both upload and worker execution:

- Boolean fields (`worth_saving`, `existing_memories[].approved`, `needs_skill`, `project`,
  `strict_json` and `png_nonblank`) require JSON `true` or `false` (quoted strings and `0`/`1`
  are rejected). Omitting `needs_skill` still infers it from `expected_skill`.
- `memories` on agent rows must be a list of nonblank strings (omitted or `null` for none; scalar
  strings and blank or non-string entries are rejected).
- `action` on memory rows must agree with `worth_saving`: `skip` requires `worth_saving: false`,
  `insert` and `update` require `worth_saving: true`, and `update` requires at least one entry in
  `existing_memories`. Omitting `action` selects `insert` when `worth_saving` is `true` and
  `skip` otherwise.
- Explicit agent `id` values must be nonblank strings, and effective case IDs (`id` or implicit
  `row-N` counted over nonblank records) must be unique across the upload.

An agent case runs in a fresh sandbox through the function that runs chat turns, with the same
tools. Web tools appear when one of its skills allows them, and answer from the case's recorded
pages.

### Agent verifier compatibility

Uploads reject unknown verifier fields, including those inside file checks and nested
`answer_verifier` rules. Previously, a typo could silently disable a check and award full credit.
The error names the JSONL line and field, for example `Line 3: verifier.artifacts.report.md.text_contans`.
Correct the field (here, `text_contains`) and upload the file again.

Datasets are validated strictly on both upload and execution; fix any legacy invalid verifier rules
and upload the file again.

- An `artifact` verifier needs at least one named file, even with an `answer_verifier`.
  For existence alone, use `{"type":"artifact","artifacts":{"report.md":true}}`. An empty
  object `{}` in place of `true` also works. Other scalar values and `null` are rejected.
  A nonempty file rule must check text, SVG labels or bars, a nonblank PNG, a non-null
  `json_equals` value or a valid `skill_md`. Options like `min_size` or `abs_tol` alone
  do nothing and are rejected. For an answer alone, use its verifier directly.
  Use JSON booleans for `png_nonblank`.
- A `fact_checklist` needs at least one entry in `required_patterns`. Each entry is a
  nonblank pattern or a nonempty list of nonblank alternatives. For example,
  `["EUR", ["Q1", "first quarter"]]` requires EUR and either spelling of the quarter.
  Forbidden patterns and word or sentence limits only supplement required patterns.
- In an optional list, such as `text_contains` or `forbidden_patterns`, `null` means no entries.

## How cases are scored

[The metrics](../backend/src/fleet_rlm/evals/metrics.py) return a score from 0 to 1.

- **Agent.** The case's [verifier](../backend/src/fleet_rlm/datasets/verifiers.py) decides how
  correct the answer is: `exact`, `json` with numeric tolerances, `fact_checklist`, `rubric`
  (judged by the model) or `artifact`, which opens the files the agent made. A wrong answer
  scores 0. `rubric` requires a strict finite float in `[0, 1]` through DSPy's JSON adapter:
  booleans, out-of-range values and nonfinite numbers are rejected and share the single retry
  allowance before scoring `0.0`, while forbidden claims or zero matching required facts/URLs
  skip the judge call and score `0.0`. Do not compare rubric scores against reports produced
  under earlier clamping rules; rescore both sides before claiming an improvement. Reaching the
  step limit multiplies the score by 0.75. Each Python error costs 0.05 (0.15 at most), each
  repeated page 0.05 (0.10 at most), and going over the expected number of steps 0.05.
- **Skill selector.** F1 over the chosen skills. Choosing a forbidden skill scores 0.
- **Memory gate.** The decision to save (0.4), then the action (0.6).

`artifact` checks read files of up to 2 MiB. To compare two revisions of skill routing on frozen
cases, use the [acceptance script](runbooks/operating-fleet-rlm.md#run-offline-optimization).

## Live evaluation readiness

Start MLflow before the evaluation backend. Before admitting a scored turn, write
and read back a probe trace in the configured chat experiment from the evaluation
backend. Repeat after any restart and verify each completed turn's primary trace
before continuing. A health response or a memory trace alone cannot verify the
primary trace path.

## Results of record

**Project reconciliation, 26 December 2026.** A fresh four-project synthetic
holdout passed 24/24 through Browser. Skills disabled and the reviewed
`data-analysis` Skill pinned each scored 12/12 across initial, revised and
override tasks. Answers, CSV rows and both source reads matched the frozen
keys, and all turns had primary and memory traces. Pinning added no verified
passes in this sample. The original holdout remains a separate record.

For authored reconciliation prompts, specify the per-row calculation and
the benchmark comparison. The wording used here was “For each row, copy
`loaded` into `units` without subtracting `removed`. Sum `units` for the
current total and subtract the recorded benchmark to get the signed
difference.” In development, this change took initial and revised turns
from 0/8 to 8/8. All eight explicit overrides passed. See the
Milestone B record in `docs/PRD/PROGRESS.md` (last at `5aa8ba1a1`).

These studies are finished. Git history holds their scripts (last at `ed82d5763`) and the
dated evidence before December 18, 2026 (`docs/evaluation-baseline.md`).

**Product OOLONG, 7 December 2026.** Eight public cases, two repeats, GPT-6 Luna,
frontend path. Fleet: 10/16 exact, 69.84% mean official score, 26.3 s median.
Direct: 4/16, 38.65%, 1.25 s.

**Beyond the input window.** 12 generated cases, two repeats per arm, Luna at
medium effort. The direct endpoint rejected about 930K input tokens.

| Corpus size | Fleet RLM | Fixed chunking + Luna | Direct Luna |
| --- | ---: | ---: | ---: |
| 250K tokens | 8/8 | 2/8 | 4/8 |
| 500K tokens | 8/8 | 4/8 | 4/8 |
| 1.059M tokens | 8/8 | 4/8 | context-length rejections |

At 1.059M, Fleet used Python over workspace files (median 15.5 s, about 223K
Luna input tokens) against 47.8 s and 8.13M tokens for fixed chunking.

**Public OOLONG, longer contexts.** Fleet led at 8K (80.27% vs 66.41%) and 16K
(56.96% vs 53.32%) but trailed slightly at 1K–4K (85.56% vs 87.30%) and was 3–7×
slower. Use direct Luna for inputs that fit in one pass and Fleet for
programmatic file access, joins, verifiable counts and collections beyond the
input limit.
