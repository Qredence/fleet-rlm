# Evaluation and optimization

Fleet evaluates the root Workspace RLM, Skill Selector, and MemoryGate. The
offline optimizer loads JSONL records from [eval_datasets](../backend/eval_datasets/)
as `dspy.Example` instances with explicit inputs. The splitter honors explicit
splits and keeps related fixture lineages together. Skill Selector and
MemoryGate use DSPy ReAnchor to fit decision thresholds. Skill revision runs
have their own contract and produce no serving RLM artifacts.

File-backed RLM, Skill Selector and MemoryGate jobs need no database argument;
the host still uses Postgres for admission, progress and promotions. Historical
RLM runs require an isolated database branch, passed with `--database-url-file`.
The API applies its own budget limits before launch. Frozen replay requires a
candidate and the original runtime digest. Changes to the worker specification or
skill routing invalidate earlier search evidence.

Recorded web cases use the [bundled web tool](../backend/skills/web-research/scripts/host_tools.py)
with fixture responses. A truncated page permits one cached reopen; further
opens are suppressed and consume no request. A fresh request for a complete,
previously read page counts toward the repeated-open penalty.

## Score or improve a program

From `backend/`, with a configured `.env`:

```bash
uv run fleet-rlm optimize agent --evaluate   # score the version in use
uv run fleet-rlm optimize memory             # tune it, then compare on held-out cases
```

The programs are `agent`, `skills` and `memory`. `--dataset FILE.jsonl` replaces
Fleet's own cases, `--model` picks another model, and `--budget` sets how long
the agent's search runs. Training cases teach, validation cases pick the winner,
and held-out cases give the printed score. Ctrl+C stops the run and deletes its
sandboxes.

The **Optimization** page does the same with **Evaluate** and **Optimize**, and
lists runs from both. Open a run to see which cases got better or worse and what
changed. Chats use a new version once you choose **Use this version**.

An agent case gets the tools a chat turn has, whatever its `enable_spawn_agent`
says. Web tools appear when one of its skills allows them.

## What Fleet measures

[The metrics](../backend/src/fleet_rlm/evals/metrics.py) score a DSPy prediction
against its example. [RLM verifiers](../backend/src/fleet_rlm/evals/verifiers.py) cover exact answers, legacy token overlap,
structured JSON with numeric tolerances, fact checklists, and rubric judgments.
Artifact verifiers inspect collected bytes: structured data, nonblank PNGs, SVG
labels and bar geometry, and valid skill documents. Structured answers reject
duplicate keys and non-finite numbers. Cases can restrict citation URLs or
verify exact source IDs. Skill Selector uses set F1 and scores explicit
exclusions as zero. MemoryGate scores the save decision, action, and scope.

[Typed models](../backend/src/fleet_rlm/datasets/verifiers.py) define the fields
of each verifier. Loading a dataset for a run checks them all and names the line
and field of the first problem. An upload checks only that the type is known and
that a `label_count` is complete.

For record-level diagnostics, give the program unlabeled records with stable
IDs and request a JSON mapping artifact plus a one-key integer answer. Keep the
verifier on the host:

```json
{"type":"label_count","path":"artifacts/labels.json","labels":{"r1":"open","r2":"closed"},"label":"open","count_key":"total"}
```

`telemetry.classification` compares the artifact with the reference: duplicate
keys, missing and extra IDs, wrong labels, answer schema, and agreement with the
count recomputed from the map. A correct total alone earns no pass; a missing
map leaves coverage unproved. Inspect MLflow spans for repeated or overwritten
work, since a unique final mapping cannot prove exactly-once processing. Keep
these diagnostics separate from official scores.

Reproduce the two exploratory splits from pinned validation shards into a new
private destination:

```bash
PYTHONPATH=scripts uv run --project backend python -c \
  'from pathlib import Path; from oolong_cases import freeze_classification; freeze_classification(Path(".fleet-evidence/semantic-splits"))'
```

Each file holds two training, one validation and two reserved windows of 24
distinct texts, with IDs separated from gold labels. For the expanded study,
use `freeze_development` and a fresh destination: ten training and ten
validation cases per file, plus nine reserved qualification cases, excluding
earlier sampled windows. Freeze both file hashes, then run
`--baseline-only --holdout-repeats 2 --num-threads 1 --seed 7` uncached.
Require a unique prediction, trace, assessment and reconciled usage for every
case and repeat. Never revise official OOLONG references.

Only `--search-only` accepts `--gepa-objective graded` (default `strict`). A
complete map with exact IDs and a matching count earns the fraction of correct
labels; malformed maps and inconsistent totals earn zero. Validation,
qualification and promotion keep exact checks. Use a fresh directory per search.

[record_exposure](../scripts/diagnostics/classification_control.py) takes a
trace's `data.spans` and an ID-to-text dictionary and counts literal source text
in user inputs and submodel prompts. Truncation and paraphrase distort literal
matching, so never use exposure alone as a correctness gate.

The RLM report shows correctness, efficiency (actions, elapsed time, model
usage) and reliability (completion mode, Python errors) separately. The
composite search score multiplies correctness by 0.75 on an iteration-limit
fallback and subtracts 0.05 per Python error (max 0.15), 0.05 per repeated URL
open (max 0.10), and 0.05 for exceeding the action target, bounded to [0, 1].
The same metric supplies GEPA feedback and the case outcome in
`dspy.Evaluate.results`; missing evidence makes qualification inconclusive.

```python
import dspy

from fleet_rlm.evals import rlm_metric

case = dspy.Example(
    task="What is 6 × 7?",
    answer="42",
    verifier={"type": "exact"},
).with_inputs("task")

result = dspy.Evaluate(devset=[case], metric=rlm_metric)(program)
example, prediction, score = result.results[0]
```

## How RLM candidates qualify

Direct optimizer evaluations use DSPy 3.5.1 with `timeout=0` to disable speculative
resubmission. Intentional repeats remain separate, and each arm checks its own
evidence for completeness. Provider retries and GEPA's internal evaluation are independent.

At admission the API snapshots the verified active promotion, the JSON state
loaded at startup, or the native default. The worker evaluates that incumbent,
runs GEPA on an independent copy with the training and validation splits, then
evaluates the selected candidate on the same holdout cases and repeats.
[Qualification](../backend/src/fleet_rlm/evals/gates.py) requires changed
instructions, a higher composite holdout score, correctness at least equal to
the incumbent's, zero blocking failures and zero paired pass-rate regressions.
The report binds results to the incumbent, candidate digest, dataset and split
digests, model roles, skill and fixture digests, and execution settings.

PostgreSQL serializes promotion and rollback, and promotion requires the
evaluated incumbent to still be current. A candidate that failed the gate can be
activated experimentally with explicit confirmation. Jobs created before
incumbent snapshots need a rerun. The job detail returns
`promotion_blocked_reason` when its own record rules out promotion, and the run
inspector shows it. During a rolling upgrade, route RLM admission,
promotion and rollback to upgraded workers together.

### Replay a frozen search

Use a versioned dataset with verified answers and disjoint lineages. Run
`--search-only` with an explicit metric budget and cache disabled. Before
opening the holdout, review validation coverage, paired losses and the
instruction diff. Freeze the candidate and keep the original report read-only.
The code must match too. A search from a revision with different optimizer or
evaluation code fails with `Frozen candidate or search configuration mismatch` and
needs a new search. With identical dataset, incumbent, roles, repeats, seed, workers
and settings, replace the search arguments with these and use fresh output paths:

```bash
--qualify-candidate /private/search/candidate.json \
--search-report /private/search/report.json
```

In the jobs API set `rlm_experiment` to `qualify` and `comparison_job_id` to the
completed search job; omit GEPA budget, selector and force options. The CLI
trusts the supplied report, so its digests cannot authenticate its origin.
Development search rejects an existing `gepa_state.bin`. Frozen qualification
rejects an unchanged program or any paired validation loss before scoring the
holdout, with fresh predictions for both arms and no GEPA call. All candidate
repeats must pass by submission without more Python errors. Faster wall time or
fewer tokens alone cannot qualify a tie. A successful replay still requires
explicit promotion.

## Reproduce a comparison

Set `FLEET_EVAL_OUTPUT` to a fresh directory. For a standalone replay, set
`FLEET_OPTIMIZED_PROGRAM_PATH` to the incumbent JSON or leave it unset for the
native default.

```sh
cd backend
uv run --locked --env-file .env python -m fleet_rlm.optimize \
  --target rlm \
  --dataset eval_datasets/rlm.jsonl --seed 0 --max-metric-calls 80 \
  --holdout-repeats 3 --num-threads 1 --log-dir "$FLEET_EVAL_OUTPUT/logs" \
  --output "$FLEET_EVAL_OUTPUT/candidate.json" \
  --report-file "$FLEET_EVAL_OUTPUT/result.json"
```

Use the original report's model roles and settings and compare input digests
before interpreting a new score.

## Challenge benchmark and GEPA comparisons

The [34-case regression suite](../backend/eval_datasets/rlm.jsonl) checks existing
workflows. [Fleet challenge v1](../backend/eval_datasets/challenge-v1/cases.jsonl)
has six training, six validation and six holdout lineages: OOLONG-style
aggregation over 384–1,536 appeals, and revisioned ledger reconciliation checked
by structured totals, SVG geometry or exact source IDs. The [fixture
generator](../backend/eval_datasets/challenge-v1/fixtures.py) computes reference
values; only rendered inputs reach the workspace.

Use the same incumbent, roles, cache policy, interpreter settings, repeats and
seed per comparison, with fresh output directories.

1. Run `--baseline-only` and review failures by split and family.
2. Run `--search-only --max-metric-calls <budget> --gepa-variant <variant>` for
   `standard` (program feedback), `diagnostic` (predictor feedback) and `guided`
   (trusted guidance via DSPy's `InstructionProposer`). `--force` exports a
   candidate for analysis even if it missed the gates.
3. Keep `--gepa-frontier instance` for the three-way comparison; `hybrid` is a
   separate arm.
4. Freeze the choice, then run `--compare-candidate <candidate.json>` in a fresh
   job against the six holdout cases.

For component selection, compare `--gepa-component-selector default` and
`action` with diagnostic feedback, seed `7`, two Daytona workers and 80 metric
calls per arm. Comparison and search reports remain experimental; serving
activation requires the qualification path.

Historical replay never restores file bytes, so the loader keeps only runs with
an empty recorded tree and no project files, discovery calls, selected Skills
or supplied memories. Skips are reported under `provenance.skipped_cases`.

## Diagnostic runners

Run from `backend/` with `FLEET_EVAL_INCUMBENT` and a fresh private
`FLEET_EVAL_OUTPUT`. The ablation and audit reuse their output directory to
recover unmeasured slots. The classification control rejects an existing
directory and cannot resume, so rerun it from scratch in a fresh directory.

- [Luna development ablation](../scripts/diagnostics/rlm_development_ablation.py):
  48 native outcomes and the paired gate. Pass `--resume` after interruption.
- [External OOLONG audit](../scripts/diagnostics/oolong_workspace_audit.py):
  eight pinned OOLONG-synth rows, two repeats, unlabeled context staged in
  Daytona. Add `--compare-direct` with a copy of `frozen.json` for the inline
  direct arm.
- [Classification control](../scripts/diagnostics/classification_control.py)
  with `--reviewed`: row coverage, row accuracy, aggregate consistency and exact
  passes.

```sh
uv run --locked --env-file .env python ../scripts/diagnostics/oolong_workspace_audit.py \
  --incumbent "$FLEET_EVAL_INCUMBENT" --output "$FLEET_EVAL_OUTPUT"
```

## Product OOLONG benchmark

Measure product performance through the running app with GPT-6 Luna as the
workspace default:

```sh
uv run --locked --env-file .env python ../scripts/fleet_workflow_baseline.py \
  --oolong --url http://127.0.0.1:8000 --output-dir "$FLEET_EVAL_OUTPUT"
```

The default runs two paired repeats of eight pinned public cases. Use
`--repeats 1 --oolong-case 13000023 --oolong-case 13000034` for a smoke run. The
direct comparator uses `OPENAI_API_KEY` with identical inline context.

## Beyond Luna’s context window

The extension uses generated appeals and policy joins with frozen hashes, stable
IDs and exact answers, separate from public OOLONG.

- `scripts/long_context_cases.py OUTPUT --pilot` builds development cases;
  `scripts/long_context_probe.py PROBE.json` brackets the input limit; freeze the
  measured suite with `--effective-limit TOKENS` after an accepted request and an
  explicit context-length rejection.
- Run `scripts/long_context_control.py OUTPUT --arm direct` and `--arm fixed`
  with `uv run --no-project --with tiktoken --with httpx` and `backend/.env`
  loaded.
- From `backend/`, run `uv run --env-file .env --with tiktoken python
  ../scripts/long_context_fleet.py OUTPUT` and point the frontend proxy at its
  worker (port 8004). In each fresh session upload the sources, verify hashes,
  select Luna at medium and submit
  `Benchmark case: CASE_ID. Use the supplied workspace files as the source.`, a
  blank line, then the manifest question.
- Use a fresh session for every case and repeat. Save
  `OUTPUT/ui-sessions.json` as an array of `{id, repeat, session}` objects
  covering both repeats; a missing repeat leaves the verdict unset. Then, from
  `backend/`, run `uv run --env-file .env --with tiktoken python
  ../scripts/long_context_report.py OUTPUT`. It reads each turn's trace from
  MLflow.

## Results of record

Dated evidence before December 18, 2026 is in Git history (`docs/evaluation-baseline.md`).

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

## Open work

- Improve semantic aggregation: adjudicate discrepancies, version diagnostic
  labels and require replicated validation gains before changing instructions.
- Expand independent validation: re-freeze the expanded splits, throttle
  concurrent calls and recover 40 usable outcomes with actionable failures in
  both splits.
- Frozen-candidate qualification: compare strict and graded search, and require
  a changed candidate with replicated validation gains and no paired loss before
  [bound replay](#replay-a-frozen-search).
- Successive incumbent cycles: link incumbent, search, artifact and
  qualification digests; only a qualified successor starts the next cycle, each
  with a fresh cohort. Production promotion requires separate approval.
