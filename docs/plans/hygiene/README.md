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
