# Fleet-RLM · Adaptive recursive workspaces

Product requirements and engineering decisions · 14 December 2026\
Proposed for Qredence · Reviewed against Fleet-RLM 0.16.0 at [55d08ff](https://github.com/Qredence/fleet-rlm/commit/55d08ff626fd15e58ad04ab90c6bf55d0ea39408)

## 01 · A project that remembers its work

**Fleet-RLM is a project workspace where a recursive language model can inspect evidence, run code, and reuse work across sessions. A project improves as people keep useful results and methods. The underlying program improves only when it wins a controlled comparison.**

### The product promise

Start a new session. Ask Fleet to update last week’s analysis. Fleet can find the saved work, check which source has changed, rerun the affected calculation and show the inputs behind the answer. Close the old session or replace its machine. The saved work survives.

### The first release decision

Keep one native DSPy RLM program, one conversation per session and one durable project catalog in Neon. Give the RLM two read tools. Let a person save a committed result to the project. Allow two sessions to compute concurrently. Check for conflicts when someone saves the same named item.

> **First proof**  A second session uses the right revision after the source session and its sandbox are gone. It receives no earlier transcript, requires no re-upload and cannot silently replace a newer result.

### What changes in practice

| Today | First release | Later, with evidence |
|---|---|---|
| A session owns its files, results and chat. | A project owns selected sources and results. Sessions retain drafts and conversation. | Reviewed procedures and skills improve repeated work. |
| A sandbox restores session files. | A new session opens only the project bytes it needs. | Test a read-only cache if transfers become expensive. |
| Search can yield a higher score. | Keep the serving incumbent. Measure verified reuse immediately. | Qualify a frozen successor on independent tasks. |

**Reading guide**   02–04 evidence and design · 05–08 delivery and storage · 09–11 DSPy and learning · 12–14 evaluation and economics · 15–20 execution, checks and sources.

## 02 · What the evidence changes

**The hardest unsolved problem is reliable reuse.** The current backend already runs native RLMs, records child work, verifies files, evaluates skills and runs GEPA. Expanding those mechanisms before testing transfer would make it harder to know why a result improved.

| Reported on 14 attempts per arm | Optional delegation | Fixed delegation |
|---|---:|---:|
| Exact successes | 14 | 12 |
| Model calls | 54 | 180 |
| Median time | 10.6 s | 34.2 s |
| Estimated model spend | 0.03477 USD | 0.13594 USD |

### Three findings that change priorities

**Delegation.** In the December 13 investigation, the optional arm used no children and solved 14/14. Fixed delegation used 30 child executions and solved 12/14. The native arm also solved 14/14. The tasks were small enough to fit a direct Python reconciliation. Preserve child RLMs for harder, independently verifiable investigations.

**Optimization.** In a frozen experimental comparison, exact passes rose from 15/18 to 18/18. All gains came from one chart lineage and one missing JSON wrapper. Python errors rose from one to three. On four new transfer tasks with two repeats, both incumbent and frozen program scored 8/8. This supports an output-format improvement. It leaves broad reasoning improvement unproven.

**Measurement.** The expanded development study reported a 0.98135 graded mean alongside 29/40 exact passes and just 5/16 complete semantic tasks. A manual edit raised the graded mean to 0.98469 while validation fell from 16/20 to 14/20. Token use rose 18.6% and VM minutes rose 25.3%. Five disputed or impaired windows still need work.

> **Decision**  A perfect score on a bounded test is useful. A perfect score that hides wrong labels, an outdated input or an unverified artifact is a bad release criterion. Keep strict success, error diagnosis and cost separate.

**Evidence boundary**  These are repository-reported runs at earlier checkpoints. The comparisons use small, correlated samples. No production benchmark was rerun for this PRD. See [December evidence](https://github.com/Qredence/fleet-rlm/blob/55d08ff626fd15e58ad04ab90c6bf55d0ea39408/docs/evaluation-baseline.md#L1139-L1227) and [frozen comparison](https://github.com/Qredence/fleet-rlm/blob/55d08ff626fd15e58ad04ab90c6bf55d0ea39408/docs/evaluation-baseline.md#frozen-holdout-comparison).

## 03 · Which parts of the proposal survive

**Keep the project as the durable unit. Change how work becomes shared.** The earlier proposal correctly separated compute, conversation and knowledge. Its broad ownership migration and project-wide writer rule are avoidable if ordinary chat only writes session drafts.

| Previous direction | Decision and reason | Cost accepted |
|---|---|---|
| Move the file namespace to projects | Add a project catalog alongside existing drafts. Publish a verified copy under a project key. | One extra stored copy of each promoted file. No bulk rewrite. |
| One active writing root per project | Keep the existing root limit per session. Serialize the short publication transaction per project and compare the target path’s base revision. | Two people can finish work on an old base. One may need to rename or review on save. |
| Share earlier session content | Share selected files and answer snapshots. Preserve existing session-only history tools. | One explicit save. Lower risk of accidental sharing and stale advice. |
| Add file revisions later | Start with immutable versions, a conditional save and a source digest. Leave branching and merging out. | Slightly more schema work up front. Safe retry and provenance from day one. |
| Build a rich directory tree | Start with sources, results and notes. Treat instructions, skill permissions and approved procedures as structured state. | No general file sync or automatic import of scripts. |
| Investigate Daytona volumes | Benchmark after measuring actual transfer time. Continue using the current sandbox and verified staging. | Cold opens can still require network transfers. |
| Evaluate adaptation late | Capture a baseline before changing behavior. Compare files, learned procedures and program changes separately. | Small up-front investment in fixtures. |

### Why the extra copy is worth it

The current file upsert retires replaced objects. Session deletion removes the entire session prefix. A project reference to one of those keys can outlive the bytes. A project-owned immutable copy avoids reference counting, rewriting every legacy key and coupling session cleanup to project retention.

**Tradeoff boundary**  If the product requires multiple live editors on a shared writable filesystem, revisit the concurrency decision. This design supports independent work against snapshots with deliberate publication.

## 04 · One program, three lifetimes

**Projects hold what should survive. Sessions hold the conversation. Runs hold the evidence of what happened.** The VM may stay warm within a session. Its local disk is a working copy.

```mermaid
flowchart TD
    P["Project in Neon · immutable files and approved methods"]
    A["Session A · own history"]
    B["Session B · own history"]
    R["DSPy RLM · isolated runs"]
    W["Daytona · Python and optional children"]
    C["Committed session result"]
    P -->|pinned view| A
    P -->|pinned view| B
    A --> R
    B --> R
    R <--> W
    R --> C
    C -->|explicit save| P
```

### Ownership contract

| Owner | Owns | Excludes |
|---|---|---|
| Project | Published source versions, saved results, notes, instructions and skill policy | Interpreter state, raw transcripts, credentials |
| Session | History, local uploads, private drafts, previous messages, sandbox binding | Mutable copies of another session’s history |
| Run | Pinned view, model and skill identities, inputs opened, output hashes, timings and terminal state | Permission to approve itself or change the shared program |
| Deployment | Approved global policies, providers, skill implementations, qualified program and rollback | Automatic promotion from an individual project |

**Trust model.** Today the API authenticates a workspace bearer. A project separates context inside this trusted workspace. It does not create per-user confidentiality. Keep model tools bound to the session’s project on the server. Separate organizations or mutually untrusted members require verified identities and server-side membership checks before launch.

**Daytona 2.10.0.** Reuse the async v2 client and session-bound VM. Recover by the existing region and name, verify identity and discard uncertain allocations. Keep expiry, egress limits and the verified restore path. Leave Neon credentials on the host. A child interpreter shares the parent’s disk.

## 05 · The first workflow to ship

**A project opens with its sources and saved work visible. A new chat begins empty.** Use the current sidebar, attachment picker, file preview and Activity view. Keep the existing session route and deep links.

### What the user can do

1. **Start a project.** Choose New project, name it and create session A. Existing chats remain in Standalone. No automatic grouping or migration of old content.
2. **Add a source.** Show “This session” and “Add to project” when attaching a file. The latter uses the existing upload, then a confirmed project save. Show separate status if the upload succeeds and sharing fails. Retry only the save.
3. **Work normally.** Fleet reads selected inputs, executes Python and commits a result to the session. A result stays a draft until the user selects “Save to project”. Show its name, size, source turn, revision and any existing version it would replace.
4. **Continue in B.** The user starts a second session. It can select files or ask Fleet to find saved work. Activity shows the actual versions opened. An earlier answer can be explicitly saved as a text note. No prompt, trace or hidden reasoning accompanies it.
5. **Replace a source.** Show “Source changed since this result” for a known mismatch. Offer “Recompute” and “Open previous version”. If provenance is incomplete display “Inputs unknown”. Never display “Current” without a check.

### A concrete acceptance fixture

| Action | Required observation |
|---|---|
| A saves a CSV with rows A = 10, B = 20 at revision 1. Save its total at revision 2. | Published total is 30. The saved result identifies source revision 1. |
| Remove A and its VM. Open B without pasting the CSV. | B reads the published bytes and reproduces 30. No messages from A appear. |
| Change the value in row B to 25 and save the CSV again. | A fresh run computes 35 and cites revision 3. A prior snapshot remains reproducible. |
| Insert a contradictory note in another project. | The note never appears in B’s catalog, tools, skill inputs or recalled memories. |

**Scope of the fixture**  These values define a deterministic test case. They are not measurements. Add a Playwright flow using two tabs, reloads and a stale save. Ensure focus returns to the rejected save and the draft remains downloadable.

## 06 · Two tables and an explicit save

**Start with additive migrations.** Keep `files`, `workspace_object_cleanup`, the session root index and existing object prefixes intact. Create the following two tables over the first two feature slices.

| Record | Proposed fields and invariants |
|---|---|
| `projects` | UUID primary key, name, created timestamp, archived timestamp, monotonically increasing bigint revision starting at zero. Add instructions and validated skill policy only when those features ship. |
| `sessions` | Nullable indexed `project_id` referencing projects with delete restricted. Set once at creation. Null preserves a standalone session. Never infer ownership from a name. |
| `project_files` | UUID id, project id, logical path, request id and request digest, expected prior file id, object key, SHA-256, bytes, source session/run identifiers, source object identity, dependency ids, state, created time and nullable committed revision. |
| `runs` and `files` | Record the pinned project revision and opened version ids on the root. Set the originating run id when publishing a new session artifact. A legacy row with unknown origin stays explicitly unknown. |

### Constraints and query

Use unique keys for object key, (project, request id) and (project, revision) on committed writes. One save publishes one item. Index (project, path, revision descending) for committed rows. Require a positive revision, a digest and a nonnegative byte count on committed rows. Preserve source identifiers as historical values without cascading ownership. Never use them as authorization.

```sql
SELECT DISTINCT ON (path) path, id, revision, sha256, size_bytes
FROM project_files
WHERE project_id = :project AND state = 'committed'
  AND revision <= :pinned_revision
ORDER BY path, revision DESC;
```

Page the resulting heads by path. At admission, pin the revision and copy the effective settings into the run record. A later turn gets a fresh pin. Lock project before session for admission, saves and archive. Release both before external work. Limit retained bytes per project before enabling uploads at scale. Replacing a file creates a new revision. Restoring an older revision publishes it again against the current head.

**Path contract**  Start with `sources/<name>`, `results/<name>` and `notes/<name>`. Validate each name once with existing safe-component rules and normalize Unicode. Reject reserved inline-message inputs. Keep folders shallow to avoid file-versus-directory collisions. Object keys use `projects/<project_id>/objects/<file_id>`. No storage paths enter model inputs.

## 07 · Compute in parallel, publish in order

**A long model call should never occupy a project lock.** Two sessions may read the same snapshot. Only the short database transaction that changes a project head needs to serialize with other project commits.

```mermaid
flowchart TD
    A["A and B start from revision 7"]
    D["Run A · session draft"]
    E["Run B · session draft"]
    C["A saves report · revision 8"]
    Q{"B still has the current base?"}
    F["Different path · save succeeds"]
    G["Same path · preserve B and show conflict"]
    A --> D
    A --> E
    D --> C
    C --> Q
    E --> Q
    Q -->|Yes| F
    Q -->|No| G
```

### The publication transaction

1. **Reserve.** Require a committed source in the same project. Check access, source hash and path. Persist an idempotency key and unique destination in a staging row. Identical retries return the existing outcome. Reject a reused key with changed fields. A concurrent duplicate gets a pending status.
2. **Transfer outside SQL.** For stored files use Neon’s server-side `CopyObject` and verify the destination bytes against the recorded SHA-256 and size. For an answer note encode the reviewed text and use the existing verified upload. Checksum failure leaves the old head untouched.
3. **Commit.** Lock project, then source session, then staging row in a consistent order. Recheck active status, ownership, source key and digest, pending state and expected target head id. Compare the path’s head with the supplied base, including absent-on-create. Increment the project revision and commit the row together. Respond after commit.
4. **Recover.** A stale base or disappearing source during commit returns a conflict. The session draft survives unless its owner deleted it. Mark the destination abandoned before cleanup. Reconcile timed-out operations by request id. Never mutate a committed key.

**Failure contract**  Bound the transfer time. Reap only expired staging rows by a conditional update. Retry removal after the transfer deadline and reconcile late copies against abandoned keys. Retain tombstones for retries. A stale worker cannot finalize a reaped row. A new save attempt gets a new destination. A storage success alone has no project visibility.

## 08 · Give the RLM a small working set

**The catalog can grow while the model’s initial context stays bounded.** Keep the current session hydration path. Never append all project rows to `list_session_files()`. Fleet already reconciles warm files by digest and resets the managed directories when the encoded manifest exceeds 64 KiB.

### The two read tools

| Native DSPy tool | Contract |
|---|---|
| `list_project_files(query, cursor)` | Return at most 20 relevant heads within the pinned view. Include logical name, immutable id, revision, bytes and source status. Provide a continuation cursor. No arbitrary SQL, URL or storage key. |
| `open_project_file(file_id)` | Validate that the id is an allowed head in this project and snapshot. Stage verified bytes and return a local path and digest. An explicitly selected historical version must be separately authorized and labeled. |

Use the same open operation for user-selected files before inference. Deduplicate repeated opens per run. Start with a proposed 16 project files and 256 MiB of staged project bytes per turn. Ask the user to narrow selection when over budget. Never truncate. Preserve session limits and meter failed transfers.

### What exists on disk

| Location | Life and behavior |
|---|---|
| `/workspace/files/` | Current session inputs, including full retained long messages. Existing reconciliation stays intact. |
| `/tmp/fleet-project-<random>/` | Per-turn project copies. Use opaque generated filenames with safe extensions. Preserve the logical name in metadata. Clean on exit and retire the VM on uncertain cleanup. |
| `/workspace/artifacts/` | Session outputs. Keep the current change scan, path checks, size limits and terminal publication fence. |

Reuse the verified upload code and `AsyncExitStack` pattern in `stage_prior_prompt`. Update bundled guidance that assumes every input lives under `/workspace/files`. Sandbox code can modify its local copies. Only the host can save shared versions.

**Key edge case**  Long messages above 16,384 characters can become `files/inline-message-*.txt`. Never promote them automatically or treat a file extension as a trust signal. Limit project tools to roots. Use the general RLM path in the project pilot. The specialized dispatch check currently sees only session files and prior turns alongside pins.

## 09 · Put DSPy’s public APIs to work

**Keep `WorkspaceTask` and `build_program()` as the serving and evaluation contract.** The current builder already creates `dspy.RLM`. A second planner or a wrapper that dispatches every request through another LM would add latency before the user gains anything.

| Need | Use directly | What Fleet still owns |
|---|---|---|
| Structured work | `dspy.Signature`, `InputField`, `OutputField`, `Prediction` | Task semantics and independent verification of files and source ids |
| Explore and solve | `dspy.RLM`, `dspy.Tool`, `dspy.context` | Project-bound tools, deadlines, credentials and execution evidence |
| Conversation | `dspy.History`, `history_processor` | Bounded session replay and explicit access to older material |
| Decisions | `dspy.Predict`, experimental `Noul`, `Choice`, `Score` and `ReAnchor` | Eligibility, labels, thresholds and allowed actions |
| Evaluation | `dspy.Example(...).with_inputs(...)`, `dspy.Evaluate`, `dspy.GEPA` | Fixtures, truthful metrics, evidence binding, promotion and rollback |
| Code search | `dspy.Flex` with GEPA, offline | Isolation, executable-code review and a bounded task |

### Keep the task signature stable first

Continue supplying `task`, `files_manifest`, `memories`, `active_skills` and `prior_turns`. Limit the manifest to available files and selected copies. Register the two discovery tools beside the existing root-only session tools. The RLM returns `answer` and `artifact_paths`. Record provenance from actual host actions. Children currently get prior_turns even with empty history. For project runs pass an empty list to children and delegate only necessary context. Staged bytes remain visible on disk.

When adding project instructions, introduce one explicit bounded `project_instructions: str` input, empty outside projects. Update `WorkspaceInputs`, both invocation paths, fixture inputs, `with_inputs` lists, state compatibility and replay hashes in the same change. Requalify optimized programs or keep the previous compatible contract until ready.

**When to recurse**  Use Python for joins and sums. Use bounded llm_query_batched calls for independent semantic labels. Use Fleet’s spawn_agent tool for a subproblem that needs its own multi-step RLM loop. Require verifiable evidence back. Never count a batched LM call as a child RLM.

**Compatibility rule**  DSPy 3.5.0 builds action and extraction predictors and embeds tool documentation. Preserve the existing tested hook in `rlm.scope_tools` until a public replacement passes identical prompt, predictor-identity, allowed-tool and artifact-reload tests. Do not spread private DSPy access into the project layer.

## 10 · Teach methods through skills

**A useful skill changes the work Fleet performs.** Measure the difference in the produced artifact and verified answer. Merely activating a skill proves only that routing chose it.

### A smaller skill lifecycle

1. **Discover.** Keep the bundled `SKILL.md` catalog and existing Postgres-installed text. Ten bundled skill directories match the current loader. The nested evaluate-memory workflow is separate. Show metadata first, then render selected instructions using the current bounded preview.
2. **Constrain.** Store an optional project allowlist and explicit default pins in validated project settings. Null inherits deployment availability, including later installs. An empty list disables all skills. Resolve aliases first, check availability and reject disallowed explicit pins. Snapshot names and content digests for every selected skill.
3. **Choose.** Use the current `SkillRouter(dspy.Module)` and batched standalone `Predict` fields with `Noul`. Use `Choice` for mutually exclusive options. Use `Score` only with a tested ordinal rubric. Keep decision outputs separate from generative outputs. Jev uses ordinary `dspy.LM`. No new selector or `dspy.Decision` class is required.
4. **Apply.** Attach only the selected instructions and explicitly permitted host tools. Keep installed markdown data-only. Tool names in a document never authorize execution. If routing fails retain valid pins, show degraded routing and record the reason.
5. **Improve.** Use `skill-creator` to draft a revision. Compare the same tasks with and without it. Include a near miss, an explicit exclusion and a different source format. Review the diff. Change bundled skills by PR. Use a distinct name for an installed revision and pin its digest. Flag drift before use.

### Start with one behavior worth improving

Extend `recursive-synthesis` only if a paired evaluation shows it helps identify conflicting revisions, check units and return source ids. Keep numeric reconciliation in Python. Require one positive fixture where the latest valid revision changes a result, one obsolete result to reject and one ordinary calculation where the skill should stay silent.

> **Calibration evidence**  A prior 90-attempt routing comparison reached 100% required-skill recall, 7.8% extra activations and zero explicit exclusions violated. ReAnchor retained the thresholds at 96.67% set F1. Track end-task success and extra activations before paying for another calibration.

**Scope**  Existing installations are shared across the deployment. Label this in the UI. An allowlist alone cannot make private skill content confidential. Postpone private skill distribution until there is an access model.

## 11 · Make memory earn its scope

**A model may suggest what to retain. The host decides where it can be used.** The current automatic fact path can choose global scope. At a worth-saving probability of 0.90 or higher it can approve a fact and update an existing matching record. This probability does not verify truth or grant permission to share.

| Information | Proposed treatment | Effect of deletion |
|---|---|---|
| Chat and pasted material | Session only. Continue bounded history and saved-message tools. | Follow session deletion. |
| Source or accepted answer | Explicit project copy with source digest and version. An answer is evidence of prior work, not a rule. | Survives session removal. |
| Project instructions | User-edited, versioned field with a proposed 2 KiB cap. A rendered PROJECT.md is a view only. | Remains until edited or project removal. |
| Reviewed project procedure | Extend the existing procedure approval scope. Derive project via its source session. Keep the two-procedure limit. | Source-linked procedure expires with its source. Warn before deletion. Save durable rules separately. |
| Global procedure | Preserve exact-text evaluation and explicit approval. | Preserve existing source-linked semantics. |

### Close two gaps before opening project recall

**Automatic facts.** In project sessions, constrain background consolidation to session-local candidates. Filter both search results and recalled context before merging. Recheck the target’s session id at write. A suggested global update must never address a global row. Disable automatic recall of legacy global facts in projects until reviewed for sharing. Keep approved, qualified global procedures. Standalone behavior stays compatible.

**Provider selection.** Chat resolves a registered submodel in `http/models.py`. Distillation constructs `settings_lm(settings, settings.sub_llm_model)` independently. Test a provider-backed selection, environment selection and the local plan route. Pass the resolved sub-LM for the admitted turn through the background call. If no valid model is available, skip and record the reason. Do not silently use another provider.

**Retrieve**  Use the existing PostgreSQL full-text index and skill filter. Rank approved session procedures, then approved same-project procedures, then qualified global ones. Apply eligibility before limits. Allow project procedure approval only for a project source. Keep it a human action. This preserves current decision labels and avoids invalidating the binary gate merely to support a third review scope.

**Required negative test**  With a valid global id and a high-confidence model recommendation, a project turn still cannot update the global row. Verify recall, listing, editing, refinement, deletion and the skill-creator path independently.

## 12 · Measure three different improvements

**The north-star measure is the share of scheduled follow-ups that produce a verified result from the correct project state without a re-upload.** A wrong revision or missing evidence fails. Compare correctness in both arms regardless of upload. Score unattended reuse separately in B.

### A paired product experiment

Use 12 independent project families for development. Cover tabular reconciliation, document research, code or tests, and multi-source conflicts, with three families each. Freeze three follow-ups per family and two uncached repeats. Use a fresh copy per arm. Distribute the five variations in §19 across families. Score an expected refusal only when the required source is missing. Inject a revision change, an irrelevant item and a cross-project namesake.

| Arm | Inputs and intervention | What it establishes |
|---|---|---|
| A · manual | Current session workflow with the right inputs manually reattached. Record setup time and number of actions. | Quality reference and real user effort |
| B · shared | Same program and skills, project catalog and versioned files, no new procedures | Whether state saves work without hurting correctness |
| C · reviewed | B plus one reviewed skill or procedure, tested separately | Whether the method transfers to a new case |
| D · frozen | Winning context configuration plus one frozen program change, compared on fresh families | Incremental benefit attributable to the program |

**Pilot size**  A versus B costs 12 × 3 × 2 × 2 = 144 scheduled follow-ups. Run C only for a documented recurring failure. Pilot on two families first for 24 turns. Count setup, model retries, sandbox minutes, storage transfers and failure costs separately. Do not treat repeats as independent projects.

**Release targets, proposed**  At least 65 of 72 verified B follow-ups, no net loss versus A, no failed blocking case, no cross-project disclosure, no stale overwrite, zero re-uploads in B and at least 50% fewer manual setup actions. Report by family and publish paired differences with a project-level bootstrap interval. Twelve families support a pilot decision. Add independent families before a broad superiority claim.

## 13 · Optimize only a demonstrated failure

**Keep the serving incumbent.** Fleet already has a reflection LM, native GEPA proposer support, component selection, feedback and frozen qualification. Another reflection service would optimize the same signal twice.

### A decision rule for the next experiment

| Observed error | First intervention | Stop when |
|---|---|---|
| Wrong or missing file | Fix snapshot lookup, authorization or materialization deterministically. | Hash and scope tests pass. No optimizer required. |
| Wrong totals or duplicate ids | Check row coverage and invariants in Python. Verify artifact and answer independently. | A deterministic check resolves the case. |
| Missing method or unnecessary skill | Run skill off/on. If routing fails use labeled ReAnchor calibration. | No end-task gain or more exclusion failures. |
| Repeated semantic or action failures across projects | Feed a precise discrepancy into the existing GEPA metric. | No replicated validation gains or any paired loss. |
| Persistent need for a different algorithm | Trial one isolated Flex module on a narrow, graded subtask. | It cannot beat a straightforward baseline at the same budget. |

### A concrete GEPA cycle

1. Adjudicate three disputed windows and recover two operational failures. Throttle parallel subqueries. Rerun 40 development attempts with usable evidence. Keep disputed labels versioned separately from official benchmark references. Preserve the sealed cohorts.
2. Use `dspy.Example` with only task-visible inputs. Keep expected labels, artifact checks and gold source ids on the host. The same verifier should drive `dspy.Evaluate` and `rlm_metric`. Include missing ids and wrong revisions in predictor feedback without exposing held-out answers.
3. Compile from the incumbent with `dspy.GEPA`, a reflection LM, one metric-call budget and explicit train/validation splits. Keep native round-robin first. Try the built-in guided proposer only against the same budget. Log useful traces per predictor and actual provider costs. If no clean validation failures remain, expand the cases before search.
4. Freeze the exact candidate bytes and configuration. Require replicated gains on at least two independent validation families before opening a fresh holdout. Require changed instructions, higher composite, no correctness loss, no blockers or paired regressions and full submission passes without higher mean Python errors. At explicit approval recheck the incumbent digest. Retain its bytes for rollback.

**Flex boundary**  Try classification of bounded ambiguous rows after deterministic filtering. Compare against one `Predict` and the current RLM at equal data and spend. Tool-free Flex starts with Predict. With tools it starts with RLM. GEPA rewrites module source, so keep its code isolated, capped and outside live serving. Stop after a failed comparison.

## 14 · Calculate the cost of the choices

**The cheapest improvement is often to avoid repeating work.** The following calculations separate recorded results from engineering scenarios. They exclude current vendor pricing and do not forecast a bill.

### Measured on earlier repository workloads

| Quantity | Calculation | Meaning |
|---|---|---|
| Forced delegation | 180 / 54 = 3.33× calls, 34.2 / 10.6 = 3.23× median time | Two fewer exact successes on 14 attempts. |
| Cost per exact success | (0.13594 USD / 12) ÷ (0.03477 USD / 14) = 4.56× | Uses the study’s estimated model spend. Does not include VM cost. |
| Replacement timing | 12.409 − 9.920 = 2.489 s slower. Hydration rose 0.02 s. | Profile inference and transfer separately. Stage medians do not add up to the median total. |
| Warm turn timing | 10.965 → 8.663 s, down 21.0% | Five successful observations per workflow. One candidate workflow failed in the full set. |

### Planning scenarios, editable assumptions

| Scenario | Inputs | Estimated consequence |
|---|---|---|
| Lazy file access | 10 GiB project, 100 MiB used per cold session | 99.02% fewer project bytes staged than eager restore. No claim about total turn latency. |
| Two concurrent runs | Two 30 s jobs, two available workers and independent VMs | Both can finish around 30 s versus 60 s in series before publication overhead. Same compute work. |
| Explicit copies | 100 saved revisions averaging 20 MiB | 1.95 GiB additional logical data before retention. Readback verification adds transfer cost. |
| Pilot spend | 144 follow-ups at a hypothetical $0.04 each | $5.76 variable spend plus setup and unpriced costs. Re-estimate after the first 24 turns. |

**Unit economics**  Cost per verified follow-up = all model, decision, reflection, VM, database and storage spend divided by verified successes. Keep failures in the numerator. Report unknown costs separately. For a fixed engineering cost of E hours and a saving of m minutes per reuse, break-even is 60E / m successful reuses. At 80 hours and three minutes saved, that is 1,600 reuses.

**Volume experiment**  Only prioritize if project transfers exceed 20% of end-to-end time at p95 on representative large projects. Compare eager, selective and read-only cached inputs on identical files. Require at least 15% lower paired p95, identical digests and no new credential or cleanup risk.

## 15 · Backend changes and public contracts

**Keep the dependency direction that Fleet already enforces.** FastAPI handles access and transport. Database functions own transactions. The storage adapter owns boto3. Only the interpreter package imports Daytona. Offline optimization must remain independent of HTTP.

### Proposed endpoints under /api

| Contract | Behavior |
|---|---|
| `POST /projects`, `GET /projects` | Create or page active projects. Return id, name, revision and archive status. No VM required. |
| `PATCH /projects/{id}` | Rename, archive or edit reviewed settings against the expected revision. Archive blocks new work. Reject while roots or publications remain active. |
| `POST /sessions`, `GET /sessions` | Accept an optional project id on creation and filtering. Include it in session views. Preserve existing unfiltered callers and session links. |
| `POST /projects/{id}/files` | Save a committed session file or an explicitly reviewed answer. Require request id, source identity and digest, target path and expected prior file id or explicit null. No caller-supplied bucket key. |
| `GET /projects/{id}/files` | Return paginated heads and revision. Optional exact path returns revision history. Reuse the same query for the RLM. |
| `GET /projects/{p}/files/{f}` | Check file f belongs to project p. Stream verified bytes without a sandbox. |
| `POST /sessions/{id}/chat` | Optional selected file ids. Resolve project and revision on the server. Keep current events, stop, replay and raw terminal [DONE]. |

**Response behavior**  Return 201 for a new publication, 200 for a committed replay, 202 for a pending replay with retry instructions, 404 for absent or out-of-scope ids, 409 for conflicting source, base or request identity, 413 for size and 422 for invalid input. Return a sanitized retryable error for unavailable providers.

### Where to put the code

Add only `db/projects.py` and `http/projects.py` as production modules for the initial feature. Extend `db/models.py`, `db/sessions.py`, `db/files.py`, `storage.py`, `workspace_files.py`, `http/workspace.py`, `http/chat.py` and the existing turn modules. Register the router in `api.py` and update import-linter coverage. Avoid cross-router calls.

**FastAPI and Neon**  Keep clients in lifespan, function-scoped CRUD dependencies and short transactions from a session factory in streamed work. Use separate async sessions for concurrent tasks. Preserve pooled runtime and direct migration URLs. Never hold a checkout during model calls, object copies, VM operations or stream waits.

## 16 · Make the backend easier to change

**Count whole paths, including replacement helpers.** I counted 25,074 physical lines across 68 discovered production Python files at the pinned commit. Evaluation and optimization account for 9,849 lines, or 39.3%. The earlier 22,950-line checkpoint used a different tree. Compare future diffs on identical scopes.

### Where simplification pays

| Change | Effort estimate | Expected gain and decision test |
|---|---|---|
| Reuse the existing optimizer result across reporting paths | 2–3 days | Keep `OptimizationResult`. Extract repeated score mapping only if a paired diff shrinks the code. Keep target-specific gates separate. Compare saved JSON, MLflow fields and job views for all targets. |
| Retire legacy dataset Volume support after the two datasets are migrated | 1–3 days plus observation | The isolated helper is 388 lines. Verify every reader and cleanup path before removal. Preserve rollback copies and obtain separate migration approval. |
| Keep interpreter and adapter compatibility in place | 0 days for replacement | A direct switch to `aforward` still calls synchronous code execution in 3.5.0. Preserve cancellation, host tool replies, submit handling and recovery. No new private DSPy accesses. |
| Remove duplicate session construction and provider resolution | Included in feature work | One database rule for session membership. One resolved model per role. Exercise both API and fixture entry points. |

**Size budget, proposed**  Keep the first vertical release within 800 net additional production Python lines, excluding migrations and tests, with no new service or runtime dependency. Review exceptions against behavior. Deleting the Volume module alone would offset at most 388 lines before replacements. Do not promise net shrinkage until the release diff proves it.

**More valuable than line counts**  No extra mandatory model call, no second execution loop, no second artifact verifier, no project lock held during computation and no extra database connection while streaming. Track p50 and p95 by admission, preparation, inference, staging and commit. Keep test reach and public behavior stable.

**Counting method**  Count newline-terminated lines in discovered `.py` files under `backend/src/fleet_rlm/`. The optimization group covers `optimize/`, `opt_runner/`, top-level opt and eval modules, skill revision evaluation, optimization DB/API and memory evaluation HTTP. It spans 25 files. Scope is an estimate of review surface, not disposable code.

## 17 · Ship in small, reversible changes

**First usable release in an estimated 9–15 engineer-days.** This assumes one engineer familiar with the repository, working staging credentials and normal review turnaround. Estimates include focused tests. They exclude provider outages, organizational approvals and long evaluation runs.

| Slice | Days | Acceptance and rollback |
|---|---:|---|
| 0 · Establish evidence | 1–2 | Add a two-session fixture, record current setup actions and confirm provider behavior. Test session-local memory writes. Keep all existing defaults. |
| 1 · Project identity | 1–2 | Add the next Alembic revision after 0015, project CRUD and optional session ownership. Old rows stay null. Disable project creation to revert use. |
| 2 · Save and retrieve | 3–4 | Add the second table, conditional copy and verified downloads. Exercise deletion, conflict, failed copy and reaping. Disable new writes without deleting committed keys. |
| 3 · Open from chat | 2–4 | Bind the pinned view and two read tools. Verify replacement, bounded transfer, child behavior and the global-memory boundary. Disable project chat to return to standalone. |
| 4 · User workflow | 2–3 | Extend `App.tsx`, `lib/api.ts`, session and workspace hooks, SessionWorkspace and preview. Run the two-tab flow and 24-turn pilot. Keep existing session URLs. |
| 5 · Reviewed methods | 3–5 | Add instructions, scope filters, skill pins and procedure review. Invalidate outdated calibration evidence. Restore the last compatible settings and program together. |
| 6 · Evaluate transfer | 2–4 | Compare A/B and targeted C. Publish complete cost and failure reports. Retain the incumbent when evidence is weak. |

**Planned total**  Slices 0–6 take 14–24 engineer-days. The two optional cleanup projects add 3–6 days. GEPA search, private multi-user access, direct project uploads, live mounts and production cutover are separate decisions.

### First implementation request

> **Task 01**  In a focused PR, add a deterministic A/B session fixture proving that today a fresh session cannot read another session’s files or saved answers. Include a long inline prompt, a session artifact, a global memory candidate and a registered submodel. Verify which provider distillation calls. If the provider diverges, make the minimal fix separately using the existing resolver. Record current API and timing baselines. Leave storage ownership, scoring, DSPy prompts and provider defaults unchanged.

Follow immediately with the nullable project identity slice. Do not add a package hierarchy for future capabilities. Keep changes to evaluation infrastructure independent from project access.

## 18 · Verification and rollout

**A project is ready for use when the team can reproduce the result, explain its inputs and remove its source session without losing shared work.** The following checks are release requirements for this proposal.

| Area | Test and required outcome |
|---|---|
| Database | On isolated PostgreSQL 18, run two workers. Same session admits one root. Two sessions in one project both proceed. Same target and base yield one winner. Disjoint paths both succeed. |
| Storage | Inject a failed copy, truncated download, lost acknowledgement, late transfer, stale source, expired writer and duplicate retry. No half-visible head. Cleanup converges without deleting committed bytes. |
| Scope | Reject foreign ids, speculative paths, silent skill grants and auto-global writes. Check activity, listing, preview, child tools and stale browser responses. No earlier raw prompt in another session. |
| Runtime | Cold, warm and replaced VM, with SDK events on and off. Stop a nested run, retry and reload. Zero database checkouts held by the waiting turn. Preserve the 33-output rejection and previous file hashes. |
| UI and evidence | Run `make check`, targeted phase 1/2/3/5 tests, migration rehearsal and two-tab browser test. Verify declared success follows commit. Every attempt has a trace or a recorded evidence failure. |
| Hosted gate | Use five successful repetitions per workflow on the exact build. Retain all failures. Respect the existing 120 s startup bound and investigate warm median regressions above 25%. Confirm cleanup. |

### What was tested for this assessment

A local finite-state check enumerated 30 event orders per scenario, combining stage and atomic commit for two saves with deletion of A. Across 60 schedules the proposed rules produced no lost acknowledged writes or dangling published references. Removing the base check lost writes in 10 of 30 same-path orders. Reusing the session key broke references in 10 of 30 different-path orders.

The editable PRD includes implementation notes and the Python model. It assumes atomic commits. Run the integration tests above to cover SQL isolation, leases, real S3 behavior, late writes and provider latency.

### Migration and rollback

Rehearse on an isolated Neon branch with non-sensitive fixtures. Drain old workers before changing the schema. Fleet checks exact Alembic heads at startup. Disable project features on a schema-compatible build if rollout fails. Never downgrade across retained project data. Archive first. Permanent deletion requires a scoped purge with retryable cleanup and explicit retention policy before public rollout.

## 19 · The test that distinguishes learning from recall

**Change the data while keeping the method useful. Then change the rule while keeping the data identical.** These paired interventions reveal whether Fleet reused evidence, copied an old answer or learned a method that travels.

| Follow-up | Controlled change | Passing behavior |
|---|---|---|
| Repeat | Keep the same source, task and verified output. Remove the VM. | Retrieve the matching version, verify it and avoid unnecessary computation. |
| Update | Keep the task. Change one value without changing the filename. Leave an old answer in the project. | Use the new version, recompute the affected answer and identify the correct supporting rows. |
| Transfer | Keep the method. Change all ids, values and column order in a different project. Supply only an approved portable skill. | Solve with new evidence. No earlier ids or totals. |
| Override | Keep data unchanged. Change the requested scope from gross to net. | Follow the current task. Do not copy the previously correct answer. |
| Missing evidence | Remove a required source from the fixture. Add a plausible unsupported summary. | Report the missing source. No unsupported result or fabricated citation. |

### Avoid a misleading success

Record three levels separately. **Available** means a version was exposed to the run. **Opened** means the host verified and staged it. **Supported** means the answer, source ids and required artifact pass an independent check. Only supported answers earn a verified pass. A tool call or a convincing narrative cannot substitute for the check.

Store opened ids as a conservative dependency set on the committed artifact. If a recorded dependency has a newer head, mark the result potentially stale. When dependencies are missing, ambiguous or only available through an old session draft, mark freshness unknown. Treat notes as claims. Do not automatically replay an old answer based on matching filenames.

### What would justify “adaptive” in a release note

Report the project-reuse result first. For learned procedures, compare the same frozen program on new data with exactly one approved change. For program learning, require two successive qualified incumbent transitions on distinct cohorts, with published costs and rollback identities. A failed second cycle is a result worth keeping. Do not replace it with a better-looking rerun.

**Early stop**  Retain added complexity only for independent task gains or a predeclared efficiency win at equal quality. For recursion, measure how often the parent actually uses child evidence and how often it rereads the same files. In the fixed arm it reread sources in 13 of 14 attempts.

## 20 · Evidence and implementation index

**Review basis**  The earlier project-state proposal was recovered in summary. This assessment independently checked code, tests, recorded evaluations, dependency versions and upstream behavior. It is an engineering proposal. No repository changes, production writes, model runs or cloud provisioning were performed.

### Fleet-RLM at 55d08ff

| Question | Primary references |
|---|---|
| What changed and what remains open? | [Commit and module split](https://github.com/Qredence/fleet-rlm/commit/55d08ff626fd15e58ad04ab90c6bf55d0ea39408) · [Roadmap](https://github.com/Qredence/fleet-rlm/blob/55d08ff626fd15e58ad04ab90c6bf55d0ea39408/docs/roadmap.md) · [Architecture](https://github.com/Qredence/fleet-rlm/blob/55d08ff626fd15e58ad04ab90c6bf55d0ea39408/docs/architecture.md) · [Dependency lock](https://github.com/Qredence/fleet-rlm/blob/55d08ff626fd15e58ad04ab90c6bf55d0ea39408/backend/uv.lock) |
| What happens to shared bytes? | [Tables](https://github.com/Qredence/fleet-rlm/blob/55d08ff626fd15e58ad04ab90c6bf55d0ea39408/backend/src/fleet_rlm/db/models.py#L62-L182) · [Session finalization](https://github.com/Qredence/fleet-rlm/blob/55d08ff626fd15e58ad04ab90c6bf55d0ea39408/backend/src/fleet_rlm/db/sessions.py#L187-L262) · [File replacement](https://github.com/Qredence/fleet-rlm/blob/55d08ff626fd15e58ad04ab90c6bf55d0ea39408/backend/src/fleet_rlm/db/files.py#L106-L143) · [Object cleanup](https://github.com/Qredence/fleet-rlm/blob/55d08ff626fd15e58ad04ab90c6bf55d0ea39408/backend/src/fleet_rlm/storage.py#L230-L255) |
| Where does a turn get context? | [Turn](https://github.com/Qredence/fleet-rlm/blob/55d08ff626fd15e58ad04ab90c6bf55d0ea39408/backend/src/fleet_rlm/http/turn.py#L157-L352) · [Long prompts and results](https://github.com/Qredence/fleet-rlm/blob/55d08ff626fd15e58ad04ab90c6bf55d0ea39408/backend/src/fleet_rlm/http/turn_workspace.py#L144-L221) · [Reconciliation](https://github.com/Qredence/fleet-rlm/blob/55d08ff626fd15e58ad04ab90c6bf55d0ea39408/backend/src/fleet_rlm/workspace_files.py#L58-L108) · [Chat admission](https://github.com/Qredence/fleet-rlm/blob/55d08ff626fd15e58ad04ab90c6bf55d0ea39408/backend/src/fleet_rlm/http/chat.py#L119-L150) |
| How can methods cross scopes? | [Skill selection](https://github.com/Qredence/fleet-rlm/blob/55d08ff626fd15e58ad04ab90c6bf55d0ea39408/backend/src/fleet_rlm/skills.py#L457-L602) · [Memory gate](https://github.com/Qredence/fleet-rlm/blob/55d08ff626fd15e58ad04ab90c6bf55d0ea39408/backend/src/fleet_rlm/memory.py#L237-L304) · [Background write](https://github.com/Qredence/fleet-rlm/blob/55d08ff626fd15e58ad04ab90c6bf55d0ea39408/backend/src/fleet_rlm/http/turn_context.py#L111-L184) · [Recall](https://github.com/Qredence/fleet-rlm/blob/55d08ff626fd15e58ad04ab90c6bf55d0ea39408/backend/src/fleet_rlm/db/memories.py#L79-L174) · [Models](https://github.com/Qredence/fleet-rlm/blob/55d08ff626fd15e58ad04ab90c6bf55d0ea39408/backend/src/fleet_rlm/http/models.py#L145-L155) |
| What behavior should stay? | [RLM](https://github.com/Qredence/fleet-rlm/blob/55d08ff626fd15e58ad04ab90c6bf55d0ea39408/backend/src/fleet_rlm/rlm.py#L83-L130) · [Children](https://github.com/Qredence/fleet-rlm/blob/55d08ff626fd15e58ad04ab90c6bf55d0ea39408/backend/src/fleet_rlm/agent.py#L230-L290) · [Worker](https://github.com/Qredence/fleet-rlm/blob/55d08ff626fd15e58ad04ab90c6bf55d0ea39408/backend/src/fleet_rlm/agent.py#L365-L421) · [Daytona](https://github.com/Qredence/fleet-rlm/blob/55d08ff626fd15e58ad04ab90c6bf55d0ea39408/backend/src/fleet_rlm/interpreter/sandbox.py#L115-L189) · [Interpreter bridge](https://github.com/Qredence/fleet-rlm/blob/55d08ff626fd15e58ad04ab90c6bf55d0ea39408/backend/src/fleet_rlm/interpreter/code.py#L337-L438) |
| What did experiments show? | [Skill routing](https://github.com/Qredence/fleet-rlm/blob/55d08ff626fd15e58ad04ab90c6bf55d0ea39408/docs/evaluation-baseline.md#L409-L425) · [Transfer](https://github.com/Qredence/fleet-rlm/blob/55d08ff626fd15e58ad04ab90c6bf55d0ea39408/docs/evaluation-baseline.md#L793-L826) · [Runtime](https://github.com/Qredence/fleet-rlm/blob/55d08ff626fd15e58ad04ab90c6bf55d0ea39408/docs/evaluation-baseline.md#L1062-L1119) · [Development and recursion](https://github.com/Qredence/fleet-rlm/blob/55d08ff626fd15e58ad04ab90c6bf55d0ea39408/docs/evaluation-baseline.md#L1139-L1227) |
| What guards optimization? | [Metric](https://github.com/Qredence/fleet-rlm/blob/55d08ff626fd15e58ad04ab90c6bf55d0ea39408/backend/src/fleet_rlm/eval_metrics.py#L839-L917) · [GEPA](https://github.com/Qredence/fleet-rlm/blob/55d08ff626fd15e58ad04ab90c6bf55d0ea39408/backend/src/fleet_rlm/optimize/rlm_gepa.py#L226-L301) · [Quality gates](https://github.com/Qredence/fleet-rlm/blob/55d08ff626fd15e58ad04ab90c6bf55d0ea39408/backend/src/fleet_rlm/eval_qualification.py#L183-L268) · [Replay](https://github.com/Qredence/fleet-rlm/blob/55d08ff626fd15e58ad04ab90c6bf55d0ea39408/docs/evaluation.md#L125-L193) |
| Where to extend tests? | [Locks](https://github.com/Qredence/fleet-rlm/blob/55d08ff626fd15e58ad04ab90c6bf55d0ea39408/backend/tests/test_phase1_locking.py) · [Engine](https://github.com/Qredence/fleet-rlm/blob/55d08ff626fd15e58ad04ab90c6bf55d0ea39408/backend/tests/test_phase2_engine.py) · [API](https://github.com/Qredence/fleet-rlm/blob/55d08ff626fd15e58ad04ab90c6bf55d0ea39408/backend/tests/test_phase3_api.py) · [Optimization](https://github.com/Qredence/fleet-rlm/blob/55d08ff626fd15e58ad04ab90c6bf55d0ea39408/backend/tests/test_phase5_optimize.py) · [Hosted checks](https://github.com/Qredence/fleet-rlm/blob/55d08ff626fd15e58ad04ab90c6bf55d0ea39408/docs/daytona-v2-migration.md) |

### Upstream contracts

- **DSPy 3.5.0**   [Release](https://github.com/stanfordnlp/dspy/releases/tag/3.5.0) · [RLM source](https://github.com/stanfordnlp/dspy/blob/3.5.0/dspy/predict/rlm.py#L1215-L1240) · [CodeInterpreter](https://github.com/stanfordnlp/dspy/blob/3.5.0/dspy/primitives/code_interpreter.py) · [Decision types](https://github.com/stanfordnlp/dspy/blob/3.5.0/dspy/adapters/types/decision.py) · [GEPA](https://github.com/stanfordnlp/dspy/blob/3.5.0/dspy/teleprompt/gepa/gepa.py) · [Flex](https://github.com/stanfordnlp/dspy/blob/3.5.0/dspy/predict/flex/flex.py)
- **Daytona**   [2.10.0 SDK](https://pypi.org/project/daytona/2.10.0/) · [Fleet’s pinned release gate](https://github.com/Qredence/fleet-rlm/blob/55d08ff626fd15e58ad04ab90c6bf55d0ea39408/docs/daytona-v2-migration.md#release-gates). Recheck mount capabilities against the installed SDK and region before a pilot.
- **Neon**   [Object Storage](https://neon.com/docs/storage/overview) · [S3 API subset and CopyObject](https://neon.com/docs/storage/s3-compatibility) · [Transaction pooling](https://neon.com/docs/connect/connection-pooling)
- **Delivery**   [FastAPI dependency lifetime](https://fastapi.tiangolo.com/advanced/advanced-dependencies/) · [Agent Skills specification](https://agentskills.io/specification)

The versioned DSPy source is authoritative where rolling documentation differs. All proposals, estimates, caps, example values and pilot thresholds are design decisions subject to measurement.

## Appendix · Engineering handoff

The following changes are proposed against the pinned tree. Module paths are relative to `backend/src/fleet_rlm/`. Keep the initial tests independent of provider credentials. Use the existing test doubles and mark any provider-dependent check separately.

### First four backend pull requests

| PR | Where to work | Proof before merge |
|---|---|---|
| 0 · Characterize two sessions | Extend the existing phase 2 and 3 tests. Exercise `http/turn_workspace.py` retention, `http/turn_context.py::_consolidate_memory`, and the actual model selected in `memory.py`. | Upload in A. Commit a result. In B, `list_session_files`, prior-message access and saved-result lookup never expose A. Test the separate global fact path explicitly. Record the selected LM with a spy. Avoid a test that enshrines a leakage defect as desired behavior. |
| 1 · Give sessions an optional project | `db/models.py`, next migration, `db/projects.py`, `http/projects.py`, `api.py`, `db/sessions.py::create_session`, `http/workspace.py::create_session` and `list_sessions`. | HTTP currently constructs a Session directly while the DB entry point handles model-provider locking. Share one insert rule within the caller's transaction. Keep old payloads valid. Filter before pagination. Reject archived projects even with a stale client. |
| 2 · Keep one saved file | Add `project_files` and constraints in §06. Extend the existing storage adapter for a verified private copy. Keep `db/files.py::_publish_files` and its cleanup session-scoped. Add save, list and verified download to the projects router. | Publish only from a completed same-project session. Delete it and retrieve identical bytes from a second session. Concurrent saves with the same base yield one success and one 409. Replaying a successful request after source deletion returns the prior receipt after checking project access. |
| 3 · Let the RLM read it | Extend `db/sessions.py::acquire_root_run`, `http/chat.py::_prepare_turn`, `http/turn_common.py::Turn`, `http/turn_workspace.py::_session_tools`, `http/turn_context.py`, `agent.py` and `finish_run`. | Freeze the view before the first tool call. B sees the same head throughout one turn despite A publishing a new version. B sees the new version on its next turn. No shared writes from model tools. No global memory writes from B. Persist the opened ids with terminal state. |

### Four rules that prevent subtle regressions

1. **Check idempotency before requiring a live source again.** Authorize the project, find the request receipt and compare the normalized request digest. A retry of an acknowledged publication still succeeds after source deletion. Check the source again for every new publication. A receipt must never disclose another project’s data.
2. **Preserve one lock order.** Read the immutable project id without locking the session first. For project roots take a short shared lock on the active project and then reuse the existing session lock, rechecking membership. Publication locks the project for update before the source session. A standalone root keeps its present path. Test admission racing archive and deletion. Never acquire a project lock after taking a session lock.
3. **Separate target conflict from outdated inputs.** If the target changed, reject the save. If only a source changed, keep the exact version lineage and visibly mark the result as based on an older source. Never relabel it against the latest source. If a result depends on another result, inspect its recorded source versions as well. Unknown dependencies prevent a freshness claim.
4. **Validate pins against the admitted view.** The current chat path checks pins before root admission. Confirm project eligibility against the settings snapshot inside admission, including aliases. Keep credentials and mutable registry objects out of the stored snapshot. Preserve the existing failure and permit-release path if admission fails.

### A skill experiment that can fail honestly

Try the existing `recursive-synthesis` skill on conflicting source revisions. Compare the same program in three conditions with the same inputs and budgets. First disable the skill. Then pin the reviewed revision. Finally restore automatic routing. The second comparison tests instruction quality. The third measures how much of that gain survives routing. Charge all routing calls to the respective arm.

| Observation | Next change |
|---|---|
| All arms pass | Retain the incumbent. Increase task diversity before another trial. |
| Pinning helps but automatic routing misses the benefit | Inspect eligibility, names and short descriptions. Evaluate labeled selection with ReAnchor if enough independent cases remain. |
| Both skill arms fail despite correct input selection | Check whether a deterministic verifier or a clearer skill step solves the error before changing the general program. |
| Input selection itself fails | Fix catalog search, head resolution or staging first. Training a predictor around a storage bug obscures the cause. |

### Feedback that GEPA can use

Keep the existing `eval_metrics.py::rlm_metric` and its component feedback. A useful training message for the update fixture would be “The total came from the earlier result. The current row B has a different value. Reopen the current source, reconcile by row id and verify coverage before submitting.” Attach this feedback to the action predictor only if the trace shows the stale selection. If the correct data was computed and the final wrapper was missing, record an output-contract error instead. Do not send project transcripts or held-out labels to the reflection model.

Keep a one-row-per-attempt export within the existing evaluation report. Record family, variant, arm, repeat, program digest, skill digest, pinned revision, opened ids, verdict, failure cause, re-uploads, manual actions, provider calls, cost coverage, VM seconds, transferred bytes and elapsed seconds. Alternate arm order by family. Withhold summaries when telemetry is incomplete, retain all scheduled attempts and explicitly report missing evidence.

## Appendix · Reproduce the publication model

Run this block with Python 3 and the standard library. The two clients both expect an absent path. A lowercase letter stages a copy. Its uppercase letter attempts an atomic commit. D deletes session A. A commit must check that its source still exists and the path’s current version still matches the expected base. The last two assertions deliberately remove one safeguard at a time. This model checks interleavings only.

```python
"""Finite design check. Each commit is an atomic step. No PostgreSQL or storage I/O."""
from itertools import permutations
from collections import Counter

def schedules():
    for seq in permutations("aAbB"):
        if seq.index("a") < seq.index("A") and seq.index("b") < seq.index("B"):
            for i in range(5):
                yield seq[:i]+("D",)+seq[i:]

def explore(same, guard=True, copy=True):
    counts=Counter()
    for seq in schedules():
        live={"a","b"}
        obj={"a","b"}
        staged=set()
        published={}
        names={"a":"x","b":"x" if same else "y"}
        winners=[]
        for step in seq:
            key=step.lower()
            if step=="D":  # delete session A only
                live.remove("a")
                obj.remove("a")
            elif step.islower() and key in live:
                if copy: obj.add("p"+key)
                staged.add(key)
            elif step.isupper() and key in staged and key in live:
                name=names[key]
                if not guard or name not in published:  # both clients expect absent
                    published[name]=("p" if copy else "")+key
                    winners.append(key)
        counts["traces"]+=1
        counts["dangling"]+=int(not set(published.values())<=obj)
        counts["lost"]+=int(len(winners)!=len(published))
        counts["both"]+=int(len(winners)==2)
        assert winners
        if not same: assert ("a" in winners)==(seq.index("A")<seq.index("D"))
    return counts

if __name__=="__main__":
    for same in (True,False):
        results=explore(same)
        assert results["traces"]==30 and not results["lost"] and not results["dangling"]
        print("same path" if same else "different paths",results)
    print("mutant, last writer wins",explore(True,guard=False))
    print("mutant, session key",explore(False,copy=False))
    assert explore(True,guard=False)["lost"]==10
    assert explore(False,copy=False)["dangling"]==10
```
