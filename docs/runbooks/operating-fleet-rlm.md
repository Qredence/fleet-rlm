# Operating Fleet-RLM

For installation and local startup, start with the [README](../../README.md) and [backend environment example](../../backend/.env.example).

## Configure providers and shared access

Open **Settings → Providers → Add provider** to register an endpoint and API key. Fleet encrypts provider keys in Postgres. Set `FLEET_CREDENTIALS_ENCRYPTION_KEY` to the same value on every worker and back it up with the database.

Fetch the provider’s models or specify a default. Under **Settings → Models → Global Workspace Models**, select the primary and sub-LLM independently. Each model uses its own provider endpoint and credentials. The composer can override the primary model for a session.

For a shared deployment, serve Fleet over HTTPS and set `FLEET_SHARED_DEPLOYMENT=true`, `FLEET_API_BEARER_TOKEN` for workspace access, and a different `FLEET_PROVIDER_ADMIN_TOKEN` for provider administration. Fleet validates the two tokens before startup connects to Postgres. Provider administration also needs the separate token on loopback installations that set a workspace token. Enter the administrator token in **Settings → General**. Keep unauthenticated development servers on loopback.

Preserve the public host and scheme in the reverse proxy. Set Uvicorn’s `--forwarded-allow-ips` to the trusted ingress peers and keep `--timeout-graceful-shutdown 15` to bound request draining before active optimization jobs are cleaned up.

Model selection, RLM and history budgets, and the Python cell timeout are editable in **Settings**. Use environment variables for the Daytona image, region and lifecycle, storage, model gateway, MLflow, and worker concurrency. To run Daytona v2 outside `make dev-backend`, unset `DAYTONA_API_URL` and `DAYTONA_V2_API_URL`.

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

When updating sandbox dependencies, edit `backend/snapshot/requirements.in` and refresh the Linux amd64 Python 3.13 lock.

```bash
uv pip compile backend/snapshot/requirements.in --python-version 3.13 \
  --python-platform x86_64-unknown-linux-gnu --generate-hashes \
  --only-binary :all: -o backend/snapshot/requirements.lock
```

Record the source revision, image ID, region, and architecture. Set the ready `img_…` ID as `FLEET_DAYTONA_IMAGE` in staging and verify a fresh session. Check `daytona org limits` and the current sandbox inventory against expected concurrent cold sessions across workers. Reduce `FLEET_MAX_CONCURRENT_TURNS_PER_WORKER` if capacity is tight. Promote the tested backend and image together, and keep the previous pair for rollback. Existing workspaces age out under the configured lifecycle. For a v0 cutover, use the [Daytona migration runbook](../daytona-v2-migration.md).

## Limit artifact publication

By default, Fleet does not impose additional artifact count or size limits.
To bound what a turn publishes, set any of `FLEET_ARTIFACT_MAX_FILES`,
`FLEET_ARTIFACT_MAX_FILE_BYTES`, or `FLEET_ARTIFACT_MAX_TOTAL_BYTES` on each backend
worker. Use nonnegative integers; zero disables that individual limit.
Only new or changed artifacts count. Fleet checks the publication batch before
downloading it from Daytona. A limit violation fails publication instead of
silently publishing a partial batch. Already published files stay accessible,
even if they exceed the new limits.

## Enable MLflow tracing

For local tracing, run `make mlflow` with Docker and set `FLEET_MLFLOW_TRACKING_URI=http://127.0.0.1:5001`. Find a chat trace by `fleet.run_id` or the MLflow session ID. API optimization jobs use the `<chat-experiment>-optimization` experiment. [Trace capture policy](../architecture.md#tracing)

## Run offline optimization

Use an isolated Neon branch. The optimizer refuses configured primary URLs unless `--allow-direct` is passed.

```bash
cd backend
uv run python -m fleet_rlm.optimize --target rlm --database-url "$NEON_BRANCH_URL"
uv run python -m fleet_rlm.optimize --target skills --database-url "$NEON_BRANCH_URL" --dataset skills.jsonl
uv run python -m fleet_rlm.optimize --target memory --database-url "$NEON_BRANCH_URL" --dataset memory.jsonl
```

When deploying a ReAnchor-calibrated skill selector or memory gate, pin its exact TypeSafe Jev snapshot in `FLEET_DECISION_MODEL`. [Evaluation baseline](../evaluation-baseline.md)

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

Open a generated `SKILL.md` in the Artifacts preview and choose **Install skill**. Fleet stores installs under `FLEET_SKILLS_DIR/.installed`. Give workers that share installs the same persistent skills directory.
