# Backend ownership and subtraction findings

| Boundary | Writer | Readers and compatibility |
| --- | --- | --- |
| Session history and run UI parts | The [chat router](../../../backend/src/fleet_rlm/http/chat.py) calls the [store](../../../backend/src/fleet_rlm/db.py) at finalization | The agent consumes bounded whole history events. HTTP transcript replay consumes UI parts. Root ownership fences terminal frames. |
| Workspace manifest | The store commits verified object references with the run | The interpreter hydrates scratch state from durable storage. Preserve cleanup and recovery ordering. |
| Job config and progress | The optimization router validates requests and admits a job. The supervisor launches the CLI and persists progress. | Job detail, named events and polling read the same durable job. Cancellation and ownership loss fence the child. |
| Reports and promotions | The CLI computes scores and gates. The supervisor stores the report. The promotion route checks eligibility and saved artifacts. | Preserve CLI input validation, zero scores and legacy reports. |

**Share settings-derived secret collection.** Compare [collect_extra_secrets](../../../backend/src/fleet_rlm/opt_runner.py) and [_collect_settings_secrets](../../../backend/src/fleet_rlm/optimize.py). Both seed values from database URLs, iterate host keys, add caller-specific inputs and deduplicate. The supervisor additionally knows the Daytona service and encryption keys. The CLI collects provider environment variables and credentialed endpoints. Share the settings union beside database_url_secrets. Preserve URL, role, environment and short-value handling. Verify with synthetic values in the existing optimizer tests and make check-backend.

**Trace each admission decision.** In [create_optimization_job](../../../backend/src/fleet_rlm/http/optimizations.py), role selections resolve against providers and workspace defaults. The job stores public provenance. The supervisor passes private credentials to the child process. The independently invocable CLI validates its own input. Preserve those boundaries. Review the three repeated resolved-model lookups when constructing job configuration. Keep pre-spawn cancellation, durable heartbeats, termination escalation and publication fencing in the supervisor.

**Prioritize by rework cost.** Turn finalization touches ownership, replay, artifacts and cancellation. Its baseline complexity is 26. Supervision scores 38, dataset validation 26 and verifier dispatch 18. Keep these paths stable without a demonstrably redundant decision. Preserve direct GEPA and Pillow dependencies, database migration and driver entry points, and the installed-wheel smoke.
