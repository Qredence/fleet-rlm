# Daytona v2 staging and rollout

Verify backend and sandbox image changes on isolated staging resources before rollout.

## SDK 2.20.0 readiness, resources, and deletion

Fleet pins `daytona[otel]==2.20.0` and configures explicit fixed integer-MiB
`Resources` on create (`cpu=cpu_max=1.0`, `memory_mib=memory_max_mib=2048`,
`disk_mib=disk_max_mib=10240` by default, configurable via `FLEET_DAYTONA_CPU`,
`FLEET_DAYTONA_MEMORY_GIB`, and `FLEET_DAYTONA_DISK_GIB`) to avoid unbounded
Starter burst caps. `DaytonaConfig` sets `max_response_bytes=64 * 1024 * 1024`
and honors optional `DAYTONA_V2_API_URL` overrides. Workspace browsing uses
native 2-step `sandbox.fs.list` (skipping `.git`, `artifacts`, and symlinks),
`PayloadTooLargeError` resets the interpreter context while preserving
`/workspace` files, and non-log `StreamLogEvent` variants (`warning`, `state`,
`eof`) report explicit errors.

Daytona waits can reach `started` from a regional event or a batch read
without returning the toolbox URL. Fleet refreshes the sandbox by ID before
its first workspace operation. A normal warm Session already
fetches its bound sandbox by ID. If the detail read still reports a
provisioning state, Fleet retries the read within the existing startup
deadline.

The SDK sends only sandbox tokens to the toolbox, never the API key. If a
token cannot be minted, the request fails. Verify that the project key can
mint sandbox tokens before rolling out an SDK upgrade.

A create retries Daytona capacity refusals (HTTP 503, and 429 except when an
organization limit is reached) for up to 30 seconds with the same idempotency
key. If a sandbox fails while it starts, the create raises an error and Fleet
deletes that sandbox by ID.

Run staging with events enabled and the backend's project credentials. Verify
regional event ticket minting and WebSocket access. The ticket requires
`read:sandboxes`. Repeat one smoke cycle with `DAYTONA_SANDBOX_EVENTS=0` in
both the staging backend and the smoke driver to exercise batch waits. Restore
the default event configuration after the drill.

In each mode, verify cold preparation, workspace replacement, and confirmed
Session deletion. A partial batch result or failed wait must leave deletion
retryable and keep the Session's stored files. Record cold startup time, the
image, the region, event mode, trace IDs, and cleanup evidence.

## Pending workspace recovery

A named `FLEET_DAYTONA_REGION` now filters pending workspace searches to that
region. Keep the region consistent across backend workers and drain pending
allocations before changing it. The SDK retries transient search-page failures;
Fleet uses the persisted sandbox ID, or confirms a pending name match by ID
before reuse or deletion.

On the upgraded staging build in the configured region, start a turn, execute
Python, and publish a file with known bytes. Run a second turn on the same
sandbox and verify that the input and artifact bytes match. Stop a running turn
and verify all tagged workers are gone. Then force replacement with the
migration runner below and verify a different sandbox ID, the same bytes,
and no orphan after Session deletion. Keep this live gate separate from
offline CI.

## Verify the staged application

- **Zero-VM files.** In a new Session, upload a CSV and XLSX, list, preview, download, and verify exact bytes. Confirm the sandbox ID remains null and the provider inventory shows no allocation for the Session. Repeat download and artifact preview after manually deleting its test VM.
- **Replacement and concurrent admission.** Rehydrate the two-turn fixture after VM deletion and verify a new ID and matching input and artifact hashes. Submit two concurrent roots against one Session using separate backend workers. Expect one admitted turn and one conflict, one surviving VM binding, and no orphan VM. Run a second Session concurrently and verify workspace and trace isolation.
- **Artifacts, Skills, and history.** In the browser, observe nested tool activity, stop a live recursive turn, retry, download a published chart, and reload the Session. Verify the nested tree replays with terminal statuses. Publish and install a generated `SKILL.md` from S3 and reject a stale SHA. Preserve existing approval and memory-scope checks. Use one existing large-file fixture to verify the transfer path below the upload cap and reject an above-limit upload.
- **Failure ordering and delete.** Inject a storage failure after partial artifact upload. Verify the API emits no successful completion or durable artifact entries. Retry successfully. Delete an idle Session with multiple files, verify its prefix and VM are gone, and check a neighboring Session remains intact. Inject a failed object batch and verify a subsequent delete finishes cleanup.

Reuse the `test_live_*` cases in `backend/tests/` and `fleet_workflow_baseline.py` for live coverage. Use `FLEET_RUN_PHASE2_LIVE=1` for the scripted cases and run the HTTP suite against the staged endpoint. Record any skips. Reuse the existing DB, API, and optimizer tests for CAS, SSE, file caps, cancellation, and settings. Run `make check` before rollout and run the browser checks against the same staged build. [Fleet live workflow runner](../scripts/fleet_workflow_baseline.py)

From the repository root, run the suite with the staging environment. Start the staging backend with DSPy's memory and disk model caches disabled. The smoke test deliberately deletes the Session's test VM between turns.

```bash
uv run --project backend --env-file "$FLEET_STAGING_ENV" python \
  scripts/fleet_workflow_baseline.py --daytona-migration v2 \
  --url "$FLEET_STAGING_URL" --repeats 5 --output-dir "$FLEET_EVIDENCE_DIR"
```

The runner records a cold turn, a warm turn on the same VM and a turn after replacement. It checks the input and chart bytes, stores SSE frames and trace IDs, and records the cleanup result. `request_to_headers_seconds` includes admission and HTTP overhead. `stream_seconds` measures delivery from headers to end of stream, including model and tool work. `seconds` also includes the history read. Use the span timestamps to separate execution stages.

## Release gates

The local two-worker comparison
covered the SDK and serving components. Keep the release pending until the HTTP,
browser, multi-worker and cleanup gates below pass on a matched hosted deployment.
Check the [publication defaults](runbooks/operating-fleet-rlm.md#limit-artifact-publication)
on every worker. Include a warm turn that rejects 33 new outputs, then reload
and download the previous committed file by digest. Verify no partial batch
appears in Postgres or storage. A fast SDK lookup alone cannot clear the warm
turn latency gate. All gates last passed on 22 December 2026 for `b7e69aba9`
([results](PRD/PROGRESS.md#hosted-release-checks--22-december-2026)).

- **Go/no-go.** Require all sandbox, host S3, scripted trajectory, and full-stack correctness checks to pass with no missing trace or surviving test worker. Require five successful repetitions per real-model workflow and use the 120-second startup bound. When the deployed v2 release has evidence from the same workflows, models, and cache settings, flag any warm execution median more than 25% slower for review before rollout. A skipped required run leaves its gate pending.
- **Rollout.** Promote the verified backend, image, and host configuration together. Smoke-test session creation, recursive execution, MLflow trace, artifact download, forced VM replacement, and clean deletion. Roll back to the last verified compatible backend and image if startup or deletion gates fail in production.
- **After rollout.** Check provisioning and hydration errors, warm and cold latency, VM allocations and cleanup, file publication failures, and missing trace correlations. Keep the run IDs, trace IDs, and evidence location in the release record.
