# Release 0.20.0: Neon Auth and Multi-User Project Isolation

*   **Author:** Zachary BENSALEM
*   **Status:** Accepted
*   **Date:** 2026-12-28

--------------------------------------------------------------------------------

## Overview

Fleet-RLM `0.19.0` operates as a single-tenant workspace. Any caller holding the shared `FLEET_API_BEARER_TOKEN`—or connecting from local loopback when no bearer token is set—can read, modify, and delete every project, thread (`sessions`), uploaded file, memory, installed Skill, and optimization run in the database.

Release `0.20.0` adds per-user authentication backed by **Neon Auth (Managed Better Auth)** and structural multi-user project isolation (`project_members`) across all nine existing resource routers (plus a new `http/auth.py` identity router, ten routers total). Zero-config local single-user installs (`fleet-rlm serve`) remain unchanged, and legacy bearer-token deployments keep project, thread, file, and chat flows working without mandatory cloud login (with workspace-admin endpoints gated behind `FLEET_PROVIDER_ADMIN_TOKEN` when configured). Workspace-wide operations (LLM providers, global settings mutations, optimization, global Skills, and global memories) are restricted to explicit administrators configured outside Neon Auth's unverified signup claims and fixed JWT roles.

*Domain terminology used in this specification (see [Fleet Architecture Guide](../architecture.md)):*

*   **RLM (Recursive Language Model):** Fleet's DSPy agent that runs multi-step Python turns in a Daytona sandbox; **GEPA** is Fleet's offline prompt optimizer under `/api/optimize`.
*   **Skill (`SKILL.md`):** Reusable Markdown instructions installed at `bundled` (shipped with Fleet), `global` (workspace-wide, `project_id IS NULL`), or `project` scope. Each project has a versioned policy (`policy_version`) with `default_pins` (auto-loaded Skills) and `skill_allowlist` (`None` inherits all available Skills; `[]` disables all Skills).
*   **Memory & `refine_turn`:** Extracted facts (`project` or `global` scope) and turn-learned procedures (`session`, `project`, or `global` scope) saved via `POST /api/memories` (`refine_turn`) and reviewed on the Memories page.
*   **Publication:** Explicitly copying a thread file, reviewed turn answer (`reviewed_answer()`), or edited document into a project's versioned file catalog (`http/publication.py`).

## The Problem

Deploying Fleet-RLM `0.19.0` to more than one person exposes four structural defects:

1.  **No per-user identity or project boundary.** Projects, threads (`sessions`), files, and memories have no owner or membership table. Every request executes in one shared workspace namespace, so user A can open user B's projects, read user B's Daytona sandbox files, and inject prompts into user B's active threads.
2.  **Six cross-tenant and denial-of-service gaps in existing routes:**
    *   **Gap 1 (Memories leakage):** `GET /api/memories` returns every memory globally when unfiltered; session-scoped procedures enforce `project_id IS NULL` (`ck_memories_owner` in `db/models.py`); `PATCH`/`DELETE`/`POST /api/memories` perform no membership or admin checks; `_memory_views()` exposes `origin_session_id`, `origin_run_id`, and derived `project_id` on `global` memories to non-members; and `record_memory_evidence` streams `origin_session_id` into turn Activity evidence on recalled `global` memories.
    *   **Gap 2 (Skills leakage, squatting, and delete blocking):** `GET /api/skills?project_id=<id>` and `GET /api/skills/{name}?project_id=<id>` return any private project's Skill names and `SKILL.md` body; `db/skills.py:install_skill` lets any regular user squat a global Skill name from a private project (`409` on global install); and `delete_global_skill()` blocks global deletion while any unarchived project references the Skill in `default_pins` or `skill_allowlist`.
    *   **Gap 3 (Provider deletion blocking):** `db/providers.py:delete_llm_provider` scans `Session.model_override` across all users, allowing any regular user's thread override to block an administrator from deleting or rotating a deprecated LLM provider (`409`).
    *   **Gap 4 (Publication pre-auth upload & oracle):** `http/publication.py` calls `reviewed_answer()` and uploads bytes to object storage before checking that the source session belongs to the target project (cross-tenant existence/hash oracle and orphan S3 upload).
    *   **Gap 5 (Chat semaphore exhaustion & unguarded routers):** `http/chat.py` acquires `runtime.turn_semaphore` before checking session existence or project membership, allowing an authenticated non-member to exhaust worker turn permits; `projects.py` (including `edit_policy` probing private Skills before locking and unguarded `GET /projects/{id}/skills`), `sessions.py` (including `get_chat_model` and `delete_session`), `files.py` (including live Daytona browse/download), `stored_files.py`, `settings.py`, `providers.py`, and `optimize.py` have no per-principal checks; and `http/turn/state.py:trace_link` exposes `mlflow_tracking_uri` to all callers.
    *   **Gap 6 (No per-user turn concurrency bound):** Shared worker turn capacity has no per-user active-turn ceiling, so one authenticated user can occupy every concurrent turn slot on a shared deployment.
3.  **Unsafe admin and token-lifecycle defaults if wired naively.**
    *   Managed Better Auth defaults "Verify email at signup" to off and emits fixed-claim EdDSA JWTs (`role: "authenticated"`) with no custom roles. Matching an email allowlist (`FLEET_ADMIN_EMAILS`) would allow an unauthenticated attacker to register an admin's email and take over workspace providers and global settings.
    *   `frontend/src/App.tsx` renders `<Workspace key={token} ... />`, while `createApi(token)` and `DefaultChatTransport` capture a static `Authorization` header. Passing a 15-minute Neon Auth EdDSA JWT through `token` would either unmount the workspace and abort active SSE turns every 15 minutes or fail with `401` on expiration.
    *   `frontend/src/main.tsx` uses `HashRouter` while `serve_web()` mounts `app.frontend(..., fallback=None)` (verified `404` on unknown paths by `.circleci/smoke-wheel.sh`), so path-based password-reset links would `404` without landing on `/` and extracting query parameters before hash routing.
    *   `http/access.py` intentionally enforces authentication on every `/api/*` path before routing (requiring public `/auth-config` to mount outside `/api/`), requires Uvicorn's `--forwarded-allow-ips` behind TLS-terminating proxies so ASGI `scope["scheme"]` reflects `"https"`, and `SettingsDialogBody.tsx` combines admin-only Global Workspace Models and per-user Session Model Override in one form while calling `GET /api/providers` on the Models tab.
4.  **Silent data disappearance on upgrade.** Enabling Neon Auth on an existing single-tenant deployment would hide pre-existing projects unless they are backfilled into a deterministic workspace membership principal and given an explicit CLI ownership transfer path.

## Goals

*   **Per-user authentication with Neon Auth:** Verify Neon Auth EdDSA (Ed25519) JWTs asynchronously against the branch JWKS endpoint with single-flight caching, while keeping zero-config local loopback mode (`fleet-rlm serve`) unchanged and preserving legacy bearer data-plane workflows.
*   **Single structural tenancy model across all nine existing resource routers:** Resolve every caller at `WorkspaceAccess` into one `Principal(user_id, is_admin, auth_kind)` (`fleet:workspace` for local/legacy, `fleet:admin-token` for break-glass admin tokens under Neon Auth, `neon:<sub>` for Neon Auth users) and enforce private-by-default project access through `project_members(project_id, user_id, role)` with no Postgres RLS and no auth-mode branching inside repositories.
*   **Hardened workspace administration without extra DB machinery:** Enforce admin-only access for provider registry routes, global workspace settings mutations and operational status, optimization routes, global Skill installation/deletion, and global memory mutations via `FLEET_ADMIN_USER_IDS` (O(1) in-memory check, zero per-request DB query) and optional `FLEET_PROVIDER_ADMIN_TOKEN`.
*   **Close all six cross-tenant and DoS gaps:** Remediate every memory, Skill, provider-deletion, publication pre-auth upload, chat-semaphore ordering, router/turn-evidence principal check, and per-user turn-concurrency gap before shipping multi-user auth.
*   **Headless Fluid Functionalism auth UI with uninterrupted 15-minute JWT refresh:** Ship email/password sign-in, sign-up, verification-code, forgot-password, and reset-password views built on `@neon/auth` and Fleet's local UI wrappers (see [frontend/README.md](../../frontend/README.md#design-policy-in-lint)), mount public `GET /auth-config` outside `/api/`, key `<Workspace>` by `${principal.user_id}:${principal.auth_kind}`, and route all API and SSE chat requests through a single `authFetch` wrapper so active turns survive token rotation.
*   **Safe migration for existing deployments:** Backfill pre-existing projects into `project_members` under `fleet:workspace`, provide `fleet-rlm auth transfer-projects` for explicit ownership handoff, and surface a notice to admins when unclaimed `fleet:workspace` projects exist under Neon Auth.

## Non-Goals

*   **Project sharing UI, member invitations, or Neon Auth Organizations:** Projects stay private to their creator in `0.20.0`. The `project_members` schema prepares for sharing without adding invite flows or RBAC roles (`viewer`/`editor`) in this release.
*   **Per-user storage-byte caps, project-count caps, and project/file deletion lifecycle:** Fleet `0.19.0` supports only project archiving (never permanent deletion of projects or `ProjectFile` versions), so enforcing a storage cap without deletion/GC would permanently lock users out of uploads. Storage quotas, project caps, and project deletion/GC are deferred to a dedicated Quotas & Storage Lifecycle release.
*   **Database-backed dynamic admin grants (`fleet_admins` table):** Deferred until runtime admin grants without worker restarts are demonstrated as a requirement; `Principal.is_admin` allows adding a DB admin store later without changing routers or repositories.
*   **Social OAuth providers (`FLEET_NEON_AUTH_OAUTH_PROVIDERS`):** Deferred to a follow-up PR once social OAuth credentials and cross-browser callback verification are configured and live-tested.
*   **Postgres Row-Level Security (RLS):** Authorization is enforced structurally in Python repositories and SQL queries so `0.21.0` Neon Realtime remains compatible.
*   **Self-managed Better Auth, same-origin FastAPI auth reverse proxy, or unsupported Managed plugins:** No MFA/2FA, Passkeys, SSO/SAML, API keys, custom JWT claims, or running `betterAuth()` inside FastAPI.
*   **Hosted Python Neon Functions, external GEPA worker, or Neon Realtime:** Deferred to Release `0.21.0`.
*   **Daytona sandbox Python 3.14 image upgrade:** Tracked in a separate PR/release.

## Open Questions

None.

## Critical User Journeys (CUJs)

### CUJ 1: Zero-Config Local Single-User Install (`fleet-rlm serve`)

*   **Given:** A developer installs `fleet-rlm==0.20.0` locally without setting `NEON_AUTH_BASE_URL`, `FLEET_API_BEARER_TOKEN`, `FLEET_PROVIDER_ADMIN_TOKEN`, or `FLEET_SHARED_DEPLOYMENT=true`, and starts `fleet-rlm serve` on `127.0.0.1:8000`.
*   **When:** They open `http://127.0.0.1:8000` in a browser, create a project, start a thread, edit workspace settings, and add an LLM provider.
*   **Then:** `GET /auth-config` reports `auth_mode: "local"`, no login screen appears, `WorkspaceAccess` resolves loopback requests to `Principal(user_id="fleet:workspace", is_admin=True, auth_kind="local")`, new projects receive a `project_members` row for `fleet:workspace`, and every existing local workflow continues unchanged.

### CUJ 2: Multi-User Sign-Up, Private Project Creation, and Cross-Tenant Isolation

*   **Given:** A shared deployment has `NEON_AUTH_BASE_URL` configured, and two distinct regular users (Alice and Bob) sign up and sign in via Neon Auth.
*   **When:** Alice creates Project A, uploads a confidential file, runs a thread that generates a memory and installs a project Skill, and Bob calls `GET /api/projects`, `GET /api/memories`, and direct lookups targeting Alice's resources (`GET /api/projects/{A}`, `GET /api/projects/{A}/files`, `GET /api/projects/{A}/skills`, `GET /api/sessions/{alice_session}`, `GET /api/sessions/{alice_session}/files`, `GET /api/sessions/{alice_session}/workspace`, `GET /api/skills/{name}?project_id={A}`, `POST /api/projects/{B}/files` referencing Alice's run/answer, or `POST /api/sessions/{alice_session}/chat`).
*   **Then:** Scoped list endpoints (`GET /api/projects`, `GET /api/memories`) return `200` containing only Bob's projects, Bob's memories, and approved global memories; every direct lookup or mutation targeting Alice's project, thread, file, Skill, memory, or answer returns `404` without leaking existence, writing orphan objects to S3, or consuming `runtime.turn_semaphore` permits.

### CUJ 3: Active SSE Chat Turn Surviving 15-Minute EdDSA JWT Rotation

*   **Given:** Alice is signed in via Neon Auth and starts a multi-step RLM turn that runs longer than her current JWT's remaining lifetime (up to 15 minutes).
*   **When:** Alice's browser refreshes the EdDSA JWT via `authClient.token()` and sends follow-up API requests (file preview, memory list, or a subsequent chat message) while or after the active SSE stream runs.
*   **Then:** `<Workspace>` stays mounted because its React key is `${principal.user_id}:${principal.auth_kind}` (not the rotating JWT string), the active SSE turn completes without aborting, and subsequent API and `DefaultChatTransport` calls attach the fresh Bearer JWT via `authFetch` (retrying once on a pre-handler `401` after sleep or clock skew).

### CUJ 4: Admin-Only Workspace Operations vs. Regular User Session Controls

*   **Given:** Carol's Neon Auth subject ID is listed in `FLEET_ADMIN_USER_IDS`, while Alice is a non-admin user.
*   **When:** Alice opens Settings and attempts to view Providers, change Global Workspace Models, start an optimization run, install/delete a global Skill, or approve/promote a global memory; meanwhile Alice changes her own thread's Session Model Override, and Carol performs the workspace-wide admin actions.
*   **Then:** `GET /api/auth/me` reports `is_admin: false` for Alice and `is_admin: true` for Carol. Alice sees her Session Model Override control without admin mutation forms or `403` error banners, and any direct API call by Alice to admin endpoints returns `403`. Carol can manage providers, workspace defaults, optimization, global Skills, and global memories. Global memories visible to Alice redact `origin_session_id`, `origin_run_id`, and `project_id` to `None` whenever Alice is not a member of the originating project, and turn Activity evidence omits `origin_session_id` on recalled global memories.

### CUJ 5: Upgrading an Existing Single-Tenant Deployment to Neon Auth

*   **Given:** An operator upgrades an existing `0.19.0` database containing 10 projects and switches the deployment from shared bearer token to Neon Auth.
*   **When:** The operator drains workers, snapshots Neon, runs `fleet-rlm migrate`, enables Neon Auth and registers Fleet's origin as a Trusted Domain, configures `NEON_AUTH_BASE_URL` (removing `FLEET_API_BEARER_TOKEN`), signs up in Fleet, reads their Neon Auth `sub` UUID from the Neon Console or `GET /api/auth/me`, adds it to `FLEET_ADMIN_USER_IDS` and restarts Fleet, and runs `fleet-rlm auth transfer-projects --from fleet:workspace --to <target-sub>`.
*   **Then:** Migration backfills all 10 existing projects into `project_members` under `fleet:workspace` so no project is exposed to arbitrary new sign-ups; the admin Settings dialog notes that unclaimed `fleet:workspace` projects exist; and `transfer-projects` reassigns ownership atomically in Postgres so those projects appear in the target user's workspace with all threads, files, and memories intact.

### CUJ 6: Password Reset Under `HashRouter`

*   **Given:** Fleet serves the compiled SPA from `serve_web()` (`fallback=None`) using `HashRouter`, and password-reset emails link to `/?token=...` (configured via `redirectTo: window.location.origin + "/"`).
*   **When:** A user clicks a password-reset link landing on `/?token=...` (or `/?error=INVALID_TOKEN`).
*   **Then:** Before `HashRouter` mounts, `consumeAuthLandingParams()` reads `?token=` / `?error=` into in-memory React state and calls `history.replaceState(null, "", "/#/auth/reset-password")` (leaving no secret token in the URL query string or hash), and the reset-password screen submits the new password without hitting a `404`.

## Technical Plan (Architecture)

### 1. System Topology & Authentication Flow

Fleet-RLM resolves every HTTP caller at the edge into one immutable `Principal` object (zero edge DB queries) and enforces project tenancy structurally through `project_members` without Postgres Row-Level Security (RLS) or auth-mode branching inside repositories.

```mermaid
flowchart LR
    Browser["Browser SPA (HashRouter + @neon/auth)"] -->|"1. Boot: GET /auth-config"| API_Public["FastAPI Public Routes (/healthz, /readyz, /auth-config, /)"]
    Browser -->|"2. Sign-in / token() (15m EdDSA JWT)"| NeonAuth["Neon Auth (Managed Better Auth)"]
    Browser -->|"3. /api/* + Bearer JWT (or loopback / legacy bearer)"| Edge["WorkspaceAccess ASGI Middleware"]
    Edge -->|"EdDSA verify (single-flight JWKS cache)"| AuthMod["fleet_rlm.auth (JWKS + Principal)"]
    Edge -->|"request.state.principal = Principal(...)"| Routers["9 Resource Routers + http/auth"]
    Routers -->|"Unconditional JOIN project_members on user_id"| DB["Neon Postgres 18"]
    AdminCLI["fleet-rlm auth transfer-projects"] -->|"Reassign project_members rows"| DB
```

### 2. Auth Modes, `Settings` Validation, and `Principal` Contract

A new leaf module `backend/src/fleet_rlm/auth.py` (using `pyjwt` added via `uv add` alongside existing `cryptography`, registered in `backend/pyproject.toml` `[tool.importlinter]` on the `llm | auth` layer alongside `llm`, with a new protected contract `"Only auth imports jwt"`) owns `Principal`, `AuthMode`, user-ID formatting, and async EdDSA JWKS verification.

```python
type AuthMode = Literal["local", "bearer", "neon_auth"]
type AuthKind = Literal["local", "workspace_bearer", "provider_admin", "neon_jwt"]

@dataclass(frozen=True, slots=True)
class Principal:
    user_id: str          # "fleet:workspace", "fleet:admin-token", or "neon:<sub>"
    is_admin: bool        # workspace-wide admin read/mutation capability
    auth_kind: AuthKind
    email: str | None = None
    name: str | None = None
```

#### Startup Settings Contract (`backend/src/fleet_rlm/config.py`)

New `Settings` fields (with `AliasChoices` for Neon-injected env vars):

| Setting | Env Variable(s) | Default | Purpose |
| --- | --- | --- | --- |
| `neon_auth_base_url` | `FLEET_NEON_AUTH_BASE_URL`, `NEON_AUTH_BASE_URL` | `None` | Managed Better Auth issuer & browser base URL (validated via `secure_endpoint_scheme` + `_has_unsafe_url_chars`, no credentials, HTTPS required for non-loopback) |
| `neon_auth_jwks_url` | `FLEET_NEON_AUTH_JWKS_URL`, `NEON_AUTH_JWKS_URL` | Derived `${neon_auth_base_url}/.well-known/jwks.json` | EdDSA JWKS endpoint (same HTTPS/no-credentials validation as `neon_auth_base_url`) |
| `neon_auth_require_email_verification` | `FLEET_NEON_AUTH_REQUIRE_EMAIL_VERIFICATION` | `False` | Mirrors the Neon Auth branch's "Verify email at signup" setting so the SPA shows the 6-digit verification-code step after sign-up |
| `admin_user_ids` | `FLEET_ADMIN_USER_IDS` | `[]` | Neon Auth admin subject IDs (`<sub>` or `neon:<sub>`, normalized to `frozenset[str]` of `neon:<sub>`) |
| `max_concurrent_turns_per_user` | `FLEET_MAX_CONCURRENT_TURNS_PER_USER` | `0` (`2` recommended in shared deployments) | Per-user active running-turn cap enforced uniformly whenever `> 0` (`0` disables; no `auth_mode` branching) |

**Fail-closed `Settings` rules:**

1.  **Three mutually exclusive workspace auth modes:**
    *   `neon_auth`: `neon_auth_base_url` is set. Startup **fails** if `api_bearer_token` is also set (eliminating dual workspace auth and forgotten shared-token backdoors). Loopback auto-login is disabled automatically whenever `neon_auth_base_url` is set, even if `shared_deployment=False`.
    *   `bearer`: `api_bearer_token` is set and `neon_auth_base_url` is unset. Preserves `0.19.0` project, thread, file, and chat workflows under `FLEET_API_BEARER_TOKEN`; when `FLEET_PROVIDER_ADMIN_TOKEN` is set, workspace-admin operations require `FLEET_PROVIDER_ADMIN_TOKEN`.
    *   `local`: neither `neon_auth_base_url` nor `api_bearer_token` is set. Startup fails if `shared_deployment=True` (shared deployments must choose either `neon_auth` or `bearer`).
2.  **`provider_admin_token`:** Remains required and distinct from `api_bearer_token` in `bearer` + `shared_deployment=True` mode; remains **optional** in `neon_auth` mode for headless/break-glass admin automation.
3.  **No `FLEET_ADMIN_EMAILS`:** Email strings are never consulted for authorization.

#### Principal Resolution Truth Table (`backend/src/fleet_rlm/http/access.py`)

Every `/api` and `/api/*` request resolves deterministically via `Authorization: Bearer <token>` (or direct loopback in `local` mode):

| `auth_mode` | `provider_admin_token` set? | Credential Presented | Resolved `Principal` |
| --- | --- | --- | --- |
| `local` | No | Direct loopback (no proxy headers) | `("fleet:workspace", is_admin=True, "local")` |
| `local` | Yes | Direct loopback without admin token | `("fleet:workspace", is_admin=False, "local")` |
| `local` | Yes | Direct loopback + `provider_admin_token` | `("fleet:workspace", is_admin=True, "provider_admin")` |
| `bearer` | No | Direct loopback + `api_bearer_token` | `("fleet:workspace", is_admin=True, "workspace_bearer")` |
| `bearer` | No | Remote HTTPS + `api_bearer_token` | `("fleet:workspace", is_admin=False, "workspace_bearer")` |
| `bearer` | Yes | `api_bearer_token` | `("fleet:workspace", is_admin=False, "workspace_bearer")` |
| `bearer` | Yes | `provider_admin_token` | `("fleet:workspace", is_admin=True, "provider_admin")` |
| `neon_auth` | Yes | `provider_admin_token` | `("fleet:admin-token", is_admin=True, "provider_admin")` |
| `neon_auth` | Any | Verified Neon Auth EdDSA JWT | `(f"neon:{sub}", is_admin=(user_id in normalized_admin_user_ids), "neon_jwt")` |

*   **Non-tenant `fleet:admin-token` isolation:** In `neon_auth` mode, `provider_admin_token` resolves to `user_id="fleet:admin-token"`. Because `project_members` only allows `fleet:workspace` or `neon:<sub>`, `fleet:admin-token` naturally sees zero projects (including quarantined legacy `fleet:workspace` projects), cannot read or mutate any tenant's data, and is explicitly rejected with `403` on `POST /api/projects`.
*   **HTTPS enforcement (Uvicorn proxy trust model):** Keep `WorkspaceAccess` using `local = not settings.shared_deployment and _direct_loopback(request)` and checking **only** `request.scope.get("scheme") == "https"` whenever `not local` (matching existing `http/access.py:48,62`). Local `http://127.0.0.1:8000` dev/verification works in `neon_auth` mode when `shared_deployment=False` and direct loopback has no proxy headers; when `shared_deployment=True`, HTTPS is required even on direct loopback. Non-loopback requests in `local` mode always return `401` (even when `provider_admin_token` is supplied). Behind a TLS-terminating ingress, operators configure Uvicorn's `--proxy-headers --forwarded-allow-ips <ingress-cidr>` (or `FORWARDED_ALLOW_IPS`, as documented in [operating-fleet-rlm.md](../runbooks/operating-fleet-rlm.md#L48)) so Uvicorn promotes `scope["scheme"]` exclusively for trusted proxy peers. Never trust raw `X-Forwarded-Proto` headers inside `WorkspaceAccess`.
*   **EdDSA JWT & JWKS verification (`fleet_rlm.auth.NeonAuthVerifier`):**
    *   Require algorithm strictly in `{"EdDSA"}` (reject `HS256`, `RS256`, `none`). Do **not** require `header.typ` or `jwk.use` (verified on a disposable Neon Auth branch on 2026-12-28 that Managed Better Auth omits both; pinned by unit fixtures in `tests/test_auth.py`). Parse keys via `jwt.PyJWKSet.from_dict`.
    *   Validate **both `iss` and `aud`** strictly against the origin only (`f"{scheme}://{netloc}"`) of `neon_auth_base_url` (with path, query, and fragment stripped; verified on 2026-12-28 and pinned by unit fixtures). Validate `exp`/`nbf` with 30s leeway (live TTL is 900s) and non-empty `sub` matching `^[A-Za-z0-9._:@-]{1,128}$`.
    *   **Fail-closed ban check:** Reject `claims.get("banned") is True` with `403 Account is disabled` unless `claims.get("banExpires")` parses cleanly (ISO-8601 UTC timestamp or numeric epoch seconds) as a timestamp strictly in the past. Ignore `claims.get("role")` and `claims.get("emailVerified")` for admin authorization.
    *   **JWKS caching & failure modes:** Hold a shared `httpx.AsyncClient(timeout=5.0, follow_redirects=False)` with an `asyncio.Lock` single-flight cache (10-minute TTL). On unknown `kid` (after validating `kid` against `^[A-Za-z0-9._-]{1,128}$`), trigger at most one forced refresh per `UNKNOWN_KID_REFRESH_COOLDOWN_SECONDS = 10.0` window. If a scheduled refresh fails transiently while cached keys exist, continue serving stale cached keys (stale-while-revalidate) and log a warning. Return `503 Service Unavailable` (never `401`) only when no cached keys exist and the JWKS endpoint is unreachable or returns empty/invalid keys. After such a failure, answer `503` without another fetch until the same cooldown has passed.
*   **FastAPI dependencies (`http/access.py` & `http/dependencies.py`):**
    *   `PrincipalDep = Annotated[Principal, Depends(require_principal)]` — provides the resolved `Principal` to resource routes.
    *   `AdminDep = Annotated[Principal, Depends(require_admin)]` (plus router-level `dependencies=[Depends(require_admin)]` on `providers.router` and `optimize.router`, matching existing `http/providers.py:25`) — returns `403` when `not principal.is_admin`.

### 3. Database Schema & Migration `0033`

#### Alembic Migration `backend/alembic/versions/0033_neon_auth_tenancy.py`

Adds `project_members` and backfills pre-existing projects atomically (no `fleet_admins` table, no changes required to `scripts/neon/fleet_roles.sql` because `ALTER DEFAULT PRIVILEGES` already grants `SELECT, INSERT, UPDATE, DELETE` on new `public` tables to `app_runtime`):

```sql
CREATE TABLE project_members (
    project_id UUID NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    user_id    TEXT NOT NULL CONSTRAINT ck_project_members_user_id CHECK (user_id ~ '^(fleet:workspace|neon:[A-Za-z0-9._:@-]{1,128})$'),
    role       TEXT NOT NULL DEFAULT 'owner' CONSTRAINT ck_project_members_role CHECK (role IN ('owner')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (project_id, user_id)
);
CREATE INDEX idx_project_members_user_project ON project_members (user_id, project_id);

-- Backfill every pre-existing project into the deterministic legacy workspace principal.
INSERT INTO project_members (project_id, user_id, role)
SELECT id, 'fleet:workspace', 'owner'
FROM projects
ON CONFLICT DO NOTHING;
```

### 4. Structural Authorization Across All Nine Existing Resource Routers

HTTP-facing query and lock entrypoints accept `user_id: str` and join `project_members` unconditionally with **zero `if is_admin` bypass** and **zero auth-mode branching**. Post-admission internal helpers (e.g., RLM tools in `db/projects.py` and `TurnExecution.prepare()` after admission already verified membership) remain free of `user_id`. Missing or unauthorized resources return `404` uniformly to prevent cross-tenant existence oracles.

*(Terminology note: `db/projects.py:lock_member` locks a session belonging to an active project; it is distinct from the `project_members` user-membership table, and now verifies `project_members` membership via `lock_active_project`.)*

| Router / Module | Structural Authorization & Gap Remediation |
| --- | --- |
| **`http/projects.py` & `db/projects.py`** | `POST /api/projects` rejects `auth_kind == "provider_admin"` in `neon_auth` mode (`403`) and inserts `Project` + `ProjectMember(project.id, principal.user_id, "owner")` in one transaction. `GET /api/projects`, `_require_project`, `GET /{id}/skills` (`owned_skills`), and `DELETE /{id}/skills/{name}` (`remove_skill`, existing project Skill deletion) verify `project_members` membership. `PUT /{id}/policy` (`edit_policy`) verifies membership **before** calling `skill_registry(runtime, project_id)` (closing the private Skill enumeration oracle). `db/projects.py` enforces `user_id: str` on HTTP-facing entrypoints (`lock_active_project`, `lock_member`, `edit_project`, `edit_policy`, `catalog`, `get_file`, `save_file`, `save_edit`). |
| **`http/publication.py`** | **Closes Gap 4:** `save_to_project` and `save_edit` require `user_id: str` and verify caller `project_members` access on both target `project_id` and `payload.source.session_id` (and verify `session.project_id == project_id`) inside Postgres **before** calling `reviewed_answer()` or `store_bytes()`. |
| **`http/sessions.py` & `db/sessions.py`** | `GET /api/sessions` joins `ProjectMember` on `Session.project_id`. `POST`, `GET /{id}`, `GET /{id}/chat-model`, `PATCH /{id}`, `DELETE /{id}` (locking `Session` joined to `ProjectMember`), and `GET /{id}/messages` verify membership via `lock_active_project`, `lock_member`, or `get_session_or_raise(..., user_id=principal.user_id)`. |
| **`http/files.py` & `http/stored_files.py`** | `workspace_file`, `copy_committed_file`, and `read_workspace_file` in `http/stored_files.py` require `user_id: str` and join `ProjectMember` (with `require_session(db, session_id, user_id)` on miss). Every route in `http/files.py` (`GET /files`, `POST /files`, `PUT /files/{path}`, `GET /files/{path}`, `GET /workspace`, `GET /workspace/{path}`) passes `principal.user_id` before touching S3 or Daytona. |
| **`http/chat.py`, `http/turn/memories.py`, & `http/turn/state.py`** | **Closes Gaps 5 & 6:** Verify session existence and membership (`store.get_session_or_raise(runtime.sessionmaker, session_id, user_id=principal.user_id)`) **before** calling `_acquire_turn_permit(request, runtime.turn_semaphore)`. Pass `user_id=principal.user_id` and `max_concurrent_turns_per_user` into `_admit_root` / `store.start_run`. Set `Turn.is_admin = principal.is_admin` so `trace_link()` omits `mlflow_tracking_uri` for non-admins, and sanitize internal gateway/LLM hostnames from non-admin `turn_failure_message` output. In `http/turn/memories.py:record_memory_evidence`, include `"origin_session_id"` only when `item.origin_session_id and item.scope != "global"`. In `_project_skills`, filter out vanished deleted global `default_pins` cleanly at turn admission. |
| **`http/memories.py` & `db/memories.py`** | **Closes Gap 1:** `list_memories(db, ..., user_id=principal.user_id, is_admin=principal.is_admin)` always restricts results to: (a) memories whose `project_id` is in caller's `project_members`, (b) session-scoped procedures (`project_id IS NULL`) whose `session_id` belongs to a session in caller's `project_members`, and (c) `scope == 'global'` memories (`approved IS TRUE` for non-admins; all global for admins). Verify caller membership on optional `project_id`/`session_id` filters (`404` otherwise) and on `POST /api/memories` (`refine_turn`). `PATCH`/`DELETE /api/memories/{id}` require project membership for `session`/`project` memories and `is_admin` for `global` memories (promoting to `global` requires both source membership and `is_admin`; demoting `global -> project/session` requires `is_admin` AND caller membership on the destination project/session, returning `404` otherwise). `_memory_views()` redacts `origin_session_id`, `origin_run_id`, and derived `project_id` to `None` on `global` memories whenever the caller is not a member of the originating project. |
| **`http/skills.py` & `db/skills.py`** | **Closes Gap 2:** `GET /api/skills` and `GET /api/skills/{name}` verify `project_members` membership when `project_id` is supplied (`404` otherwise). `POST /api/skills` checks `principal.is_admin` for `payload.scope == "global"` (`403`) **before** calling `workspace_file` or reading S3, and passes `principal.user_id` to `workspace_file`, `read_workspace_file`, and `lock_member`. In `db/skills.py:install_skill`, global installs (`project_id is None`) check conflicts only against bundled and global Skills (`Skill.project_id.is_(None)`). `DELETE /api/skills/{name}` requires `AdminDep`, deletes **only** the global `Skill` row under `lock_skill_name` (single-row delete, zero cross-tenant `Project` locks/writes), and `_project_skills` degrades vanished global pins gracefully at turn admission (avoiding `40P01` deadlocks and `skill_allowlist` mutation). |
| **`http/providers.py`, `db/providers.py`, & `http/models.py`** | **Closes Gap 3:** Apply `dependencies=[Depends(require_admin)]` at the `providers.router` level (eliminating the `router`/`admin_router` split so every `/api/providers*` route requires `AdminDep`). In `db/providers.py:delete_llm_provider`, retain the `409` guard strictly for `WorkspaceSettings` defaults, remove the cross-tenant `Session.model_override` scan, and delete **only** the `LLMProvider` row (single-row delete, zero `Session` locks). In `http/models.py` (`primary_chat_model` and `_resolve_chat_model`), when a session `override` references a deleted `provider/<uuid>/...`, fall back to `effective.llm_model` (preserving errors when `effective.llm_model` itself is broken). |
| **`http/settings.py`** | `PATCH /api/settings` and `DELETE /api/settings` require `AdminDep`. `GET /api/settings/models` and `GET /api/settings/chat-model` stay accessible to all authenticated principals. `GET /api/settings` stays accessible to all authenticated principals with `WorkspaceSettingsView.status: WorkspaceSettingsStatus \| None = None`: return `status=None` for non-admin principals (zero operational leakage, zero 8-field nullable churn), and return the full `WorkspaceSettingsStatus` (plus `unclaimed_workspace_projects: int = 0`, counting non-archived projects owned by `fleet:workspace`) for admins. |
| **`http/optimize.py`** | Apply `dependencies=[Depends(require_admin)]` at the `optimize.router` level so every `/api/optimize*` route returns `403` for non-admins (keeping `GET /api/optimize`'s lightweight `fail_silent_optimizations` reap restricted to admins). |

### 5. Per-User Turn Concurrency Cap (Closing Gap 6)

When `settings.max_concurrent_turns_per_user > 0` (enforced uniformly with zero `auth_mode` branching):

*   Inside `db/sessions.py:start_run`, acquire `pg_advisory_xact_lock(hashtextextended(f'fleet_user_turn:{user_id}', 0))` and count active `Run` rows (`Run.status == 'running'`) joined through `Session -> ProjectMember` on `user_id`.
*   If `active >= max_concurrent_turns_per_user`, raise `QuotaExceededError(429, "Too many concurrent turns active", retry_after=5)`.
*   Inside `http/chat.py:_acquire_root`, if `QuotaExceededError` (429) is raised, attempt one user-scoped stale-run reap (`store.reap_stale_runs(..., user_id=principal.user_id)`) and retry `start_run` once before returning `429` with `Retry-After: 5` (preventing stale crashed runs on other sessions from trapping a user in `429`).

### 6. Public Auth Config, Identity Endpoint, and Operator CLI

#### Public `/auth-config` (`backend/src/fleet_rlm/api.py`)

*   Mounted directly on `app` alongside `/healthz` and `/readyz` (outside `/api/`, so `WorkspaceAccess` requires zero path exemptions) with `Cache-Control: no-store`:

    ```json
    {
      "auth_mode": "local | bearer | neon_auth",
      "neon_auth_url": "https://<branch>.neonauth.<region>.aws.neon.tech/neondb/auth",
      "require_email_verification": false
    }
    ```

    (`neon_auth_url` is `null` outside `neon_auth` mode.)
*   Leave `serve_web()` unchanged as static `FileResponse` (preserving `.circleci/smoke-wheel.sh`, which instantiates `TestClient(app)` without starting `lifespan`), and proxy `'/auth-config': backend` in `frontend/vite.config.ts` so dev and production use the exact same bootstrap path.

#### Authenticated Identity Endpoint (`backend/src/fleet_rlm/http/auth.py`)

*   Registered in `api_router` (and added to `HTTP routers are independent` in `backend/pyproject.toml`).
*   `GET /api/auth/me` returns:

    ```json
    {
      "user_id": "neon:usr_123",
      "auth_mode": "neon_auth",
      "auth_kind": "neon_jwt",
      "is_admin": false,
      "email": "alice@example.com",
      "name": "Alice"
    }
    ```

#### Operator CLI (`backend/src/fleet_rlm/cli.py` + `backend/src/fleet_rlm/db/auth.py`)

Nested `auth` Typer command group reusing `store.create_db(settings)` and `store.check_schema_revision(engine)` (matching `cli.py:_optimize`, because `project_members` already allows DML for `app_runtime`):

*   `fleet-rlm auth transfer-projects --from <source-user-id> --to <target-user-id> [--project-id <uuid>]`
    *   Normalizes both arguments (accepts `fleet:workspace`, `neon:<sub>`, or raw `<sub>`; rejects `--from == --to` or invalid IDs).
    *   Locks matching `Project` rows `FOR UPDATE ORDER BY projects.id` inside one transaction and refuses transfer if any selected project has an active `Run(status='running')` (matching `db/projects.py:edit_project(archive=True)`).
    *   Inserts `(project_id, to_user_id, 'owner')` with `ON CONFLICT DO NOTHING` and deletes `(project_id, from_user_id)`, then prints the transferred project count.

### 7. Frontend Architecture (`@neon/auth`, Unified `authFetch`, `HashRouter` Bridge, Role-Aware UI)

#### Dependencies & Fluid Functionalism Compliance

*   Add `@neon/auth` only (no `@better-auth-ui/react`, no TanStack Query, no Sonner). Build custom Fluid Functionalism sign-in, sign-up, 6-digit verification-code, forgot-password, reset-password, and legacy bearer-token sign-in views backed by `@neon/auth` using Fleet's local UI wrappers (`Button`, `Input`, `Field`, `Alert`, `Dialog`) and semantic container styling (`bg-card border rounded-xl` — no `Card` wrapper exists in `frontend/src/components/ui/`) so [frontend/README.md](../../frontend/README.md#design-policy-in-lint) (`frontend/check-lint.mjs` rules `base-ui-bypass`, `static-jsx-style`, complexity ≤ 20, size/focus/motion tokens) passes with zero exemptions and avoids bundling TanStack Query and Sonner into `backend/web/`.

#### Boot Flow & `HashRouter` Query Bridge (`frontend/src/lib/auth.ts`, `frontend/src/App.tsx`)

```mermaid
sequenceDiagram
    participant Browser
    participant API_Public as FastAPI (/auth-config)
    participant Bridge as Query Bridge (before HashRouter)
    participant Auth as Neon Auth Client
    participant API as FastAPI (/api/*)

    Browser->>API_Public: GET /auth-config
    API_Public-->>Browser: RuntimeAuthConfig
    Bridge->>Bridge: Read ?token= and ?error= into memory before HashRouter mounts
    alt Password reset (?token= or ?error=)
        Bridge->>Browser: history.replaceState to /#/auth/reset-password (no token in URL/hash)
    end
    Browser->>Auth: authClient.token() -> fresh EdDSA JWT (cached in memory, refreshed 60s before exp)
    Browser->>API: GET /api/auth/me (Authorization: Bearer token)
    API-->>Browser: Principal { user_id, auth_kind, is_admin, email, name }
    Browser->>Browser: Mount Workspace (key=user_id:auth_kind)
```

#### Unified Authenticated Transport & Uninterrupted 15-Minute JWT Refresh (`frontend/src/lib/auth.ts`, `frontend/src/lib/api.ts`, `frontend/src/lib/chat-stream.ts`, `frontend/src/lib/chat-fetch.ts`)

*   Implement an in-memory single-flight JWT manager and one shared `authFetch(input, init)` wrapper in `frontend/src/lib/auth.ts`:
    *   Caches the current EdDSA JWT and its decoded `exp` claim, deduplicates concurrent refresh calls, and proactively refreshes via `authClient.token()` when `< 60s` remain.
    *   Consumed by **both** `createApi` and `chatFetch` (`DefaultChatTransport`), ensuring `DefaultChatTransport` receives `{}` (not `undefined`) when unauthenticated.
    *   Because `WorkspaceAccess` rejects stale/invalid JWTs before route execution or side effects, on an unexpected `401` `authFetch` performs one single-flight forced `token()` refresh and retries any replayable request (including JSON `POST`, `FormData`, and pre-stream `POST /chat`, never retrying `ReadableStream` bodies) once before invoking `onUnauthorized` (which transitions to the sign-in screen).
    *   Sign-out clears the in-memory JWT cache, clears any legacy `sessionStorage` bearer token, calls `authClient.signOut()`, and aborts active workspace requests. The sign-in screen appears only after Neon Auth confirms. A failure offers a retry.
    *   Only a `401` or an empty token ends the session. Other `token()` failures keep an unexpired JWT or raise a retryable error. A refresh that returns another `sub` reloads the workspace for that account.
*   Key `<Workspace>` in `App.tsx` by `${principal.user_id}:${principal.auth_kind}` (e.g., `"neon:<sub>:neon_jwt"`, `"fleet:workspace:local"`, `"fleet:workspace:workspace_bearer"`, or `"fleet:workspace:provider_admin"`): 15-minute JWT rotation never changes the key (so active SSE turns stay mounted), while switching between `workspace_bearer` and `provider_admin` in `bearer` mode cleanly remounts the workspace.
*   Handle `403` from `GET /api/auth/me` (e.g., banned Neon Auth account) by rendering a dedicated account-disabled screen with a **Sign out** button instead of looping back to sign-in.

#### Role-Aware UI Surface (`frontend/src/components/AppSidebar.tsx`, `SettingsDialogBody.tsx`, `MemoriesPage.tsx`, `FilePreview.tsx`)

*   Pass `principal` (`MeResponse`) and `authConfig` through `Workspace`:
    *   **Sidebar (`AppSidebar.tsx`):** Hide the **Optimization** nav item when `!principal.is_admin`. Under `neon_auth` mode, display the signed-in user's name/email and a **Sign out** action in the sidebar footer.
    *   **Router (`App.tsx`):** Redirect non-admins navigating directly to `#/optimization` back to `#/`.
    *   **Settings (`SettingsDialogBody.tsx`):**
        *   Hide both the **Providers** tab and the **Sandbox & Tracing** tab (which holds exclusively admin-only infrastructure fields including `daytona_exec_timeout_seconds`) when `!principal.is_admin`.
        *   Hide the **General** tab's Infrastructure Status section completely when `!principal.is_admin` (do not render `"Status unavailable."`).
        *   On **Models**, gate `api.listProviders()` on `principal.is_admin`, call `api.listModels()` for friendly read-only Global Workspace Model labels rendered as disabled `<Select>` controls (falling back to the raw model ID when `api.listModels()` omits an env-default ID) when `!principal.is_admin`, null-guard the `status ? <dl>...</dl> : null` LLM Base URL block (existing code dereferences `workspace.view.status.*` unconditionally in both **Models** and **Sandbox & Tracing**), and keep **Active Session Model Override** (`<ModelSelector onChange={updateSessionModel} />` + `Clear override`) interactive via the outer `<form>` submit (because `updateSessionModel` only sets `sessionModelDraft`).
        *   Disable **RLM Limits** inputs when `!principal.is_admin`; set `hasChanges = sessionOverrideChanged` for `!principal.is_admin`, hide footer **Reset defaults** while keeping **Save changes** visible (enabled only when `sessionOverrideChanged`), and inside `handleSave` skip `api.updateSettings(patch)` and execute only `onUpdateSession(session.id, { model_override: nextOverride })`.
        *   Keep `token` and `onTokenChange` required on `SettingsDialogProps` (ignored in `neon_auth` mode); keep the Settings → General bearer-token input visible whenever `auth_mode === "bearer"` regardless of `is_admin` (so `FLEET_API_BEARER_TOKEN` users can enter `FLEET_PROVIDER_ADMIN_TOKEN`), show it as **Administrator Token** in `local` mode when the server has a separate administrator token, and hide it completely in `neon_auth` mode.
        *   When `principal.is_admin && authMode === "neon_auth"` and `(status?.unclaimed_workspace_projects ?? 0) > 0`, display an informational banner at the top of **Settings → General** pointing to `fleet-rlm auth transfer-projects`.
    *   **Memories (`MemoriesPage.tsx`) & Skills (`FilePreview.tsx`):** For non-admins, hide all mutation controls (`Revoke approval`, `Approve*`, `Edit`, `Delete`) on `scope === 'global'` memory rows, hide `Approve globally` and global-approval helper copy on `project`/`session` rows, and thread `canInstallGlobal={principal.is_admin}` through `SessionWorkspace` → `WorkspaceInspector` → `FilePreview` to hide **Install globally** (server remains the authoritative `403` enforcement boundary).

## Alternatives Considered

### Alternative A: Replacing Local Loopback & Legacy Bearer Modes with Mandatory Neon Auth

*   **Pros:** Single authentication code path; no `local` or `bearer` branch in `WorkspaceAccess`.
*   **Cons:** Breaks zero-config `uv tool install fleet-rlm && fleet-rlm serve` local installs and headless bearer-token automation by requiring a cloud Neon Auth account for every local run.
*   **Reason for Rejection:** Local single-user installs without cloud login are a core product requirement, and the unified `Principal` + `fleet:workspace` backfill keeps repository code branch-free without removing local or legacy bearer modes.

### Alternative B: Allowing `FLEET_API_BEARER_TOKEN` and Neon Auth to Coexist

*   **Pros:** Headless scripts could keep calling regular project/chat routes with a static bearer token after turning on Neon Auth.
*   **Cons:** Leaves a permanent non-expiring shared shadow tenant (`fleet:workspace`) reachable alongside per-user JWTs, creates ambiguous login UX, and risks operators forgetting to remove an old shared bearer token during migration.
*   **Reason for Rejection:** Mutually exclusive workspace auth modes (`local` vs. `bearer` vs. `neon_auth`) with optional non-tenant `FLEET_PROVIDER_ADMIN_TOKEN` (`fleet:admin-token`) fail closed at startup and eliminate forgotten shared-token backdoors.

### Alternative C: Postgres Row-Level Security (RLS) for Project Isolation

*   **Pros:** Enforces row visibility inside Postgres rather than relying solely on SQL `JOIN project_members` predicates in repositories.
*   **Cons:** Incompatible with `0.21.0` Neon Realtime live queries (which subscribe outside per-request transaction GUCs), requires setting per-transaction `SET LOCAL` session GUCs across PgBouncer pooled connections, and complicates background/CLI jobs (`sweep_objects`, `reap_stale_runs`, `transfer-projects`).
*   **Reason for Rejection:** Structural repository-level `project_members` joins work uniformly across pooled Postgres, CLI tools, and future Neon Realtime without GUC leakage risks.

### Alternative D: Admin Status via `FLEET_ADMIN_EMAILS`, `neon_auth.user.role`, or a New `fleet_admins` Postgres Table

*   **Pros:** Email lists are familiar; a `fleet_admins` table with CLI commands allows runtime admin changes without restarting workers.
*   **Cons:** Managed Better Auth defaults `verify_email_on_sign_up` to `false` (see [Neon Auth overview](https://neon.com/docs/auth/overview); confirmed on a disposable Neon Auth branch on 2026-12-28 with `emailVerified: false`), so email allowlists allow unauthenticated account takeover; live JWT `role` is fixed to `"authenticated"` and reading `neon_auth.user` couples runtime grants to Neon's internal schema. Meanwhile, adding a `fleet_admins` table in `0.20.0` requires working around `scripts/neon/fleet_roles.sql`'s `ALTER DEFAULT PRIVILEGES` DML grants via explicit `REVOKE` SQL, adds a direct-URL CLI engine path, and adds per-request DB lookups or cache invalidation on Fleet's `db_pool_size=2` pool.
*   **Reason for Rejection:** `FLEET_ADMIN_USER_IDS` (verified against immutable Neon Auth `sub` UUIDs in O(1) memory) plus optional `FLEET_PROVIDER_ADMIN_TOKEN` eliminates email spoofing, schema coupling, role surgery, and edge DB pool contention while keeping a future DB-backed admin store 100% additive through `Principal.is_admin`.

### Alternative E: Neon Auth Organizations (`org_id`) or Single `projects.owner_user_id` Column

*   **Pros:** Organizations offload membership tables to Neon; a single `owner_user_id` column avoids a join table.
*   **Cons:** Managed Better Auth Organizations is Partial/Beta with fixed roles, no custom permissions, and emailed invites require enabling `send_invitation_email`, email verification, and custom SMTP ([Neon Auth plugins](https://neon.com/docs/auth/guides/plugins)); a single `owner_user_id` column forces a second breaking migration when project sharing lands later.
*   **Reason for Rejection:** `project_members(project_id, user_id, role)` keeps projects private-by-default in `0.20.0` while supporting future sharing without another schema rewrite.

### Alternative F: Installing `@better-auth-ui/react` and shadcn Registry Auth Components

*   **Pros:** Faster initial sign-in/sign-up screen scaffolding.
*   **Cons:** Pulls in TanStack Query, Sonner, and Radix-style templates that conflict with `@base-ui/react`, violate `frontend/check-lint.mjs` (`base-ui-bypass` and `static-jsx-style`), and add extra runtime dependencies to the packaged `backend/web/` bundle.
*   **Reason for Rejection:** Headless `@neon/auth` paired with Fleet's existing local UI wrappers preserves design consistency, lint compliance, and minimal frontend bundle dependencies.

### Alternative G: Auto-Assigning Pre-Existing Projects to the First Signed-In Admin (or Admin Bypass on `project_members`)

*   **Pros:** Legacy projects appear automatically after enabling Neon Auth; admins could inspect any user's private project from the web UI.
*   **Cons:** Auto-assignment risks exposing prior workspace data to the wrong account; letting `is_admin` bypass `project_members` over HTTP adds authorization branches across every repository and exposes every user's confidential threads and Daytona files if `FLEET_PROVIDER_ADMIN_TOKEN` leaks.
*   **Reason for Rejection:** Uniform `project_members` enforcement for all users over HTTP plus explicit `fleet-rlm auth transfer-projects` preserves user privacy and branch-free repositories.

### Alternative H: Eager Cross-Tenant `UPDATE` Scrubbing or Soft-Retiring Providers/Skills on Delete

*   **Pros:** Eagerly clearing `Session.model_override` or project Skill pins on delete keeps referencing rows clean immediately; soft retirement warns admins before removal.
*   **Cons:** Updating `Project` rows while holding `lock_skill_name` inverts lock order against `db/projects.py:edit_policy` (`Project` → `lock_skill_name`), and updating `Session` rows while holding `LLMProvider` inverts lock order against `edit_session`/`insert_session` (`Project` → `Session` → `LLMProvider`), causing PostgreSQL `40P01` deadlocks; `edit_policy` already prunes deleted names on the next save (an emptied `skill_allowlist` stays `[]`, because `None` would open a restricted project to every Skill); soft retirement adds lifecycle columns across pickers and resolvers.
*   **Reason for Rejection:** Deleting only the global `LLMProvider` or `Skill` row directly and degrading deleted session overrides (`http/models.py`) and vanished default pins (`http/chat.py:_project_skills`) at read/admission time prevents non-admin references from blocking admin deletion with zero cross-tenant locks or deadlocks.

### Alternative I: Same-Origin FastAPI Reverse Proxy for Neon Auth

*   **Pros:** Avoids cross-site cookies between a custom app domain and `*.neonauth.*.aws.neon.tech` under strict third-party cookie blocking (Safari ITP).
*   **Cons:** Requires forwarding Better Auth cookies, `Set-Cookie` rewrites, CSRF headers, and auth paths through FastAPI—reimplementing `@neon/auth/next/server` outside Managed Auth's documented Vite/React client architecture ([Neon Auth overview](https://neon.com/docs/auth/overview)).
*   **Reason for Rejection:** Direct browser-to-Neon-Auth calls via `@neon/auth` match Managed Auth's supported React/Vite client model with zero proxy surface; browser cross-site cookie behavior is verified during live QA and tracked as a known limit below (a same-origin proxy remains an additive future option if Safari ITP blocks production custom domains).

## Risks, Limits & Mitigations

| Risk / System Limit | Impact | Mitigation / Accepted Boundary |
| --- | --- | --- |
| **15.5-minute stateless JWT validity after sign-out or ban** | Per [Neon Auth skill documentation](https://neon.com/docs/ai/skills/neon-auth/SKILL.md), signing out or banning an account does not immediately revoke an already-issued 900s EdDSA JWT (+ 30s leeway) or cancel an already-admitted SSE turn. | Accepted stateless trade-off in `0.20.0`; `authClient.token()` stops issuing new tokens immediately upon sign-out/ban, and `banned` claims are rejected fail-closed once a new JWT is minted. |
| **Cross-site cookies on custom production domains (Safari ITP / Firefox ETP)** | When Fleet runs on `https://fleet.example.com` and Neon Auth runs on `*.neonauth.*.aws.neon.tech`, strict third-party cookie blocking can prevent `getSession()` / `token()` refresh across reloads. | Verify reload + token refresh on Chrome, Safari, and Firefox during live staging QA; document browser compatibility in the runbook and keep Alternative I (same-origin proxy) as the escalation path if custom-domain ITP blocks sessions. |
| **Neon Auth / JWKS transient outage or key rotation** | Hard-failing on scheduled JWKS refresh errors would lock out active users; a long unknown-`kid` cooldown could stall rotation. | Serve stale cached keys on refresh errors (stale-while-revalidate), return `503` (never `401`) when no cached keys exist, and bound unknown-`kid` single-flight refreshes to `UNKNOWN_KID_REFRESH_COOLDOWN_SECONDS = 10.0`. |
| **Unbounded shared-branch storage, warm sandboxes, `refine_turn`, and AI Gateway spend** | `0.20.0` bounds concurrent active turns per user (`FLEET_MAX_CONCURRENT_TURNS_PER_USER`), request body sizes (`100 MiB`/`20 MiB`), and per-turn artifacts (`128 MiB`), but does not meter per-user S3 totals, idle warm Daytona sandboxes, `POST /api/memories` frequency, or AI Gateway credit budgets. | Accepted scope boundary for `0.20.0` (avoiding irreversible storage lockouts before project deletion/GC exists). Operators deploy Neon Auth to trusted small/medium teams and rely on Neon/Daytona org spending limits until the Quotas & Storage Lifecycle release. |
| **Managed Better Auth platform & email limits** | Managed Auth requires AWS regions without IP Allow or Private Networking ([Neon Auth overview](https://neon.com/docs/auth/overview)); shared SMTP (`auth@mail.myneon.app`) is development-only and does not support verification links. | Document AWS/networking prerequisites and mandatory custom SMTP setup for production in [operating-fleet-rlm.md](../runbooks/operating-fleet-rlm.md). |
| **Untrusted proxy `X-Forwarded-Proto` misconfiguration** | Running behind a TLS-terminating proxy without `--forwarded-allow-ips` causes remote non-loopback requests to fail closed with `403 Workspace access requires HTTPS`. | Document Uvicorn's `--proxy-headers --forwarded-allow-ips <ingress-cidr>` requirement in the rollout checklist; never fall back to raw `X-Forwarded-Proto` parsing. |

## Non-Functional Requirements

*   **Security & Privacy:**
    *   `WorkspaceAccess` enforces EdDSA-only JWT verification (Section 2), fails closed on banned accounts and dual workspace auth configs, and performs zero DB queries at the edge.
    *   Cross-tenant lookups return `404` uniformly; global memories redact `origin_session_id`, `origin_run_id`, and `project_id` for non-members; turn Activity evidence omits `origin_session_id` on global memories; non-admin `GET /api/settings` returns `status: null` and non-admin turns omit `mlflow_tracking_uri` links.
    *   Secrets (Neon Auth session tokens, Bearer JWTs, `FLEET_PROVIDER_ADMIN_TOKEN`, passwords, reset tokens) are never logged, persisted to `runs.settings_snapshot` (the frozen nonsecret settings copy saved per turn), or retained in browser URL query strings or hashes.
*   **Performance & Latency:**
    *   JWKS keys are cached in memory for 10 minutes (`0` network RTT for JWKS key lookup on warm requests); admin resolution via `FLEET_ADMIN_USER_IDS` is an O(1) in-memory set lookup (`0` DB RTT at the middleware edge).
    *   `idx_project_members_user_project (user_id, project_id)` covers membership joins on `(user_id, project_id)` lookups.
    *   Proactive JWT refresh 60s before `exp` keeps active SSE turns uninterrupted without unmounting `<Workspace>`.
*   **Rollout & Rollback:**
    *   Migration `0033_neon_auth_tenancy` is additive and non-destructive: all existing projects are backfilled into `project_members` under `fleet:workspace`, so local installs work immediately after `fleet-rlm migrate`, and `bearer` deployments preserve project/thread/file/chat flows (with workspace-admin routes requiring `FLEET_PROVIDER_ADMIN_TOKEN` when set).
    *   Neon Auth adoption rollout: (1) verify AWS region with no IP Allow / Private Networking, enable Neon Auth on the target branch, register Fleet's origin via `neon neon-auth domain add <origin>`, and configure custom SMTP for production; (2) drain older workers, snapshot Neon, and run `fleet-rlm migrate`; (3) set `NEON_AUTH_BASE_URL` (removing `FLEET_API_BEARER_TOKEN`) and start Fleet; (4) sign up as the initial operator, copy `sub` from Neon Console or `GET /api/auth/me`, set `FLEET_ADMIN_USER_IDS`, restart Fleet, and run `fleet-rlm auth transfer-projects` for legacy `fleet:workspace` projects.
    *   Rollback: unsetting `NEON_AUTH_BASE_URL` and restoring `FLEET_API_BEARER_TOKEN` restores access to `fleet:workspace`-owned projects; any projects already created by or transferred to `neon:<sub>` users become inaccessible under `bearer` mode until reassigned back to `fleet:workspace` via `fleet-rlm auth transfer-projects`. Downgrading past `0033` is unsupported per Fleet's forward-only Alembic policy (restore from the pre-migration Neon snapshot).

## Additional Resources

*   [Fleet Architecture Guide](../architecture.md)
*   [Operating Fleet-RLM Runbook](../runbooks/operating-fleet-rlm.md)
*   [Frontend Design Policy & Lint Guide](../../frontend/README.md#design-policy-in-lint)
*   [Neon Roles Provisioning Script](../../scripts/neon/fleet_roles.sql)
*   [Neon Auth Documentation](https://neon.com/docs/auth/overview) & [Neon Auth Skill Reference](https://neon.com/docs/ai/skills/neon-auth/SKILL.md)

--------------------------------------------------------------------------------

## Detailed Implementation Plan

Work is partitioned into five sequential phases. Each phase leaves the repository buildable and passes its own verification gate before the next phase begins. Every file created or modified is listed as a repository-relative path with `(Create)` or `(Modify)`.

### Phase 1 — Dependencies, Settings, Auth Core & Migration `0033`

#### Target Files

##### 1. `backend/pyproject.toml` & `backend/uv.lock` (Modify)
*   **Proposed Changes:** Add bare `pyjwt>=2.10,<3` via `uv add` (reusing existing `cryptography`, no `pyjwt[crypto]` extra) for EdDSA JWT decoding. Register `fleet_rlm.auth` on the `llm | auth` layer in `[tool.importlinter]` `Backend dependency layers`, register `fleet_rlm.http.auth` in `HTTP routers are independent`, and add a protected contract `"Only auth imports jwt"` restricting `jwt` imports to `fleet_rlm.auth`.

##### 2. `backend/src/fleet_rlm/config.py` (Modify)
*   **Proposed Changes:**
    *   Define `WORKSPACE_USER_ID = "fleet:workspace"`, `ADMIN_TOKEN_USER_ID = "fleet:admin-token"`, `normalize_neon_user_id(raw: str) -> str` (accepts `neon:<sub>` or bare `<sub>`, rejects any `fleet:*` prefix and any `sub` not matching `^[A-Za-z0-9._:@-]{1,128}$`), and `normalize_member_user_id(raw: str) -> str` (accepts `"fleet:workspace"` verbatim, rejects `"fleet:admin-token"` and other `fleet:*`, otherwise delegates to `normalize_neon_user_id`). Keeping these constants and normalizers in `config.py` (alongside `normalize_neon_ai_gateway_base_url`) prevents an import-linter layer violation between `config` and `auth`.
    *   Add `neon_auth_base_url: str | None = None` (`AliasChoices("FLEET_NEON_AUTH_BASE_URL", "NEON_AUTH_BASE_URL")`), `neon_auth_jwks_url: str | None = None` (`AliasChoices("FLEET_NEON_AUTH_JWKS_URL", "NEON_AUTH_JWKS_URL")`, defaulting to `${neon_auth_base_url}/.well-known/jwks.json`), `neon_auth_require_email_verification: bool = False` (`FLEET_NEON_AUTH_REQUIRE_EMAIL_VERIFICATION`), `admin_user_ids: Annotated[frozenset[str], NoDecode] = frozenset()` (`FLEET_ADMIN_USER_IDS`, with a `mode="before"` validator accepting empty string, comma-separated strings, or a JSON array of strings and normalizing each entry via `normalize_neon_user_id`), and `max_concurrent_turns_per_user: int = Field(default=0, ge=0)` (`FLEET_MAX_CONCURRENT_TURNS_PER_USER`).
    *   Normalize blank or whitespace-only `api_bearer_token`, `provider_admin_token`, `neon_auth_base_url`, and `neon_auth_jwks_url` to `None` before evaluating `auth_mode` and dual-auth conflicts.
    *   Strip trailing `/` on `neon_auth_base_url`; reuse existing `secure_endpoint_scheme` and `_has_unsafe_url_chars` to validate both `neon_auth_base_url` and `neon_auth_jwks_url` (rejecting embedded credentials, query strings, fragments, and non-HTTPS on non-loopback hosts).
    *   Add `auth_mode` (`"neon_auth" | "bearer" | "local"`) and `neon_auth_issuer_origin` (`f"{parts.scheme}://{parts.netloc}"` with path, query, and fragment stripped) properties.
    *   Enforce fail-closed startup validation: reject setting `neon_auth_jwks_url` without `neon_auth_base_url`; reject setting both `neon_auth_base_url` and `api_bearer_token`; require either `neon_auth` or (`api_bearer_token` + distinct `provider_admin_token`) when `shared_deployment=True`; forbid `provider_admin_token == api_bearer_token` in bearer mode.

##### 3. `backend/src/fleet_rlm/auth.py` (Create)
*   **Proposed Changes:**
    *   Re-export `WORKSPACE_USER_ID`, `ADMIN_TOKEN_USER_ID`, `normalize_neon_user_id`, and `normalize_member_user_id` from `config.py`.
    *   Define immutable `Principal(user_id: str, is_admin: bool, auth_kind: AuthKind, email: str | None = None, name: str | None = None)`, `AuthMode`, `AuthKind`, `UNKNOWN_KID_REFRESH_COOLDOWN_SECONDS = 10.0`, `KID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,128}$")`, and typed exceptions `AuthError(status: int, detail: str)` (with `headers={"WWW-Authenticate": "Bearer"}` for `401`) and `AuthServiceUnavailableError` (`503`).
    *   Implement `NeonAuthVerifier` holding a shared `httpx.AsyncClient(timeout=5.0, follow_redirects=False)` and an async single-flight JWKS cache (`asyncio.Lock`, `jwt.PyJWKSet.from_dict`, 10-minute TTL). On unknown `kid` (checked against `KID_PATTERN`), allow at most one forced refresh per `UNKNOWN_KID_REFRESH_COOLDOWN_SECONDS`. On transient fetch/parse errors while cached keys exist, serve stale cached keys and log a warning; raise `AuthServiceUnavailableError` (`503`) only when the cache is empty or the endpoint returns no usable keys.
    *   In `verify(token)`: require `alg == "EdDSA"`, allow omitted `header.typ` and `jwk.use`, validate origin-only `iss` and `aud`, validate `exp`/`nbf` with 30s leeway, validate `sub` via `normalize_neon_user_id`, and reject `claims.get("banned") is True` with `403 "Account is disabled"` unless `banExpires` parses as an ISO-8601 UTC timestamp or numeric epoch seconds strictly in the past. Map malformed, expired, wrong-alg, bad-iss/aud/sub, or unknown-`kid` tokens to `401` with `WWW-Authenticate: Bearer`. Provide `aclose()` for lifespan cleanup.

##### 4. `backend/src/fleet_rlm/runtime.py` (Modify)
*   **Proposed Changes:** Add `auth_verifier: NeonAuthVerifier | None = None` to `Runtime`.

##### 5. `backend/alembic/versions/0033_neon_auth_tenancy.py` (Create)
*   **Proposed Changes:** Forward-only migration (parent `0032_neon_ai_gateway`). Create `project_members(project_id, user_id, role, created_at)` with PK `(project_id, user_id)`, `idx_project_members_user_project (user_id, project_id)`, named check constraints `ck_project_members_user_id` (`user_id ~ '^(fleet:workspace|neon:[A-Za-z0-9._:@-]{1,128})$'`) and `ck_project_members_role` (`role IN ('owner')`), and `DEFAULT now()`. In the same migration transaction, backfill all existing `projects` rows into `project_members` with `user_id = 'fleet:workspace'`, `role = 'owner'` (`ON CONFLICT DO NOTHING`). Raise `NotImplementedError` in `downgrade()`.

##### 6. `backend/src/fleet_rlm/db/models.py` (Modify)
*   **Proposed Changes:** Add `ProjectMember` ORM model matching migration `0033` (`ck_project_members_user_id`, `ck_project_members_role`, `Index("idx_project_members_user_project", "user_id", "project_id")`, `server_default=func.now()`), `ProjectMemberRole = Literal["owner"]`, and `QuotaExceededError(status: int, detail: str, retry_after: int | None)` for `429` turn-cap handling.

##### 7. `backend/src/fleet_rlm/db/auth.py` (Create) & `backend/src/fleet_rlm/db/__init__.py` (Modify)
*   **Proposed Changes:** Implement `count_unclaimed_workspace_projects(db)` (counting non-archived projects owned by `fleet:workspace`) and `transfer_projects(db, from_user_id, to_user_id, project_id=None)` (including archived projects; locking matching `Project` rows `FOR UPDATE ORDER BY projects.id`; raising `ProjectError` if `--project-id` is not owned by `from_user_id` or if any matched project has `Run.status == 'running'`; inserting `(project_id, to_user_id, 'owner')` with `ON CONFLICT DO NOTHING` and deleting `(project_id, from_user_id)` in one transaction; returning the count of transferred projects, `0` if `from_user_id` owns no projects without `project_id`). Re-export public helpers from `db/auth.py` along with `ProjectMember`, `ProjectMemberRole`, and `QuotaExceededError` from `db/models.py` in `db/__init__.py`.

##### 8. `backend/tests/conftest.py` (Modify), `backend/tests/test_auth.py` (Create), & `backend/tests/test_db_schema.py` (Modify)
*   **Proposed Changes:**
    *   `backend/tests/conftest.py`: Unconditionally scrub `NEON_AUTH_BASE_URL`, `NEON_AUTH_JWKS_URL`, `FLEET_NEON_AUTH_BASE_URL`, `FLEET_NEON_AUTH_JWKS_URL`, `FLEET_NEON_AUTH_REQUIRE_EMAIL_VERIFICATION`, `FLEET_ADMIN_USER_IDS`, and `FLEET_MAX_CONCURRENT_TURNS_PER_USER` (not skipped when `FLEET_RUN_PHASE2_LIVE=1`).
    *   `backend/tests/test_auth.py`: Test `Settings` fail-closed auth-mode combinations, blank-value normalization, trailing-`/` stripping, query/fragment rejection, orphan `neon_auth_jwks_url`, `FLEET_ADMIN_USER_IDS` CSV/JSON/empty parsing and `fleet:*` rejection, `normalize_member_user_id` prefix handling, and ephemeral Ed25519 JWT verification fixtures (omitted `header.typ`/`jwk.use`, origin-only `iss`/`aud`, wrong alg, expired token, fail-closed `banned`/`banExpires`, stale-while-revalidate, empty-cache `503`, `KID_PATTERN` validation, and `10.0s` unknown-`kid` cooldown).
    *   `backend/tests/test_db_schema.py`: Add a `0032` → `0033` upgrade backfill test (separate from the already-migrated `postgres` fixture) verifying pre-existing projects are assigned to `fleet:workspace`, plus `transfer_projects` one-transaction handoff and active-run refusal on an isolated Neon branch.

#### Phase 1 Checkpoint
`cd backend && uv run --locked ruff format --check && uv run --locked ruff check && uv run --locked lint-imports && uv run --locked ty check && uv run --locked pytest tests/test_auth.py`

---

### Phase 2 — Repository Tenancy, HTTP Edge, All 10 Routers & Backend Tests

#### Target Files

##### 9. `backend/src/fleet_rlm/db/projects.py` (Modify)
*   **Proposed Changes:**
    *   Require `user_id: str` on HTTP-facing entrypoints: `lock_active_project`, `lock_member`, `edit_project`, `edit_policy`, `catalog`, `get_file`, `save_file`, and `save_edit`.
    *   Join `ProjectMember` unconditionally with `with_for_update(of=Project, ...)` in `lock_active_project` so locks do not expand onto `project_members`.
    *   In `lock_member`, join `ProjectMember` in the initial `Session` query so unauthorized foreign session UUIDs raise `SessionNotFoundError` identically to nonexistent session UUIDs. Preserve `get_file`'s `ProjectError("File not found", 404)` and `lock_active_project`'s `ProjectError("Project not found", 404)`.
    *   Add `assert_project_member(db, project_id, user_id)` raising `ProjectError("Project not found", 404)` for pre-lock membership checks.
    *   Keep internal helpers whose callers already verified project membership (`freshness`, `chosen_threads`, `pinned_versions`, `recent_sources`, `pinned_heads`, `search_context`, `exchange_excerpt`, `visible_exchanges`, `require_versions`, `require_threads`, `share_results`) free of `user_id`.

##### 10. `backend/src/fleet_rlm/db/sessions.py` (Modify)
*   **Proposed Changes:**
    *   Require `user_id: str` on `insert_session` and `create_session` (which delegate to `lock_active_project(..., user_id=user_id)` and raise `ProjectError("Project not found", 404)` when absent).
    *   Require `user_id: str` on `get_session_or_raise` (joining `ProjectMember` on `Session.project_id`, raising `SessionNotFoundError` when absent).
    *   Update `start_run(db, session_id, prompt, admit=None, *, user_id: str, max_concurrent_turns_per_user: int = 0)`: call `lock_member(connection, session_id, user_id=user_id)` first, then if `max_concurrent_turns_per_user > 0`, acquire `pg_advisory_xact_lock(hashtextextended(f'fleet_user_turn:{user_id}', 0))` and count active `Run.status == 'running'` across the user's `ProjectMember` projects, raising `QuotaExceededError(429, "Too many concurrent turns active", retry_after=5)` when at or above limit.
    *   Add optional `user_id: str | None = None` filter to `reap_stale_runs` for user-scoped stale-run reaping on `429`.

##### 11. `backend/src/fleet_rlm/db/memories.py` (Modify)
*   **Proposed Changes:** Update `list_memories` to require `user_id: str` and `is_admin: bool`, scoping results to: (a) project memories whose `project_id` is in caller's `project_members`, (b) session-scoped procedures (`project_id IS NULL`) whose `session_id` belongs to a session in caller's `project_members`, and (c) `scope == 'global'` memories (`approved IS TRUE` for non-admins; all global for admins). Require `user_id: str` (joined through `Session -> ProjectMember`) on both `get_turn_for_refinement` and `save_turn_memory` (closing the TOCTOU window if `transfer-projects` moves the project during the 60s LLM call).

##### 12. `backend/src/fleet_rlm/db/skills.py` (Modify)
*   **Proposed Changes:** Update `install_skill` so global installs (`project_id is None`) check conflicts only against `Skill.project_id.is_(None)`. Update `delete_global_skill` to remove the cross-tenant `Project` `in_use` scan and delete only the global `Skill` row under `lock_skill_name` without scanning or locking `projects`.

##### 13. `backend/src/fleet_rlm/db/providers.py` (Modify)
*   **Proposed Changes:** Update `delete_llm_provider` to retain `_guard_workspace_provider_removal` (`409` on `WorkspaceSettings` defaults), remove the cross-tenant `Session.model_override` scan, and delete only the `LLMProvider` row without scanning or locking `sessions`.

##### 14. `backend/src/fleet_rlm/http/access.py` & `backend/src/fleet_rlm/http/dependencies.py` (Modify)
*   **Proposed Changes:**
    *   `http/access.py`: Rewrite `WorkspaceAccess` and `_workspace_access` to resolve every `/api` and `/api/*` request into `request.state.principal: Principal` per the Section 2 truth table with zero DB queries. Preserve `local = not settings.shared_deployment and _direct_loopback(request)` and enforce `request.scope.get("scheme") == "https"` whenever `not local` (non-loopback requests in `local` mode always return `401`, even with `provider_admin_token`). Map `AuthError` (`401`/`403`) and `AuthServiceUnavailableError` (`503`) to `JSONResponse({"detail": ...}, status_code=..., headers=...)`. Update `require_auth` to check `request.state.principal` while keeping `Depends(_BEARER)` so OpenAPI `FleetBearer` metadata stays intact. Export `PrincipalDep` (`require_principal`), `require_admin`, and `AdminDep`. Remove `require_provider_admin`.
    *   `http/dependencies.py`: Require `user_id: str` on `require_session(db, session_id, user_id)` (joining `ProjectMember`).

##### 15. `backend/src/fleet_rlm/http/auth.py` (Create) & `backend/src/fleet_rlm/api.py` (Modify)
*   **Proposed Changes:**
    *   `http/auth.py`: Define `AuthConfigResponse` (imported by `api.py`) alongside `MeResponse`, and expose `GET /api/auth/me` returning `MeResponse(user_id, auth_mode, auth_kind, is_admin, email, name)` with `Cache-Control: private, no-store` from `PrincipalDep` and `RuntimeDep`.
    *   `api.py`: Initialize and close `NeonAuthVerifier` inside `lifespan` when `settings.auth_mode == "neon_auth"`. Register `QuotaExceededError` exception handler returning `JSONResponse({"detail": error.detail}, status_code=error.status, headers={"Retry-After": str(error.retry_after)} if error.retry_after else None)`. Mount public `GET /auth-config` (`runtime: RuntimeDep, response: Response`, `response_model=AuthConfigResponse`, `include_in_schema=True`, setting `response.headers["Cache-Control"] = "no-store"` and returning `503 "Fleet is not ready"` pre-lifespan) directly on `app` outside `/api/`. Register `auth.router` in `api_router`. Leave `serve_web()` unchanged (`FileResponse` for `/` and `app.frontend(..., fallback=None)`).

##### 16. `backend/src/fleet_rlm/http/projects.py` & `backend/src/fleet_rlm/http/publication.py` (Modify)
*   **Proposed Changes:**
    *   `http/projects.py`: Thread `PrincipalDep` into helper `_require_project` and every route (`create_project`, `list_projects`, `get_project`, `edit_project`, `edit_policy`, `files`, `save_file`, `save_file_version`, `download`, `search`, `owned_skills`, `remove_skill`). In `create_project`, reject `auth_kind == "provider_admin"` in `neon_auth` mode (`403`), call `await db.flush()` after `db.add(project)` so `server_default=uuidv7()` populates `project.id`, then insert `ProjectMember(project_id=project.id, user_id=principal.user_id, role="owner")`. In `edit_policy`, open a separate short `async with runtime.sessionmaker() as check_db:` block (releasing the connection before `skill_registry` so `db: DbDep` does not trigger SQLAlchemy 2.x autobegin and fail at `async with db.begin():`) to verify membership and read existing `skill_allowlist` and `default_pins`; during canonicalization, silently drop previously persisted Skill names that are no longer in `known` (preventing `ProjectPolicyDialog` `422` lockouts after global Skill deletion while keeping unavailable bundled Skills, which stay in `known`; if stripping deleted global Skill names reduces a previously non-empty `skill_allowlist` to `[]`, store `None` so available Skills stay inherited, whereas an explicitly submitted `[]` with zero pruned names remains `[]`) and reject newly submitted unknown names with `422`.
    *   `http/publication.py`:
        *   `save_to_project`: accept `user_id: str`; verify caller `ProjectMember` access on both `project_id` and `payload.source.session_id` (plus `session.project_id == project_id`) before calling `reviewed_answer()` or `store_bytes()`.
        *   `save_edit`: accept `user_id: str`; verify caller `ProjectMember` access on `project_id` before calling `upload.read()` or `store_bytes()`, and pass `user_id` into `catalog.get_file` and `catalog.save_edit`.

##### 17. `backend/src/fleet_rlm/http/sessions.py`, `backend/src/fleet_rlm/http/files.py`, & `backend/src/fleet_rlm/http/stored_files.py` (Modify)
*   **Proposed Changes:**
    *   `http/sessions.py`: Thread `PrincipalDep` into every route (`create_session`, `list_sessions`, `get_session`, `get_chat_model`, `edit_session`, `delete_session`, `session_messages`). In `delete_session`, join `ProjectMember` with `with_for_update(of=store.Session, ...)` so row locking stays on `sessions`.
    *   `http/stored_files.py`: Require `user_id: str` on `workspace_file`, `copy_committed_file`, and `read_workspace_file` (joining `ProjectMember` and passing `user_id` into `require_session` and retry lookups).
    *   `http/files.py`: Thread `PrincipalDep` into every route (`upload_file`, `save_edited_file`, `session_files`, `browse_workspace`, `download_workspace_entry`, `download_file`), passing `principal.user_id` into `lock_member`, `require_session`, `workspace_file`, `copy_committed_file`, and `read_workspace_file`.

##### 18. `backend/src/fleet_rlm/http/chat.py` & `backend/src/fleet_rlm/http/models.py` (Modify)
*   **Proposed Changes:**
    *   `http/chat.py`: Thread `PrincipalDep` into `chat`/`_prepare_turn`; move `store.get_session_or_raise(runtime.sessionmaker, session_id, user_id=principal.user_id)` before `_acquire_turn_permit`; pass `user_id` and `max_concurrent_turns_per_user` into `_admit_root`, `_acquire_root`, and `store.start_run`. Track separate `conflict_reaped` and `quota_reaped` flags in `_acquire_root` (passing `user_id=principal.user_id` only on `QuotaExceededError` reaps while keeping the `session_id`-only signature on `TurnConflictError` reaps), and pass `user_id` to the `IntegrityError` recovery call to `get_session_or_raise`. In `_project_skills`, filter `defaults = [name for name in policy["default_pins"] if name in names]` (removing the missing-default `409` while retaining `409` for `unavailable_reason(settings)` on present pins). Set `Turn.is_admin = principal.is_admin`.
    *   `http/models.py`: Call `llm.parse_provider_model(override)` before `store.get_llm_provider(...)` so malformed `provider/...` strings still raise `ValueError`. Fall back to `effective.llm_model` in `primary_chat_model` and `_resolve_chat_model` only when `override is not None`, `override.startswith("provider/")`, and `store.get_llm_provider(...) is None` (never on malformed strings, decrypt errors, or SSRF validation errors). Inside `_resolve_chat_model`, clear `override = None` when falling back so the `if override: return llm.settings_lm(...)` branch (`lines 106–107`) does not pass `"provider/<deleted>/..."` to `llm.settings_lm()`. Keep `GET /api/settings/chat-model?model=provider/<deleted>/x` returning `409` (only session overrides fall back).

##### 19. `backend/src/fleet_rlm/http/turn/state.py`, `backend/src/fleet_rlm/http/turn/execution.py`, & `backend/src/fleet_rlm/http/turn/memories.py` (Modify)
*   **Proposed Changes:**
    *   `http/turn/state.py`: Add `is_admin: bool = True` to `Turn`. Add `include_trace_link: bool = True` to `trace_link(runtime, trace_id, *, include_trace_link=True)` (returning `None` when `False`). Add `is_admin: bool = True` to `turn_failure_message(error, primary_model, *, is_admin=True)`: when `is_admin=False`, return `"Workspace model billing failed. Contact your administrator."` for `GatewayBillingError` (omitting `recovery_url` and hostnames) and `"Model billing failed. Choose another model or contact your administrator."` for `BillingError`/`LMBillingError` (omitting `primary_model` endpoint hostnames).
    *   `http/turn/execution.py`: Pass `include_trace_link=self.turn.is_admin` to `trace_link(...)` in `TurnExecution.details()` and `is_admin=self.turn.is_admin` to `turn_failure_message(...)` in `TurnExecution.failure()`. Replace the post-admission `require_session(db, turn.session_id)` call with a direct `db.get(store.Session, turn.session_id)` check that the session exists and `not session.deleting`.
    *   `http/turn/memories.py`: In `record_memory_evidence`, emit `"origin_session_id"` only when `item.origin_session_id and item.scope != "global"`.

##### 20. `backend/src/fleet_rlm/http/memories.py` & `backend/src/fleet_rlm/http/skills.py` (Modify)
*   **Proposed Changes:**
    *   `http/memories.py`: Thread `PrincipalDep` into `list_memories`, `edit_memory`, `delete_memory`, and `refine_turn`:
        *   **`GET` list & filters:** Verify caller membership on optional `project_id`/`session_id` query filters (`404` otherwise); for `GET /api/memories?session_id=`, join `Session` to `ProjectMember` without rejecting `deleting=True` sessions.
        *   **`PATCH`/`DELETE` authorization & oracle ordering:** Check `scope == "global"` (`403` for non-admin on approved global, `404` on unapproved global) and `ProjectMember` (`404` for non-members) before any `422` deleted-origin or `409` archived-project checks. Preserve archived-project edits/promotions by checking `ProjectMember` directly when `payload.scope in (None, "global")` and on `DELETE`, while `payload.scope == "project"` uses `lock_active_project(..., user_id=...)` and `payload.scope == "session"` locks `Session` joined to `ProjectMember`. For demotion (`global -> project/session`), return `403` if not admin and `404` if not a member of the destination project/session.
        *   **`refine_turn`:** Pass `principal.user_id` into `get_turn_for_refinement` and `save_turn_memory`.
        *   **`_memory_views()` redaction:** Redact `origin_session_id`, `origin_run_id`, and derived `project_id` to `None` on `global` memories whenever the caller is not a member of the originating project.
    *   `http/skills.py`: Thread `PrincipalDep` into `list_skills`, `get_skill` (verifying `project_id` membership when supplied), and `install_skill` (checking `principal.is_admin` for `scope == "global"` before calling `workspace_file` or reading S3, and passing `principal.user_id` to `workspace_file`, `read_workspace_file`, and `lock_member`). Require `AdminDep` on `remove_global_skill`.

##### 21. `backend/src/fleet_rlm/http/providers.py`, `backend/src/fleet_rlm/http/settings.py`, & `backend/src/fleet_rlm/http/optimize.py` (Modify)
*   **Proposed Changes:**
    *   `http/providers.py`: Consolidate onto one `APIRouter(prefix="/providers", tags=["providers"], dependencies=[Depends(require_admin)])` (removing the `router`/`admin_router` split).
    *   `http/optimize.py`: Add `dependencies=[Depends(require_admin)]` on `optimize.router`.
    *   `http/settings.py`: Require `AdminDep` on `patch_settings` and `reset_settings`. Update `WorkspaceSettingsView.status` to `WorkspaceSettingsStatus | None = None` and add `unclaimed_workspace_projects: int = 0` to `WorkspaceSettingsStatus` (keeping `bearer_auth_enabled` unchanged for API compatibility, reflecting whether `api_bearer_token` is configured). In `get_settings`, accept `PrincipalDep`, returning `status=None` for non-admins and full `status` (including `unclaimed_workspace_projects` in `neon_auth` mode) for admins. Keep `/models` and `/chat-model` accessible to all authenticated principals.

##### 22. Shared Backend Test Infrastructure & Backend Tests (Create / Modify)
*   `backend/tests/support/api.py` (Modify): Extend `OfflineStore` with a `project_members` store (seeding `(self.project_id, WORKSPACE_USER_ID)` in `OfflineStore.__init__`, with `add`/`scalar`/`scalars`/`execute` support), `user_id` on `get_session`/`start_run`/`reap_stale_runs`, `max_concurrent_turns_per_user`, and updated `install_skill`/`delete_global_skill` semantics.
*   `backend/tests/api/conftest.py` (Modify): Add `auth_verifier=None` to `workspace_api`'s `SimpleNamespace` runtime and wire `ProjectMember` ownership into offline fixtures.
*   `backend/tests/api/test_access.py` (Modify): Test `GET /auth-config` across all 3 auth modes (`Cache-Control: no-store`, `503` pre-lifespan), `GET /api/auth/me` across all 4 `auth_kind` values (`Cache-Control: private, no-store`), `shared_deployment=True` loopback HTTPS enforcement, non-loopback `local` mode returning `401`, raw `X-Forwarded-Proto` rejection, and `FleetBearer` OpenAPI security metadata preservation.
*   `backend/tests/api/test_multi_user_isolation.py` (Create): Multi-user isolation matrix (Alice vs. Bob vs. Admin Carol), partitioned by harness:
    *   **Offline cases (`offline` + monkeypatches):** auth/access and `fleet:admin-token` (`403` on `POST /api/projects`, `[]` on `GET /api/projects`), skills squatting and single-row global delete, `_project_skills` missing-pin filtering vs. unavailable `409`, `edit_policy` pre-check before `skill_registry` and stale deleted global Skill pruning (an emptied allowlist stays `[]`), `http/models.py` fallback (and non-fallback on malformed/decrypt/SSRF errors and `GET /api/settings/chat-model?model=provider/<deleted>/x` returning `409`), admin-only `/api/optimize` & `/api/providers`, `status=None` on non-admin `GET /api/settings`, chat semaphore ordering, non-admin `trace_link` omission, non-admin `turn_failure_message` redaction on `GatewayBillingError` and `BillingError`, `record_memory_evidence` omission, and zero admin bypass on `project_members`.
    *   **Isolated-Postgres cases (`workspace_api`, `FLEET_TEST_ISOLATED_DB=1`):** real SQL `ProjectMember` joins across projects (`owned_skills`, `remove_skill`), sessions (`get_chat_model`, `delete_session`, uniform `SessionNotFoundError` from `lock_member`), files/Daytona/`stored_files`, publication pre-auth ordering (`save_to_project` & `save_edit`), memories (`project_id IS NULL` procedures, deleting-session `GET ?session_id=`, 3-field `MemoryView` redaction, `PATCH`/`DELETE` existence-oracle matrix, archived-project edits/promotions vs. demotion `403`/`404`/`409`, `save_turn_memory`), single-row `delete_llm_provider`, and `pg_advisory_xact_lock` turn cap (`429` + `Retry-After: 5` and user-scoped stale-run reap on `429`).
*   `backend/tests/api/test_chat_skills.py` (Modify): Update the three tests asserting removed behaviors (`L168–171` global Skill delete `409` on `default_pins`, `L182–193` global install `409` vs. project Skill, `L312` `"origin_session_id"` on `scope="global"` in `Supplied sources`).
*   `backend/tests/api/test_chat_admission.py` (Modify): Preserve `reap_stale(..., session_id=...)` on `TurnConflictError` (`L294`) and add `QuotaExceededError` user-scoped reap test coverage.
*   `backend/tests/api/test_neon_ai_gateway_api.py` (Modify): Replace `provider_admin_token=offline.settings.api_bearer_token` (`L84, 271, 288`) with a distinct `provider_admin_token` and pass the admin header on `/api/providers` calls.
*   `backend/tests/test_phase1_locking.py` (Modify): Add `ProjectMember` rows in `_make_project`, pass `user_id`/`is_admin` to `create_session`, `get_session_or_raise`, `start_run`, `list_memories`, `get_turn_for_refinement`, and `save_turn_memory` (`L614, 706, 723`), update `test_session_override_blocks_provider_deletion` to assert no `409` from session overrides, and confirm `test_models_match_the_migrated_schema` (`compare_metadata`, `L137`, executed in Phase 5's isolated DB suite) passes for `ProjectMember` (`ck_project_members_user_id`, `ck_project_members_role`, `idx_project_members_user_project`).
*   `backend/tests/api/test_projects.py` (Modify): Pass `user_id` to `db.create_session`/`db.start_run` and `save_turn_memory` (`L718, 816`) calls, and update `test_project_policy_gates_skills` to assert missing `default_pins` are filtered out instead of raising `409`.
*   `backend/tests/api/test_sessions.py` (Modify): Pass `user_id` to `db.create_session`/`db.start_run` in `test_two_project_sessions`.
*   `backend/tests/api/test_settings.py` (Modify): Update exact `data["status"]` dict assertion to include `unclaimed_workspace_projects`.
*   `backend/tests/api/test_memories.py` (Modify): Update `get_turn_for_refinement` assertion to include `user_id`, and update the two `save()` fakes (`L67–80`, `L568–580`) to accept and strip `user_id` before constructing `db.Memory(..., **fields)`.
*   `backend/tests/api/test_providers.py` (Modify): Use distinct `provider_admin_token` and `api_bearer_token` values in fixture and assert `GET /api/providers` returns `403` for non-admin callers.
*   `backend/tests/test_session_cleanup.py` & `backend/tests/test_maintenance.py` (Modify): Insert `ProjectMember` rows for created `Project` objects and pass `user_id` to `store.create_session`.
*   `backend/tests/golden/api.json` (Modify): Regenerate with `FLEET_UPDATE_GOLDEN=1`, review every diff line, then rerun `test_api_contract.py` without the flag.

#### Phase 2 Checkpoint
`make check-backend` (confirming `test_api_contract.py` passes without `FLEET_UPDATE_GOLDEN=1`)

---

### Phase 3 — Operator CLI (`fleet-rlm auth transfer-projects`)

#### Target Files

##### 23. `backend/src/fleet_rlm/cli.py` (Modify)
*   **Proposed Changes:**
    *   Update `_setting_env_label` to format `NEON_AUTH_BASE_URL` and `NEON_AUTH_JWKS_URL` as `NAME or FLEET_NAME` (leaving `FLEET_NEON_AUTH_REQUIRE_EMAIL_VERIFICATION` prefixed).
    *   Register nested `auth` Typer command group with `transfer-projects --from <user-id> --to <user-id> [--project-id <uuid>]`: call `load_dotenv(ENV_FILE, override=False)`, normalize `--from`/`--to` via `normalize_member_user_id` (rejecting `--from == --to`), reuse `store.create_db(settings)` and `store.check_schema_revision(engine)`, call `db/auth.py:transfer_projects`, exit `1` with error message if `--project-id` is not owned by `--from` or if any matched project has `Run.status == 'running'`, and print `"Transferred N project(s)"` (exiting `0` with `0` if `--from` owns no projects without `--project-id`).

##### 24. `backend/tests/test_cli.py` & `backend/tests/test_onboarding.py` (Modify)
*   **Proposed Changes:** Scrub `NEON_AUTH_BASE_URL`, `NEON_AUTH_JWKS_URL`, `FLEET_NEON_AUTH_BASE_URL`, `FLEET_NEON_AUTH_JWKS_URL`, `FLEET_NEON_AUTH_REQUIRE_EMAIL_VERIFICATION`, `FLEET_ADMIN_USER_IDS`, and `FLEET_MAX_CONCURRENT_TURNS_PER_USER` in test env cleanup. In `test_cli.py`, test `fleet-rlm auth transfer-projects` (normalization, `--from == --to` rejection, missing/unowned `--project-id` exit `1`, active-run refusal exit `1`, archived project inclusion, `0`-project exit `0`, one-transaction handoff output format) and `_setting_env_label` formatting.

#### Phase 3 Checkpoint
`cd backend && uv run --locked pytest tests/test_cli.py tests/test_onboarding.py`

---

### Phase 4 — Frontend Auth Client, Unified `authFetch`, `HashRouter` Bridge & Role-Aware UI

#### Target Files

##### 25. `frontend/package.json`, `frontend/pnpm-lock.yaml`, & `frontend/vite.config.ts` (Modify)
*   **Proposed Changes:** Add `@neon/auth` via `pnpm add` (no `@better-auth-ui/react`, TanStack Query, or Sonner). Verify `pnpm install --frozen-lockfile` and confirm `pnpm-lock.yaml` contains at most one resolved `better-auth` version. Add `'/auth-config': backend` to `server.proxy` in `frontend/vite.config.ts`.

##### 26. `frontend/src/main.tsx` (Modify) & `frontend/src/lib/auth.ts` (Create)
*   **Proposed Changes:**
    *   `frontend/src/main.tsx`: Invoke `consumeAuthLandingParams()` before `createRoot(...).render(<HashRouter>...)` so React Router initializes directly on `/#/auth/reset-password` when a reset link lands on `/`.
    *   `frontend/src/lib/auth.ts`:
        *   Implement `fetchAuthConfig()` calling `GET /auth-config`.
        *   Implement `consumeAuthLandingParams()`: when `?token=` or `?error=` is present in `window.location.search`, store `{ resetToken, authError }` in module-level memory and call `history.replaceState(null, "", "/#/auth/reset-password")` (never placing `?token=` in the hash). Export `peekAuthLandingParams()` and `clearAuthLandingParams()`.
        *   Initialize vanilla `createAuthClient(neonAuthUrl)` (`@neon/auth`) for `signIn.email`, `signUp.email`, `getSession`, `token`, `signOut`, `emailOtp.verifyEmail`, `emailOtp.sendVerificationOtp`, `requestPasswordReset`, and `resetPassword` (confirm exact OTP/reset method names against installed `@neon/auth` `.d.ts` right after `pnpm add`).
        *   Implement an in-memory single-flight JWT cache (decoding `exp`, refreshing proactively 60s before expiry) and export `type AuthFetch = (input: RequestInfo | URL, init?: RequestInit) => Promise<Response>`:
            *   **Header injection:** `authFetch` constructs `new Headers(init?.headers)` and sets `Authorization` dynamically so refreshed JWTs are never overwritten.
            *   **`401` retry policy:** Retries replayable requests (JSON `POST`, `FormData`, and pre-stream `POST /chat` — never `ReadableStream` bodies) once after a single-flight forced refresh, safe because `WorkspaceAccess` rejects invalid JWTs before route execution; invokes `onUnauthorized` when refresh fails or the retry still returns `401`.
        *   Export `signOut()`: clears in-memory JWT cache, calls `localStorage.removeItem('fleet-rlm.session')` and `sessionStorage.removeItem('fleet-rlm.bearer-token')`, calls `authClient.signOut()` in `neon_auth` mode, and aborts active workspace requests.

##### 27. `frontend/src/lib/api.ts`, `frontend/src/lib/chat-fetch.ts`, `frontend/src/lib/chat-stream.ts`, & `frontend/src/hooks/use-session-chat.ts` (Modify)
*   **Proposed Changes:**
    *   `api.ts`: Update `createApi(authFetch: AuthFetch)` (retaining a static-token helper `createBearerApi(token: string)` for legacy tests), add `getMe()` (`GET /api/auth/me`), and update `WorkspaceSettingsView` (`status: WorkspaceSettingsStatus | null`) and `WorkspaceSettingsStatus` (`unclaimed_workspace_projects?: number`).
    *   `chat-fetch.ts`: Update `chatFetch(authFetch: AuthFetch, canRetryAfterStop, setWaiting, onAccepted?)` to call `authFetch` instead of bare `fetch`.
    *   `chat-stream.ts`: Update `createStreamingChat({ authFetch, ... })` to pass `headers: {}` for static `headers` on `DefaultChatTransport` and `fetch: chatFetch(authFetch, ...)` so follow-up turns and pre-stream retries attach refreshed JWTs without recreating `Chat` (already-open SSE streams remain mounted via `<Workspace key=...>`).
    *   `use-session-chat.ts`: Update `useSessionChat({ authFetch, ... })` to accept `authFetch: AuthFetch` instead of `token: string`.

##### 28. `frontend/src/components/auth/AuthScreen.tsx` (Create)
*   **Proposed Changes:** Build custom Fluid Functionalism authentication views backed by `@neon/auth` using semantic `<section>`/`<div>` containers styled with `bg-card border rounded-xl` tokens and local UI wrappers (`Button`, `Input`, `Field`, `Alert` — no `Card` wrapper exists in `frontend/src/components/ui/`). Include modes for sign-in, sign-up, 6-digit email verification code (shown when `require_email_verification` is true), forgot-password, reset-password (consuming the in-memory reset token/error from `auth.ts`), account-disabled (`403` with **Sign out**), and legacy bearer-token sign-in (persisting into `sessionStorage['fleet-rlm.bearer-token']` and showing `"Invalid bearer token"` on `401`). Display `"Invalid email or password"` on failed credential sign-in without generic error messages or email enumeration. Comply with `frontend/check-lint.mjs` (complexity ≤ 20, size/focus/motion tokens).

##### 29. `frontend/src/App.tsx`, `frontend/src/components/AppSidebar.tsx`, `frontend/src/components/agent/SettingsDialogBody.tsx`, `frontend/src/components/agent/SessionWorkspace.tsx`, `frontend/src/components/agent/WorkspaceInspector.tsx`, `frontend/src/components/agent/FilePreview.tsx`, & `frontend/src/pages/MemoriesPage.tsx` (Modify)
*   **Proposed Changes:**
    *   `App.tsx`: Fetch `/auth-config` (rendering a retry screen on `503`/network failure); in `local`/`bearer` modes ignore and call `clearAuthLandingParams()`; in `neon_auth` mode, if `peekAuthLandingParams()` has a reset token/error, render `AuthScreen`'s reset-password view even when an existing session cookie is present. Otherwise show `AuthScreen` when signed out or `403` banned in `neon_auth` mode or unauthenticated in `bearer` mode; fetch `GET /api/auth/me` and mount `<Workspace key={`${principal.user_id}:${principal.auth_kind}`} principal={principal} ... />`; redirect non-admins visiting `/optimization` to `/`.
    *   `AppSidebar.tsx`: Accept `principal`, `authMode`, and `onSignOut`; hide **Optimization** nav link when `!principal.is_admin`; show signed-in user identity and **Sign out** action in the sidebar footer under `neon_auth` mode.
    *   `SettingsDialogBody.tsx`: Accept `principal` and `authMode` (keeping `token` and `onTokenChange` required on `SettingsDialogProps`, ignored outside `bearer` mode); hide **Providers** and **Sandbox & Tracing** tabs when `!principal.is_admin`; hide General's Infrastructure Status section completely when `!principal.is_admin`; on **Models**, gate `api.listProviders()` on `principal.is_admin`, call `api.listModels()` for friendly read-only Global Workspace Model labels rendered as disabled `<Select>` controls (falling back to the raw model ID when `api.listModels()` omits an env-default ID) when `!principal.is_admin`, null-guard `status ? <dl>...</dl> : null`, and keep Active Session Model Override (`<ModelSelector onChange={updateSessionModel} />` + `Clear override`) interactive via the outer `<form>` submit; disable **RLM Limits** inputs when `!principal.is_admin`; for `!principal.is_admin`, set `hasChanges = sessionOverrideChanged`, hide footer **Reset defaults** while keeping **Save changes** enabled solely for `sessionOverrideChanged`, and skip `api.updateSettings(patch)` inside `handleSave` so only `onUpdateSession(...)` runs; keep the General bearer-token input visible whenever `auth_mode === "bearer"` regardless of `is_admin` and hide it in `local`/`neon_auth` modes; render the `unclaimed_workspace_projects > 0` banner at the top of **Settings → General**, gated on `principal.is_admin && authMode === "neon_auth"`. Extract helper subcomponents as needed to stay within complexity ≤ 20.
    *   `SessionWorkspace.tsx`, `WorkspaceInspector.tsx`, & `FilePreview.tsx`: Replace `token: string` with `authFetch: AuthFetch` in `SessionWorkspaceProps` and pass `authFetch` to `useSessionChat`; thread `canInstallGlobal={principal.is_admin}` through `SessionWorkspace` → `WorkspaceInspector` → `FilePreview` (using optional fail-closed prop `canInstallGlobal?: boolean = false` on `FilePreview` so `ProjectFileView.tsx` requires no changes, hiding **Install globally** when `false`).
    *   `MemoriesPage.tsx`: Accept `canManageGlobal: boolean` (passed as `principal.is_admin` from `App.tsx`); hide all mutation buttons (`Revoke approval`, `Approve*`, `Edit`, `Delete`) on `memory.scope === 'global'` rows and hide `Approve globally` and global-approval helper copy on `project`/`session` rows when `canManageGlobal` is `false`.

##### 30. Frontend Tests (Create / Modify)
*   `frontend/src/lib/auth.test.ts` (Create): Test `/auth-config` bootstrap, memory-only `?token=`/`?error=` bridging (`history.replaceState` invoked only when params are present), proactive 60s single-flight JWT refresh, concurrent `401` single-flight refresh deduplication, replayable `POST`/`FormData` retry, `ReadableStream` non-retry, sign-out clearing `localStorage['fleet-rlm.session']` and `sessionStorage['fleet-rlm.bearer-token']`.
*   `frontend/src/components/auth/AuthScreen.test.tsx` (Create): Test sign-up, sign-in, `"Invalid email or password"` error, 6-digit verification code flow, forgot-password, reset-password (including `?error=INVALID_TOKEN`), `403` account-disabled screen, and legacy bearer-token login mode (`401` error).
*   `frontend/src/lib/api.test.ts` (Modify): Migrate existing `createApi(...)` calls to `createBearerApi(...)` or a stub `authFetch`; verify `createApi(authFetch)` integration, `getMe()`, and `WorkspaceSettingsView` `status: null` typing.
*   `frontend/src/lib/chat-fetch.test.ts` (Modify): Migrate existing `createApi(...)` calls to `createBearerApi(...)` or a stub `authFetch`; update to pass `authFetch` and verify pre-stream `POST /chat` `401` refresh retry.
*   `frontend/src/lib/chat-stream.test.ts` (Modify): Verify `DefaultChatTransport` receives static `headers: {}` and invokes `authFetch` dynamically across JWT rotation.
*   `frontend/src/hooks/use-session-chat.test.ts` (Modify): Update to pass `authFetch` instead of `token`.
*   `frontend/src/App.test.tsx` (Modify): Add `/auth-config` and `/api/auth/me` fetch stubs to existing tests; test `/auth-config` failure retry screen, `<Workspace key=...>` survival across JWT rotation and remount on `bearer` admin switching, non-admin redirect from `#/optimization` to `#/`, and reset-password view overriding an active session cookie.
*   `frontend/src/components/AppSidebar.test.tsx` (Modify): Pass new props and assert **Optimization** link hidden for non-admins and **Sign out** footer shown in `neon_auth` mode.
*   `frontend/src/components/agent/SettingsDialogBody.test.tsx` (Modify): Migrate existing `createApi(...)` calls to `createBearerApi(...)` or a stub `authFetch`; verify non-admin renders `status: null` without crashing, does not call `api.listProviders()`, hides **Providers**, **Sandbox & Tracing**, Infrastructure Status, and **Reset defaults**, keeps **Save changes** enabled solely for `sessionOverrideChanged` (calling `onUpdateSession` and never `api.updateSettings`), disables **RLM Limits**, keeps bearer input visible in `bearer` mode, and gates the General `unclaimed_workspace_projects > 0` banner on `principal.is_admin && authMode === "neon_auth"`.
*   `frontend/src/components/agent/ModelPicker.test.tsx` (Modify): Migrate `createApi('token')` (`L41, 91`) to `createBearerApi('token')` or a stub `authFetch`.
*   `frontend/src/components/agent/ProvidersSection.test.tsx` (Modify): Migrate `createApi('secret-bearer')` (`L58, 133`) to `createBearerApi('secret-bearer')` or a stub `authFetch`.
*   `frontend/src/components/agent/SessionWorkspace.test.tsx` (Modify): Update props from `token` to `authFetch` and `canInstallGlobal`.
*   `frontend/src/components/agent/SessionWorkspaceFlow.test.tsx` (Modify): Replace `token="secret"` on `<SessionWorkspace>` (`L146, 150, 171`) with `authFetch` and `canInstallGlobal`.
*   `frontend/src/components/agent/FilePreview.test.tsx` (Modify): Pass `canInstallGlobal` and assert **Install globally** is hidden when `false`.
*   `frontend/src/pages/MemoriesPage.test.tsx` (Modify): Assert global mutation buttons and `Approve globally` / global helper copy are hidden for non-admins.

#### Phase 4 Checkpoint
`make check-frontend`

---

### Phase 5 — Documentation, Hygiene, Wheel Smoke, Isolated Neon Verification & Live Browser QA

#### Target Files

##### 31. `backend/.env.example`, `docs/architecture.md`, `docs/runbooks/operating-fleet-rlm.md`, & `CHANGELOG.md` (Modify)
*   **Proposed Changes:** Document exact env vars (`NEON_AUTH_BASE_URL`, `NEON_AUTH_JWKS_URL`, `FLEET_NEON_AUTH_REQUIRE_EMAIL_VERIFICATION`, `FLEET_ADMIN_USER_IDS`, `FLEET_MAX_CONCURRENT_TURNS_PER_USER`), `fleet-rlm auth transfer-projects`, and the Neon Auth rollout/rollback runbook (Trusted Domains, custom SMTP, AWS/IP-Allow limits, Uvicorn `--forwarded-allow-ips`, worker drain) in `backend/.env.example`, `docs/architecture.md`, `docs/runbooks/operating-fleet-rlm.md`, and `CHANGELOG.md` (`## [Unreleased]`).

#### Phase 5 Verification Plan

*   **Static Analysis, Build & Hygiene:**
    *   `make check` (runs full backend and frontend checks)
    *   `make check-hygiene && git diff --check`
*   **Packaged Wheel Smoke (unchanged `.circleci/smoke-wheel.sh`):**
    *   Post-publish PyPI check (matches `.circleci/smoke-wheel.sh:4,7-9`, which requires 1 package spec argument and reads `https://pypi.org/simple`): run `FLEET_SMOKE_PYTHON=3.14 bash .circleci/smoke-wheel.sh fleet-rlm==<version>` and `FLEET_SMOKE_PYTHON=3.13 bash .circleci/smoke-wheel.sh fleet-rlm==<version>` to verify `GET /` (`200`) and `GET /missing` (`404`) without lifespan startup.
    *   Pre-publish local wheel check: build the wheel via `cd backend && uv build` and exercise `GET /` (`200`) and `GET /missing` (`404`) against the built wheel or CircleCI's `wheel-check` job.
*   **Isolated Postgres Migration & Test Suite (Disposable Migrated Neon Branch):**
    *   Verify `FLEET_DATABASE_URL` and `FLEET_DATABASE_DIRECT_URL` point to the same disposable Neon branch, then run:
        *   `cd backend && uv run --locked alembic upgrade head` (starting from a disposable branch migrated to `0032` with seeded projects to verify `0032` → `0033_neon_auth_tenancy` backfill)
        *   `cd backend && FLEET_TEST_ISOLATED_DB=1 uv run --locked pytest`
*   **Role Rehearsal (separate from migration/row-survival evidence per [operating-fleet-rlm.md](../runbooks/operating-fleet-rlm.md#rehearse-neon-roles)):**
    *   `cd backend && PGSSLROOTCERT=/etc/ssl/cert.pem uv run --locked python ../scripts/neon/rehearse_roles.py`
*   **Live End-to-End Browser Verification (Disposable Neon Child Branch with Managed Better Auth):**
    *   Sign up three real users (Alice, Bob, and Carol) against Managed Better Auth on a disposable Neon branch and add Carol's `sub` to `FLEET_ADMIN_USER_IDS`.
    *   Verify reload session persistence (including cross-site cookie behavior across Chrome, Safari, and Firefox), cross-tenant `404` isolation, admin vs. non-admin UI gating, active SSE turn across JWT refresh (triggered repeatably via a short expiry or forced refresh hook), memory-only password-reset URL bridging (via custom SMTP or direct navigation to `/?token=...`), and `fleet-rlm auth transfer-projects` handoff at desktop (`1280×800`) and mobile (`390×844`) viewports with zero unexpected console or network errors outside intentional `401`/`403`/`404` negative-path checks.
