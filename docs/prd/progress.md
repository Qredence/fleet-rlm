# Fleet-RLM backend progress

The first backend refactor is on main.

## Done

- [x] Move the Python project to the root and rename `fleet_rlm.http` to `fleet_rlm.api`. Keep `fleet_rlm.api:app`, the dependency lock, migrations, and contract snapshots.
- [x] Simplify pinned chat model selection. The measured turn went from three provider lookups and two model builds to one of each.
- [x] Rewrite `AGENTS.md` and update build, CI, packaging, and operator paths.
- [x] Pass local checks (474 backend and 338 frontend tests), 50 isolated Neon tests, and the wheel and sdist checks. Validate CircleCI configs locally.
- [x] Pass the live Chrome run on the installed wheel in Daytona `fleet-proj-1`. Pinned DeepSeek V4.1 Flash (1017) returned 3 rows and 23 total units. The answer, source file, and model pin persisted after reload. Both CSV downloads matched the stored SHA-256. Run `01a2d446-ddbf-74dc-8217-28e74202aca3`.

- [x] Squash-merge [PR #1041](https://github.com/Qredence/fleet-rlm/pull/1041) as `c9b345751`. [Required CircleCI](https://app.circleci.com/workflow/99eb4f95-3183-43ed-8640-3f892fcceecb) and [Neon smoke](https://app.circleci.com/workflow/f3a53a1d-469f-46b7-b054-0cdedf053354) passed on main.

## Backend hygiene implementation

The six backend cleanups build on `c9b345751`. The v0.20 assessment describes `7bc79d75f`. At `c9b345751`, the Python project is at the repository root, turn execution has its own package, and chat already supports disconnect, in-process reconnect, and explicit Stop.

- [x] **Compute workspace staging metadata once.** [Evaluation staging](../../src/fleet_rlm/workspace_files/staging.py) hashes each input once and reuses the result in its sorted manifest. [Session hydration](../../src/fleet_rlm/turn/workspace.py) uses the same digest and size for reconciliation, download, and verification. The local workspace, reuse, and evaluation selection passed 13 tests. A follow-up test verified the sorted manifest, skipped download of an unchanged file, and restoration of missing and tampered files.
- [x] **Simplify Daytona sandbox reuse.** [Sandbox reuse](../../src/fleet_rlm/interpreter/sandbox.py) now makes the reuse, discard, or error decision directly while preserving the runtime probe, allocation reservation, run ownership, and dirty retirement. The local sandbox, pending allocation, and binding selection passed 25 tests. Live verification is tracked below.
- [x] **Remove redundant terminal activity work.** [Activity finalization](../../src/fleet_rlm/activity.py) still marks running rows interrupted for the final snapshot and skips enqueueing them after the live writer stops. The local stream, reconnect, Stop, timeout, commit, and tracing selection passed 23 tests. Live verification is tracked below.
- [x] **Centralize artifact transfer size validation.** The [shared download function](../../src/fleet_rlm/workspace_files/artifacts.py) requires the scanned size, cancels transfers that grow, and rejects short downloads. Chat and evaluation retain their digest checks. The local artifact and evaluation selection passed 22 tests, including the short-transfer case.
- [x] **Skip the installed Skills query for memory jobs.** [Optimizer admission](../../src/fleet_rlm/optimize_runs.py) skips one query for memory jobs, which still receive an empty Skills list. Skill and agent jobs still receive their installed Skills. The optimizer and model-build selection passed 99 tests with two isolated database cases skipped.
- [x] **Batch file lookups for cross-thread history.** [History](../../src/fleet_rlm/turn/history.py) fetches file references for the visible page in one query and groups them by run. A separate [project database regression](../../tests/test_projects_db.py) measured three queries for four turns and verified pagination, file ordering, original file IDs, and redaction. The isolated history, original-file, and binding selection passed five tests on Neon branch `br-icy-mountain-bh6aulco`. Both endpoints were verified at migration `0035_run_files`. Review the history code and project database test as a separate slice.

### Verification

- Reuse focused cases in `tests/test_agent.py`, `tests/test_chat.py`, `tests/test_concurrency_db.py`, and `tests/test_tracing.py`. Use `tests/test_model_builds.py` for optimizer admission and `tests/test_projects_db.py` for cross-thread history. The initial planning baseline passed 11 focused tests. The follow-up artifact and stream baseline passed seven focused tests in a separate run. Run `make check-backend` for the implementation and `make check` before opening a PR.
- For database cases, verify the runtime’s pooled URL and the migration’s direct URL point to the same disposable, migrated Neon branch before setting `FLEET_TEST_ISOLATED_DB=1`. [Neon connection pooling](https://neon.com/docs/connect/connection-pooling)
- On a Daytona test sandbox, exercise two turns with workspace reuse. For the stream change, use the browser to detach, reconnect, and Stop during an active run. Verify the saved answer and artifact downloads after reload. Record the revision and the local, CircleCI, and live results.
- The live two-turn test skipped because the local configuration is missing `FLEET_DAYTONA_API_KEY` and `FLEET_SUB_LLM_MODEL`. The live browser scenario remains pending.
- Final local `make check` passed with 479 backend tests passed and 57 skipped, 338 frontend tests passed, and the frontend build completed. The five isolated Neon tests ran separately. `git diff --check` passed.
