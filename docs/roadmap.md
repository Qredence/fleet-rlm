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
- [x] 5.9 Separate the [DSPy program, workspace execution and turn lifecycle](architecture.md#execution-evidence-and-publication).
- [ ] 5.10 Reduce total implementation size further. Review remaining duplication between optimizer result records, MLflow reporting and worker publication. Retain independent validation at the API, worker and storage boundaries.

### Backend checkpoint, December 14, 2026

Compared with `a9b47417a`, production Python under `backend/src/fleet_rlm` went from **23,377 to 22,950 lines** across 31 and 36 modules respectively. The net reduction is 427 lines (1.83%). Reaching 15% would require another 3,080 lines. Counting branches across all helpers gives 2,687 before and 2,564 after. This count includes Python conditionals, loops, exception handlers and match cases.

| Changed path | Lines before → after | Branches before → after |
| --- | ---: | ---: |
| Agent, RLM, tools, memory, skills and LM registry | 2,839 → 2,937 | 351 → 345 |
| Chat and turn | 1,578 → 1,533 | 166 → 161 |
| Optimizer, datasets and supervisor | 6,366 → 5,959 | 801 → 719 |
| Interpreter, workspace files, providers and database | 4,581 → 4,436 | 426 → 394 |

The three largest targeted files fell from 7,981 to 7,052 lines. `optimize.py` now has 3,295 lines, `opt_runner.py` has 1,751 and `db.py` has 2,006. The whole-package count above includes code transferred to other modules. ReAnchor diagnostics now collect case evidence and totals in one pass per arm. The supervisor shares heartbeat, cancellation and terminal writes across worker types. Database operations reuse session locks, conflict mapping and ownership checks. Settings updates merge and remove overrides in a single upsert.

The program split added explicit request and execution state. It removed repeated guidance injection, adapter tool rewrites and the agent's model-name branch. Chat now owns admission and transport in 333 lines. A single turn object handles publication and rejected outcomes. Evaluation reuses one evaluator per comparison and keeps holdout fixtures separate. New uploads use the existing object store. The legacy Volume writer was removed, with reads and deletion retained for 5.4.

| Execution path | Ruff C901 before → after |
| --- | ---: |
| Workspace task → `_Run.run` in the 424-line agent | 40 → 6 |
| Chat orchestration → `TurnExecution.execute` | 26 → 10 |
| RLM optimization | 28 → 12 |
| ReAnchor calibration | 25 → 12 |
| Job supervision | 33 → 11 |
| Daytona cell execution | 32 → 15 |

Local validation covers prompt parity for both predictors with stock and optimized instructions, scoped tool lists, XML correction, replay, cancellation, provider updates and promotion fencing on disposable PostgreSQL 18. The backend still uses the synchronous interpreter bridge and DSPy's private signature hook for offline tool scoping. Live providers, hosted rollout, legacy dataset migration, paid evaluations and candidate promotion remain separate work.

The latest pass unifies root finalization, settles interrupted children and their snapshots in one SQL update, and reads only new worker progress records at exit. Optimizer reports and worker inputs share the private atomic file writer. The turn coordinator is 1,200 lines. The net reduction for this pass is 17 production lines.

Browser verification covered the Optimization page and bundled RLM dataset preview. A live chat failed during Daytona authentication and replayed after reload. A second browser run used FastAPI, disposable PostgreSQL 18, a deterministic DSPy model, and simulated Daytona and object storage. The answer and stored artifact both showed `391` after reload.
