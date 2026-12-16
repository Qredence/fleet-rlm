# Project threads and Context

16 December 2026 · Implementation and verification on the isolated 0018 branch

The [implementation PRD](Fleet-RLM-Codex.md) describes the earlier publication contract. The follow-up decisions extend that contract with automatic sharing of browser uploads, reviewed procedures, retained knowledge and search of completed sibling conversations.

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
- The verification did not run the full A/B pilot, GEPA, promotion, production migration or CI. These examples establish workflow behavior only. The model and Daytona budget was $2. Exact invoiced spend was unavailable.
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
