# Fleet-RLM roadmap

## M1 — GEPA learning signal
- [x] 1.1 Preserve verifier feedback
- [x] 1.2 Native component selection experiment
  - [Matched searches](evaluation-baseline.md#component-selection-experiment-2026-12-12) followed a 36/36 development baseline. Round-robin passed 18/18 fresh validation attempts and action-only passed 17/18. The [frozen round-robin candidate](evaluation-baseline.md#frozen-holdout-comparison) improved holdout passes from 15/18 to 18/18 by fixing one chart answer schema. Round-robin remains the default. Neither candidate is eligible for promotion.
- [x] 1.3 Native format-failure feedback
  - Diagnostic and guided GEPA use DSPy's native format feedback for terminal action parse failures. Verified locally with a scripted model. [Recovery evidence](evaluation-baseline.md#corrective-xml-retry-2026-12-11)

## M2 — Runtime reliability
- [x] 2.1 Daytona 2.10 compatibility
- [x] 2.2 Bound artifact discovery
- [x] 2.3 Enable practical publication quotas
  - Chat and Daytona evaluation enforce [shared defaults](runbooks/operating-fleet-rlm.md#limit-artifact-publication) before transfer.
- [ ] 2.4 Verify production rollout and warm latency
  - [Isolated staging](evaluation-baseline.md#isolated-daytona-staging) covered warm reuse, replacement, cancellation and publication. Run the [matched release checks](daytona-v2-migration.md#release-gates) before rollout.

## M3 — Intelligence quality
- [x] 3.0 Audit transfer of the archived candidate
  - [Four new families](evaluation-baseline.md#transfer-of-the-archived-program) saturated with both the original and frozen programs.
- [x] 3.1 Semantic classification coverage evidence
  - Reconcile submitted labels by ID and audit source exposure in MLflow. Repeated prompts and duplicate output keys are separate observations.
- [ ] 3.2 Improve semantic aggregation
  - Resolve disputed labels with independent review. Require replicated gains at larger scale before changing default instructions.
- [x] 3.3 Child RLM utility ablation
  - [Forced children](evaluation-baseline.md#classification-and-delegation) cost more on small queues at equal correctness. Test larger multi-step investigations before recommending delegation.
- [ ] 3.4 Expand independent validation
- [ ] 3.5 Measure when delegation helps on larger investigations

## M4 — Adaptive improvement
- [x] 4.1 Controlled GEPA comparison
  - [Two development searches](evaluation-baseline.md#development-search) selected the seed. Compare a graded development objective after label review.
- [ ] 4.2 Frozen-candidate qualification
  - [Bound replay](evaluation.md#replay-a-frozen-search) is implemented and tested locally. No new live candidate warranted opening the holdout.
- [ ] 4.3 Successive incumbent optimization cycles
  - Two attempts retained the original incumbent. A cumulative improvement across qualified versions remains unproven.

## M5 — Backend simplification
- [ ] 5.1 Serving/offline execution parity
  - Workspace XML recovery and delegation budgets are shared. Continue checking tool exposure, child telemetry and session-specific behavior.
- [ ] 5.2 Consolidate execution evidence and budgets
- [ ] 5.3 Consolidate recursive execution
- [ ] 5.4 Canonical Neon dataset storage
- [ ] 5.5 Remove unnecessary evaluation DB branches
- [ ] 5.6 Simplify skill infrastructure
- [ ] 5.7 Remove cross-router dependencies
- [ ] 5.8 Native async interpreter feasibility

## Next work in priority order

The [December audit](evaluation-baseline.md#runtime-and-transfer-audit-2026-12-12) is the starting point. The tasks below describe future work. Keep production rollout and program promotion as separate, explicitly authorized decisions.

| Priority | Work | Decision it supports |
| --- | --- | --- |
| 1 | [Staging acceptance](#24-verify-the-deployed-workflow) | Is the release ready for production verification? |
| 2 | [Semantic feedback](#32-improve-semantic-feedback) | Can development scoring distinguish useful progress? |
| 3 | [Validation diversity](#34-expand-independent-validation) | Does an improvement survive a change of source and task? |
| 4 | [Larger recursive investigations](#35-measure-when-delegation-helps) | When is a child worth its additional cost? |
| 5 | [Optimization and qualification](#42-and-43-qualify-and-repeat) | Can a frozen improvement become the next incumbent? |

For each live study, record the hypothesis, immutable inputs, model roles, cache policy, repeats, resource limits, spending ceiling and stopping rules before the first call. Keep raw evidence private. Add dated results, run IDs, digests and unresolved failures to the [evaluation baseline](evaluation-baseline.md). Extend existing tests and runners. Run `make check` for implementation changes.

### 2.4 Verify the deployed workflow

The SDK trials measured a 0.320 s median warm lookup with reconciliation. A user also waits for admission, hydration, model inference, execution, publication and streaming. Measure those stages separately.

- [ ] **Prepare matched deployments.** Record the reference and candidate commits, image IDs, region, worker count, effective quotas, model settings and cache configuration. Use isolated Neon state, test storage prefixes and disposable sessions. Confirm that the browser and HTTP runner reach the same build.
- [ ] **Exercise the normal product path.** Run the [staging suite](daytona-v2-migration.md#verify-the-staged-application) five times per real-model workflow. In the browser, upload a CSV, run a recursive analysis, inspect child activity, download a chart, reload and verify persisted answers and artifacts.
- [ ] **Exercise recovery.** Verify warm reuse by sandbox ID. Delete only the test VM, resume the session and compare restored input and artifact hashes. Cancel an active child, check both workers terminate, then retry in a fresh interpreter.
- [ ] **Check atomicity and concurrency.** Reject 33 changed outputs and inject a partial storage failure. Confirm the previous artifact remains downloadable and no partial manifest appears. Race two roots across workers on one session and verify one admission. Run an unrelated session concurrently and check isolation.
- [ ] **Review the release evidence.** Correlate browser events, API run IDs, MLflow traces, VM IDs and committed hashes. Report cold and warm medians, ranges, failed attempts, missing traces and cleanup status. Compare equivalent workloads only.

**Acceptance.** Apply the [release gates](daytona-v2-migration.md#release-gates), including the 120-second startup bound and review of matched warm medians over 25% slower. Leave skipped checks pending. After authorized deployment, record the production smoke results and rollback decision before closing 2.4.

### 3.2 Improve semantic feedback

Cycle one matched 140 of 144 reference labels but passed only two of six cases. An exact gate protects qualification, yet gives the optimizer little information about near misses.

- [ ] **Adjudicate disputed records.** Have independent reviewers classify the source text against written definitions before seeing model answers. Record disagreement, rationale and unresolved ambiguity. Version any corrected diagnostic set separately and preserve official OOLONG labels and historical scores.
- [ ] **Separate failure causes.** Extend the [canonical metric](../backend/src/fleet_rlm/eval_metrics.py) and [trace audit](../scripts/diagnostics/classification_control.py) to report source exposure, repeated requests, missing or extra IDs, duplicate keys, wrong labels, count consistency, answer schema and execution failures independently. Distinguish deliberate rechecks from accidental repeats.
- [ ] **Test a graded development objective.** Start with the fraction of expected IDs correctly classified on a valid complete map. Keep count and schema errors visible in predictor feedback. Define treatment of malformed or incomplete evidence before comparison. Prevent omitted hard rows or a lucky count from earning a pass. Keep exact qualification unchanged.
- [ ] **Prove the metric behaves as intended.** Add paired fixtures for one versus many wrong labels, swapped labels with an unchanged total, duplicates, omissions, malformed output and missing predictions. Verify that changing the development objective cannot change holdout pass flags or promotion eligibility.
- [ ] **Compare processing strategies.** On identical development windows, compare the incumbent with disjoint batches, stable IDs, selective rechecks and Python aggregation. Inspect submitted maps and trace inputs. Measure whether targeted recovery fixes errors without repeating resolved work.

**Acceptance.** Demonstrate that the graded objective ranks near misses consistently and preserves exact gates. Require replicated gains on the broader validation set before changing default instructions. Retain the incumbent when gains are limited to speed or disputed labels and do not satisfy the predefined gates.

### 3.4 Expand independent validation

Each previous search used one validation window. A single disputed item could flatten both correctness and efficiency scores across every candidate.

- [ ] **Inventory existing cases.** Group fixtures by source window, task family, label taxonomy, context size and prior use. Mark every window already inspected during development. Keep Fleet Challenge v1 and the archived transfer comparison unchanged.
- [ ] **Freeze a split manifest.** Extend the [pinned generator](../scripts/oolong_cases.py) with multiple independent validation windows per evaluated family. Keep related windows and duplicate source texts together. Verify file hashes, record counts, source alignment and reference totals before any provider call.
- [ ] **Cover distinct capabilities.** Include semantic classification, exact aggregation, multi-file reconciliation and structured output. Pair visible-label counting controls with hidden-label reasoning where practical. Add new examples only for gaps in existing datasets.
- [ ] **Establish the baseline.** Run uncached repeats and reconcile the scheduled case and repeat IDs against predictions, assessments and provider usage. Investigate extra executions, missing grades and infrastructure failures before optimization. Preserve invalid runs separately.
- [ ] **Report generalization.** Show paired changes by family and source, disagreement counts, latency distributions and uncertainty across independent windows. Treat repeats of the same source as correlated. Keep saturated cases as regression controls.

**Acceptance.** Publish a reproducible manifest digest and a split audit with no development-to-holdout leakage. Require complete usable development evidence and actionable training and validation failures. Leave independent qualification data sealed until a candidate is frozen.

### 3.5 Measure when delegation helps

On small queues, required children used 59 provider requests versus 15 with optional delegation. Both passed 6/6. The next comparison needs tasks that require independent multi-step investigations.

- [ ] **Select decomposable workloads.** Start with cross-file discrepancy analysis, independent evidence extraction and reconciliation of conflicting reports. Include a small single-source control. Specify the required evidence, expected computations and final answer before runs.
- [ ] **Match the arms.** Compare native RLM with delegation disabled, optional delegation and fixed decomposition. Add a direct-model control where the same inputs fit. Match models, inputs, available tools apart from delegation, shared call limits, deadlines, cache policy and repeats.
- [ ] **Verify actual execution.** Read child spans, depth, source assignments, returned evidence and parent reuse. Record tool availability separately from invocation. Check for duplicate reads, conflicting writes, abandoned results and budget exhaustion.
- [ ] **Measure marginal utility.** Compare exact passes, evidence coverage, unsupported conclusions, errors, wall time, requests, tokens, estimated spend and aggregate VM minutes. Separate the cost of children from ordinary submodel queries.
- [ ] **Review routing implications.** Identify source sizes and task structures where children help, add cost without benefit or harm correctness. Test any proposed guidance on unseen families before adopting it.

**Acceptance.** Produce a paired comparison with verified child activity and a recommendation for each workload class. A negative result closes the experiment if the evidence is complete. Keep delegation optional unless gains justify a change.

### 4.2 and 4.3 Qualify and repeat

Both previous searches selected the original seed. Start a new series after 3.2 and 3.4 establish a useful development signal. Incorporate findings from 3.5 when testing delegation.

- [ ] **Snapshot the incumbent.** Verify the serving state and digest, dataset manifest, fixture and skill hashes, metric versions, model identities, execution limits and cache policy. Record the rollback target and allocate fresh search directories.
- [ ] **Isolate the effect of GEPA.** Compare the incumbent, a minimal manual correction and native GEPA. Compare strict and graded search feedback on the same splits with identical budgets, selector and frontier. Change one variable at a time. Track proposals, usable traces, validation objectives, provider calls and sandbox runtime.
- [ ] **Review and freeze.** Inspect the instruction diff for embedded task answers, fixture names, memorized taxonomies and unnecessary constraints. Reject unchanged candidates, incomplete evidence and paired validation losses. Save immutable candidate bytes, report and SHA-256 before opening independent cases.
- [ ] **Replay without compilation.** Follow the [frozen replay procedure](evaluation.md#replay-a-frozen-search). Verify the backend rejects incompatible settings and stale incumbents. Run both arms on the same independent cases and repeats. Confirm the evaluated bytes match the saved artifact and no GEPA calls occur.
- [ ] **Apply the predefined gates.** Require full candidate passes by submission, strict composite improvement, no paired correctness regression, no blocking failure and no added Python errors. For saturated tasks, predeclare a meaningful action target. Record latency and token savings separately.
- [ ] **Attempt the next cycle.** If the candidate qualifies, use its exact digest as the isolated successor incumbent. Otherwise keep the prior digest and document why the search failed. Use new independent qualification evidence for each cycle. Never tune against an opened holdout or resample until a candidate passes.

**Acceptance.** For 4.2, demonstrate live bound replay of a genuinely selected candidate and record the gate decision. For 4.3, publish a cycle history linking each starting digest, search, frozen artifact, independent result and successor digest. Claim cumulative improvement only when an accepted successor is evaluated as the next incumbent. Production promotion remains a separate decision.
