# Rehearse Neon runtime and migration roles

Use a disposable schema-only child. The migrator owns the Fleet schema and uses the direct endpoint. The runtime uses the pooled endpoint with table and sequence DML privileges.

## Procedure

From the repository root, with the Neon CLI authenticated to the Fleet project, run:

```sh
(cd backend && PGSSLROOTCERT=/etc/ssl/cert.pem uv run --locked python ../scripts/neon/rehearse_roles.py)
```

The [rehearsal runner](../../scripts/neon/rehearse_roles.py) creates a 24-hour child of the reference. It verifies the branch metadata, both endpoint types and the SQL identities, then runs [the provisioning transaction](../../scripts/neon/fleet_roles.sql), Alembic, permission probes and the application contention test. Use the path to your system CA bundle if it differs. For a rerun through existing loopback forwards, set REHEARSAL_BRANCH_ID to your disposable child. TLS verifies the Neon hostname.

```sh
(
  cd backend
  export PGSSLROOTCERT=/etc/ssl/cert.pem REHEARSAL_DIRECT_PORT=15433 REHEARSAL_POOL_PORT=15432
  uv run --locked python ../scripts/neon/rehearse_roles.py "$REHEARSAL_BRANCH_ID"
)
```

The runner provisions random role passwords over verified TLS and retrieves each role’s URL using the authenticated Neon CLI. A rerun on the same child reuses the existing credentials. If the child is already at Alembic head, the runner marks the migration and row-survival checks as skipped and still exercises permissions and root contention. On a fresh child, expected output includes the old and new revisions, six `42501` results, and `1 passed` for the contention test. A failure exits nonzero. The explicit database grants give the migrator TEMP for the temporary helper function in revision 0004. The runtime has DML on application tables and no write grant on migration metadata.

## Outstanding live checks

The November 27, 2026 rehearsal used a disposable child. This establishes permissions on `neondb` in the rehearsal child. Main branch protection, application credential rollout and representative capacity or latency measurements remain separate decisions. The Neon plugin reported `max_connections = 450` on the test compute. The two-contender check establishes correctness under contention. Throughput remains unmeasured.
