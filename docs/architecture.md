# Fleet-RLM architecture

## HTTP application

The [application entry point](../backend/src/fleet_rlm/api.py) assembles routers, starts the runtime, and serves health probes. The [HTTP package](../backend/src/fleet_rlm/http/) owns request access and has one router per resource: sessions, files, memories, Skills, projects, settings, providers, optimizations and chat. The workspace bearer check runs before request bodies are read. Provider administration uses the separate administrator bearer.

The [runtime](../backend/src/fleet_rlm/runtime.py) holds the clients and shared state built at startup. [HTTP access](../backend/src/fleet_rlm/http/access.py) checks bearers and direct local requests. [HTTP dependencies](../backend/src/fleet_rlm/http/dependencies.py) give routes the runtime, a database session and shared validation. [Model resolution](../backend/src/fleet_rlm/http/models.py) belongs to the request layer. Routers remain independent. [Session cleanup](../backend/src/fleet_rlm/session_cleanup.py) serves the API and the operator commands.

## Project storage

The [projects API](../backend/src/fleet_rlm/http/projects.py) shares the workspace bearer. A session can belong to one project from creation. Projects separate context inside a trusted workspace. Project chat is available in every workspace. The UI calls sessions threads and retains the existing session URLs.

In the app, a project is one sidebar row that opens its [page](../frontend/src/pages/ProjectPage.tsx). Threads and Context are the main views. The browser publishes uploads as sources, prompts before replacing an existing path and keeps undeclared drafts in the thread. Successful project turns automatically copy declared, newly staged artifacts to separate project results per source thread and path. A pending result retains its exact object until shared, superseded by a published result at the same thread path, or removed with the thread. Retry sharing uses that snapshot without invoking the model. A project task can start with no files selected. Session responses carry `last_run_status`, the latest root turn's status, so the Threads list can group threads that work or need attention.

The [catalog](../backend/src/fleet_rlm/db/projects.py) locks the project before the session for admission and publication. A receipt reserves an immutable key. The host copies a stored file or uploads a reviewed answer and verifies the bytes outside SQL. A second transaction checks the source, path head and lease before assigning the revision. Session deletion leaves project objects and receipts intact. Missing dependency IDs mean inputs are unknown. See [publication and recovery](runbooks/operating-fleet-rlm.md#test-project-publication).

A project root can search file heads at its pinned revision, approved knowledge and completed sibling conversations. Search returns 20 leads at a time. Conversation excerpts are limited to 4,000 characters and link to the source turn. File opens verify the original bytes and record lineage. Selected versions are staged before Skill routing. The turn limit is 16 files and 256 MiB.

When a project turn has no workspace files or selected inputs, the root sees up to five pinned catalog entries in `files_manifest`. These carry `project_path`, `file_id` and `revision`. Only `open_project_file` supplies a verified local path. Child runs omit remote entries.

The RLM catalog and search tools return `items`, `revision` and `next_cursor`. A root turn retains at most 32 discovery pages and excerpts. It rechecks sibling visibility before reuse and skips caching pages with memory hits. Reopening a file verifies the staged bytes again before returning the path. Activity records each invocation separately. Sources draws from completed file and excerpt opens and supplied knowledge. Search matches alone never become citations. Project ownership survives removal of the originating thread.

Project-owned Skills are validated SKILL.md documents installed from a thread artifact. The host resolves them only for the owning project. Project policy can restrict the catalog and supply default pins. Standalone DSPy predictors still handle Skill selection and memory decisions. Search is a tool of the native RLM.

## Chat and workspace

The [React chat hook](../frontend/src/hooks/use-session-chat.ts) posts through DefaultChatTransport. The [chat router](../backend/src/fleet_rlm/http/chat.py) admits one root per session, watches for disconnects and sends AI SDK frames followed by raw `[DONE]`.

1. [TurnExecution](../backend/src/fleet_rlm/http/turn/execution.py) prepares workspace files and history, selects skills and retrieves memories. [Model selection](../backend/src/fleet_rlm/http/models.py) resolves the primary model and submodel through the [LM factory](../backend/src/fleet_rlm/llm/factory.py) or the local ChatGPT plan.
2. The [agent](../backend/src/fleet_rlm/agent.py) runs the [native DSPy program](../backend/src/fleet_rlm/rlm/program.py) on a dedicated worker. Each delegated run gets a fresh interpreter. [Tool bindings](../backend/src/fleet_rlm/tools.py) enforce skill selection and track web progress. Only the root can read prior messages and saved results.
3. The [stream mapper](../backend/src/fleet_rlm/ui_stream.py) maintains replayable snapshots. The turn stages artifacts and buffers terminal frames until Postgres confirms publication. A rejected publication discards the uncommitted answer. A successful turn schedules [memory consolidation](../backend/src/fleet_rlm/memory.py).

During an invocation Fleet gives DSPy compact replay events. The live request already previews the original inputs, so replay carries the iteration, Python and observed output. Older code and output use marked head and tail excerpts. The latest replay includes a bounded list of verified project copies from this root. These paths identify staged versions. They do not prove a calculation or claim. The web progress hook still runs before each action. Python variables remain available in the same interpreter even when replay drops an event.

Each task starts with fresh Python history. A zero conversation limit still permits bounded observations within the task. Earlier exchanges come from completed roots, and browser replay uses run ui_parts. Root-only list_skills and read_skill expose admitted instructions without changing tool permissions. Root finalization commits the answer and artifact references before the client receives a successful completion.

The [skill router](../backend/src/fleet_rlm/skills/route.py) evaluates eligible bundled and installed skills once per turn. Eleven bundled skills ship with Fleet (`chart-visualization`, `data-analysis`, `docx`, `pdf`, `pptx`, `recursive-synthesis`, `report-writing`, `scientific-computing`, `skill-creator`, `web-research`, and `xlsx`), with `pdf` covering both extraction/OCR and assembly and `xlsx` as the sole workbook skill. Its standalone DSPy predictors ask an independent Noul question for each skill using the request, recent completed exchanges, workspace filenames and types, and explicit pins. Project turns also identify the available local discovery tools. Selected project filenames use the existing file budget. The selector performs no catalog query. Skill evaluation rows opt into the same context with `"project": true`. Picker choices, API `pinned_skills`, and leading `@skill` tokens are additive. Fleet loads the selected instructions for the turn and records the sources and decision model in Activity. If routing fails or runs out of its budget, Fleet proceeds with the explicit pins.

Bundled skills use progressive disclosure across a strict host/sandbox boundary: each `SKILL.md` keeps instructions compact within the 4,000-character preview budget and may ship helper `scripts/` and `references/` files. Before running the RLM in chat turns, offline optimization, or skill-revision evaluation, [workspace file operations](../backend/src/fleet_rlm/workspace_files/) verify digest-matched bundled support files in `/opt/skills/<name>` (fast path) or stage them read-only under `/tmp/fleet-skills/<name>`—never touching `/workspace/files` or `/workspace/artifacts`—and inject a compact `Skill dir:` header into `active_skills`. Host-only `scripts/host_tools.py` (such as `web-research` web tools), `__pycache__`, and dotfiles are never baked into `/opt/skills` or staged into the sandbox, keeping credentials on the host. Installed workspace and project skills remain single-file, data-only `SKILL.md` documents with no staged support files and no host tool execution.

The session messages endpoint returns a chronological array. Supply `limit` to request the newest 1 to 50 root turns and follow the `Link` header to older turns. Supplying an exclusive `before` root ID alone requests up to 25 turns. An unpaged call returns the full transcript.

The [database](../backend/src/fleet_rlm/db/) owns sessions, root and child runs, file manifests, outstanding object cleanup, memories and workspace settings. Transactions fence publication, deletion and recovery. The [Daytona interpreter](../backend/src/fleet_rlm/interpreter/) owns the VM, cell deadlines and host tool transport. [Workspace file operations](../backend/src/fleet_rlm/workspace_files/) stage inputs, reconcile scratch files and scan generated artifacts. The code that both run inside the sandbox is in [guest/](../backend/src/fleet_rlm/guest/). It uses only the standard library, and the host never imports it. The [host storage adapter](../backend/src/fleet_rlm/storage.py) retains inputs and published artifacts across VM replacement. The manifest identifies the verified bytes belonging to each session. See the [locking](../backend/tests/test_phase1_locking.py), [sandbox](../backend/tests/test_sandbox.py) and [HTTP tests](../backend/tests/api/).

Refine saves one pending procedure memory per source run. A standalone DSPy gate recommends a recall scope, and the reviewer chooses whether to approve it for the source thread, its project or globally. Fleet selects approved session procedures first and fills remaining slots with project and then global procedures that match the task and any required active skill. Project facts use the existing approval gate. Project procedures require review. When a thread is deleted, project knowledge keeps historical origin IDs while live references detach before cascading deletes. Activity records which memory IDs Fleet supplied to the RLM.

The [ChatGPT plan connection](../backend/src/fleet_rlm/chatgpt_plan.py) keeps OAuth grants in `~/.config/fleet-rlm/chatgpt/credentials.json` and model defaults in `~/.config/fleet-rlm/chatgpt-models/defaults.json` on the backend host. Both files are owner-only. Fleet imports older saved defaults on first use. Session model references identify a local registration and model. The host resolves its grant when that model is called and streams inference from OpenAI into DSPy.

Fleet uses Sign in with ChatGPT’s open-source plan authorization for those model calls. The website sign-in flow provides identity for an application’s own login and sessions. [Plan authorization](https://developers.openai.com/siwc/token-sharing-open-source) · [Website sign-in](https://developers.openai.com/siwc/website)

### Execution evidence and publication

[The program builder](../backend/src/fleet_rlm/rlm/program.py) constructs one `dspy.RLM`
from `WorkspaceTask` for serving and evaluation. It restores optimized instructions,
refreshes the interpreter rules and tool descriptions, and applies missing submission
guidance once. The saved program contains the `generate_action` and `extract`
predictors without per-request tools or bound LMs. Both paths share action and Python error accounting,
completion detection, depth limits and a thread-safe delegation allowance.
Children inherit the workspace and submodel with empty history and a fresh
interpreter. Provider requests, delegations and GEPA metric calls have
separate limits. Evaluation scopes tools per example and preserves predictor
identity. Serving owns session history, cancellation and publication.

The workspace uses DSPy’s XML adapter for every model. Fleet allows one corrective request for a terminal action parse failure before any visible output streams. DeepSeek V4.1 Flash can return DSML markup even after the native JSON fallback. Only that failure requests constrained JSON. Python execution stays in Daytona. Explicit adapters take precedence. Offline evaluation retains
the failed predictor identity for GEPA. Keep the interpreter bridge because
[DSPy 3.5.1](https://github.com/stanfordnlp/dspy/blob/3.5.1/dspy/predict/rlm.py)
still executes synchronous interpreter calls in the async loop. Calling
`aforward()` directly would block the event loop.

Fleet reaches the DSPy names that have no public export only through
[one module](../backend/src/fleet_rlm/dspy_internals.py). When you upgrade DSPy, start with
`backend/tests/test_dspy_contract.py`.

The workspace file scanner filters eligible artifact paths and checks the whole changed
batch before either chat or evaluation starts downloads. Both paths verify
the scanned size and digest. The evaluator keeps a separate per-file memory
cap. Only the serving path publishes objects and commits the manifest.

The [activity recorder](../backend/src/fleet_rlm/activity.py) turns DSPy callbacks into the thread's activity rows. Each row has a status, a duration and, for a model call, its token usage. A Python step's code and result are saved once, in its `python_exec` part, and the browser groups each step with the model call before it and the tool calls after it. What a row reports, such as the memories Fleet supplied, is redacted and limited to 16 KiB. Threads never read MLflow. Older turns are saved with thinking text and copies of each step's code, which Fleet leaves out when it reads them.

The turn coordinator buffers definitive artifact and answer frames until root finalization confirms the database write. A rejected write can persist a failed transcript. A worker that loses ownership withholds the buffered frames and leaves the winner's workspace binding intact. The HTTP suite covers disconnect, replay and rejected publication.

## Optimization

The API and supervisor enforce admission limits with `JobOptions`. The
[worker specification](../backend/src/fleet_rlm/opt_spec.py) validates both
local CLI arguments and private job files for RLM, Skill Selector and
MemoryGate. The supervisor passes the job file path to the subprocess.
[Provider credentials](../backend/src/fleet_rlm/llm/credentials.py) and database
URLs stay in separate private files. Only selected public fields enter the
admission snapshot. Skill revision and procedure evaluation retain their own
entry points.

The [dataset package](../backend/src/fleet_rlm/datasets/) defines row and verifier models, partitions lineages and resolves fixtures. Uploads and runs read rows through the same models. The runner resolves the dataset and branch before starting the supervisor. Postgres owns provider records, dataset metadata, jobs and promotions. A partial unique index fences active jobs by target. The [supervisor](../backend/src/fleet_rlm/opt_runner/) holds process-local task handles, checks durable cancellation requests, prepares the dataset, and starts the [offline CLI](../backend/src/fleet_rlm/optimize/). Uploads go to Neon Object Storage, and the host verifies the size and digest before use. File workers receive fixtures without database credentials. Every worker starts with an [allowlisted environment](../backend/src/fleet_rlm/opt_runner/worker_env.py), never the host's own. Historical RLM examples and procedure memory fixtures require isolated Postgres branches. A single Postgres update records progress and returns the cancellation flag while the worker still owns the job. The browser reads named snapshot, update and done events and can poll for job state.

RLM optimization snapshots the serving incumbent at admission. Native DSPy compares the incumbent and candidate on the same holdout, and PostgreSQL checks incumbent freshness during promotion. DSPy’s `set_lm(None)` clears predictor model bindings before saving and after loading. Serving restores instructions with request-local tools and model selection. See the [evaluation guide](evaluation.md) for scores, evidence, and reproduction.

Skill Selector jobs fit per-skill thresholds with ReAnchor using the same DSPy routing program as chat. Version 2 artifacts bind each threshold to its criteria and the resolved decision model. Promotion requires that exact model snapshot and pins it for skill routing. Fleet uses the native `0.50` threshold for uncalibrated skills. Both gates require a pinned model and provider for promoted thresholds. Chat falls back to native defaults for unverifiable local files. Legacy Choice artifacts remain in promotion storage for releases that support them. Settings status reports whether each skill and memory gate runs on the model and provider it was calibrated on. It shows verified, floating, mismatch or unknown. A matching model name without a recorded provider stays unknown. [DSPy ReAnchor](https://dspy.ai/3.5.1/api/experimental/ReAnchor/) · [TypeSafe Noul](https://docs.typesafe.ai/primitives/noul)

The Memories page uses the same supervisor for report-only procedure evaluations. The bundled evaluate-memory workflow compares replayed turns with and without the procedure, then tests Global recall on isolated Postgres fixtures. Use a configured isolated optimizer branch or automatic Neon branch provisioning for evaluation. Fleet checks the saved report against the exact procedure and serving configuration at Global approval.

## Tracing

The [Fleet capture policy](../backend/src/fleet_rlm/tracing.py) keeps DSPy autologging under one independent `fleet.turn` per admitted chat. The root has a 768-byte request and response preview, MLflow session metadata, and searchable `fleet.run_id`, `fleet.trace.kind`, `fleet.outcome` and `fleet.error.stage` tags. The separate `fleet.memory.consolidate` trace carries the same run and session IDs and a `fleet.parent_trace_id` when the chat trace was recorded. Threads never read a trace back, so chat works the same without an MLflow server.

Interactive traces keep redacted model messages and replies plus tool arguments and results, including Python code and output. Each input and output is capped at 16 KiB of serialized UTF-8. Wrapper and adapter spans carry structure and timing. The callback attaches reported token usage to model spans for MLflow to aggregate. DSPy cache hits contribute no billed tokens, and unavailable usage is marked on the model span. Fleet spans record error classes and omit exception bodies, stacks, and binary attachments.

API optimization jobs use `<chat-experiment>-optimization`. A job that loses its MLflow server logs a warning and finishes, because Postgres holds its report. The standalone optimizer still uses its configured `FLEET_MLFLOW_EXPERIMENT`. For replay of synthetic chat fixtures, set `FLEET_MLFLOW_FULL_TRACE_CAPTURE=true` in a backend process with a dedicated `FLEET_MLFLOW_EXPERIMENT`. Full capture retains the DSPy task, context and outputs needed to reconstruct examples. To include raw Daytona SDK transport spans in that fixture experiment, also set `FLEET_DAYTONA_OTEL_ENABLED=true` and `MLFLOW_USE_DEFAULT_TRACER_PROVIDER=false`. Interactive MLflow uses Fleet's Daytona spans, with sanitized failure details.

## Verification and operations

Backend tests follow the code. [`tests/`](../backend/tests/) has files named after the module they cover, [`tests/api/`](../backend/tests/api/) sends requests to the whole application, and [`tests/optimization/`](../backend/tests/optimization/) covers datasets, the optimizer and its jobs. Fakes that several files share are in [`tests/support/`](../backend/tests/support/).

The [import contracts](../backend/pyproject.toml) fix the order of the backend modules, and every new top-level module needs a place in it. Only the interpreter package may import Daytona, only the API module and the HTTP package may import FastAPI, and only the storage adapter may import the S3 SDK. Ruff limits each function in `backend/src/` to complexity 10.

[CircleCI](../.circleci/continue-config.yml) runs both package checks for pull requests and main. The [release pipeline](../.circleci/deploy.yml) checks the built wheel and public PyPI download. See [Daytona v2 staging and rollout](daytona-v2-migration.md) for sandbox release checks and the [evaluation guide](evaluation.md#results-of-record) for model results.

The [Neon role rehearsal](runbooks/operating-fleet-rlm.md#rehearse-neon-roles) covers runtime and migration permissions and the contention probe. [Open operational checks](runbooks/operating-fleet-rlm.md#open-operational-checks) lists outstanding deployment work.
