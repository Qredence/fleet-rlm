# Rehearse Neon runtime and migration roles

Use a disposable schema-only child of protected `main`. The migrator owns the Fleet schema and uses the direct endpoint. The runtime uses the pooled endpoint with table and sequence DML privileges, plus read-only access to migration metadata.

## Procedure

From the repository root, with the Neon CLI authenticated to the Fleet project, run:

```sh
(cd backend && PGSSLROOTCERT=/etc/ssl/cert.pem uv run --locked python ../scripts/neon/rehearse_roles.py)
```

The [rehearsal runner](../../scripts/neon/rehearse_roles.py) creates a 24-hour schema-only child of protected `main`. It verifies the branch metadata, both endpoint types and the SQL identities, then runs [the provisioning transaction](../../scripts/neon/fleet_roles.sql), Alembic, permission probes and the application contention test. Use the path to your system CA bundle if it differs. For a rerun through existing loopback forwards, set REHEARSAL_BRANCH_ID to your disposable child. TLS verifies the Neon hostname.

```sh
(
  cd backend
  export PGSSLROOTCERT=/etc/ssl/cert.pem REHEARSAL_DIRECT_PORT=15433 REHEARSAL_POOL_PORT=15432
  uv run --locked python ../scripts/neon/rehearse_roles.py "$REHEARSAL_BRANCH_ID"
)
```

The runner provisions random role passwords over verified TLS and retrieves each role’s URL using the authenticated Neon CLI. A rerun on the same child reuses the existing credentials. If the child is already at Alembic head, the runner marks the migration and row-survival checks as skipped and still exercises permissions and root contention. A schema-only child has no revision row, so the runner records the current head before those checks. A child created from the archived `0003` schema reports the old and new revisions. Expected output includes six `42501` results and `1 passed` for the contention test. A failure exits nonzero. The explicit database grants give the migrator TEMP for the temporary helper function in revision 0004. The runtime has DML on application tables, can read migration metadata, and has no write grant on it.

## Live rollout

On 3 December 2026, `app_migrator` and `app_runtime` were provisioned on protected `main` of `fleet-rlm-pg18` (`polished-cherry-13944788`, `br-red-bonus-baxo3rv9`). The pooled application URL uses `app_runtime`. The direct migration URL uses `app_migrator`. The owner password was rotated and is no longer an application credential. History retention is 7 days, and `main` has a daily snapshot retained for 7 days. The two-contender check establishes correctness under contention. Capacity, latency, and throughput remain unmeasured.
