# Fleet-RLM architecture

## HTTP application

One installation serves one owner. Use loopback locally or HTTPS and bearer protection for private hosting. Model and sandbox credentials belong to the installation. Start with a fresh database. The former multi-user revisions 0033 and 0034 are outside this migration chain. Never point the single-owner server at a multi-user database.

The [application entry point](../backend/src/fleet_rlm/api.py) assembles routers, starts the runtime, and serves health probes and the built web app from one address. API routes win over the app's files, and unknown paths return 404. The [HTTP package](../backend/src/fleet_rlm/http/) owns request access and has one router per resource: sessions, files, memories, Skills, projects, settings, providers, optimization and chat. The workspace bearer check runs before request bodies are read. Provider administration uses the separate administrator bearer.

The [runtime](../backend/src/fleet_rlm/runtime.py) holds the clients and shared state built at startup. [HTTP access](../backend/src/fleet_rlm/http/access.py) checks bearers and direct local requests. [HTTP dependencies](../backend/src/fleet_rlm/http/dependencies.py) give routes the runtime, a database session and shared validation. [Model resolution](../backend/src/fleet_rlm/http/models.py) belongs to the request layer. Routers remain independent. [Session cleanup](../backend/src/fleet_rlm/session_cleanup.py) serves the API and the operator commands.

## Project storage

The [projects API](../backend/src/fleet_rlm/http/projects.py) shares the workspace bearer. Every session belongs to one project from creation (there are no standalone threads). Projects separate context inside a trusted workspace. Project chat is available in every workspace. The UI calls sessions threads and retains the existing session URLs.

In the app, a project is one sidebar row that opens its [page](../frontend/src/pages/ProjectPage.tsx). Threads and Context are the main views. The browser publishes uploads as sources, prompts before replacing an existing path and keeps undeclared drafts in the thread. A successful project turn shares its declared, new artifacts in the same transaction that saves the answer. Each source thread and path has its own project result. A result that a person has edited is kept, and the new file stays in the thread for review. A project task can start with no files selected. Session responses carry `last_run_status`, the latest root turn's status, so the Threads list can group threads that work or need attention.

Every stored file has one row in `objects` with its key, SHA-256, size and searchable text. Thread files and project versions point at that row, so saving to a project copies no bytes. A write records the object, uploads and reads back the bytes, then points a file at it in one transaction. The [catalog](../backend/src/fleet_rlm/db/projects.py) locks the project before the session, checks the source and the path's current version, and assigns the revision. [Cleanup](../backend/src/fleet_rlm/session_cleanup.py) deletes objects that nothing has used for an hour. It runs at startup, after each completed turn and after a thread is deleted. Deleting a thread keeps the files its project uses. Missing dependency IDs mean inputs are unknown. See [publication and recovery](runbooks/operating-fleet-rlm.md#test-project-publication).

A project root can search file heads at its pinned revision, approved knowledge and completed sibling conversations. Search returns 20 leads at a time. It indexes long text in overlapping chunks of 65,536 characters, because one Postgres text search vector cannot hold a whole long turn, and matches the query against each item as a whole. Conversation excerpts are limited to 4,000 characters and link to the source turn. File opens verify the original bytes and record lineage. Opening another thread's own file leaves the result's lineage unknown, because that file is no project version. The run records the run and file it came from, and `read_thread` lists them as `opened_files`. Selected versions are staged before Skill routing. The turn limit is 32 files and 256 MiB. A message can also name up to 8 of the project's other threads in `selected_project_thread_ids`. `files_manifest` lists each one's latest eight finished exchanges, and the root reads them with `open_project_excerpt`.

The root can also call `list_project_threads`, `read_thread` and `open_run_file`. These read completed sibling runs and their visible computational steps. The publication transaction retains every file of the thread, as the completed run left it, by object key. Replacing a path leaves its old bytes available while the source run exists. Deleting the thread releases those references.

Alongside local files and selected inputs, the root sees up to five most recently updated sources at the pinned revision in `files_manifest`. Each preview carries `project_path`, `file_id`, `revision` and `freshness`. A staged version appears only once. Previews add no dependencies and child runs omit them. The full catalog remains available in path order.

Recompute prepares an editable request and removes any selected version of the target path. Users can reattach it for comparison. Replacing an active Skill draft requires confirmation.

The RLM catalog and search tools return `items`, `revision` and `next_cursor`. A root turn retains at most 32 discovery pages and excerpts. It rechecks sibling visibility before reuse and skips caching pages with memory hits. Reopening a file verifies the staged bytes again before returning the path. Activity records each invocation separately. Sources draws from completed file and excerpt opens and supplied knowledge. Search matches alone never become citations. Project ownership survives removal of the originating thread.

Installed Skills are validated SKILL.md documents from a thread artifact, kept in one table. Installing via `POST /api/skills` defaults to `scope: "project"` (resolving only in that project) and supports explicit `scope: "global"` promotion (resolving across every project, with `DELETE /api/skills/{name}` removing unreferenced global rows). Project policy can restrict the catalog and supply default pins. Standalone DSPy predictors still handle Skill selection and memory decisions. Search is a tool of the native RLM.

## Chat and workspace

The [React chat hook](../frontend/src/hooks/use-session-chat.ts) posts through DefaultChatTransport. The [chat router](../backend/src/fleet_rlm/http/chat.py) admits one root per session and sends AI SDK frames followed by raw `[DONE]`. The browser posts to `/api/sessions/{id}/chat`. The app holds the worker until completion or an explicit Stop, so a disconnect only detaches the viewer. On reload, the client finds the run at `/runs/active` and subscribes to `/runs/{run_id}/stream` for its snapshot and later events. A slow viewer skips progress updates, and one that falls 256 frames behind is disconnected. The client follows the run again after a dropped connection. Stop posts to `/runs/{run_id}/cancel`. This requires a single serving process that stays alive.

1. [TurnExecution](../backend/src/fleet_rlm/turn/runner.py) prepares workspace files and history, selects skills and retrieves memories. [Model selection](../backend/src/fleet_rlm/http/models.py) resolves chat, sub-LLM, and TypeSafe Jev decision models. Every choice (from settings, a thread or a saved provider) becomes a `RoleModelConfig` in [llm/resolution.py](../backend/src/fleet_rlm/llm/resolution.py), and `role_lm` in the [LM factory](../backend/src/fleet_rlm/llm/factory.py) is the only function that builds a DSPy model from one; chats and optimizer workers share both. Gateway routes come from the [Neon AI Gateway compiler](../backend/src/fleet_rlm/llm/gateway.py) (which registers three public DSPy 3.5.1 `dspy.lm15` Bearer-auth providers — `neon-anthropic`, `neon-responses`, and `neon-chat` — for `/anthropic/v1/messages`, `/openai/v1/responses`, and `/v1/chat/completions`, and routes `/typesafe/v1/systemone` through DSPy's built-in `typesafe` provider).
2. The [agent](../backend/src/fleet_rlm/agent.py) runs the [native DSPy program](../backend/src/fleet_rlm/rlm/program.py) on a dedicated worker. Nested `dspy.RLM(...)` sub-agents each get a fresh Daytona interpreter bounded by `rlm_max_depth`. [Tool bindings](../backend/src/fleet_rlm/tools.py) enforce root-only access for session/project tools and report web calls. Only the root can read prior messages and saved results.
3. The [stream mapper](../backend/src/fleet_rlm/ui_stream.py) maintains replayable snapshots. The turn stages artifacts and buffers terminal frames until Postgres confirms publication. A rejected publication discards the uncommitted answer. With `FLEET_AUTOMATIC_MEMORY=true`, a successful turn schedules [memory consolidation](../backend/src/fleet_rlm/memory.py).

Within a turn, every step sees all earlier steps. DSPy keeps the run's history, cuts each output to `rlm_max_output_chars` and stops after `rlm_max_iters` steps. Python variables stay in the same interpreter. `history_max_turns` and `history_max_chars` limit only the earlier conversation turns that a request and skill routing include.

Each task starts with an empty run history. Earlier exchanges come from completed roots, and browser replay uses run ui_parts. Root-only list_skills and read_skill expose admitted instructions without changing tool permissions. Root finalization commits the answer and artifact references before the client receives a successful completion.

The [skill router](../backend/src/fleet_rlm/skills/route.py) evaluates eligible bundled and installed skills once per turn. Eleven bundled skills ship with Fleet (`chart-visualization`, `data-analysis`, `docx`, `pdf`, `pptx`, `recursive-synthesis`, `report-writing`, `scientific-computing`, `skill-creator`, `web-research`, and `xlsx`), with `pdf` covering both extraction/OCR and assembly and `xlsx` as the sole workbook skill. Its standalone DSPy predictors ask an independent Noul question for each skill using the request, recent completed exchanges, workspace filenames and types, and explicit pins. Project turns also identify the available local discovery tools. Selected project filenames use the existing file budget. The selector performs no catalog query. Skill evaluation rows opt into the same context with `"project": true`. The composer sends the `/name` words in a message as API `pinned_skills`. Those and leading `@skill` tokens are additive. Fleet loads the selected instructions for the turn and records the sources and decision model in Activity. If routing fails or runs out of its budget, Fleet proceeds with the explicit pins.

Bundled skills use progressive disclosure across a strict host/sandbox boundary: each `SKILL.md` keeps instructions compact within the 4,000-character preview budget and may ship helper `scripts/` and `references/` files. Before running the RLM in chat turns or optimizer cases, [workspace file operations](../backend/src/fleet_rlm/workspace_files/) verify digest-matched bundled support files in `/opt/skills/<name>` (fast path) or stage them read-only under `/tmp/fleet-skills/<name>`—never touching `/workspace/files` or `/workspace/artifacts`—and inject a compact `Skill dir:` header into `active_skills`. Host-only `scripts/host_tools.py` (such as `web-research` web tools), `__pycache__`, and dotfiles are never baked into `/opt/skills` or staged into the sandbox, keeping credentials on the host. Installed workspace and project skills remain single-file, data-only `SKILL.md` documents with no staged support files and no host tool execution.

The session messages endpoint returns a chronological array. Supply `limit` to request the newest 1 to 50 root turns and follow the `Link` header to older turns. Supplying an exclusive `before` root ID alone requests up to 25 turns. An unpaged call returns the full transcript.

The [database](../backend/src/fleet_rlm/db/) owns sessions, one run per turn, file manifests, stored objects, memories and workspace settings. Transactions fence publication, deletion and recovery. The [Daytona interpreter](../backend/src/fleet_rlm/interpreter/) owns the VM, cell deadlines and host tool transport. [Workspace file operations](../backend/src/fleet_rlm/workspace_files/) stage inputs, reconcile scratch files and scan generated artifacts. The code that both run inside the sandbox is in [guest/](../backend/src/fleet_rlm/guest/). It uses only the standard library, and the host never imports it. The [host storage adapter](../backend/src/fleet_rlm/storage.py) retains inputs and published artifacts across VM replacement. The manifest identifies the verified bytes belonging to each session. See the [locking](../backend/tests/test_concurrency_db.py), [sandbox](../backend/tests/test_agent.py) and [HTTP tests](../backend/tests/test_chat.py).

**Save as procedure** saves one pending procedure memory per source run. A standalone DSPy gate recommends a recall scope, and the reviewer chooses whether to approve it for the source thread, its project or globally. Fleet selects approved session procedures first and fills remaining slots with project and then global procedures that match the task and any required active skill. Facts default to project scope using the existing approval gate (`MemoryGate` decides `worth_saving` and `action` only) and can be explicitly promoted between `project` and `global` scope by a reviewer (`PATCH /api/memories/{id}` with `approved=true`). Fact recall prioritizes project facts first and fills remaining slots with approved global facts; global facts remain read-only deduplication context during consolidation. Project procedures require review. Each memory row states its kind, its scope and any owning thread or project. Deleting a thread deletes its own session memories and keeps the ones shared with its project or globally. Activity records which memory IDs Fleet supplied to the RLM.

### Execution evidence and publication

[The program builder](../backend/src/fleet_rlm/rlm/program.py) constructs one `dspy.RLM`
from `WorkspaceTask` for serving and evaluation. It supplies Daytona execution
instructions via the active interpreter factory, restores optimized instructions,
refreshes dynamic tool descriptions, and applies missing submission
guidance once. The saved program contains the `generate_action` and `extract`
predictors without per-request tools or bound LMs. Both paths share action and Python error accounting,
completion detection, recursion depth limits, and DSPy's native `max_llm_calls` allowance.
Nested `dspy.RLM(...)` sub-agents run inside the shared workspace with the submodel,
a fresh Daytona interpreter, and depth-0 isolation for session/project tools. Provider
requests and GEPA metric calls have separate limits. Evaluation scopes tools per example
while restoring predictor signatures for GEPA trace matching. Serving owns session history,
cancellation and publication.

The workspace uses DSPy’s `dspy.XMLAdapter(use_native_function_calling=True)`, except that calls
to a DeepSeek 4 model go to `DSMLAdapter` from
[dspy-dsml-adapter](https://github.com/cmpnd-ai/dspy-dsml-adapter), because their replies often
arrive in DeepSeek's own DSML markup whatever format is asked for. The choice is made per call,
by the model called, since sandbox sub-agents run on the sub-model. An unreadable reply is retried
once: as JSON through DSPy’s built-in fallback, or, for DeepSeek 4, in DSML again. The DSML
package imports DSPy internals, so its version is pinned beside DSPy’s. Upgrade them together.
Python execution stays in Daytona.
Explicit adapters take precedence. Offline evaluation retains the failed predictor identity for
GEPA. Keep the interpreter bridge because
[DSPy 3.5.1](https://github.com/stanfordnlp/dspy/blob/3.5.1/dspy/predict/rlm.py)
still executes synchronous interpreter calls in the async loop. Calling
`aforward()` directly would block the event loop.

Fleet relies strictly on DSPy's public API surface (`dspy`, `dspy.lm15`, `dspy.utils`,
`dspy.evaluate`, `dspy.experimental`, `dspy.teleprompt.gepa`). When you upgrade DSPy,
start with `backend/tests/test_contracts.py`, which enforces zero private DSPy
imports across `backend/src/fleet_rlm/`.

The workspace file scanner filters eligible artifact paths and checks the whole changed
batch before either chat or evaluation starts downloads. Both paths verify
the scanned size and digest. The evaluator keeps a separate per-file memory
cap. Only the serving path publishes objects and commits the manifest.

The [activity recorder](../backend/src/fleet_rlm/activity.py) turns DSPy callbacks into the thread's activity rows. Each row has a status, a duration and, for a model call, its token usage. A Python step's code and result are saved once, in its `python_exec` part, and the browser groups each step with the model call before it and the tool calls after it. What a row reports, such as the memories Fleet supplied, is redacted and limited to 16 KiB. Threads never read MLflow. Older turns are saved with thinking text and copies of each step's code, which Fleet leaves out when it reads them.

The turn coordinator buffers definitive artifact and answer frames until root finalization confirms the database write. A rejected write can persist a failed transcript. A worker that loses ownership withholds the buffered frames and leaves the winner's workspace binding intact. The HTTP suite covers disconnect, replay and rejected publication.

## Optimization

The Optimization page and `fleet-rlm optimize` share one optimizer. It has four parts:

- [`optimize/specs.py`](../backend/src/fleet_rlm/optimize/specs.py) owns the shared program literals (`ProgramName`, `OptimizationKind`, `Budget`, `ModelRole`) and the `Request` / `Job` stdin wire contract with zero database, storage or supervisor imports, keeping `datasets/`, `optimize/programs.py` and `optimize/worker.py` isolated from `db/`, `storage.py` and `optimize_runs.py`.
- [`optimize_runs.py`](../backend/src/fleet_rlm/optimize_runs.py) claims the single running slot in `optimization_runs`, starts a worker process and follows it. The job travels over stdin. The worker starts in an empty folder with an allowlisted environment, so it holds no database or storage access. A heartbeat saves progress every two seconds. Changing the row's status cancels the run: the next heartbeat finds no running row and asks the worker to stop.
- [`optimize/worker.py`](../backend/src/fleet_rlm/optimize/worker.py) scores the version in use with `dspy.Evaluate`, runs the optimizer, then scores the result on the same held-out cases. It reports JSON lines on stdout.
- [`optimize/programs.py`](../backend/src/fleet_rlm/optimize/programs.py) defines the three programs. The agent uses `dspy.GEPA`. The Skill Selector and MemoryGate use ReAnchor, and their versions apply only to the exact decision model they were tuned with. `MemoryGate` v2 calibration also checks its criteria digest, so legacy v1 rows or changed gate criteria fall back to defaults until re-tuned.

[`optimize/cases.py`](../backend/src/fleet_rlm/optimize/cases.py) runs each agent case through `run_workspace_task`, the function that runs chat turns. Dataset rows, scores and program states live in Postgres.

[`http/optimize.py`](../backend/src/fleet_rlm/http/optimize.py) serves the page, which reads a running run again every three seconds. **Use this version** marks one completed run per program as active. Each chat turn reads the active versions with its other settings: the root agent gets the optimized instructions, and skill routing and memory saving get the tuned thresholds. Chat leaves a gate version out when it does not match the workspace's decision model or current gate criteria, and the page says so.

The [dataset package](../backend/src/fleet_rlm/datasets/) defines the row and verifier models and splits the cases. Uploads, built-in cases and runs all read rows through it. See the [evaluation guide](evaluation.md) for datasets and scores.

## Tracing

The [Fleet capture policy](../backend/src/fleet_rlm/tracing.py) registers a process-wide
MLflow callback via `dspy.utils.register_callback` so interactive chat and memory turns
stay under independent `fleet.turn` / `fleet.memory.*` traces without calling
`mlflow.dspy.autolog()` inside server tasks, while isolated optimizer subprocesses keep
single-run autologging with Fleet's redacting callback. The root has a 768-byte request and
response preview, MLflow session metadata, and searchable `fleet.run_id`, `fleet.trace.kind`,
`fleet.outcome` and `fleet.error.stage` tags. The separate `fleet.memory.consolidate` trace carries the same run and session IDs and a `fleet.parent_trace_id` when the chat trace was recorded; **Save as procedure** records a separate `fleet.memory.refine` trace with the source turn's run and session IDs. Threads never read a trace back, so chat works the same without an MLflow server.

Interactive traces keep redacted model messages and replies plus tool arguments and results, including Python code and output. Each input and output is capped at 16 KiB of serialized UTF-8. Wrapper and adapter spans carry structure and timing. The callback attaches reported token usage to model spans for MLflow to aggregate. DSPy cache hits contribute no billed tokens, and unavailable usage is marked on the model span. Fleet spans record error classes and omit exception bodies, stacks, and binary attachments.

Optimizer runs use the `<chat-experiment>-optimization` experiment. A run that loses its MLflow server logs a warning and finishes, because Postgres holds its report. For replay of synthetic chat fixtures, set `FLEET_MLFLOW_FULL_TRACE_CAPTURE=true` in a backend process with a dedicated `FLEET_MLFLOW_EXPERIMENT`. Full capture retains the DSPy task, context and outputs needed to reconstruct examples. To include raw Daytona SDK transport spans in that fixture experiment, also set `FLEET_DAYTONA_OTEL_ENABLED=true` and `MLFLOW_USE_DEFAULT_TRACER_PROVIDER=false`. Interactive MLflow uses Fleet's Daytona spans, with sanitized failure details.

## Verification and operations

[Backend tests](../backend/tests/) follow user journeys and public contracts. Run the entire offline suite with `uv run --locked pytest` in `backend/`. For a timing comparison, use three runs of `time uv run --locked --python 3.14 pytest -q --durations=25` after syncing dependencies. Include startup and shutdown in the median.

HTTP scenarios use the application in process, scripted models and local stand-ins for external services. The [agent scenarios](../backend/tests/test_agent.py) run the guest worker locally. The [contract suite](../backend/tests/test_contracts.py) checks HTTP and DSPy against reviewed snapshots. Keep database guarantees in [project](../backend/tests/test_projects_db.py) and [concurrency](../backend/tests/test_concurrency_db.py) scenarios on a disposable migrated Neon branch. Both modules and the optimizer activation and cancellation scenarios run on main with skips forbidden. Live service scenarios require separate authorization and `FLEET_RUN_PHASE2_LIVE=1`.

Keep Daytona imports in the interpreter package, FastAPI imports in the API module and the HTTP package, S3 SDK imports in the storage adapter, and provider credentials on the host. No automated check enforces these, so review them. Ruff limits each function in `backend/src/` to complexity 10.

[CircleCI](../.circleci/continue-config.yml) runs both package checks for pull requests and main, then installs the package with its web app. The Python 3.14 and Neon jobs publish JUnit results to CircleCI and log their ten slowest test phases. Only workflows that build the wheel transfer the web app between jobs. The [release pipeline](../.circleci/deploy.yml) checks the built wheel and public PyPI download. A package without the web app fails both. See [Daytona v2 staging and rollout](daytona-v2-migration.md) for sandbox release checks and the [evaluation guide](evaluation.md#results-of-record) for model results.

The [Neon role rehearsal](runbooks/operating-fleet-rlm.md#rehearse-neon-roles) covers runtime and migration permissions and the contention probe. [Open operational checks](runbooks/operating-fleet-rlm.md#open-operational-checks) lists outstanding deployment work.
