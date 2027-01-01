# Contributing to Fleet-RLM

Fleet’s DSPy agent runs Python in a Daytona sandbox. The UI calls a session a **thread**. Every thread belongs to a project. Deleting a thread must preserve files its project still uses.

## Before editing

1. Run `git status --short`. Preserve unrelated changes, including staged and untracked files.
2. Define what the user should be able to do and how to verify it. For a bug, reproduce the failure when possible.
3. Use the [architecture guide](docs/architecture.md) to find the owner. Check the implementation, callers and nearby tests. Verify dependency APIs against locked versions using installed code, tagged source or matching official docs.

Make the smallest complete change. Reuse existing code and remove superseded paths. Add abstractions or dependencies only for demonstrated needs. Judge complexity across the whole change, including helpers. Preserve public contracts and independent validation at trust boundaries.

## Run locally

Follow the [quick start](README.md#quick-start) for credentials, sandbox setup and migrations. Use the repository’s [Python](.python-version) and [Node](.node-version) versions.

| Working directory | Install | Run one test file |
| --- | --- | --- |
| `backend/` | `uv sync --locked` | `uv run --locked pytest tests/test_chat.py` |
| `frontend/` | `pnpm install --frozen-lockfile` | `pnpm test src/hooks/use-session-chat.test.ts` |

From the repository root, run `make dev-backend` and `make dev-frontend` in separate terminals. Open [localhost:5173](http://localhost:5173). Vite proxies API requests to FastAPI on port 8000. Edit `frontend/src/` directly. The build generates `backend/web/`.

## Backend contracts

Paths below are relative to [backend/src/fleet_rlm/](backend/src/fleet_rlm/). Follow the module ownership and dependency guidance in the [architecture guide](docs/architecture.md).

- **HTTP** — `api.py` assembles independent routers in `http/`. Keep workspace access and provider administration distinct in `http/access.py`.
- **Chat** — Follow `http/chat.py` through `turn/` and `ui_stream.py` to the [React hook](frontend/src/hooks/use-session-chat.ts). A run continues when the browser disconnects. Only Stop cancels it. Release database connections before yielding. Commit the answer and artifacts before sending final success frames. End the AI SDK stream with raw `[DONE]`.
- **Postgres** — Keep durable state, root locks and job admission in Postgres. Lock the project before the session when both are needed. Keep transactions short and give concurrent tasks separate sessions. Use pooled connections at runtime and direct connections for migrations.
- **Sandbox** — Keep Daytona imports in `interpreter/` and S3 imports in `storage.py`. Keep model, database and storage credentials on the host. Code in `guest/` runs in the sandbox, uses only the standard library and must never be imported by the host.
- **DSPy** — Chat and evaluation share `agent.run_workspace_task`. Use public DSPy APIs and standalone `dspy.Predict` gates for `Noul`, `Choice` and `Score`. Reserve `history`, `repl_entry`, `variables_info` and `iteration` for DSPy.
- **Optimization** — Keep workers isolated from databases and storage. Apply tuned gates only to the exact decision model used for tuning. Preserve criteria checks and the fallback to defaults. See [evaluation](docs/evaluation.md).

## Frontend conventions

Use [local UI wrappers and semantic tokens](frontend/README.md#design-policy-in-lint). Review registry diffs before replacing components. Preserve Fleet’s Fluid Functionalism overrides after `shadcn add`.

- Follow the [size context](frontend/src/lib/size-context.tsx). Controls, menu items, sidebar rows and table rows measure 32px by default and 28px in compact mode. Include the 1px table divider in that height. Keep inline `xs` actions at 24px.
- Use pills for `Button` and `InputGroupButton`. Keep rounded corners on fields, selects, tabs, toggles and value pickers.
- Show keyboard focus with a 1px `ring` line and a 3px halo at 50% opacity. Change borders and focus rings immediately.
- Use [motion tokens and classes](frontend/src/index.css) instead of `animate-in` or `transition-all`.

## Verify the change

Extend nearby tests where practical. Rerun the failing case, then run the applicable checks from the root.

| Scope | Command |
| --- | --- |
| Documentation | `make check-hygiene` and `git diff --check` |
| Backend | `make check-backend` |
| Frontend | `make check-frontend` |
| Both packages, shared contracts or before opening a PR | `make check` |

**Database tests** skip unless `FLEET_TEST_ISOLATED_DB=1`. Before enabling them, verify that `FLEET_DATABASE_URL` and `FLEET_DATABASE_DIRECT_URL` point to the same disposable, migrated Neon branch. The [fixture](backend/tests/conftest.py) ignores `backend/.env` and cannot verify that the branch is disposable.

**Prompt and API contracts** are covered by [contract scenarios](backend/tests/test_contracts.py). If the task intentionally changes a contract, rerun the affected tests with `FLEET_UPDATE_GOLDEN=1`. Review the diff in [tests/golden/](backend/tests/golden/) and rerun without the flag.

**UI changes** require exercising the affected flow in a browser. Check layout, focus and keyboard operation at relevant viewport sizes. Playwright runs separately with `pnpm e2e` in `frontend/` against a running stack.

Update docs when behavior or ownership changes. Keep procedures in [runbooks](docs/runbooks/) and transfer outstanding checks there before retiring a plan. Automate recurring checks where possible. Never weaken a check to pass.

Report what changed, commands run, results, assumptions and remaining gaps. Distinguish local checks, CircleCI results and authorized live verification.
