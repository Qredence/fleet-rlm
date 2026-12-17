# Project threads and Context

17 December 2026 · Live 144-attempt project reuse study qualified shared reuse on isolated Neon schema 0019

## Current release status

**Shared project reuse is qualified. The release itself remains open until the hosted checks pass.** The [live 144-attempt study](#live-project-reuse-study--17-december-2026) on frozen `dc2df2e4c` met every criterion, and an independent Qwen 3.8 Max review confirmed its answers. Every attempt used a fresh project with DeepSeek V4.1 Flash, Daytona v2 and isolated Neon storage.

| Result | First pilot | Pilot rerun | 144-attempt study |
| --- | ---: | ---: | ---: |
| Verified manual answers | 12/12 | 12/12 | 65/72 |
| Verified shared answers | 11/12 | 12/12 | 69/72 |
| Manual reuploads | 12 | 12 | 160 |
| Shared reuploads | 0 | 0 | 0 |

Qualification rests on an [approved telemetry exception](#live-project-reuse-study--17-december-2026): one interrupted manual attempt has no token record, but shared reuse still leads 69 to 66 if that attempt counts as a manual success. Shared reuse still costs about 13% more input tokens than manual attachment, and exact billing remains unknown.

- [x] Verify project navigation, explicit replacement confirmation and the two 24-turn runs. Local checks passed for 177 frontend tests, the production build, nine focused backend tests, backend static checks and repository hygiene.

Remaining before release:

- [ ] Pass the [hosted release checks](../daytona-v2-migration.md#release-gates) on a frozen build.
- [ ] Rehearse and run the production migration.
- [ ] Meet the [Cedar efficiency targets](#live-cedar-checkpoint).
- Keep slice 5, method transfer and optimization for after the first release.

## Product verification · 16 December 2026

The current product contract below supersedes the original sharing and retention proposals.
The implementation started from `dc21b75b5`. All five GitHub statuses passed on that
[baseline](https://github.com/Qredence/fleet-rlm/commit/dc21b75b5bddff0e8c0ea1d9bfaf9d180139ef83).
CircleCI passed on main at the study's frozen commit `dc2df2e4c`, which contains these changes.

- [x] Record selected Skill digests and exclude historical project turns that need unavailable Skill bodies. Preserve the dedicated installed Skill snapshot.
- [x] Rehearse 144 scheduled follow-ups offline, with independent scoring controls. Run a separate two-turn smoke check. The [runbook](../runbooks/operating-fleet-rlm.md#qualify-project-reuse) covers scheduling and review.
- [x] Exercise Browser, Vite 5173 and FastAPI 8000 on Neon branch `fleet-readiness-889-dec16` with private storage, Daytona v2, DeepSeek V4.1 Flash and Jev 1.14.0. No local Postgres was used for this pass.
- [x] Run `make check` with disposable Neon databases. 580 backend tests passed with four opt-in skips, 178 frontend tests passed and the build succeeded. Chrome passed the two-tab publication test. Later replay and runner edits received focused checks.
- [x] Verify the DeepSeek parsing fix and Cedar efficiency targets in focused live retests.
- [x] Let the live study runner continue past recorded misses, stop on blocking results, resume a stopped report and defer reviews to `--review`.
- [x] Run the live 144-attempt study on frozen `dc2df2e4c`. [Shared reuse qualified](#live-project-reuse-study--17-december-2026) with 69/72 independently reviewed answers.
- [x] Have an independent reviewer check the study's support reviews. Qwen 3.8 Max confirmed all 134.
- See [remaining before release](#current-release-status) for the hosted checks and production migration.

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
- For rollback, disable project chat and preserve a database and bucket snapshot. The 0019 downgrade removes project Skills, search previews and detached memories. Restore the snapshot to recover them.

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
- [ ] Meet efficiency and evidence targets. The completed run computed 35 and identified the stale 30 report, but misattributed EUR. Primary calls rose from 20 to 23 and input tokens rose 14.7%. See the [Cedar comparison](PROJECT-CONTEXT-EVALUATION.md) for traces, limitations and follow-up.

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
- [ ] Efficiency remains open. [Trace](http://127.0.0.1:5001/#/experiments/1/traces?traceId=tr-536aa026441dc3070d8e05eb6c9955fa) records nine primary calls, nine Python actions, 47,848 primary input tokens, one Decision call, no Python errors and 213.68 seconds elapsed. Two catalog calls, sixteen searches and two opens. Routing still selected recursive synthesis and web research alongside data analysis. Both eight-step targets failed. This single diagnostic cannot establish comparative improvement. No rerun, expansion or promotion.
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
