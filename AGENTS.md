# Working on Fleet-RLM

## Start with the outcome

Identify who needs the change and how to verify it. Check `git status --short` and preserve unrelated tracked and untracked work.

Ground architectural claims in the implementation, callers, and tests. Challenge assumptions with evidence and revise conclusions when facts change. Work through reversible obstacles independently. Flag material decisions and blockers while completing unaffected work.

## Keep changes focused

- Reuse existing capabilities for the simplest complete change. Add abstractions, dependencies, configuration, or compatibility layers only for demonstrated needs.
- Remove superseded code. Judge simplicity across the whole path, including replacement helpers. Preserve independent validation at trust boundaries.
- Keep public contracts stable unless the task changes them. Update documentation when behavior or ownership changes.

## Respect Fleet’s boundaries

Use `uv` in `backend/` and `pnpm` in `frontend/`. Start services with `make dev-backend` and `make dev-frontend` from the root. Verify API behavior for locked versions using official docs, installed code, or tagged source. Prefer Context7 when useful.

Consult the [architecture guide](docs/architecture.md) for ownership and execution paths.

- Chat streams AI SDK frames ending in raw `[DONE]`. Preserve disconnect handling. Release database connections before yielding and commit final results before signaling success.
- Postgres owns durable state, root locks, and job admission. Keep transactions short. Give concurrent tasks separate sessions. Use pooled runtime connections and direct migration connections.
- Enforce authorization and sandbox isolation. Keep model, database, and storage credentials on the host.
- Use standalone DSPy Predict gates for Noul, Choice, and Score. Reserve `history`, `repl_entry`, `variables_info`, and `iteration` for DSPy.
- Optimizer workers get no database or storage access. A tuned gate applies only with the exact decision model it was tuned with. See the [evaluation guide](docs/evaluation.md).
- Reuse [local UI primitives and semantic tokens](frontend/README.md#design-policy-in-lint).

## Fluid Functionalism

These differ from the registry on purpose. Re-apply them after `shadcn add` overwrites a file.

- Controls, menu rows, sidebar rows and table rows (plus their 1px divider) are 32px (28px compact), not 36px; `xs` buttons for small actions inside messages and lists stay 24px. See `frontend/src/lib/size-context.tsx`, `table.tsx` and `switch.tsx`.
- `Button` and `InputGroupButton` are pills. Fields, selects, tabs, toggles and buttons that pick a value keep rounded corners.
- Controls share one focus style: a 1px `ring` line with a 3px half-strength halo. See `switch.tsx`, `select.tsx`, `fluid-tabs.tsx` and `slider.tsx`.
- Motion uses the `--motion-*` tokens and `motion-*` classes in `frontend/src/index.css` instead of `animate-in` and `transition-all`. Focus rings and borders change at once.

## Verify the outcome

Reproduce bugs where feasible and rerun the failing case. Extend nearby tests where practical. Run focused tests and the applicable root checks.

| Change | Checks |
| --- | --- |
| Documentation | `make check-hygiene` and `git diff --check` |
| Backend | `make check-backend` |
| Frontend | `make check-frontend` |
| Both or shared contracts | `make check` |

Database tests skip unless `FLEET_TEST_ISOLATED_DB=1` and both database URLs name a disposable, migrated Neon branch. They never read `backend/.env`. After an intended prompt or API change, rerun the contract tests with `FLEET_UPDATE_GOLDEN=1` and review the diff in `backend/tests/golden/`.

Exercise changed UI behavior, appearance, and focus in a browser. Check relevant viewports and keyboard interactions. Verify requested live integrations when authorized.

Report commands, results, material assumptions, and gaps. Distinguish local evidence, CircleCI results, and live verification. Never weaken checks to pass.

## Maintain this guide

Add guidance for recurring failures. Automate deterministic checks. Keep procedures in runbooks. Transfer outstanding checks before retiring completed plans to Git history.
