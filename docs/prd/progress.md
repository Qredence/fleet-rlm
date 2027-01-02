# Fleet-RLM backend progress

Implementation is in the `codex/fleet-rlm-root-layout` worktree, based on `502c1b44a`.

## Done

- [x] Move the Python project to the root and rename `fleet_rlm.http` to `fleet_rlm.api`. Keep `fleet_rlm.api:app`, the dependency lock, migrations, and contract snapshots.
- [x] Simplify pinned chat model selection. The measured turn went from three provider lookups and two model builds to one of each.
- [x] Rewrite `AGENTS.md` and update build, CI, packaging, and operator paths.
- [x] Pass local checks (474 backend and 338 frontend tests), 50 isolated Neon tests, and the wheel and sdist checks. Validate CircleCI configs locally.
- [x] Pass the live Chrome run on the installed wheel in Daytona `fleet-proj-1`. Pinned DeepSeek V4.1 Flash (1017) returned 3 rows and 23 total units. The answer, source file, and model pin persisted after reload. Both CSV downloads matched the stored SHA-256. Run `01a2d446-ddbf-74dc-8217-28e74202aca3`.

## Remaining

- [ ] Complete PR review and verify required CircleCI checks on the PR head before merge.
- [ ] Review workspace staging, sandbox reuse, and stream observation for further simplification in a separate pass.
