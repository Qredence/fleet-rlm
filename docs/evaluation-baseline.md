# Fleet RLM evaluation baseline

## Product benchmark of record: OOLONG (2026-12-07)

Fleet RLM ran through the frontend and normal FastAPI chat endpoint. All 16
Fleet turns persisted through the Neon-backed app, and traces verified workspace
hydration, DSPy RLM, and Daytona execution. The comparison used eight pinned
public OOLONG-synth validation cases, two repeats per arm, and GPT-6 Luna.
Fleet received the unlabeled context as a verified workspace file. Direct Luna
received the identical context inline with the original question.

| Measure | Fleet frontend via FastAPI | Direct GPT-6 Luna |
| --- | ---: | ---: |
| Exact answers | 10/16 | 4/16 |
| Categorical exact | 8/8 | 4/8 |
| Numeric exact | 2/8 | 0/8 |
| Mean official score, all 16 pairs | 69.84% | 38.65% |
| Mean official score, 15 effort-matched pairs | 67.83% | 41.22% |
| Median recorded latency | 26.32 s | 1.25 s |

The latency figures measure Fleet turn runtime and direct HTTP round-trip,
respectively. Both arms used effort `none` in the matched pairs. Fleet case
`14000012`, repeat 2, recorded `medium` while direct Luna used `none`.

Fleet recorded 197 model calls, including 87 cache hits and 110 calls with
provider usage reported. Direct Luna made 16 requests. The Fleet arm used
normal serving cache behavior, so shared cached work limits the independence of
fresh-session repeats.

For case `13000034`, Fleet returned the correct winner, `abbreviation`, twice.
Both traces show counted sets covering 173 distinct rows out of 188, with 15
unclassified and one overlap. OOLONG scored the final answer. The separate
row-audit prompt verified complete coverage as a diagnostic experiment.

The paired report, committed file hashes, terminal outcomes, trace references,
and row coverage notes are under `.fleet-evidence/fleet-oolong-product/`.
The Fleet holdout stayed sealed and GEPA did not run. See the
[product benchmark command](evaluation.md#product-oolong-benchmark).

For the current scoring and incumbent comparison workflow, see the [evaluation guide](evaluation.md).

Localhost MLflow links and local environment promotion below record the measured workstation runs. Deployment qualification requires its own evidence.

The baseline starts from checkpoint `75120dc1dc7f78af210fbd56e75156da82a8753f` on `checkpoint/fleet-runtime-state`. Run the scripts from `backend/` using the existing Fleet configuration and a local MLflow server. The scripts use reviewed synthetic cases from local traces. Keep row-level JSON, sandbox fixtures, and trace payloads in a private output directory outside Git.

```sh
cd backend
export FLEET_EVAL_OUTPUT="${FLEET_EVAL_OUTPUT:-../.fleet-evidence}"
mkdir -p "$FLEET_EVAL_OUTPUT"
uv run --locked python ../scripts/diagnostics/dspy_baseline.py --pilot --repeats 1 --output-dir "$FLEET_EVAL_OUTPUT"
uv run --locked python ../scripts/diagnostics/dspy_baseline.py --output-dir "$FLEET_EVAL_OUTPUT"
uv run --locked python ../scripts/fleet_workflow_baseline.py --large --output-dir "$FLEET_EVAL_OUTPUT"
```

The workflow runner creates labeled sessions and synthetic memory candidates, then exercises session, chat, memory approval, skill pinning, and file endpoints. Use it on a Fleet environment where these test records and sandbox allocations are expected. The large checks reuse the two named QA sessions and their original files. Use `--resume /path/to/workflow.json` to preserve scored rows and retry missing executions. Browser checks additionally cover reload and artifact preview. The repeated HTTP measurements are reported separately from Browser evidence.

The DSPy runner disables model caching to measure independent inference. Seven fixture-free cases share the same reviewed inputs and serving model. It retains only relevant synthetic memories from the source traces. RLM runs with Fleet's Daytona interpreter and no additional tools. Tool-free Flex starts with its single-predictor implementation. The comparison excludes workspace-dependent cases, including the missing-file check, and makes no claim about Flex serving, delegation, or workspace execution.

## Offline diagnostic: direct GPT-6 Luna versus Workspace RLM on OOLONG (2026-12-07)

The [matched audit](evaluation.md#external-oolong-workspace-audit) repeated
the same eight frozen OOLONG cases twice per arm. The direct arm sent the
unlabeled context inline in one OpenAI request. Fleet received the context as
a file in Daytona and used the incumbent instructions with the same model.

| Measure | Direct | Fleet |
| --- | ---: | ---: |
| Exact passes | 5/16 | 2/16 |
| Numeric exact passes | 0/8 | 0/8 |
| Categorical exact passes | 5/8 | 2/8 |
| Mean OOLONG score | 47.34% | 23.27% |
| Median elapsed time | 1.04 s | 22.80 s |
| Model requests | 16 | 140 |
| Estimated model spend | $0.01485 | $0.08379 |

All 32 slots were scored. One Fleet slot recovered after a Daytona transport
timeout. Fleet usage includes the failed attempt. The $8.14 conservative
reservation includes five Daytona allocations. Run
`0860c1de2ad648b48f4af4aac6cd8afe` contains both arms and the raw answers.
This offline sample compares inline inference with the Workspace RLM module
in Daytona. It measures that diagnostic setup. The holdout stayed sealed.

## Offline diagnostic: reviewed classification control (2026-12-07)

Three hand-authored development fixtures cover support, claims, and incident
records with misleading historical cues and explicit current dispositions.
Each fixture has 12 shuffled records with a 6–6 label split. GPT-6 Luna passed
6/6 with labels and 6/6 without labels on Daytona. Both conditions had complete
ID coverage, 72/72 correct row labels, and 6/6 consistent aggregates. The
deterministic scorer rejected both 190 IDs for a 188-row input and a wrong
label mapping with a correct aggregate.

The pilot verified the scorer and classification contract on short inputs.
It did not reproduce the longer OOLONG coverage failure. No GEPA ran and the
Fleet holdout stayed sealed. MLflow run `c3018bbf672b4a21ae659af1da934e8c`
recorded 12 scored rollouts. Estimated model spend was $0.01476 and the
combined reservation was $4.61.

## Offline diagnostic: paired classification control (2026-12-07)

The [development runner](../scripts/diagnostics/classification_control.py) compared the same
24-, 40-, and 64-record files with visible and hidden status labels, twice per
condition with GPT-6 Luna on Daytona. It required a complete row-ID-to-label
artifact with every label correct before certifying the reported open count.
A deterministic test rejected a correct total produced by two swapped labels,
duplicate IDs, and missing or unexpected IDs.

Both conditions passed 6/6. All 256 row labels per condition matched the source.
The short synthetic fixtures use a small vocabulary of current-status phrases,
so this establishes the verification path without reproducing the semantic
classification difficulty of the public OOLONG sample. The repeatability gate
found zero qualifying failure lineages. GEPA was skipped and the holdout
remained sealed. MLflow run `d743194a9bdb4de7aa07b6661cb7cb5a` archived all 12
rollouts. Model spend was estimated at $0.018 and the combined reservation
was $4.63. Evidence is under
`.fleet-evidence/fleet-classification-control-2026-12-07/`.

## Offline diagnostic: external OOLONG workspace audit (2026-12-07)

The [audit runner](evaluation.md#external-oolong-workspace-audit) evaluated
the current native default RLM with OpenAI direct GPT-6 Luna and Daytona.
The eight OOLONG-synth validation rows came from Hugging Face revision
`81d2f8d9349f6ff329d695f9be494051e9f05cb9`. They used eight distinct context
windows across the 8K and 16K tiers, with four categorical and four numeric
questions. Recounting the labeled source records confirmed all eight gold
answers. The local scorer matched the pinned upstream scorer on 32 controls.
[Dataset revision](https://huggingface.co/datasets/oolongbench/oolong-synth/tree/81d2f8d9349f6ff329d695f9be494051e9f05cb9) ·
[Upstream scorer](https://github.com/abertsch72/oolong/blob/0bb7eabe839218fee7fe8d007f41cfc2fd3ae24c/src/eval/eval_helpers.py)

| Answer type | Exact passes | Mean OOLONG score |
| --- | ---: | ---: |
| Categorical | 5/8 | 62.50% |
| Numeric | 0/8 | 22.69% |
| Total | 5/16 | 42.59% |

The Daytona traces show file reads on all 16 rollouts. Median latency was
24.66 seconds and mean root actions were 8.31. Numeric misses included
27 versus 28 and 166 versus 140. The graded score credits near misses.
The workspace input format differs from the benchmark's inline format.
The public sample stayed outside GEPA, and Fleet's six holdout cases stayed sealed.

The first MLflow run `2fa28730a05d443bbbb6a65351fac264` completed four rollouts
before the local report writer failed. The resumed run
`d0d7c55612574b469eb63e4f0ebf008a` retained those four scored outcomes and
completed the other 12. The local report and trace summary were verified
against the archived MLflow run. The 180 OpenAI calls cost an estimated
$0.10 at uncached rates. The combined conservative reservation was $6.67,
including $6.00 for four Daytona allocations. Evidence is under
`.fleet-evidence/fleet-oolong-workspace-2026-12-07/`.

## Fleet challenge v1 (2026-12-07)

### GPT-6 Luna action-instruction ablation

The [development runner](evaluation.md#gpt-6-luna-development-ablation) compared
the frozen incumbent with a short instruction to identify the governing clause,
check record coverage, derive the last matching ID in file order, and submit
checked JSON. Both arms ran with OpenAI direct `gpt-6-luna`, reasoning effort
`none`, and the same Daytona image and limits. Each completion had a
2,048-token ceiling. Four responses reached that ceiling.

| Development result | Incumbent | Added action instruction |
| --- | ---: | ---: |
| Long-context exact passes | 10/18 | 12/18 |
| Fresh long-context subset | 4/9 | 6/9 |
| Workspace control passes | 4/6 | 4/6 |
| Long-context valid JSON | 18/18 | 18/18 |
| Long-context exact counts | 10/18 | 14/18 |
| Long-context exact last ID | 18/18 | 15/18 |
| Composite score | 57.92% | 64.79% |
| Median case latency | 14.99 s | 35.48 s |

All 48 scheduled outcomes were measured. The two additional long-context
passes fell short of the four-pass gate. The fresh lineages account for the
entire pass gain. Both arms failed both chart-control repeats. GEPA was
skipped, Command Code received zero requests, and the holdout stayed sealed.

Daytona 503s produced 19 unscored attempts. Retries on fresh sandboxes filled
the unmeasured slots and preserved completed scores. The failed MLflow run
`a6b94c93bc3e44c09633032948e71c1b` and the completed run
`98f5800382a749229e806dfd165f4492` share one local experiment. The archive has
48 completed rollout traces and the final DSPy-derived reports. A separate
preflight stopped before scoring when Daytona initially omitted its resource
limits. The reservation for that attempt stayed in the ledger.

Including that preflight, 657 OpenAI requests returned GPT-6 Luna. Model usage
cost an estimated $0.37 at uncached rates. The conservative reservation was
$14.51 of the $25 cap, including $12.00 reserved for eight Daytona allocations.
The inventory confirmed all eight were destroyed. Private results and cost
ledgers are under `.fleet-evidence/fleet-challenge-v1-luna-2026-12-07-run/`.
[GPT-6 Luna pricing](https://developers.openai.com/api/docs/models/gpt-6-luna) ·
[Daytona pricing](https://www.daytona.com/pricing)

### Initial challenge pilot

The [challenge pilot](evaluation.md#challenge-benchmark-and-gepa-comparisons) used the native default RLM resolved from the serving configuration, based on [PR #857](https://github.com/Qredence/fleet-rlm/pull/857). Its state digest was `77b8d0ee803d2224f4dde2efb730362a0199270fb2260ad10372a8d806c63c37`. All model roles used `gpt-4.1-mini-2025-04-14` as the evaluation profile on real Daytona workspaces. The configured deployment model was DeepSeek V4.1 Flash. These are measurements of the default instructions under the pinned evaluation profile.

### Evaluation-only baseline

| Family | Train passes | Validation passes |
| --- | ---: | ---: |
| OOLONG-style long-context ledger | 0/3 | 0/3 |
| Computational workspace | 2/3 | 1/3 |
| Total | 2/6 | 1/6 |

All 12 development cases returned measurable outcomes in one worker lane before search began. Both workspace policy-source cases passed. Both chart cases failed the full answer and artifact contract, and the validation chart explicitly failed bar geometry. Across development, six answers failed strict JSON parsing and three parsed but gave wrong values. Median case latency was 31.19 seconds. MLflow run `32653c20a68d4fb4ab64801c4221c7f5` contains the case-level evidence.

### Comparison protocol

Standard, diagnostic and guided GEPA used the same six training and six validation cases, seed 7, two worker lanes, an explicit budget of 30 search metric calls per arm, and one scored validation repeat per arm. DSPy caches were disabled. All arms used an instance frontier, ten RLM iterations, a shared budget of five sub-model and child-agent calls, and recursion depth two. Standard used program-level feedback. Diagnostic added component feedback. Guided kept the diagnostic metric and supplied trusted instructions to the native proposer.

The selection rule ranked changed candidates by validation pass count, then by validation composite score, then by standard, diagnostic, guided order. Only a selected changed candidate and the incumbent could enter the paired holdout. The development baseline predates the optional URL allowlist check. The three search arms used the same metric revision, and the challenge rows use exact source IDs and structured verifiers throughout.

### Live results

| GEPA arm | Search metric calls | Native seed → selected score | Fresh validation passes, incumbent → selected | Median case latency, incumbent → selected |
| --- | ---: | ---: | ---: | ---: |
| Standard | 21 | 16.67% → 16.67% | 1/6 → 3/6 | 33.18 s → 26.53 s |
| Diagnostic | 21 | 33.33% → 33.33% | 0/6 → 2/6 | 27.35 s → 32.88 s |
| Guided proposer | 27 | 45.83% → 45.83% | 1/6 → 0/6 | 31.13 s → 34.30 s |

**All three arms retained the incumbent instructions.** Fresh validation scores and latency moved even when instructions stayed identical. Every fresh validation pass came from workspace cases. The single seed, one repeat per case, and shared task templates limit the comparison to a pilot on new fixture lineages.

- Standard admitted one action proposal to full validation. It carried training source IDs and region labels into its instructions and scored 0/6.
- Diagnostic rejected both action proposals on their training mini-batches. Each scored 0.75 against its parent's 1.0 total.
- Guided tied its parent on the first action proposal. Its other proposal told the RLM to derive IDs and policy rules from the input, verify intermediate computations, and keep the requested output format. It scored 0/6 on full validation.
- An extraction round in each arm had no usable examples in native GEPA's selected mini-batch. Those rounds produced no proposals. Across the four live runs the model histories recorded no sub-model calls, so the pilot provides no evidence of improved recursive decomposition.

**Independent qualification was skipped.** No search arm selected a changed program. The six holdout cases stayed sealed and no candidate was promoted.

| Phase | MLflow run ID | Provider calls | Input tokens | Output tokens | Estimated model cost |
| --- | --- | ---: | ---: | ---: | ---: |
| Development baseline | `32653c20a68d4fb4ab64801c4221c7f5` | 80 | 380,447 | 19,938 | $0.18 |
| Standard | `d3da5d32599e4d8bac709ee401f6965c` | 242 | 1,140,984 | 53,821 | $0.54 |
| Diagnostic | `bbe9698409524ceab044472ddc643108` | 224 | 1,072,385 | 50,483 | $0.51 |
| Guided | `3f7be507015449d5b937fe13a559d1db` | 259 | 1,213,600 | 59,366 | $0.58 |

All 805 metered provider requests succeeded. Model usage totals $1.82 at uncached rates. The model reservation ledger recorded $9.89. Pricing seven allocations at their 15-minute timeout, the observed resource limits, the highest listed core and memory rates, and a 2× regional multiplier gives a $10.45 Daytona ceiling. Together the reservations and resource ceiling total $20.34 against the $25 cap. The Daytona figure is a capacity estimate. [OpenAI model pricing](https://developers.openai.com/api/docs/models/gpt-4.1-mini) · [Daytona pricing](https://www.daytona.com/pricing)

Per-case reports, provider usage, reflection outcomes and the SQLite MLflow experiment are archived privately under `.fleet-evidence/fleet-challenge-v1-2026-12-07/`. The archive contains 122 completed traces. The pinned real-model profile used a 2,048-token cap per completion and a 250 KB request envelope.

### Deterministic verification

The canonical verifiers accepted matching charts and rejected the same labels on swapped bars, a mislabeled chart, unsupported source citations, and malformed structured responses. The original 34-case file matched PR #857 byte for byte. `make check-backend` passed with 442 tests passed and five skipped, and the installed-wheel smoke loaded all 18 challenge fixtures.

The native hybrid frontier was exercised separately with a deterministic DSPy 3.5.0 and GEPA 0.1.4 seed program. The native result exposed `correctness` and `verified_efficiency` aggregate objectives with values `1.0` and `1.0`. This verified objective plumbing on the seed. [DSPy 3.5.0 GEPA implementation](https://github.com/stanfordnlp/dspy/blob/3.5.0/dspy/teleprompt/gepa/gepa.py) · [GEPA 0.1.4 API](https://github.com/gepa-ai/gepa/blob/v0.1.4/src/gepa/api.py)

### Corrective XML retry (2026-12-11)

The optimization worker requests one corrective XML response when the native RLM action fails both the initial XML parse and DSPy's JSON fallback. The two-case Daytona smoke used the same DeepSeek V4.1 Flash route and incumbent as the preceding Browser baseline. Both cases passed exact verification. `train:long-context:2` recovered one action after both parsers failed. `val:workspace:0` completed without correction. Daytona reported both smoke sandboxes destroyed. [Smoke traces](http://127.0.0.1:5001/#/experiments/74/runs/82644b19b88249f1bf35be121aabeec4)

The Browser rerun accounted for all 36 development rollouts. It produced 35 usable outcomes and 29 exact passes, compared with 27 usable outcomes and 21 exact passes before the retry. Six of seven corrective retries recovered an action. The third `train:long-context:2` repeat remained unscored because the corrective response lacked the expected XML field tag. The six verifier failures came from the two workspace chart cases. Both Daytona sandboxes were destroyed. The 36-outcome gate remains unmet. The six holdout cases stayed sealed and GEPA did not run. [Browser job report](http://127.0.0.1:8000/api/optimizations/jobs/01a2672b-e703-7609-8a9a-726c3ced8410) · [Baseline traces](http://127.0.0.1:5001/#/experiments/74/runs/837b680f63b44071b33495a8bb13da8b)

### Component selection audit (2026-12-12)

On `9cca6c729`, the December 11 [development run](http://127.0.0.1:5001/#/experiments/74/runs/837b680f63b44071b33495a8bb13da8b)
had 14 passes, three failures and one missing outcome on train, and 15 passes
and three failures on validation. All 12 development fixture hashes, both
split hashes, the metric and the default incumbent (`44200b445893`) matched.
PR #865 changed the qualification report labels without changing thresholds.

- **Action format.** On [train long-context 2, repeat 3](http://127.0.0.1:5001/#/experiments/74/traces?traceId=tr-348a0f47d9912486f9e8e1c91a7dfb29),
  the model returned DSML tool markup, fenced Python on JSON fallback and
  DSML again on XML correction. All three calls finished with `stop`.
  Daytona started and stopped normally. The first action never parsed, so
  the verifier received no prediction. This remains an unscored model failure.
- **Chart answers.** All three repeats of `train:workspace:1` and
  `val:workspace:1` returned the correct regional counts and attached the
  requested SVG. Replaying all six saved artifacts through the canonical
  verifier found no geometry or label errors. Each answer put the regions at
  the top level. The strict schema requires a `counts` wrapper. The prompt's
  “JSON object containing counts” admits both readings. All six zeros stand.
  These measure schema compliance and give no evidence of incorrect plotting.

The 36 traces accounted for 254 root calls and seven submodel calls. The job
reported 1,886,305 input and 112,383 output tokens, including the three failed
action responses. At [Command Code's uncached rates](https://commandcode.ai/blog/deepseek-v4-1-flash-60-usage-is-now-permanent)
that is about $0.35. The gateway did not report a billed amount. The job took
13 min 6 s with two workers, giving an upper bound of about 26.2 sandbox-minutes
within the job window.

### Component selection experiment (2026-12-12)

The [comparison protocol](evaluation.md#challenge-benchmark-and-gepa-comparisons)
requires 36 usable development outcomes before search. Both new baselines
retained every scheduled attempt. No individual failure was resampled.

| Development run | Train passes | Validation passes | Measured | Composite |
| --- | ---: | ---: | ---: | ---: |
| [Unmodified main](http://127.0.0.1:5001/#/experiments/74/runs/cd9f8bd1a1d541fdad37186589466cac) | 15/18 | 14/18 | 35/36 | Incomplete |
| [After reporting fix](http://127.0.0.1:5001/#/experiments/74/runs/109d3492803741e0a07ff93bba9668e2) | 13/18 | 15/18 | 36/36 | 77.22% |

Unmodified main reproduced the [terminal action error](http://127.0.0.1:5001/#/experiments/74/traces?traceId=tr-5679560b22817f36fef6eab8b2b410f6)
on the same case and repeat as December 11. Five chart answers missed the
wrapper and one validation aggregation gave wrong counts. DSPy assigned
the parse exception a scalar zero without calling the verifier, leaving
Fleet without a structured result.

For experimental Challenge evaluations only, a nonempty malformed root action
after XML correction now reaches the verifier with no submitted answer and
completion `action_format_error`. Infrastructure exceptions still leave
missing evidence. Native GEPA retains the exception for reflection.
Qualification, scoring and benchmark inputs are unchanged.

The second full run had 36 distinct case/repeat pairs and 36 MLflow assessments.
The [format failure](http://127.0.0.1:5001/#/experiments/74/traces?traceId=tr-57da15be30a16f18e1bf03c7da4028d2)
on `train:long-context:2` repeat 2 received zero from the strict JSON verifier.
One other training answer missed the counts and last ID. All six chart answers
omitted the wrapper. These misses met the review gate for search.

Both searches used the December 11 native incumbent `44200b445893`, Command Code
DeepSeek V4.1 Flash for all four roles, DSPy 3.5.0, GEPA 0.1.4, diagnostic
feedback, instance frontier, seed 7, two Daytona workers and fresh log directories.
DSPy caching was off. Each search had an 80-call ceiling and separate fresh
validation of the incumbent and native winner, three repeats per lineage.
The development rule ranks transferable instruction changes with complete
validation by exact passes, then composite, then default on a tie.

| Development evidence | Native round-robin | Action only |
| --- | ---: | ---: |
| Search calls used / limit | 69/80 | 69/80 |
| Native seed → selected, six validation cases | 82.50% → 100% | 83.33% → 100% |
| Action selections / usable reflective examples | 3 / 9 | 5 / 15 |
| Extraction selections / usable reflective examples | 3 / 0 | 0 / 0 |
| Proposals attempted / produced / accepted for full validation | 3 / 3 / 3 | 5 / 5 / 4 |
| Perfect parent minibatches skipped before selection | 6 | 3 |
| Fresh passes, incumbent → selected | 15/18 → 18/18 | 13/18 → 17/18 |
| Fresh composite | 82.50% → 99.72% | 71.67% → 94.44% |
| Mean actions | 6.33 → 3.89 | 5.28 → 2.00 |
| Mean elapsed per case | 36.91 → 26.19 s | 26.35 → 31.64 s |

Fleet stops before a possible 12-call iteration could exceed the limit.
Each arm used 69 calls plus 36 fresh validation rollouts. Reflective examples
count the records passed to the proposer across iterations. Both winners
changed only `rlm.generate_action`.

- **Round-robin.** All three `rlm.extract` rounds lacked usable traces and
  produced no proposal. The three accepted action edits scored 82.50%, 100%
  and 66.67% in order. Candidate 2 added explicit JSON nesting, final-outcome
  parsing rules, revision checks and an independent count check. All three
  additional fresh passes came from the chart case.
- **Action only.** The first proposal tied its parent at 2/3 and was rejected.
  The next four scored 100%, 83.33%, 100% and 100% on full validation. GEPA
  selected candidate 1, which added parsing expressions and coverage checks
  but copied the exact regional counts from a training answer into an example.
  Fresh validation recovered two incumbent action-format failures and two
  chart misses. One chart answer still omitted the wrapper.

**Development decision.** Round-robin candidate 2 won on fresh passes and
composite. Its instructions retain training names and SVG coordinates but
compute the answers and worked on different validation regions. The shared
templates limit generalization. Action-only produced more proposals but
finished one pass behind. The two incumbent measurements differed by two
passes. This single seed does not establish a superior selector.

The unedited [round-robin artifact](http://127.0.0.1:5001/#/experiments/74/runs/8e7e516d58f24824bb618d8f00b3aa1a)
was frozen at 06:34:21 UTC before opening the holdout. Its SHA-256 is
`efa7542993d56972a223298d2ce2baa3e913ad51517f20885bf42d30269e0ed5`.

#### Frozen holdout comparison

The [independent run](http://127.0.0.1:5001/#/experiments/74/runs/2daae0dea16548eca44b3033ac59db3e)
verified the frozen digest and evaluated only the six disjoint holdout lineages,
three repeats each. On reload, Fleet appended its standard submission and
action-format guidance to the saved action instruction. Extraction was unchanged.

| Holdout measure | Original incumbent | Frozen round-robin candidate |
| --- | ---: | ---: |
| Exact passes | 15/18 | 18/18 |
| Long-context / workspace | 9/9 · 6/9 | 9/9 · 9/9 |
| Composite | 83.06% | 99.17% |
| Mean actions / elapsed per case | 5.44 · 46.75 s | 3.83 · 18.60 s |
| Python errors | 1 | 3 |
| Provider requests | 125 | 71 |
| Input / output tokens | 768,768 / 58,299 | 353,732 / 25,845 |

**All three gains came from one chart lineage.** Both sides computed the
right totals and passed SVG checks on every repeat. Only the candidate nested
the totals under `counts`. Long-context accuracy was already 9/9. The candidate
passed the comparison with no paired regressions or blocking failures, but
had two more Python errors. The evidence supports a schema-compliance gain on
these templates. Both search artifacts and the comparison remain ineligible
for production. No promotion or default-selector change was made.

#### Run ledger

| Phase and local MLflow run ID | Requests | Input tokens | Output tokens | Uncached USD | Aggregate sandbox minutes |
| --- | ---: | ---: | ---: | ---: | ---: |
| Initial [`cd9f8bd1a1d541fdad37186589466cac`](http://127.0.0.1:5001/#/experiments/74/runs/cd9f8bd1a1d541fdad37186589466cac) | 249 | 1,851,719 | 100,387 | $0.3380 | 22.87 |
| Complete [`109d3492803741e0a07ff93bba9668e2`](http://127.0.0.1:5001/#/experiments/74/runs/109d3492803741e0a07ff93bba9668e2) | 258 | 1,868,012 | 109,909 | $0.3461 | 23.34 |
| Round-robin [`8e7e516d58f24824bb618d8f00b3aa1a`](http://127.0.0.1:5001/#/experiments/74/runs/8e7e516d58f24824bb618d8f00b3aa1a) | 572 | 3,643,526 | 288,299 | $0.7195 | 64.43 |
| Action only [`e45b9604fea54e729935d88f558d6139`](http://127.0.0.1:5001/#/experiments/74/runs/e45b9604fea54e729935d88f558d6139) | 386 | 2,266,159 | 527,689 | $0.6565 | 80.14 |
| Holdout [`2daae0dea16548eca44b3033ac59db3e`](http://127.0.0.1:5001/#/experiments/74/runs/2daae0dea16548eca44b3033ac59db3e) | 196 | 1,122,500 | 84,144 | $0.2189 | 20.23 |
| Total | 1,661 | 10,751,916 | 1,110,428 | $2.2790 | 211.01 |

Both searches include fresh validation and reflection. The provider ledger
counted two more round-robin calls and one more action-only call than the
DSPy role histories. All requests returned HTTP 200. Charging every input
at $0.15/M and output at $0.60/M, including 6,861,568 cached input tokens at
the full rate, kept estimated usage under the $10 ceiling. The gateway did
not report the bill. Aggregate time from allocation through cleanup stayed
under eight hours. Daytona returned destroyed or absent for all ten sandboxes.

MLflow warned about immutable module parameters during candidate evaluation.
All five archived reports and both candidate artifacts matched the local files
byte for byte. Private traces, metering, the reporting patch and the freeze
record are under `.fleet-evidence/challenge-selector-2026-12-12/`.

## Automatic skill routing (2026-12-03)

The session and MLflow links in this section refer to the evaluation host’s local services.

The [frozen dataset](../backend/eval_datasets/skill_routing_implicit.jsonl) has 26 training lineages and 30 held-out lineages. The [paired runner](../scripts/diagnostics/skill_routing_acceptance.py) completed three cache-free repeats per holdout with `typesafe:jev-1.14.0` and DSPy 3.5.0. The incumbent was `57eb08464`. The candidate used the `0.70` default for every skill.

| Holdout metric | Incumbent | Candidate | Gate |
| --- | ---: | ---: | --- |
| Required-skill recall | 82.8% | 100% | Pass, +17.2 points |
| Turns with any extra activation | 3.3% | 7.8% | Pass, +4.4 points |
| Turns violating explicit exclusions | 3 of 90 | 0 of 90 | Pass, zero new violations |

The ReAnchor job completed through **Optimization → Skill Selector** in Browser. It kept the default thresholds and scored 96.67% mean set F1 both before and after calibration. Its save gate discarded the candidate. [Calibration run](http://127.0.0.1:5001/#/experiments/74/runs/153493dc84a047f6ad4fd3fca49922c0)

In Browser, GPT-6 Luna produced an SVG from an uploaded CSV. Activity showed automatic selection of `chart-visualization` and `data-analysis`. Independently measuring bar heights against the axis scale reproduced the CSV totals of North 47, South 91, and West 30. The follow-up selected no skills and returned 168. A separate unpinned request selected the installed parcel skill and returned `REVIEW` for 501 g. [Chart session](http://localhost:5173/#/sessions/01a23bee-6116-7ac9-8d3f-af7f681aa20d) · [Parcel session](http://localhost:5173/#/sessions/01a23be7-1287-7a77-ac1e-47188c2b08fa)

The GPT-6 Luna skill revision run selected `skill-creator`, validated the generated 1,017-byte `SKILL.md`, and passed the matching chart, swapped bars, and label-only controls. The swapped chart reported EU 80 versus 120 and US 120 versus 80. [Revision evaluation run](http://127.0.0.1:5001/#/experiments/74/runs/996af84619444d5498fa5439a4233e07)

## Live bundled Skill checks

Start the baseline and candidate against separate test Neon branches, Daytona volumes,
skills directories, and MLflow experiments. Use the same model IDs, snapshot, and budgets
for both arms, with model caching disabled. The environment file must point to the same
test database as the target HTTP server. The creator case seeds synthetic test memories
there and installs a test skill in the deployment's skills directory.

```sh
cd backend
uv run --locked --with openpyxl --with matplotlib --with pillow \
  --env-file "$FLEET_EVAL_ENV" python ../scripts/fleet_workflow_baseline.py \
  --bundled-skills --url "$FLEET_EVAL_URL" --repeats 5 \
  --output-dir "$FLEET_EVAL_OUTPUT"
```

Check `workflow.json` for the per-case outcomes, trace IDs, model calls, tokens, latency,
and Daytona execution evidence. Use `--case` to repeat a specific fixture or run
`--case skill-creator --case route-data-and-chart --case chart-svg` on the rebuilt
snapshot. Use `--case chart-png-fallback` with a sub-model endpoint that rejects image
inputs to verify the local PNG checks and artifact survive the failure. The runner deletes its test sessions and seeded global memories.
Discard the isolated skills directories when the evaluation is complete.

## Baseline results

| Surface | Correct | Median model calls | Median tokens | Median trace time |
| --- | ---: | ---: | ---: | ---: |
| Live Fleet HTTP workflows | 49/50 | | | |
| Offline RLM | 34/35 | 2 | 4,744 | 6.354 s |
| Offline Flex | 35/35 | 1 | 873 | 2.476 s |

- Live approval before and after, same-session recall, and fresh-session isolation each passed 5/5. Birch invalid input passed 4/5. The failure returned a checksum for a fraction even though the Birch skill was active. Daytona provisioning interrupted seven initial executions. After stopping the task's evaluation sandboxes, all seven scored retries completed. [Live workflow run](http://127.0.0.1:5001/#/experiments/1/runs/106f8121f36c4047ab2859586bf79388)
- The offline RLM miss returned the absent-memory fallback despite receiving the approved synthetic fact. Flex passed all cases on this fixture-free set. [RLM run](http://127.0.0.1:5001/#/experiments/1/runs/78502f9abb154cd6adbf45b83c8ca47b) · [Flex run](http://127.0.0.1:5001/#/experiments/1/runs/1c0e44e6cc6c47bd8f46fc3136b6a723)
- The original million-row CSV and 48 MB archive passed the live fixture, answer, and artifact checks. [CSV trace](http://127.0.0.1:5001/#/experiments/1/traces?workflowType=genai&traceId=tr-0bc607b43f195432ca5e5564a54473c9) · [Archive trace](http://127.0.0.1:5001/#/experiments/1/traces?workflowType=genai&traceId=tr-04b7422ed43ae71c55f9046450926b65)

## Optimization routes

Run the RLM correctness pilot after reviewing the baseline. Supply `FLEET_EVAL_DATABASE_URL` for an isolated Neon branch. The pilot uses the JSONL-equivalent reviewed fixture set from MLflow, so it does not read examples from Neon. Its database URL guard prevents selecting the serving endpoint.

```sh
uv run --locked python ../scripts/diagnostics/gepa_pilot.py --output-dir "$FLEET_EVAL_OUTPUT/gepa"
```

GEPA uses seven trace-derived training rows and six separately authored validation rows. The frozen holdout contains six additional cases from disjoint fixture lineages. The comparison runs the incumbent and candidate five times per holdout case. A candidate is eligible for a separate live canary only if it improves exact correctness, passes all blocking rows, and introduces zero paired regressions.

ReAnchor requires separately reviewed labels for automatic skill activation or memory save, update, skip, and scope. The baseline misses occurred during answer generation. There is no measured gate failure in this dataset to justify ReAnchor. Keep the current gate configurations and the serving RLM until there is a qualifying result.

## GEPA outcome

The incumbent and proposed action instructions tied at 6/6 on validation. GEPA selected the incumbent. Two independent passes of that selected program on the frozen holdout both scored 30/30. No artifact qualified for a live canary.

| Phase | Traced executions | Model calls | Tokens |
| --- | ---: | ---: | ---: |
| Search rollouts | 51 | 96 | 23,037 |
| Reflection | 1 | 1 | 8,259 |
| Incumbent holdout | 30 | 54 | 108,125 |
| Selected-program holdout | 30 | 58 | 120,740 |

The native budget was set to 50, and its final three-example batch brought the actual count to 51. The checked-in pilot now reserves room for the next batch and records the library's actual search count. That adjustment was checked offline. The live result above used the original native batching.

[GEPA pilot run](http://127.0.0.1:5001/#/experiments/1/runs/f1333d49e4224ea486074a103a8ec30a)

## Hardened offline optimization cycle (2026-11-25)

The hardened offline harness in `backend/src/fleet_rlm/optimize.py` runs ReAnchor and GEPA against lineage-disjoint JSONL datasets (`backend/eval_datasets/skills.jsonl`, `backend/eval_datasets/memory.jsonl`, `backend/eval_datasets/rlm.jsonl`, and `backend/eval_datasets/fixtures.py`) using an ephemeral Neon branch and canonical `FLEET_SKILLS_DIR=skills`.

Run the same targets on the current checkout with these commands.

```sh
cd backend
FLEET_SKILLS_DIR=skills FLEET_MLFLOW_EXPERIMENT=fleet-optimization-20261125 \
  uv run --locked --env-file .env env -u DAYTONA_V2_API_URL \
  python -m fleet_rlm.optimize --target skills --database-url "$NEON_BRANCH_URL" \
  --dataset eval_datasets/skills.jsonl --output artifacts/skill_selector.json \
  --log-dir "$FLEET_OPT_LOG_DIR/skills"

FLEET_SKILLS_DIR=skills FLEET_MLFLOW_EXPERIMENT=fleet-optimization-20261125 \
  uv run --locked --env-file .env env -u DAYTONA_V2_API_URL \
  python -m fleet_rlm.optimize --target memory --database-url "$NEON_BRANCH_URL" \
  --dataset eval_datasets/memory.jsonl --output artifacts/memory_gate.json \
  --log-dir "$FLEET_OPT_LOG_DIR/memory"

FLEET_DAYTONA_IMAGE=fleet-rlm-hardening-a5a3486ca757 \
  FLEET_SKILLS_DIR=skills FLEET_MLFLOW_EXPERIMENT=fleet-optimization-20261125 \
  uv run --locked --env-file .env env -u DAYTONA_V2_API_URL \
  python -m fleet_rlm.optimize --target rlm --program rlm --database-url "$NEON_BRANCH_URL" \
  --dataset eval_datasets/rlm.jsonl --output artifacts/rlm_program.json \
  --max-metric-calls 80 --holdout-repeats 3 --num-threads 3 \
  --log-dir "$FLEET_OPT_LOG_DIR/rlm"
```

### Phase 3 offline optimization results

All runs logged to local MLflow [experiment 41](http://127.0.0.1:5001/#/experiments/41) (`fleet-optimization-20261125`).

| Target | Method | Split (train/val/holdout) | Baseline | Optimized | Gate outcome | MLflow run |
| --- | --- | --- | ---: | ---: | --- | --- |
| `skills` (`SkillSelector`) | ReAnchor | 73 / — / 41 | 0.8171 | 0.9512 | Discarded (`fp_rate 0.0 -> 0.25` on 2/8 negatives; `fn_rate 0.303 -> 0.0`) | [skills run](http://127.0.0.1:5001/#/experiments/41/runs/8b5561fefb3444dd8f0eeb6b4724fe90) |
| `memory` (`MemoryGate`) | ReAnchor | 65 / — / 35 | 0.7714 | 0.8286 | **Saved & qualified** (`fp_rate 0.25 -> 0.25`, `auto_approve_fp_count 0 -> 0`, `fn_rate 0.2105 -> 0.1053`, action/scope accuracy `0.7895 -> 0.8947`) | [memory run](http://127.0.0.1:5001/#/experiments/41/runs/f21e3b4160f14c809960eb9203cc5866) |
| `rlm` (root `dspy.RLM`) | GEPA (`66/80` search calls, 3 repeats) | 14 / 9 / 11 | 89.73 | 90.15 | Discarded (`instructions_changed=false`; base scored `99.44%` on val; `0` blocking failures, `0` paired regressions) | [rlm run](http://127.0.0.1:5001/#/experiments/41/runs/0fc8a5fe4b6e4fad8f16b25d27cc7e76) |

- `MemoryGate` calibration fitted `worth_saving.threshold = 0.06` and `action.weights = {"insert": 0.7, "update": 1.0, "skip": 1.0}` against resolved TypeSafe model snapshot `jev-1.14.0`, writing the untracked artifact `backend/artifacts/memory_gate.json`.
- Auditing the RLM holdout report surfaced a latent `_repeat` drop across `dspy.Example.with_inputs()`; fixed in commit `b9ae4bde6` by renaming to `eval_repeat` with a regression test in `backend/tests/test_phase5_optimize.py`.

### Phase 4 paired live HTTP canary and promotion

Both arms ran against isolated Neon branches, branch-scoped Neon Object Storage, isolated temporary `FLEET_SKILLS_DIR` directories (`skills_count=8` via `fallback_to_bundled=True`), `FLEET_DAYTONA_IMAGE=fleet-rlm-hardening-a5a3486ca757`, `openai/deepseek/deepseek-v4.1-flash`, and pinned `FLEET_DECISION_MODEL=typesafe:jev-1.14.0` (verified directly on the wire).

| Canary check | Baseline (`memory_gate_path=None`, [exp 42](http://127.0.0.1:5001/#/experiments/42)) | Candidate (`artifacts/memory_gate.json`, [exp 43](http://127.0.0.1:5001/#/experiments/43)) |
| --- | --- | --- |
| Live memory consolidation (8 turns/arm) | `TP=2/4` (`recall=0.50`), `FP=0/4`, `auto_approved_fp=0` | `TP=2/4` (`recall=0.50`), `FP=0/4`, `auto_approved_fp=0` |
| Duplicate memory turn (`N4`) | Skipped (`action=skip`, `p=0.88`) | Skipped (`action=skip`, `p=0.84`) |
| Stray post-turn memories after bundled smoke | `1` | `0` |
| Bundled skills smoke (`--repeats 2`, 6 cases / 14 rows) | `12/14` ([run](http://127.0.0.1:5001/#/experiments/42/runs/92ca109981eb404a959ff143dbff1aec)) | `11/14` ([run](http://127.0.0.1:5001/#/experiments/43/runs/f443b39da21b4c0b99be767235709b33)) |
| Live Tavily `web-research` + multi-turn follow-up | PASS (`web-research` active on T1, `[]` on T2) | PASS (`web-research` active on T1, `[]` on T2) |

- Both arms missed `route-workbook` (`0/2`, uncalibrated `SkillSelector`); the single `skill-creator-reuse` candidate repeat miss was traced to stochastic LLM authoring variance in the generated `SKILL.md` with zero `MemoryGate` involvement.
- **Promotion:** Enabled in untracked `backend/.env` with `FLEET_MEMORY_GATE_PATH=artifacts/memory_gate.json`, pinned `FLEET_DECISION_MODEL=typesafe:jev-1.14.0`, and `FLEET_SKILLS_DIR=skills`. `SkillSelector` and root `dspy.RLM` remain unoptimized until future candidates pass their promotion gates.

## Five-repeat routing release qualification, 2026-11-26

The candidate was merged main at `e665bff6a`. The reference was `d6bcbc84f`, immediately before the two Jev routing fixes. Both ran Daytona v2 using the same image and model settings on separate disposable Neon branches with branch-specific object storage, separate skills directories and separate MLflow experiments. DSPy memory and disk model caches were disabled. This comparison measures the routing release on v2.

### Jev routing

| Metric | Reference | Candidate |
| --- | ---: | ---: |
| Primary skill present or correct abstention | 155/205 | 205/205 |
| Exact ordered skill list | 145/205 | 205/205 |
| Exact matches per 41-case repeat | 30, 30, 27, 29, 29 | 41, 41, 41, 41, 41 |

Each arm used its own bundled registry. The reference numbers exclude a preliminary run that loaded the candidate checkout's skill directory, which affected recognition of bundled host tools. The five passes reuse the same 41 labeled cases. They measure repeatability on that corpus.

### Live HTTP workflows

**Release decision — hold.** Candidate routing passed every automatic-selection case, but the candidate cleared only 56 of 70 scheduled bundled checks and 7 of 10 recovery checks with verified traces. Eight bundled case/repeat pairs that passed on the reference did not pass on the candidate. Diagnostic replays are excluded from all qualification totals.

Both deployments reported `openai/deepseek/deepseek-v4.1-flash` for the root and child model, `typesafe:jev-1.14.0` for decisions, image `img_MDWBfg4msegHiPCgBbJh7W`, 20 iterations, 50 LM calls, and maximum depth 4. The bundled runner starts five repeat lanes concurrently per arm. The recovery runner runs both cases concurrently within each repeat. [Reference bundled run](http://127.0.0.1:5001/#/experiments/49/runs/cb438e02703646e99e189472c8390c95) · [Candidate bundled run](http://127.0.0.1:5001/#/experiments/50/runs/da17f90b8bb446a598ae8e04cca5877a)

| Workflow (passes out of five) | Reference | Candidate |
| --- | ---: | ---: |
| Null-key data analysis | 4 | 5 |
| PDF page evidence | 2 | 2 |
| Workbook missing formula cache | 3 | 4 |
| SVG chart | 5 | 4 |
| PNG chart | 5 | 3 |
| Welch reference / invalid input | 5 / 5 | 4 / 4 |
| Recursive artifacts | 5 | 4 |
| Automatic data-and-chart / workbook | 5 / 3 | 5 / 5 |
| Automatic no-skill / greeting | 5 / 5 | 5 / 5 |
| Create skill / reuse installed skill | 2 / 2 | 4 / 2 |
| CSV recovery after forced VM replacement, including traces | 2 | 4 |
| Recursive reconciliation, including traces | 4 | 3 |

**Bundled denominators.** The reference had 56 passes, seven scored failures, four unscored errors, and three reuse checks blocked by failed creation. The candidate had 56 passes, three scored failures, ten unscored errors, and one blocked reuse. The runner attached traces with Daytona execution evidence to 45/63 scored reference turns and 43/59 scored candidate turns.

**Paired regressions and diagnosis**

- Seven reference passes became unscored on the candidate: PNG repeats 1 and 4, SVG repeat 2, PDF repeat 1, recursive artifacts repeat 5, Welch invalid repeat 1, and Welch reference repeat 4. Nine of the ten candidate execution errors were HTTP 503 on file upload. The remaining one failed during the turn; the candidate server logged `NoSuchUpload`. The reference also logged two `NoSuchUpload` failures. The storage endpoints and credentials were distinct between arms.
- A controlled probe on candidate storage created two multipart uploads under sibling prefixes. A list restricted to the first prefix returned **both** keys. Fleet's [session cleanup](../backend/src/fleet_rlm/storage.py) aborts every upload returned by that list without checking its key. This establishes a mechanism by which cleanup can abort a neighboring session's upload. The individual HTTP 503s do not expose enough provider detail to attribute each one conclusively. Before release, verify each key belongs to the deleting session, then exercise concurrent upload and deletion on staged Neon storage.
- The eighth paired regression was skill reuse repeat 1. The expected generated skill was active, but its instructions required merchant, date, and total for every receipt. The approved rule only required three receipts. Given four IDs, the agent returned `NOT APPROVED`. Candidate reuse repeat 5 similarly returned `NEEDS_REVIEW` after the generated skill added mandatory fields and blocking checks. Candidate creation repeat 3 produced an installable document that omitted the required approval token, blocking its reuse check. These failures occurred after skill selection. Verify generated rules preserve the approved condition before counting installation as successful. [Repeat 1 trace](http://127.0.0.1:5001/#/experiments/50/traces?traceId=tr-8e9e4400f61fd426987fcced0514abb7) · [Repeat 5 trace](http://127.0.0.1:5001/#/experiments/50/traces?traceId=tr-5cfd829747666cf6dd57f86ed4e0d7f8)
- Both arms passed the answer, artifact, trajectory, and HTTP session-cleanup assertions on all ten recovery cases before trace verification. The reference lost five of 15 turn traces across four cases. The candidate lost three across three cases: reconciliation repeats 3 and 5, and CSV repeat 4. All three candidate cases passed on the reference. Direct lookup of all eight SSE-advertised trace IDs returned `RESOURCE_DOES_NOT_EXIST` from MLflow. Increasing the search result limit alone cannot recover them. Both servers also logged span-start warnings; the exporter failure mechanism remains unresolved.
- In the available recovery traces, maximum sandbox acquisition was 3.57 seconds on the reference (10 observations) and 4.83 seconds on the candidate (12), below the 120-second bound. Median Python cell duration after the first execution on each worker was 0.815 seconds (146 reference cells) and 0.793 seconds (147 candidate cells). The observed medians clear the 25% slowdown threshold; missing traces limit coverage.

A single-lane diagnostic replay of PDF page evidence and automatic workbook routing passed both cases on both arms. The replay supports an intermittent failure and does not replace the original attempts. [Reference replay](http://127.0.0.1:5001/#/experiments/49/runs/dd16320cabdf43ea864e8bfaa5951804) · [Candidate replay](http://127.0.0.1:5001/#/experiments/50/runs/b0153e30e0124f1dbf626f6a192eee6c)

Both Neon branches were deleted. The final Daytona inventory contained no matches for the recorded test VM IDs or run-derived VM names. Private per-repeat JSON is retained locally under `.fleet-evidence/qualification-e665bff6a/{baseline,candidate}/`. Requalification requires a fresh five-repeat run after the multipart isolation, trace export, and generated-skill fidelity issues are addressed.

## Multipart, tracing, and skill fidelity requalification, 2026-11-26

Compared merged main `e665bff6a` with the runtime and skills at `4bf6b19ff`. Each arm had a separate Neon database and object-storage endpoint, skill installation directory, and MLflow experiment. Both used the same Daytona image, serving and decision models, disabled DSPy caches, fixture set, and repeat counts as the preceding qualification.

| Check | Fresh main | Corrected candidate |
| --- | ---: | ---: |
| Exact primary, secondary and abstain routing across five 41-case holdouts | 205/205 | 205/205 |
| CSV replacement and recursive reconciliation, including trace verification | 4/10 | 10/10 |
| Recovery trace IDs retrieved directly from SSE links | 8/15 | 15/15 |
| Maximum sandbox acquisition in retrievable recovery traces | 2.87 s (8 observations) | 21.56 s (15 observations) |
| Median Python execution after each worker's first cell | 0.473 s (110 cells) | 0.475 s (201 cells) |

The 15 candidate recovery traces each had an independent `fleet.turn` root, the expected run tag, and Daytona execution spans. A separate client disconnect produced a retrievable cancelled root and the test session was deleted (HTTP 204). One previously missing ID on main had spans in the tracker database beneath the incoming FastAPI HTTP request while direct lookup reported incomplete export. Giving the worker its own root resolved the observed recovery failure. Occasional MLflow span-start warnings for `Predict.forward` remained. [Cancelled trace](http://127.0.0.1:5001/#/experiments/53/traces?traceId=tr-a388a8523cd5171d42e5296f1e5c904d)

On staged Neon storage, a sibling upload remained open while Fleet deleted the first session. Completing the sibling upload and reading its original bytes succeeded. Offline coverage additionally exercised a foreign-only page followed by owned keys and two upload IDs for the same key.

An independent generated-skill probe used an approved queue-label rule. The generated skill installed, and a fresh session returned the exact required handoff token from the label alone. All four opt-in live engine tests passed with the bundled skill registry. A preliminary test invocation pointed at an empty installation directory and failed on a missing `data-analysis` entry. The full local `make check` passed with 246 backend and 41 frontend tests. The four opt-in cases were skipped by the offline command. [Handoff experiment](http://127.0.0.1:5001/#/experiments/53/runs/b6900868ff51466298423ea962f7e3e5)

**Release decision — hold.** The corrected candidate passed **68/70** scheduled bundled checks. Fresh main passed **65/70**. Both candidate misses were paired regressions in the PDF workflow. Diagnostic probes are excluded from these totals. [Reference bundled run](http://127.0.0.1:5001/#/experiments/51/runs/ec8f6534b2894271b41af72e7d59a0e3) · [Candidate bundled run](http://127.0.0.1:5001/#/experiments/53/runs/227f672da03f4baea28d7805e45394d9)

| Bundled workflow | Main passes | Candidate passes |
| --- | ---: | ---: |
| PDF page evidence | 4/5 | 3/5 |
| Automatic workbook routing | 4/5 | 5/5 |
| Create skill from approved session rules | 5/5 | 5/5 |
| Reuse installed skill in a fresh session | 2/5 | 5/5 |
| Each of the other ten workflows | 5/5 | 5/5 |

All 69 scored candidate turns had correlated traces with Daytona evidence, compared with 48 of 69 scored reference turns. Each arm had one unscored turn. On main, workbook routing repeat 3 hit a sandbox startup error. Three reference reuse answers withheld approval despite the four supplied receipt IDs. The candidate returned the approved token in all five fresh sessions and on a separate check at the exact three-receipt boundary. The candidate server recorded no HTTP 503 or `NoSuchUpload` during this qualification.

- **PDF repeat 1** returned the correct count of 42 and correctly marked page 2 for OCR, but also attributed the count to page 2. The fixture places the sentence on page 1 and an image on page 2. The expected skill was active.
- **PDF repeat 4** disconnected without a final response. PostgreSQL rejected a NUL character during the JSONB update of `runs.ui_parts`. On the candidate database, the affected run belonged to the repeat-4 PDF session and still had status `running`. Its bound VM required manual cleanup. Daytona subsequently reported `destroyed`, and it was absent from the active inventory. Release follow-up must cover finalization with binary-derived tool output, terminal run state, automatic VM cleanup, and correct page attribution.

Private evidence is retained locally under `.fleet-evidence/requalification-4bf6b19ff/`. The reference, candidate, intermediate diagnostic, and offline-check Neon branches were disposed of after their runs.

## PDF attribution and binary transcript finalization, 2026-11-26

The earlier incorrect citation came from a PDF with shared image resources. The parser had correctly extracted “North depot shipped 42 crates” from physical page 1, while the image resource was discoverable from both pages. The extraction skill now verifies the figure against its own page and distinguishes resource references from content drawn on that page.

A controlled probe used the production HTTP, Neon and Daytona paths with a synthetic agent result. An embedded NUL in the answer, history and nested tool output completed with a visible `␀` in PostgreSQL. A second turn deliberately supplied an invalid JSON key after starting a child. PostgreSQL rejected the write. The fallback persisted a failed root, terminated the child, retired the VM and admitted a successful retry on a different VM. Deleting the test session returned HTTP 204. The database regression test also covers literal backslash-u text.

Fresh main `e665bff6a` passed 3/10 recovery workflows including traces and 43/70 scheduled bundled cases. Six of its 15 advertised recovery traces resolved directly. Its bundled results comprised 43 passes, three scored failures, 23 execution errors and one dependent reuse case blocked by creation. [Fresh main bundled run](http://127.0.0.1:5001/#/experiments/54/runs/3b576a328352482ba5989063bb22c5d0)

An intermediate candidate at `2083be75b` passed 10/10 recovery cases with all 15 traces retrievable. A reuse answer appended a global-memory token to the exact code requested by the user. The installed rule contained the correct code. The revised workspace instructions give the explicit output request precedence over recalled preferences.

The completed intermediate bundled runs scored 68/70 at `2083be75b` (one PDF timeout and one extra reuse token), 69/70 at `d342db443` (one wrong physical page), and 69/70 at `52a64392f` (one CSV source-total error). The wrong-page trace showed a correct passage on page 1 followed by a manually typed page 2 in the submitted JSON. The revised PDF skill carries the matched value, supporting passage and page number together into submission. On the CSV miss, €200 included only rows in the regional breakdown. The unfiltered file contained another €7 without a region and €13 in a void row. The revised data-analysis skill checks the €220 source total independently of grouped values. The prompts, fixtures and scorers used for the runs were unchanged.

**Final candidate `681600907` — release on hold.** Recovery and bundled workflows ran on separate fresh staging branches in parallel. All 10 recovery cases passed, and all 15 SSE-advertised IDs resolved to independent Fleet roots with matching run tags and Daytona execution evidence. Maximum acquisition time was 4.83 seconds across 15 observations. Median warm Python execution was 0.468 seconds across 181 cells (fresh main: 0.466 seconds across 139 cells). The offline `make check` passed 247 backend and 41 frontend tests. Three of four opt-in live engine tests passed on this candidate. The two-turn CSV test reached its history-growth check with three messages before and after the second turn; the assertion required an increase. The independent routing holdouts on main and on the earlier candidate both matched 205/205 expected decisions.

**Bundled workflows: 65/70 passed on the final candidate.** All five CSV repeats returned the correct regional amounts and €220 source total. All five PDF answers reported 42 crates and cited physical page 1. Repeats 3 and 5 returned an empty OCR list instead of flagging page 2, leaving the complete PDF gate at 3/5. All 67 scored turns had correlated traces. Two further cases were unscored after HTTP 503 on session deletion (installed-skill reuse repeat 5 and automatic no-skill repeat 2); both deletions subsequently returned HTTP 204. Automatic greeting repeat 2 was unscored after a workspace startup failure. Cleanup retries do not change the qualification totals. [Final bundled run](http://127.0.0.1:5001/#/experiments/62/runs/2f99b05c1c7a4daebd892a9ec077b01b)

The qualification gate remains in force. PR #760 is held on its branch. Private per-repeat reports and cleanup evidence are retained under `.fleet-evidence/pdf-csv-qualification-681600907/`.

## Research skills and artifact qualification, 2026-11-26

**Release decision: hold.** The proposed backend wheel contains ten discoverable skills. PDF assembly and cited document extraction have separate instructions. Excel creation, editing and audit share `xlsx`. Existing `@spreadsheet-audit` pins resolve to that skill. Markdown briefs use `report-writing`. Word and PowerPoint are independent evaluation candidates. Their basic cases tied the no-skill arm on correctness, and their harder template cases remain unscored.

The reference was checkout `341a8f796b251e54f6aba3699b6e47fe43160486`. Reference, no-skill and alternative instructions ran against a sandbox with the same analysis, OCR, recalculation and rendering tools. The original sandbox lacked Tesseract, Poppler, LibreOffice and the Word and PowerPoint Python libraries. The shared image supports the Office workflows even without special instructions. Runs used the Jev decision model (`typesafe:jev-1.14.0`) and DeepSeek Flash (`openai/deepseek/deepseek-v4.1-flash`) with DSPy caching disabled. Each scheduled comparison used five repeats. The results below identify the specific revisions or arms that returned evidence. They do not substitute intermediate runs for qualification of the final package.

### First-turn selection

The control and the final ten-skill registry both matched all **205/205** decisions on the original 41 holdout prompts. Across the 14 additional in-scope prompts, the control matched **35/70** and the ten-skill registry matched **70/70**. This includes the same XLSX filename with requests for record analysis, formula audit and workbook editing. Across the entire expanded set, the totals were **240/305** and **275/305** respectively. The remaining 30 decisions request one of the two deferred Office skills. Their expected labels were retained. The twelve-skill exploratory registry matched **295/295** on the earlier set, before the two harder Office prompts were added. These are repeated measurements on fixed phrasings.

### Independently checked results

| Workflow | Output evidence and decision |
| --- | --- |
| Extract two exhibits and assemble a cited appendix | Reference **1/5**, no skill **2/5**, revised PDF assembly **5/5**. Downloaded pages matched the scanned and native originals in the requested order. Median elapsed time and Python actions fell from **173 s / 20** on the reference to **27 s / 5**. Simple reorder and rotation passed **4/4 scored** on the final instructions. One repeat hit an infrastructure failure, including on retry. |
| Attribute text and classify pages for OCR | On the corrected fixture, the reference scored **0/5**, a refined combined PDF skill **3/5**, and the separate extraction skill **5/5**. A native page with 42 crates, a scanned VA74 note and an illustration-only page exercise distinct evidence requirements. Plain-text section extraction remains a separate case. |
| Author, edit and audit XLSX | The combined workbook skill passed **5/5 each** on authored workbooks, repairs and audits. The split authoring skill repaired **4/5**. The no-skill arm authored **4/5** and passed **5/5** repairs and audits. The reference passed all three on the upgraded image. Recalculation of a downloaded copy after changing 8 to 18 had to move the total from 20 to 30. The audit included a plausible SUM range that omitted a detail row. |
| Sourced Markdown brief | Reference, candidate and no skill passed all five file and citation checks. Four of five candidate files opened immediately after the title with both counts and the unresolved gap. All five no-skill files opened with audience or file metadata. Median candidate time was **31 s** versus **22 s** with no skill. This is a reader-facing improvement with a latency cost. |
| Reconcile records and preserve uncertainty | Five of five candidate answers reconciled gross and net units, named both source files and left an unsupported damage count unresolved. Reference and no skill also passed five of five. The concise evidence-centered instructions improved first-turn selection. |
| Word | The candidate and no-skill arms each passed **5/5 creation** and **5/5 basic edits**. The candidate took median **36 s / 7 actions** to create a report, compared with **17 s / 3** with no skill. All ten candidate pages were rendered. The bold-number and italic-unit template case had no scored executions. Defer automatic inclusion. |
| PowerPoint | Both arms passed **5/5 creation** and **5/5 basic edits**. Median deck creation took **110 s / 11 actions** with the candidate and **28 s / 3** with no skill. All twenty candidate slides were rendered. The editable-chart and unchanged-appendix comparison had no scored executions. Defer automatic inclusion. |
| Web research and generated skills | The direct URL, discovery and follow-up suite passed **15/15** with revised web instructions, **13/15** on the reference and **0/15** without the skill. An intermediate candidate passed **5/5 each** on approved-memory skill creation, pinned reuse and fresh automatic reuse. The no-skill arm passed **0/5** creator checks. Final-package reuse remains open. |

The reference passed **69/75** incumbent workflows. The later candidate returned **52 passes, zero scored failures and 13 unscored attempts**. Ten dependent reuse checks could not run after the five creator attempts failed to execute. Provider billing errors also prevented live checks of the stricter SVG bar geometry, the harder Office fixtures and the final wheel's artifact-download smoke test. Five valid outputs per canonical workflow and a complete incumbent comparison are still required. The selected ten-skill wheel was independently unpacked and its ten bodies and legacy alias verified. Its staged amd64 image is `img_GraWD9vrtr73bds11dJ5JF` in `us-east-ash-1`. The local shared check passed 247 backend tests and 41 frontend tests. Four opt-in backend tests were skipped.

The harness records selection and output separately, retains downloaded artifacts, and records per-turn duration, Python actions and trace IDs. The PDF scorer compares rendered output with the requested original pages. The replay accepts JSON surrounded by artifact handoff text and checks Word citations in paragraphs and tables. The same replay was applied to the saved comparison artifacts. Runs and raw outcomes are retained under `.fleet-evidence/catalog-341a8f796/`. [Reference incumbent run](http://127.0.0.1:5001/#/experiments/63/runs/86725bee536749158ad91bed7f54885b) · [Candidate incumbent run](http://127.0.0.1:5001/#/experiments/68/runs/84a0de5a787042edac7e46eb57e59662) · [PDF assembly run](http://127.0.0.1:5001/#/experiments/69/runs/ef2c7e67b99e47fdb69197f1076722d1) · [Workbook comparison](http://127.0.0.1:5001/#/experiments/66/runs/1afa753075a84b589ce76139fc5259f3) · [Final wheel smoke](http://127.0.0.1:5001/#/experiments/72/runs/9558417f591140f8ac5eeb65ee814044)

To reproduce, start a staging Fleet backend with the intended registry, an isolated database and the matched image. From `backend/`, use the following commands with the host's staging environment. Artifact verification also uses `soffice` and `pdftoppm` on the evaluation host. Set `FLEET_SKILLS_DIR` to the matching registry for standalone selector runs. The Office and alternative-format instructions live under [skill candidates](../backend/eval_datasets/skill_candidates/).

```bash
eval_uv=(uv run --locked --with matplotlib --with pillow --with openpyxl --with pypdf --with python-docx --with python-pptx)
"${eval_uv[@]}" python ../scripts/catalog_skill_cases.py "$OUT/selector" --routing
"${eval_uv[@]}" python ../scripts/fleet_workflow_baseline.py --url "$FLEET_URL" --catalog-skills --repeats 5 --output-dir "$OUT/catalog"
"${eval_uv[@]}" python ../scripts/catalog_skill_cases.py "$OUT/catalog" --combined-workbook
"${eval_uv[@]}" python ../scripts/fleet_workflow_baseline.py --url "$FLEET_URL" --bundled-skills --repeats 5 --output-dir "$OUT/incumbent"
```

For a no-skill comparison, use an isolated reference copy with both its configured and bundled skill directories empty. Fleet falls back to bundled skills when the configured directory is empty. Confirm the recorded active list is empty and pass `--unpinned` to the bundled suite. For the combined PDF alternative, pass `--merged-formats` to both the live catalog runner and the replay. Preserve the raw result before using `--resume` to retry unscored executions.

### Frontend provider recovery and artifact delivery

On 2026-11-26, the workspace default sent the primary model request for `openai/deepseek/deepseek-v4.1-flash` to the Command Code endpoint. Fleet showed a billing failure naming the configured gateway and model. Selecting **OpenAI direct · gpt-6-luna** and clicking **Retry last request with selected model** produced a completed answer. The service behind the gateway that originated the billing failure remains unknown. The test used a session override on an isolated Neon branch. [Billing recovery chat](http://localhost:5173/#/sessions/01a21908-26ea-7176-911f-b19fd29ac0e1)

| Browser workflow | Verified result |
| --- | --- |
| Settings → Models | Created a provider with an inert synthetic key and reopened its editor. The key field was empty and displayed a masked saved-key hint. |
| [Report chat](http://localhost:5173/#/sessions/01a21900-8ea7-780b-b387-adfa22a62aed) | Opened handoff.md in Artifacts. The preview cited dispatch section 2 for 42 shipped and intake section 4 for 40 confirmed, and identified two unconfirmed crates. |
| [PDF chat](http://localhost:5173/#/sessions/01a21905-0a34-7195-b338-dd77fa4b7b90) | Uploaded depot.pdf through Workspace. A natural request activated pdf. Opened both pages in Artifacts and downloaded exhibits.pdf. Rendered output matched physical source pages 2 and 1 in order and orientation. |
| [Excel chat](http://localhost:5173/#/sessions/01a21905-921d-7e6e-a98a-bdf9d26c3960) | Uploaded ledger.xlsx through Workspace. A natural request activated xlsx. The first attempt ended without an artifact. A second request produced repaired.xlsx. Artifacts offered a download. The downloaded workbook retained its hidden row and Summary sheet, had a cached subtotal of 20, and recalculated to 30 after changing the second input from 8 to 18. |

These are single browser acceptance runs. The catalog's five-repeat release qualification remains open.


## MLflow capture canary, 2026-11-27

Replayed five paired synthetic tool-heavy chats through the FastAPI SSE route, using the production RLM and Python worker with fixture models, local sandbox emulation, and stubbed persistence. Both capture modes exported to the running MLflow 3.18 server. All ten SSE-advertised turn traces resolved after flush within the 60-second readback budget, all ten had correlated memory traces, and the nested fixture preserved the child RLM hierarchy.

| Capture | Persisted turns | Median stored bytes |
| --- | ---: | ---: |
| Full DSPy capture | 5/5 | 377,002 |
| Bounded interactive capture | 5/5 | 87,797 |

Median storage fell **76.7%**. The replay reader recovered a task from the full-capture trace. A historical optimization run and a synthetic optimization run both resolved through the experiment recorded for each job. The canary exercised MLflow delivery with synthetic workloads and local dependencies. [Full-capture traces](http://127.0.0.1:5001/#/experiments/78/traces) · [Bounded traces](http://127.0.0.1:5001/#/experiments/79/traces) · [Nested trace](http://127.0.0.1:5001/#/experiments/79/traces?traceId=tr-1af4ab10eec0c0f6d29d4cf28aef61dc) · [Historical optimization run](http://127.0.0.1:5001/#/experiments/1/runs/e2a84f714cf14f2597fe766b437d1ba6) · [Synthetic optimization run](http://127.0.0.1:5001/#/experiments/80/runs/9372da5ee284456eb8d2a142922d912a)

## Hygiene review integration, November 29, 2026

The local integration checkout `37f88c9a5` combined main `759be941e` with the review branches based on PR #780. The tested tips were `hygiene/align-reviewed-main` (`7b87e7930`), `hygiene/python-contracts`, `hygiene/provider-ui`, `hygiene/turn-publication`, `hygiene/optimizer-wheel`, `hygiene/supervisor-stop` and `hygiene/report-interpretation`. The original #780 branch stayed open for review.

With Node 26.13.1, pnpm 12.23.0 and the locked backend environment, `make check` passed with live Daytona tests disabled and placeholder database URLs. The [original command](https://github.com/Qredence/fleet-rlm/blob/915c9a5738ad53bd1798f5b2063613d63f348824/docs/evaluation-baseline.md#L305-L312) records the environment used for that checkout.

Pytest reported 333 passed, 15 skipped and one upstream MLflow SQLAlchemy deprecation warning. All seven import contracts passed. Vitest reported 61 passed. Type checks and the production build passed. Oxlint reported 36 functions above complexity 20 in the application and Vite sources. The wheel built from this checkout passed the [isolated installation smoke](../.circleci/smoke-wheel.sh), including packaged skills, datasets and PNG scoring.

**Pending live acceptance.** On the eventual staged build, exercise two workers contending for a session, retry after interrupted artifact publication, and replay the committed result after VM replacement. Exercise optimizer ownership loss against the staging database. Run the real-model dispatch workflow and verify the two downloaded artifacts and model-call budget. Record the deployed revision, case IDs, repeats and outcomes alongside the [recovery procedure](daytona-v2-migration.md).

## 2026-11-29 backend and frontend subtraction

Compared 279c81d9d with 9db4f066c using tracked physical lines. Frontend production fell by 1,410 lines and backend production by 31. Across every changed production file, including replacement helpers, Oxlint excess above 20 fell from 181 to 135. Slider maximum fell from 62 to 55 and banner maximum from 27 to 23. The highest frontend score stayed at 78 in Settings. Ruff excess above 10 fell from 247 to 244 and the highest backend score stayed at 38 in the supervisor. Compute excess by summing each diagnostic's reported score minus its threshold, using the tool invocations in frontend/check-lint.mjs and scripts/check_hygiene.py on both trees.

Offline backend tests passed (334 passed, 15 skipped), and frontend tests passed (62 passed). Local Chromium exercised slider input and save, select focus and banner actions with synthetic data. Staged contention, recovery and real-model acceptance remain pending.

## Runtime and transfer audit (2026-12-12)

Starting point `d8405f17e`. Prioritize bounded publication and equivalent
action handling, then test transfer, identify semantic failure modes and
only then search. The earlier 15/18 to 18/18 result stands. Those fixes
were confined to one chart lineage. No Challenge v1 rows were changed.

### Isolated Daytona staging

SDK 2.10.0, `us-east-ash-1`, image `img_XSbA7y61h3b7aSCqEHaknT`.
Five paired trials, each with a fresh VM and a replacement. Values in seconds
include host round trips. Warm reconciliation includes the lookup.

| Operation | Median | Range |
| --- | ---: | ---: |
| Allocate and prepare | 1.912 | 0.636–2.157 |
| Hydrate 13-byte CSV | 0.524 | 0.499–0.533 |
| Run Python sum | 0.114 | 0.108–0.184 |
| Discover, download and upload result to object storage | 0.845 | 0.785–1.103 |
| Look up the same VM | 0.103 | 0.097–0.142 |
| Warm lookup and reconcile both files | 0.320 | 0.308–0.378 |
| Replace, restore and reconcile both files | 2.854 | 2.275–3.760 |

All five rejected 33 new artifacts and recovered the previous result by
digest after replacement. Temporary objects were removed. The paired
workflows took 60.63 s including cleanup. The worker deadline and streamed
failure recovery tests passed against live Daytona, including interruption
during child work. Initial authentication failed with an inherited shell
override. The successful run used the checkout's project configuration.

Three additional scripted stops took 0.636, 0.625 and 0.623 s from task
cancellation to the caller observing cancellation. Each trace showed two
distinct cancelled workers. The timing excludes VM deletion and trace flush.
Trace IDs were `tr-0fe441899b5b8bcb03b7561fe21db6fa`,
`tr-e351efe7392f44a9e0f078fbe0470357` and
`tr-27ac63913326d6bec3ef95edceebadeb`.

In 673 locally retained catalog artifact files the largest file was 125,218
bytes and the largest folder held 212,417 bytes. At most three files appeared
in a folder. The 32-file, 64 MiB individual and 128 MiB aggregate defaults
leave headroom for larger analytical exports. These are engineering limits,
not production percentiles. Discovery remains bounded independently.

The largest avoidable cost here is replacing a reusable VM. Preserve the
native warm lookup and hash reconciliation. The latter catches stale files.
The tiny fixture cannot establish bulk transfer performance. No matched
historical full-turn comparison, browser deployment acceptance or production
rollout is claimed. Follow the [rollout gates](daytona-v2-migration.md#release-gates).

On the three transfer arms below, median MLflow Python cell times were
0.432, 0.433 and 0.415 s across 22, 18 and 15 cells respectively. Exclude
bootstrap and cells waiting for model tools. Earlier staging on `681600907`
reported 0.468 s over 181 cells on different workflows. This is context
only. The SDK process measurement above uses a different path.

One additional live serving-core trial on the same VM exercised
`run_workspace_task` with the original incumbent. The first turn returned
`18` after one depth-one child in 46.95 s. The second returned `18; fresh`
in 5.54 s using serialized history and a new interpreter. The code checked
the sentinel, but the submission span omitted its printed value. These
traces verify the answers and call tree, not the sentinel value in isolation.
Traces `tr-2fdea8b09a5d12cc272a276b1181b688` and
`tr-985b9a787b2e4164876dacbd3a999e3a`. This trial bypassed HTTP,
automatic skill selection and the memory gate.

### Transfer of the archived program

Verified the original incumbent state
`44200b4458939295d311d93b60099c379b186fc978b6eb12979645887db7f4af`
against the previous comparison and checked the frozen candidate file
`efa7542993d56972a223298d2ce2baa3e913ad51517f20885bf42d30269e0ed5`
against its freeze record. File digests and canonical program-state digests
are different identities. The manual arm appended one sentence to the original
action instructions asking for an exact key, nesting and value-type check
before serialization.

Four new tasks required nested JSON for interval overlap, dependency closure,
largest-remainder allocation and scoped email consent. We checked the answers
independently by enumerating hours, following graph edges, recomputing integer
shares and reviewing permissions. All arms ran in baseline mode on identical
bytes, two uncached repeats per task, fixed arm order. No selection, search
or training used these cases. Private transfer file SHA-256
`58e786d510e2c2d667d8cb6c6656579b350cef4a66022c169e8514ec353297e1`.

| Arm | Exact / scheduled | Root actions on measured cases | Mean measured seconds | Requests | Input / output tokens |
| --- | ---: | ---: | ---: | ---: | ---: |
| Original | 8/8 | 22 | 23.54 | 28 | 83,586 / 3,210 |
| Manual | 7/8 | 18 | 17.38 | 23 | 68,236 / 2,693 |
| Frozen | 8/8 | 15 | 19.81 | 17 | 44,852 / 6,609 |

MLflow readback found 24 traces and 23 graded results. On the first manual
graph attempt the provider emitted DSML instead of a parseable action.
There was no gradeable answer. The arm is incomplete. Keep that failure in
the denominator and exclude it from per-prediction means. All measured
answers had both correct content and correct structure. The frozen program
used fewer actions and requests but more output tokens. With only four
families, correlated repeats, and a saturated original, there is no evidence
of added correctness or a reliable advantage over the manual correction.

### Classification and delegation

Three reviewed status fixtures, each split into two independent queues of
six records. Two repeats with the same model, iteration limit, shared
delegation budget and scoring. The disabled arm omitted the child tool.
Reconciliation added stable IDs, disjoint batches, targeted repair and
computation from the final mapping to the action instruction. The directed
arm added a request for one child per file. After observing no uptake,
a separate fixed control required the two calls in the user task and kept
the original instructions. That extra procedure changes the prompt.

| Arm | Exact | Children / max depth | Subqueries | Mean seconds | Requests | Estimated USD |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Disabled | 6/6 | 0 / 0 | 0 | 20.46 | 22 | 0.01449 |
| Available | 6/6 | 0 / 0 | 0 | 14.94 | 15 | 0.01021 |
| Reconcile | 6/6 | 0 / 0 | 0 | 15.27 | 17 | 0.01226 |
| Directed | 6/6 | 0 / 0 | 2 | 50.46 | 24 | 0.01654 |
| Required | 6/6 | 12 / 1 | 0 | 46.34 | 59 | 0.03968 |

All 30 outputs covered the expected IDs and agreed on labels and counts.
Zero terminal failures and zero recorded root Python errors. The required
arm had three native RLM spans per trace. Merely requesting children in
the action instructions yielded one span per trace. Default execution
already solved these small tasks. Forcing children cost about 3.9 times
as much and took 3.1 times as long as leaving them available. Differences
between arms with zero child calls illustrate provider and sampling noise.
There is no demonstrated gain on this workload or basis for a mandatory
routing policy. Larger multi-step investigations remain open.

### Development search

Two disjoint five-window samples from pinned OOLONG-synth validation
revision `81d2f8d9349f6ff329d695f9be494051e9f05cb9`. Each uses two training
windows, one validation window and two reserved windows, 24 distinct texts
per window. All 240 texts are unique after stripping and case folding.
The generator rechecked source alignment and official counts. Independent
regeneration reproduced both [diagnostic files](evaluation.md#what-fleet-measures)
byte for byte. These are derived cases, with some source windows shared
with previous public studies. They cannot establish independent benchmark
improvement.

| Cycle | SHA-256 of private source JSONL |
| --- | --- |
| 1 | `0b97415b7d4c532300a376458c934ae1460265414f347204c906f6a9297157e3` |
| 2 | `22c2b2272a9f51dac81d33a6252d4dcb97ef396e11f36c7d88c5e4845da1bf62` |

Require six measured development outcomes with actual misses before search.
Before either search, reduce the original 36-call ceiling to 11 per cycle
given disputed labels and 66.48 s mean development latency. Use native
guided action proposals, a hybrid frontier, validation repeats and no
resampling. Freeze only changed, general instructions with complete validation
and no paired pass loss. Require full independent passes, strict composite
gain, no paired loss, no fallback and no additional Python errors. Retain the
same incumbent on rejection. No automatic promotion.

**Cycle one.** Two of six exact. All 144 records appeared literally in
traced model inputs and in submitted maps. All six counts matched those
maps, with valid schema. Four labels disagreed with the references across
two repeated items. A joke was classified as ham against spam and an
expected university answer as entity against human being. Preserve the
published labels and report 140/144 agreement. These disagreements are
weak evidence of an actual reasoning error. For window `13000009` both
repeats were correct, one using one batch and the other 31 requests with
seven repeated source texts. See MLflow traces
`tr-c5717bfa86d399640c82cea52731602d` and
`tr-21af1d7340d84ccd44b8924f63c451e4`.

GEPA made 10 metric calls. Both proposals had two usable action traces.
The first tied at 1.0 on the training subsample. It prescribed a specific
count key and included SMS and question taxonomies. The second advanced
to validation and still included spam-specific guidance. Both validation
objectives were zero for both programs. GEPA selected the seed. Fresh
validation was 0/2 versus 0/2 with one additional root Python error in the
second arm. Unchanged instructions stopped the cycle before holdout.
The analysis export `f45566ca256ff00fdc03433eb8d6188a7e09e913da6d333936a4d95d0b596b08`
is ineligible. A forced export is never an acceptance decision.

**Manual control.** The same generic reconciliation instruction on cycle
one development scored 1/6, with 139/144 reference labels, six complete
maps and six internally consistent counts. One additional disagreement
concerned the expected answer type for a physics symbol. Subqueries fell
from 34 to 28 and mean latency from 66.48 to 44.23 s. Ten additional
literal source exposures occurred across subqueries in one trace.
Reconciliation made the failure observable but did not improve accuracy.
Keep the serving prompt unchanged.

**Cycle two, initial parallel attempt.** The incumbent reported 4/6 exact
with 141/144 reference labels. Treat this run as invalid for selection.
Two extra executions produced eight traces, seven grades and one error for
six scheduled predictions. The progress counter reached 7/6. A burst also
triggered 22 local reservation rejections within one validation trace.
These requests never reached the provider. The error trace
`tr-0dc53e8c81c30df2b1bf2a245dec4e1d` and recovered trace
`tr-272cac5c199869e922fb4b2df21e795c` are distinct.

The installed DSPy 3.5.0 parallel executor can resubmit slow items after
120 s. Its evaluator returns the first completed result per slot, which
hid the extra work. The workspace evaluator now shares a scheduled
prediction and its grade across resubmissions within the same arm. A
regression test submitted the same example twice on real DSPy threads
and proved that other repeats and arms still ran independently. A separate
scripted Daytona check shortened the straggler timeout to 0.25 s. Three
submissions produced one model invocation, one trace and one assessment
in run `3885a55c941243d6b5ccf351baf8ef49`. An initial scripted fixture
used the wrong XML field and failed before the slow cell ran. Neither
scripted test used a paid provider.

For one complete replacement cohort, queue traffic at eight concurrent
requests under the same spending guard and use one worker to bypass
speculative scheduling. Preserve the prior attempt separately. No
selection or pooling between cohorts. Only six graded traces, with no
blocked requests and actionable development misses, can justify search.

**Cycle two, replacement.** Exactly six MLflow traces, each with a native
assessment and no failed model calls. All 144 source texts appeared in
model inputs, all maps covered exactly the expected IDs and all counts
were internally consistent. Agreement was 138/144 and exact passes 2/6.
The two training repeats for `13000034` disagreed with different records.
One classified a location question as numeric. Both validation repeats
disagreed on the same two question types. The smaller serial score is
retained. The serial baseline ran before the duplicate guard landed.
The second search uses the guard and one worker. Neither change alters
the scoring rule or the incumbent.

**Cycle two, search.** Eight metric calls. Two action traces informed a
proposal that raised the training subsample score from 1/2 to 2/2. It
prescribed the source taxonomies and a file-based classification task.
The second iteration skipped reflection on a perfect training pair.
Validation correctness and verified efficiency remained zero. The seed
won again. Fresh validation was 0/2 versus 0/2, with five and three
reference disagreements respectively across 48 labels per arm. All four
maps covered their inputs and produced internally consistent totals.
Even with identical instructions the two arms averaged 43.32 and 287.08 s.
This spread cautions against selecting on isolated latency differences.
Both searches exported the same file digest. Neither met the freeze
criteria. No holdout was scored and no promotion occurred.

The strict scalar objective gave both 23/24 and worse classifications
zero. Native reflection had descriptive feedback, but the hybrid frontier
could not distinguish efficiency among failed predictions. Before further
search, independently adjudicate disputed labels and test a development-only
row-agreement objective under unchanged exact qualification gates. Use
more than one validation window and retain independent source lineages.

### Qualification and local verification

The original archived artifact matched its report but lacked the new search
binding. It failed the frozen verifier as expected. Deterministic replay
tests rejected changed bytes, seed, repeats and source data, reused search
checkpoints, unverified settings, validation regression, added Python errors
and fallback completions. A scripted success saved the same candidate bytes
without compiling again. Use the [qualification procedure](evaluation.md#replay-a-frozen-search)
on a new search. The CLI trusts the source report. Production activation
still requires explicit confirmation, verified storage and a fresh incumbent.

The repository check passed with 492 backend tests, five opt-in skips,
98 frontend tests and a successful build. The separate live worker checks
used `FLEET_RUN_PHASE2_LIVE=1`. Existing SQLAlchemy deprecation and frontend
lint warnings remain. The isolated Neon branch was schema-only. File-backed
evaluation used the branch guard without exercising database promotion or
rollback in a live deployment.

The runtime and evaluation diff added 625 lines and removed 246 under
`backend/src`. Shared publication checks replaced the chat-only validator
and filter. Sharing the corrective action adapter and delegation budget
removed the offline retry implementation and a second counter. Child
execution now copies the rollout state with a new depth instead of rebuilding
every field. Repository complexity scores moved from 46 to 45 for
`run_workspace_task` and stayed at 28 for `optimize_rlm`. The latter delegates
validation and binding to new functions. The overall code footprint grew,
chiefly through qualification checks, provenance and classification evidence.

### Run ledger

Local MLflow experiment 74, DSPy 3.5.0, GEPA 0.1.4 and MLflow 3.18.0.
All paid requests used DeepSeek V4.1 Flash through Command Code. Native
evaluation used seed 7, 20 iterations, depth four,
79 shared calls, 160 s execution timeout and DSPy caching disabled.
The pool used two workers except for the serial replacement and its
subsequent search, which used one.
The metered host reserved $0.80 per pending request with a $9 stop under
the authorized $10 ceiling. Cost uses returned token counts and
[DeepSeek weekend rates](https://api-docs.deepseek.com/quick_start/pricing/)
of $0.15 and $0.60 per million input and output tokens. Treat all input
as uncached. The gateway did not supply an invoice. VM minutes sum
measured allocation-through-cleanup intervals, including idle pool time.
The separate SDK and scripted worker checks are outside that meter.

A pilot verifier referenced the wrong artifact path. Inspecting its
trace established a harness issue. Both the original pilot and corrected
pilot are included in usage, excluded from capability comparisons.

| Stage | MLflow run | Requests | Input / output tokens | USD | VM min |
| --- | --- | ---: | ---: | ---: | ---: |
| pilot2 | 095771af39a5427fb189e1e46592be8c | 9 | 24,966 / 639 | 0.00413 | 1.33 |
| pilot3 | ebbc340e293a4feca1df03424cf722bc | 8 | 21,201 / 584 | 0.00353 | 1.75 |
| transfer-original | 3ebb1f5afcbe45fba218f6f16539c4aa | 28 | 83,586 / 3,210 | 0.01446 | 3.59 |
| transfer-manual | dfd06dc1b51a49e692de4c60cf9036cb | 23 | 68,236 / 2,693 | 0.01185 | 2.77 |
| transfer-frozen | b01baa91f16644ea958fc34b47da8bbb | 17 | 44,852 / 6,609 | 0.01069 | 2.90 |
| dev-base | 0919a38b3d03471fbe58d59d5de00d6d | 15 | 51,679 / 4,094 | 0.01021 | 1.73 |
| dev-no-child | 6c5327afbdda448bbe0f11e7cb956a39 | 22 | 75,068 / 5,387 | 0.01449 | 2.59 |
| dev-reconcile | 62cb76253c7a442ca9fff7fecda2764c | 17 | 62,190 / 4,888 | 0.01226 | 1.97 |
| cycle1-base | 65f157d9eae04474b70501ef4046a493 | 59 | 104,677 / 35,713 | 0.03713 | 7.44 |
| dev-directed | fd52fac9c81c4cf8b21aa0d508135e09 | 24 | 80,154 / 7,523 | 0.01654 | 5.51 |
| cycle1-search | 8797efc8f5794905b1ad4f72438e71c4 | 124 | 287,891 / 71,156 | 0.08588 | 25.23 |
| dev-fixed | 62c92a6491224a79adadc226e9b0c17a | 59 | 224,983 / 9,890 | 0.03968 | 4.97 |
| serving | See CSV traces | 8 | 23,317 / 491 | 0.00379 | 0.97 |
| cycle1-reconcile | 6dcd55380106446681039ac35ebddd46 | 52 | 118,804 / 20,857 | 0.03033 | 5.22 |
| cycle2-base | 4d5a2b2a031a4cdfb7f99f1025635c3a | 78 | 219,572 / 84,772 | 0.08380 | 12.35 |
| cycle2-serial | 8df7efc21aed49cf83b95b4b94a203d9 | 30 | 108,371 / 36,248 | 0.03800 | 6.68 |
| cycle2-search | 429d634dc3524ab2b5efb5c9f81c1d06 | 147 | 380,717 / 155,329 | 0.15030 | 29.61 |

The ledger records 721 provider attempts, 720 successful responses,
1,980,264 prompt tokens including 1,252,096 cached, and 450,083 completion
tokens. One read timed out during cycle two training. Subsequent requests
succeeded and the evaluation completed. MLflow readback of that search
showed 13 successful traces including one ungraded reflection and 12 grades.
The table counts successful responses. The missing usage retains its entire
$0.80 reservation in addition to the estimated $0.5671 measured cost,
for $1.3671 accounted against the $10 ceiling. The 22 local rejections
in the discarded attempt never reached the provider.

Across 31 metered VM lifetimes the sum was 116.60 minutes. After cleanup
the complete project inventory contained only a pre-existing, unrelated
sandbox. The isolated Neon branch was deleted and its absence verified.
Private reports, ledgers and traces stay outside Git under
`.fleet-evidence/m234-dec12` and the local MLflow tracking server.

## Simplification and development checkpoint (2026-12-13)

**Keep the incumbent and optional delegation.** The manual edit lost two
validation passes. Five windows need review or another run. Neither reserved
cohort was evaluated. No study GEPA, reflection, promotion or production
cutover ran.

### Runtime and storage

On December 12, compare `7eaf47b6f` with the simplified working tree on two
local FastAPI processes each, separate Neon branches and storage prefixes,
Daytona image `img_XSbA7y61h3b7aSCqEHaknT` in `us-east-ash-1`, MLflow,
DeepSeek V4.1 Flash via Command Code and no DSPy cache. Both used DSPy 3.5.0,
GEPA 0.1.4 and Daytona 2.10.0. Publication limits were 32 files, 64 MiB each,
128 MiB total. The live snapshots preceded the final shared invocation and
CLI cleanup. Repeat on the exact release build before rollout.

The first five successful observations per workflow gave these client times
in seconds. Both builds ran six paired repetitions. The reference completed
12/12 workflows and the candidate 11/12. Candidate recursive attempt five
ended in an action parse failure. Both builds recorded 24/24 turn traces
including the failed attempt.

| Turn | Reference median (range) | Candidate median (range) |
| --- | ---: | ---: |
| Cold | 27.827 (24.201–41.188) | 27.769 (25.396–29.083) |
| Warm, same VM | 10.965 (5.823–16.209) | 8.663 (7.143–9.658) |
| Replacement, hashes preserved | 9.920 (8.517–13.643) | 12.409 (8.658–13.716) |
| Recursive reconciliation | 48.999 (43.945–79.032) | 52.996 (41.209–83.742) |

Warm median fell 21%. Replacement rose 25.1%. Investigate inference variance
on the hosted build. Cold acquisition, hydration and worker startup combined
took at most 4.24 and 4.91 seconds respectively. All observed cold turns fit
the 120-second limit. Stage medians below are reference / candidate seconds.
Nested model and Python spans overlap. The leading interval includes admission
and the tail includes stream delivery and history retrieval. Independent
admission and streaming timings remain outstanding for the full series.

| Turn | Before trace | Acquire | Hydrate | Worker | Inference | Python | Publish | Tail |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Cold | .15 / .23 | 2.31 / 1.67 | .58 / .63 | .47 / .40 | 13.05 / 11.56 | 12.45 / 11.78 | 1.17 / 1.01 | .24 / .30 |
| Warm | .17 / .24 | .31 / .37 | .48 / .23 | .19 / .19 | 6.65 / 4.63 | .86 / 1.01 | .22 / .22 | .27 / .26 |
| Replacement | .25 / .25 | 2.30 / 1.94 | .87 / .89 | .10 / .11 | 3.68 / 6.12 | .83 / 1.06 | .22 / .23 | .27 / .26 |
| Recursive | .23 / .24 | 1.55 / 2.33 | 1.00 / .82 | .87 / .96 | 28.03 / 31.06 | 34.64 / 36.01 | 1.68 / 1.64 | .27 / .28 |

The candidate browser session showed child activity, total 18 and a
downloadable 720×480 PNG after CSV upload. Reload retained the result and
another worker returned the same bytes. An uploaded file-only benchmark
finished all 12 attempts without provisioning a worker database. Seven passed.
The decision-model memory check remains pending under the provider restriction.

Scripted two-worker drills returned 200/409 for competing roots while an
independent session completed. Cancellation stopped both workers and a fresh
retry completed. A 33-output batch and an injected second-object failure each
left the previous artifact intact without a successful finish. Retry committed
both files. Live deadline and failure recovery tests passed with SDK events
enabled and disabled.

Two isolated Volume copies (3 and 34 rows) preserved dataset identities, byte
lengths, SHA-256 and row counts across interruption, retry and rollback.
Evaluation samples passed 4/4 and 2/4 respectively. The second sample had a
parse failure and an incorrect memory answer. Keep legacy reads and both
original objects until an approved switch and rollback review. Cleanup found
zero study VMs and zero objects across 49 test prefixes. Both temporary Neon
branches were removed after reporting 1,378 and 2,258 compute seconds.

### Backend reduction and verification (2026-12-13)

Against `7eaf47b6f`, production Python fell from 24,453 to 23,359 lines
and from 36 to 31 files. Tests fell from 19,138 to 18,932 lines.
Across changed Python files, summed Ruff McCabe scores above the per-function
base fell from 2,607 to 2,428 in production, rose from 904 to 914 in tests
and from 300 to 320 in scripts, and stayed at 56 in bundled skills.
All 42 OpenAPI paths matched. Only the dataset upload schema changed,
restricting new writes to Neon. The subsequent worker consolidation preserved
that schema and all 509 existing test IDs. A new case checks CLI budget
compatibility, error redaction and missing replay inputs.

Before worker consolidation, scripted Daytona recovery checks passed twice, once with
default events and once with `DAYTONA_SANDBOX_EVENTS=0`. Recursive stop
took 0.595 and 0.616 seconds. The credential-matched inventory contained
only a pre-existing stopped sandbox. These runs used no paid model calls.
The earlier two-worker timings predate this refactor.

### Development evidence

The [expanded study](evaluation.md#what-fleet-measures) used one worker,
seed 7, two uncached repeats, 20 iterations, depth four, 79 calls and a
160-second execution timeout. Regeneration matched both frozen file digests.

| Identity | SHA-256 |
| --- | --- |
| Default incumbent state | `44200b4458939295d311d93b60099c379b186fc978b6eb12979645887db7f4af` |
| Cycle 1 file | `848f047d493da4be10c6ac5f1c7c1b31ea70a0bbab2a7d4472b1c5158142238d` |
| Cycle 2 file | `bcac18bfdaba1abacdd216aec30ec3f11d9d949d664ae1f6d68feaf2039f9895` |
| Development runtime | `a40f94e8c9c8a5e1d190c54259b3e7f0814c65f2de878ed4a7215957b244fd7a` |

Incumbent run `7b0280b2ac5147508ab1dea358675519` and manual run
`095c081bf872417bbc463338151b14ff` each recorded 40 distinct predictions,
40 traces and one assessment per prediction. Trace token totals reconciled
with role histories. Batched subqueries lacked individual provider IDs.
The only manual change appended the following to the action instructions.

> Use disjoint batches keyed by stable record IDs. Recheck only ambiguous or
> missing records. Validate the complete ID set, then aggregate in Python.

These diagnostic results include quarantined attempts and use unchanged
source labels. Graded means include execution penalties.

| Cases | Incumbent exact | Graded | Manual exact | Graded |
| --- | ---: | ---: | ---: | ---: |
| TREC | 1/8 | .92604 | 0/8 | .93385 |
| Spam | 4/8 | .98073 | 5/8 | .98958 |
| Aggregation | 8/8 | 1 | 8/8 | 1 |
| Reconciliation | 8/8 | 1 | 8/8 | 1 |
| Structured output | 8/8 | 1 | 8/8 | 1 |
| Training | 13/20 | .97771 | 15/20 | .98646 |
| Validation | 16/20 | .98500 | 14/20 | .98292 |
| Overall | 29/40 | .98135 | 29/40 | .98469 |

Both classified 768/768 exposed records and passed 5/16 complete semantic
tasks. All misses involved labels. Counts, IDs and schemas reconciled.
The manual edit increased matching labels from 737 to 741 and repeated
subquery records from 160 to 239. No explicit recheck marker established
intent. Python errors fell from two to one. Successful calls fell from 395
to 350 while tokens rose from 1,103,999 to 1,309,558 and VM minutes from
32.41 to 40.62.

Two blind reviewers agreed on all six historical disputes and on 30/33 new
records, including ten controls. They jointly challenged two historical and
two new references. Three new cases split the reviewers. Withhold windows
`15000214`, `15000238` and `16000242` pending adjudication. Also withhold
`117010206` and `16000219` for operational faults. The budget guard rejected
136 subrequests across three attempts, including one in `16000242`.
Four upstream timeouts overlapped `16000219`. These counts do not establish
the cause of label errors.

Excluding both repeats in both arms leaves **27/30 versus 29/30**, with
no clean TREC window and no remaining validation failure. Throttle parallel
subqueries, re-freeze after review and recover the affected cases before
considering search. Preserve the excluded evidence separately.

### Larger recursive investigations

Each family used two independent shuffled 96-ID inputs with seven target
IDs, plus a shared eight-ID single-source control with two targets. Run each
case twice. Require the exact sorted supporting IDs and integer sum. Compare
invoice deltas, split-file pending approvals and the highest revision per ID
in conflicting reports. The direct arm received identical CSVs inline. Fixed
decomposition requested one child per file and Python reconciliation.
The three RLM arms used runtime `53b8013bfb87`.

| Arm | Deltas | Approvals | Conflicts | Control | Calls | Tokens | Python errors | Median s | VM min | Est. USD |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Direct | 4/4 | 4/4 | 0/4 | 2/2 | 14 | 48,442 | — | 14.36 | 0 | .02181 |
| Native | 4/4 | 4/4 | 4/4 | 2/2 | 47 | 203,984 | 1 | 10.1 | 2.46 | .03342 |
| Optional | 4/4 | 4/4 | 4/4 | 2/2 | 54 | 213,562 | 0 | 10.6 | 2.69 | .03477 |
| Fixed | 4/4 | 3/4 | 3/4 | 2/2 | 180 | 832,024 | 7 | 34.2 | 8.12 | .13594 |

Supporting-ID passes matched exact passes. Optional used zero children.
Fixed produced 30 depth-one child executions for 26 requested assignments.
Parent code explicitly consumed returned evidence in nine attempts and
reread sources in 13. Reuse in the other five was unverified. For these sizes
keep delegation optional across all families. Prefer Python reconciliation
for conflicting reports. The experiment measures instruction-following with
duplication, without guaranteeing one child per file.

Across all study stages, 1,565 of 1,570 forwarded requests reported 5,360,488
input and 666,141 output tokens. At [Command Code's uncached rates](https://commandcode.ai/blog/deepseek-v4-1-flash-60-usage-is-now-permanent)
of $0.15 and $0.60 per million respectively, estimated cost was $1.20376.
Reserve $4 for five unpriced timeouts. The $10 ceiling leaves $4.79624,
including $1 held back by the $9 dispatch limit. Forty incompatible requests
failed locally before chat mode was selected. No fallback provider ran.
