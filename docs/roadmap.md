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
