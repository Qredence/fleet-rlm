# Fleet hygiene ledger

The baseline is `279c81d9d` on PR #780. Backend source contains 21,569 physical lines. Frontend source contains 27,722 production lines and 2,355 test lines. See the [architecture guide](../../architecture.md), [backend audit](backend.md) and [frontend audit](frontend.md).

| Order | Finding | Expected return | Verification |
| --- | --- | --- | --- |
| 1 | [Settings slider](https://github.com/Qredence/fleet-rlm/issues/801) | About 830 lines in the compact engine alone | Frontend gate and browser interaction |
| 2 | Select exports and banner variants | Unmeasured until caller review | Frontend gate and affected interactions |
| 3 | [Optimizer secrets](https://github.com/Qredence/fleet-rlm/issues/802) | Remove repeated credential lists and iteration | Optimizer tests and backend gate |
| 4 | Admission and supervision | Unmeasured. Retain independent validation at trust boundaries | Job, cancellation and promotion tests |

Reproduce physical line counts from the repository root with `git ls-files backend/src | xargs wc -l` and `git ls-files frontend/src | rg -v '\.test\.' | xargs wc -l`. For each revision use `git diff --numstat BASE HEAD`, counting tests, documentation and production separately. Compare Ruff C901 excess above 10 and Oxlint complexity excess above 20 across all changed functions. Include replacement helpers in the totals.

Durable verification belongs in the [evaluation baseline](../../evaluation-baseline.md). Live contention, recovery and real-model checks remain pending.

## Measured results

Physical line deltas use the tip of each PR against its stack parent. All changes are tracked text. No generated files, moves or dependency changes contributed to the reduction.

| Child PR | Implementation revision | Production + / − | Tests + / − | Docs + / − |
| --- | --- | ---: | ---: | ---: |
| [Audit](https://github.com/Qredence/fleet-rlm/pull/803) | b3c57edfa | 0 / 0 | 0 / 0 | 40 / 0 |
| [Scalar slider](https://github.com/Qredence/fleet-rlm/pull/804) | 95314dd0e | 3 / 1,304 | 5 / 8 | 0 / 0 |
| [Select leaves](https://github.com/Qredence/fleet-rlm/pull/805) | 4dfbd85c1 | 2 / 38 | 0 / 0 | 0 / 0 |
| [Inline banner](https://github.com/Qredence/fleet-rlm/pull/806) | 9cdb0e027 | 16 / 89 | 0 / 0 | 0 / 0 |
| [Host credentials](https://github.com/Qredence/fleet-rlm/pull/807) | de3100fde | 12 / 33 | 11 / 1 | 0 / 0 |
| [Admission](https://github.com/Qredence/fleet-rlm/pull/808) | 9db4f066c | 7 / 17 | 0 / 0 | 0 / 0 |

The six revisions removed **1,441 net production lines** (40 added, 1,481 deleted). The slider slice removed 1,301 across the control and Settings. Tests grew by seven lines overall. Reproduce the combined delta with `git diff --numstat 279c81d9d 9db4f066c`. Release qualification remains tracked in the [evaluation baseline](../../evaluation-baseline.md).
