# Operating Fleet-RLM

For installation and local startup, start with the [README](../../README.md) and [backend environment example](../../backend/.env.example). To run only the API from PyPI, see [Run the API from PyPI](#run-the-api-from-pypi).

## Run the API from PyPI

The `fleet-rlm` package contains the FastAPI backend, migrations, bundled skills, and sandbox image inputs. It doesn't include the frontend. Use Python 3.13 or 3.14, and run the commands from the directory that will hold `.env`.

```sh
uv venv && uv pip install fleet-rlm
uv run fleet-rlm init      # guided setup: write ./.env and check each service
uv run fleet-rlm sandbox   # build the Daytona image and dataset volume, then test a sandbox
uv run fleet-rlm migrate   # apply Alembic migrations through head
uv run fleet-rlm serve     # start the API on 127.0.0.1:8000
```

`init` runs four steps, and each step checks its service as soon as you answer:

1. **Database and storage.** Postgres pooled and direct URLs, plus the S3-compatible bucket for uploads and artifacts.
2. **Sandboxes.** The Daytona API key.
3. **Models.** A provider from the list, the model and sub-model, the provider key, and an optional TypeSafe key for skill routing and memory decisions.
4. **Extras.** Optional Tavily web research.

A failed check lets you edit the step, retry, or continue. Answers are saved to `.env` (owner-only) after each step, and other lines in the file are kept. Running `init` again shows a summary, so you can edit one step, recheck every service, or finish. To finish, pick any of: build the sandbox image, apply migrations, or start the API.

`sandbox` builds the image `fleet-rlm-<version>-dspy-<dspy-version>` from the packaged `Dockerfile`, lock, and skills, then records it as `FLEET_DAYTONA_IMAGE`. Rerunning `sandbox` reuses a ready image. After an upgrade, `serve` asks you to rebuild if the configured image name is from another version.

In an interactive terminal, `serve` offers to install a newer PyPI release with uv (`uv tool upgrade` for a `uv tool` install). It loads `./.env` into the environment, so keys outside the `FLEET_` prefix such as `TYPESAFE_API_KEY` reach the API; variables already set win. Set `FLEET_NO_UPDATE_CHECK=1` to skip the check. To serve a separately hosted frontend, add its origin to `FLEET_CORS_ORIGINS`. Other settings are listed in the [backend environment example](../../backend/.env.example).

## Configure providers and shared access

Open **Settings → Providers → Add provider** to register an endpoint and API key. Fleet encrypts provider keys in Postgres. Set `FLEET_CREDENTIALS_ENCRYPTION_KEY` to the same value on every worker and back it up with the database.

Fetch the provider’s models or specify a default. Under **Settings → Models → Global Workspace Models**, select the primary and sub-LLM independently. Each model uses its own provider endpoint and credentials. The composer can override the primary model for a session.

For a shared deployment, serve Fleet over HTTPS and set `FLEET_SHARED_DEPLOYMENT=true`, `FLEET_API_BEARER_TOKEN` for workspace access, and a different `FLEET_PROVIDER_ADMIN_TOKEN` for provider administration. Fleet validates the two tokens before startup connects to Postgres. Provider administration also needs the separate token on loopback installations that set a workspace token. Enter the administrator token in **Settings → General**. Keep unauthenticated development servers on loopback.

Preserve the public host and scheme in the reverse proxy. Set Uvicorn’s `--forwarded-allow-ips` to the trusted ingress peers and keep `--timeout-graceful-shutdown 15` to bound request draining before active optimization jobs are cleaned up.

Model selection, RLM and history budgets, and the Python cell timeout are editable in **Settings**. Use environment variables for the Daytona image, region and lifecycle, storage, model gateway, MLflow, and worker concurrency. To run Daytona v2 outside `make dev-backend`, unset `DAYTONA_V2_API_URL`.

Chat accepts request bodies up to 1 MiB by default. For large inline prompts, set `FLEET_CHAT_MAX_BODY_BYTES=3145728` in `backend/.env` and restart with `make dev-backend`. This raises the chat request limit to 3 MiB, measured in bytes of JSON. Open large messages from chat to page through their text in Workspace.

Fleet automatically saves large inline documents in the session's object storage and lists them in Workspace. On the next turn, Fleet also saves qualifying documents from older completed turns in an existing session. Daytona restores the files even if the original turn is outside recent model history or the sandbox has been replaced. The agent can also find and read earlier completed answers from the same session. Those answers are staged in temporary Daytona files on demand.

## Use a ChatGPT plan locally

On a single-user installation, set `FLEET_CHATGPT_PLAN_ENABLED=true` and restart the backend on `127.0.0.1:8000`. In the local frontend, use **Settings → Providers → Continue with ChatGPT**, approve access, and return to Settings after the callback. Use the provider administrator token if the installation has bearer authentication.

Choose an available model in the composer or set primary and sub-model defaults under **Settings → Models → Local ChatGPT Plan Models**. Plan access applies to interactive chat and delegated workspace actions. Optimization jobs and decision models use their configured providers. [Eligible plans and usage limits](https://developers.openai.com/siwc/token-sharing-open-source)

Use **Manage usage** to check plan allowance and **Sign out** to clear local tokens. Disconnect Fleet from ChatGPT settings if revocation cannot be confirmed. Disable the feature on shared deployments and restart the backend after changing the flag.

## Build and roll out the sandbox image

Use the Daytona CLI for the target project. Set `FLEET_DAYTONA_REGION` to the deployment region and archive a committed revision from the repository root.

```bash
revision=$(git rev-parse HEAD)
context=$(mktemp -d)/fleet-daytona-context.tar
make daytona-image-context REV="$revision" OUT="$context"
printf '%s\n' '{"cpu_arch":"amd64"}' | daytona image build "fleet-rlm-$(git rev-parse --short=12 "$revision")" \
  --region "$FLEET_DAYTONA_REGION" --dockerfile backend/snapshot/Dockerfile \
  --context "$context" --file - --yes
```

When updating sandbox dependencies, edit `backend/snapshot/requirements.in` and refresh the Linux amd64 Python 3.13 lock. The image removes pip and sets `UV_SYSTEM_PYTHON=1`, so sandbox code installs packages only with `uv pip install`.

```bash
uv pip compile backend/snapshot/requirements.in --python-version 3.13 \
  --python-platform x86_64-unknown-linux-gnu --generate-hashes \
  --only-binary :all: -o backend/snapshot/requirements.lock
```

Record the source revision, image ID, region, and architecture. Set the ready `img_…` ID as `FLEET_DAYTONA_IMAGE` in staging and verify a fresh session. Check `daytona org limits` and the current sandbox inventory against expected concurrent cold sessions across workers. Reduce `FLEET_MAX_CONCURRENT_TURNS_PER_WORKER` if capacity is tight. Existing workspaces whose guest DSPy version mismatches the host are automatically deleted and replaced on reuse (`StaleImageError`); other workspaces age out under the configured lifecycle. Follow the [Daytona v2 staging and rollout checks](../daytona-v2-migration.md) to promote the tested backend and image together.

## Limit artifact publication

Artifact discovery visits at most 10,000 entries and hashes at most 2 GiB
before transfer, within the existing scan deadline. Directories, skipped
entries, and unchanged files still cost scan work. Override the positive
integer budgets with `FLEET_ARTIFACT_SCAN_MAX_ENTRIES` and
`FLEET_ARTIFACT_SCAN_MAX_BYTES`. Scans also stop at 64 nested directories.
The same discovery settings apply to chat and Daytona-based offline
evaluation. A failed scan does not publish a partial batch.

Chat and Daytona evaluation enforce these publication defaults per turn.

| Worker setting | Default |
| --- | ---: |
| `FLEET_ARTIFACT_MAX_FILES` | 32 |
| `FLEET_ARTIFACT_MAX_FILE_BYTES` | 67,108,864 (64 MiB) |
| `FLEET_ARTIFACT_MAX_TOTAL_BYTES` | 134,217,728 (128 MiB) |

Audit existing overrides on every worker before rollout. An explicit zero
disables that limit. For larger exports, raise the affected limits together,
check storage and concurrency headroom, and restart all workers.
Only new or changed artifacts count. Fleet checks the publication batch before
downloading it from Daytona. A limit violation fails publication instead of
silently publishing a partial batch. Already published files stay accessible,
even if they exceed the new limits.

On rejection, check the reported limit and retry with fewer or smaller outputs.
Generation and scanning can still consume resources before rejection.
The offline verifier counts the entire eligible batch, then skips files over
2 MiB for in-memory grading. Keep required verification artifacts below that
cap. Increasing publication limits alone does not increase the verifier cap.

## Enable MLflow tracing

For local tracing, run `make mlflow` with Docker and set `FLEET_MLFLOW_TRACKING_URI=http://127.0.0.1:5001`. Find a chat trace by `fleet.run_id` or the MLflow session ID. API optimization jobs use the `<chat-experiment>-optimization` experiment. [Trace capture policy](../architecture.md#tracing)

## Run offline optimization

Use an isolated Neon branch for historical RLM runs and procedure-memory evaluations. File datasets need no database URL. If supplied, database arguments still undergo primary endpoint checks.

```bash
cd backend
uv run python -m fleet_rlm.optimize --target rlm --database-url "$NEON_BRANCH_URL"
uv run python -m fleet_rlm.optimize --target skills --dataset skills.jsonl
uv run python -m fleet_rlm.optimize --target memory --dataset memory.jsonl
```

Chat serving ignores local `FLEET_SKILL_SELECTOR_PATH` and `FLEET_MEMORY_GATE_PATH` files because they lack verified provider provenance. To serve a ReAnchor-calibrated **Skill Selector** or **MemoryGate**, promote the completed run in **Optimization**; promotion pins both the registered provider and exact non-floating decision model snapshot. For offline CLI or acceptance checks with local artifacts, pin the same exact TypeSafe Jev snapshot in `FLEET_DECISION_MODEL`. See the [evaluation guide](../evaluation.md).

To calibrate skill selection, upload a labeled JSONL file under **Optimization → Datasets** and run it with **Skill Selector (ReAnchor)**. Keep whole lineages within a single split. The existing `expected_skill` and `secondary_skills` labels describe the required set. Add optional `workspace_files` entries with `path` and `kind` (`input` or `artifact`), `pinned_skills`, and `forbidden_skills`. Install the [parcel fixture](../../backend/eval_datasets/skill_candidates/parcel-threshold-demo-1203/SKILL.md) in the evaluation host's isolated `FLEET_SKILLS_DIR` before uploading the [implicit routing dataset](../../backend/eval_datasets/skill_routing_implicit.jsonl). Review required-skill recall, turns with extra activations, and explicit exclusions under **Runs**.

Compare a candidate against the incumbent on the frozen holdout with the same Jev snapshot. Supply `--calibration` with a saved version 2 artifact when qualifying fitted thresholds. The command exits unsuccessfully if the candidate misses the recall, extra-activation, or exclusion gate.

```bash
cd backend
FLEET_DECISION_MODEL=typesafe:jev-1.14.0 uv run --locked --env-file .env \
  python ../scripts/diagnostics/skill_routing_acceptance.py --incumbent 57eb08464 \
  --repeats 3 --output "${FLEET_EVAL_OUTPUT:-../.fleet-evidence}/skill-routing"
```

## Evaluate skill revision

In **Optimization → New Run**, choose **Skill revision evaluation** and select a registered
provider and model. The run checks automatic routing, reads the generated `SKILL.md` from
Daytona, and checks its behavior on a matching chart and a chart whose bars are swapped.
Review the artifact, observed values, and label-only control under **Runs**. The report
distinguishes a failed check from an inconclusive control or a worker error.

## Configure the Neon smoke workflow

The [CircleCI workflow](../../.circleci/continue-config.yml) uses the `neon-ci` context. Restrict the context to the Fleet-RLM project, require config and checkout from the canonical repository’s `main`, and allow only push and manual runs without SSH. Public PR checks run without this context.

Give a dedicated Postgres 18 CI project an empty parent with the `neondb` database and `neondb_owner` role. Configure these values in the context.

| Name | Use |
| --- | --- |
| `NEON_CI_PROJECT_ID` | Dedicated CI project ID |
| `NEON_CI_PARENT_BRANCH_ID` | Clean parent branch ID |
| `NEON_CI_API_KEY` | Project-scoped context secret |

A run migrates and tests a disposable branch, then deletes it in teardown. A one-hour expiration covers interruptions. To run manually, select **Trigger Pipeline** in CircleCI, choose the **build-and-test** pipeline, and select `main` for both the config and checkout branches.

## Share installed skills across workers

Open a generated `SKILL.md` in the Artifacts preview and choose **Install skill**. Fleet stores the exact `SKILL.md` text and its SHA-256 in the `installed_skills` table, so every worker on the same Neon branch lists, previews, and pins the same bytes. A retry with identical content succeeds. Different content under an existing name, or a bundled skill name or alias, returns 409 and leaves the stored definition unchanged. Offline optimization workers receive a snapshot of the installed skills, and completed jobs record each skill's revision under `installed_skill_revisions`.

Releases before migration `0015_installed_skills` wrote installs to `FLEET_SKILLS_DIR/.installed`, which workers no longer read. After `uv run alembic upgrade head`, import those files from `backend/` on the host that holds them:

```sh
uv run fleet-rlm import-installed-skills
```

The command reads the files in name order and never changes them. It reports each file as `imported`, `unchanged` (already stored with the same bytes), `conflicts` (a bundled name or alias, or a stored skill with different content), or `invalid`, and exits with status 1 when any file needs attention. Rerun it safely after fixing a file. Remove the directory once the report shows nothing left to import.

## Test project publication

Use an isolated PostgreSQL 18 database and a private test bucket. Drain workers before migrating. From `backend/`, run `uv run alembic upgrade head` through `0021_project_direct_edits`, then confirm with `uv run alembic current`. Use direct connections for migrations and pooled runtime connections. Keep the bucket and database on the same test branch.

1. Create a project with `POST /api/projects` and a JSON `name`. Pass its `project_id` to `POST /api/sessions`. Omit it for a standalone session. Filter sessions by either `project_id` or `standalone=true`. Membership is permanent.
2. Upload to `POST /api/sessions/{id}/files`. Keep the returned file ID, SHA-256 and opaque `version`. A replacement can keep the same ID and digest while changing the version.
3. Send this body to `POST /api/projects/{id}/files` with real values. Use a fresh UUID for each new intent. Supply the current head ID to replace a path. Explicit null creates only.

```json
{
  "request_id": "<uuid>",
  "path": "sources/rows.csv",
  "expected_file_id": null,
  "source": {
    "kind": "file",
    "session_id": "<uuid>",
    "file_id": "<uuid>",
    "sha256": "<hex>",
    "version": "<opaque version>"
  }
}
```

Use one filename under `sources/`, `results/` or `notes/`. The save limit is 256 MiB per object. For a reviewed answer use `notes/<name>` and a source containing `kind: "answer"`, `session_id`, `run_id` and the SHA-256 of the completed root answer encoded as UTF-8. Inline messages are ineligible.

4. List heads with `GET /api/projects/{id}/files`. Keep the returned `revision` on subsequent pages with `offset` and `limit` (default 20, maximum 100). Supply an exact `path` for newest-first history. Read verified bytes with `GET /api/projects/{id}/files/{file_id}`. Delete the source session and compare the download again. An unknown dependency list gives no freshness guarantee.
5. Open a second thread without selecting files. Ask for the total and the currency from the first thread. Check Activity for a verified project file and follow the citation. Replace the source, confirm the prior result becomes stale and recompute. In Context approve a procedure. Delete its source thread and verify shared knowledge and files remain available while the exchange disappears. Search a separate project for the same terms to check isolation.
6. Reload the answer. Follow Sources to the exact file revision, sibling exchange and supplied memory. Compare Activity with the stored transcript. Count model rows once per ID and separate roles. Count Python submissions once. For long traces follow `next_offset` with `?offset=N` on the same run trace endpoint. Exclude the omitted placeholder from span totals. A reused file still counts as a tool call. See the [Cedar comparison](../PRD/PROJECT-CONTEXT-EVALUATION.md).
7. On a project turn that declares a newly staged artifact, confirm `GET /api/projects/{id}/threads/{session_id}/results` lists the deliverable and auto-publishes it under `results/`. If publication is interrupted, call `POST /api/projects/{id}/threads/{session_id}/results/{item_id}/retry` to publish from the retained snapshot without invoking the model. Retrying a deliverable whose path head was replaced by a direct edit returns `409`.
8. Direct edits accept multipart uploads up to 20 MiB (plus 128 KiB request overhead for multipart framing; files over 20 MiB return `413`):
   - `PUT /api/sessions/{id}/files/{path}` takes `file` and `expected_sha256` (64 lowercase hex characters), preserves `kind`, clears `origin_run_id`, and rejects running turns, active upload leases, stale digests (`409`), missing paths (`404`), `SKILL.md` artifacts, and inline messages (`422`).
   - `POST /api/projects/{id}/files/{file_id}/versions` takes `file` and `request_id`, appends a new immutable revision of the head at that path with `source_kind="edit"`, `source_session_id=None`, and `source_file_id` set to the prior `ProjectFile.id`. Edits under `sources/` record `dependency_ids=[]` (`freshness="source"`); edits under `notes/` or `results/` record `dependency_ids=None` (`freshness="unknown"`).
9. To rename or archive, send `expected_revision` and `name` or `archive: true` to `PATCH /api/projects/{id}`. Active roots, uploads and staging receipts block archive. Archived versions remain readable.

### Recover a save

After a disconnect or 503, repeat the same body and request ID. A new commit returns 201, a committed replay 200 and a pending transfer 202 with `Retry-After`. A 410 means the save was abandoned and can never commit, so send the same body with a new request ID. A 412 means another save moved the path's head: refresh it, review the conflict, then choose a new request ID. Any other 409 names its cause, such as a changed source or an archived project. The session draft remains available unless deleted.

Run `uv run fleet-rlm cleanup-project-files --limit 20` periodically from the host. Transfers have a four-minute deadline and reservations expire after five minutes. Each pass claims up to the limit before deleting abandoned objects outside SQL. Retained receipts become eligible again after one hour to catch failed deletes and late copies. A receipt is retired only after its final delete succeeds, so a pass that stops early is retried after a ten-minute lease. Investigate nonzero exits. Keep cleanup running during rollback.

For rollback, restart all workers on a build compatible with the installed schema revision. Retain the tables and bucket. Never downgrade across saved project data. Before wider use, verify hosted copy, readback and cleanup, and set a retention budget.

## Rehearse Neon roles

Use a disposable schema-only child of protected `main`. The migrator owns the Fleet schema and uses the direct endpoint. The runtime uses the pooled endpoint with table and sequence DML privileges, plus read-only access to migration metadata. With the Neon CLI authenticated to the Fleet project, run from the repository root:

```sh
(cd backend && PGSSLROOTCERT=/etc/ssl/cert.pem uv run --locked python ../scripts/neon/rehearse_roles.py)
```

The [rehearsal runner](../../scripts/neon/rehearse_roles.py) creates a 24-hour child, verifies branch metadata, both endpoint types and SQL identities, then runs [the provisioning transaction](../../scripts/neon/fleet_roles.sql), Alembic, permission probes and the contention test. Use your system CA bundle path if it differs. To rerun through existing loopback forwards, pass the child's ID and set `REHEARSAL_DIRECT_PORT=15433` and `REHEARSAL_POOL_PORT=15432`. A rerun reuses the provisioned credentials. A schema-only child has no revision row, so the runner records Alembic head and skips the migration and row-survival checks; it still exercises permissions and root contention. Expect six `42501` results and `1 passed`, which is not migration evidence. Production `main` uses `app_runtime` for the pooled URL and `app_migrator` for the direct URL. Capacity, latency and throughput remain unmeasured.

## Open operational checks

- Verify production rollout and warm latency: repeat the [release gates](../daytona-v2-migration.md#release-gates) on a pinned hosted build with separate admission and stream timings, resolve the decision-model check, investigate replacement latency, and record the authorized production smoke and rollback assessment.
- Canonical Neon dataset storage: new uploads use Neon. With separate approval, migrate both legacy datasets, verify identity, bytes, rows and evaluation, then retire Volume support after the rollback window.
- Pending live acceptance on the staged build: two workers contending for a session, retry after interrupted artifact publication, replay of the committed result after VM replacement, and optimizer ownership loss against the staging database. Record the deployed revision, case IDs, repeats and outcomes.
- Real-model dispatch: run the workflow and verify the two downloaded artifacts and the model-call budget.
- Binary-derived tool output: a NUL character once made PostgreSQL reject the `runs.ui_parts` update, leaving the run `running` and its VM needing manual cleanup. Verify finalization, terminal run state, automatic VM cleanup and page attribution with binary-derived output.
- Reduce implementation size further: review duplication between optimizer result records, MLflow reporting and worker publication while keeping independent validation at the API, worker and storage boundaries.

## Resume interrupted session deletion

`DELETE /api/sessions/{id}` marks the session deleting before it removes the Daytona sandbox and the session's objects. If a provider fails, the session stays marked and the request returns 503. To finish marked sessions without waiting for a client retry, run from `backend/`:

```sh
uv run fleet-rlm resume-session-deletes --limit 20
```

Each pass attempts at most `--limit` marked sessions, oldest first, in the same order as the API: sandbox, discarded uploads, session objects, then the row. It holds no transaction during provider calls. The JSON report lists `completed` and `failed` sessions and the number `deferred` to a later pass, and the command exits with status 1 when any session failed. A failed session keeps its row and files and is retried on the next pass. Overlapping passes and API retries are safe because each step is idempotent and only touches that session's resources.

## Replay project actions offline

From the repository root, use the existing local MLflow server on port 5001 with the two [Cedar traces](../PRD/PROJECT-CONTEXT-EVALUATION.md). Replay reads recorded spans without executing their Python or contacting a model.

```sh
uv run --locked --project backend python scripts/diagnostics/project_replay.py
uv run --locked --project backend python scripts/diagnostics/project_cases.py --case noisy
uv run --locked --project backend python scripts/diagnostics/project_cases.py
```

The second command prints only the fixture setup. Publish each pair in order using the project file endpoint, replacing the path head when applicable. Supply only the specified memories. Use a fresh project per arm with no completed sibling answers, selected context or pins. The third command prints private reference values. Keep those out of the model inputs.

For offline review, supply `project_cases.py --review reviews.jsonl`. Each row includes `case`, observed values for the reference fields (null means no unit or incomparable currencies), booleans `fresh_calculation`, `supported_attribution`, `complete`, and an array `unsupported_claims`. For recheck include `independent_recheck`. Inspect the actual source revisions, computation and answer. For Cedar record `calls`, `actions`, `input_tokens`, `decisions`, `python_errors`, `unnecessary_reopens` and `recovery_calls`. Keep justified verification separate from repeated discovery.

Inspect `fleet.history.N` on the active RLM span for history sizes and retained and discarded iteration labels before action N. Each task starts with fresh Python history. Match model calls to predictor spans and count individual completed project tool calls inside each Python action.

Live execution needs separate budget approval. Use isolated Neon, private storage and Daytona. For the Decision comparison use `scripts/diagnostics/skill_routing_acceptance.py` with `--dataset backend/eval_datasets/project_routing.jsonl` from the root, a compatible incumbent ref, exact Decision snapshot and matching calibration. Include the existing policy restriction tests. Retain the general routing suite as a separate regression gate.

## Qualify project reuse

Use `backend/` for the following commands. They only write schedules. The default
pilot still contains 24 attempts. Choose a new output file for every invocation.

```sh
uv run --locked python ../scripts/project_reuse_cases.py --study --output /tmp/study.json
uv run --locked python ../scripts/project_reuse_cases.py --smoke --output /tmp/smoke.json
uv run --locked python ../scripts/project_reuse_cases.py --method balance data-analysis --output /tmp/method.json
uv run --locked pytest tests/test_skill_workflow_fixtures.py -k project
```

The study pairs 72 manual and 72 shared attempts across twelve families. Each has
three tasks and two repeats. A attaches current files to the thread through the API.
B publishes ordered versions and starts a clean thread. Both arms include the same
current distractors. Never send the expected answer or review fields to the model.
Keep Linden and Juniper separate. The smoke pair is unscored. The optional method
pair uses the changed inputs of one family with Skills disabled in B and one reviewed
bundled Skill pinned in C. Verify its digest before interpreting the result.

For an approved live run, repeat the selected schedule command with `--live` and
a fresh output path against the same frozen inputs. Use an isolated environment.
The runner keeps sessions and projects for review by default. Use `--no-keep`
to delete sessions and archive projects when review is unnecessary. Review source versions, Python work and artifacts
independently. A missing-original case requires catalog evidence in B and a supported
refusal. Treat missing billed VM seconds as unknown. Report bootstrap intervals over
families only for a complete metered schedule. Require 65/72 supported shared answers,
no net loss, no blocking failure, disclosure or overwrite, zero shared reuploads and
at least 50% fewer manual file actions. Keep original setup separate.

### Pilot and routing checks

From the repository root, prepare a schedule and inspect the selector without inference. Use fresh output paths. The selector reads backend settings and requires an exact Decision model and the expected eligible catalog.

```sh
uv run --locked --project backend python scripts/project_reuse_cases.py --output /tmp/fleet-schedule.json
cd backend
FLEET_DECISION_MODEL=typesafe:jev-1.14.0 uv run --locked python ../scripts/diagnostics/skill_routing_acceptance.py --dry-run --incumbent dd6f9a9b7 --dataset eval_datasets/project_routing.jsonl --repeats 1 --output /tmp/fleet-routing
```

Check the [protocol and ceilings](../PRD/PROJECT-CONTEXT-EVALUATION.md#separate-spending-decisions). After separate approval, run on an isolated Neon branch, private bucket and dedicated Daytona environment. Use a detached worktree of the frozen commit with a separate env file, so no development `.env` fills unset values. For historical builds that gate projects, including `dd6f9a9b7`, set `FLEET_PROJECTS_ENABLED=true` in that build’s env file. Create a Neon child branch with the CLI and a storage credential scoped to it, without `neon link` or `neon checkout`. Use a dedicated Daytona v2 project with its own image, key and project budget. Confirm the exact server checkout, model snapshots, reasoning effort, Skill digests, calibration, program state and MLflow URI against the experiment record. Disable DSPy caches in the serving process before starting the API. For example, from `backend/` with the isolated environment configured, run `uv run --locked python -c 'import dspy, uvicorn; dspy.configure_cache(enable_disk_cache=False, enable_memory_cache=False); uvicorn.run("fleet_rlm.api:app", host="127.0.0.1", port=8000)'`. Do not reuse a development worker with auto-reload. Use the browser for the diagnostic prompts and review all trace pages before authorizing the pilot.

For the approved product study use `uv run --locked python ../scripts/project_reuse_cases.py --live --keep --url http://127.0.0.1:8000 --output /tmp/fleet-live.json` from `backend/`. Record the original user attachment once per family separately from fixture replication. All 24 follow-ups use distinct projects. Check the returned project ID on every thread. Arm A attaches the file only to the current thread. Arm B publishes it during setup and starts an empty follow-up thread. Each has a fresh copy of the published source to prevent learning from earlier attempts. The schedule alternates arm order. Keep the raw report and classify outstanding rows. Never rerun a failed attempt to fill the schedule.

Live runs are unattended. They require a dedicated MLflow experiment. Before the first attempt the runner compares the server's Daytona image and experiment with its own settings and records the server settings. Incorrect answers, artifacts and evidence, confirmed terminal model parse failures, turns that end cleanly without a submission and unproven reuse are recorded and the run continues. The run stops on a service failure, evidence from another project or a manual opening of project files, a changed project file during the turn, a cached model call, or a missing trace, metering, prompt or Skill digest. `--limit N` starts at most N scheduled attempts. `--resume REPORT` continues the remaining scheduled rows of the same program into a new output file and records an interrupted attempt as an execution failure. Fix only the environment before resuming. A disclosure, overwrite or cache halt fails qualification, cannot be resumed and is never scored. Record first calculation action, time to calculation, repeated calculations, transferred bytes and billed sandbox seconds when available.

Review afterwards. An independent reviewer inspects each saved answer, Python calculation, source identity and trace, and compares the input and result independently. A verified open alone cannot prove support. Add one JSONL annotation per `awaiting_review` row only, with its `run_id`, boolean `supported` and list `unsupported_claims`. Run `uv run --locked python ../scripts/project_reuse_cases.py --review /tmp/fleet-live.json /tmp/fleet-reviews.jsonl --output /tmp/fleet-reviewed.json`. A supported answer from an ineligible attempt remains unverified. Incorrect answers, execution failures, missing evidence, unsupported answers and skipped attempts all remain in the scheduled denominator. Withhold comparative conclusions for incomplete runs or any recorded halt. Missing telemetry voids interval estimates. It also withholds a comparative conclusion unless that conclusion still holds with every unmetered attempt scored as a success for its own arm. Record any such exception with the result. After exporting evidence, release test sandboxes, remove only the test threads and dispose of the isolated branch and bucket under the agreed retention policy.

Run `pnpm e2e` in `frontend/` against the isolated stack for replacement, draft recovery and deletion. Check reload, Stop, knowledge scope, source links and stale recomputation separately. Follow the [Daytona release gates](../daytona-v2-migration.md#release-gates) for cold, warm and replaced VMs with events enabled and disabled. Preserve receipts and objects during rollback as described under Recover a save.
