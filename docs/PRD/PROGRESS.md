# Project workspaces · First-release checklist

## Current release status

**22 December 2026 · [Every release check](#hosted-release-checks--22-december-2026) passed on `b7e69aba9`. The independent review and the release decision are open.** Production requires a separate decision. Cedar efficiency belongs to Milestone C. This checklist supersedes earlier dated gates.

## Milestone A · Close the workspace PRD

The [tree](Fleet-RLM-Tree.html) maps the implementation before the [December refactor](#current-release-status). All 369 listed paths existed then, including the 12 proposed additions. The [Codex brief](Fleet-RLM-Codex.pdf) also requires behavioral evidence. Keep the functional checks for current versus saved revisions, provenance after reload, stale or unknown dependencies, deleted sources, conflicting edits, draft recovery and project isolation.

| Gate | Decision and evidence |
| --- | --- |
| Standalone sessions, project ownership and publication | Implemented through migrations 0016–0019. [Local checks](#offline-rehearsal) cover isolation, races, verified bytes, retention and rollback. |
| Chat and browser workflow | Implemented. [Browser evidence](#application-evidence) covers discovery, revisions, Stop and reload. Repeat on staging. |
| Shared reuse | Qualified under the [approved telemetry exception](#live-project-reuse-study--17-december-2026). 69/72 shared vs 65/72 manual, zero vs 160 reuploads. No interval or exact cost claim. |
| Hosted migration and recovery | [Passed](#hosted-release-checks--22-december-2026). Migration from 0015 to 0022 kept existing data. Rolling back and restoring left every record unchanged. |
| Hosted runtime, browser and cleanup | [Passed](#hosted-release-checks--22-december-2026). All [release gates](../daytona-v2-migration.md#release-gates) were met, with five repetitions per real-model workflow. |
| Production | Withheld. Review evidence, exceptions and costs before separately authorizing migration, deployment and monitoring. |

Record the size variance below in the release decision. External deployment remains unverified.

**Candidate and rollback build.** The serving code was simplified first, then checked once. The candidate `b7e69aba9` is the last serving-code change. The rollback build `3b58e7f6b` adds migration `0022`, so both start on the same schema. A database on an earlier schema needs `fleet-rlm migrate` first. The result covers the candidate. The optimizer, evaluation and test cleanup that followed left the code that runs a chat turn unchanged.

## Milestone B · Demonstrate method transfer

**Can a reviewed Skill help a user reconcile unfamiliar records and follow a change of scope?** The [five measure errors](#audit-of-all-ten-misses) motivate this test. The 144 attempts established shared reuse. They did not compare methods.

- [x] **Review the existing method.** Freeze [data-analysis](../../backend/skills/data-analysis/SKILL.md) unchanged at the digest below. Check slice 5 policy, stale pins, instruction versions, replay and procedure isolation. Hold the program, models, project instructions and memory settings constant. Only revise the Skill for a documented development failure, then freeze again before evaluation.
- [x] **Show the workflow in the existing UI offline.** Give each project current shipment records and a stale report. Define gross as units shipped and net as shipped less returns. Ask for gross, replace records under the same name, then request net without changing the new data. Reconcile each answer against the saved report. After reload inspect the answer, source revisions, Activity → Outputs → Selected skill revisions and the downloaded reconciliation table. Fix evidence gaps in place.
- [ ] **Check transfer independently.** Extend the [existing runner](../../scripts/project_reuse_cases.py) and [fixture tests](../../backend/tests/test_skill_workflow_fixtures.py). Its method pair currently reuses a study update. Create unrelated projects with new IDs, values and column order. Give each arm a fresh copy. Share only the reviewed method across projects. Independently recompute totals, differences and table rows from current bytes. Fail wrong revisions, copied answers, wrong scope, unsupported sources or missing artifacts.

### B1 and B2 · Live development results · 18 December 2026

**Hold before unseen cases.** The unchanged pinned `data-analysis` Skill lost two correct results in one Harbor thread. All 12 scheduled turns completed once through @Browser on Vite 5173 and FastAPI 8000 with isolated Neon, private storage, Daytona and DSPy caches disabled. Runtime matched `dc2df2e4c`. Both chat roles used DeepSeek V4.1 Flash. Jev 1.14.0 handled memory decisions. Default pins and empty allowlists bypassed automatic selection.

| Development arm | Correct answer and CSV | Also opened both verified sources in that turn | Primary calls | Primary input tokens | Python actions |
| --- | ---: | ---: | ---: | ---: | ---: |
| Disabled | 6/6 | 5/6 | 42 | 210,538 | 42 |
| Pinned | 4/6 | 3/6 | 53 | 271,404 | 46 |

- Both Harbor copies started at 38 gross against 34 saved. The [pinned update](http://127.0.0.1:5001/#/experiments/113/traces?traceId=tr-a8cd0d412883f731733e67d0534cb57d) reused gross.csv and returned 38 instead of 47. The [net override](http://127.0.0.1:5001/#/experiments/113/traces?traceId=tr-442fe7e9b947c20907c3c136f033dec4) used the same stale rows and returned 34 instead of 40. Both submitted tables contained H42 at 17 shipped and 1 returned instead of 26 and 4. PostgreSQL pinned revision 3 correctly. Neither turn opened a project source.
- Both Orchard copies produced 59 → 64 → 55 against 65. The two net turns used update.csv without reopening the sources. Their numbers and tables match the inputs. Neither has direct turn-level source evidence. The first pinned Harbor response also speculated that the saved gross figure might be net. The report establishes only the figure and label.
- All 12 submissions, file downloads, policies, trace owners, memory traces and usage records were checked. Three initial turns had repeated staged reads without a second digest. The offline helper flagged them. Retain those flags and accept a reuse only after an exact matching verified open in the same turn. Confirmed against committed project inputs. Seven recovered parsing errors and one Python error occurred in the pinned arm, none in the control. These are two development projects with dependent follow-ups.
- The [turn builder](../../backend/src/fleet_rlm/http/turn/execution.py) previews project heads only for an empty input manifest. In the failed update, the visible manifest listed the previous artifact alone. Test how to surface current heads beside derived files before revising the Skill. Keep the existing results and freeze any future candidate separately.
- Local evidence in `backend/artifacts/method-transfer/fleet-b-g1gvltv/` includes reviewed.json, source lineage, CSVs, unmodified flags and metering. MLflow experiment 113. No unseen or automatic runs. The offline demo and live stack were stopped.
- Estimated **$0.28** including cleanup under the $5 cap. Using peak rates from [Command Code](https://commandcode.ai/models) and [Jev](https://typesafe.ai/pricing), 484,328/33,698 DeepSeek input/output tokens and 9,185 Jev input tokens cost about $0.186. Allow $0.045 for [Daytona](https://www.daytona.io/pricing) compute, probes, image build and storage and $0.048 for [Neon](https://neon.com/pricing) compute, branch and data, assuming included transfer. Exact invoiced spend is unknown. The organization usage amount rose one cent by the last read and may lag.
- The first preflight key lacked VM deletion permission. Removed the probe, revoked that key and verified creation and deletion with the new key before admission. Deleted eight sessions, archived four projects, confirmed empty VM and image inventories and removed the temporary Daytona project and Neon branch. Revoked trial credentials.

### Milestone B checkpoints

1. **Offline checkpoint completed.** Prepare two development projects, rehearse the three tasks above with simulated responses and exercise reload and download in @Browser on local Vite 5173 and FastAPI 8000. Include deliberately incorrect answers, stale sources, missing files, unrelated project namesakes and mismatched Skill digests. Preserve the four unseen projects for evaluation. Stop with the fixture manifest, check results, UI evidence and a costed live proposal including cleanup. The earlier release budget does not carry over. Simulated responses establish no model benefit.
2. **Independent comparison completed.** The original four-project holdout
   scored 4/12 in each arm. Both arms subtracted removals on every initial
   and revised turn. In a separate development comparison, defining
   `units = loaded` per row improved initial and revised turns from 0/8 to
   8/8. A fresh four-project holdout using that wording scored **24/24**
   through Browser. Skills disabled and the reviewed `data-analysis` Skill
   pinned each passed 12/12 across initial, revised and override tasks,
   with verified source reads and primary and memory traces. Pinning added
   no verified passes. The resumed run restored the first 12 transcripts
   and CSVs in a disposable branch and submitted only the remaining 12.
   The original holdout and its scores are preserved. The local report is
   `backend/artifacts/method-transfer/explicit-unseen-20261226/final-report.md`.
3. **Only after a pinned gain.** Repeat the same 12 tasks on fresh copies with the normal bundled catalog and no pins. Require every pinned pass to survive and verify the reviewed digest on gained cases. Include unrelated tasks where data-analysis should stay inactive. Specify their count in the cost proposal. Report selection separately from supported answers, by project and task. This small pilot supports a workflow decision only.

Keep approved procedure reuse as a separate follow-up within project scope. Do not mix procedure changes, program optimization or a repeat of the shared-reuse study into this comparison.

**Next step.** Use explicit row formulas and benchmark definitions in new
authored reconciliation tasks. Keep automatic routing gated on a verified
pinned gain. If the next goal is to measure Skill value, first use development
cases with clear instructions and room for improvement, then freeze a new
independent comparison.

### B1 and B2 · Offline checkpoint · 18 December 2026

**12 simulated turns checked. No measured Skill benefit yet.** The offline rehearsal (`scripts/offline_transfer.py`, in Git history at `ed82d5763`) used real FastAPI admission, policy, catalog, file opens, publication, chat streaming and PostgreSQL 18 persistence on schema 0019. Inference, VM execution and object storage used local doubles. Memory consolidation was disabled. The simulation computes from verified bytes with pandas. The [independent checks](../../scripts/project_reuse_cases.py) use the CSV reader and check each row, totals, source identities and route. Both arms deliberately return the same results.

| Development project | Saved gross (rev 2) | Initial gross (rev 1) | Updated gross (rev 3) | Net on rev 3 | Net minus saved |
| --- | ---: | ---: | ---: | ---: | ---: |
| Harbor | 34 | 38 | 47 | 40 | +6 |
| Orchard | 65 | 59 | 64 | 55 | −10 |

- **B1.** The unchanged Skill covers retrieval, units, grouping and totals. It gives no shipment-specific rule. The prompt defines the measures. Project policy pins names. The rehearsal checks the reviewed digest before starting and verifies the recorded digest after every pinned turn. The disabled arm requires an empty selection. [Project tests](../../backend/tests/api/test_projects.py) cover stale policy versions, disallowed and missing pins, instruction snapshots, approval, revocation and isolation. [Installation tests](../../backend/tests/api/test_chat_skills.py) reject changed bytes. Historical replay preserves eligible instructions and excludes unreconstructable project inputs. Use fresh copies for evaluation.
- **B2.** @Browser on localhost 5173 with FastAPI 8000 showed both pinned threads after reload. Sources moved from shipment revision 1 to 3 while the report stayed at 2. Activity → Pinned → Outputs retained the frozen SHA-256. Harbor disabled showed no Skill. A separate Orchard composer smoke submission persisted 55. One download event timed out after that repeat. Files panel and subsequent message downloads succeeded. Harbor gross and both net downloads matched recorded hashes. No UI change was needed.
- **Verification.** Isolated `make check` passed with 595 backend tests, four opt-in live skips, 179 frontend tests and a production build. [Negative controls](../../backend/tests/test_skill_workflow_fixtures.py) reject stale, missing, foreign or mismatched evidence, wrong answers, scope and table errors. Local evidence under `backend/artifacts/method-transfer/` includes the fixture manifest, 12 JSONL records and downloaded CSVs. Manifest SHA-256 `39155c8ca59db1cd9a7d7b98c34b339fe512899016c3d0fe9e78538fc8ef2a0f`. No holdout cases were opened.

### Reproduce the offline workflow

Check out `ed82d5763`, the last commit with this launcher. Start with free ports, installed locked dependencies and the cached pgvector image. From the repository root use a disposable database. The dedicated launcher replaces the normal backend command to avoid loading hosted credentials. It restricts outbound Python socket connections to loopback and seeds four project copies before accepting browser requests. Use only the printed fixture prompts. Storage is in memory, so recreate the database on restart.

```bash
(
  set -eu
  db=$(docker run --pull=never --rm -d -p 127.0.0.1::5432 \
    -e POSTGRES_HOST_AUTH_METHOD=trust -e POSTGRES_DB=fleet_b pgvector/pgvector:pg18)
  trap 'docker stop "$db" >/dev/null' EXIT
  until docker exec "$db" pg_isready -h 127.0.0.1 -U postgres -d fleet_b >/dev/null; do sleep 1; done
  url="postgresql://postgres@$(docker port "$db" 5432/tcp)/fleet_b"
  offline() {
    env -i HOME="$HOME" PATH="$PATH" UV_OFFLINE=1 LITELLM_LOCAL_MODEL_COST_MAP=True \
      FLEET_DATABASE_URL="$url" FLEET_DATABASE_DIRECT_URL="$url" \
      FLEET_DAYTONA_API_KEY=offline FLEET_DAYTONA_IMAGE=offline FLEET_LLM_API_KEY=offline \
      FLEET_LLM_MODEL=openai/offline FLEET_SUB_LLM_MODEL=openai/offline \
      uv run --locked --project backend "$@"
  }
  offline alembic -c backend/alembic.ini upgrade head
  offline python scripts/offline_transfer.py
)
```

In another terminal run `make dev-frontend`. Open a printed session URL, reload, expand Activity and download the table. Stop both terminals after inspection. The database container is removed when the launcher exits.

### Original live proposal · Development only approved and completed

Propose **12 development turns only** on the local UI and API with isolated Neon, private storage, Daytona v2, local MLflow, uncached DeepSeek V4.1 Flash for both chat roles and Jev 1.14.0 for Decision. Use two projects × three tasks × disabled and pinned copies. Freeze the live rubric before running. Check evidence and arithmetic independently, allow equivalent wording and exclude the simulator from the live path. Retain every outcome. No paid judge or external host.

| Planning estimate in USD | Development expected | Development conservative | Whole pilot expected | Whole pilot conservative |
| --- | ---: | ---: | ---: | ---: |
| Primary | 0.223 | 0.684 | 0.967 | 2.964 |
| Children and background | 0.119 | 0.450 | 0.515 | 1.950 |
| Decision | 0.003 | 0.013 | 0.011 | 0.055 |
| Daytona including teardown | 0.267 | 0.802 | 1.069 | 3.208 |
| Neon compute and branch | 0.110 | 0.326 | 0.330 | 1.296 |
| Data, history and transfer | 0.032 | 1.058 | 0.032 | 1.058 |
| **Total** | **0.75** | **3.33** | **2.92** | **10.53** |

These projections reuse the [17 December rate assumptions](../runbooks/project-release.md#approval-envelope). Recheck pricing, image availability and metering before any approval is exercised. Per turn allow 50k/3k or 150k/10k primary input/output tokens, 25k/2k or 100k/6.25k background and 5k or 25k Decision input. Development allows 1 or 3 aggregate sandbox and CU hours and 2 or 4 branch hours. The full scenario uses the run sheet infrastructure allowances and includes development, 24 independent paired attempts, then 12 conditional automatic attempts plus four irrelevant routing controls. It assumes one window and an existing image. Reprice any new build, extra window or revision.

Proposed development ceiling **$5 including $1 reserved for cleanup**. Stop admissions if paid plus outstanding and next-turn exposure could exceed $4, metering is unavailable, isolation fails or evidence is incomplete. Remove only trial resources, verify removal and reconcile cost before any next stage. No previous budget carries over.

## Milestone C · Efficiency backlog

Cedar is a diagnostic. Its efficiency thresholds do not block workspace release or Milestone B. Preserve the [three cached-routing diagnostics](#live-cedar-checkpoint) and the original stop below.

- [Cedar 1 trace](http://127.0.0.1:5001/#/experiments/111/traces?traceId=tr-7c0a8161c6979b99c2f837f9a9fd8c55) matched run `01a28638-1fca-7345-99ca-b478ad598ed8`. Browser reload retained both source links. Worker 8001 returned the correct revision 3 CSV (10 + 25), revision 2 report (30 EUR) and two-row artifact. The answer reconciled 35 against 30 and expressly attributed EUR only to the report.
- Five uncached primary calls, 23,365 input and 1,697 output tokens, five Python actions, one uncached routing decision, zero Python errors or corrective calls, 33.071 seconds. Nine file tool calls included seven staged reuses. Action 4 printed the complete comparison. Action 5 reopened both files and repeated the sum before submission. At least these two reopens were unnecessary. The zero-reopen target failed.
- Attempts 2–5 were never run. If revisited, start a separate series of five fresh uncached projects with correct source revisions, report-only EUR attribution and verified reload. Target ≤8 primary calls, ≤8 Python actions including submission, ≤55,000 primary input tokens, exactly one Decision and zero errors, corrective requests, unnecessary reopens or cache hits per attempt.
- Investigate repeated reads, the study’s roughly 13% input overhead, unnecessary Skill activation and recursive work. Consider ReAnchor or GEPA only for a repeatable failure with independent evaluation.

## Release evidence

### Hosted release checks · 22 December 2026

The [run sheet](../runbooks/project-release.md) ran once on candidate `b7e69aba9` with rollback build `3b58e7f6b`. Two local workers used an isolated Neon branch with private storage, a dedicated Daytona project, DeepSeek V4.1 Flash and Jev 1.14.0. Model caches were off.

- **Migration.** 0015 to 0022 kept the existing session, run, files and memory. The runtime role was refused every schema change.
- **Scored batch.** 10 of 10 workflows and 20 of 20 turns passed, with complete usage and matching digests. The slowest cold start took 4.1 s against the 120 s limit.
- **Latency.** Median stream time was 42.0 s cold, 16.2 s warm, 20.4 s on a replaced VM and 138.9 s for the nested reconciliation. No earlier deployment ran the same workflows, so the warm comparison has no baseline.
- **Drills.** Passed: files without a VM, two workers contending for one session, project sources, memory scope, a failed publication and its retry, 33 refused outputs, a generated Skill, nested Stop and retry, and session deletion. The two-tab spec and the browser checks passed too, including 390 px and keyboard use.
- **Rollback.** The rollback build served existing and project threads on both workers. After the candidate was restored, all records, stored objects and the schema were unchanged.
- **Wrong checks.** Three checks failed because they expected the wrong thing: a full stop copied from a memory, an identical Skill install, which is allowed, and a cleanup request with the wrong field name. A corrected check passed each time. The original failures are kept.
- **Cost and cleanup.** 35 turns for an estimated $1.25 under the $15 cap. The Daytona project, image, Neon branch and credentials are deleted, and the credentials are refused.
- **Not covered.** External hosting, production, and optimizer ownership loss. Each drill ran once.
- **Evidence.** Private files in `backend/artifacts/release-b7e69aba9-dec22/` and local MLflow experiment 115. Retain until 21 January 2027.

### Phase 4 · 17 December 2026 · Historical stop

Local Vite 5173 and uncached FastAPI 8000/8001 on dc2df2e4c used isolated hosted services. This supersedes the proposed external host. Both readiness probes passed with ten Skills, DeepSeek V4.1 Flash, Jev 1.14.0 and the same new image img_JJVbBZUTc1aLfRW7txxNtR built from the frozen context for us-east-ash-1. External deployment was not tested.

- Fresh database on a temporary Neon branch with private uploads. Direct migration from 0015 to 0019 preserved the standalone fixture. The pooled runtime could read migration metadata and lacked UPDATE. Two-tab Playwright passed in 26 seconds after installing the missing local browser executable.
- Both scripted Daytona checks initially failed in each SDK mode before execution with `network_policy_v2_capable_runner_unavailable`. An isolated probe succeeded with unchanged policy. A separate diagnostic rerun passed both tests in each mode. Keep all four initial failures. The full event-mode deployment drills remain pending.
- The [first Cedar attempt](#milestone-c--efficiency-backlog) triggered the stop rule in force that day. Both source links survived reload and the reconciliation was correct. The five CSV and five recursive workflows, remaining manual drills and hosted rollback were not run.
- The [memory trace](http://127.0.0.1:5001/#/experiments/111/traces?traceId=tr-7996e8be84a1f18598b4ee9a963a0d14) is separate. Estimated model usage including preflight and memory is about $0.0093 at the run sheet rates. The immediate organization billing delta was zero cents, subject to lag. Exact all-service spend is unverified.
- Test sessions deleted, projects archived, test VM inventory empty, temporary credentials revoked, image, Daytona project and Neon branch removed and absence checked. Local app workers stopped. Private evidence in backend/artifacts/fleet4-dc2df2-2px/ and local MLflow experiment 111. Retain for 30 days.

### Frozen inputs and product contract

Application `dc2df2e4ccb1fec6717fb604bcacc82bbad8f42e`, Alembic `0019_project_context`. Only docs changed through `b2a84c756`. The 24 study file hashes and their combined SHA-256 `bf5b74966206ec612202756ed3f107987f29619ed0af79cb7aae5da342808505` matched the candidate archive. This is the study manifest digest, not a deployed image identifier. Record driver identity separately per the run sheet.

DeepSeek V4.1 Flash served both chat roles, with Jev 1.14.0 for Decision. The study's effective iteration, call, depth and output limits were 20/79/4/101013. Cedar uses 20/50/4/10000. Keep the ten bundled Skills, automatic routing and no study intervention. Only `data-analysis` appears among recorded selections (SHA-256 `9b2452ee97d3139b7b3113bbaf80aaddfe09353a2980f2754020f7a61e3e1eeb`).

Browser uploads publish project sources. Replacement requires confirmation. Artifacts and answers stay drafts until explicitly saved. Approved project knowledge survives thread deletion, while deleted exchanges leave search. Procedures require review. Projects ship enabled. The old flag only works on compatible older builds. Preserve schema and objects on rollback.

Production Python grew by 2,200 net lines (2,404 additions, 204 removals under backend/src/fleet_rlm since 55d08ff), 1,400 over the proposed budget. The project catalog, HTTP router and workspace integration account for 1,313 net lines. Search, retention, project policies and replay extend the original scope. Simplification now comes [before the hosted checks](#current-release-status).

### Offline rehearsal

- Local `make check` passed on the tooling diff in an isolated checkout with no development dotenv file, separate application and `fleet_incumbent_test` databases and `FLEET_TEST_ISOLATED_DB=1`. Backend 594 passed, four live-only skips. Frontend 179 passed across 23 files and the production build passed. Existing lint and MLflow deprecation warnings remain. Hygiene and diff checks passed. No fresh CI or hosted run.
- New runner tests exercised delayed and foreign trace tags, missing usage, rejected session creation, failed upload and failed delete. The release driver and Playwright changes are identified by the [tooling fingerprint](../runbooks/project-release.md#freeze-and-isolate).

- On disposable PostgreSQL 18 with pgvector, inserted a standalone session at 0015 and upgraded to 0019. Switched from the candidate to `1586b210e` with projects disabled. Project listing returned 404 and the legacy standalone session remained available with 200. Restoring the candidate reopened the control project. Five version IDs, paths and SHA-256 values matched across the switch. All five re-downloaded objects matched their recorded SHA-256. No downgrade.
- Chrome against the candidate API, Vite and local Moto S3 passed with a workspace bearer and on unauthenticated loopback. The two tabs exercised 412, draft download, rename, disjoint writes, deletion, reload, keyboard and 390 px layout. SQL confirmed only the legacy session remained, race projects were archived and the unrelated control stayed active. An injected failure after thread creation also cleaned up both sessions and archived only its own project.
- Offline Cedar scoring accepted the exact limits and rejected each of seven individual overruns. Cache status and persisted links still need live inspection.

### Audit of all ten misses

Compared the independent report with the frozen v1 cases. A means manual, B shared. These are unchanged scores. The failed answers alone cannot establish the model's internal reasoning.

| Attempts | Independent check | Classification |
| --- | --- | --- |
| returns-repeat-1-A, returns-repeat-2-A/B | 10 + 9 = 19. All gave 4, equal to 3 + 1 in the returned column. | Wrong measure |
| returns-update-2-A/B | 11 + 9 = 20. Both gave 16, the net kept amount after subtracting four returns. | Gross versus net |
| leave-update-1-A, shipping-repeat-1-A | Employee allowance 24 and express delivery 2 match the numeric part of “24 days” and “2 days”. | Extra units |
| travel-update-1-A, travel-update-2-B | Updated meal cap 55. Both returned “EUR 55”. | Extra currency |
| discount-update-1-A | max(9 − 7, 0) = 2. Interrupted before an answer or metering. | Infrastructure miss |

The CSV says “units” and “returned” while the task says “shipped”. The separate override explicitly asks for kept units. The keys are consistent with gross shipments. A future fixture can name gross shipments explicitly and contrast them with returned and kept counts. Both arms show these errors. Preserve the frozen prompts and rubric. No serving change follows from this audit.

The recurring measure errors motivate Milestone B. Keep these cases out of the independent comparison.

## Product verification · 16 December 2026

The current product contract below supersedes the original sharing and retention proposals.
The implementation started from `dc21b75b5`. All five GitHub statuses passed on that
[baseline](https://github.com/Qredence/fleet-rlm/commit/dc21b75b5bddff0e8c0ea1d9bfaf9d180139ef83).
CircleCI passed on main at the study's frozen commit `dc2df2e4c`, which contains these changes.

- [x] Record selected Skill digests and exclude historical project turns that need unavailable Skill bodies. Preserve the dedicated installed Skill snapshot.
- [x] Rehearse 144 scheduled follow-ups offline, with independent scoring controls. Run a separate two-turn smoke check. The [runbook](../runbooks/operating-fleet-rlm.md#qualify-project-reuse) covers scheduling and review.
- [x] Exercise Browser, Vite 5173 and FastAPI 8000 on Neon branch `fleet-readiness-889-dec16` with private storage, Daytona v2, DeepSeek V4.1 Flash and Jev 1.14.0. No local Postgres was used for this pass.
- [x] Run `make check` with disposable Neon databases. 580 backend tests passed with four opt-in skips, 178 frontend tests passed and the build succeeded. Chrome passed the two-tab publication test. Later replay and runner edits received focused checks.
- [x] Verify the DeepSeek parsing fix and record diagnostic Cedar results for the efficiency backlog.
- [x] Let the live study runner continue past recorded misses, stop on blocking results, resume a stopped report and defer reviews to `--review`.
- [x] Run the live 144-attempt study on frozen `dc2df2e4c`. [Shared reuse qualified](#live-project-reuse-study--17-december-2026) with 69/72 independently reviewed answers.
- [x] Have an independent reviewer check the study's support reviews. Qwen 3.8 Max confirmed all 134.
- See [release checklist](#current-release-status) for the hosted checks and production migration.

### Application evidence

| Check | Observation |
| --- | --- |
| [Cedar diagnostic](http://localhost:5173/#/sessions/01a27f41-3b28-7584-9cac-171552e82135) | Correct 35 versus 30, with EUR supported only by the report. Nine primary calls, nine actions, 50,614 primary input tokens, one Decision and one recovered Python syntax error. The call, action and error targets failed. |
| [Cedar retest](http://localhost:5173/#/sessions/01a27f68-f6ba-7350-93da-c7a5586f15db) | With JSON mode and a pinned catalog preview, the [run](http://127.0.0.1:5001/#/experiments/1/traces?traceId=tr-ca4ee113ea4661d43352aa713bddfc52) recomputed 10 + 25 from revision 3, attributed EUR to the revision 2 report and retained source links after reload. Four primary calls, four actions, 17,674 primary input tokens, one Decision, zero Python errors, 41.05 seconds. Revision 4 was available, so this is a diagnostic only. |
| [Cross-thread reuse](http://localhost:5173/#/sessions/01a27f44-e966-7d8b-9bbf-6d97b9d3f863) | Saved the reconciliation JSON at revision 4 without changing either original. A fresh thread independently computed 35 from revision 3 and verified agreement with revision 4. Sources and trace links survived reload. |
| [Stop and recovery](http://localhost:5173/#/sessions/01a27f45-b2c5-70f1-8020-6403fb49627e) | Stopped an active subagent. Reload showed Cancelled and the follow-up returned 42. A 390 px viewport had no horizontal overflow. |
| [Publication cap](http://localhost:5173/#/sessions/01a27f4a-5bdb-760b-9990-29bae1231605) | Warm VM rejected 33 new artifacts. The original download matched its SHA-256 after reload. The file list and private session prefix held one file each. |
| Unscored pair | Both answers were 43 from 12 + 31 with identical source hashes, matching trace ownership and verified Python calculations. Manual used 8,852 trace tokens and shared used 20,756. Shared still walked the filesystem twice. |
| Runtime | Cold, warm and replaced VM checks passed with matching CSV and chart bytes. The separate [nested reconciliation](http://127.0.0.1:5001/#/experiments/1/traces?traceId=tr-3766a6733512e20e436bc757d810861b) failed before the first action. XML, JSON and corrective XML rejected provider markup, fenced Python and provider markup. Both test sessions returned 204 on deletion. |
| Runtime retest | Both Daytona cases passed and returned 204 on cleanup. [Nested reconciliation](http://127.0.0.1:5001/#/experiments/1/traces?traceId=tr-69e45d0e65a453cb021882b9914f503c) returned `18&#124;approved&#124;rejected` with 14 JSON parses and no corrective XML retry. |

The original checks, excluding retests, generated 190,551 input and 12,532 output
tokens across 21 MLflow traces, including decision and background work. Applying
[DeepSeek peak prices](https://commandcode.ai/docs/resources/pricing-limits) to all recorded
tokens gives about $0.073. Billing for interrupted calls and other services is unknown.

The sections below preserve earlier checkpoints and their original verification limits.

## Implemented

- Project home and project threads use **Threads** and **Context**. Context separates project resources from the current workspace and draft artifacts. The project composer accepts attachments, Skill pins, model choices and supported reasoning efforts.
- Browser uploads publish to `sources/`. A path conflict opens review. Artifacts and answers require explicit saving. API clients can still upload and publish separately.
- A root pins project versions and policy. Selected files are verified before Skill routing. DSPy RLM can search without a selection, read linked conversation excerpts and open verified originals. The existing standalone predictors handle Skill selection and memory approval.
- Migration `0019_project_context` adds historical memory ownership, project Skills and bounded text previews. Approved facts are shared automatically. Low-confidence candidates await review. Procedures require project approval. Deleting a thread detaches retained memories and removes the conversation from search.
- The custom OpenAI-compatible endpoint uses the chat model route for multi-step turns. Existing session API paths and stream framing remain stable.

## Live evidence

The verification used local FastAPI and Vite, the isolated Neon branch migrated from 0018 to 0019, a private `fleet-verify` bucket, Daytona and DeepSeek V4.1 Flash. Only synthetic verification threads were deleted.

| Check | Observed result |
| --- | --- |
| Browser upload and multi-step run | Thread A uploaded `cedar.csv` with amounts 10 and 20. Revision 1 appeared automatically. Three Python actions and four model calls produced 30 EUR and a draft artifact. |
| Empty selection | Thread B searched, opened the source and an earlier exchange, and recomputed 30 EUR. The citation focused the source exchange in the browser. |
| Replacement | Saving B’s artifact produced revision 2. Replacing 20 with 25 produced revision 3. A fresh thread computed 35 EUR and identified the previous result as stale. Activity replay showed two recovered errors during the run, including a mistyped exchange identifier. |
| Review and deletion | The model proposed a pending fact. Neither refinement produced a procedure, so a test procedure was inserted through Fleet’s store. Both were approved in Browser and remained after reload and deletion of A and B. Context showed both deleted origins. The saved result and CSV downloaded intact. |
| Isolation | The control project returned no Cedar search results. The deleted exchanges disappeared from the original project search. |
| Standalone | A two-step Python task computed squares and summed them to 55. The stream finished with raw `[DONE]`. |
| Layout | Desktop, keyboard menu dismissal, source focus, reload and a 390 px overflow check exercised the UI. |

## Coverage and limits

- The local PostgreSQL fixture uses 206 threads and 1,000 file records representing 1,000 MiB. It checks late pages, revision exclusion, bounded results and content discovery. It does not transfer a gigabyte.
- Search examines the first 64 KiB of newly published supported text files. Older versions and unsupported formats remain discoverable by path. The file revision is pinned. Knowledge and conversations are queried live.
- The initial workflow verification preceded the full A/B pilot and did not include it, GEPA, promotion, production migration or CI. These examples establish workflow behavior only. The model and Daytona budget was $2. Exact invoiced spend was unavailable.
- For rollback, use the rehearsed schema-compatible build and preserve a database and bucket snapshot. The 0019 downgrade removes project Skills, search previews and detached memories. Restore the snapshot to recover them.

See the [verification runbook](../runbooks/operating-fleet-rlm.md#test-project-publication) and [ownership guide](../architecture.md#project-storage).

## Local checks and handoff

- `make check` passed against local PostgreSQL 18 with a separate disposable optimization database. Backend counts were 573 passed and four opt-in live tests skipped. Frontend counts were 168 passed in 22 files. Lint, type checks, import contracts and the production build passed.
- `make check-hygiene` and `git diff --check` passed. The combined working tree under `backend/src` grew by 532 lines against HEAD, including the inherited edits.
- Neon confirmed revocation of the temporary storage credential. The isolated branch and private bucket retain the verification data. Temporary workers were stopped. Existing servers on ports 5173 and 8000 were left in place and may still run an older backend.

## 2026-12-16 · P0 and P1 project discovery

- [x] P0 · Attribute retained project facts and procedures with their ownership and origin. Standardize Python collection pages and executable tool examples. Fix search snippet delimiters.
- [x] P1 · Guide source verification and submission. Reuse bounded discovery pages and staged files within a turn. Revalidate cached exchanges after deletion.
- [x] P1 · Record discovery, reuse and source metadata. Show deduplicated Sources, role usage and recovered errors on replay. Page through recorded spans.
- [x] Verify in Chrome on isolated Neon and Daytona. Both downloads, knowledge links and paginated trace survived reload. The in-app Browser was unavailable. One earlier attempt was interrupted by development reload.
- Historical target miss. The completed run computed 35 and identified the stale 30 report, but misattributed EUR. Primary calls rose from 20 to 23 and input tokens rose 14.7%. See the [Cedar comparison](PROJECT-CONTEXT-EVALUATION.md) for traces, limitations and follow-up.

Local `make check` passed with 573 backend tests, four opt-in skips and 169 frontend tests. Focused project, trace pagination and MessageParts checks passed. No CI, GEPA, production migration or additional model experiment was run.

## 2026-12-16 · RLM working context

- [x] P0 · Separate active replay from saved events, retain bounded observations and verified file references, and align action formatting and submission guidance.
- [x] P0 · Replay both Cedar traces and exercise the XML and JSON recovery paths. The first comparison calculation survives through action 20 in reconstructed replay.
- [x] P1 · Include project discovery in Decision inputs and add project routing cases, controlled project fixtures and an offline claim rubric.
- [x] Completed the [$5 paired pilot](PROJECT-CONTEXT-EVALUATION.md#paired-live-pilot). Both controls failed parsing. Cedar exceeded the call target. Willow extrapolated an archive subtotal. Routing matched 4/5 in both arms. Acceptance remains open. Evaluation stopped before expansion or GEPA.

## 2026-12-16 · First-release verification

Based on Git main at `dd6f9a9b7`. The [experiment record](PROJECT-CONTEXT-EVALUATION.md#release-candidate-protocol--16-december-2026) separates historical replay, reasoning diagnostics and the product pilot.

- [x] Repair the routing launcher. Offline initialization found five project pairs with ten bundled Skills and thirty general pairs including the installed fixture. Keep both assessments independent.
- [x] Verify immutable source identity, stream completion, persisted submission and trace ownership. Require independent support review before a correct answer counts. Freeze all scheduled attempts before execution. A rehearsal using real local uploads and simulated inference and telemetry provisioned twelve distinct replicas for 24 attempts. This gives no live quality estimate.
- [x] Shorten action guidance, preserve bounded recovery and clarify local Skill selection, unsupported evidence and retrieval limits. Replayed both historical traces with the existing parsers. Production Python changed by −2 net lines.
- [x] Reproduce and correct an unintended overwrite when Review replacement changed into a submit button during the click. In-app Browser verified alert focus, explicit rename and reload with 20 at revision 2 and 25 under another name at revision 3. Chrome Playwright also checked HTTP 412, draft download, independent writes, deletion, Escape and 390 px overflow. These checks used an isolated local test stack before hosted verification.
- [x] Migrate the isolated Neon branch from 0015 through 0019. Use pooled runtime and direct migration URLs, private Neon storage and Daytona v2. Both effective chat roles use DeepSeek V4.1 Flash. Keep Jev 1.14.0 for Decision.
- [x] Complete the [24-turn rerun](#project-reuse-rerun--16-december-2026) and verify both arms. Exact billing remains unknown.
- The hosted release checks are tracked under [current release status](#current-release-status).

### Live Cedar checkpoint

The final DSPy action signature was exercised in Browser on three separate Neon project copies through revision 3. Each had an empty thread history and no saved reconciliation. All three recomputed 35, compared it to 30 and attributed EUR only to the report. Both source links survived reload in every thread. DeepSeek calls were uncached. Each Jev routing decision was cached.

| Trace | Calls / actions | Primary input tokens | Python errors | Corrective requests |
| --- | ---: | ---: | ---: | ---: |
| [1](http://127.0.0.1:5001/#/experiments/1/traces?traceId=tr-367fc42f59947e7d20525c1421ed1e1b) | 5 / 5 | 24,111 | 0 | 0 |
| [2](http://127.0.0.1:5001/#/experiments/1/traces?traceId=tr-79b8995cbc6c6957c6a655719b39c46e) | 5 / 5 | 23,274 | 0 | 0 |
| [3](http://127.0.0.1:5001/#/experiments/1/traces?traceId=tr-a8eff107709e6eae6052547de5eeb541) | 3 / 3 | 13,433 | 0 | 0 |

These are diagnostics only. Three earlier development batches recorded 3, 0 and 2 Python errors respectively. Two runs took nine actions. The syntax check detected all nine syntax failures replayed across the previous baseline and development batches. It cannot catch runtime errors such as undefined names.

#### Earlier checkpoint

- [x] [Project](http://localhost:5173/#/projects/01a27e01-f833-725d-8984-a31151172159) and [thread](http://localhost:5173/#/sessions/01a27e02-0f52-7ffb-8806-1b4969828228) on Neon branch `fleet-readiness-889-dec16`. Browser submitted through Vite 5173 and FastAPI 8000. Daytona was ready in 2.4 seconds. The thread opened the report at revision 2 and original at revision 3. The saved answer and downloaded JSON artifact agree on 35 versus 30. Only the report supplies EUR.
- [x] Fix stale navigation when a project is created after a tab loads its project list. A thread with a project ID waits for project resolution. Browser confirmed the project breadcrumb, Threads, Context and two exact source links after reload and navigation from the project home.
- Earlier efficiency miss. [Trace](http://127.0.0.1:5001/#/experiments/1/traces?traceId=tr-536aa026441dc3070d8e05eb6c9955fa) records nine primary calls, nine Python actions, 47,848 primary input tokens, one Decision call, no Python errors and 213.68 seconds elapsed. Two catalog calls, sixteen searches and two opens. Routing still selected recursive synthesis and web research alongside data analysis. Both eight-step targets failed. This single diagnostic cannot establish comparative improvement. No rerun, expansion or promotion.
- Backend checks passed with 579 tests and four opt-in skips before switching to Neon. After transient frontend timeouts during the combined run, standalone `make check-frontend` passed with 177 tests and a production build. Hygiene and diff checks passed. CI on the working changes remains unverified.

### Project-only pilot setup

Both arms require a fresh project and verify the returned thread membership before uploading or chatting. On the isolated Neon branch, Browser showed [A](http://localhost:5173/#/sessions/01a27e50-b83e-7892-ae4b-441807347b74) with a thread attachment and project revision 0. [B](http://localhost:5173/#/sessions/01a27e50-c544-7916-8e5f-b6a1528e1114) previewed all six rows from revision 1 in a different thread from the upload, with no selected context. Both stopped before inference. Exclude these setup checks from pilot scores.

### Live project reuse pilot · 16 December 2026

**Completed 24/24 attempts. Qualification failed.** Each Browser submission used a distinct project in the isolated Neon environment with Daytona, Vite 5173 and FastAPI 8000. The working tree was based on `dd6f9a9b7`. Auto-reload and DSPy caching were disabled for measurement. Up to four turns ran concurrently. DeepSeek V4.1 Flash handled all 117 primary calls. Jev 1.14.0 made 24 routing decisions. No submodel calls occurred.

| Arm | Ledger | Inventory | Reuploads | Primary calls | Python actions | Trace tokens | Median stream time |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| A · thread attachment | 6/6 | 6/6 | 12 | 32 | 28 | 130,055 | 16.2 s |
| B · shared source | 5/6 | 6/6 | 0 | 85 | 72 | 340,616 | 30.0 s |

All 24 traces matched the saved run and thread. The 23 submitted answers matched independent CSV calculations and the saved Python work. All 11 successful shared turns opened the expected current source. Manual actions count follow-up file attachments only. Setup is separate. Stream timing uses the first and last captured event timestamps including failures. Token counts include routing. Exact provider and infrastructure charges remain unknown.

- [Turn 11](http://localhost:5173/#/sessions/01a27e55-158c-7509-a19f-165f0b7d307e) failed XML, structured and corrective XML parsing before any Python action. [Trace](http://127.0.0.1:5001/#/experiments/1/traces?traceId=tr-9bcad0b7f0df0049c8033f6037f8e4a2).
- [Turn 19](http://localhost:5173/#/sessions/01a27e55-3124-7dad-ab2d-29c843cafc44) recovered from a 160-second Python timeout and returned 162.00. [Trace](http://127.0.0.1:5001/#/experiments/1/traces?traceId=tr-a199e4cfabb080b263a632c7123ba407).
- A duplicate Browser request on turn 9 received HTTP 500 from the temporary capture guard before app admission. One billed run and one answer persisted for that thread. The full schedule continued after the parsing failure per the requested scope. No scored turn was replaced.
- Shared reuse met the 11/12 minimum and eliminated reuploads. It lost one paired answer and consumed more tokens. Keep qualification and promotion on hold. Investigate initial output parsing and unnecessary filesystem searches before a fresh comparison.

Local evidence under `backend/artifacts/projects-24-dec16/` includes `turns.csv`, `reviewed.json` and `reviews.jsonl`. These files are ignored by Git.

### Project reuse rerun · 16 December 2026

All 24 fresh project threads returned verified answers. Same prompts, order, model bindings, caching policy and concurrency as the first pilot. Browser sent 24 chat requests. Every persisted prompt, submission and MLflow trace matched. Both arms scored 12/12. Manual attachment required 12 reuploads and shared reuse required zero.

[Original turn 11](http://127.0.0.1:5001/#/experiments/1/traces?traceId=tr-9bcad0b7f0df0049c8033f6037f8e4a2) emitted provider markup, fenced Python and provider markup in spans 8f998429b51466d9, 3b55ba048a59c899 and 4c8ad47a87169b09. XML requests now reinforce the literal code field at the end of the user message. Catalog guidance directs missing attachments to project discovery. Malformed output remains rejected.

| Shared turns | Original | Rerun |
| --- | ---: | ---: |
| Verified | 11/12 | 12/12 |
| Primary calls | 85 | 64 |
| Python actions | 72 | 56 |
| Trace tokens | 340,616 | 259,712 |
| Median stream seconds | 30.0 | 24.1 |
| Turns executing os.walk, recursive=True or rglob | 8 | 4 |

[Turn 11](http://127.0.0.1:5001/#/experiments/1/traces?traceId=tr-72ce0896d1395b8fa2a71aeaffc607fe) recovered from a Python syntax error and returned 3. [Turn 19](http://127.0.0.1:5001/#/experiments/1/traces?traceId=tr-ca956c13b1cd7574918d776c26d707af) returned 162.00 in 39.7 seconds. Across both arms, traces containing JSONAdapter.parse fell from ten to six. No terminal parse failures occurred. Manual turns used 33 primary calls, 30 Python actions and 140,521 tokens with an 18.0 second median. Shared reuse still costs more tokens. This two-family pilot cannot establish general superiority or exact spend. Local evidence is in `backend/artifacts/projects-24-rerun-dec16/`.

### Live project reuse study · 17 December 2026

**Shared reuse qualified: 69/72 verified answers against 65/72 for manual attachment, confirmed by an independent review.** The runner executed all 144 scheduled attempts across 12 families on frozen commit [`dc2df2e4c`](https://github.com/Qredence/fleet-rlm/commit/dc2df2e4ccb1fec6717fb604bcacc82bbad8f42e), with `program_sha256` `bf5b7496…8505`. Each attempt used a fresh project on an isolated Neon branch with private storage, a dedicated Daytona v2 project and FastAPI without reload or DSPy caching. DeepSeek V4.1 Flash answered and Jev 1.14.0 made the routing decisions. CircleCI passed on the frozen commit.

| Criterion | Target | Result |
| --- | --- | --- |
| Verified shared answers | at least 65/72 | 69/72 |
| Paired difference, shared minus manual | at least 0 | +4. Shared matched or beat manual in every family |
| Disclosure, overwrite or cache stops | none | none |
| Shared reuploads | 0 | 0, against 160 for manual |
| Shared manual file actions | at most half of manual | 0 against 160 |

| Arm | Verified | Misses | Primary calls | Python actions | Input / output tokens, with routing | Median turn |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| A · manual attachment | 65/72 | 7 | 168 | 168 | 668,183 / 45,167 | 15.5 s |
| B · shared project | 69/72 | 3 | 186 | 185 | 755,490 / 53,445 | 17.7 s |

- Both arms answered 4 instead of 19 or 16 instead of 20 on the same `returns` cases. Treat that family's prompts or fixtures as suspect before reading them as reuse failures.
- Three manual misses and one shared miss added a unit to a value-only reply, such as `24 days` or `EUR 55`.
- One manual `discount` attempt was cut off mid-turn when the operator session ended. It has no token record, so manual metering is incomplete and the study reports no 95% interval. The runner classifies the attempt as an infrastructure failure. A rule agreed before the run counts infrastructure stops as misses and treats only disclosure, overwrite or cache stops as disqualifying, so it is scored as a manual miss. Read strictly, the runbook's "no blocking failure" requirement would fail the study on this attempt.
- A first run on `110db1033` stopped after 6 attempts. The runner treated a trace whose tags had not finished exporting as foreign. [#894](https://github.com/Qredence/fleet-rlm/pull/894) fixed the check and the study restarted from a new schedule. Those 6 attempts are excluded.

DeepSeek V4.1 Flash reviewed all 134 exact-match answers for support, using the question, the source files and the agent's executed Python steps without the expected answer. It found every answer supported. It also rejected all 10 negative controls, which either replaced the answer with a wrong value or removed every file read. That reviewer is the model under test, so it is not the independent review the [runbook](../runbooks/operating-fleet-rlm.md#qualify-project-reuse) requires.

Qwen 3.8 Max then reviewed the same 134 packets with the same instructions. It took no part in the study and comes from a different lab. It found every answer supported, and scoring with its reviews gives the same 69/72 and 65/72. It rejected all 12 stricter negative controls: six with a wrong answer and six whose only step submitted without reading any file. Claude, GPT and Gemini 4 were unavailable to this account. The qualification still depends on the pre-agreed rule that counts the interrupted manual attempt as a miss rather than a blocking failure.

**Approved telemetry exception · 17 December 2026.** The runbook withholds comparative conclusions when telemetry is missing. The interrupted manual attempt has no token record, and the user approved an exception because the outcome cannot change. Scored as a manual success, it leaves shared reuse ahead by 69 to 66. Manual file actions stay at 160 against 0. The shared-only criteria do not depend on the manual arm. Manual metering remains incomplete, so the study still reports no 95% interval. The independent results are in `reviewed-independent.json` and `reviews-Qwen_Qwen3.8-Max.jsonl`.

Shared reuse still costs about 13% more input tokens than manual attachment. Costs are estimates from token counts at $0.30 and $1.20 per million input and output tokens; shared turns came to $0.29. Exact Daytona and Neon charges remain unknown. Local evidence is in `backend/artifacts/project-reuse-study/`, including `reviewed.json`, `reviews.jsonl` and `review-packets.jsonl`. These files are ignored by Git.
