# Project release rehearsal

**Passed on 22 December 2026 (`docs/PRD/PROGRESS.md`, last at `5aa8ba1a1`). Production and external hosting were outside this run. A new run needs its own approval.**
The retired release checklist (`docs/PRD/PROGRESS.md`, last at `5aa8ba1a1`) tracked decisions. This sheet covers one synthetic staging window. Do not rerun the 144-attempt study.

Cedar moved to the efficiency backlog on 18 December. The original cost envelope below includes five turns no longer scheduled.

## Approval envelope

Allow **$3.64 expected or $12.58 conservative** with the Ashburn 2× multiplier on sandbox compute, plus image build and storage. Cap **$15 total**, including a $3 cleanup reserve. The conservative case exceeds the $12 admission limit below, so such a run would stop early. These are planning quantities, not invoices. Validate account rates, capacity, current usage, region and model access before admission. Do not purchase subscriptions or infrastructure at this checkpoint.

| Incremental resource | Expected | Conservative | Rate and basis |
| --- | ---: | ---: | --- |
| Local app and tracing | $0 | $0 | FastAPI 8000 and 8001, Vite 5173 and MLflow 5001. |
| [Daytona Linux](https://www.daytona.io/pricing) | $2.133 | $6.400 | 4 or 12 aggregate sandbox-hours including idle and cleanup. Apply 2× to CPU and memory. Assume 2 vCPU at $0.1008 each, 4 GiB at $0.0162 each and 5 billable GiB beyond 5 free at $0.000108 each per hour. The listed CPU price is $0.0504, but Linux VMs were billed at twice that. |
| [Neon Launch](https://neon.com/pricing) | $0.330 | $1.296 | 3 or 12 CU-hours at $0.106 plus 6 or 12 extra branch-hours at $0.002. |
| Neon data and history | $0.032 | $0.158 | One day at 2/1/2 or 10/5/10 GB of database, changes and objects at $0.35/$0.20/$0.023 per GB-month, using 30 days. |
| Neon transfer | $0 | $0.900 | 2 GB within 500 GB included or 10 GB entirely above allowance at $0.09/GB. |
| [DeepSeek V4.1 Flash](https://commandcode.ai/docs/resources/pricing-limits) primary | $0.744 | $2.280 | 2M/120k or 6M/400k input/output at peak $0.30/$1.20 per million. |
| Same model, children and background | $0.396 | $1.500 | 1M/80k or 4M/250k at the same rates. |
| [Jev](https://typesafe.ai/pricing) routing and memory | $0.008 | $0.042 | 200k or 1M input at $0.042/M, free output, standard endpoint. |

The primary allowance models roughly 40 turns at 50k or 150k input each. Use measured usage for all roles, including interrupted requests. No paid judge, recurring external telemetry, new domain or external application host is assumed. Reprice if any assumption fails. Check spend before each batch and every 30 minutes. Stop admissions if incurred plus outstanding and next-batch exposure could exceed $12, metering is unavailable, or isolation, billing controls or ownership cannot be verified. Enforce provider limits where available. If exposure cannot be bounded, return for a revised decision. Stop immediately for disclosure, overwrite or cache contamination. Always clean up and retain failures.

## Local deployment used in this qualification

Use `http://localhost:5173` in the in-app Browser, with the frozen frontend pointing to FastAPI on 8000 and direct secondary probes on 8001. Use isolated synthetic data, loopback only, no shared deployment flag and no public ingress. Run the application from the frozen archive without reload. Use the existing MLflow process and run make dev-frontend from the archive root. The external host instructions below only apply if separately requested. Set FLEET_STAGING_URL to http://127.0.0.1:8000 and FLEET_E2E_URL to http://localhost:5173. Use a unique experiment on the existing local MLflow server. Record image build and storage charges separately. The old study image was unavailable. External deployment remains unverified.

## Freeze and isolate

Release engineer owns the schedule, host, credentials, resource limits and cleanup. QA owns browser evidence. An independent reviewer reconciles submitted answers, source bytes, traces and costs. The release owner decides separately on production.

1. Use a fresh private directory and empty environment without developer dotenv files. Set REPO to a clean copy of the reviewed tooling, APP and FALLBACK to empty directories, EVIDENCE to a new private directory and STAGE to an absolute, mode-600 shell-compatible staging env file. In STAGE, set FLEET_STAGING_REVISION to the last serving-code change and FLEET_FALLBACK_REVISION to the change that adds migration `0022`, both as full commit hashes. Run from a trusted host. Record the tooling Git SHA and diff digest separately. Recompute the tooling fingerprint below whenever those three files change.
2. For a future external deployment only, after separate approval, assign an existing TLS hostname to the temporary host. Serve the built frontend at / and proxy /api, /healthz and /readyz without SSE buffering to loopback ports 8001 and 8002. Preserve host and scheme. Keep direct worker probes and MLflow on loopback. Restrict ingress to testers. Use distinct workspace and provider administrator tokens and FLEET_SHARED_DEPLOYMENT=true.
3. Configure an isolated Neon PostgreSQL 18 branch with pgvector, private branch-local S3 credentials, pooled runtime and direct migrator URLs. Validate matching targets, grants and synthetic data before migration. Use a dedicated Daytona v2 project with a recorded immutable image ID, region and scoped credentials. Set provider keys on the host only. Export FLEET_DATABASE_URL, FLEET_DATABASE_DIRECT_URL, FLEET_S3_BUCKET, FLEET_S3_ENDPOINT_URL, FLEET_S3_REGION, the S3 access pair, FLEET_DAYTONA_API_KEY, FLEET_DAYTONA_IMAGE, FLEET_DAYTONA_REGION and the model settings from the [environment example](../../.env.example). Also export `TAVILY_API_KEY`. Without it the app hides `web-research` and lists ten Skills. Ensure the temporary host has Bash, Git, uv, pnpm and a Playwright-compatible browser. Confirm DeepSeek V4.1 Flash for both roles, typesafe:jev-1.14.0, eleven bundled Skills, default routing, no added pins, compatible calibration and unchanged incumbent. Use the frozen worker limits 20/50/4/10000 on both workers. Record effective settings, provider snapshots and image IDs before testing.
4. Provide FLEET_STAGING_URL, FLEET_MLFLOW_TRACKING_URI=http://127.0.0.1:5001 and a unique FLEET_MLFLOW_EXPERIMENT. Keep keys out of commands, reports and browser traces. Use the [operator guide](operating-fleet-rlm.md) for provider and storage configuration.

For a separately authorized new schedule only. Use Bash with pipefail and private file permissions.

```bash
set -euo pipefail
umask 077
set -a
source "$STAGE"
set +a
mkdir -p "$APP" "$FALLBACK" "$EVIDENCE"
cd "$REPO"
git rev-parse HEAD > "$EVIDENCE/tooling-head"
git diff HEAD | shasum -a 256 > "$EVIDENCE/tooling-diff"
shasum -a 256 scripts/daytona_migration_cases.py tests/test_skills.py frontend/e2e/project-workspace.spec.ts | shasum -a 256
git archive "$FLEET_STAGING_REVISION" | tar -x -C "$APP"
git archive "$FLEET_FALLBACK_REVISION" | tar -x -C "$FALLBACK"
python_project() {
  if [[ -f "$1/pyproject.toml" ]]; then
    printf '%s\n' "$1"
  else
    test -f "$1/backend/pyproject.toml" && printf '%s\n' "$1/backend"
  fi
}
APP_PYTHON_PROJECT=$(python_project "$APP")
FALLBACK_PYTHON_PROJECT=$(python_project "$FALLBACK")
export APP_PYTHON_PROJECT FALLBACK_PYTHON_PROJECT
export UV_PYTHON="$(cat "$REPO/.python-version")"
(cd "$APP_PYTHON_PROJECT" && uv sync --locked)
(cd "$FALLBACK_PYTHON_PROJECT" && uv sync --locked)
for tree in "$APP" "$FALLBACK"; do
  (cd "$tree/frontend" && pnpm install --frozen-lockfile && pnpm build)
done
cd "$APP_PYTHON_PROJECT"
uv run --locked python --version  # Must match .python-version
uv run --locked alembic current
# After confirming isolated 0015 with synthetic standalone data and drained workers
uv run --locked alembic upgrade head
uv run --locked alembic current
```

Start MLflow once in its own terminal using the staged environment and a private empty working directory. Start each API process in its own terminal with the same exported variables and the Python project path determined above. Use the approved image and publication defaults on both. Keep staging metadata and tokens out of the web bundle.

```bash
uv run --project "$APP_PYTHON_PROJECT" --locked mlflow server --host 127.0.0.1 --port 5001 --backend-store-uri "sqlite:///$EVIDENCE/traces.db"
# In separate shells define this function and run one invocation per shell
serve_worker() {
  cd "$1"
  uv run --locked python -c 'import dspy,sys,uvicorn; dspy.configure_cache(enable_disk_cache=False, enable_memory_cache=False); uvicorn.run("fleet_rlm.api:app",host="127.0.0.1",port=int(sys.argv[1]),forwarded_allow_ips="127.0.0.1",timeout_graceful_shutdown=15)' "$2"
}
serve_worker "$APP_PYTHON_PROJECT" 8000
serve_worker "$APP_PYTHON_PROJECT" 8001
```

## Ordered qualification

1. **Operator** verifies both readiness endpoints, pre-project row survival, direct and pooled permissions and artifact caps. Run one [SDK smoke cycle](../daytona-v2-migration.md#sdk-2100-readiness-and-deletion) per event mode. Restart both workers and the driver with DAYTONA_SANDBOX_EVENTS=0 for batch waits, then unset it everywhere and restore default events. In each mode run the two scripted deadline and worker recovery cases once. Verify VM replacement and deletion, event access and no orphan. These are smoke checks, separate from the scored workflows.
2. **Operator** runs one five-repeat batch in default event mode. Each repeat contains three CSV turns (cold, warm and replaced) and one nested reconciliation. This schedules 20 roots across ten workflows. Record admission, stream, cold startup, image, VM IDs, worker ownership, run IDs and trace IDs. Require ten passes, complete usage, exact digests, raw [DONE], persisted success, startup ≤120 s and zero surviving test workers. Review warm median increases above 25% against a like-for-like deployment. Record absent comparable baselines explicitly.
3. **QA and operator** run the two-tab spec once and each [staged application drill](../daytona-v2-migration.md#verify-the-staged-application) once. Include simultaneous direct requests to both workers for one session (one admission, one conflict), a concurrent independent session, nested Stop/retry, reload, keyboard, mobile, source links, Skill installation and stale digest rejection, approved memory scope, 33-output rejection, large-file bounds, partial publication failure and retryable deletion. Compare stored objects and SQL with the previous committed hashes. Use only disposable test prefixes for fault injection. Reserve up to 15 additional roots for smoke and operator drills. No replacements.
4. **Operator** drains both workers, switches frontend and both APIs to FALLBACK, verifies standalone and project access, then restores APP and verifies unchanged project records, downloads, retained knowledge and schema. Never downgrade. A failed restoration blocks rollout.

```bash
cd "$APP_PYTHON_PROJECT"
# Step 1, once in each mode
worker_tests=tests/test_agent.py
if [[ -f tests/test_interpreter.py ]]; then worker_tests=tests/test_interpreter.py; fi
FLEET_RUN_PHASE2_LIVE=1 uv run --locked pytest -q "$worker_tests" -k 'live_daytona_enforces_worker_deadline or live_streamed_worker_failure_recovery'
cd "$REPO"
uv run --locked --project "$APP_PYTHON_PROJECT" python scripts/fleet_workflow_baseline.py --daytona-migration v2 --url "$FLEET_STAGING_URL" --repeats 5 --output-dir "$EVIDENCE/workflows"
cd "$REPO/frontend"
pnpm install --frozen-lockfile
FLEET_E2E_URL=http://localhost:5173 pnpm e2e
```

**Closeout** — A missing attempt, failed check, unexplained trace mismatch or failed cleanup leaves the gate open. Compare scheduled counts with the report independently. Retain sanitized IDs, timings, digests, review results and cost records privately for 30 days. Export before teardown. Stop test traffic, remove only inventoried test sessions and VMs, archive test projects, verify no surviving workers, revoke temporary credentials and remove disposable storage, branch and host within the budget window. Record cleanup evidence and any residual charges. Present the signed review and explicit go/no-go recommendation before any production action.
