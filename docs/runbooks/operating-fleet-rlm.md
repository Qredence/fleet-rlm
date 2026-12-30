# Operating Fleet-RLM

For installation and local startup, start with the [README](../../README.md) and [backend environment example](../../backend/.env.example). To run Fleet from PyPI, see [Run Fleet from PyPI](#run-fleet-from-pypi).

## Run Fleet from PyPI

The `fleet-rlm` package contains the FastAPI backend, the web app, migrations, bundled skills, and sandbox image inputs. Versions up to 0.16.0 don't include the web app. It runs on Python 3.14. Pass `--python 3.14`, and uv downloads it if needed. Without it, uv may use an older Python and install an old Fleet release. Run the commands from the directory that will hold `.env`.

```sh
uv tool install --python 3.14 fleet-rlm
fleet-rlm init      # guided setup: write ./.env and check each service
fleet-rlm sandbox   # build the Daytona image, then test a sandbox
fleet-rlm migrate   # apply Alembic migrations through head
fleet-rlm serve     # start Fleet, then open http://127.0.0.1:8000
```

To upgrade, back up the database and read the [changelog](../../CHANGELOG.md). Stop Fleet, run `uv tool upgrade fleet-rlm`, then `sandbox`, `migrate` and `serve` again. Note that migration `0030_project_only_sessions` permanently deletes standalone sessions (`project_id IS NULL`) and legacy `session`/`global`-scoped fact memories; snapshot Neon and drain older workers before running `fleet-rlm migrate`.

To install into a virtual environment instead, run `uv venv --python 3.14 && uv pip install fleet-rlm` and start each command with `uv run`.

`init` runs four steps, and each step checks its service as soon as you answer:

1. **Database and storage.** Postgres pooled and direct URLs, plus the S3-compatible bucket for uploads and artifacts.
2. **Sandboxes.** The Daytona API key.
3. **Models.** A provider from the list, the model and sub-model, the provider key, and an optional TypeSafe key for skill routing and memory decisions.
4. **Extras.** Optional Tavily web research.

A failed check lets you edit the step, retry, or continue. Answers are saved to `.env` (owner-only) after each step, and other lines in the file are kept. Running `init` again shows a summary, so you can edit one step, recheck every service, or finish. To finish, pick any of: build the sandbox image, apply migrations, or start Fleet.

`sandbox` builds the image `fleet-rlm-<version>-dspy-<dspy-version>-py314` from the packaged `Dockerfile`, lock, and skills, then records it as `FLEET_DAYTONA_IMAGE`. Rerunning `sandbox` reuses a ready image. After an upgrade, `serve` asks you to rebuild if the configured image name is from another version.

In an interactive terminal, `serve` offers to install a newer PyPI release with uv (`uv tool upgrade` for a `uv tool` install). It loads `./.env` into the environment, so keys outside the `FLEET_` prefix such as `TYPESAFE_API_KEY` reach the API; variables already set win. Set `FLEET_NO_UPDATE_CHECK=1` to skip the check. The API and the web app share one address, and Fleet accepts no requests from pages on another one. Other settings are listed in the [backend environment example](../../backend/.env.example).

## Configure providers and shared access

Open **Settings → Providers → Add provider** to register an endpoint and API key. Fleet encrypts explicit provider keys in Postgres. Set `FLEET_CREDENTIALS_ENCRYPTION_KEY` to the same value on every worker and back it up with the database.

For **Neon AI Gateway**, set `NEON_AI_GATEWAY_BASE_URL` and `NEON_AI_GATEWAY_TOKEN` (or `FLEET_NEON_AI_GATEWAY_*`) in `.env`. Use HTTPS. HTTP is allowed only on loopback.

Saved provider selections take precedence for chat, sub-LLM and decision models. To use the current branch, select a provider with `branch_env` credentials or reset the role to its environment default. For environment defaults, chat and sub-LLM use the gateway when both `FLEET_LLM_API_KEY` and `FLEET_LLM_BASE_URL` are empty or unset. Decisions use the gateway unless `TYPESAFE_API_KEY` is set to a nonempty value.

New Neon providers default to `branch_env`. The worker reads the host and token from its environment, rejects request overrides and needs no `FLEET_CREDENTIALS_ENCRYPTION_KEY`. Explicit Neon providers require a URL and encrypted token. Forks copy these credentials. To remove the token, switch to branch environment credentials or delete the provider. Fleet omits billing recovery links that contain credentials.

Fetch the provider’s models or specify a default. Under **Settings → Models → Global Workspace Models**, select the primary and sub-LLM independently. Each model uses its own provider endpoint and credentials. The composer can override the primary model for a thread. Changing the workspace default preserves a thread's selected model as long as its route still supports it. If Neon AI Gateway routes have to be rediscovered and the catalog is temporarily unavailable, retry the turn after the gateway is reachable.

For a shared deployment using legacy bearer tokens, serve Fleet over HTTPS and set `FLEET_SHARED_DEPLOYMENT=true`, `FLEET_API_BEARER_TOKEN` for workspace access, and a different `FLEET_PROVIDER_ADMIN_TOKEN` for workspace administration (providers, global settings mutations, optimization, global Skills, and global memories). Fleet validates the two tokens before startup connects to Postgres. On non-shared loopback bearer deployments, `FLEET_PROVIDER_ADMIN_TOKEN` is optional (setting it gates workspace administration behind the separate token; leaving it unset grants workspace admin access to `FLEET_API_BEARER_TOKEN` for direct loopback callers only). Remote callers always need the administrator token for workspace administration. Enter the administrator token in **Settings → General**. For multi-user deployments, configure **Neon Auth** instead (see [Roll out Neon Auth and multi-user isolation](#roll-out-neon-auth-and-multi-user-isolation)). Keep unauthenticated development servers on loopback.

Preserve the public host and scheme in the reverse proxy. Set Uvicorn’s `--proxy-headers --forwarded-allow-ips <ingress-cidr>` to the trusted ingress peers (Fleet never trusts raw `X-Forwarded-Proto` headers inside `WorkspaceAccess`) and keep `--timeout-graceful-shutdown 15` to bound request draining before active optimization jobs are cleaned up.

Model selection, RLM and history budgets, and the Python cell timeout are editable in **Settings**. Use environment variables for the Daytona image, region, sandbox resources (`FLEET_DAYTONA_CPU`, `FLEET_DAYTONA_MEMORY_GIB`, `FLEET_DAYTONA_DISK_GIB`), lifecycle, optional `DAYTONA_V2_API_URL` override, storage, model gateway, MLflow, and worker concurrency.

Chat accepts request bodies up to 3 MiB, measured in bytes of JSON. Open large messages from chat to page through their text in Workspace.

Fleet automatically saves large inline documents in the session's object storage and lists them in Workspace. On the next turn, Fleet also saves qualifying documents from older completed turns in an existing session. Daytona restores the files even if the original turn is outside recent model history or the sandbox has been replaced. The agent can also find and read earlier completed answers from the same session. Those answers are staged in temporary Daytona files on demand.

## Roll out Neon Auth and multi-user isolation

Fleet supports three mutually exclusive workspace authentication modes: `local` (no token, loopback only), `bearer` (`FLEET_API_BEARER_TOKEN`), and `neon_auth` (`NEON_AUTH_BASE_URL`). Setting both `NEON_AUTH_BASE_URL` and `FLEET_API_BEARER_TOKEN` fails closed at startup.

### Environment variables

| Variable | Notes |
| --- | --- |
| `NEON_AUTH_BASE_URL` | Managed Better Auth issuer and browser URL (also accepts `FLEET_NEON_AUTH_BASE_URL`). HTTPS required outside loopback. |
| `NEON_AUTH_JWKS_URL` | Optional EdDSA JWKS override (defaults to `${NEON_AUTH_BASE_URL}/.well-known/jwks.json`; also accepts `FLEET_NEON_AUTH_JWKS_URL`). |
| `FLEET_NEON_AUTH_REQUIRE_EMAIL_VERIFICATION` | Set `true` when the Neon Auth branch enables "Verify email at signup" so the UI shows the 6-digit verification step. |
| `FLEET_ADMIN_USER_IDS` | Comma-separated or JSON array of Neon Auth subject IDs (`<sub>` or `neon:<sub>`). Emails are never used for admin authorization. |
| `FLEET_MAX_CONCURRENT_TURNS_PER_USER` | Active running-turn cap per user (`0` disables; `2` recommended in shared deployments). |
| `FLEET_PROVIDER_ADMIN_TOKEN` | Optional break-glass/automation admin token in `neon_auth` mode (maps to non-tenant `fleet:admin-token` with zero project access). |

### Prerequisites and platform limits

- **Neon Auth availability:** Managed Better Auth requires AWS regions with both **IP Allow** and **Private Networking** disabled on the target branch.
- **Trusted Domains:** Register Fleet's exact origin before sign-in or password reset:
  `neon neon-auth domain add <origin>` (for example, `https://fleet.example.com`).
- **Custom SMTP:** Configure custom SMTP in the Neon Auth branch for production. The shared `auth@mail.myneon.app` sender is development-only and does not support verification links.
- **Reverse proxy:** Behind TLS-terminating ingress, pass `--proxy-headers --forwarded-allow-ips <ingress-cidr>` to Uvicorn so ASGI `scope["scheme"]` reflects `https`. Without it, remote non-loopback requests fail closed with `403`.
- **Accepted limits:** Issued EdDSA JWTs remain valid for up to 15 minutes (plus 30s leeway) after sign-out or ban until a fresh token is requested. Verify reload and token refresh on Chrome, Safari, and Firefox if Fleet runs on a custom domain separate from `*.neonauth.*.aws.neon.tech` (third-party cookie blocking). Per-user storage caps and project sharing UI are not part of this release.

### Rollout steps

1. Drain older workers and take a Neon snapshot before migrating.
2. Run `fleet-rlm migrate` to apply `0033_neon_auth_tenancy`, which creates `project_members` and backfills all pre-existing projects under `fleet:workspace`, and `0034_user_accounts`, which stores users' own keys and model choices. (`ALTER DEFAULT PRIVILEGES` already grants DML on `public` tables to `app_runtime`; verify permissions with [Rehearse Neon roles](#rehearse-neon-roles).)
3. Enable Neon Auth on the target branch, register Trusted Domains, configure custom SMTP, set `NEON_AUTH_BASE_URL` (removing `FLEET_API_BEARER_TOKEN`), optionally set `FLEET_MAX_CONCURRENT_TURNS_PER_USER=2`, and start Fleet with `--proxy-headers --forwarded-allow-ips <ingress-cidr>`.
4. Sign up in Fleet as the initial operator (unless anyone may join, follow [Close sign-ups](#close-sign-ups) before you open Fleet to others), copy your subject ID (`sub`) from the Neon Console or `GET /api/auth/me`, add it to `FLEET_ADMIN_USER_IDS`, and restart Fleet.
5. Reassign legacy `fleet:workspace` projects (archived projects are included) once the target user has signed up:

```sh
fleet-rlm auth transfer-projects --from fleet:workspace --to <target-sub>
# Or transfer a single project:
fleet-rlm auth transfer-projects --from fleet:workspace --to <target-sub> --project-id <uuid>
```

The command normalizes `fleet:workspace`, `neon:<sub>`, or bare `<sub>`, rejects equal or invalid IDs, refuses transfer while any matched project has a running turn, performs the reassignment in one Postgres transaction, and prints `Transferred N project(s)` (exiting `0` with `0` when `--from` owns no projects without `--project-id`).

### What each user sets up

Everyone except the accounts in `FLEET_ADMIN_USER_IDS` brings their own keys. Set `FLEET_CREDENTIALS_ENCRYPTION_KEY` first, or they can't save any. Until a user finishes these steps, the composer says what is missing and Fleet refuses their messages:

1. **Settings → Providers:** add a model provider key, then fetch its models. Users can add OpenAI, Anthropic, Gemini, OpenRouter, xAI, Groq, DeepSeek and TypeSafe, at their official addresses only.
2. **Settings → Models:** choose a primary model. The sub-model follows it unless they choose another.
3. **Settings → Sandbox:** save a Daytona key with the permissions `write:sandboxes`, `delete:sandboxes`, `write:images` and `delete:images`. Fleet then builds its sandbox image in their Daytona account, which takes several minutes the first time. If the build fails, the page says why and offers **Build image**.

A TypeSafe provider and a decision model turn on automatic Skill choice and memory. A Tavily key, under **Providers**, turns on web research. Both are optional.

A Fleet release that changes the sandbox image asks each user to build it again. Removing a Daytona key deletes the user's sandboxes, but the image stays in their Daytona account until they delete it there.

### Erase a user's keys

```sh
fleet-rlm auth delete-keys --user <sub>
```

This deletes the model providers, Daytona key, Tavily key and model choices that the user saved, then their sandboxes. It refuses while one of their turns runs. Their projects, threads and files stay. The sandbox image stays in their Daytona account. See [user-owned credentials](../designs/user-owned-credentials.md).

### Close sign-ups

Neon Auth accepts new accounts from anyone who can reach its URL. New users can't spend the host's model, Daytona, TypeSafe or Tavily keys, because everyone except administrators brings their own. They still use your database, storage and server. To limit Fleet to known people:

1. Keep Fleet reachable only by you until the last step.
2. Create the accounts you need. Then change these settings on the target branch:
   - **Email and password:** disable sign-up. Existing accounts keep signing in.
   - **Magic link:** disable the plugin. Fleet doesn't use it.
   - **Social providers:** list every configured provider and remove them all. Google is on by default, through a shared provider. Fleet doesn't use any.
3. Check that `POST ${NEON_AUTH_BASE_URL}/sign-up/email` returns `EMAIL_PASSWORD_SIGN_UP_DISABLED`, `/sign-in/social` returns `PROVIDER_NOT_SUPPORTED` for each provider you removed, and `/sign-in/magic-link` returns `404`. `/email-otp/send-verification-otp` returns success for an unknown address but issues no code. **Create account** stays visible in Fleet and shows an error.
4. Review the branch's Neon Auth users. Closing sign-ups doesn't remove existing accounts, so delete or ban any that you don't recognize. Tokens they already hold work for up to 15 minutes and 30 seconds more. Wait that long, then open Fleet to everyone.

### Rollback

- Unset `NEON_AUTH_BASE_URL`, `NEON_AUTH_JWKS_URL` and their `FLEET_NEON_AUTH_*` aliases, then restore `FLEET_API_BEARER_TOKEN`. Startup fails if the JWKS URL stays set without the base URL. This restores access to `fleet:workspace`-owned projects.
- Projects created by or transferred to `neon:<sub>` users become inaccessible in `bearer` mode until reassigned back to `fleet:workspace` with `fleet-rlm auth transfer-projects --from <sub-or-neon-sub> --to fleet:workspace`.
- Follow the forward-only Alembic policy: downgrading past `0033_neon_auth_tenancy` or `0034_user_accounts` is unsupported; restore from the pre-migration Neon snapshot if a schema rollback is required.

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

When updating sandbox dependencies, edit `backend/snapshot/requirements.in` and refresh the Linux amd64 Python 3.14 lock. The image removes pip and sets `UV_SYSTEM_PYTHON=1`, so sandbox code installs packages only with `uv pip install`.

```bash
uv pip compile backend/snapshot/requirements.in --python-version 3.14 \
  --python-platform x86_64-unknown-linux-gnu --generate-hashes \
  --only-binary :all: -o backend/snapshot/requirements.lock
```

Record the source revision, image ID, region, and architecture. Set the ready `img_…` ID as `FLEET_DAYTONA_IMAGE` in staging and verify a fresh session. Check `daytona org limits` and the current sandbox inventory against expected concurrent cold sessions across workers. Reduce `FLEET_MAX_CONCURRENT_TURNS_PER_WORKER` if capacity is tight. Existing workspaces whose guest Python 3.14, DSPy, or Pydantic version mismatches the host are automatically deleted and replaced on reuse (`StaleImageError`); other workspaces age out under the configured lifecycle. Follow the [Daytona v2 staging and rollout checks](../daytona-v2-migration.md) to promote the tested backend and image together.

## Set the turn timeout

Set `FLEET_STALE_RUN_TIMEOUT_SECONDS` at least seven seconds above `FLEET_TURN_CANCEL_GRACE_SECONDS`. Startup rejects smaller differences so each turn has at least five seconds for execution and two seconds for cleanup in addition to the cancellation grace period. A detached worker keeps its turn slot until both finalization and worker exit.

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

The package includes the MLflow client, not the server. Optimization runs attach their training examples and score table only when the full package is installed too: `uv tool install --python 3.14 fleet-rlm --with "mlflow<3.20"`. A development checkout has it. For local tracing, run `make mlflow` in a separate terminal and set `FLEET_MLFLOW_TRACKING_URI=http://127.0.0.1:5001` for Fleet. The command starts MLflow on the host using the backend’s locked Python environment, stores tracking data in `backend/mlflow.db`, and serves artifacts from `backend/mlruns/`. Press Ctrl+C to stop the server. Find a chat trace by `fleet.run_id` or the MLflow session ID. Optimizer runs use the `<chat-experiment>-optimization` experiment. [Trace capture policy](../architecture.md#tracing)

## Run offline optimization

```bash
cd backend
uv run fleet-rlm optimize agent --evaluate
uv run fleet-rlm optimize skills --dataset skills.jsonl
uv run fleet-rlm optimize memory
```

To tune what chats use, open **Optimization**, choose a program, run **Optimize**, then choose **Use this version** on the run. A **Skill selector** or **Memory gate** version applies only while Settings names the exact decision model it was tuned with, so set an exact release such as `typesafe:jev-1.14.0` first. **Back to default** undoes the choice. See the [evaluation guide](../evaluation.md).

To calibrate skill selection, upload a labeled JSONL file under **Optimization → Skill selector** and choose **Optimize**. Keep whole lineages within a single split. The existing `expected_skill` and `secondary_skills` labels describe the required set. Add optional `workspace_files` entries with `path` and `kind` (`input` or `artifact`), `pinned_skills`, and `forbidden_skills`. Install the [parcel fixture](../../backend/eval_datasets/skill_candidates/parcel-threshold-demo-1203/SKILL.md) in the evaluation host's isolated `FLEET_SKILLS_DIR` before uploading the [implicit routing dataset](../../backend/eval_datasets/skill_routing_implicit.jsonl). Open the run to see the expected and chosen skills of each case.

Compare a candidate against the incumbent on the frozen holdout with the same Jev snapshot. Supply `--calibration` with a saved version 2 artifact when qualifying fitted thresholds. The command exits unsuccessfully if the candidate misses the recall, extra-activation, or exclusion gate.

```bash
cd backend
FLEET_DECISION_MODEL=typesafe:jev-1.14.0 uv run --locked --env-file .env \
  python ../scripts/diagnostics/skill_routing_acceptance.py --incumbent 57eb08464 \
  --repeats 3 --output "${FLEET_EVAL_OUTPUT:-../.fleet-evidence}/skill-routing"
```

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

Open a generated `SKILL.md` preview (from the message’s Artifacts list or **Context → Draft artifacts**) and choose **Install in project** (default `scope: "project"`) or **Install globally** (`scope: "global"`, admin only). Fleet stores the exact `SKILL.md` text in the `skills` table, so every worker on the same Neon branch lists, previews, and pins the same bytes. A retry with identical content succeeds. Different content under an existing name (in the global/bundled namespace for global installs, or within the project and global namespaces for project installs), or a bundled skill name or alias, returns 409 and leaves the stored definition unchanged. Admins remove a global skill with `DELETE /api/skills/{name}` (single-row delete; active turns ignore vanished pins). Optimizer runs read the installed skills when they start.

## Test project publication

Use an isolated PostgreSQL 18 database and a private test bucket. Drain workers before migrating. From `backend/`, run `uv run alembic upgrade head` and confirm with `uv run alembic current`. Use direct connections for migrations and pooled runtime connections. Keep the bucket and database on the same test branch.

1. Create a project with `POST /api/projects` and a JSON `name`. Pass its `project_id` to `POST /api/sessions` (required; standalone threads are not supported). Filter sessions by `project_id`. Membership is permanent.
2. Upload to `POST /api/sessions/{id}/files`. Keep the returned file ID and SHA-256. A replacement keeps the ID.
3. Send this body to `POST /api/projects/{id}/files` with real values. Supply the current head ID to replace a path. Explicit null creates only.

```json
{
  "path": "sources/rows.csv",
  "expected_file_id": null,
  "source": {
    "kind": "file",
    "session_id": "<uuid>",
    "file_id": "<uuid>",
    "sha256": "<hex>"
  }
}
```

Use one filename under `sources/`, `results/` or `notes/`. For a reviewed answer use `notes/<name>` and a source containing `kind: "answer"`, `session_id`, `run_id` and the SHA-256 of the completed root answer encoded as UTF-8. Inline messages are ineligible.

4. List heads with `GET /api/projects/{id}/files`. Keep the returned `revision` on subsequent pages with `offset` and `limit` (default 20, maximum 100). Supply an exact `path` for newest-first history. Read verified bytes with `GET /api/projects/{id}/files/{file_id}`. Delete the source session and compare the download again. An unknown dependency list gives no freshness guarantee.
5. Open a second thread without selecting files. Ask for the total and the currency from the first thread. Check Activity for a verified project file and follow the citation. Replace the source, confirm the prior result becomes stale and recompute. In Context approve a procedure. Delete its source thread and verify shared knowledge and files remain available while the exchange disappears. Search a separate project for the same terms to check isolation.
6. Reload the answer. Follow Sources to the exact file revision, sibling exchange and supplied memory. Compare Activity with the stored transcript. Count model rows once per ID and separate roles. Count Python submissions once. For long traces follow `next_offset` with `?offset=N` on the same run trace endpoint. Exclude the omitted placeholder from span totals. A reused file still counts as a tool call. See the Cedar comparison in `docs/PRD/PROJECT-CONTEXT-EVALUATION.md` (last at `5aa8ba1a1`).
7. On a project turn that declares a new artifact, confirm `GET /api/projects/{id}/files` lists it under `results/` with the turn's `source_run_id`. Edit that result, run the turn again and confirm the edit is kept while the new artifact stays in the thread.
8. Direct edits accept multipart uploads up to 20 MiB (plus 128 KiB request overhead for multipart framing; files over 20 MiB return `413`):
   - `PUT /api/sessions/{id}/files/{path}` takes `file` and `expected_sha256` (64 lowercase hex characters), preserves `kind`, clears `origin_run_id`, and rejects running turns, stale digests (`409`), missing paths (`404`), `SKILL.md` artifacts, and inline messages (`422`).
   - `POST /api/projects/{id}/files/{file_id}/versions` takes `file`, appends a new immutable revision of the head at that path with `source_kind="edit"`, `source_session_id=None`, and `source_file_id` set to the prior `ProjectFile.id`. Edits under `sources/` record `dependency_ids=[]` (`freshness="source"`); edits under `notes/` or `results/` record `dependency_ids=None` (`freshness="unknown"`).
9. To rename or archive, send `expected_revision` and `name` or `archive: true` to `PATCH /api/projects/{id}`. A running turn blocks archive. Archived versions remain readable.

### Recover a save

A save returns 201. After a disconnect or 503, repeat the same body. If the first attempt was committed, the same version comes back. A 412 means another save moved the path's head, so refresh it, review the conflict and send the new head ID. A 409 names its cause, such as a changed source or an archived project. The session draft remains available unless deleted.

Fleet deletes unused stored files itself. A failed pass logs `Unused objects will be deleted later` and leaves the records for the next one.

For rollback, restart all workers on a build compatible with the installed schema revision. Retain the tables and bucket. Never downgrade across saved project data. Before wider use, verify hosted copy, readback and cleanup, and set a retention budget.

## Develop on a Neon branch

`backend/.env` points at `main`. To try a change against a copy of its data, authenticate the Neon CLI to the Fleet project, then run from the repository root:

```sh
make neon-branch
make dev-backend BRANCH=1
```

`make neon-branch` creates a child of `main` that expires after 7 days. It unlinks the copied threads from `main`'s sandboxes, so deleting a thread on the branch leaves them alone. Then it writes the branch's `app_runtime` pooled URL, `app_migrator` direct URL and Object Storage keys to `backend/.env.branch`, readable only by you. `backend/.env` doesn't change. For another lifetime, run `(cd backend && uv run --locked python ../scripts/neon/dev_branch.py --days 1)`.

`BRANCH=1` loads `.env.branch` after `.env`, so plain `make dev-backend` still uses `main`. Everything else in `.env` still applies, including Neon Auth, so your usual sign-in works and changes to accounts reach `main`. Other commands take both files in that order. For example, to migrate the branch from `backend/`:

```sh
uv run --locked --env-file .env --env-file .env.branch fleet-rlm migrate
```

Variables already exported in your shell win over both files, so unset any `FLEET_DATABASE_*` or `FLEET_S3_*` variables first. For database tests, export only the two database URLs: the storage variables break the offline settings test.

## Rehearse Neon roles

Use a disposable schema-only child of protected `main`. The migrator owns the Fleet schema and uses the direct endpoint. The runtime uses the pooled endpoint with table and sequence DML privileges, plus read-only access to migration metadata. With the Neon CLI authenticated to the Fleet project, run from the repository root:

```sh
(cd backend && PGSSLROOTCERT=/etc/ssl/cert.pem uv run --locked python ../scripts/neon/rehearse_roles.py)
```

The [rehearsal runner](../../scripts/neon/rehearse_roles.py) creates a 24-hour child, verifies branch metadata, both endpoint types and SQL identities, then runs [the provisioning transaction](../../scripts/neon/fleet_roles.sql), Alembic, permission probes and the contention test. Use your system CA bundle path if it differs. To rerun through existing loopback forwards, pass the child's ID and set `REHEARSAL_DIRECT_PORT=15433` and `REHEARSAL_POOL_PORT=15432`. A rerun reuses the provisioned credentials. A schema-only child has no revision row, so the runner records Alembic head and skips the migration and row-survival checks; it still exercises permissions and root contention. Expect six `42501` results and `1 passed`, which is not migration evidence. Production `main` uses `app_runtime` for the pooled URL and `app_migrator` for the direct URL. Capacity, latency and throughput remain unmeasured.

## Publish a release

1. Merge a pull request that sets `version` in `backend/pyproject.toml`, updates `uv.lock`, and moves the changelog's Unreleased entries under the new version. When a dependency cap changes, raise the cap and the lock together.
2. Wait for CI on that `main` commit. `wheel-check` builds the package, checks its PyPI page, and installs it on Python 3.14.
3. In CircleCI, run the pipeline that uses [`.circleci/deploy.yml`](../../.circleci/deploy.yml) on `main`. Set `release_version` to the version, such as `0.17.0`, and `release_sha` to the full hash of the commit at the head of `main`. It stops if either doesn't match, or if PyPI already has the version.
4. After `pypi-canary` passes, tag the commit as `v<version>` and create the GitHub release from its changelog section.

`pypi-canary` waits about 5 minutes for PyPI to list the new version. If it fails, CircleCI marks the release as failed. Rerunning the failed jobs can prove that the package is good, but for 0.20.0 it didn't clear that mark.

PyPI never accepts the same version twice. To fix a bad release, publish a new version, and yank the bad one on PyPI if it can't start.

## Open operational checks

- Verify production rollout and warm latency: repeat the [release gates](../daytona-v2-migration.md#release-gates) on a pinned hosted build with separate admission and stream timings, resolve the decision-model check, investigate replacement latency, and record the authorized production smoke and rollback assessment.
- Pending live acceptance on the staged build: optimizer ownership loss against the staging database. Record the deployed revision, case IDs, repeats and outcomes. Session contention and VM replacement passed on 22 December (`docs/PRD/PROGRESS.md`, last at `5aa8ba1a1`).
- Binary-derived tool output: a NUL character once made PostgreSQL reject the `runs.ui_parts` update, leaving the run `running` and its VM needing manual cleanup. Verify finalization, terminal run state, automatic VM cleanup and page attribution with binary-derived output.
- Reduce implementation size further: review duplication between optimizer result records, MLflow reporting and worker publication while keeping independent validation at the API, worker and storage boundaries.
- Live Neon AI Gateway branch smoke test: live `/v1/models` discovery (77 models), all 4 native wire routes (Anthropic, OpenAI Responses, Chat, TypeSafe Jev), pure env auto-bind, Alembic `0032`, and E2E Daytona browser turns passed on disposable Neon branch `verify-0190-live` (28 Dec 2026); only live unpaid-organization prepaid-credit `403` `recovery_url` observation remains covered offline by `StdlibTransport` unit tests until exercised on an unfunded Neon org.
- Daytona sandbox snapshot Python 3.14 upgrade: qualify the Python 3.14 image on Daytona with wheel and `fleet-rlm sandbox` verification before rollout.

## Resume interrupted session deletion

`DELETE /api/sessions/{id}` marks the session deleting before it removes the Daytona sandbox and the session's row. If Daytona fails, the session stays marked and the request returns 503. To finish marked sessions without waiting for a client retry, run from `backend/`:

```sh
uv run fleet-rlm resume-session-deletes --limit 20
```

Each pass attempts at most `--limit` marked sessions, oldest first, in the same order as the API: sandbox, then the row. It holds no transaction during Daytona calls. After processing the batch, one sweep removes stored objects that are at least an hour old and have no remaining file references. The sweep runs even if no sessions were removed, so a retry can clean up objects left by an interrupted pass. The sweep still runs when an unexpected error stops the pass. The JSON report lists `completed` and `failed` sessions, the number `deferred` to a later pass and whether the sweep finished (`swept`). The command exits with status 1 when any session failed or the sweep did not finish. A failed session keeps its row and files and is retried on the next pass. Overlapping passes and API retries are safe because each step is idempotent: the session steps touch only that session's resources, and the sweep removes only unused objects.

## Review project cases offline

```sh
uv run --locked --project backend python scripts/diagnostics/project_cases.py --case noisy
uv run --locked --project backend python scripts/diagnostics/project_cases.py
```

The first command prints only the fixture setup. Publish each pair in order using the project file endpoint, replacing the path head when applicable. Supply only the specified memories. Use a fresh project per arm with no completed sibling answers, selected context or pins. The second prints private reference values. Keep those out of the model inputs.

For offline review, supply `project_cases.py --review reviews.jsonl`. Each row includes `case`, observed values for the reference fields (null means no unit or incomparable currencies), booleans `fresh_calculation`, `supported_attribution`, `complete`, and an array `unsupported_claims`. For recheck include `independent_recheck`. Inspect the actual source revisions, computation and answer. For Cedar record `calls`, `actions`, `input_tokens`, `decisions`, `python_errors`, `unnecessary_reopens` and `recovery_calls`. Keep justified verification separate from repeated discovery.

Match model calls to predictor spans and count individual completed project tool calls inside each Python action.

Live execution needs separate budget approval. Use isolated Neon, private storage and Daytona. For the Decision comparison use `scripts/diagnostics/skill_routing_acceptance.py` with `--dataset backend/eval_datasets/project_routing.jsonl` from the root, a compatible incumbent ref, exact Decision snapshot and matching calibration. Include the existing policy restriction tests. Retain the general routing suite as a separate regression gate.

## Qualify project reuse

Use `backend/` for the following commands. They only write schedules. The default
pilot still contains 24 attempts. Choose a new output file for every invocation.

```sh
uv run --locked python ../scripts/project_reuse_cases.py --study --output /tmp/study.json
uv run --locked python ../scripts/project_reuse_cases.py --smoke --output /tmp/smoke.json
uv run --locked python ../scripts/project_reuse_cases.py --method balance data-analysis --output /tmp/method.json
uv run --locked pytest tests/test_skills.py -k project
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

Check the protocol and ceilings in `docs/PRD/PROJECT-CONTEXT-EVALUATION.md` (last at `5aa8ba1a1`). After separate approval, run on an isolated Neon branch, private bucket and dedicated Daytona environment. Use a detached worktree of the frozen commit with a separate env file, so no development `.env` fills unset values. For historical builds that gate projects, including `dd6f9a9b7`, set `FLEET_PROJECTS_ENABLED=true` in that build’s env file. Create a Neon child branch with the CLI and a storage credential scoped to it, without `neon link` or `neon checkout`. Use a dedicated Daytona v2 project with its own image, key and project budget. Confirm the exact server checkout, model snapshots, reasoning effort, Skill digests, calibration, program state and MLflow URI against the experiment record. Disable DSPy caches in the serving process before starting the API. For example, from `backend/` with the isolated environment configured, run `uv run --locked python -c 'import dspy, uvicorn; dspy.configure_cache(enable_disk_cache=False, enable_memory_cache=False); uvicorn.run("fleet_rlm.api:app", host="127.0.0.1", port=8000)'`. Do not reuse a development worker with auto-reload. Use the browser for the diagnostic prompts and review all trace pages before authorizing the pilot.

For the approved product study use `uv run --locked python ../scripts/project_reuse_cases.py --live --keep --url http://127.0.0.1:8000 --output /tmp/fleet-live.json` from `backend/`. Record the original user attachment once per family separately from fixture replication. All 24 follow-ups use distinct projects. Check the returned project ID on every thread. Arm A attaches the file only to the current thread. Arm B publishes it during setup and starts an empty follow-up thread. Each has a fresh copy of the published source to prevent learning from earlier attempts. The schedule alternates arm order. Keep the raw report and classify outstanding rows. Never rerun a failed attempt to fill the schedule.

Live runs are unattended. They require a dedicated MLflow experiment. Before the first attempt the runner compares the server's Daytona image and experiment with its own settings and records the server settings. Incorrect answers, artifacts and evidence, confirmed terminal model parse failures, turns that end cleanly without a submission and unproven reuse are recorded and the run continues. The run stops on a service failure, evidence from another project or a manual opening of project files, a changed project file during the turn, a cached model call, or a missing trace, metering, prompt or Skill digest. `--limit N` starts at most N scheduled attempts. `--resume REPORT` continues the remaining scheduled rows of the same program into a new output file and records an interrupted attempt as an execution failure. Fix only the environment before resuming. A disclosure, overwrite or cache halt fails qualification, cannot be resumed and is never scored. Record first calculation action, time to calculation, repeated calculations, transferred bytes and billed sandbox seconds when available.

Review afterwards. An independent reviewer inspects each saved answer, Python calculation, source identity and trace, and compares the input and result independently. A verified open alone cannot prove support. Add one JSONL annotation per `awaiting_review` row only, with its `run_id`, boolean `supported` and list `unsupported_claims`. Run `uv run --locked python ../scripts/project_reuse_cases.py --review /tmp/fleet-live.json /tmp/fleet-reviews.jsonl --output /tmp/fleet-reviewed.json`. A supported answer from an ineligible attempt remains unverified. Incorrect answers, execution failures, missing evidence, unsupported answers and skipped attempts all remain in the scheduled denominator. Withhold comparative conclusions for incomplete runs or any recorded halt. Missing telemetry voids interval estimates. It also withholds a comparative conclusion unless that conclusion still holds with every unmetered attempt scored as a success for its own arm. Record any such exception with the result. After exporting evidence, release test sandboxes, remove only the test threads and dispose of the isolated branch and bucket under the agreed retention policy.

Run `pnpm e2e` in `frontend/` against the isolated stack for replacement, draft recovery and deletion. Check reload, Stop, knowledge scope, source links and stale recomputation separately. Follow the [Daytona release gates](../daytona-v2-migration.md#release-gates) for cold, warm and replaced VMs with events enabled and disabled. Preserve receipts and objects during rollback as described under Recover a save.
