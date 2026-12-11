# Fleet-RLM roadmap

## M1 — GEPA learning signal
- [x] 1.1 Preserve verifier feedback
- [ ] 1.2 Native component selection experiment
  - Local tests cover native round-robin and action-only selection. The live comparison is pending review and a complete development baseline. The latest run scored 35 of 36 rollouts. [Comparison protocol](evaluation.md#challenge-benchmark-and-gepa-comparisons) · [Baseline evidence](evaluation-baseline.md#corrective-xml-retry-2026-12-11)
- [x] 1.3 Native format-failure feedback
  - Diagnostic and guided GEPA use DSPy's native format feedback for terminal action parse failures. Verified locally with a scripted model. [Recovery evidence](evaluation-baseline.md#corrective-xml-retry-2026-12-11)

## M2 — Runtime reliability
- [x] 2.1 Daytona 2.10 compatibility
- [x] 2.2 Bound artifact discovery
- [ ] 2.3 Enable practical publication quotas
- [ ] 2.4 Verify production rollout and warm latency

## M3 — Intelligence quality
- [ ] 3.1 Semantic classification coverage evidence
- [ ] 3.2 Improve semantic aggregation
- [ ] 3.3 Child RLM utility ablation

## M4 — Adaptive improvement
- [ ] 4.1 Controlled GEPA comparison
- [ ] 4.2 Frozen-candidate qualification
- [ ] 4.3 Successive incumbent optimization cycles

## M5 — Backend simplification
- [ ] 5.1 Serving/offline execution parity
- [ ] 5.2 Consolidate execution evidence and budgets
- [ ] 5.3 Consolidate recursive execution
- [ ] 5.4 Canonical Neon dataset storage
- [ ] 5.5 Remove unnecessary evaluation DB branches
- [ ] 5.6 Simplify skill infrastructure
- [ ] 5.7 Remove cross-router dependencies
- [ ] 5.8 Native async interpreter feasibility
