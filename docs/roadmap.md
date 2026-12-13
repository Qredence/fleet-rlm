# Fleet-RLM roadmap

The [December 13 checkpoint](evaluation-baseline.md#simplification-and-development-checkpoint-2026-12-13) keeps the incumbent and optional delegation. Review the labels and repeat the affected development cases before deciding on search.

## M1 — GEPA learning signal

- [x] 1.1 Preserve verifier feedback
- [x] 1.2 [Native component selection experiment](evaluation-baseline.md#component-selection-experiment-2026-12-12)
- [x] 1.3 [Native format-failure feedback](evaluation-baseline.md#corrective-xml-retry-2026-12-11)

## M2 — Runtime reliability

- [x] 2.1 Daytona 2.10 compatibility
- [x] 2.2 Bound artifact discovery
- [x] 2.3 Enable [publication quotas](runbooks/operating-fleet-rlm.md#limit-artifact-publication)
- [ ] 2.4 Verify production rollout and warm latency. Repeat the [release checks](daytona-v2-migration.md#release-gates) on a pinned hosted build with separate admission and stream timings. Resolve the decision-model check and investigate replacement latency. Record the authorized production smoke and rollback assessment.

## M3 — Intelligence quality

- [x] 3.0 [Audit transfer of the archived candidate](evaluation-baseline.md#transfer-of-the-archived-program)
- [x] 3.1 Semantic classification coverage evidence
- [ ] 3.2 Improve semantic aggregation. Adjudicate discrepancies, version the diagnostic labels and require replicated validation gains before changing instructions.
- [x] 3.3 [Child RLM utility ablation](evaluation-baseline.md#classification-and-delegation)
- [ ] 3.4 Expand independent validation. Re-freeze the [expanded splits](evaluation.md#what-fleet-measures), throttle concurrent calls and recover 40 usable outcomes with actionable failures in both splits.
- [x] 3.5 Measure delegation on larger investigations. Required children added cost and lost two passes.

## M4 — Adaptive improvement

- [x] 4.1 [Controlled GEPA comparison](evaluation-baseline.md#development-search)
- [ ] 4.2 Frozen-candidate qualification. After baseline review, compare strict and graded search. Require a changed candidate with replicated validation gains and no paired loss before [bound replay](evaluation.md#replay-a-frozen-search).
- [ ] 4.3 Successive incumbent cycles. Link incumbent, search, artifact and qualification digests. Only a qualified successor can start the next cycle. Reserve a fresh cohort for each cycle. Production promotion requires separate approval.

## M5 — Backend simplification

- [x] 5.1 Serving and offline execution parity
- [x] 5.2 Consolidate execution evidence and budgets
- [x] 5.3 Consolidate recursive execution
- [ ] 5.4 Canonical Neon dataset storage. New uploads use Neon. Obtain separate approval to migrate both legacy datasets, verify identity, bytes, rows and evaluation, then retire Volume support after the rollback window.
- [x] 5.5 Remove unnecessary evaluation DB branches
- [x] 5.6 Simplify skill discovery and selection
- [x] 5.7 Remove cross-router dependencies
- [x] 5.8 Native async interpreter feasibility. Retain the [synchronous bridge](architecture.md#execution-evidence-and-publication).
