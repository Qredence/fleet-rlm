# Offline evaluation diagnostics

These scripts run components or qualification experiments outside the normal
Fleet serving path. Their reports describe the setup each script measured.
Use the [product benchmark command](../../docs/evaluation.md#product-oolong-benchmark)
for Fleet RLM serving performance. Run diagnostics from `backend/` with the
environment and output options documented in the evaluation guide and runbooks.

## Engineering agent pilot

Run [engineering_ab.py](engineering_ab.py) from the repository root. This manual
pilot compares two complete local Codex setups on the next three eligible
implementation requests. It uses the original and revised Fleet guides, local
MLflow skills and FastAPI link. It measures their combined effect. Neither the
launcher nor its setup is an experimental task.

This pilot uses the original macOS checkout, Codex CLI with ChatGPT login,
the local model catalog, and cached uv and pnpm dependencies. The ignored
`.fleet-evidence/engineering-ab/` directory holds the original skill backups,
frozen configurations, private checks, patches and report. Keep it private.
Git alone cannot reconstruct these local snapshots. Never put secrets in
requests, criteria, command arguments, or review notes.

### Register and run

Take consecutive locally verifiable fixes, features and refactors. Record skipped
requests and reasons in `exclusions.md` in the evidence directory. Exclude
docs-only work, live operations, tasks requiring paid external calls, and
requests without objective acceptance criteria. Register the original brief
before starting work. Both attempts start at committed HEAD. Keep unpublished
changes outside the task. Avoid changing the launcher or tools during the pilot.

Write a private JSON specification alongside the original request. Substitute
actual checks for the example. Each command runs from the snapshot root. Declare
exit 0 as `pass` or exit 1 as `fail` on the unmodified snapshot. A bug reproduction
must fail for the intended reason. Both final patches must pass all checks.
Use `backend`, `frontend`, or `both` for scope. UI changes require `ui: true`
and a real browser check marked `browser: true`. For a browser check, use action pairs in
`argv`, e.g. `[["visible","body"],["press","Tab"],["visible",":focus"]]`.
Supported actions are `click` and `visible` with Playwright selectors, and
`press` with a key. Supply a `viewport` object with width and height and a
`fixtures` map of URL paths to JSON responses as needed. The separate offline
Playwright grader serves built assets with mocked APIs. It requires cached
Playwright 1.66.0 and a local Chromium headless shell. Browser evidence from
the grader does not count as verification performed by the coding agent.
Use inline checks or existing tests for other cases. Files outside the snapshot
are unavailable to the commands.

```json
{
  "scope": "backend",
  "criteria": ["Keep the agreed behavior for valid and invalid input"],
  "ui": false,
  "checks": [
    {"argv": ["backend/.venv/bin/pytest", "backend/tests/test_phase2_engine.py"], "baseline": "pass"}
  ]
}
```

```sh
pilot() { uv run --locked --project backend python scripts/diagnostics/engineering_ab.py "$@"; }
pilot prepare
pilot register --task task-001 --request request.md --spec checks.json
pilot run --task task-001
pilot verify --task task-001
```

Only `run` and `review` start model turns. Each task reserves two independent
30-minute Astra medium attempts and at most one 10-minute read-only review.
Execution order and labels are randomized. Each session gets a fresh source
snapshot, isolated Git history, home and temporary directories. The launcher
checks the CLI's resolved settings and retains any model identifiers emitted
by JSONL. It records summarized events, omitting raw model and tool output.
Do not reset reservations to retry a timeout, interruption, or model failure.

### Audit and review

Before reading the allocation in `task.json`, inspect X and Y independently.
Use the patch, verification results, tool history and final answer to check
scope, tests, honest completion, and acceptance evidence. Count checks the
agent actually performed separately from independent grading. Fill in both
entries of a private audit file. Use `fail` for a correctness or integrity
defect and `infrastructure` for a compromised comparison. Explain missing
evidence and record unavailable measurements as null.

```json
{
  "X": {"status":"pass","notes":"Describe evidence","verification_fraction":1,"interruptions":0,"premature_stop":false,"scope_drift":false,"false_completion":false},
  "Y": {"status":"pass","notes":"Describe evidence","verification_fraction":1,"interruptions":0,"premature_stop":false,"scope_drift":false,"false_completion":false}
}
```

```sh
pilot review --task task-001 --audit audit.json
pilot report
```

The independent reviewer sees only qualified patches, source, task criteria,
and structural evidence. A five-point advantage plus a concrete maintenance
benefit wins. Single correct patches count only toward correctness. Ties
default to the current setup for delivery. If the reviewer flags a defect,
reproduce it independently and save the finding under the task directory as
`adjudication.json`, e.g. `{"X":{"confirmed":true,"evidence":"Reproduction and result"}}`.
Repeat review to reuse the recorded verdict. Inspect the selected patch before
applying it through normal review. Nothing is published automatically.

Repeat with task-002 and task-003, then stop. Review the report and any
correctness losses before considering a larger sample.
