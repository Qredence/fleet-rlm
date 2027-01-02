# Changelog

All notable changes to this project are documented in this file.

## [Unreleased]

- Fleet now serves one owner per installation. The multi-user sign-in, personal keys, membership and quota features from 0.20.0 have been removed. Use a fresh database. The migrations are now one baseline, `0035_run_files`. A database older than revision `0035_run_files` can't be upgraded.
- A run now continues when the browser disconnects, and reconnecting replays it. Stop ends it. The agent can read other completed threads of its project, including their steps and original files.
- Fleet no longer extracts memories automatically after a turn. Set `FLEET_AUTOMATIC_MEMORY=true` to turn it back on.
- DeepSeek 4 models are now asked for replies in their own DSML markup, through [dspy-dsml-adapter](https://github.com/cmpnd-ai/dspy-dsml-adapter), so far fewer turns fail on an unreadable reply.

- The backend, CLI, and optimization workers now require Python 3.14. For a tool installation, run `uv tool install --python 3.14 fleet-rlm` when upgrading from Python 3.13. Include `--with "mlflow<3.20"` if you previously installed Fleet with full MLflow.

## [0.20.0](https://github.com/Qredence/fleet-rlm/compare/v0.19.0...v0.20.0)

### Upgrade from 0.19.0

1. Back up the database (for example, with a manual Neon snapshot) and drain older workers before migrating. Once `0033_neon_auth_tenancy` is applied, 0.19.0 no longer starts against that database, and there is no downgrade.
2. Stop Fleet and run `uv tool upgrade fleet-rlm`, or `uv pip install -U fleet-rlm` in the virtual environment that holds it.
3. Run `fleet-rlm sandbox` to build `fleet-rlm-0.20.0-dspy-3.5.1`. It saves the image name in `.env`. If `FLEET_DAYTONA_IMAGE` is also set in your shell or deployment, update it there, because that value wins.
4. Run `fleet-rlm migrate`. `0033_neon_auth_tenancy` adds `project_members` and assigns every existing project to `fleet:workspace`. `0034_user_accounts` adds users' own keys and model choices.
5. Optional: to adopt multi-user **Neon Auth**, set `NEON_AUTH_BASE_URL`, remove `FLEET_API_BEARER_TOKEN`, and set `FLEET_CREDENTIALS_ENCRYPTION_KEY` so that users can save their keys. Register Fleet's origin as a Trusted Domain and configure custom SMTP.
6. If you're turning on Neon Auth for a public deployment, first make it reachable only by you, and keep it that way until step 7 is done. Start Fleet: `fleet-rlm serve` for a local install, or your existing serving command, with its host and proxy options, for a deployment. Local installs without a login are done.
7. With Neon Auth, sign up, add your subject ID to `FLEET_ADMIN_USER_IDS` and restart Fleet. Then transfer legacy projects with `fleet-rlm auth transfer-projects --from fleet:workspace --to <target-sub>`. Neon Auth accepts new accounts from anyone by default. To restrict access, [close sign-ups](docs/runbooks/operating-fleet-rlm.md#close-sign-ups) before you open Fleet to others.

### Added

- Multi-user authentication backed by **Neon Auth (Managed Better Auth)** with `NEON_AUTH_BASE_URL`, `NEON_AUTH_JWKS_URL` (and `FLEET_NEON_AUTH_*` aliases), `FLEET_NEON_AUTH_REQUIRE_EMAIL_VERIFICATION`, `FLEET_ADMIN_USER_IDS`, and `FLEET_MAX_CONCURRENT_TURNS_PER_USER`.
- Users who sign in with Neon Auth bring their own model provider and Daytona keys, and optional TypeSafe and Tavily keys. Fleet never falls back to the host's keys for them. Accounts in `FLEET_ADMIN_USER_IDS`, and the `local` and `bearer` modes, keep using the host's. See [user-owned credentials](https://github.com/Qredence/fleet-rlm/blob/v0.20.0/docs/designs/user-owned-credentials.md).
  - Users set up their providers, models and Daytona key in Settings. The composer says what is missing until they finish.
  - Their threads run in their own Daytona account, from an image that Fleet builds there.
  - Their providers use official addresses only. Custom addresses, Ollama, vLLM and Neon AI Gateway stay with administrators.
  - New `/api/account` endpoints, and `fleet-rlm auth delete-keys --user <sub>` to erase what a user saved.
- Public `GET /auth-config` (outside `/api/`) and authenticated `GET /api/auth/me` endpoints exposing auth mode and resolved `Principal`.
- Structural private-by-default project isolation via `project_members` (`0033_neon_auth_tenancy`) with uniform `404` responses for foreign resources and zero Postgres RLS dependency.
- Operator CLI command `fleet-rlm auth transfer-projects --from <user-id> --to <user-id> [--project-id <uuid>]` for atomic project ownership handoff (including archived projects, refusing projects with active runs).
- Headless Fluid Functionalism authentication UI (`@neon/auth`), `HashRouter` password-reset landing bridge, single-flight EdDSA JWT refresh without unmounting active SSE turns, and role-aware sidebar/Settings/Memories/Skills UI.

### Changed

- Enforced three mutually exclusive workspace auth modes (`local`, `bearer`, `neon_auth`) at startup; `FLEET_PROVIDER_ADMIN_TOKEN` acts as an optional non-tenant `fleet:admin-token` admin credential in `neon_auth` mode.
- `/api/providers*` manages the caller's own providers for Neon Auth users, and the workspace's for administrators.
- Restricted the workspace's providers, optimization (`/api/optimize*`), workspace settings mutations and operational status (`GET /api/settings` returns `status: null` for non-admins), global Skill install/delete, and global memory mutations to administrators. In `bearer` mode, remote callers always need `FLEET_PROVIDER_ADMIN_TOKEN` for these.
- Global Skill deletion and LLM provider deletion now remove only the target row without cross-tenant blocking or lock inversions; deleted session model overrides fall back to the default model and vanished default Skill pins are ignored at turn admission.

### Fixed

- A project Skill allowlist emptied by deleted Skills stays empty instead of allowing every Skill.
- Reinstalling an identical project Skill succeeds even if a different global Skill was installed under the same name in the meantime.

### Security

- EdDSA-only JWKS verification with single-flight caching, stale-while-revalidate refresh, unknown-`kid` cooldown, and fail-closed `banned`/`banExpires` checks; admin status uses immutable `neon:<sub>` IDs in `FLEET_ADMIN_USER_IDS` (never emails).
- Closed cross-tenant isolation and DoS gaps: global memory provenance redaction (`origin_session_id`, `origin_run_id`, `project_id`), non-admin trace link and billing hostname redaction (including replayed transcripts), pre-auth publication checks, session/membership verification before chat semaphore acquisition, ownership rechecks for turns and saves that waited on a project transfer, and optional per-user active turn concurrency caps (`FLEET_MAX_CONCURRENT_TURNS_PER_USER`).

## [0.19.0](https://github.com/Qredence/fleet-rlm/compare/v0.18.0...v0.19.0)

### Upgrade from 0.18.0

1. Back up the database (for example, with a manual Neon snapshot) and drain older workers before migrating.
2. Stop Fleet and run `uv tool upgrade fleet-rlm`, or `uv pip install -U fleet-rlm` in the virtual environment that holds it (Python 3.14 recommended; Python 3.13 remains supported).
3. Run `fleet-rlm sandbox` to build `fleet-rlm-0.19.0-dspy-3.5.1`, then `fleet-rlm migrate` (`0032_neon_ai_gateway`), then `fleet-rlm serve`.
4. Optional: to enable branch-scoped **Neon AI Gateway** auto-binding, set `NEON_AI_GATEWAY_BASE_URL` and `NEON_AI_GATEWAY_TOKEN` (leaving `FLEET_LLM_API_KEY` and `FLEET_LLM_BASE_URL` unset for chat/sub-LLM auto-binding, and `TYPESAFE_API_KEY` unset for TypeSafe Jev decision auto-binding), or register a `branch_env` Neon AI Gateway provider under **Settings → Providers**.

### Added

- Branch-scoped **Neon AI Gateway** integration (`NEON_AI_GATEWAY_BASE_URL` / `NEON_AI_GATEWAY_TOKEN` and `FLEET_NEON_AI_GATEWAY_*` env auto-bind, plus first-class `neon_ai_gateway` provider dialect with Alembic migration `0032_neon_ai_gateway`).
  - Registers public DSPy 3.5.1 `dspy.lm15` Bearer-auth providers (`neon-anthropic`, `neon-responses`, `neon-chat`) plus built-in `typesafe` to route `/anthropic/v1/messages`, `/openai/v1/responses`, `/v1/chat/completions`, and `/typesafe/v1/systemone` (TypeSafe Jev decision models) over a single branch credential.
  - Supports fork-safe `credential_source: "branch_env"` (default, no `FLEET_CREDENTIALS_ENCRYPTION_KEY` required, blocks per-request host overrides) alongside encrypted `explicit` provider rows, live `/v1/models` capability discovery (`role: "chat" | "decision"`), billing `recovery_url` surfacing, optimizer worker pass-through, and guided `fleet-rlm init` onboarding.

### Changed

- Promoted Python 3.14 as the primary development, CircleCI, and PyPI release runtime (`.python-version`, `.circleci/continue-config.yml`, `.circleci/deploy.yml`) while preserving full Python 3.13 compatibility (`requires-python = ">=3.13,<3.15"`, `backend-py313` CI job, and `backend/snapshot/Dockerfile` remaining on 3.13 for this cycle).

### Fixed

- Prevented unwanted Workspace drawer hijacking and `ResizeObserver` loop warnings on desktop-to-mobile viewport resizes, and contained wide code blocks within the chat rail (`min-w-0`) on narrow mobile viewports.
- Preserved slash-namespaced gateway catalog IDs across cold cache and cache eviction, kept discovered gateway routes stable when floating decision aliases expire, honored explicit `api_mode="responses"` ahead of native Anthropic endpoint detection, and broadened startup catalog warmup to all env-bound Neon AI Gateway roles.
- Preserved `cached_models_json` and `last_tested_at` on metadata-only `branch_env` provider updates, restored clearing saved API keys on existing explicit providers, aligned Settings chat-picker Jev filtering with `ModelPicker`, preserved keyless local endpoints in agent optimization workers, reported both accepted gateway variable names in CLI validation errors, and fixed `fleet-rlm init` namespaced model preservation, `FLEET_NEON_AI_GATEWAY_*` alias cleanup, and stale bare Jev resets when switching to direct providers.

### Security

- Enforced HTTPS for remote Neon AI Gateway endpoints before sending bearer tokens, required an explicit base URL and encrypted token for explicit Neon AI Gateway providers (enforced at both API validation and Postgres `ck_llm_providers_branch_env_shape`), dropped billing `recovery_url` links carrying embedded credentials or unsafe schemes/lengths before surfacing errors, and added `nt_live_*` redaction to secret scrubbing.

## [0.18.0](https://github.com/Qredence/fleet-rlm/compare/v0.17.0...v0.18.0)

### Upgrade from 0.17.0

1. Back up the database (for example, with a manual Neon snapshot) and drain older workers before migrating. Migration `0030_project_only_sessions` permanently deletes standalone sessions (`project_id IS NULL`) and legacy `session`/`global`-scoped fact memories.
2. Stop Fleet and run `uv tool upgrade fleet-rlm`, or `uv pip install -U fleet-rlm` in the virtual environment that holds it.
3. Run `fleet-rlm sandbox` to build `fleet-rlm-0.18.0-dspy-3.5.1` (including the updated `recursive-synthesis` and `xlsx` skills), then run `fleet-rlm migrate` (`0030_project_only_sessions` and `0031_memory_origin_project`), then `fleet-rlm serve`.
4. Re-calibrate the memory gate for its simplified signature by running `fleet-rlm optimize memory` (or tuning it on **Optimization**) and activating the new version.

### Added

- Explicit reviewer-controlled promotion between project and global scope for fact memories (`PATCH /api/memories/{id}` and the `/memories` page), with tiered recall and `origin_project_id` preserved across promotion and demotion.
- Project and global Skill installation (`Install in project` / `Install globally` in file previews) plus `DELETE /api/skills/{name}` for removing unreferenced global skills.
- Project recent-source manifest previews, project-first `/` landing with stale-session recovery and focus restoration, and a `brand` button variant.

### Changed

- Threads belong strictly to projects: `POST /api/sessions` requires `project_id`, and standalone threads are no longer supported across Postgres, FastAPI, DSPy routing/memory, and the UI.
- Upgraded Daytona to `daytona[otel]==2.20.0`, configuring fixed integer-MiB `Resources` (`FLEET_DAYTONA_CPU`, `FLEET_DAYTONA_MEMORY_GIB`, `FLEET_DAYTONA_DISK_GIB`) and honoring `DAYTONA_V2_API_URL`.
- Nested recursive sub-agents now run through DSPy 3.5.1's native sandbox `dspy.RLM(...)` API instead of a custom `spawn_agent` tool, using DSPy's built-in `max_llm_calls` allowance, `rlm_max_depth` enforcement, and root-only isolation for session and project discovery tools. Updated the bundled `recursive-synthesis` skill and agent evaluation dataset to match.
- Migrated the backend strictly onto public DSPy 3.5.1 APIs (`dspy.track_usage`, `dspy.lm15.LMRouter`, `lm.supports_reasoning`, `lm.supports_decision_requests`, `BaseCallback`, and stock `dspy.XMLAdapter(use_native_function_calling=True)`), top-level `daytona.v2` imports, and FastAPI dependency/routing hygiene, removing host-side wire decoding, prompt rewriting, and `dspy.Evaluate` monkey-patching.
- Simplified `MemoryGate` to `worth_saving` + `action` with `MemoryCalibration` v2 criteria-digest validation, tightened dataset verifier validation, and aligned `/api/optimize` ignored-calibration detection with resolved chat models.
- Direct providers whose `/models` API does not publish thinking levels now fall back to the standard `low`, `medium`, and `high` levels whenever DSPy reports `supports_reasoning`; providers publishing levels in `/models` keep their reported lists unchanged.
- Menus and popovers grow from their button, dialogs and sheets open softly and close faster, and sections open and close smoothly. Buttons shrink slightly when pressed, and focus rings appear at once. With reduced motion, only a short fade is left.
- Spreadsheet recalculation in the bundled `xlsx` skill now runs in an isolated LibreOffice profile so formulas recalculate reliably on load.

### Fixed

- Cancelling or timing out a turn while nested `dspy.RLM(...)` sub-agents are active now aborts nested Daytona workers before the root worker and cancels pending cross-thread futures cleanly, avoiding disconnect and shutdown deadlocks.
- Hardened Daytona sandbox reuse and retirement, `PayloadTooLargeError` handling inside `TaskGroup`, `StreamLogEvent` variants, and optimizer `case_loop` startup/shutdown synchronization.
- Hardened global memory approval, preserved `origin_project_id`, and fixed wrapped media data-URI redaction.

### Removed

- Standalone threads, standalone sidebar navigation, and the standalone workspace browser.
- The custom `WorkspaceAdapter`, custom `spawn_agent` host tool, `fleet_rlm.dspy_internals`, and dead pre-0.17 compatibility shims.

### Security

- Updated `pypdf` requirement in `backend/snapshot/requirements.in` to `>=7.4.2` (locked at `7.4.2`).

## [0.17.0](https://github.com/Qredence/fleet-rlm/compare/v0.16.0...v0.17.0)

### Upgrade from 0.16.0

1. Back up the database, for example with a Neon branch. Migration `0026_drop_old_optimizer` deletes the old optimizer's jobs, promotions and datasets, and migration `0027_one_row_per_turn` deletes the stored sub-agent rows. Only a backup brings them back.
2. If you still have skills that releases before 0.16.0 stored on disk, run `fleet-rlm import-installed-skills` with 0.16.0 now.
3. Stop Fleet and run `uv tool upgrade fleet-rlm`, or `uv pip install -U fleet-rlm` in the virtual environment that holds it.
4. Run `fleet-rlm sandbox` to build the image for this version, then `fleet-rlm migrate`, then `fleet-rlm serve`.
5. Open Fleet at the address that `serve` prints. A web app on another address can no longer reach it.

### Added

- The PyPI package includes the web app. `uv tool install --python 3.13 fleet-rlm` is a complete installation, without Node.js or a clone, and `fleet-rlm serve` opens the whole app at one address.
- Projects share files, instructions, knowledge and Skill rules across threads.
- Preview Word, Excel and PowerPoint files, and edit Markdown and Word files in place.
- `fleet-rlm optimize` scores or improves the agent, the skill selector or the memory gate. The rebuilt **Optimization** page does the same, and chats use the version you choose there.
- Decks the agent builds start from a designed template with title, section, bullets, two columns, table, chart and key numbers slides.
- Set `FLEET_DAYTONA_NETWORK_ALLOW_DOMAINS='["github.com"]'` to let new sandboxes clone public GitHub repositories.

### Changed

- Installing the package takes about a third of the disk space, 81 packages instead of 137. It depends on `mlflow-skinny`, the MLflow client, instead of the full package. Chat traces and optimization runs still reach an MLflow server, but an optimization run no longer attaches its training examples and score table there. To keep those files, install with `uv tool install --python 3.13 fleet-rlm --with "mlflow<3.20"`.
- Dependencies stop at the newest series tested with this release, so a new FastAPI or MLflow series can't break an installation.
- The composer is one line until the message needs more room. Type `@` or press the plus button for files, and in a project for its files and other threads, which Fleet reads before it answers. Type `/` for Skills. The `/names` in a message are the Skills it pins, so deleting one unpins it. The list of Skills to tick behind the plus button is gone.
- The model menu lists only the models of the providers added in Settings, each with its provider's logo and name, and holds the thinking effort. Models of the gateway set in the environment no longer appear, except as the workspace default. `GET /api/settings/models` returns each model's `provider` and `dialect`, and no longer returns `catalog_status`.
- Within a turn, the agent sees all its earlier steps. Before, it saw a short excerpt of them and often read the same data again. A long turn sends more input tokens per model call, so use a model with a context window of 128,000 tokens or more. **History max chars** now limits only the earlier turns of the conversation.
- Most Python steps now open with a comment that names the step, and the thread shows it as the step's title.
- When the agent can't read a source you named, its answer says so first.
- A turn's activity shows one row per step, with its code, output, tool calls and model call inside. The row is named after the comment that opens the step's code, or numbered if there is none. Saved threads change too, and load about half as much data.
- `fleet-rlm sandbox` names the reason when Daytona cannot build the image.
- Settings shows newly saved provider keys as `sk-...9a4f`, without the longer prefix such as `sk-proj-`. A key of eight characters or fewer shows none of its characters.
- Opening and closing a folder in the file tree is now animated, unless reduced motion is on.
- Rendering a deck fails with a list of slides when content leaves the page, text overlaps, or a placeholder is empty.
- Starting a workspace retries for up to 30 seconds when Daytona is out of capacity.
- Copying a conversation's files into a new sandbox takes fewer Daytona calls, so its first turn starts sooner.
- Update Daytona to 2.15.0, which sends only sandbox tokens to the sandbox toolbox, never the API key.
- Several internal Python modules are now packages, so import paths such as `fleet_rlm.llm_registry` and `fleet_rlm.opt_datasets` changed. The `fleet-rlm` command and `fleet_rlm.api:app` did not.
- An RLM dataset with a malformed verifier, such as text where a list belongs, stops when a run loads it and names the line and field. Before, such a check compared single characters or failed in every case.
- Registered models are sent under the exact name the provider lists. If you typed a provider's name in front of a model, such as `anthropic/claude-opus-5-6` on an Anthropic provider, remove it.
- The thinking levels offered for a model come from its provider, or from DSPy's model catalog when the provider doesn't publish them, so new models such as Claude Opus 5.6 have them without a Fleet update. Refresh a provider's models once to load them.
- Gemini 3 Pro Preview no longer offers thinking levels. Neither do xAI, DeepSeek and OpenRouter models set only as the workspace default; register the provider under Settings → Providers to get them. DeepSeek no longer offers "none".
- A provider that answers with an empty model list is reported as an error and keeps the models already saved.

- **Refine this turn** is now **Save as procedure**. It takes about 12 seconds with DeepSeek V4.1 Flash. Before, it nearly always stopped at its 30-second limit with that model.
- You approve procedures for every session yourself, web-research ones included. The benchmark some of them had to pass first is gone, with its `POST /api/memories/{memory_id}/evaluate` endpoint. Run migration `0023_drop_memory_evaluations` before starting this version. It deletes that benchmark's past reports.

### Fixed

- `dspy.Predict` and other DSPy modules work in every Python step of a turn. Before, they worked only in the step that first imported DSPy, and later ones failed with "Tool call belongs to a finished execution".
- A turn no longer fails, or spends extra model calls, when DeepSeek V4.1 Flash returns correct Python inside its own tool-call markup or in a plain Python block. Fleet reads the code from that reply. The two retries that asked the model again are gone.
- An optimization job finishes when its MLflow server is down. Before, it retried for over 100 seconds and then failed.
- A Python error in a thread no longer starts with a line of Fleet's own code.
- A long sub-agent request scrolls in its own box, and a long word in a result wraps, so neither stretches the thread.
- Models whose real name starts with their provider, such as `openai/gpt-oss-120b` on a gateway, `openrouter/auto` and `groq/compound`, no longer lose that part of the name.
- A workspace gateway set with an `openai:` model name uses Chat Completions, as one set with `openai/` does.
- A workspace that uses vLLM, or a gateway or local server without an API key, can answer. Before, every model call failed.
- Refreshing a provider loads a gateway's models when the gateway labels them `"type": "model"`, as Anthropic's API does.
- A workspace file named like a Python module, such as `json.py`, no longer breaks file browsing, Python execution, and every later turn in its session.
- A turn that fails while removing its temporary files no longer keeps an answer and files that were never saved.
- An evaluation-only optimization whose sandbox cleanup fails is reported as failed. Before, its progress said it was complete first.
- A frozen RLM candidate can be qualified when a holdout case uses a Skill with supporting files. Before, the run stopped with a configuration mismatch.

### Removed

- Sign in with ChatGPT, with `FLEET_CHATGPT_PLAN_ENABLED`. Add a provider with an API key under **Settings → Providers**.
- The old optimizer: `python -m fleet_rlm.optimize`, `FLEET_OPTIMIZED_PROGRAM_PATH`, `FLEET_SKILL_SELECTOR_PATH` and `FLEET_MEMORY_GATE_PATH`. Use `fleet-rlm optimize`, or choose a version on the **Optimization** page.
- `FLEET_CORS_ORIGINS`. The web app and the API share one address.
- `FLEET_CHAT_MAX_BODY_BYTES`. Chat always accepts requests up to 3 MiB.
- **Recorded trace spans** and **Open in MLflow** in a turn's details, with the `/api/sessions/{session_id}/runs/{run_id}/trace` and `/api/traces/{trace_id}/link` endpoints. Threads no longer need MLflow. Tracing works as before if you turn it on.
- The fixed solver for one microgrid battery scheduling prompt. Requests like it now run like any other task.
- The search box in the sidebar.
- `fleet-rlm import-installed-skills`. To keep skills that releases before 0.16.0 stored on disk, import them with 0.16.0 before you upgrade.
- Datasets stored on a Daytona Volume, with the `DAYTONA_API_SERVICE_KEY` and `FLEET_DAYTONA_DATASET_VOLUME` settings. 0.15.0 was the last release that could save one there. To keep it, copy its file out of the Volume and upload it again before you migrate. Migration `0022` deletes the entries of datasets that are still on a Volume.
- Flex optimization runs and `program_kind` in the optimization API. Flex runs could never be promoted to chat. Migration `0022` deletes them.
- Memory dataset rows that use `turn_exchange` or `should_save`. Use `task`, `answer` and `worth_saving`.
- The step that told RLM programs saved before project workspaces about project instructions. Those programs still load. Optimize again before using them in projects.

### Security

- Update pypdf and PyYAML in the sandbox image, and PyYAML in the backend. Rebuild the sandbox image to apply them.

## [0.16.0](https://github.com/Qredence/fleet-rlm/compare/v0.15.0...v0.16.0)

### Added

- Run the API from the PyPI package with the `fleet-rlm` command. `init` is a guided, four-step setup that writes `.env` and checks Postgres, object storage, Daytona, TypeSafe, and optionally the LLM as you go. `sandbox` builds the Daytona image from the packaged inputs and creates the dataset volume. `migrate` applies migrations, and `serve` starts the API after offering any newer release.
- Support Python 3.14 and ship type information (`py.typed`).

### Changed

- Run operator commands as `fleet-rlm import-installed-skills` and `fleet-rlm resume-session-deletes`. They replace `python -m fleet_rlm.maintenance`.

## [0.15.0](https://github.com/Qredence/fleet-rlm/compare/v0.14.0...v0.15.0) - 2026-11-28

### Upgrade from 0.14.0

- Fleet now uses Daytona v2 sandboxes and private Neon Object Storage. Uploads and published artifacts remain available across sandbox replacement. Browse, preview, and download durable files without starting a sandbox. See [PR #712](https://github.com/Qredence/fleet-rlm/pull/712).
- Before upgrading from Fleet 0.14.0, drain writes, archive needed workspace files, and save a database restore point. Configure the Daytona v2 image and Neon Object Storage, then apply Alembic through head. Revision `0004_daytona_v2_cutover` clears sandbox bindings and file manifests while preserving conversations and memories. Re-upload retained files into the migrated workspace. See [PR #712](https://github.com/Qredence/fleet-rlm/pull/712).

### Added

- Research the web during a turn and refine an existing answer. Fleet bundles PDF, XLSX, and report-writing skills, and existing `spreadsheet-audit` pins resolve to `xlsx`. See [PR #714](https://github.com/Qredence/fleet-rlm/pull/714) and [PR #761](https://github.com/Qredence/fleet-rlm/pull/761).
- Manage workspace model providers in Settings, see the active chat model, and save thinking effort per conversation. Local Fleet chat can optionally connect to a ChatGPT plan. See [PR #761](https://github.com/Qredence/fleet-rlm/pull/761), [PR #762](https://github.com/Qredence/fleet-rlm/pull/762), and [PR #763](https://github.com/Qredence/fleet-rlm/pull/763).
- Launch and monitor optimization jobs from the workspace and inspect candidate and holdout results before promoting artifacts. See [PR #746](https://github.com/Qredence/fleet-rlm/pull/746).

### Changed

- Added routed workspace navigation and a session model picker, expanded the Files panel, and improved chat workspace behavior. Moved HTTP routes into dedicated backend routers. See [PR #710](https://github.com/Qredence/fleet-rlm/pull/710) and [PR #768](https://github.com/Qredence/fleet-rlm/pull/768).
- Bounded and redacted interactive MLflow trace capture. Chat continues during MLflow outages, and the activity panel links to traces once their storage is verified. See [PR #764](https://github.com/Qredence/fleet-rlm/pull/764), [PR #766](https://github.com/Qredence/fleet-rlm/pull/766), and [PR #767](https://github.com/Qredence/fleet-rlm/pull/767).

### Fixed

- Hardened Daytona sandbox startup, worker deadlines, workspace cleanup isolation, and Python stdout streaming. Improved companion skill routing for requests that span several workflows. See [PR #713](https://github.com/Qredence/fleet-rlm/pull/713), [PR #759](https://github.com/Qredence/fleet-rlm/pull/759), [PR #760](https://github.com/Qredence/fleet-rlm/pull/760), and [PR #765](https://github.com/Qredence/fleet-rlm/pull/765).

## [0.14.0] - 2026-11-23

### Added

- Stateless 8-module FastAPI `0.165+` backend (`backend/src/fleet_rlm/`): `config`, `db`, `interpreter`, `skills`, `agent`, `ui_stream`, `api`, and `optimize`, enforced via 6 `import-linter` contracts.
- Neon Postgres 18 schema (`alembic` migrations `0001`–`0003`) with 5 tables (`sessions`, `runs`, `files`, `memories`, `workspace_settings`), `uuidv7()`, PgBouncer transaction-pool compatibility (`prepare_threshold=None`), partial unique index single-writer lock (`uq_runs_one_running_root_per_session`), stale-run reaping, and `tsvector` GIN memory search with relaxed lexeme-overlap fallback.
- Native AI SDK v1 (`x-vercel-ai-ui-message-stream: v1`) `EventSourceResponse` SSE over `POST /api/sessions/{session_id}/chat`, including nested `preliminary: true` child `subagent` and `llm_query` updates.
- Seven read-only `SKILL.md` skills (`chart-visualization`, `data-analysis`, `document-extraction`, `recursive-synthesis`, `scientific-computing`, `skill-creator`, `spreadsheet-audit`) baked into `/opt/skills` in `backend/snapshot/Dockerfile`, selected per turn via TypeSafe Jev (`Noul` + `Choice`) or `@skill` pinning.
- Two-stage post-turn `MemoryGate` + `DistillMemory` consolidation and offline `python -m fleet_rlm.optimize` (`dspy.GEPA` & `dspy.experimental.ReAnchor`) CLI with isolated Neon branch safety guard and external MLflow `3.18.0` tracking.
- Zero-BFF Vite + React 19 + TypeScript + Tailwind v4 + shadcn/ui (Base UI AI Elements) SPA (`frontend/`) with 3-pane workspace layout, `@skill` `ChatComposer`, streaming `PythonToolTrace`, recursive `SubagentTrace`, file uploads/downloads, memory review, and `SettingsDialog`.
- Canonical domain glossary (`GLOSSARY.md`) at the repository root and CircleCI dynamic path-filtering CI (`.circleci/`).
- Preview workspace text, Markdown, images, and PDFs, and install reviewed `SKILL.md` artifacts for reuse across sessions. See [PR #707](https://github.com/Qredence/fleet-rlm/pull/707).
- Record Daytona Python execution, output, failures, and cancellation in MLflow. Add trace-backed DSPy evaluation and GEPA pilot runners. See [PR #707](https://github.com/Qredence/fleet-rlm/pull/707).

### Changed

- Replaced the legacy single-host runtime, `fleet` CLI, and Textual TUI from `0.13.0` with a stateless API + browser workspace architecture.
- Updated the Daytona Python SDK and moved Daytona client and workspace filesystem operations into `fleet_rlm.interpreter`.
- Enforced strict `.env` vs mutable Neon `workspace_settings` boundaries (`GET`/`PATCH`/`DELETE /api/settings`) so infrastructure settings remain read-only.

### Migration

- **Clean database cutover:** `0.14.0` required a fresh Neon Postgres 18 database and dedicated Daytona workspace storage. It replaced the `0.13.0` database layout, CLI, and TUI.
- **Offline optimization:** Always pass an isolated Neon branch to `--database-url` and pin the exact TypeSafe Jev snapshot in `FLEET_DECISION_MODEL` before deploying calibrated `ReAnchor` artifacts.

## [0.13.0] - 2026-11-14

### Features

- Add `fleet doctor` for read-only diagnostics and `fleet snapshot` commands for
  explicit snapshot operations. See [PR #694](https://github.com/Qredence/fleet-rlm/pull/694).
- Persist bounded RLM REPL history per Turn and restore it for later Turns.
  See [PR #694](https://github.com/Qredence/fleet-rlm/pull/694).

### Changed

- Pin DSPy to 3.5.0 and adopt its native typed-decision and `SandboxSession`
  execution contracts; carry calibrated decision state in B2 program artifacts.
  See [PR #694](https://github.com/Qredence/fleet-rlm/pull/694).
- Simplify configuration, sandbox, persistence, optimizer, and API boundaries;
  replace setup-mode server and TUI flows with single-mode FastAPI and CLI setup.
  See [PR #694](https://github.com/Qredence/fleet-rlm/pull/694).
- Retire compiled `fleet-program-b1` artifacts in favor of `fleet-program-b2`;
  rebuild Daytona snapshots as `fleet-rlm-python313-v15` with
  `fleet snapshot build`. See [PR #694](https://github.com/Qredence/fleet-rlm/pull/694).
- Change the default LLM adapter from `chat` to `xml` with `model_type = "auto"`.
  See [PR #694](https://github.com/Qredence/fleet-rlm/pull/694).

### Fixed

- Fence optimizer workers after lease loss and harden sandbox execution, TUI
  cancellation, and local client lifecycle handling. See
  [PR #694](https://github.com/Qredence/fleet-rlm/pull/694).

### Migration

- Older `fleet-program-b1` artifacts are rejected; recreate compiled artifacts
  with the 0.13.0 runtime. Rebuild Daytona snapshots with `fleet snapshot build`.
- The private `/setup` routes and `fleet_rlm/setup.py` are removed. Configure
  runtime setup through the CLI. To retain the previous chat formatting, set
  `adapter = "chat"`; the default is now `xml`.
- Version-12 databases are refused at startup. Version 0.13.0 starts from a new
  schema baseline and does not migrate or restore the old data. Deploy with a
  new empty database schema and Daytona Volume, and keep the prior deployment
  and its data available for history and rollback.

### Validation

- Offline `make check` passed on the source PR with 2,311 tests passed, 2
  opt-in tests skipped, and 85% coverage.
- One live CLI Flex/Daytona smoke test returned 391, persisted its Turn, and
  exported its trace. This is a smoke test, not a broad live compatibility claim
  or a measured performance gain.

## [0.12.0] - 2026-11-12

### Features

- Answer Direct turns for an empty session without provisioning Daytona while
  lease-fenced `workspace_state` is `known_empty`. Hybrid can preview the route
  from the local Skill catalog. Workspace writes, uploads, deletions, Skill
  sync, context selection, and any non-Direct route invalidate the state to
  `unknown` before the Volume is mutated. `provenance_state` stays `unresolved`
  because no sandbox ran. See [PR #692](https://github.com/Qredence/fleet-rlm/pull/692).
- Score saved traces with `fleet eval score`, including
  `--execution-diagnostics-only` under rubric `execution-evidence-v3`. The
  rubric returns a JSON object string and validates booleans, rationales, and
  `span_id=` citations in Python. Repeatable `--registered-scorer` with
  `--scorer-experiment-id` loads trusted registered scorers and cannot be
  combined with diagnostics-only scoring. Benchmark traces tagged
  `fleet.benchmark.*` stay out of curation. See
  [PR #692](https://github.com/Qredence/fleet-rlm/pull/692).
- Add Improve rescore and replay jobs, per-split results, optional comparison
  narration, an Improve screen, a global program, and the `/improve` API.
  Rescore judges historical executions without attributing them to the
  installed program. Replay measures the installed program in isolated
  rollouts. Opt-in automatic optimization records `trigger=auto` and still
  requires explicit human approval before installation. Synthetic jobs are
  refused before startup. See [PR #690](https://github.com/Qredence/fleet-rlm/pull/690).
- Route automatically through Direct or RLM while preserving explicit Flex.
  Required Skills are admitted with bounded full preloads and replay-v2 source
  identities. Completed intent receipts replay before source capture, and new
  admission is serialized with cancellation (`3a93130e4`).
- Persist native leaf and delegating action policies in root DSPy state and
  materialize isolated child RLMs from that learned state. Policy schema and
  runtime model ownership are validated across serving and isolated
  reconstruction, with additive legacy migration (`caaa9e45f`).

### Changed

- Default unset root and sub models to DeepSeek Flash. Explicit shared and role
  model overrides remain in force, and reflection, judge, endpoint, and
  credential inheritance are unchanged (`997915491`).
- Use Daytona SDK `0.231.0`, with the matching API clients and required
  Pydantic dependencies. Settings alias validation stays restricted to string
  keys (`b1b06cd42`). This release does not move that pin again.
- Declare native Unity Gateway token compatibility through public DSPy provider
  declarations for `max_tokens` requests, while retaining ordinary OpenAI wire
  behavior. Endpoint bindings stay isolated and credentials stay LM-owned
  (`c0af81f08`).
- Apply Store migrations 11 and 12 on startup: global optimization runs, then
  global settings. See [`src/fleet_rlm/store.py`](src/fleet_rlm/store.py).

### Fixed

- Drain a disconnected turn before releasing the session lock. Nonterminal
  activity handoff stays bounded and does not block execution or cleanup;
  terminal delivery keeps its backpressure (`2dfda9427`).
- Require confirmed isolated rollout cleanup before publication. Cleanup
  uncertainty is latched outside native scoring, admitted attempts drain before
  publication, and the primary error is preserved across SIGINT during
  teardown (`d355b841d`).
- Inherit omitted `[llm.judge]` credentials from the base `[llm]` connection
  for `openai:/` judges. Online scorer reconciliation can retire legacy v3
  schedules and require completed root spans. See
  [PR #692](https://github.com/Qredence/fleet-rlm/pull/692).

### Migration

- Existing databases apply schema 12 on startup. No manual SQL is required.
- Do not attach a new schema to a Daytona Volume that already holds Session
  subtrees. A new Session is recorded `known_empty` without listing that
  Volume. See [PR #692](https://github.com/Qredence/fleet-rlm/pull/692).
- Configurations that omit root and sub models now resolve to DeepSeek Flash.
  Explicit model settings are unchanged.
- No live-provider runs or measured performance gains are claimed by this
  release. Offline checks only.

## [0.11.0] - 2026-11-06

### Features

- Add role-scoped OpenAI-compatible endpoint, credential, and adapter settings,
  including provider-agnostic `LLM_BASE_URL` and `LLM_API_KEY` configuration.
  See [PR #672](https://github.com/Qredence/fleet-rlm/pull/672).
- Support bounded workspace-context inlining for explicitly selected direct
  execution, with character and truncation accounting; retain context-bearing
  triage routing constraints. See [PR #672](https://github.com/Qredence/fleet-rlm/pull/672).

### Changed

- Use native DSPy configuration and role adapters; expand benchmark evidence
  handling and correct setup discovery, MLflow port validation, and Store
  compatibility. See [PR #672](https://github.com/Qredence/fleet-rlm/pull/672).
- Add staged automatic release detection, PR-based changelog drafts, serialized
  PyPI publication, and GitHub Deployment reporting. Activation requires the
  credential and integration acceptance steps in the CircleCI release runbook.

### Fixed

- Preserve CircleCI test, coverage, and canary diagnostics when checks fail;
  cache the verified SonarScanner distribution and improve GitHub CLI bootstrap.
  See [PR #667](https://github.com/Qredence/fleet-rlm/pull/667) and
  [PR #668](https://github.com/Qredence/fleet-rlm/pull/668).

### Migration

- Migrate model configuration to schema version 5 and role-scoped settings;
  remove the abandoned `[models]` and `[connections]` tables. Follow
  [the DSPy migration guide](DSPY_MIGRATION.md) before upgrading an existing
  configuration. No live-provider or performance gains are claimed by this release.

## [0.10.0] - 2026-11-01

### Changed

- Bump the package, OpenAPI document, and installed metadata to `0.10.0`.
- Share one 25 MB workspace-file ceiling across the settings model, HTTP schemas, route
  handlers, and the sandbox `Workspace` helper instead of restating the literal.
- Rely on `mlflow[databricks]` for `databricks-agents`; the direct declaration duplicated
  a range the extra already pins.
- Archive completed and retired planning documents under `docs/archive/`. The PRD pack,
  the two retired LongCoT runbooks, and their acceptance reports now state what shipped
  rather than what was proposed.
- Correct stale documentation facts: `docs/index.md` named config schema 3 (the loader
  enforces 4) and claimed a legacy terminal package; `source-layout.md` undercounted
  implementation modules; `SECURITY.md` named `0.7.x` as current.
- Throttle stale-run recovery on polled reads to one attempt every five seconds. Each
  attempt took a database connection, the global advisory lease, and two ledger scans, and
  the TUI polls two endpoints every second. Startup, admission, review, and shutdown drain
  still reconcile immediately.

### Removed

- `optimize.gepa._check_run_cancelled`, an unwired wrapper whose two underlying checks
  remain live, and the tests that exercised only it.
- `optimization_runs.parse_event`, an unconsumed decoder; the serving process drains worker
  stdout by design and never parses it. Encoder coverage is unchanged.
- `.gitignore` negations whose targets no longer exist, plus duplicated patterns.

## [0.9.0] - 2026-10-28

### Changed

- Consolidate the backend from 70 to 61 Python files. Native compiled-state loading
  lives with engine assembly; usage callbacks live with observability. Store, setup,
  and snapshots are single modules; release checks live in the repository script.
  SessionRuntime directly owns memory/history/Turn-record policies using a shared Store.
  See [source layout](docs/reference/source-layout.md).
- Retain native DSPy signatures, traversal, GEPA, evaluation, and explicit RLM children.
  Isolated replay construction/execution, artifact identity/reporting, and dataset
  identity now live with their respective owners. No SQL or saved-state key changes.
- Pin DSPy support to the verified 3.4.1 facade protocol; resolved dependencies are unchanged.
- Share inclusive validation-ratio bounds (0.1–0.5, default 0.35) across entry points.
  Unusable curated splits, especially missing critical holdout, fail before search.
- Expand approval-source identity to cover runtime, Store review selection, replay,
  snapshot requirements, and bundled Skills, including relevant file additions/deletions.
  Historical evidence remains readable; incompatible evidence cannot install.
- Pass typed TUI launch/review actions directly to existing operations, preserving
  unresolved request IDs, retry behavior, and lifecycle rendering.

### Fixed

- Keep CircleCI jobs on their requested Python version across setup, tests, and
  subprocesses; remove dependency installation from test discovery.
- Run blocking SonarQube analysis with full Git history and full-suite coverage.

- Supply omitted outer-Flex RLM limits at native construction without editing candidate
  source or rebinding state. Explicit values, aliases, expanded kwargs, model roles,
  aggregate host budgets, and deeper/explicit-child limits retain their contracts.
- Match complete signed decimal/exponent numeric tokens instead of partial numbers.
  Equality is exact, with grouped thousands separators; the shared scorer advances to
  `fleet-metric-v10`, requiring reevaluation of earlier candidate evidence.
- Derive changed-component names and display records from one membership-aware comparison;
  a newly added empty component counts as changed. Paired validation is not skipped.
- Generate remote workspace roots and Skill limits from their existing host owners.
- Preserve ordinary child failures as parent-visible values, route-credential redaction,
  separate gold labels, and monotonic routing-budget gauges from the earlier branch work.
  Trace assessments remain v7 and approval policy remains version 6.

`fleet_metric` retains its five positional GEPA arguments, optional program-trace
feedback, and Prediction score/feedback/objective result. This consolidation introduces
no early no-candidate completion, automatic installation, durable cleanup recovery, or
measured workload improvement.

## [0.8.1] - 2026-10-23

### Added

- Textual `@` suggestions find local files and directories by nested basename,
  alongside cached workspace files. Submitting attaches selected content to unique
  workspace paths. Directory uploads preserve structure, skip ignored/hidden files
  and symlinks, and enforce file-count and size limits. Browsing never uploads.
- Per-Turn `timeout_seconds` overrides and client-local `/timeout` controls. The
  shipped deadline remains 900 seconds; explicit `0` disables only Fleet's deadline,
  preserving Daytona's provider lifecycle bounds.
- Advisory execution progress and status, plus recorded deadline, duration, cleanup,
  live root identity, and snapshot provenance across traces and stored outcomes.
- Repository-owned snapshot definition, build/verification tooling, resource preflight,
  and observational reporting of missing optional packages.

### Fixed

- Textual command suggestions now scroll through all matches, keep the highlighted
  row visible at narrow widths, and support keyboard, page-key, and mouse selection.
  Enter completes partial choices before execution; Escape keeps the menu dismissed.
  Rapid typing and arrow/Tab navigation stay ordered instead of accepting stale choices.
  Cursor-only navigation refreshes `@` suggestions when returning to an earlier mention.
- Input history preserves unsent drafts and does not reopen slash suggestions while
  browsing. Down no longer clears a fresh draft.
- Command menus include nested argument choices and local/workspace paths. Transfer
  commands quote and parse filenames containing spaces; configuration aliases expose
  their supported submenus. Enter preserves exact workspace paths and free-form
  transfer destinations instead of replacing them with a prefix match.
- Failure, cancellation, and deadline paths coordinate one teardown and fence late
  successful host replies. Disconnects after an observed outcome preserve a successful
  Turn's warm root; transport failures with unknown execution outcomes remain failures.
- New Turns and replays with deadline policy but incomplete snapshot fields report
  `unresolved` provenance; historical records remain readable as `pre-provenance`.
- Nested local-path searches reuse their bounded index in one-minute windows instead
  of rebuilding it every three seconds. Explicit-path browsing remains available.
- Locked GitPython and OpenTelemetry dependencies are updated to patched versions
  (3.2.1 and API/SDK 1.45.1 respectively), preserving the existing narrow audit exception.

### Changed

- Sandbox host-call waiting derives from the remaining Turn deadline instead of a
  fixed 600-second cutoff. Deadline-free Turns explicitly send `run_code(timeout=0)`.
- **Breaking:** environment/TOML snapshot selection is removed in favor of the
  repository-owned definition. Configuration identities change; dependent GEPA
  approval evidence requires revalidation.
- Ruff lint and format checks include benchmark notebooks. Their path bootstrap runs
  before configuration imports, with live execution and judging disabled by default.
- Runtime, API, CLI, architecture, and contributor guidance now describe the current
  lifecycle contracts; the obsolete audit plan is retired.

## [0.8.0]

### Fixed

- Evaluation CLI diagnostics name the selected MLflow backend's supported experiment
  setting instead of a retired environment variable.
- Generation usage derives missing totals from complete per-call input/output
  receipts before native DSPy rollup, keeping trace spans and stream events aligned
  without double-counting or combining incomplete receipts into an invented total.

- The shipped root LM caps output at `max_tokens = 16384` (`[llm.root]`), bounding runaway
  reasoning on the RLM route. Measured effect on the Pi-digit task is not yet verified live.
- Selected dataset handles cross native Flex's JSON boundary through DSPy's
  custom-type restoration, retaining native RLM's one-time file-view setup and
  the existing persisted descriptor. Metadata checks no longer download files.
- Output-compliance diagnostics judge complete bounded task/answer fields and
  reject incomplete evidence; diagnostic assessment version is now v5.
- API shutdown still attempts owned Store closure and trace flushing after a
  registry cleanup failure. Explicit invalid `fleet serve --port` values are
  rejected instead of silently using the default port.

### Added

- `DELETE /sessions/{session_id}` stops a Session's sandbox, releases its lease, and drops its
  in-process runtime (history is kept); 404 without a runtime, 409 while a Turn runs.
- Turn traces now carry `client_request_id` (the Turn id) and `fleet.*` tags (execution mode,
  idempotency key, configuration digest, route).
- Sandbox host calls fail with `TimeoutError` inside the sandbox after 600s (bounded by the
  execution timeout) instead of stalling until the Turn deadline.
- Shared learned notes: root sandboxes mount `FLEET_SHARED_NOTES_SUBPATH` (default
  `shared/learned-notes`) at `/learned`. Each committed Turn's learned note is written there
  as an unreviewed, redacted file, and later Sessions see the newest summaries in their memory
  summary as hints to verify. Empty disables the mount.
- `sandbox.exec` MLflow spans record `host_calls`, the bridged host calls made during that exec.
  An exec that bridges host calls contains the host work it waits on, so sum sandbox compute
  from root spans only.

### Changed

- Native nested code-agent manifests now reflect their permitted child inputs.
  Root traces and Turn records distinguish retained artifacts from content
  created or modified during the Turn. TypeSafe decision usage is receipted on
  manual spans, with missing totals derived from known input/output counts.
- Shared instructions request explicit imports and a short submission action;
  these are model guidance rather than enforced latency guarantees.
- Turn preparation gathers file digests, shared notes, and a probed sandbox environment line
  (Python version, installed/missing numeric libraries, the int-to-str digit limit) in one
  remote exec, and Skill sync uploads changed files in one batch. Only selected replays
  download file bytes, and they must match the digest. The environment line is appended to
  `memory_summary` as a hint for code agents; avoiding redundant probes remains
  model-dependent behavior.
- Child input copy validates, downloads, and uploads all files in one batch per side (4
  Daytona operations instead of 4 per file). Input receipts are recorded only after the whole
  batch lands.
- Shared learned notes are deduplicated (word-overlap ≥ 0.5 with a newer note) and capped at
  eight, and are labelled as never a verification reference. `STOPPING_RULES` now says a
  value that only matches a note is unverified. This changes the baseline FleetTask
  instructions, so evidence measured against the previous baseline is not comparable.
- `STOPPING_RULES` treats validating a method on known values as the supporting check for its
  target and forbids recomputing the target with different parameters (another baseline
  instruction change).
- Session routes that need the Session lock (mode, context, memory, Skills, workspace files, model
  selection) now answer **409** after 2s instead of holding a threadpool worker for the whole Turn.
- Sandbox state is refreshed from Daytona before each Turn, so a sandbox auto-stopped while idle is
  restarted instead of failing the Turn. Idempotent Daytona calls retry transient failures with
  jittered backoff; `run_code` is never retried.
- Turns pass their MLflow experiment with the root span instead of calling `set_experiment` per Turn.
- `commit_turn` requires a `turn_id`, so the connection retry cannot store a Turn twice. Pooled
  Postgres connections are recycled at 50 minutes (Lakebase tokens last an hour) and checked on
  checkout; a dropped Session lease is re-acquired on a fresh connection.
- GEPA rollouts share one set of LMs per run and one judge per judge LM instead of rebuilding them.
- Removed the unused `databricks-agents` dependency.

- The wheel ships a `py.typed` marker, so type checkers use Fleet's inline annotations. The
  sdist now contains only source, tests, config, docs, and scripts.
- **Breaking:** one route vocabulary, `direct` / `flex` / `rlm`, replaces the triage labels
  (`direct_cot`, `single_rlm`, `delegated_rlm`) and the effective routes (`direct_cot`,
  `flex_pipeline`, `deep_rlm`) in triage, `triage_decision` and `turn_complete` events, stored
  Turns, scorers and `fleet eval label --route`. Old names are still read from existing gold
  labels, traces and stored Turns. Compiled programs tuned against the old triage labels should
  be re-optimized.
- The terminal client is `fleet_rlm.tui` (prompt loop, a slash-command table that also drives
  `/help` and completion, and event rendering); `cli.py` keeps only the `fleet` entry point.
  `/help` now shows command arguments, which Rich markup used to strip (`/mode [rlm|flex|hybrid]`
  rendered as `/mode `).
- The API is a package: `fleet_rlm.api` (`create_app`, dependencies, schemas, one router per area,
  the Turn event stream), `fleet_rlm.session` (Session runtime and registry) and
  `fleet_rlm.engine.turn` (one Turn end to end). Routes are sync `def` handlers using `Depends`;
  only the Turn stream is async. Every route declares a response model, so `openapi.yaml`
  documents all 26 responses. `fleet_rlm.server` and its module-level `app` are removed.
- Sandbox Python runs on Daytona's native `code_interpreter`: one context per namespace, one
  `run_code` per execution, host-tool calls and results as stdout marker lines, replies through
  `fs.upload_file`. The in-sandbox HTTP daemon, its bearer token, execution registry,
  `/exec/status` polling and the host poll thread are removed (`interpreter.py` 1,547 → 1,005
  lines). Output is captured per execution because Daytona drops the websocket on bursts of
  small writes. `fleet_turn` spans record `sandbox_transport` instead of `daemon_protocol`.
- PostgreSQL access goes through one `fleet_rlm.store.Store` over a `psycopg_pool` connection pool
  (new dependency `psycopg-pool`), opened in the background at startup. Every SQL statement,
  including the raw SQL that was in the `/sessions` and `/history` routes, lives in the Store.
  Pooled connections are autocommit, so a read is one round trip: `GET /sessions` on Lakebase
  went from about 1.2 s (a fresh connection per call) to about 0.12 s. A connection that Lakebase
  closed while idle is retried once.
- Optimization code lives in `fleet_rlm.optimize` (artifacts, dataset, metric, scorers, evaluation,
  benchmarks). The optimizer script is now `fleet optimize --session <id>` (`make optimize` and the
  TUI `/optimize` use it). Compiled programs load through one `CompiledProgramFile`, which also
  accepts artifacts saved from the `IsolatedFleetProgram` wrapper. `compile_and_evaluate_fleet`
  (unused) is removed.
- All DSPy signatures live in `fleet_rlm.engine.signatures`; the stopping rules have one source,
  shared by the task instructions and the sandbox execution instructions. The GEPA and
  evaluation judges share one `AnswerJudge` signature.
- MLflow defaults to the local server: `FLEET_MLFLOW_MODE=local` (default) sends `fleet serve`,
  `fleet eval` and optimizer traces to `http://127.0.0.1:5001` (`fleet-rlm-dev` / `fleet-rlm-eval`)
  and ignores `databricks://` URIs and workspace experiment paths left in `.env`. Unity Catalog
  trace settings are validated only with `FLEET_MLFLOW_MODE=databricks`. `fleet serve` warns and
  runs untraced when the local server is unreachable. The config view reports `mlflow_target`.
- The default MLflow judge is `openai:/system.ai.deepseek-v4-1-flash` through the AI Gateway.
- Invalid configuration exits with a one-line `fleet: error: invalid configuration: …`.
- Execution traces include bounded code/results, runtime identity, retry counts, and
  remote Python errors, including errors DSPy corrects before successfully submitting.
- Stopping guidance asks DSPy to submit on the next action once supporting checks agree;
  a focused offline trace evaluation checks unnecessary verification.

- The RLM signature asks the model to stop once one independent check supports the answer, and
  to copy figures from sandbox output instead of retyping them.

- Remove the unenforced `rlm.max_provider_attempts` setting. Older configuration
  files containing it now fail with an actionable migration message. DSPy owns
  provider retries; Fleet retains its enforced iteration, tool, child, output,
  deadline, and finalization limits. Wrap-up begins on the final RLM iteration,
  and finalization exhaustion is reported under its own budget dimension.
- Connect the shared admission ledger to the absolute Turn deadline, preserve
  the root finalization reserve, and close root/child admissions before owned
  cleanup drains. Isolate DSPy JSON/iteration compatibility in `rlm/adapter.py`
  with explicit invocation finalization policy and direct LM-copy tracing.

## [0.7.11] - 2026-10-05

Fleet RLM 0.7.11 aligns the execution and web stacks with current upstream
releases, while keeping telemetry ownership in Fleet and handling Daytona's
new sandbox queue-timeout and spot-eviction errors explicitly.

### Changed

- Upgrade Daytona to 0.220.0, FastAPI standard to 0.142.2, PostHog to
  7.63.0, and Ruff to 0.16.10. Preserve Fleet-owned observation by explicitly
  disabling FastAPI native telemetry and automatic exporter configuration.


### Removed

- **Change:** Removed `DeadlineLMProxy` and the deprecated
  `dspy.BaseLM.forward`/`aforward` and OpenAI-style `messages=` interfaces it
  relied on, ahead of their removal in DSPy 3.5. Fleet's role LMs are now stock
  `dspy.LM` instances on the native `lm15` engine, copied per Turn so history and
  usage stay Turn-scoped.
  **Outcome:** No deprecated DSPy LM interface remains, and message-scoped
  deprecation filters plus an AST guard keep them from returning. This retires
  per-Turn LM wall-clock deadlines, `TurnBudget` provider-attempt admission, and
  the `llm.<role>.timeout_seconds` role-timeout ceiling: `turn_timeout_seconds`
  is now the only wall-clock bound on a Turn, and `rlm.max_provider_attempts` is
  still a validated key but no longer bounds provider spend. Turn-scoped trace
  identity and the shared finalization ledger, including root-only finalization
  capacity, are preserved.
- **Change:** Removed the `phase4-campaign`, `phase4-campaign-a` and
  `phase4-campaign-b` profiles, whose benchmark scripts had already been retired,
  and regenerated the profile matrix.
  **Outcome:** Five profiles remain. The removal also drops the only committed
  policy in which `max_provider_attempts` (2) did not exceed
  `finalization_attempts` (2), which had made the adapter's exploration-exhaustion
  check true from the first action of every Turn under that profile.

### Changed

- **Change:** Provider retries are now owned by DSPy's native `num_retries` with
  exponential backoff rather than Fleet's immediate-retry loop, and the adapter's
  wrap-up directive is keyed to the RLM iteration count rather than a wall-clock
  reserve.
  **Outcome:** `wrap_up_summary` no longer reports `wrap_up_remaining_ms`, and
  parse repair and wrap-up correction are separate, mutually exclusive attempt
  ceilings rather than one shared ceiling.

### Fixed

- Marked the dedicated `tests/packaging` suite so the release package gate
  selects and runs its installed-artifact contracts instead of deselecting all
  tests.
- Removed documentation links to the retired benchmark guides and behavior
  freeze so the repository's documentation checks reflect the retained files.

## [0.7.10] - 2026-09-27

Fleet RLM 0.7.10 updates its execution stack to native DSPy 3.4 and Daytona's
direct asynchronous SDK. Sessions keep their history and workspace continuity
across Daytona runs, while recursive child work stays bounded and can report
progress and preserve partial results.

### Highlights

- Run the native DSPy RLM with Daytona's direct async client and filesystem
  operations.
- Preserve Session continuity across Daytona runs and bound recursive child
  execution, with progress updates and partial results when child work fails.
- Improve workspace and tool reliability with bounded reads and outputs, and
  strengthen Daytona cleanup behavior.
- Keep the FastAPI SSE contract aligned with the maintained Fleet TUI.
- Refresh the `daytona-recursive` profile guidance for Alibaba DashScope (MaaS)
  and three provider retries; correct local health probes to use `/health`.

## [0.7.9] - 2026-09-15

This release follows 0.7.8 with the merged codebase-simplification work,
dead provider-callback removal, and Phase 6 promotion-gate follow-through
already on `main`. Package metadata now points documentation at
`https://docs.qredence.ai/`. Managed provider, database, and production
certification gates remain explicitly scoped in the repository's validation guidance.

### Changed

- Removed unused package barrels, Daytona admission re-exports, and dead
  provider root-callback helpers after the #532 ownership consolidation.
- Unified remaining lifecycle ownership onto runtime-owned seams, moved
  session archive and prewarm into composed services, and kept idle-stop
  from retiring a sandbox while a Turn still holds it.
- Normalized HTTP errors, isolated analytics, and gated binds; capped
  DeepSeek judge output so local GenAI eval stays under OTPM.
- Completed Phase 6 promotion-bundle, rollback, deletion, and blocked-
  decision gates with content-free GEPA evidence and reproducible release
  identities.
- Pointed `pyproject.toml` documentation URL at `https://docs.qredence.ai/`.

## [0.7.8] - 2026-09-14

This release carries the Phase 5 operational-certification follow-up from
`chore/phase5-operational-certification`. It records bounded MLflow and
warm-pool checks, hardens attachment and Daytona canary handling, reconciles
snapshot and lease policy, and updates the recorded runtime evidence. Managed
provider, database, and production certification gates remain explicitly
scoped in the ledger.

### Changed

- Recorded the bounded MLflow operational checks while preserving nullable
  provider telemetry and experiment ownership boundaries; the warm-pool check
  remains blocked by provider endpoint availability, with no pool mutation or
  warm-hit certification claimed.
- Hardened attachment storage error classification and bounded canary upload
  retries, including volume-less SemanticChild isolation handling.
- Reconciled live canary policy with the shipped recursion defaults: the
  `daytona-recursive` default enables recursion, while comparison profiles
  remain independently configurable.
- Marked PostgreSQL query-plan certification cases async and refreshed Phase 5
  evidence and configuration guidance.

## [0.7.7] - 2026-09-12

This release carries the `fix/adr006-runtime-continuation` work: ADR 006 runtime
simplification, Phase 4 ablation harnessing, live certification receipts, and
follow-up RLM/Turn fixes. For effective runtime policy, use
`config/fleet.toml` and the [configuration reference](docs/reference/configuration.md).
For migration progress, scoped evidence, and certification status, use the
[runtime evidence](docs/reference/performance-budget.md). Phase 3
complete-MVP remains **uncertified** on the committed Root model.

### Added

- **Change:** Added the Phase 4 four-arm ablation campaign routed through the
  public FastAPI transport (`scripts/benchmarks/phase4_campaign.py`,
  `run_phase4_campaign.py`, `phase4_api_server.py`, `phase4_api_client.py`)
  with explicit `phase4-campaign` / `-a` / `-b` profiles, partial-live slice
  support, and deterministic admission gates.
  **Outcome:** Arms A/B/C/D run as isolated API processes with profile-only
  behavior differences; live trials link MLflow root trace identifiers and
  retain cleanup receipts.
- **Change:** Added operator certification and evidence lanes for MLflow,
  PostgreSQL contention, Daytona SDK contract, Phase 3 receipt attachment,
  MLflow campaign recording, P2.7 reduced-snapshot verification, warm-pool
  management, Lakebase preflight, database head inventory, and SQLite→Postgres
  migration.
  **Outcome:** Local and disposable certification targets produce sealed,
  content-addressed receipts without mutating deployed infrastructure.
- **Change:** Added Session-bound MLflow trace feedback
  (`POST /api/sessions/{session_id}/traces/feedback`) with TUI client support.
  **Outcome:** Operators can record human assessments on traces owned by a
  Session without exposing provider secrets through the public API.
- **Change:** Added warm-pool ownership persistence, binding-generation lineage,
  database preflight checks, stale-binding recovery, and shared
  `tests/support/*` certification fixtures.
  **Outcome:** Daytona capacity campaigns, binding rotation, and live suites
  share one contention-safe persistence model and reusable test doubles.
- **Change:** Added delegation telemetry on SSE usage plus bounded prior-turn
  spend accounting, and backfilled Turn token usage from LM histories when
  provider callbacks omit totals.
  **Outcome:** Stream usage and receipts reflect native `llm_query` /
  recursive-child work more accurately during ablation and live runs.

### Changed

- **Change:** Replaced the resident Session runtime registry with fresh
  per-Run DSPy program construction; unified recursive scheduler ownership;
  localized Daytona cleanup; scoped active lease claims to the session manager;
  and made the retained broker path the sole production code-execution owner.
  **Outcome:** Cross-Turn correctness depends on committed history, PostgreSQL,
  and the Workspace Volume rather than a resident Python/DSPy object graph.
- **Change:** Applied P4.6 policy after the 144-trial ablation:
  `[defaults.rlm] recursion_enabled = false`. Native `llm_query` remains the
  semantic delegation path; Fleet child RLMs (`rlm_query`,
  `rlm_query_batched`) stay available when an explicit profile re-enables
  recursion.
  **Outcome:** The committed default no longer offers recursive children; Phase
  4 arms still exercise them through campaign profiles only.
- **Change:** Refreshed `ARCHITECTURE.md`, runtime documentation, implementation
  plan, setup guides, and repository agent instructions for the broker-only
  production path, fresh-per-Run programs, Phase 4 transport boundary, and
  dated live receipts.
  **Outcome:** Documentation distinguishes implementation from certification
  and records Phase 3/P4.5/P4.6 evidence without claiming closed gates.
- **Change:** Root instructions now require named workspace writes before
  `SUBMIT`, copy request-specified Sub-LM prompts verbatim (`long-context`
  2.0.1), wrap up on the last iteration without burning mid-turn empty
  attempts, and keep parse traces from inventing false reasoning flags.
  **Outcome:** Complete-MVP steering no longer treats verification helpers as
  license to skip `append_workspace_text` / `publish_workspace_artifact`; live
  recerts on the current Root still did not pass (see ledger).
- **Change:** Keep native Sub-LM HTTP timeouts at `llm.sub.timeout_seconds`
  as a hard ceiling after `bind_turn_deadline`; remaining Turn time may only
  shrink it, and provider retries share that ceiling so packed `llm_query`
  then concurrent `llm_query_batched` cells can finish under
  `rlm.execution_timeout_s` without stacking a full role timeout per retry.
  **Outcome:** Native `llm_query` no longer inherits Root-scale HTTP waits
  after Turn copy. This does not certify Phase 3 complete-MVP.
- **Change:** Hardened runtime cancellation fencing, Turn execution evidence
  validation, Daytona diagnostics, host-tool broker submit paths, and benchmark
  evaluation coverage.
  **Outcome:** Detached work cannot continue mutating Fleet state after Turn
  settlement; campaign and live lanes emit auditable cleanup and usage evidence.

### Fixed

- **Change:** `scripts/live_daytona_verify.py` now reads B5 durability evidence
  from `.fleet-evidence/receipts/p35d/` instead of the stale clean-backend
  asset path.
  **Outcome:** Lane 1 durability can pass without blocking Lane 2 MVP proof on
  a missing receipt file.
- **Change:** Phase 4 campaign admission skips empty control-case uploads,
  confirms vacuous cleanup for pre-turn HTTP 400 responses, and supports
  `--continue-from` for halted rows; evidence parsing now matches real backend
  SSE streams.
  **Outcome:** The 144-row continuation completed with cleanup confirmed; the
  original 109-row halt on `http_400` empty attachments is resolved.
- **Change:** Isolated P2.7 live snapshot evidence into dedicated verification
  lanes and gated workspace SDK substitution parity.
  **Outcome:** Reduced-snapshot probes and SDK doubles cannot masquerade as
  live Daytona certification.

### Removed

- **Removed:** The in-tree native interpreter production path
  (`src/fleet_rlm/daytona/native_interpreter.py`), native composition context,
  duplicate `runtime/daytona` package, resident `session_runtime.py` registry,
  and `scripts/benchmarks/run_native_long_context.py`.
  **Outcome:** Broker-backed execution is the sole maintained code-execution
  implementation; native process containment remains a provider no-go recorded
in the corresponding runtime evidence.

## [0.7.6] - 2026-09-04

### Changed

- **Change:** Reduced DSPy RLM and Daytona broker overhead with pooled HTTP,
  bounded long-polling, tighter root budgets, and bounded broker execution
  metrics.
  **Outcome:** Host-tool and output polling avoid fixed per-request delays while
  retaining trace and benchmark receipts for performance diagnostics.
- **Change:** Hardened bundled Skill discovery to ignore directories without a
  `SKILL.md` manifest and expanded focused performance validation coverage.

## [0.7.5] - 2026-08-29

### Changed

- **Change (P42):** Established a versioned Session-state contract and ADR
  distinguishing durable committed conversation, resident interpreter state,
  per-Turn DSPy `REPLHistory`, and durable Workspace/Memory state.
  **Outcome:** The state guarantees are explicit: committed History survives
  runtime recovery, while failed, cancelled, timed-out, and uncommitted work
  never becomes conversation state.
- **Change (P42-P44):** Made complete committed Session History the canonical
  input to every Root Turn through `dspy.History`, with the stable
  `request`/`answer` record shape and checkpoint-bound materialization.
  **Outcome:** Later Turns can inspect the full prior conversation without
  relying on six-item previews or the history Tool; previews and
  `read_session_history` remain compatible navigation surfaces.
- **Change (P44):** Added History to the default and custom Skill Signatures,
  retained bounded `session_context` metadata, excluded private reasoning,
  Python source, raw Tool results, provider messages, failed output, and
  uncommitted candidates, and preserved idempotent replay semantics.
  **Outcome:** Conversation state advances only after durable commit and is
  isolated by Session.
- **Change (P45):** Introduced a Session-scoped Root runtime keyed by the full
  Workspace-plus-Session tenancy scope, with program fingerprints covering
  DSPy configuration, Signature, Tools, Skills, recursion policy, budgets,
  output contract, and interpreter compatibility.
  **Outcome:** A healthy compatible Session reuses one native RLM, caller-owned
  interpreter, and Root Sandbox across sequential Turns; incompatible state
  rotates without losing durable History, Workspace, or Memory.
- **Change (P45):** Added one execution lane per Session, worker/thread
  affinity, namespace reconciliation, current-Turn Tool installation, and
  stable authorization-aware Tool proxies.
  **Outcome:** Same-Session calls cannot overlap, different Sessions remain
  concurrent, stale capabilities fail closed, and clean Turns retain ordinary
  Python variables without retaining prior Run authorization.
- **Change (P46):** Contracted the DSPy kernel around native `dspy.RLM.acall`
  through focused `program`, `runtime`, `result`, `events`, and compatibility
  seams, isolating exact-version and private-DSPy adaptations.
  **Outcome:** Fleet owns preparation, validation, event projection, and
  Session reuse while DSPy owns the RLM loop; evaluation-only routing moved to
  `optimization`.
- **Change (P47):** Consolidated native child-RLM recursion while preserving
  Root depth zero, native child depth one, Sub-LM fallback, shared budgets,
  bounded batch concurrency, input ordering, and all-or-nothing settlement.
  **Outcome:** Each child receives an immutable Session snapshot and its own
  fresh RLM, interpreter, Sandbox, and `REPLHistory`; Root Python state is never
  shared with children.
- **Change (P48):** Deepened the Daytona lifecycle around Root Session leases,
  persistent broker/interpreter context, separate disposable child acquisition,
  explicit close states, admission accounting, provider absence confirmation,
  and shared-Volume preservation.
  **Outcome:** Provider mechanics remain behind the Daytona Interface while
  Root state survives clean Turns and tainted or incompatible runtimes close
  and rotate deterministically.
- **Change (P49):** Collapsed Turn orchestration into `PreparedTurn` and
  `TurnRuntime`, covering claim/replay, checkpoint History, capabilities,
  execution, streaming, validation, commit, finalization, and post-commit work.
  **Outcome:** Success, failure, timeout, cancellation, disconnect, claim
  loss, and commit failure share one ownership model, one terminal settlement,
  correct commit ordering, and a Session lock held through durable commit.
- **Change (P50):** Re-homed Workspace storage, explicit Session Workspace and
  Project modules, and long-term Memory under their durable domains.
  **Outcome:** Session History, live Python state, Session files, Workspace
  Memory, Projects, Attachments, and Artifacts have distinct responsibilities;
  stable IDs, provenance, search, relevant/recent digests, edit/delete,
  supersession, proposals, promotion, and malformed-record tolerance remain
  supported.
- **Change (P51):** Simplified configuration, composition, observability, and
  evaluation ownership, applied the seam-deletion and canonical-representation
  passes, and retained shared owned-effect machinery only where its semantics
  are still required.
  **Outcome:** Configuration has one authority, composition is wiring,
  observability is consolidated, and redundant conversion and shallow
  forwarding layers are removed without changing optimization behavior.

### Added

- **Change (P42-P43):** Added the Session-state ADR, versioned behavior freeze,
  public model-facing Tool fixtures, import inventory, subtraction ledger, and
  exact DSPy/Daytona feasibility proofs.
  **Outcome:** `dspy.History`, caller-owned interpreter reuse, fresh per-call
  `REPLHistory`, Tool mutation, custom Skill Signature compatibility, and the
  narrow compatibility fallback are tested against the certified DSPy release.
- **Change (P52):** Replaced topology-focused tests with behavior and
  Interface tests for History continuity/isolation, resident Python state,
  taint and rotation, fingerprint changes, stale authorization, eviction and
  recovery, concurrency, child isolation, and dependency direction.
  **Outcome:** Tests protect production guarantees rather than private file
  names, helper classes, enum names, or old import paths.
- **Change (P53):** Added content-addressed P53 Session certification with
  schema-v2 receipts for resident continuity, seven runtime rotations, and
  seven native-child lanes.
  **Outcome:** Evidence binds to one candidate SHA, lockfile, DSPy release,
  Daytona snapshot, and target while checking History rehydration, admission
  restoration, cleanup, child isolation, Volume preservation, and failed-state
  absence.
- **Change (P53):** Added explicit provider lifecycle evidence distinguishing
  healthy fingerprint handoff from tainted replacement: handoff preserves the
  provider root and interpreter, while tainted rotation requires a new
  Sandbox, new interpreter, and confirmed old-Sandbox absence. Runtime
  generations are validated as positive local incarnations and freshness is
  proven by runtime/provider identities.
  **Outcome:** Certification no longer relies on globally increasing
  generation counters or ambiguous provider state.
- **Change (P53):** Made serial P35-D certification workers explicitly load
  `pytest_timeout` and `xdist.plugin` while keeping plugin autoload disabled.
  **Outcome:** The live runner can honor its configured timeout and serial
  execution flags instead of failing during pytest argument parsing.
- **Change (release):** Bumped the package and generated release metadata to
  `0.7.5`, including the lockfile, OpenAPI version, and built wheel/sdist
  identity.
  **Outcome:** Package, API metadata, and release validation use one version.

### Removed

- **Change (P46-P51):** Removed superseded RLM execution, Turn lifecycle, and
  recursion forwarding Modules; the `files/` catch-all domain; obsolete path
  and private Daytona source aliases; temporary compatibility residue; and
  duplicate representations after caller and test migration.
  **Outcome:** The maintained tree follows the contracted `chat` → `rlm` →
  Daytona/Workspace boundaries without a dual runtime or migration-only
  forwarding path.
- **Change (P52-P53):** Removed obsolete structural tests and stale ownership,
  module-map, and architecture documentation after the deletion ledger was
  reconciled.
  **Outcome:** Private topology remains free to evolve while the public
  contracts and behavior freeze stay explicit.

### Preserved

- **Compatibility:** HTTP routes, OpenAPI, SSE vocabulary and ordering,
  Runtime Events, maintained TUI projections, Tool names/descriptions/schemas,
  configuration and database contracts, CLI behavior, package imports,
  Attachments, Artifacts, Skills, Workspace, Memory, cancellation, deadlines,
  replay, native child-RLM behavior, batch semantics, and release surfaces
  remain unchanged.
- **Non-goals:** Fleet does not persist arbitrary Python objects across
  restart, carry DSPy private `REPLHistory` between Turns, remove native child
  RLMs, change recursion depth/concurrency/batch settlement, rename Tools,
  redesign the API or TUI, pool Sandboxes, or change optimization prompts,
  model selection, latency, cost, or Memory-ranking policy.

## [0.7.4] - 2026-08-25

### Changed

- **Change:** Pinned the runtime to the published `dspy==3.3.1` release with a
  fail-closed pre-bind version guard, and adopted the official `gepa==0.1.4`
  optimizer contracts for the bounded development smoke path.
  **Outcome:** The certified DSPy composition is reproducible from PyPI, and
  unflagged prerelease or patched installs fail closed before any listener
  starts.
- **Change:** Collapsed Turn ownership into `TurnCoordinator` under one
  explicit ownership-deletion contract, and contracted recursive child
  lease/cleanup to a single Daytona owner with a fenced child deadline.
  **Outcome:** Run settlement, recovery, and child cleanup each have one
  accountable owner; cancelled children cannot orphan sandboxes.
- **Change:** Contracted native DSPy telemetry to the certified legacy path
  and restored explicit workspace project hosts for the files surface.
  **Outcome:** Live evidence flows through one certified path, and workspace
  tool ownership is explicit per host.

### Added

- **Change:** Added the p35d live credentialed certification matrix with
  callback-shadow parity, the native DSPy contract and error-taxonomy lanes,
  and the Daytona interpreter seam proof.
  **Outcome:** The certified composition is exercised against real provider
  credentials with recorded receipts.
- **Change:** Added the sealed p35e release certification gate bound to built
  wheel/sdist artifact identity, plus the distribution artifact matrix.
  **Outcome:** Release evidence covers exactly the artifacts published, not
  reconstructed candidates.
- **Change:** Added the p39c live recursion certification lanes and the P41
  behavior-freeze gates with p41b terminal-cleanup and doctor-retention lanes.
  **Outcome:** Recursive delegation, stream settlement, and operator evidence
  retention are frozen against certified behavior.

### Fixed

- **Change:** Hardened volume and artifact integrity lanes, closed the
  unawaited staging cleanup coroutine on supervisor-saturation fallback, and
  hardened recovery cancellation.
  **Outcome:** Failure paths settle deterministically without leaked tasks or
  files.
- **Change:** Closed a CodeQL `py/tarslip` alert in the packaging sdist lane
  and addressed CI code-quality findings across the certified lanes.
  **Outcome:** The scanned tree ships with no open high-severity alerts from
  the release surfaces.

## [0.7.3] - 2026-08-20

### Changed

- **Change:** Aligned the native DSPy integration with the upstream `main`
  revision while preserving the aggregated completion contract used by Fleet's
  RLM runtime.
  **Outcome:** DSPy upstream changes can be locked and consumed without
  reintroducing raw streaming request-shape incompatibilities.
- **Change:** Consolidated Session Workspace and Project tools behind shared
  public factories and host-owned descriptions, preserving append capability
  and event-view contracts.
  **Outcome:** Both hosts share one explicit tool seam while retaining their
  distinct filesystem scopes and operator-visible event behavior.
- **Change:** Simplified Daytona runtime lifecycle cleanup and centralized
  memory-record formatting.
  **Outcome:** Runtime ownership and durable memory output remain easier to
  reason about.

### Fixed

- **Change:** Broadened callback failure handling to include cancellation and
  other `BaseException` paths, and made workspace/project tool error returns
  explicit.
  **Outcome:** Interruptions and filesystem failures settle through the
  intended error contracts instead of relying on implicit nested-function
  returns.

## [0.7.2] - 2026-08-19

### Added

- **Change:** Added bounded LM and execution-trace diagnostics for latency
  benchmarks, including provider timing, context size, adapter parse errors,
  response keys, and partial trace identifiers on failed streams.
  **Outcome:** Failed and successful benchmark samples retain enough structured
  evidence to diagnose provider and adapter behavior without recording response
  text.
- **Change:** Added explicit validation and guidance for declared string
  outputs, including `json.dumps(..., ensure_ascii=False)` serialization for
  mappings and lists.
  **Outcome:** Structured submissions fail clearly instead of silently becoming
  Python `repr` text.

### Changed

- **Change:** Standardized LLM configuration on OpenAI-compatible Chat
  Completions base URLs and removed the Databricks-specific provider-service
  header. The quick start now documents OpenAI and other compatible gateways
  alongside the shipped Databricks profile.
  **Outcome:** Providers can be selected through the same model, API-key, and
  base-URL environment references in `config/fleet.toml`.

### Removed

- **Change:** Removed the retired `scripts/optimize/` signature-optimization
  lane, its agent guidance, and its unit tests.
  **Outcome:** The maintained repository no longer exposes obsolete offline
  optimization scripts.

## [0.7.1] - 2026-08-15

### Changed

- **Change:** Added explicit Python 3.13 compatibility coverage and an
  opt-in CircleCI PyPI deployment path with Smart Deployments metadata.
  **Outcome:** Python 3.13 compatibility and release promotion are covered
  by the repository's supported CI workflow without changing runtime behavior.

## [0.7.0] - 2026-08-15

### Added

- **Change:** Wired policy-controlled MLflow tracing: managed profiles use the
  Databricks destination while interactive profiles use the supervised local
  server, with `FLEET_MLFLOW_*` settings, real `set_tracking_uri` /
  `set_experiment` / `mlflow.dspy.autolog()` at app boot, fail-soft `fleet_turn`
  root spans on live Turns, and operator-facing `traceId` on existing SSE
  `messageMetadata`, TUI run status, and durable assistant UI metadata.
  **Outcome:** Engineering DSPy traces land in a named Databricks experiment when
  enabled; operators can correlate Turns to traces without new SSE chunk types or
  Turn-path coupling. The shipped TOML policy enables local tracing for interactive
  profiles and keeps benchmark profiles off; export remains fail-soft.
- **Change:** Added the credentialed Daytona-backed Fleet RLM MVP proof,
  bounded receipt validation, strict cleanup, and release evidence.
  **Outcome:** The backend MVP can be promoted only after the live proof,
  local release gates, and human review all pass.

### Changed

- **Change:** Migrated the native Fleet RLM integration to DSPy `3.3.0`,
  adapting construction and caller-owned interpreter invocation to DSPy's final
  contract.
  **Outcome:** Native Turns, live per-iteration observation, recursive children,
  and deterministic test composition retain their event and cleanup behavior
  while using the exact DSPy `3.3.0` runtime; Fleet no longer projects a second
  token-level `dspy.streamify` protocol.

- **Change:** Adopted DSPy 3.3.x's `max_iters` spelling end-to-end. The legacy
  Fleet iteration-budget spelling (TOML `rlm.*` keys, `Settings.rlm_*`,
  `RLMOptions.*`, settings-API paths, and the MLflow `RLM.execute` span input
  key) is removed with no alias.
  **Outcome:** `RLMOptions.max_iters` passes verbatim to
  `dspy.RLM(max_iters=...)` with no adapter layer; budgets are unchanged and
  policies using the old key fail validation.

- **Change:** Bumped `fastapi[standard]` from `==0.139.0` to `==0.141.1`
  (latest PyPI release, Jul 29 2026) along with `fastapi-cli` 0.0.24 -> 0.0.32,
  taking the 0.140.x dependency-solver memory refactors and SSE/streaming
  endpoint fixes.
  **Outcome:** Schema generation is byte-identical for the routed API surface —
  `openapi.yaml` and the TUI generated types needed no resync — and the SSE
  contract suite passes unmodified.
- **Change:** Bumped `daytona` from `==0.200.0` to `==0.202.0` and re-locked
  `httpx2` at `2.9.1` (from 2.5.0; `httpcore2` moves in lockstep).
  **Outcome:** Takes the Daytona event-subscription expiry-worker fix and the
  0.201.0/0.202.0 SDK additions with no code changes; the declared
  `httpx2>=2.5.0` floor now resolves to the current fork release.
- **Change:** Aligned the provider/profile contract and generated matrix with
  `config/fleet.toml`: interactive profiles use OpenCode Go with 16,000-token
  roles, while managed and benchmark profiles use the Databricks AI Gateway with
  8,000-token roles.
  **Outcome:** README, configuration guidance, `.env.example`, and the live
  Daytona verifier now resolve credentials from the selected policy instead of
  assuming one provider.

- **Change:** Bounded the repeated-action no-progress stop in the Daytona
  interpreter: a repeated identical interpreter action that makes no progress
  now returns one bounded repair feedback ("Repeated interpreter action produced
  no progress…") instead of immediately terminating, and only a second
  consecutive identical repeat raises `RunNoProgressError`. Empty and oversized
  intermediate code keep their direct repair messages; any different action
  resets the counter, and the Tool instructions now direct the model never to
  repeat an identical interpreter action.
  **Outcome:** Models gain one bounded recovery step on repetitive loops before
  the Turn is stopped, reducing spurious terminal failures while retaining the
  hard stop for genuine no-progress loops.

## [0.6.2] - 2026-06-29

### Added

- **Change:** Added bring-your-own-key (BYOK) LLM provider profiles scoped per
  tenant/user in hosted `AUTH_MODE=neon`, with Fernet-at-rest encryption of API
  keys via `FLEET_SECRET_ENCRYPTION_KEY` and `has_api_key` / masked-preview-only
  responses.
  **Outcome:** Hosted users can bind their own planner/delegate LLM credentials
  without leaking plaintext to the API surface or mutating process environment.
- **Change:** Added per-workspace encrypted `DAYTONA_*` credential persistence
  (`workspace_runtime_settings`) so each workspace can run Daytona sandboxes
  under its own API key in hosted mode.
  **Outcome:** Chat and runtime paths resolve a per-user Daytona config before
  falling back to the server-level env default.
- **Change:** Added `DSPY_LM_CUSTOM_PROVIDER` / `DSPY_DELEGATE_LM_CUSTOM_PROVIDER`
  opt-in env vars that pass an explicit `custom_llm_provider` hint to litellm.
  **Outcome:** OpenAI-compatible bare-model endpoints can opt into the `openai`
  hint without forcing it on non-OpenAI providers like Anthropic.
- **Change:** Added a `skipped` field to `PATCH /api/v1/runtime/settings`
  responses listing masked-round-trip keys that were intentionally not persisted.
  **Outcome:** Clients can distinguish persisted keys (`updated`) from skipped
  masked/empty round-trips instead of being told a no-op save landed.
- **Change:** Added Alembic migrations scoping `llm_role_bindings` to users
  (PK `id` UUID + `tenant_id`/`user_id`/`workspace_id`), hardening Neon auth
  tables, identity constraints, execution-step indexes, and tightening the
  `workspace_runtime_settings` unique constraint to `(tenant_id, workspace_id)`.
  **Outcome:** Profile/role-binding tables are tenant/user-isolated and the
  workspace-settings upsert target is tenant-aware.

### Changed

- **Change:** Clarified that `litellm` is installed only as DSPy's transitive
  dependency — it is no longer listed in `[project].dependencies` (it never
  was, but the policy is now mechanically enforced). The
  `[tool.uv].override-dependencies` pin `litellm>=1.87.0` remains the
  mechanism closing 7 documented CVEs.
  **Outcome:** `tests/unit/test_litellm_invariant.py` now parses
  `pyproject.toml` via `tomllib` and fails if `litellm` is ever re-added to
  direct deps or removed from the override pin.
- **Change:** Pinned `fastapi[standard]` exactly to `==0.139.0` (latest PyPI
  release, Jul 1 2026) instead of the prior `>=0.138.2` floor, and re-locked
  `uv.lock` accordingly.
  **Outcome:** Installs are reproducible on the current validated FastAPI
  release instead of floating forward unpredictably.
- **Change:** Rewrote `README.md` with a tighter structure, updated feature
  list, current 0.6.2 product surfaces, and refreshed quickstart/validation
  commands.
  **Outcome:** Onboarding reflects the actual routed surfaces
  (`/app/workspace`, `/app/optimization`, `/app/volumes`, `/app/settings`)
  and the current `make`/`pnpm` validation lanes.
- **Change:** Updated `docs/SUMMARY.md` and `docs/index.md` to surface the
  DSPy optimization/evaluation, releasing, and RLM capability-evaluation
  pages that were present on disk but missing from the table of contents.
  **Outcome:** The docs TOC matches the on-disk doc set.
- **Change:** Reworked `PATCH /api/v1/runtime/settings` so hosted
  `AUTH_MODE=neon` (BYOK routing) persists `DAYTONA_*` keys per-workspace as
  encrypted ciphertext instead of returning `403`; non-Daytona keys remain
  local-only.
  **Outcome:** Hosted workspaces can save their own Daytona credentials while
  the rest of the runtime settings surface stays locked down.
- **Change:** `GET /api/v1/runtime/settings` now logs (without leaking values)
  when a stored `DAYTONA_API_KEY` fails to decrypt, and the PATCH path treats an
  empty incoming value for a key with an existing stored credential as a no-op.
  **Outcome:** Decrypt failures are observable instead of silent, and a failed
  GET no longer enables an empty save that wipes the stored key.
- **Change:** Upgraded a comprehensive set of direct, optional, and dev dependencies in `pyproject.toml` to their latest stable 2026 semver floors. This includes bumping `pypdf` (`>=6.13.3`), `typer` (`>=0.26.7,<1`), `rich` (`>=15.0.0,<16`), `sqlalchemy[asyncio]` (`>=2.0.51,<3`), `sqlmodel` (`>=0.0.39`), `tomli` (`>=2.4.1`), `fastapi[standard]` (`>=0.138.1`), `opentelemetry-exporter-otlp-proto-grpc` (`>=1.42.1`), `posthog` (`>=7.21.0`), `alembic` (`>=1.18.5,<2`), `pytest` (`>=9.1.1`), `ruff` (`>=0.15.20`), and `ty` (`>=0.0.50`), while keeping `cryptography` compatible with `mlflow`'s strict upper bounds.
  **Outcome:** The workspace benefits from modern security patches, performance gains, and library robust alignment across all backend and CLI layers.
- **Change:** Bumped the `litellm` override-dependency floor to `>=1.87.0` to resolve critical vulnerabilities and ensure secure API proxy integration.
  **Outcome:** Built-in model orchestration maintains secure, up-to-date Litellm clients for core workspace tasks.

### Removed

- **Change:** Deleted the legacy tracked `plan/` planning directory (old
  phase-planning markdown and notebooks that were gitignored but
  force-tracked) and the ephemeral `dspy-review-report.md` report.
  **Outcome:** The repo root no longer carries stale phase-planning artifacts
  or one-off review reports; neither path was referenced by docs, AGENTS, or
  source.

### Fixed

- **Change:** Made legacy XOR-encrypted profile ciphertext backward-compatible
  with `FLEET_SECRET_ENCRYPTION_KEY` rotation by trying candidate secrets
  (`FLEET_SECRET_ENCRYPTION_KEY`, `DEV_JWT_SECRET`, `change-me`) on decrypt.
  **Outcome:** Setting `FLEET_SECRET_ENCRYPTION_KEY` no longer renders pre-existing
  BYOK profile keys undecryptable; old rows continue to decrypt until re-encrypted
  to the `fernet:` format.
- **Change:** Removed the in-place mutation of the shared `LmDeps.planner_lm`
  singleton from the `/runtime/tests/lm` BYOK smoke test; the per-user planner
  is now invoked directly.
  **Outcome:** A connectivity test can no longer swap another user's in-flight
  chat onto a foreign BYOK LM (cross-tenant credential leak) — shared state is
  never touched.
- **Change:** Stopped forcing `custom_llm_provider="openai"` for every bare model
  with an `api_base` on the env-based LM path; the hint is now opt-in via
  `DSPY_LM_CUSTOM_PROVIDER`.
  **Outcome:** Env configs pointing at non-OpenAI-compatible providers (e.g.
  Anthropic) no longer send OpenAI-format requests and 400.
- **Change:** Tightened `upsert_workspace_runtime_setting` to conflict on
  `(tenant_id, workspace_id)` with a matching unique constraint.
  **Outcome:** The workspace-settings upsert is tenant-aware (defense-in-depth
  alongside the existing composite FK and UUID-v7 defaults).

## [0.6.0] - 2026-06-17

### Added

- **Change:** Added a workspace-local, collapsible Workbench sidepanel with `Trajectories`, `Graph`, and `Volume` tabs.
  **Outcome:** Chat remains the primary workspace surface while trace inspection, graph visualization, and Daytona volume preview stay available in a focused right-side inspector.
- **Change:** Added session trace timeline and React Flow graph renderers backed by persisted MLflow/debug spans.
  **Outcome:** Completed workspace runs can be audited chronologically or as parent-child span relationships without selecting legacy shell canvas tabs.
- **Change:** Added an inline Daytona volume browser with searchable tree, resizable desktop split, and selected-file preview.
  **Outcome:** Users can inspect workspace volume files without navigating away from `/app/workspace`.
- **Change:** Added per-trace performance summaries, span durations, token counts, output sizes, selected-skill metadata, and adapter fallback signals to the session trace debug contract.
  **Outcome:** The Workbench sidepanel can diagnose slow or noisy RLM runs directly from the same durable trace lookup used by the timeline and graph.
- **Change:** Added active scaffold-skill injection as a sandbox variable for RLM turns, document turns, and workspace turns.
  **Outcome:** Selected skill markdown is available to the REPL when needed without stuffing full instructions into every model prompt.
- **Change:** Added a bounded RLM action-generation token budget with runtime settings metadata and trace attribution.
  **Outcome:** Operators can cap action prompts separately from REPL output truncation and inspect the effective budget in trace diagnostics.

### Changed

- **Change:** Reworked Workbench layout around a resizable chat/sidepanel split with a subtle resize handle and mobile bottom-sheet fallback.
  **Outcome:** The sidepanel starts closed, can resize up to 75% of the workspace width, and preserves selected turn/tab/file state when collapsed.
- **Change:** Hardened workspace trace lookup to resolve both durable chat-session ids and runtime websocket `external_session_id` values.
  **Outcome:** `Trajectories` and `Graph` can populate from live session traces after a message completes, even before the frontend has a durable session id.
- **Change:** Tightened markdown, code block, and graph detail containment inside the Workbench sidepanel.
  **Outcome:** Long trace text, paths, code snippets, and selected-node summaries wrap within the panel instead of creating horizontal overflow.
- **Change:** Consolidated websocket chat streaming on canonical `RuntimeEvent` objects with shared wire source-type projection.
  **Outcome:** Runtime, persistence, and Web UI consumers now share one typed streaming contract for execution start, step, and completion frames.
- **Change:** Corrected delayed Daytona startup notifications to emit `status` events and preserve runtime payload fields when enriching websocket frames.
  **Outcome:** The Workbench receives progress updates without duplicate `execution_started` frames, and partial payload overrides no longer drop event metadata.
- **Change:** GEPA is now the only supported public optimizer; MIPROv2 paths were removed from the unified optimization pipeline.
  **Outcome:** CLI, API, manifests, and the Optimization UI all target one optimizer contract.
- **Change:** Hardened session trace export with server-first session resolution and validated optional `mlflow_session_id` hints.
  **Outcome:** Cross-tenant trace export spoofing is blocked and workspace sessions resolve to durable MLflow session ids.
- **Change:** Split optimization run reporting into `quality/optimization_report.py` with typed review-bundle fields on run detail responses.
  **Outcome:** The Optimization UI can read holdout promotion readiness without untyped manifest drilling.
- **Change:** Reorganized frontend feature modules behind top-level feature entrypoints and moved runtime/UI hooks into scoped hook namespaces.
  **Outcome:** Routes and layout modules consume stable public feature contracts while import-boundary linting blocks deep feature coupling.
- **Change:** Migrated the remaining shadcn-style primitives from Radix wrappers to Base UI primitives and refreshed the frontend dependency set.
  **Outcome:** The UI stack is aligned on Base UI while preserving the existing button, tooltip, popover, dialog, menu, scroll-area, and toggle contracts.
- **Change:** Compact local chat-history persistence now stores session previews and durable session ids instead of full rendered transcripts and artifact payloads.
  **Outcome:** Local storage quota failures no longer break chat saves, while durable sessions reload transcripts from the backend turn history.
- **Change:** Hardened TanStack Start static entrypoint generation and packaged UI serving for `dist/client` builds.
  **Outcome:** `fleet web`, package builds, and FastAPI SPA mounting serve the fresh client entrypoint and avoid falling back to stale root `dist/index.html` files.
- **Change:** Tightened Daytona sandbox helper availability for native file/search helpers, workspace context, and default active-skills variables.
  **Outcome:** RLM REPL actions can inspect staged context, files, and selected skills with lower prompt overhead and fewer bridge round trips.
- **Change:** Compacted long REPL histories before RLM action generation and scoped action generation through `JSONAdapter`.
  **Outcome:** Long-running RLM sessions spend fewer tokens on prior tool output and avoid avoidable chat-adapter fallback retries.

### Removed

- **Change:** Removed MIPROv2 from the public optimization surface.
  **Outcome:** Review bundles, CLI flags, and API requests no longer advertise a second optimizer.
- **Change:** Removed retired Tool UI option-list/shared action helpers after the Agent Elements tool rendering path became canonical.
  **Outcome:** The frontend has fewer parallel tool-rendering contracts to maintain.

### Notes

- `GET /api/v1/optimization/runs/compare` remains API-ready; the Compare tab UI is deferred to v1.1.

## [0.5.50] - 2026-06-11

### Added

- **Change:** Added native `dspy.RLM` large-input support through
  `SandboxSerializable` document and workspace context models.
  **Outcome:** RLM document and workspace analysis can rely on upstream DSPy
  variable injection instead of Fleet-maintained variable-mode patches.
- **Change:** Added a centralized DSPy callback registry for MLflow and
  PostHog observability callbacks.
  **Outcome:** Optional observability startup remains lazy, deduplicated, and
  visible to current worker-thread DSPy contexts when global `dspy.configure`
  rejects non-owner threads or async tasks.
- **Change:** Added MIPROv2 as an optional backend in the unified offline
  optimization pipeline.
  **Outcome:** CLI, API, MLflow metadata, and review bundles can use the same
  optimization runner for GEPA and MIPROv2 jobs.

### Changed

- **Change:** Reworked the chat runtime around typed routing, unified
  `dspy.streamify` streaming, and `response`-first DSPy signatures.
  **Outcome:** Direct, tool-using, and RLM turns share one websocket event
  replay path with clearer routing metadata and less custom ReAct driving code.
- **Change:** Replaced local DSPy monkeypatch modules with an exact upstream
  DSPy `3.3.0b1` pin.
  **Outcome:** Fleet now depends on the upstream RLM/SandboxSerializable
  contract directly while keeping the private RLM hooks isolated in runtime
  module factories.
- **Change:** Refreshed backend, frontend, scaffold-skill, and harness docs for
  the current DSPy RLM, optimization, streaming, and observability contracts.
  **Outcome:** Durable agent guides and how-to docs match the implementation
  surfaces validated by the repo checks.

### Removed

- **Change:** Removed retired variable-mode wrappers, local DSPy patch modules,
  archived optimization/history frontend clients, and legacy bare websocket
  frame parsing.
  **Outcome:** The supported runtime and Web UI surface is smaller and aligned
  with the Daytona-backed Workbench, generated OpenAPI client, and canonical
  websocket event envelope.

## [0.5.40] - 2026-05-23

### Added

- **Change:** Added explicit API error response helpers and route-level error
  schema registration across HTTP and WebSocket-adjacent surfaces.
  **Outcome:** OpenAPI consumers get more consistent failure envelopes and
  endpoint metadata for auth, validation, runtime, sandbox, session, and
  optimization failures.
- **Change:** Added bounded test-harness parallelism and timeout defaults.
  **Outcome:** Local and CI test runs fail faster on hung tests and can use
  `pytest-xdist` without requiring extra contributor setup.

### Changed

- **Change:** Hardened session, sandbox, volume, trace, and optimization runtime
  service boundaries while keeping routers thin.
  **Outcome:** API handlers have clearer ownership, stronger typed response
  boundaries, and fewer duplicated persistence/session helpers.
- **Change:** Refined Daytona recursive isolation, SDK volume handling, and
  delegated RLM artifact staging.
  **Outcome:** Recursive child workspaces have more explicit cleanup,
  evidence-staging, and mounted-volume behavior without broadening the public
  runtime contract.
- **Change:** Reorganized backend tests into clearer unit, contract,
  integration, e2e, and fixture lanes.
  **Outcome:** Test coverage maps more directly to product boundaries and the
  documented validation commands.
- **Change:** Bumped package, OpenAPI, generated frontend API, and documentation
  release metadata to `0.5.40`.
  **Outcome:** Runtime health metadata, generated contracts, package metadata,
  and release docs agree on the release being prepared.

### Removed

- **Change:** Removed the retired Memory API from the canonical active HTTP
  surface and public docs navigation.
  **Outcome:** `/api/v1/memory*` is documented with other removed endpoints
  instead of being presented as a supported product/API surface.

## [0.5.31] - 2026-05-17

### Added

- **Change:** Added a repo-local Codex focus pack with grouped environment
  actions, bootstrap wiring, hooks, and focused subagent roles.
  **Outcome:** Codex can bootstrap the workspace, run practical repo commands,
  block direct `.env` edits, auto-format edited Python files, and surface
  generated-artifact drift without relying on user-level configuration.
- **Change:** Adopted a harness engineering documentation hub with a compact
  root `AGENTS.md`, local feedback-loop guide, architecture invariants, quality
  score, and drift-control guide.
  **Outcome:** Agent instructions now point to durable docs while keeping the
  repo operating model easier to scan and mechanically validate.
- **Change:** Added harness engineering checks and a safe local Codex feedback
  loop script.
  **Outcome:** Docs, `.codex` config, script inventory, generated-artifact
  controls, and structural boundaries are now checked by local commands and
  `make check-docs`.

### Changed

- **Change:** Bumped package, OpenAPI, generated frontend API, and documentation
  release metadata to `0.5.31`.
  **Outcome:** Runtime health metadata, generated contracts, package metadata,
  and release docs agree on the release being prepared.

## [0.5.3] - 2026-05-16

### Highlights (User Impact)

- Clarified backend ownership boundaries while preserving the public Workbench
  websocket/runtime contract.
- Improved recursive delegation reliability for remote document context and
  degraded child execution metadata.
- Expanded observability with richer MLflow tracing metadata and optional
  auto-assessment wiring.
- Migrated the Workbench chat/composer experience toward the Agent Elements
  component stack while refining sidepanel controls, event display, and prompt
  overhead.
- Added operator-facing service information and improved History title/source
  handling for persisted sessions.
- Remediated dependency/security alerts via targeted overrides and patches.

### Added

- **Change:** Added backend-driven runtime settings with rich key metadata.
  **Outcome:** The Settings surface can render typed runtime options and
  diagnostics directly from backend-provided descriptors.
- **Change:** Added MLflow span processors and auto-assessment configuration
  wiring for scorer schedules.
  **Outcome:** Traces carry consistent workspace/session metadata and can opt
  into automated assessment loops where supported.
- **Change:** Implemented central API router composition and added contract
  tests for route mounting and SPA behavior.
  **Outcome:** Route registration is easier to reason about and regressions are
  caught by focused unit tests.
- **Change:** Added `/api/v1/info` service metadata and a Settings UI service
  information panel.
  **Outcome:** Operators can inspect build/runtime feature flags without
  scraping server logs or health-check internals.

### Changed

- **Change:** Refactored backend runtime and transport boundaries across Daytona
  interpreter collaborators, websocket services, persistence abstractions, and
  runtime modules.
  **Outcome:** Backend ownership boundaries are clearer while preserving the
  public Workbench runtime contract.
- **Change:** Extracted SPA/docs/OpenAPI helpers from `api/main.py` into
  dedicated modules.
  **Outcome:** App startup is more composable and avoids import-time side
  effects in transport wiring.
- **Change:** Aligned dependency floors, Python support metadata, and docs with
  the upgraded runtime stack (Daytona 0.176.0, DSPy 3.2.1, Pydantic 2.13.4,
  SQLModel 0.0.38, Psycopg 3.3.4, Typer 0.25.1, and Uvicorn 0.47.0).
  **Outcome:** Published metadata, contributor docs, and health-check examples
  now match the tested dependency set and supported Python versions.
- **Change:** Migrated Workbench message rendering and composer plumbing toward
  Agent Elements components while preserving backend websocket event adapters.
  **Outcome:** The chat surface has a clearer component boundary for tool/event
  rendering without changing the public websocket contract.
- **Change:** Consolidated release guidance and script documentation while
  trimming obsolete ad hoc LongCoT helper scripts and generated benchmark
  fixtures from the supported script surface.
  **Outcome:** Maintainers have a smaller, documented set of release/evaluation
  entrypoints to validate.

### Fixed

- **Change:** Hardened recursive workspace delegation around remote document
  context, degraded child execution metadata, and chunk-document alias handling.
  **Outcome:** Recursive runs avoid stale document evidence, surface degraded
  child results for repair/review, and keep short plain text chunkable.
- **Change:** Improved persisted session title derivation and History source
  selection when backend rows still contain placeholder titles.
  **Outcome:** History falls back to better local conversation labels instead of
  showing UUID-like or generic session names.
- **Change:** Made PostHog callback registration resilient to DSPy settings
  thread ownership constraints.
  **Outcome:** Analytics initialization no longer fails in environments where
  DSPy was configured from a worker thread.

## [0.5.2] - 2026-04-29

### Highlights (User Impact)

- Added first-class Microsoft Entra configuration for managed deployments,
  including configurable JWKS, issuer, audience, and user/group allow-lists.
- Restored FastAPI Cloud deployment compatibility for the src-layout package by
  wiring a stable root `asgi.py` entrypoint and tightening packaging/runtime
  assumptions.
- Made `/ready` more operationally honest by reporting degraded database
  readiness when Neon is sleeping or unreachable instead of claiming a healthy
  startup.
- Bounded several list-style API surfaces with pagination so large histories,
  traces, memory listings, and optimization runs are safer to retrieve.

### Added

- **Change:** Added FastAPI Cloud Entra auth settings with new environment-configurable
  JWKS URL, issuer, audience, and user/group allow-list fields, plus enhanced
  `EntraAuthProvider` validation and query-token support.
  **Outcome:** Deployments to FastAPI Cloud can authenticate via Microsoft Entra
  with richer configuration and clearer failure modes.
- **Change:** Added root `asgi.py` entrypoint for managed cloud deploys.
  **Outcome:** FastAPI Cloud and similar platforms can import the app directly
  from a stable top-level module instead of relying on package-path heuristics.
- **Change:** Added database migrations `0011_drop_redundant_indexes` and
  `0012_updated_at_trigger`.
  **Outcome:** Cleaner indexes and automatic `updated_at` maintenance on supported
  tables.

### Changed

- **Change:** Refactored `/ready` endpoint to perform an async DB ping with a
  2-second timeout, reporting `degraded` instead of `ready` when Neon compute is
  sleeping or unreachable.
  **Outcome:** Load balancers and orchestrators get a more honest readiness signal
  that distinguishes cold-start degradation from full unavailability.
- **Change:** Added paginated retrieval methods to `FleetRepository` and wired
  pagination into memory, optimization runs, sessions, traces, and run-steps list
  endpoints.
  **Outcome:** Large dataset listing surfaces are now bounded and safer against
  oversized responses.
- **Change:** Tuned async database engine connection settings and removed redundant
  non-unique indexes from run, trace, and optimization models.
  **Outcome:** Reduced index overhead and clearer connection-pool behavior under
  load.
- **Change:** Refined release workflow changelog body generation.
  **Outcome:** Release notes are grouped more consistently during automated
  GitHub releases.

### Fixed

- **Change:** Restored FastAPI Cloud deploy compatibility for the src layout by
  capping Python `<3.14` and wiring the root `asgi.py` entrypoint into packaging.
  **Outcome:** FastAPI Cloud can import, build, and run the application without
  hitting unsupported CPython or layout assumptions.
- **Change:** Added blog evaluation assets to `.gitignore`.
  **Outcome:** Generated evaluation outputs are no longer at risk of accidental
  commit.

## [0.5.1] - 2026-04-27

### Highlights (User Impact)

- Published an empirical RLM capability evaluation with paper-comparable numbers:
  S-NIAH 100% (50/50), synthetic OOLONG 0.74, and the official Prime Intellect
  `primeintellect/oolong-rlm` benchmark at **0.9167** on `trec_coarse` @ 128K
  tokens — +35.2 percentage points above the paper's RLM(GPT-5) baseline
  ([arXiv 2512.24601v2](https://arxiv.org/abs/2512.24601), Table 1).
- Added a reusable evaluation harness (`scripts/evaluate_rlm_capabilities.py`) and
  an adapter (`scripts/oolong_official_eval.py`) that plugs fleet-rlm's
  `DaytonaInterpreter` + `dspy.RLM` into the published OOLONG dataset and scoring
  rubric — so future releases can re-measure against the same paper benchmark.
- Added host-mediated evidence persistence and a multi-pass recursive workspace
  orchestrator (`RecursiveWorkspaceModule`) for L4-style decomposition/verification/repair.
- Documented the capability evaluation methodology in
  `docs/explanation/rlm-capability-evaluation.md` with ASCII component and flow
  diagrams that are viewable in any Markdown renderer.

### Added

- **Change:** Added `RecursiveWorkspaceModule` in `src/fleet_rlm/runtime/models/builders.py`
  composing the five recursive workspace signatures (assemble → plan → execute → verify
  → reflect/repair) into one `dspy.Module`, plus a `recursive_workspace` command and tool
  stub.
  **Outcome:** Operators can invoke a multi-pass recursive orchestrator via the
  ReAct agent or the command dispatch without writing their own loop.
- **Change:** Added host-mediated evidence persistence via
  `src/fleet_rlm/integrations/daytona/evidence_bridge.py` with bridge registration in
  `bridge_callbacks.py` and host-attribute propagation in `child_isolation.py`.
  **Outcome:** Sandbox code can call `store_evidence`/`fetch_evidence`/`list_evidence`
  to share durable findings across recursive child RLM runs without exposing `DATABASE_URL`
  to the sandbox.
- **Change:** Added `FleetRepository.store_rlm_trace()` and wired host-side trajectory
  persistence from `rlm_delegate.py` into the `external_traces` table.
  **Outcome:** RLM child run trajectories are now captured in NeonDB instead of vanishing
  when the sandbox shuts down.
- **Change:** Added three benchmark suites: S-NIAH generator and scorer
  (`scripts/benchmarks/sniah.py`), OOLONG-style aggregation generator and scorer
  (`scripts/benchmarks/oolong.py`), and a 10-task workspace benchmark dataset
  (generated from the evaluation tooling and maintained outside the committed checkout)
  covering codebase analysis.
  **Outcome:** Reproducible evaluation coverage for L1/L2/L3/L4 capability claims.
- **Change:** Added `scripts/evaluate_rlm_capabilities.py` as a unified harness with
  `--benchmark {sniah, oolong, workspace, all}`, warm-up, `--max-tasks`, MLflow logging,
  and per-benchmark aggregate summaries.
  **Outcome:** One entry point runs every capability benchmark against real Daytona + LLM
  infrastructure with consistent output formatting.
- **Change:** Added `scripts/oolong_official_eval.py` — an adapter loading the official
  `oolongbench/oolong-synth` dataset and running it through fleet-rlm's RLM stack with
  the official `_synth_score()` rubric ported verbatim from `primeintellect/oolong-rlm`
  v0.1.9.
  **Outcome:** Fleet-rlm can be evaluated against the paper's canonical benchmark for
  directly comparable numbers.
- **Change:** Added `scripts/consolidate_rlm_results.py` to aggregate per-benchmark
  summary JSONs into a single human-readable `RESULTS.md` report with paper comparison.
  **Outcome:** Final evaluation output is shareable without manual aggregation.
- **Change:** Added `docs/explanation/rlm-capability-evaluation.md` explaining what each
  benchmark proves, paper comparison tables, infrastructure discoveries, ASCII diagrams
  of the evaluation stack, and reproduction steps.
  **Outcome:** The capability claim ("fleet-rlm is a real RLM implementation at
  paper-grade quality") is backed by explicit, inspectable evidence in the docs.
- **Change:** Added unit tests for `RecursiveWorkspaceModule`
  (`tests/unit/runtime/agent/test_recursive_workspace.py`, 17 tests) and evidence
  bridge (`tests/unit/integrations/daytona/test_evidence_bridge.py`, 13 tests).
  **Outcome:** Structural correctness of the new L4 orchestrator and evidence-bridge
  code paths is covered by 30 new unit tests.

### Changed

- **Change:** Threaded `FleetRepository` through `build_chat_agent()` and
  `AgentRuntime.__init__` so the agent runtime receives its repository at construction
  time (removed the post-hoc monkey-patch at `ws/stream.py:576`).
  **Outcome:** Tool closures built in `_bound_runtime_tool_factories()` can rely on
  `runtime._repository` being populated from agent creation onward.
- **Change:** Updated the WebSocket stream layer to propagate `_host_repository`,
  `_host_identity`, and `_host_run_id` onto the interpreter for evidence-bridge use.
  **Outcome:** Sandbox code can use the host-mediated evidence APIs without extra
  wiring per session.

### Fixed

- **Change:** Patched DSPy v3 None-safety issues in the official OOLONG adapter:
  `_strip_code_fences()` now tolerates `None` code blocks and `REPLHistory.append()`
  tolerates `None` reasoning/code/output fields.
  **Outcome:** Fleet-rlm's RLM loop no longer crashes with
  `AttributeError: 'NoneType' object has no attribute 'strip'` when the LLM returns
  reasoning-only responses. The patches are adapter-local (do not modify the venv).

### Documentation

- **Change:** Added the evaluation explanation to `docs/explanation/index.md` so it is
  discoverable from the Explanation section landing page.
  **Outcome:** The RLM capability story is linked from the main docs entry point.

## [0.5.0] - 2026-04-25

### Highlights (User Impact)

- Fleet-RLM is now a Daytona-only recursive workbench: the runtime, docs, API contract, settings, and Volumes surface all assume Daytona as the only supported execution substrate.
- Rebuilt the agent core around a smaller DSPy ReAct `FleetAgent`, direct tool discovery, durable session/history persistence, recursive `rlm_query` / `sub_rlm()` delegation, and isolated child sandboxes.
- Added the Optimization surface and API for DSPy evaluation/GEPA runs, datasets, module metadata, prompt snapshots, scoring, run comparison, and MLflow-backed quality workflows.
- Expanded the runtime HTTP API with session history, session stats/restore/export, sandbox list/detail/delete/archive, run-step inspection, memory listing, trace feedback, and runtime diagnostics.
- Refreshed the Workbench, History, Volumes, Optimization, and Settings UI around feature-owned modules, a clearer workspace shell, richer trace timelines, HITL state, and in-shell runtime controls.
- Hardened release packaging for PyPI with bundled frontend assets, TestPyPI smoke testing, PyPI trusted publishing, generated GitHub release notes, and deployment observability summaries.

### Breaking Changes

- **Change:** Removed the Modal runtime surface and finalized Daytona as the only supported runtime substrate.
  **Outcome:** Deployments, docs, settings, Volumes, sandbox controls, and recursive execution must target Daytona. Modal provider configuration, Modal-specific setup guides, and Modal runtime assumptions are no longer supported.
- **Change:** Removed the optional FastMCP server surface and related docs/dependencies.
  **Outcome:** External MCP clients should no longer expect Fleet-RLM to expose its own MCP server. Use the HTTP/WebSocket API, CLI, and Daytona bridge callbacks instead.
- **Change:** Removed the `fleet-rlm init` scaffold command and pruned unused scaffold references from docs, tests, and Makefile targets.
  **Outcome:** Project initialization is no longer a published CLI surface; contributors should follow the documented `uv`/`pnpm` setup and packaged skill guidance.
- **Change:** Removed the dedicated `analyze_long_document` runtime/tool/manifest surface.
  **Outcome:** Long-context and document workflows now route through variable-mode RLM execution, host-side document fetching, and the remaining document/summary tool paths.
- **Change:** Replaced the retired Agent Framework / hosted-worker orchestration path with the simplified DSPy ReAct runtime and FleetAgent-owned session model.
  **Outcome:** Internal imports and extension points must use `src/fleet_rlm/runtime/*`, `src/fleet_rlm/api/runtime_services/*`, and `src/fleet_rlm/integrations/daytona/*`; old `agent_host`, `worker`, and orchestration shim assumptions are retired.
- **Change:** Retired frontend product routes remain unsupported: `taxonomy`, `skills`, `memory`, and `analytics` continue to fall through to `/404`.
  **Outcome:** The supported shell is Workbench, History, Volumes, Optimization, and Settings. Memory remains available as an API-only surface.

### Added

- **Change:** Added a simplified `FleetAgent` runtime with tool discovery, core memory, DSPy history persistence, `delegate_to_rlm`, `rlm_query`, batched RLM delegation, and child sandbox isolation.
  **Outcome:** Recursive work can run through one clearer agent/runtime path while preserving traceable subtask delegation and bounded local-workspace evidence snapshots.
- **Change:** Added Optimization APIs and UI for datasets, runs, module metadata, per-example scoring, prompt snapshots, comparison, and GEPA execution.
  **Outcome:** Operators can evaluate and optimize DSPy modules from the product shell instead of relying only on ad hoc scripts.
- **Change:** Added session, run, sandbox, memory, runtime, trace-feedback, and volume schemas plus expanded HTTP surfaces for session history, stats, restore, sandbox lifecycle, run steps, and API-only memory browsing.
  **Outcome:** API consumers get a broader supported contract for inspecting and managing Fleet-RLM workspaces.
- **Change:** Added Daytona filesystem/volume tools, snapshot management, LSP completions/symbols, hot resize, graceful stop/delete, archive, auto-stop refresh, resource sizing, and network firewall controls.
  **Outcome:** Long-running sandboxes can be inspected, tuned, secured, and archived without rebuilding the runtime.
- **Change:** Added host-side document fetching and redirect validation for bridged document ingestion.
  **Outcome:** Document workflows are more reliable and defend against redirect-based SSRF attempts before content reaches the sandbox.
- **Change:** Added release workflow observability summaries and PyPI/TestPyPI packaging smoke checks.
  **Outcome:** The published package is verified to install, import, serve `/health`, and serve bundled UI assets before PyPI publishing completes.

### Changed

- **Change:** Reorganized backend boundaries around `runtime/`, `integrations/daytona/`, `api/runtime_services/`, domain-specific database repositories, and Pydantic schema modules.
  **Outcome:** Runtime, transport, persistence, and provider responsibilities are easier to locate and validate.
- **Change:** Reworked the websocket lifecycle and workbench event model around canonical stream kinds, richer trace rows, passive event subscriptions, HITL state, and explicit finalization behavior.
  **Outcome:** Workbench transcripts and inspection panels receive more predictable event streams during long-running recursive work.
- **Change:** Reorganized frontend feature ownership into `features/{layout,workspace,volumes,settings,optimization,history}`, shared product components, and canonical AI Elements.
  **Outcome:** Workbench, Volumes, Optimization, Settings, and History are easier to maintain without route-wrapper or screen-level coupling.
- **Change:** Reworked Settings into a shared routed/overlay dialog implementation and refreshed the workspace shell, composer, support rail, inspector, Volumes detail panel, and empty states.
  **Outcome:** Operators can open runtime controls in context, inspect runs more quickly, and use a more consistent product shell across desktop and mobile.
- **Change:** Updated deployment docs for API-only cloud preflight checks and `FLEET_RLM_SERVE_UI=false` deployments.
  **Outcome:** Hosted API deployments can run without serving the bundled frontend while keeping local packaged-UI installs intact.
- **Change:** Updated package dependencies around Daytona, FastAPI, DSPy, MLflow MCP, LiteLLM, SQLAlchemy async support, and frontend security overrides.
  **Outcome:** Runtime and release builds align with the supported Daytona/DSPy stack and current security requirements.
- **Change:** Refreshed `AGENTS.md`, backend/frontend agent guides, architecture docs, API references, testing strategy, installation/deployment guides, and OpenAPI artifacts for the 0.5.0 contract.
  **Outcome:** Contributor and agent workflows now describe the implementation that is being released.

### Fixed

- **Change:** Hardened auth/session ownership checks across HTTP and websocket flows, including sandbox and memory scoping to authenticated users.
  **Outcome:** User-scoped runtime data is less likely to leak across sessions or tenants.
- **Change:** Fixed Daytona broker timeout handling, volume readiness, runtime diagnostics, workspace document loading, child interpreter labels, circular variable serialization, and loop-owner detach/resume behavior.
  **Outcome:** Daytona-backed sessions recover more predictably and surface degraded runs explicitly instead of producing misleading responses.
- **Change:** Fixed MLflow trace finalization, token usage tracking, automatic assessment gating, PostHog/MLflow config initialization, and trace lookup metadata handling.
  **Outcome:** Observability data is more complete and safer to consume for evaluation workflows.
- **Change:** Fixed API/router issues around double auth enforcement, missing response models, 204 OpenAPI validation, blocking filesystem I/O in async handlers, runtime settings recovery, and release metadata drift.
  **Outcome:** Server behavior is more predictable under both local and release validation lanes.
- **Change:** Added explicit package markers for integration, config, execution, and terminal helper packages.
  **Outcome:** Installed wheels can import the packaged FastAPI app and serve the bundled UI during release smoke tests.
- **Change:** Fixed frontend regressions around workspace warning keys, reasoning auto-close, action-button locks, clarification answers, run-step tests, copy timers, routing/session hydration, and generated API sync.
  **Outcome:** The product shell is less brittle during long-running runs, user clarification, and API-contract updates.

### Removed

- **Change:** Removed Modal setup docs, Modal-specific scaffold assets, stale hook files, retired provider paths, old MCP server docs, and obsolete architecture/history snapshots.
  **Outcome:** The repository no longer documents or packages unsupported runtime surfaces.
- **Change:** Removed dead API schema files, websocket helper shims, old runtime/tool modules, unreferenced frontend components, stale route shims, and unused dependency paths.
  **Outcome:** The codebase is smaller and the supported product surface is clearer.
- **Change:** Removed the old `src/fleet_rlm/integrations/providers/daytona/*` package in favor of `src/fleet_rlm/integrations/daytona/*`.
  **Outcome:** Daytona integration ownership is canonical and no longer split across provider namespaces.

### Merged Pull Requests

- [#235](https://github.com/Qredence/fleet-rlm/pull/235): Aggressive backend housekeeping.
- [#234](https://github.com/Qredence/fleet-rlm/pull/234): Validate document download redirects.
- [#231](https://github.com/Qredence/fleet-rlm/pull/231): Fix bridged document fetching and remove MCP surface.
- [#221](https://github.com/Qredence/fleet-rlm/pull/221): Consolidate workspace panel surfaces.
- [#219](https://github.com/Qredence/fleet-rlm/pull/219): Split Daytona runtime helpers and update SDK usage.
- [#216](https://github.com/Qredence/fleet-rlm/pull/216): Reorganize workspace UI into domain modules.
- [#200](https://github.com/Qredence/fleet-rlm/pull/200): Add the Optimization surface and runtime quality workflows.
- [#166](https://github.com/Qredence/fleet-rlm/pull/166): Simplify the RLM architecture.

## [0.4.99] - 2026-03-22

### Highlights (User Impact)

- Rebased the backend onto a clearer package layout built around `runtime/`, `integrations/`, and `scaffold/`, retiring the older `core/`, `features/`, `infrastructure/`, and `conf/` seams.
- Split the websocket and runtime surfaces into smaller focused modules, tightened the shared execution-stream contract, and kept Modal and Daytona on the same ReAct + DSPy runtime backbone.
- Shipped a breaking frontend cleanup that removes retired route shims, drops the retired browser token migration path, and prunes high-confidence dead files and dependencies while keeping the supported shell surface narrow.
- Refreshed the repo’s docs, AGENTS guides, codebase maps, release metadata, and validation scripts so the published guidance matches the current implementation.

### Breaking Changes

- **Change:** Removed the retired internal Python module layout under `fleet_rlm.core`, `fleet_rlm.features`, `fleet_rlm.infrastructure`, `fleet_rlm.conf`, plus root compatibility façades like `fleet_rlm.runners` and `fleet_rlm.scaffold`.
  **Outcome:** Internal imports must move to the canonical `fleet_rlm.runtime`, `fleet_rlm.integrations`, `fleet_rlm.scaffold`, `fleet_rlm.cli`, and `fleet_rlm.api` modules.
- **Change:** Removed the retired `/app/skills*`, `/app/memory`, `/app/analytics`, and `/app/taxonomy*` redirect shims.
  **Outcome:** Old product URLs now resolve through the not-found flow instead of silently redirecting into supported surfaces.
- **Change:** Removed browser auth compatibility for the retired `fleet_access_token` localStorage key.
  **Outcome:** Only the canonical `fleet-rlm:access-token` storage contract is supported going forward.
- **Change:** Removed the `fleet_rlm.cli.runtime_builders` module and the `fleet_rlm.cli.terminal` re-export surface.
  **Outcome:** Callers now import the canonical runtime factory and terminal helper modules directly.

### Added

- **Change:** Added canonical backend package homes for the current architecture: `src/fleet_rlm/runtime/*`, `src/fleet_rlm/integrations/*`, `src/fleet_rlm/scaffold/*`, `src/fleet_rlm/cli/runtime_factory.py`, and a focused `src/fleet_rlm/cli/terminal/*` module set.
  **Outcome:** Runtime, provider, scaffold, and terminal responsibilities now live in stable namespaces instead of being scattered across multiple transitional package trees.
- **Change:** Added a fully modular websocket transport under `src/fleet_rlm/api/routers/ws/*`, including focused endpoint, stream, completion, artifacts, persistence, task-control, terminal, and HITL helpers.
  **Outcome:** The shared chat/execution transport is easier to reason about, test, and extend without routing all behavior through a single oversized websocket module.
- **Change:** Added new backend/provider modules for observability bootstrap, Daytona integration, runtime services, and package-local configuration/database/MCP ownership.
  **Outcome:** MLflow/PostHog, provider wiring, persistence, and server startup are easier to trace to their owning packages.
- **Change:** Added an app-shell catchall route at `/app/$` plus an explicit frontend OpenAPI drift checker in `src/frontend/scripts/check-api-sync.mjs`.
  **Outcome:** Retired app routes now fail cleanly to `/404`, and frontend API validation now checks generated-asset drift without breaking on intentional staged changes.
- **Change:** Added broad new unit/integration coverage for runtime factory assembly, websocket completion/errors/HITL paths, execution summaries, Daytona runtime/provider behavior, and the tightened frontend workbench contract.
  **Outcome:** The refactor is backed by stronger test coverage across the most volatile runtime and transport seams.

### Changed

- **Change:** Reorganized the backend around the shared ReAct + DSPy runtime contract, moving agent/session/execution/content/tool logic into `runtime/*` and provider/config/database/observability concerns into `integrations/*`.
  **Outcome:** The codebase now matches the documented architecture more closely, with clearer ownership boundaries and fewer duplicate implementation paths.
- **Change:** Reworked FastAPI bootstrap, dependency wiring, runtime services, and websocket routing to use the new package layout and focused helper modules.
  **Outcome:** Server startup, diagnostics, settings, traces, and websocket session lifecycle code are more modular and easier to validate.
- **Change:** Kept `/api/v1/ws/execution` as the canonical workbench stream while preserving rich live chat updates, and tightened frontend workbench hydration around execution summaries instead of broad chat-final scraping.
  **Outcome:** Transcript and workbench behavior stay aligned across runtime modes while reducing ambiguous hydration paths.
- **Change:** Aligned Daytona-specific behavior to the shared runtime architecture and kept `DaytonaWorkbenchChatAgent` as the focused Daytona-specific agent layer over that shared runtime.
  **Outcome:** Modal and Daytona continue to share one conversational/runtime model, with Daytona-specific logic isolated to the provider layer instead of a parallel orchestration stack.
- **Change:** Bumped the canonical release metadata and API schema versioning to `0.4.99` across package metadata, runtime version exports, OpenAPI documents, generated frontend API types, and the lockfile.
  **Outcome:** Build metadata, generated clients, and runtime introspection stay aligned on the new release number.
- **Change:** Reworked frontend route handling, shell navigation truth, and smoke coverage so unsupported retired URLs fall through to `/404` instead of participating in shell navigation mappings.
  **Outcome:** The supported app surface is now explicitly limited to `RLM Workspace`, `Volumes`, and `Settings`.
- **Change:** Narrowed frontend auth storage behavior to the canonical session/local migration path only and updated the related auth/unit coverage.
  **Outcome:** The browser auth layer is easier to reason about and no longer carries a stale migration branch for obsolete storage keys.
- **Change:** Updated the shared Base UI/input primitives, sidebar/workbench shell wiring, runtime warning flows, and execution-stream client behavior in the frontend.
  **Outcome:** The supported workspace shell stays aligned with the simplified product surface and the current execution/workbench contract.
- **Change:** Refreshed architecture/reference/how-to docs, AGENTS files, ADRs, codebase maps, and historical audit notes to match the current package layout and product/runtime contract.
  **Outcome:** Repo guidance now reflects the actual implementation rather than the older transitional structure.

### Fixed

- **Change:** Fixed release-check/frontend-check behavior by replacing the old git-diff-based frontend API drift gate with a pre/post sync validator.
  **Outcome:** `pnpm run api:check`, `make quality-gate`, and `make release-check` now work correctly when generated OpenAPI artifacts are intentionally part of the current change.
- **Change:** Fixed environment/config/runtime rough edges across bootstrap, MLflow/PostHog integration, DB helpers, volume routing, and websocket/runtime settings coverage.
  **Outcome:** Runtime validation and transport flows are more predictable during both local development and release verification.
- **Change:** Fixed route/auth/workbench regression coverage around retired routes, execution websocket identity, execution summary shaping, and compatibility fallbacks.
  **Outcome:** The simplified frontend surface and shared execution contract are less likely to drift silently.

### Removed

- **Change:** Deleted dead frontend route shims, mock-state files, prompt preference state, CodeMirror helpers, and unreferenced shared UI primitives identified by the current cleanup scan.
  **Outcome:** The frontend tree is smaller and clearer, with less dead code competing with the supported product surface.
- **Change:** Removed the now-unused frontend dependency set tied to those dead files and retired UI paths.
  **Outcome:** Install/build surface area is reduced and dependency intent is clearer.
- **Change:** Removed thin Python compatibility wrappers in favor of direct imports from `fleet_rlm.runtime.factory` and concrete terminal helper modules.
  **Outcome:** Backend CLI/runtime ownership is clearer and less dependent on retired alias modules.
- **Change:** Removed the duplicate scaffold/skill assets from the old `.claude` and `features/scaffold` locations in favor of the canonical packaged scaffold tree.
  **Outcome:** There is now one supported bundled scaffold surface for distributed skills, hooks, agents, and teams instead of multiple competing copies.

## [0.4.98] - 2026-03-17

### Highlights (User Impact)

- Tightened the release packaging story for `0.4.98` by aligning package metadata, runtime version exports, OpenAPI contracts, generated frontend API types, and lockfile state on the same release number.

### Breaking Changes

- **Change:** No breaking API, CLI, runtime-behavior, or frontend contract changes were introduced in `0.4.98`.
  **Outcome:** Upgrading from `0.4.97` to `0.4.98` remains a release-metadata and packaging-consistency update rather than a compatibility migration.

### Changed

- **Change:** Bumped the canonical package/version sources to `0.4.98` in `pyproject.toml`, `src/fleet_rlm/__init__.py`, and `uv.lock`.
  **Outcome:** Build metadata, editable-install state, and runtime introspection now report the same release number consistently.
- **Change:** Updated the canonical and frontend OpenAPI documents to `0.4.98` and re-synced generated frontend client typings from the refreshed spec snapshot.
  **Outcome:** Backend schema metadata and frontend API artifacts now stay aligned for this release instead of advertising an older version.
- **Change:** Added a dedicated `0.4.98` changelog section to make the release metadata bump explicit in project history.
  **Outcome:** Contributors and release tooling now have a clear, validator-friendly record of what shipped in `0.4.98`.

### Fixed

- **Change:** Fixed release metadata drift between package configuration, runtime `__version__`, OpenAPI `info.version`, and generated frontend API defaults.
  **Outcome:** Version checks, generated client surfaces, and user-visible metadata now agree on `0.4.98` instead of mixing release identifiers.
- **Change:** Fixed the health-schema/default-version exposure in generated API artifacts to reflect the current release number.
  **Outcome:** Consumers inspecting generated types or OpenAPI-derived defaults now see the active release version rather than stale `0.4.97` metadata.

## [0.4.97] - 2026-03-13

### Highlights (User Impact)

- Expanded the experimental Daytona runtime so a run can now start from a repo, staged local context files/directories, both together, or reasoning-only input, with better live visibility into recursive child work.
- Added a dedicated run-inspection experience across the workspace with grouped execution traces, message-inspector tabs, and a clearer support rail for recursive RLM sessions.
- Upgraded the chat composer and runtime controls with per-turn execution mode selection plus cleaner runtime metadata, so operators can decide when to force deep RLM delegation versus normal tool use.
- Published a comprehensive documentation refresh covering setup, testing, deployment, runtime settings, APIs, architecture diagrams, ADRs, and frontend module structure.
- Added MLflow tracing, export, evaluation, and scorer workflows to make offline analysis and DSPy optimization easier.
- Continued the frontend cleanup/polish pass by removing unused surfaces and improving navigation, conversation history, loading states, and builder/workbench chrome.
- Unified the experimental Daytona pilot with the main workspace so operators can stay on the shared chat surface while still opening the full run workbench and inspection tools when needed.
- Routed Daytona pilot chat through the shared runtime pipeline, reducing special-case behavior and making runtime metadata, streaming, and source staging work more consistent across modes.
- Hardened long-running Daytona sessions by stabilizing workbench stream updates and preserving session state when terminal-backed runs fail or disconnect.
- Continued workspace polish with modularized chat/input rendering, smoother loading states, and frontend tooling updates for the shared Daytona flow.

### Added

- **Change:** Added Daytona workbench/store/type adapters, message-inspector tabs for evidence/execution/graph/trajectory views, a dedicated `RunWorkbench` surface, and a new conversation-history panel.
  **Outcome:** Operators can inspect recursive Daytona state, child nodes, evidence, execution details, and prior conversations from a more coherent workspace support rail.
- **Change:** Added Daytona CLI/WebSocket support for optional `repo_url`, optional `context_paths`, and reasoning-only turns, plus sandbox prompt management and host-side document ingestion for PDFs and supported office/web documents.
  **Outcome:** The experimental runtime can analyze local supporting material or pure reasoning tasks without requiring every session to begin from a cloned repository.
- **Change:** Added an execution-mode dropdown to the chat composer, dedicated runtime mode types, and more explicit chat/runtime state wiring.
  **Outcome:** Operators can choose `Auto`, `RLM only`, or `Tools only` behavior per turn and see runtime context reflected more clearly in the UI contract.
- **Change:** Added MLflow trace export/evaluation/optimization scripts and integrated RLM scorers into analytics workflows.
  **Outcome:** Contributors now have a clearer path for offline evaluation, trace correlation, and DSPy optimization loops.
- **Change:** Added substantial docs/reference material including developer setup, testing strategy, deployment, CLI/API/WebSocket references, frontend architecture notes, ADRs, and architecture/data-flow diagrams.
  **Outcome:** Onboarding and day-to-day reference coverage are much stronger across backend, frontend, and operational surfaces.

### Changed

- **Change:** Reworked `ChatMessageList` and related AI Elements primitives to coalesce reasoning, task, tool, sandbox, and final-output events into richer grouped trace rows.
  **Outcome:** Long-running chat traces are easier to scan and no longer fragment important execution context across many small rows.
- **Change:** Updated the builder/workbench shell with animated artifact tabs, clearer support-rail framing, refreshed header/navigation styling, improved mobile/desktop panel controls, and more intentional composer chrome.
  **Outcome:** The workspace is easier to navigate and feels more cohesive across run inspection, artifact browsing, and chat composition.
- **Change:** Completed more of the frontend ownership cleanup by moving live chat modules into canonical `features/rlm-workspace/*` and `src/stores/*` homes while continuing to generalize Daytona-specific helpers into shared run-workbench/repo/source utilities.
  **Outcome:** The active workspace architecture is clearer and less dependent on temporary transition seams while refactoring continues.
- **Change:** Updated the ReAct chat runtime and delegate-sub-agent flow to apply execution mode per turn, filter tool availability accordingly, and stream child-RLM work through the existing websocket trajectory pipeline.
  **Outcome:** Deep symbolic turns are easier to reason about live, and recursive delegation can now be forced or disabled without changing the top-level chat runtime.
- **Change:** Updated Daytona streaming/runtime wiring to emit bootstrapping status earlier, stream structured context-source metadata, improve cancellation handling, and use `daytona_mode="recursive_rlm"` consistently.
  **Outcome:** Daytona sessions communicate setup state more clearly and frontend consumers get a cleaner contract for recursive run inspection.
- **Change:** Improved runtime/router behavior with HTTP identity requirements, eager JSON serialization, extended async volume reload support, and stronger token/runtime-mode storage coverage.
  **Outcome:** Runtime APIs respond more predictably and related UI state is safer across reloads and session changes.
- **Change:** Refreshed docs/architecture guidance to reflect the Daytona pilot, CLI integration, snapshot archival, and historical cross-linking fixes.
  **Outcome:** Project guidance matches the current runtime structure more closely and stale links are reduced.
- **Change:** Folded the Daytona workbench into `RlmWorkspace`, removed separate Daytona/source setup cards, and refreshed the empty/support states across the shared workspace shell.
  **Outcome:** Experimental runtime sessions feel like part of the main product instead of a parallel UI while still keeping detailed inspection surfaces close at hand.
- **Change:** Reworked the Daytona backend around a shared chat agent/runtime path and updated API/runtime schemas accordingly.
  **Outcome:** Modal and Daytona flows now share more of the same chat/runtime contract, which lowers integration drift and makes the pilot easier to extend.
- **Change:** Modularized workspace chat/input rendering, refreshed shimmer/loading behavior, and upgraded frontend tooling to Vite 8 with `@xyflow/react`.
  **Outcome:** The workspace UI is easier to maintain and feels smoother during loading, long trace-heavy sessions, and graph-heavy views.
- **Change:** Documented the shared chat/workbench flow and added opencode Daytona plugin configuration for contributors.
  **Outcome:** Day-to-day setup and onboarding are clearer for the current experimental runtime path.

### Fixed

- **Change:** Improved pending-event draining in streaming internals, raised explicit errors when delegate streaming completes without a prediction, and tightened Daytona cancellation/security handling.
  **Outcome:** Child-RLM failures surface earlier and long-running trace streams are less likely to stall or linger in a confusing state.
- **Change:** Fixed inline citation URL handling plus follow-up null-safety/export issues across AI Elements and artifact helpers.
  **Outcome:** Citations resolve to the correct targets more reliably and richer workspace components are less brittle when payloads are partial.
- **Change:** Repaired MLflow metadata merging/trace lookup issues, frontend button and execution-canvas regressions, mobile canvas cleanup leaks, and several documentation formatting/link problems.
  **Outcome:** Analytics traces are more trustworthy, workspace UI regressions are reduced, and project docs are easier to navigate without broken references.
- **Change:** Preserved Daytona session state when terminal-backed runs fail and tightened stream-state handling in the workbench adapter/runner.
  **Outcome:** Recovery after runtime hiccups is more predictable, and the workbench is less likely to lose or mis-order run state.
- **Change:** Hardened MLflow/PostHog config initialization plus follow-up metadata/config typing and release metadata fixes.
  **Outcome:** Analytics setup is less brittle, and runtime/release metadata stay more consistent across environments.

### Removed

- **Change:** Removed the retired mock skill-creation simulation stack, unused taxonomy graph modules, placeholder settings panes, stale feature-chat/artifact components, duplicated Daytona-only helper paths, orphan docs readmes, and outdated audit/code-health snapshots.
  **Outcome:** Smaller frontend/documentation surface area with less dead code, lower maintenance overhead, and fewer competing "canonical" paths to keep in sync.

### Merged Pull Requests

- [#107](https://github.com/Qredence/fleet-rlm/pull/107): Add Daytona source staging and refresh workspace UX.

## [0.4.95] - 2026-03-05

### Highlights (User Impact)

- Replaced recursive delegate sub-agent flows for long-context and memory-intelligence tools with cached runtime RLM modules, reducing orchestration overhead while preserving tool response contracts.
- Simplified package/API surface by removing deprecated `fleet_rlm.stateful` exports and implementation modules that were no longer part of the active runtime path.
- Hardened delegate result normalization and fallback metadata so tool outputs remain machine-consumable even when runtime modules return loosely typed payloads.
- Introduced a new chat composer stack (`ChatInput`) with attachment chips, agent selection, and per-message "Think" trace toggling wired into WS message payloads.
- Improved WebSocket startup failure UX by surfacing actionable Modal auth guidance when malformed token credentials are detected.
- Synced release/version metadata to `0.4.95` and tightened core runtime dependency bounds to reduce resolver ambiguity across install extras.

### Added

- **Change:** Added frontend script `lint:robustness` as an explicit alias for lint gate execution.
  **Outcome:** Frontend lint entrypoints are clearer and easier to reuse across CI/local workflows.
- **Change:** Added modular chat composer components under `src/frontend/src/components/chat/` (`ChatInput`, prompt-input primitives, attachment/agent/settings controls).
  **Outcome:** The skill-creation composer now supports richer controls while keeping input UX composable and testable.
- **Change:** Added dedicated regex helper module `src/fleet_rlm/utils/regex.py`.
  **Outcome:** Regex utilities now have a clearer, purpose-specific import path decoupled from broader tool helper surfaces.

### Changed

- **Change:** Refactored `react/tools/delegate.py` and `react/tools/memory_intelligence.py` to execute through runtime modules (`agent.get_runtime_module`) with delegate budget/depth guards and typed output coercion.
  **Outcome:** More predictable delegate behavior with lower recursion overhead and safer response shaping.
- **Change:** Updated `core/llm_tools.py` query paths to coerce non-string LM returns to strings and normalize async result indexing.
  **Outcome:** Callers now receive consistently typed `str` outputs from LLM query helpers.
- **Change:** Removed `NotificationCenter` usage from the top-header shell layout and aligned related frontend tests/mocks.
  **Outcome:** Header surface is simplified and ReactFlow test coverage no longer emits console-error noise from incomplete mocks.
- **Change:** Replaced `PromptInput` usage in `SkillCreationFlow` with the new `ChatInput` surface and threaded `traceEnabled` / attachment metadata through submit handlers.
  **Outcome:** Frontend runtime can toggle tracing per message and stage attachment metadata without changing the current backend message contract.
- **Change:** Updated WS chat store payload construction to support per-message trace override (`trace_mode: "compact"` vs `"off"`), with matching store tests.
  **Outcome:** Trace emission behavior now aligns directly with composer-level "Think" intent.
- **Change:** Updated docs (`AGENTS.md`, `docs/reference/source-layout.md`, `docs/reference/code-health-map.md`) to clarify core host-vs-sandbox boundaries and utility module ownership.
  **Outcome:** Lower documentation drift and clearer module-level onboarding guidance.
- **Change:** Updated `pyproject.toml` dependency constraints to align base, `server`, and `full` extras for `asyncpg`, `sqlalchemy`, `greenlet`, `psycopg`, and `uvicorn` (with explicit `<major>` upper bounds), and refreshed `uv.lock`.
  **Outcome:** More consistent dependency resolution across installation modes and lower risk of accidental cross-environment drift.

### Fixed

- **Change:** Added compatibility shim behavior in `fleet_rlm.utils.tools` while re-exporting modal helpers and `regex_extract` from canonical modules.
  **Outcome:** Legacy `fleet_rlm.utils.tools` imports continue working during the transition to `fleet_rlm.utils.regex` and `fleet_rlm.utils.modal`.
- **Change:** Synchronized `src/fleet_rlm/__init__.py::__version__` with project metadata in `pyproject.toml` (`0.4.95`).
  **Outcome:** Package runtime version introspection now matches build metadata and lockfile state.

### Removed

- **Change:** Removed the deprecated `fleet_rlm.stateful` module tree and associated unit tests.
  **Outcome:** Reduced dead-code maintenance burden and eliminated obsolete stateful sandbox abstractions from the package.
- **Change:** Removed unused server service package stub and request-scoped `get_react_agent` dependency provider from `server/deps.py`.
  **Outcome:** Leaner server dependency surface with less retired wiring.

### Merged Pull Requests

- [#96](https://github.com/Qredence/fleet-rlm/pull/96): Release v0.4.95 preparation, runtime/tooling cleanup, and frontend/chat UX refinements.

## [0.4.94] - 2026-03-03

### Highlights (User Impact)

- Completed the WS-first migration by removing remaining deprecated HTTP chat compatibility surfaces.
- Improved execution tracing maintainability and readability across streaming, step-building, and websocket chat orchestration.
- Packaging now guarantees published wheels bundle synchronized frontend assets, so `fleet web` installs include the latest UI.

### Added

- **Change:** Added `execution-canvas-smoke.spec.ts` end-to-end coverage for graph lane labels, elapsed timing, and full-output rendering.
  **Outcome:** Reduced regression risk for Artifact Canvas readability and payload truncation behavior in browser flows.
- **Change:** Added release artifact integrity check script `scripts/check_wheel_frontend_sync.py` and wired it into release workflows.
  **Outcome:** Release builds now verify wheel UI payload correctness and prevent unintended frontend package leakage.

### Changed

- **Change:** Refactored websocket chat internals into smaller runtime/session helpers in `ws/api.py` without changing endpoint contracts.
  **Outcome:** Lower complexity in the main chat handler and safer maintenance of session lifecycle/persistence flow.
- **Change:** Refactored execution step and citation normalization helpers (`step_builder.py`, `streaming_citations.py`, `streaming.py`) for clearer event construction paths.
  **Outcome:** Better long-term maintainability for execution timeline/event shaping with preserved runtime behavior.
- **Change:** Updated backend/frontend docs and API contract tests to align with current WS-first routes and generated OpenAPI surfaces.
  **Outcome:** Less documentation drift and clearer integration expectations for client consumers.
- **Change:** `uv build` now runs frontend bundling in release/source builds, and local source `fleet web` now prefers `src/frontend/dist` when available.
  **Outcome:** End users get up-to-date packaged UI assets and contributors see latest local frontend output without manual asset sync.

### Fixed

- **Change:** Mounted frontend `branding/` static assets in FastAPI alongside `/assets` for Web UI serving.
  **Outcome:** Brand/logo assets (for example `/branding/logo-mark.svg`) now load correctly instead of falling through to SPA HTML fallback.

### Removed

- **Change:** Removed deprecated HTTP chat router and retired frontend `rlm-api` compatibility exports/types (`/api/v1/chat`, `rlmCoreEndpoints` surface).
  **Outcome:** Smaller API/client surface area and reduced risk of accidental dependence on removed paths.

### Merged Pull Requests

- [#94](https://github.com/Qredence/fleet-rlm/pull/94): Remove deprecated HTTP chat compatibility and related cleanup.
- [#95](https://github.com/Qredence/fleet-rlm/pull/95): Filesystem UI and follow-up fixes across frontend/backend surfaces.

## [0.4.93] - 2026-03-03

### Highlights (User Impact)

- Improved ReAct responsiveness with async-first DSPy delegation and realtime reasoning stream fixes.
- Removed deprecated retired API surfaces and compatibility layers to reduce contract drift and maintenance overhead.
- Hardened config/env parsing and made server imports lazier so config modules can be imported without requiring FastAPI/uvicorn.

### Changed

- **Change:** Migrated ReAct delegation/streaming paths to async-first DSPy flow and updated frontend reasoning event adapters.
  **Outcome:** More reliable realtime reasoning updates and smoother long-running interactive sessions.
- **Change:** Consolidated on canonical backend/frontend API paths and removed obsolete retired routes/modules.
  **Outcome:** Smaller supported surface area with clearer runtime contracts and less accidental integration with deprecated endpoints.
- **Change:** Centralized duplicated environment parsing helpers and reused them across analytics/core/server config modules.
  **Outcome:** Lower config drift and easier long-term maintenance.

### Fixed

- **Change:** Resolved reasoning-stream consistency issues in the realtime event pipeline.
  **Outcome:** Reasoning output is delivered more consistently in chat/streaming clients.
- **Change:** Made `fleet_rlm.server` imports lazy for config-only consumers.
  **Outcome:** Importing runtime config no longer hard-requires FastAPI/uvicorn in non-server contexts.
- **Change:** Aligned `fleet_rlm.__version__` with project metadata in `pyproject.toml`.
  **Outcome:** Restored release metadata consistency and unblocked release/UI schema CI checks.

### Merged Pull Requests

- [#90](https://github.com/Qredence/fleet-rlm/pull/90): Remove deprecated retired API surfaces and clean up unused paths.
- [#91](https://github.com/Qredence/fleet-rlm/pull/91): Refactor env parsing helpers and harden config imports.
- [#92](https://github.com/Qredence/fleet-rlm/pull/92): Async-first DSPy delegation + realtime reasoning stream fixes.

## [0.4.92] - 2026-02-28

### Changed

- **Change:** Aligned package metadata/version exports and hardened root lazy-export surface in `fleet_rlm.__init__`.
  **Outcome:** `__version__` now matches project metadata and static analysis tooling can resolve package exports without changing lazy import behavior.
- **Change:** Modernized FastAPI server contracts for `fastapi>=0.134.0,<1` by introducing reusable `Annotated` dependency aliases and explicit route return/response models.
  **Outcome:** Cleaner dependency injection, tighter OpenAPI fidelity (including `/api/v1/chat` and `/api/v1/auth/*`), and improved generated frontend typing.
- **Change:** Marked retired SQLite compatibility CRUD endpoints (`/api/v1/tasks*`, `/api/v1/sessions*` except `/api/v1/sessions/state`) as deprecated in API schema and documented v0.5.0 removal intent.
  **Outcome:** Existing behavior remains intact while making migration and cleanup policy explicit for the next release cycle.

## [0.4.9] - 2026-02-27

### Changed

- **Change:** Upgraded core development and runtime dependencies: fastapi[standard] to >=0.133.1, websockets to >=16, ruff to >=0.15.4, ty to >=0.0.19.
  **Outcome:** All lint, type-check, and unit test gates pass with upgraded versions; fully backward compatible with no code changes required.
- **Change:** Implemented Wave 7.1 structural simplification with canonical package regrouping and one-release compatibility shims (`server/routers/ws/`, `server/execution/`, `react/tools/`, `terminal/chat.py`, `server/runtime_settings.py`, `react/signatures.py`, `models/streaming.py`).
  **Outcome:** Cleaner module ownership and reduced namespace ambiguity without intentional HTTP/WS/frontend contract drift; retired import paths remain supported through `v0.5.0`.
- **Change:** Completed refactor cleanup phases for server/runtime surfaces, including app/request-bound server state lifecycle, retired SQLite isolation, and WebSocket streaming loop decomposition.
  **Outcome:** Lower runtime ambiguity, improved testability, and reduced complexity in `server` and websocket internals.
- **Change:** Consolidated duplicate server schemas and removed compatibility shim modules/routes (`server/dependencies.py`, flat `server/schemas.py`, router shim files), with planned stub routes now returning explicit `501`.
  **Outcome:** Clearer canonical imports/surfaces and more truthful API behavior for unimplemented endpoints.
- **Change:** Executed Wave 7 server-first simplification with contract lock: added API/WS/frontend contract tests and decomposed websocket/session/execution internals into focused modules (`ws_message_loop`, `ws_turn`, `ws_repl_hook`, `ws_session_store`, execution event sanitizer/step builder facade split).
  **Outcome:** Lower nesting/ownership ambiguity in hot paths while preserving `/api/v1/*` routes, websocket endpoints, and envelope contracts.
- **Change:** Refactored React/stateful internals for maintainability with no intentional external behavior changes: extracted streaming citation assembly (`react/streaming_citations.py`), normalized tool-builder contexts, deduped chat result shaping, and centralized stateful result/workspace adapters.
  **Outcome:** Reduced duplicated logic and clearer module boundaries with frontend/backend wiring preserved (`/api/v1/ws/chat`, `/api/v1/ws/execution`, runtime endpoints, and frontend URL derivation semantics).

## [0.4.8] - 2026-02-24

### Highlights (User Impact)

- Completed milestone `v0.4.8` end-to-end across Phase 0-4: foundation hardening, DB/schema enablers, Canvas UX delivery, telemetry propagation, and live integration validation.
- Upgraded the browser chat and artifact surfaces with AI Elements rendering, typed timeline/preview summaries, and richer graph diagnostics.
- Shipped runtime/privacy stabilization: simplified settings, LM runtime wiring, anonymous telemetry defaults, and UI-to-backend telemetry preference enforcement.

### Added

- **Change:** Added Codex multi-agent delivery bootstrap and phase runbook system for milestone execution (`QRE-321`).
  **Outcome:** Repeatable, documented phase-by-phase delivery workflow with stronger execution hygiene.
- **Change:** Added deterministic RLM mock trajectory assessment coverage and live integration validation harness/test (`QRE-300`, `QRE-301`).
  **Outcome:** Both fast deterministic regression confidence and credential-gated end-to-end tracing validation are now available.
- **Change:** Added RLM/DSPy + Modal infrastructure persistence schema (`QRE-312`, `QRE-313`) and Neon optimization pass (`QRE-314`).
  **Outcome:** Better trace/program persistence and improved Postgres performance characteristics for Neon deployments.
- **Change:** Added Canvas graph/timeline/preview feature set: tool badges, REPL code preview, failed-node error details, trajectory TAO chain view, edge elapsed labels, typed timeline summaries, typed final-output rendering (`QRE-302`, `QRE-304`, `QRE-305`, `QRE-306`, `QRE-307`, `QRE-309`, `QRE-310`).
  **Outcome:** Artifact analysis is substantially more readable and actionable in the UI.
- **Change:** Added AI Elements chat QA + renderer hardening artifacts, including deterministic `/__dev/chat-elements` route and renderer coverage (`QRE-322`).
  **Outcome:** Stable visual QA path and stronger regression protection for chat rendering behavior.

### Changed

- **Change:** Refactored backend architecture boundaries and runtime/demo separation (`QRE-296`, `QRE-297`, `QRE-298`, `QRE-299`).
  **Outcome:** Cleaner dependency boundaries, reduced demo leakage risk, and simpler router organization.
- **Change:** Simplified settings surface to only functional settings and wired LM integration fields to runtime APIs (`QRE-318`, `QRE-319`).
  **Outcome:** More trustworthy settings UX with real runtime-backed behavior.
- **Change:** Standardized telemetry defaults and instrumentation behavior for anonymous-first operation (`QRE-316`, `QRE-317`).
  **Outcome:** Safer telemetry posture with reduced PII risk.

### Fixed

- **Change:** Fixed reasoning/thinking stream formatting and chunk coalescing issues in AI Elements chat rendering (`QRE-322`).
  **Outcome:** Reasoning panels render coherent content instead of fragmented one-word lines.
- **Change:** Implemented end-to-end telemetry preference propagation from UI toggle to backend AI analytics callback (`QRE-320`).
  **Outcome:** Disabling telemetry in UI now suppresses backend AI analytics emission for that session flow.

### Merged Pull Requests

- [#74](https://github.com/Qredence/fleet-rlm/pull/74): v0.4.8 Phase 0 bootstrap (`QRE-321`).
- [#75](https://github.com/Qredence/fleet-rlm/pull/75): v0.4.8 Phase 1 foundation (`QRE-296`, `QRE-297`, `QRE-299`, `QRE-300`, `QRE-311`, `QRE-316`, `QRE-318`).
- [#76](https://github.com/Qredence/fleet-rlm/pull/76): v0.4.8 Phase 2 feature enablers (`QRE-298`, `QRE-302`, `QRE-312`, `QRE-313`, `QRE-317`, `QRE-319`).
- [#77](https://github.com/Qredence/fleet-rlm/pull/77): v0.4.8 Phase 3 feature delivery (`QRE-304`, `QRE-305`, `QRE-306`, `QRE-307`, `QRE-309`, `QRE-310`, `QRE-314`, `QRE-320`).
- [#78](https://github.com/Qredence/fleet-rlm/pull/78): v0.4.8 Phase 4 integration validation (`QRE-301`) and chat QA follow-up integration (`QRE-322`).

### Implemented Milestone Issues

`QRE-296`, `QRE-297`, `QRE-298`, `QRE-299`, `QRE-300`, `QRE-301`, `QRE-302`, `QRE-304`, `QRE-305`, `QRE-306`, `QRE-307`, `QRE-309`, `QRE-310`, `QRE-311`, `QRE-312`, `QRE-313`, `QRE-314`, `QRE-316`, `QRE-317`, `QRE-318`, `QRE-319`, `QRE-320`, `QRE-321`, `QRE-322`.

## [0.4.7] - 2026-02-22

### Highlights (User Impact)

- Added runtime settings + connectivity diagnostics surfaces so local operators can configure and validate LM/Modal integrations from the app workflow.
- Hardened WebSocket chat/execution handling to reduce local-session regressions and improve execution event stream stability.
- Continued Web UI-first docs alignment and frontend/runtime integration cleanup for a smoother browser-based workflow.

### Added

- **Change:** Added backend runtime settings + diagnostics endpoints under `/api/v1/runtime/*` and supporting runtime settings infrastructure.
  **Outcome:** Local developers can inspect and validate runtime configuration (LM/Modal connectivity) through a dedicated API/UI workflow instead of ad-hoc environment debugging.
- **Change:** Added frontend runtime settings UI integration and runtime health warning surfacing in the skill creation flow.
  **Outcome:** The primary Web UI provides clearer runtime setup guidance and feedback while working in-browser.
- **Change:** Added/refined test coverage around runtime settings, WebSocket routing/helpers, and trajectory payload handling in the changed surfaces.
  **Outcome:** Lower regression risk for the Web UI + server integration paths.

### Changed

- **Change:** Updated docs and developer-facing guidance (`README.md`, `AGENTS.md`, docs indexes/guides) to align with runtime settings, WebSocket behavior, and the Web UI-first workflow.
  **Outcome:** Reduced documentation drift and clearer onboarding for local/browser-based usage.
- **Change:** Normalized/cleaned frontend and backend integration surfaces (including trajectory payload and retired bridge cleanup) as part of the frontend/runtime alignment work.
  **Outcome:** Simpler maintenance of the current Web UI stack and less confusion around deprecated bridge paths.
- **Change:** Performed maintenance-only code quality cleanup (CodeQL/unused variable/readability refactors) in TUI scripts/helpers via PR #67.
  **Outcome:** Improved code readability and static-analysis hygiene without intended user-facing behavior changes.

### Fixed

- **Change:** Hardened `/api/v1/ws/chat` and `/api/v1/ws/execution` behavior, including regressions around local persistence wrapper flow and bounded internal step emission.
  **Outcome:** More reliable interactive chat and execution-event streaming during local web sessions.
- **Change:** Cleaned up pytest discovery collisions for local debug scripts (`test_*.py` renamed to `debug_*.py`).
  **Outcome:** Lower risk of accidental test collection noise in local and CI test runs.

### Merged Pull Requests

- [#67](https://github.com/Qredence/fleet-rlm/pull/67): Refactor/code-quality cleanup for readability and static-analysis findings.
- [#72](https://github.com/Qredence/fleet-rlm/pull/72): Frontend runtime settings, websocket hardening, and docs sync.

## [0.4.6] - 2026-02-19

### Highlights (User Impact)

- Promoted the React Web UI to the primary interface for `fleet-rlm`, with backend-served frontend assets and end-to-end realtime chat/execution streaming.
- Introduced a dedicated `/ws/execution` channel for structured execution lifecycle events while preserving `/ws/chat` compatibility for existing clients.
- Improved terminal operator productivity with centralized keyboard shortcuts, better pane focus handling, and responsive layout behavior.
- Tightened WebSocket auth/runtime behavior and aligned docs so deployment expectations are clearer and safer.
- Aligned Neon data model docs/migrations/runtime guidance to reduce onboarding drift and improve operator setup consistency.

### Added

- **Change:** Added integrated frontend packaging/serving flow so built React assets are available directly from the backend runtime.
  **Outcome:** Users can run `uv run fleet web` for a browser-first experience without separate frontend hosting.
- **Change:** Added execution-event infrastructure and `/ws/execution` subscription support for structured lifecycle updates (`execution_started`, `execution_step`, `execution_completed`).
  **Outcome:** Artifact-canvas and observability consumers can track runs without parsing mixed chat traffic.
- **Change:** Added and documented NeonDB migration/bootstrap workflows across schema, scripts, and setup docs.
  **Outcome:** Teams have a repeatable path for provisioning and validating multi-tenant runtime persistence.

### Changed

- **Change:** Refined TUI interaction patterns with shared keyboard shortcut/focus handling plus improved input ergonomics.
  **Outcome:** Faster keyboard-driven operation and more predictable behavior across chat, sidebar, and input panes.
- **Change:** Updated WebSocket auth flow wiring and synchronized runtime docs (`README`, auth/API guides, contributor docs).
  **Outcome:** Lower auth configuration ambiguity between development and deployment environments.
- **Change:** Realigned server/runtime docs and migration references around the current Neon data model.
  **Outcome:** Reduced documentation drift between implementation and operator guidance.

### Fixed

- **Change:** Resolved WebSocket auth flow inconsistencies and related runtime expectation mismatches.
  **Outcome:** More reliable authenticated WebSocket sessions across clients.
- **Change:** Improved run-completion/event-sequencing coverage for WebSocket flows.
  **Outcome:** Lower regression risk for event ordering during execution streaming.

### Merged Pull Requests

- [#43](https://github.com/Qredence/fleet-rlm/pull/43): Add execution event streaming endpoints.
- [#44](https://github.com/Qredence/fleet-rlm/pull/44): Align Neon data model docs and migrations.
- [#46](https://github.com/Qredence/fleet-rlm/pull/46): Enhance chat/input UX with keyboard shortcuts and interaction improvements.
- [#47](https://github.com/Qredence/fleet-rlm/pull/47): Fix WebSocket auth flows and update docs.

## 0.4.5

### Highlights (User Impact)

- Major internal modularization: core driver/interpreter, ReAct agent, CLI, and terminal layers are now cleanly separated into focused modules.
- All delegate tools (`analyze_long_document`, `grounded_answer`, `triage_incident_logs`, etc.) now use true recursive sub-agents instead of single-shot RLM invocations, giving them full tool access and unified depth enforcement.
- TUI WebSocket robustness: binary frame handling and error propagation to transcript.

### Added

- **Change:** Added Ink mention-input debouncing via `MentionDebounceController` plus focused unit coverage for burst suppression and stale-response token invalidation.
  **Outcome:** `@` mention search now avoids request storms during typing and remains stable under rapid input changes.
- **Change:** Extracted `delegate_sub_agent.py` with shared `spawn_delegate_sub_agent()` helper for true recursive sub-agent spawning.
  **Outcome:** All delegate tools now use a single, consistent recursion pattern with depth enforcement.
- **Change:** Extracted agent mixins: `CoreMemoryMixin`, `DocumentCacheMixin`, `ValidationConfig`, and `ToolDelegationMixin` with dynamic `__getattr__` dispatch.
  **Outcome:** Agent class reduced from ~1000 to ~467 lines; 25+ boilerplate delegator methods replaced by dynamic dispatch.
- **Change:** Extracted core helpers into focused modules: `driver_factories.py`, `sandbox_tools.py`, `volume_tools.py`, `llm_tools.py`, `session_history.py`, `output_utils.py`, `volume_ops.py`.
  **Outcome:** Interpreter and driver are now focused on lifecycle/protocol; business logic lives in dedicated modules.
- **Change:** Extracted ReAct tools into focused modules: `document_tools.py`, `filesystem_tools.py`, `chunking_tools.py`, `tools_rlm_delegate.py`, `tools_memory_intelligence.py`, `tools_sandbox_helpers.py`.
  **Outcome:** Tool definitions are organized by domain instead of monolithic files.
- **Change:** Extracted CLI subcommands into `cli_commands/` and terminal helpers into `terminal/` subpackage.
  **Outcome:** CLI and terminal chat code is modular and easier to maintain.
- **Change:** Added `test_context_manager.py` for agent `__enter__`/`__exit__` lifecycle testing.
  **Outcome:** Context manager behavior is now covered by dedicated tests.

### Changed

- **Change:** Reworked `mentions.search` indexing/ranking with short-lived caching, scoped subtree lookup for path-prefix queries (for example `src/serv`), top-level suggestions on empty query, and common large-directory filtering (`.git`, `node_modules`, `.venv`, caches).
  **Outcome:** Mention suggestions are faster and more relevant on large repositories while reducing noisy/expensive scans.
- **Change:** Expanded mention-search regression coverage in bridge runtime and handler tests (cache reuse, ignore-list behavior, top-level empty-query behavior, scoped subtree routing, stdio method routing).
  **Outcome:** Higher confidence against mention-search regressions across bridge server and Ink clients.
- **Change:** Refreshed architecture/docs surfacing with updated diagrams and indexing, including performance-regression guide links and AGENTS quality/perf baseline command references.
  **Outcome:** Operators get clearer system topology context and easier discovery of performance guardrail workflows.
- **Change:** All RLM delegate tools (`analyze_long_document`, `summarize_long_document`, `extract_from_logs`, `grounded_answer`, `triage_incident_logs`, `plan_code_change`, `propose_core_memory_update`) and memory intelligence tools (`memory_tree`, `memory_action_intent`, `memory_structure_audit`, `memory_structure_migration_plan`, `clarification_questions`) now spawn true recursive sub-agents instead of single-shot `dspy.RLM` invocations.
  **Outcome:** Delegate tools have full ReAct tool access, unified depth tracking, and consistent delegation semantics.
- **Change:** TUI WebSocket handler (`useWebSocket.ts`) now handles binary/Blob frames with `decodeIncomingMessage` and `parseIncomingPayload` type guards.
  **Outcome:** WebSocket connections no longer crash on non-text frames.
- **Change:** TUI error events (`App.tsx`) now propagate to transcript as system messages and trigger `RESET_TURN`.
  **Outcome:** Errors are visible in the chat transcript and the input is re-enabled after failures.

### Fixed

- **Change:** Routed `mentions.search` through synchronous bridge dispatch (instead of async-only method handling) while keeping Ink RPC method alignment with bridge namespaces.
  **Outcome:** Mention-search requests reliably resolve to a valid handler in stdio bridge runtime instead of intermittent unknown-method behavior.
- **Change:** Reformatted `src/fleet_rlm/react/agent.py` and `src/fleet_rlm/react/tools_sandbox.py` to match Ruff formatter output.
  **Outcome:** CI `ruff format --check` passes consistently for the ReAct agent/tooling surface.
- **Change:** Corrected standalone terminal mention completion pattern to match non-whitespace suffixes after `@`.
  **Outcome:** `@` path suggestions now trigger reliably for common prefixes.
- **Change:** Updated bridge settings snapshot behavior to mask secret values by default in `values`, with explicit opt-in to include raw secrets.
  **Outcome:** Reduced accidental secret exposure in interactive settings payloads while preserving intentional debugging access.
- **Change:** Stabilized `notebooks/rlm-dspy-modal.ipynb` execution flow: canonical `fleet_rlm` imports, consolidated live-prerequisite gating, safer optional secret checks, and self-contained long-context analysis setup.
  **Outcome:** Notebook runs cleanly without stale import failures and no longer depends on cross-cell interpreter state.
- **Change:** Fixed all 15 pre-existing `ty check` type errors across 6 files (driver_factories, core_memory, runtime_factory, terminal/commands, terminal/settings).
  **Outcome:** `ty check src` passes with zero diagnostics.

## 0.4.4

### Highlights (User Impact)

- Safer Modal volume operations with path-boundary checks and stronger write/read consistency behavior.
- Better async runtime behavior via non-blocking interpreter execution in async server/streaming paths.
- Higher response quality visibility with configurable guardrails and streaming warning metadata.
- Simpler document/memory workflows through new convenience tools and command aliases.

### Added

- **Change:** Added async interpreter execution support via `ModalInterpreter.aexecute(...)` and async lifecycle context management (`__aenter__` / `__aexit__`).
  **Outcome:** Non-blocking async server/streaming paths with behavior parity to sync execution.
- **Change:** Added ReAct response guardrail controls with configurable modes (`off | warn | strict`) and warning propagation for low-substance responses and tool-error trajectories.
  **Outcome:** Improved response quality/safety with configurable strictness and clearer operator visibility.
- **Change:** Added persistent-volume convenience tools: `process_document`, `write_to_file`, and `edit_core_memory`.
  **Outcome:** Simpler, more ergonomic document + memory workflows for agent operations.
- **Change:** Added command aliases for `process_document`, `write_to_file`, and `edit_core_memory` in command dispatch.
  **Outcome:** These capabilities are uniformly available through command-driven UX paths.
- **Change:** Added unit coverage for async interpreter behavior, guardrails, command dispatch, and persistent memory tool behavior.
  **Outcome:** Lower regression risk and higher confidence in runtime/tooling stability.

### Changed

- **Change:** Modal runtime defaults now target Python 3.13 across config and interpreter defaults (`python:3.13-slim-bookworm`, `image_python_version="3.13"`).
  **Outcome:** Consistent runtime defaults across config and interpreter internals; reduced version drift.
- **Change:** Runtime wiring now propagates interpreter async and guardrail settings end-to-end through CLI/server/MCP/runners/agent construction.
  **Outcome:** Config changes now take effect consistently across all runtime entry points.
- **Change:** Streaming final payload now includes additive `guardrail_warnings` metadata while preserving existing trajectory/reasoning fields.
  **Outcome:** Better observability for quality issues without breaking existing payload consumers.

### Fixed

- **Change:** Hardened Modal volume path handling for sandbox tools and driver helpers to prevent path traversal outside mounted `/data`.
  **Outcome:** Tighter filesystem safety boundaries for volume-backed operations.
- **Change:** Improved volume consistency semantics for tool workflows with best-effort flush (`os.sync()` / `sync /data`) and explicit commit/reload integration (`commit()` on writes, `reload()` before reads).
  **Outcome:** More predictable persistence/read freshness across containers and sessions.

## [0.4.3] - 2026-02-15

### Highlights (User Impact)

- Packaging now reliably includes runtime Hydra config files.
- Type-checking consumers get explicit PEP 561 package typing support.

### Fixed

- **Change:** Added `fleet_rlm.conf` to setuptools package-data so Hydra config files (including `config.yaml`) are shipped in distributions.
  **Outcome:** Installed/PyPI builds no longer fail at startup with missing primary config errors.
- **Change:** Explicitly declared `py.typed` in package-data.
  **Outcome:** Downstream type checkers correctly detect and consume package type information.

## [0.4.2] - 2026-02-15

### Highlights (User Impact)

- ReAct agent alignment with DSPy primitives significantly improved reliability and composability.
- Recursive delegation is now safer (`max_depth`) and more compatible with DSPy 3.1.3 trajectories.
- WebSocket/session handling is more isolated and robust across tenants and restarts.
- API input handling now returns clearer client-facing 400 errors instead of generic server failures.

### Added

- **Change:** `RLMReActChatAgent` now subclasses `dspy.Module` with canonical `forward()`, and ReAct tools are explicitly wrapped as `dspy.Tool` (including auto-wrap for extra raw callables). (#18)
  **Outcome:** Better DSPy optimizer/module-graph compatibility and more reliable tool schema/function-calling behavior.
- **Change:** Added `rlm_query`, `edit_file`, `rlm_max_depth`, centralized recursion controls in `RlmSettings`, and depth tracking fields on the agent. (#19)
  **Outcome:** Recursive delegation and sandbox editing are available with bounded depth for safer execution.
- **Change:** Added DSPy 3.1.3 trajectory normalization helper and expanded async/streaming/core-memory test coverage (including API router regression tests).
  **Outcome:** More stable streaming/debug payloads and reduced regression risk in chat/task endpoints.
- **Change:** Added centralized Hydra config surface (`src/fleet_rlm/conf/`) and structured logging helper.
  **Outcome:** Cleaner runtime configuration and more consistent operational logging.

### Changed

- **Change:** Internal ReAct handle renamed from `self.agent` to `self.react`, and streaming references updated accordingly. (#18)
  **Outcome:** DSPy sub-module discovery is correct and maintenance/debug tooling is clearer.
- **Change:** Signature/output typing, tool list typing, and history helper usage were standardized.
  **Outcome:** Stronger type safety and more predictable runtime behavior.
- **Change:** Hydra-driven runtime wiring now consistently propagates `max_depth`, `max_iters`, and `rlm_max_llm_calls` through CLI/runners/server initialization.
  **Outcome:** Runtime limits and iteration controls are configurable from a single source instead of fragmented defaults.
- **Change:** Trajectory normalization now applies across sync and async streaming; pytest benchmark marker was registered.
  **Outcome:** More consistent trace output and cleaner test execution.

### Fixed

- **Change:** Fixed `rlm_query` answer extraction (`assistant_response`) and enforced recursion depth to prevent runaway delegation.
  **Outcome:** Correct sub-agent answers and bounded recursive execution.
- **Change:** Fixed DSPy 3.1.3 trajectory compatibility and async/streaming signature parity (`core_memory` propagation).
  **Outcome:** Cleaner, warning-free streaming behavior with more reliable tracing metadata.
- **Change:** Fixed session lifecycle issues (identity switch reset, manifest export for restart restore, reset cache cleanup, anonymous identity collision handling). (#23, #24)
  **Outcome:** Stronger tenant isolation and dependable session restore behavior.
- **Change:** Fixed API input handling for `/chat` and `/tasks/basic` to return 400 for client errors.
  **Outcome:** More accurate client-facing error semantics and easier debugging for callers.
- **Change:** Fixed FastAPI planner bootstrap compatibility for default and explicit `agent_model` paths.
  **Outcome:** More robust startup behavior across deployment configurations.

### Deprecated

- **Change:** Deprecated `load_rlm_settings()` in `core/config.py` in favor of unified Hydra config loading via `AppConfig.rlm_settings`.
  **Outcome:** Configuration now has a single authoritative loading path, reducing drift and ambiguity.

## [0.4.1] - 2026-02-12

### Added

- Native PDF ingestion support via MarkItDown for document-processing flows.
- Trajectory-focused unit coverage for MCP passthrough, runner behavior, and ReAct command paths.

### Changed

- Set RLM trajectory metadata handling to default-on across runners, ReAct tooling, and MCP server surfaces.
- Updated CLI and Python API docs to reflect trajectory defaults and current command behavior.
- Hardened CI by pinning workflow Python to `3.12`.

### Fixed

- Improved resilience in ReAct tool handling around empty-exception code paths.

### Merged Pull Requests

- [#15](https://github.com/Qredence/fleet-rlm/pull/15): Align fleet-rlm trajectory handling with DSPy RLM API.
- [#16](https://github.com/Qredence/fleet-rlm/pull/16): Enable PDF ingestion and default-on RLM trajectory metadata.

## [0.4.0] - 2026-02-12

### Breaking Changes

- Removed the retired Python interactive runtimes (Textual and prompt-toolkit).
- `fleet-rlm code-chat` is now OpenTUI-only.

### Added

- `docs/how-to-guides/using-claude-code-agents.md` for Claude Code workflows (skills, sub-agents, teams).
- `docs/reference/source-layout.md` documenting `src/fleet_rlm/` package structure.
- `docs/explanation/memory-topology.md` and moved memory-topology notes under `docs/explanation/memory-topology/`.

### Changed

- Updated package version to `0.4.0`.
- Simplified package dependencies for easier install/use with PyPI + `uv`.
- Updated CLI/docs to reflect OpenTUI-first/only interactive flow.
- Updated `AGENTS.md` to match current project conventions and runtime surfaces.

### Removed

- `src/fleet_rlm/interactive/textual_app.py`
- `src/fleet_rlm/interactive/archived_session.py`
- `src/fleet_rlm/interactive/config.py`
- `src/fleet_rlm/interactive/session.py`
- `src/fleet_rlm/interactive/ui.py`

### Internal Cleanup

- Removed empty placeholder package directories under `src/fleet_rlm/`.
- Removed checked-in `__pycache__` directories under `src/fleet_rlm/`.
- Moved non-runtime memory-topology notes out of package source and into docs.

[0.7.0]: https://github.com/Qredence/fleet-rlm/compare/v0.6.2...v0.7.0
[0.6.2]: https://github.com/Qredence/fleet-rlm/compare/v0.6.0...v0.6.2
[0.6.0]: https://github.com/Qredence/fleet-rlm/compare/v0.5.50...v0.6.0
[0.5.50]: https://github.com/Qredence/fleet-rlm/compare/v0.5.40...v0.5.50
[0.5.40]: https://github.com/Qredence/fleet-rlm/compare/v0.5.31...v0.5.40
[0.5.31]: https://github.com/Qredence/fleet-rlm/compare/v0.5.3...v0.5.31
[0.5.3]: https://github.com/Qredence/fleet-rlm/compare/v0.5.2...v0.5.3
[0.5.2]: https://github.com/Qredence/fleet-rlm/compare/v0.5.1...v0.5.2
[0.5.1]: https://github.com/Qredence/fleet-rlm/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/Qredence/fleet-rlm/compare/v0.4.99...v0.5.0
[0.4.3]: https://github.com/Qredence/fleet-rlm/compare/v0.4.2...v0.4.3
[0.4.2]: https://github.com/Qredence/fleet-rlm/compare/v0.4.1...v0.4.2
[0.4.1]: https://github.com/Qredence/fleet-rlm/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/Qredence/fleet-rlm/releases/tag/v0.4.0


### Validated configuration and DSPy integration

- Load schema-3 non-secret TOML settings with explicit source precedence and safe provenance.
- Retain decision probabilities/confidence for routing and batch decisions.
- Honor DSPy invocation query budgets and promote native child artifacts only on successful completion.
- Support role-specific generation options without changing the shared turn deadline.
