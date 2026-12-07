# Evaluation and optimization

Fleet evaluates the root Workspace RLM, Skill Selector, and MemoryGate. The
offline optimizer loads JSONL records as `dspy.Example` instances with explicit
inputs. Built-in data lives in [eval_datasets](../backend/eval_datasets/). The
splitter honors explicit splits and keeps related fixture lineages together.
Skill Selector and MemoryGate use DSPy ReAnchor to fit decision thresholds.
Flex, skill revision, and procedure-memory runs have their own evaluation
contracts and do not produce serving RLM artifacts.

## What Fleet measures

[The metrics](../backend/src/fleet_rlm/eval_metrics.py) score a DSPy prediction
against its example. RLM verifiers cover exact answers, legacy token overlap,
structured JSON with numeric tolerances, fact checklists, and rubric judgments.
Artifact verifiers inspect collected bytes for the requested path and content,
including structured data, nonblank PNGs, SVG labels, and valid skill documents.
The rubric judge supplies feedback for cases that need qualitative judgment.
Skill Selector uses set F1 and gives explicit exclusions a score of zero.
MemoryGate scores the decision to save, the requested action, and scope.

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

## Reproduce a comparison

Set `FLEET_EVAL_BRANCH_URL` to an isolated database branch and
`FLEET_EVAL_OUTPUT` to a fresh output directory. For a standalone replay,
set `FLEET_OPTIMIZED_PROGRAM_PATH` to the exact incumbent JSON or leave it
unset to use the native default. The API resolves database-backed promotions
when it admits a job.

```sh
cd backend
uv run --locked --env-file .env python -m fleet_rlm.optimize \
  --target rlm --program rlm --database-url "$FLEET_EVAL_BRANCH_URL" \
  --dataset eval_datasets/rlm.jsonl --seed 0 --max-metric-calls 80 \
  --holdout-repeats 3 --num-threads 1 --log-dir "$FLEET_EVAL_OUTPUT/logs" \
  --output "$FLEET_EVAL_OUTPUT/candidate.json" \
  --report-file "$FLEET_EVAL_OUTPUT/result.json"
```

Use the model roles and execution settings from the original report when
replaying. Compare the recorded input digests before interpreting a new score.
Model responses can vary across repeats. See the [evaluation baseline](evaluation-baseline.md)
for dated measurements and their benchmark definitions.
