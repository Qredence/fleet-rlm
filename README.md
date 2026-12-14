# Fleet-RLM

Fleet-RLM is an open-source workspace for running recursive language models on files, research, and code. The agent writes and runs Python in an isolated Daytona sandbox, delegates parts of a task to subagents, and streams their activity back to the workspace.

- **Work with real files.** Upload spreadsheets, CSVs, Parquet, PDFs, or code up to 100 MiB. Fleet can inspect and transform the data, then publish charts, reports, and other downloadable artifacts.
- **See how a task ran.** Follow Python execution and delegated work as it happens. Reopen a session to review its activity and pick up where you left off.
- **Reuse what works.** Pin a skill such as `@xlsx` or `@report-writing`, install a skill from a generated `SKILL.md`, or review procedure memories for use in future turns.

Try uploading a spreadsheet and asking Fleet to check for missing data, chart a trend, and export the cleaned rows. You can inspect the Python output alongside the finished files.

Fleet uses DSPy’s `dspy.RLM` for execution. Postgres stores sessions and memories, and private object storage keeps uploads and artifacts available when a sandbox is replaced.

## Quick start

**You'll need** Python 3.13 or 3.14 and `uv`, the Node version in [`.node-version`](./.node-version) and pnpm 12.23.0, Neon Postgres 18 with a private Object Storage bucket on the same branch, a Daytona v2 API key and sandbox image, and LLM and TypeSafe credentials.

**1. Configure the backend.** Copy [`backend/.env.example`](./backend/.env.example) to `backend/.env` and fill in the storage, Daytona, and model settings. Use the pooled URL for `FLEET_DATABASE_URL` and the direct URL for `FLEET_DATABASE_DIRECT_URL`. Both URLs should point to the same Neon branch and database with TLS and channel binding enabled. To enable optional web research, set `TAVILY_API_KEY` in `backend/.env`. Basic chat works without it, so you can leave it empty to start.

**2. Install and migrate.** Run these commands from the repository root.

```bash
(cd backend && uv sync --locked --python 3.13 && uv run --locked --env-file .env alembic upgrade head)
(cd frontend && pnpm install --frozen-lockfile)
```

**3. Start Fleet.** Run `make dev-backend` and `make dev-frontend` in separate terminals from the repository root. Open [http://localhost:5173](http://localhost:5173) to start a session.

The backend checks the database revision on startup. If the database is behind the installed Fleet-RLM version, run the migration command from step 2 with the same database configuration used by the backend, then restart it. If the database is newer than the installed version, deploy a Fleet-RLM version that supports the database revision.

To run only the API from PyPI with `uv tool install fleet-rlm`, follow [Run the API from PyPI](./docs/runbooks/operating-fleet-rlm.md#run-the-api-from-pypi).

If you’re upgrading from Fleet 0.14.0, follow the [workspace backup instructions](./CHANGELOG.md#upgrade-from-0140) before applying migrations.

## Checks and docs

Run `make check` from the repository root for backend and frontend verification. CircleCI runs public PR checks without Neon credentials. Its [Neon smoke workflow](./docs/runbooks/operating-fleet-rlm.md#configure-the-neon-smoke-workflow) runs on pushes to `main` and can be triggered manually from `main`.

- [Architecture](./docs/architecture.md) for the turn lifecycle, durable files and memory, and runtime boundaries.
- [Operator runbook](./docs/runbooks/operating-fleet-rlm.md) for shared deployments, providers, ChatGPT plan setup, sandbox images, MLflow, optimization, and Neon smoke configuration.
- [Glossary](./GLOSSARY.md) for domain terms such as Session, Workspace, Turn, and Run.
- [Contributor guide](./AGENTS.md) for repository conventions and verification commands.
- [Changelog](./CHANGELOG.md) for release history and migration notes.
