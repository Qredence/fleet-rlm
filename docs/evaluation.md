# Evaluation and optimization

Fleet evaluates the root Workspace RLM, Skill Selector, and MemoryGate. The
offline optimizer loads JSONL records as `dspy.Example` instances with explicit
inputs. Built-in data lives in [eval_datasets](../backend/eval_datasets/). The
splitter honors explicit splits and keeps related fixture lineages together.
Skill Selector and MemoryGate use DSPy ReAnchor to fit decision thresholds.
Flex, skill revision, and procedure-memory runs have their own evaluation
contracts and do not produce serving RLM artifacts.

File-backed RLM, Skill Selector and MemoryGate jobs need no database argument.
The host still uses Postgres for admission, progress and promotions. Historical
RLM runs and procedure-memory fixtures require an isolated database branch.
Use `--database-url-file` for those CLI runs. The API applies its own budget
limits before launch. Local CLI runs keep their existing numeric ranges.
Frozen replay requires a candidate and the original runtime digest. Changes
to the worker specification or skill routing invalidate earlier search evidence.

Recorded web cases and procedure-memory replay use the [bundled web tool](../backend/skills/web-research/scripts/host_tools.py)
with fixture responses. A truncated page permits one cached reopen. Further
opens are suppressed. Neither consumes another request. A fresh request for
a previously read, complete page counts toward the repeated-open penalty.

## What Fleet measures

[The metrics](../backend/src/fleet_rlm/eval_metrics.py) score a DSPy prediction
against its example. RLM verifiers cover exact answers, legacy token overlap,
structured JSON with numeric tolerances, fact checklists, and rubric judgments.
Artifact verifiers inspect collected bytes for the requested path and content,
including structured data, nonblank PNGs, SVG labels and bar geometry, and valid
skill documents. Structured answers and artifacts reject duplicate keys and
non-finite numbers. Cases can declare allowed citation URLs or verify exact
source IDs. The rubric judge supplies feedback for qualitative judgments.
Skill Selector uses set F1 and gives explicit exclusions a score of zero.
MemoryGate scores the decision to save, the requested action, and scope.

For record-level diagnostics, give the program unlabeled records with stable
IDs. Request a JSON mapping artifact and a separate one-key integer answer.
Keep this example verifier on the host in the dataset row.

```json
{"type":"label_count","path":"artifacts/labels.json","labels":{"r1":"open","r2":"closed"},"label":"open","count_key":"total"}
```

`telemetry.classification` compares the actual artifact with the reference.
Inspect duplicate keys, missing and extra IDs, then wrong labels, answer
schema and agreement with the count recomputed from the map. A correct total
alone earns no pass. A missing map leaves coverage unproved. Missing native
predictions leave an incomplete evaluation. Inspect MLflow execution spans
for repeated work or earlier overwritten results. A unique final mapping
cannot establish exactly-once processing. Keep these diagnostics separate
from official scores on the original tasks.

To reproduce the two exploratory splits from pinned validation shards, run
from the repository root with a new private destination.

```bash
PYTHONPATH=scripts uv run --project backend python -c \
  'from pathlib import Path; from oolong_cases import freeze_classification; freeze_classification(Path(".fleet-evidence/semantic-splits"))'
```

Each file contains two training windows, one validation window and two
reserved windows. The generator verifies source alignment and official
counts, samples 24 distinct texts per window, and separates IDs from gold
labels. It preserves disputed source labels. Use `--baseline-only` before
search and keep the held-out windows closed unless validation warrants a
frozen comparison.

For the expanded study, substitute `freeze_development` for `freeze_classification`
and use a fresh destination. The two files share ten training and ten validation
cases. Each split has four 48-record semantic windows and two cases each for
aggregation, reconciliation and structured output. Each file reserves nine
independent qualification cases. The generator excludes earlier sampled
windows and case-folded record texts. Freeze both file hashes before evaluation.
Run `--baseline-only --holdout-repeats 2 --num-threads 1 --seed 7` uncached.
Require a unique prediction, trace, assessment and reconciled usage for every
case and repeat. Exclude unresolved labels and review failures on both splits
before considering search. Never revise official OOLONG references.

Only `--search-only` accepts `--gepa-objective graded`. The default is `strict`.
A complete string map with unique, exact IDs and a matching integer count
earns the fraction of correct labels before ordinary execution penalties.
Malformed maps and inconsistent totals earn zero. Missing evaluations leave
the cohort incomplete. The search frontier uses graded correctness. The
binding includes the objective version. Validation reports, qualification and
promotion retain exact checks. Keep each search in a fresh directory.

For these fixtures, pass the MLflow trace's `data.spans` and an ID-to-source
text dictionary to [record_exposure](../scripts/diagnostics/classification_control.py).
It counts literal text in user inputs and direct Python submodel prompts.
Review repeated calls in context. A second request can be a deliberate
recheck. Truncation, paraphrase or overlapping source strings can distort
literal matching. Never use exposure alone as a correctness gate.

The RLM report shows correctness, efficiency, and reliability separately.
Efficiency includes action counts, elapsed time, and DSPy model usage when
available. Reliability includes completion mode and Python errors. The search
metric preserves the existing composite score. An iteration-limit fallback
multiplies correctness by 0.75. Python errors cost 0.05 each up to 0.15,
repeated URL opens cost 0.05 each up to 0.10, and exceeding a case's action
target costs 0.05. These penalties favor a timely submission, reuse of evidence,
and fewer wasted execution steps. The score is bounded to zero through one.

The same native metric supplies GEPA's feedback and the structured case outcome
in `dspy.Evaluate.results`. Fleet reads each holdout outcome from that result,
including the judge's feedback. Missing evidence makes qualification
inconclusive. This example evaluates a configured DSPy program with a `task`
input and an `answer` output.

```python
import dspy

from fleet_rlm.eval_metrics import rlm_metric

case = dspy.Example(
    task="What is 6 × 7?",
    answer="42",
    verifier={"type": "exact"},
).with_inputs("task")

result = dspy.Evaluate(devset=[case], metric=rlm_metric)(program)
example, prediction, score = result.results[0]
```

## How RLM candidates qualify

DSPy 3.5.0 can resubmit a slow parallel evaluation item after 120 seconds.
For workspace evaluation, workers share the first invocation and grade for
the same case and repeat within one arm, including failures. The schedule
is discarded between arms. This does not cache model calls across repeats
or change native GEPA minibatches. Audit traces and provider requests as
well as the final result count. Use `--num-threads 1` to avoid speculative
submissions in DSPy's evaluator entirely.

At admission the API snapshots the verified active promotion, the configured
JSON state loaded at startup, or the native default. Admission requires a
verifiable active artifact when a promotion exists. The worker evaluates that
incumbent, gives GEPA an independent copy and the training and validation
splits, then evaluates the selected candidate on the same holdout cases and
repeats under the same run settings. GEPA progress uses its own evaluation
count. Native validation scores in the candidate history are separate from
holdout performance.

[Qualification](../backend/src/fleet_rlm/eval_qualification.py) requires a
change in instructions, a higher composite holdout score, correctness at least
as high as the incumbent's, zero blocking failures, and zero regressions in
paired case pass rates. The report binds these results to the incumbent
identity, candidate artifact digest, dataset and split digests, model roles,
skill and fixture digests, and execution settings.

PostgreSQL serializes RLM promotion and rollback. Promotion requires that the
evaluated incumbent is still current. A saved candidate with complete evidence
can be activated experimentally with explicit confirmation if it failed the
quality gate. The same freshness check applies. Jobs created before incumbent
snapshots require a rerun before their candidates can be activated. Existing
promotions remain available for serving and rollback. During a rolling upgrade,
route RLM admission, promotion, and rollback to upgraded workers together.

### Replay a frozen search

Use a versioned dataset with verified answers and
disjoint lineages. Run `--search-only` with an explicit metric budget and
cache disabled. Before evaluating the holdout, review validation coverage,
paired losses, and the instruction diff. Freeze the exact candidate and keep
the original report in a trusted, read-only location. With the same dataset,
incumbent, roles, repeats, seed, workers and execution settings, replace the
search arguments with the following options and choose fresh output paths.
Development search rejects an existing `gepa_state.bin` because native GEPA
would resume it even on a different dataset. Frozen qualification rejects
an unchanged program or a loss in any paired validation pass rate before
spending calls on the holdout.

```bash
--qualify-candidate /private/search/candidate.json \
--search-report /private/search/report.json
```

In the jobs API set `rlm_experiment` to `qualify` and `comparison_job_id` to
the completed search job ID. Omit GEPA budget, selector and force options.
The API retrieves the verified artifact and stored report. The CLI trusts
the supplied report, so its digest checks alone cannot authenticate its origin.

The worker checks the candidate bytes, search evidence, incumbent, source
dataset, resolved development files and skills, model roles, cache policy,
execution limits, runtime and metric versions before evaluation. It records
the independent holdout digests and rejects shared fixture sets. Only the
holdout is scored, with fresh predictions for both arms and no GEPA call.
All candidate repeats must pass by submission without increasing mean Python
errors, in addition to the ordinary gates. A predeclared action target can
reward efficiency at equal correctness. Faster wall time or fewer tokens
alone cannot qualify a tie. A successful replay saves the same bytes and
still requires explicit promotion. Historical searches without a binding and
Fleet Challenge v1 remain experimental.

## Reproduce a comparison

Set `FLEET_EVAL_OUTPUT` to a fresh output directory. For a standalone replay,
set `FLEET_OPTIMIZED_PROGRAM_PATH` to the exact incumbent JSON or leave it
unset to use the native default. The API resolves database-backed promotions
when it admits a job.

```sh
cd backend
uv run --locked --env-file .env python -m fleet_rlm.optimize \
  --target rlm --program rlm \
  --dataset eval_datasets/rlm.jsonl --seed 0 --max-metric-calls 80 \
  --holdout-repeats 3 --num-threads 1 --log-dir "$FLEET_EVAL_OUTPUT/logs" \
  --output "$FLEET_EVAL_OUTPUT/candidate.json" \
  --report-file "$FLEET_EVAL_OUTPUT/result.json"
```

Use the model roles and execution settings from the original report when
replaying. Compare the recorded input digests before interpreting a new score.
Model responses can vary across repeats. See the [evaluation baseline](evaluation-baseline.md)
for dated measurements and their benchmark definitions.

## Challenge benchmark and GEPA comparisons

The [34-case regression suite](../backend/eval_datasets/rlm.jsonl) checks existing
workflows. [Fleet challenge v1](../backend/eval_datasets/challenge-v1/cases.jsonl)
has six training, six validation, and six holdout lineages. The long-context
cases use an OOLONG-style aggregation task over 384–1,536 appeals with competing
preliminary and final outcomes. The workspace cases reconcile revisioned
ledger rows across files and check structured totals, rendered SVG bar
geometry, or the exact source ID for an applicable policy. The [fixture
generator](../backend/eval_datasets/challenge-v1/fixtures.py) independently
assigns the latent outcomes and computes the reference values. Only rendered
input files are staged in the workspace.
[OOLONG paper](https://arxiv.org/abs/2511.02817)

Use the same incumbent artifact, model roles, cache policy, interpreter
settings, repeats, and seed for each comparison. Use fresh output directories
so GEPA cannot resume a previous arm's search state.

1. Run `--baseline-only` on the challenge dataset. It uses train and validation
   and reports failures by split and family. Start search after reviewing
   which families have measurable, actionable misses in both development splits.
2. Run `--search-only --max-metric-calls <budget> --gepa-variant <variant>` for
   `standard`, `diagnostic`, and `guided`. Standard uses program-level feedback.
   Diagnostic adds predictor-specific feedback with the same scalar score.
   Guided adds trusted reflection guidance through DSPy's native
   `InstructionProposer`. Use `--force` when you need to export a validation
   candidate for analysis even if it missed the comparison gates.
3. Keep the frontier at `instance` in the three-way comparison. A separate
   `--gepa-frontier hybrid` arm adds correctness and correctness-weighted action
   efficiency for frontier selection. Scalar scoring and qualification are unchanged.
4. Choose the candidate and freeze the comparison before opening the holdout.
   Run `--compare-candidate <candidate.json>` in a fresh job to compare it against
   the original incumbent on the six holdout cases. Review pass-rate regressions,
   correctness, action counts, latency, usage, and the instruction diff together.

Baseline and search resolve development fixtures only. An unbound CLI
comparison resolves only holdout fixtures. With a search report, the worker
also resolves development fixtures to verify the binding. Comparison results
remain ineligible for promotion.

Native GEPA reports validation lineage and proposal outcomes. Predictor
feedback reuses the grade attached to the same prediction. For native RLM,
diagnostic and guided runs also give GEPA the terminal unparseable action and
the expected output structure through DSPy's format-failure feedback.

For the component-selection comparison, use diagnostic feedback and the instance
frontier for both arms. Run `--gepa-component-selector default` for native
round-robin selection and `--gepa-component-selector action` for selection of
`generate_action` alone. The Fleet Challenge v1 Browser form exposes both arms
under Development GEPA search. Use seed `7`, two Daytona workers, and 80 metric
calls per arm. Start after all 36 development rollouts produce usable verifier
outcomes and the baseline has been reviewed. Record proposals, usable traces
per component, provider usage, and sandbox runtime alongside each MLflow run ID.
[DSPy 3.5.0 GEPA](https://github.com/stanfordnlp/dspy/blob/3.5.0/dspy/teleprompt/gepa/gepa.py) ·
[GEPA 0.1.4 API](https://github.com/gepa-ai/gepa/blob/v0.1.4/src/gepa/api.py)

Legacy token overlap and answers recovered from historical DB runs are
experimental evidence. Serving activation requires the verified qualification
path. Search and independent comparison reports remain experimental.

Historical replay never restores file bytes, and a run records only its final
workspace tree. The loader therefore keeps only runs whose recorded tree is
empty. It skips runs with workspace files, a missing tree or a malformed tree
before any model call or sandbox allocation. It also excludes opened project
files, explicit project discovery calls and project turns with selected Skills,
supplied memories or omitted activity. An automatic catalog preview is replayable
only when it completed with zero matches. Text-only cases retain their frozen project instructions.
The report lists skipped counts by
reason under `provenance.skipped_cases`, separately from evaluation failures.
If nothing is eligible, the run stops with that breakdown before rollout.

## GPT-6 Luna development ablation

The [development runner](../scripts/diagnostics/rlm_development_ablation.py) uses the frozen
incumbent from the challenge v1 pilot and constructs only its development
allowlist. Run it from `backend/` with the archived incumbent snapshot and a
fresh private output directory.

```sh
uv run --locked --env-file .env python ../scripts/diagnostics/rlm_development_ablation.py \
  --incumbent "$FLEET_EVAL_INCUMBENT" --output "$FLEET_EVAL_OUTPUT"
```

The report includes the 48 native DSPy case outcomes, the paired gate, model
usage and the MLflow run ID. The Command Code reflection model is used only
after a passing gate. Further GEPA gains require a fresh development recheck.
If an ablation is interrupted, pass `--resume` with its existing output
directory and the same incumbent snapshot. The runner keeps measured scores
and spend reservations and retries unmeasured slots on fresh sandboxes.

## Product OOLONG benchmark

The [benchmark findings](fleet-rlm-benchmark-findings.md) compare public OOLONG,
cache effects, and performance beyond Luna's input window.

Use the running Fleet app for product performance measurements. The
[benchmark of record](evaluation-baseline.md#product-benchmark-of-record-oolong-2026-12-07)
was submitted through the frontend. The scripted runner uses the same public
FastAPI session, file upload, model selection, and chat endpoints and labels its
results as FastAPI runs.

Start the app with its usual Neon, Daytona, and MLflow configuration. Set the
workspace default to GPT-6 Luna and use a fresh private output directory.
From `backend/`, run:

```sh
uv run --locked --env-file .env python ../scripts/fleet_workflow_baseline.py \
  --oolong --url http://127.0.0.1:8000 --output-dir "$FLEET_EVAL_OUTPUT"
```

The default is two paired repeats of all eight pinned public cases. Use
`--repeats 1 --oolong-case 13000023 --oolong-case 13000034` for a small smoke
run. The runner verifies the committed file hash and effort `none` before
sending each Fleet prompt. The direct comparator uses `OPENAI_API_KEY` and
the identical context inline. The report keeps terminal results, trace evidence,
cache observations, and unscored setup or connection failures. Benchmark
sessions remain available for trace inspection.

Standalone offline experiments live under `scripts/diagnostics/`. Their
outputs describe development controls and optimization qualification.

## External OOLONG workspace audit

The offline [audit runner](../scripts/diagnostics/oolong_workspace_audit.py) freezes eight public
OOLONG-synth validation rows from a pinned Hugging Face revision. It recomputes
their label and count answers from upstream labeled records, checks alignment
with the unlabeled records, and stages only the unlabeled context in Daytona.
The question retains the original benchmark wording.

Run from `backend/` with the serving RLM snapshot and a private output directory.

```sh
uv run --locked --env-file .env python ../scripts/diagnostics/oolong_workspace_audit.py \
  --incumbent "$FLEET_EVAL_INCUMBENT" --output "$FLEET_EVAL_OUTPUT"
```

The runner evaluates two independent GPT-6 Luna repeats per case. The report
keeps exact pass counts separate from OOLONG's graded numeric score. Reuse the
same output directory to recover unmeasured slots. The public sample stays
outside Fleet training, selection, and holdout qualification.

Add `--compare-direct` and use a separate output directory containing a copy
of the same `frozen.json` to run a paired comparison. The direct arm sends
the unlabeled context and original question inline in one OpenAI request.
The offline Workspace RLM arm uses the same context as a workspace file. Both use the same
scorer and model response limit. The report includes raw answers, per-arm
usage, and any unmeasured slots.

The OOLONG audit and direct comparison record model usage and Daytona
reservations without a fixed dollar ceiling. The case schedule, retry limits,
and per-request and sandbox limits still apply.

For the harder paired classification control, run
`uv run --locked --env-file .env python ../scripts/diagnostics/classification_control.py --reviewed --incumbent "$FLEET_EVAL_INCUMBENT" --output "$FLEET_EVAL_OUTPUT"`
from `backend/`. This runs the frozen Workspace RLM directly through DSPy and
Daytona. Each file has a labeled and unlabeled version. The report separates
row coverage, row accuracy, aggregate consistency, and exact passes.

## Beyond Luna’s context window

The long context extension is reported separately from public OOLONG. It uses
generated appeals and cross-document policy joins with frozen source hashes,
stable record IDs, and exact reference answers. Its development suite and
measured suite use separate record lineages.

- Run `scripts/long_context_cases.py OUTPUT --pilot` for the two development cases.
  Run `scripts/long_context_probe.py PROBE.json` with the direct OpenAI credentials
  to bracket the large input limit. Freeze the measured suite with
  `scripts/long_context_cases.py OUTPUT --effective-limit TOKENS` after recording an
  accepted request and an explicit provider context-length rejection. Rate limits
  and request-size limits are separate outcomes.
- Run `scripts/long_context_control.py OUTPUT --arm direct` and repeat with
  `--arm fixed`. Use `uv run --no-project --with tiktoken --with httpx` from the
  repository root with `backend/.env` loaded. The controls append one result
  per case and repeat and skip outcomes already present in the output.
- From `backend/`, run `uv run --env-file .env --with tiktoken python
  ../scripts/long_context_fleet.py OUTPUT`. Point the Fleet frontend proxy at
  the worker (port 8004 by default). In each fresh frontend session, upload
  the sources, verify committed upload hashes against the manifest, select Luna
  at medium, and submit the manifest question preceded by
  `Benchmark case: CASE_ID. Use the supplied workspace files as the source.`
  and a blank line.
  Keep the stream connected until the terminal result persists.
- Save the browser session mapping as `ui-sessions.json`, an array of objects
  containing `id`, `repeat`, and `session`. Run
  `scripts/long_context_report.py OUTPUT` with the same dependencies as the
  controls. Load the worker's `FLEET_API_BEARER_TOKEN` if it requires one.
  Keep the report, provider probe, and meter alongside the frozen
  manifest. Keep the existing Fleet holdout sealed.

The Fleet launcher is an isolated benchmark process. It meters the native
buffered transport and records provider usage without request bodies or
credentials. The report validates the file hashes and model settings recorded
for each turn. Meter logs created before those fields were recorded cannot
substantiate a new verdict. Input admission is estimated with `o200k_base` and reconciled with
provider usage. The effective context bound uses the direct route’s accepted
input usage and an explicit rejection above that point.
