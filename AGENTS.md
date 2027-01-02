# Contributing to Fleet-RLM

Fleet runs a DSPy agent in Daytona sandboxes. A **thread** in the UI is a session in the API and database. Every thread belongs to a project. Deleting a thread must preserve files that the project still uses.

## Develop locally

Use the repository's [Python](.python-version) and [Node](.node-version) versions. Run Python commands with uv from the repository root and frontend commands with pnpm in [frontend/](frontend/). Follow the [quick start](README.md#quick-start) for credentials, the sandbox image, and migrations.

| Working directory | Install | Focused test |
| --- | --- | --- |
| Repository root | `uv sync --locked` | `uv run --locked pytest tests/test_chat.py` |
| `frontend/` | `pnpm install --frozen-lockfile` | `pnpm test src/hooks/use-session-chat.test.ts` |

From the root, run `make dev-backend` and `make dev-frontend` in separate terminals. Open [localhost:5173](http://localhost:5173). Vite proxies API requests to FastAPI on port 8000 and builds the SPA into `web/`. The installed wheel serves its own copy of the SPA.

## Work in the owning module

Import from the module that owns a name. Package `__init__.py` files re-export nothing except the two entry points. `test_module_boundaries` in [tests/test_contracts.py](tests/test_contracts.py) checks which packages may import which.

Start at the feature's normal entry point and trace its callers before moving logic. Reuse existing code. Simplify the full path, including helpers and tests. Verify dependency APIs against the version in [uv.lock](uv.lock) or [pnpm-lock.yaml](frontend/pnpm-lock.yaml).

- **FastAPI** lives in [src/fleet_rlm/api/](src/fleet_rlm/api/). `fleet_rlm.api:app` starts the application. Keep request parsing and access checks in this package, with separate workspace and provider administrator rules in [deps.py](src/fleet_rlm/api/deps.py).
- **Chat** starts at [api/chat.py](src/fleet_rlm/api/chat.py) and runs through [turn/](src/fleet_rlm/turn/) and [sse.py](src/fleet_rlm/turn/sse.py) to the [React hook](frontend/src/hooks/use-session-chat.ts). Disconnect detaches the viewer. Only Stop cancels a run. Release database connections before yielding. Save the answer and artifacts before final success frames. End the AI SDK stream with raw `[DONE]`.
- **Postgres** owns durable state, locks, and job admission. Lock the project before the session when both are needed. Keep transactions short and give concurrent tasks separate sessions. Use pooled connections at runtime and direct connections for migrations. `0035_run_files` is the baseline revision. Leave applied Alembic revisions intact.
- **Sandbox and storage** keep Daytona imports in [sandbox/](src/fleet_rlm/sandbox/) and S3 imports in [storage.py](src/fleet_rlm/storage.py). Keep model, database, and storage credentials on the host. The [guest_*.py](src/fleet_rlm/sandbox/) scripts run in the sandbox, use the standard library, and are loaded as text by the host.
- **DSPy and optimization** share `agent.run_workspace_task` between chat and evaluation. Use public DSPy APIs and standalone `dspy.Predict` gates for `Noul`, `Choice`, and `Score`. Reserve `history`, `repl_entry`, `variables_info`, and `iteration` for DSPy. Isolate optimization workers from DB and storage access. Apply tuned gates only to the exact decision model used for tuning, with criteria checks and a default fallback. See [evaluation](docs/evaluation.md).

Get more detail from the [architecture guide](docs/architecture.md). Update it when ownership or behavior changes. Keep operating procedures in [runbooks](docs/runbooks/).

## Frontend conventions

Follow the [design policy](frontend/README.md#design-policy-in-lint) and [size context](frontend/src/lib/size-context.tsx). Use local UI wrappers and semantic tokens. Review registry diffs and retain Fleet's Fluid Functionalism overrides after `shadcn add`.

- Use 32px controls, menu items, sidebar rows, and table rows by default, and 28px in compact mode. Include the 1px table divider. Keep inline `xs` actions at 24px.
- Use pills for `Button` and `InputGroupButton`. Use rounded corners on fields, selects, tabs, toggles, and value pickers.
- Show a 1px `ring` line and a 3px halo at 50% opacity for keyboard focus. Apply border and focus changes immediately. Replace `animate-in` and `transition-all` with [motion tokens and classes](frontend/src/index.css).

## Verify the change

Rerun the affected case and extend nearby tests only where coverage misses a regression. Run the applicable checks from the root.

| Scope | Command |
| --- | --- |
| Documentation | `make check-hygiene` and `git diff --check` |
| Backend | `make check-backend` |
| Frontend | `make check-frontend` |
| Both packages, shared contracts, or before opening a PR | `make check` |

**Database tests** require `FLEET_TEST_ISOLATED_DB=1`. Before enabling them, verify both database URLs target the same disposable, migrated Neon branch. The [fixture](tests/conftest.py) ignores local dotenv files and cannot verify that the branch is disposable.

**API and prompt contracts** live in [tests/test_contracts.py](tests/test_contracts.py). Use `FLEET_UPDATE_GOLDEN=1` only for an intentional contract change. Review the [golden files](tests/golden/) and rerun without the flag.

**UI changes** require exercising the affected flow in a browser. Check layout, focus, and keyboard operation at relevant viewports. Run `pnpm e2e` in `frontend/` against a running stack for the Playwright scenarios.

Report the change, commands, results, and remaining gaps. Distinguish local checks, CircleCI, and live verification.
