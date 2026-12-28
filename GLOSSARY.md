# Fleet-RLM glossary

A **project** groups related work. Each conversation in a project is a **thread**, called a **session** in the API. Sending a message starts a **turn**. Fleet records the execution as a **run**.

## Projects and threads

| Term | Meaning |
| --- | --- |
| **Workspace** | The shared environment for a Fleet deployment. Projects organize context within the workspace. A project boundary alone does not provide access control. |
| **Project** | A collection of threads that share versioned files, approved knowledge and rules for which skills are available. |
| **Thread (session)** | A conversation with its own messages, runs and files. Every thread belongs to one project. API routes and identifiers use `session` and `session_id`. |
| **Context** | The project view for shared material. A turn can start without explicitly selecting any files. |
| **Project revision** | A point in the project’s file history. A turn pins a revision so it can keep reading the same versions while the project changes. |
| **Workspace settings** | Defaults shared across the deployment. A thread can override the default model. Infrastructure settings such as database connections come from the server configuration. |

## Files and sources

A file can belong to a thread and also have a version in the project. Deleting the thread preserves versions the project still uses.

| Term | Meaning |
| --- | --- |
| **Input file** | A file made available to the agent for a task. Fleet stages inputs under `/workspace/files` in the sandbox. |
| **Artifact** | A generated file the agent declares as an output. Fleet checks the file before publishing it with the answer. Scratch files stay out of the published results. |
| **Project source** | A file added to the project as input for future work. Replacing it creates a new version at the same path. |
| **Project result** | An artifact shared with the project after a successful turn. If someone edited the previous result, Fleet preserves the edit and leaves the new artifact in the thread for review. |
| **File manifest** | The thread’s inventory of stored files, including sizes and content digests. The agent’s `files_manifest` also provides previews to help it discover project material. |
| **Verified project file** | A specific version whose bytes Fleet checked against the stored digest. This establishes which file the agent opened. Claims about its contents still need evidence. |
| **Sources** | The answer’s record of opened files, excerpts and supplied knowledge. A search hit or preview alone does not count as a citation. |

See [project storage](docs/architecture.md#project-storage) for versioning, publication and cleanup.

## Execution and recursion

| Term | Meaning |
| --- | --- |
| **Recursive language model (RLM)** | A DSPy program that can inspect data with Python, call tools and delegate parts of a task to other model calls. |
| **Turn** | One user request and the work Fleet does in response. A turn can complete, fail or be cancelled. |
| **Root run** | The top-level execution of a turn. Only one root can run per thread at a time. Fleet commits the answer and artifact references before reporting success. |
| **Subagent** | A nested RLM that works on a delegated task with a fresh Python interpreter. Only the root can access thread history and project tools. |
| **Sub-LM query** | A direct request to the submodel, individually or in a batch. It does not start another agent loop. |
| **Recursion depth** | How far a subagent is nested below the root. The root is at depth zero. |
| **Call budget** | DSPy’s allowance for model calls during execution. Iteration limits, recursion depth and optimizer scoring budgets are separate controls. |
| **Sandbox** | The isolated Daytona environment where agent-written Python runs. Fleet keeps credentials on the host and durable files in storage. |
| **Sandbox image** | The runtime and packages used to start a sandbox. The image can include read-only support files for bundled skills. |
| **Execution context** | Python variables and objects available across steps in one interpreter. A fresh interpreter starts with fresh state. |
| **Working context** | The task, inputs and earlier steps the model sees when choosing its next action. A displayed Python result can be truncated while the full object remains available in Python. |
| **Conversation history** | Earlier completed exchanges supplied to a new turn within configured limits. Each turn starts its own step history. |
| **Activity** | The thread’s record of model calls, Python steps and tool use. Fleet saves it for replay alongside the conversation. |
| **Trace** | An optional MLflow record for diagnosing execution. Thread replay works without MLflow. |

See [chat and workspace](docs/architecture.md#chat-and-workspace) and [tracing](docs/architecture.md#tracing).

## Skills and memory

| Term | Meaning |
| --- | --- |
| **Skill** | Reusable instructions for a task. Bundled skills can include support files. Installed skills are single `SKILL.md` documents scoped to a project by default or shared globally. |
| **Skill selection** | The selector evaluates eligible skills for a turn using the request, recent exchanges, file metadata and pins. Selection alone does not prove the agent followed the instructions. |
| **Pinned skill** | A skill explicitly requested for a turn or included by project policy. Pinning does not grant extra tool permissions. |
| **Memory** | A saved fact or procedure that Fleet can recall after approval. |
| **Fact** | A piece of durable knowledge. Facts default to project scope and a reviewer can promote them to global scope. |
| **Procedure** | A reusable method proposed through **Save as procedure**. A reviewer approves it for the source thread, its project or the whole workspace. |
| **Memory scope** | Where an approved memory is eligible for recall. The API uses `session` for one thread, `project` for its project and `global` for the workspace. |
| **Memory consolidation** | Background work after a successful turn that evaluates what is worth keeping and proposes or applies updates to saved facts. |

## Evaluation and optimization

| Term | Meaning |
| --- | --- |
| **Program** | One of three components Fleet can evaluate or tune — the agent, skill selector or memory gate. |
| **Decision model** | The model used by the skill selector and memory gate. It can differ from the model solving the task. |
| **Evaluation** | Scoring a program on dataset cases. An evaluation-only run scores the current version without tuning it. |
| **Optimization run** | An offline job that tunes a candidate and compares it with the current version on the same held-out cases. Choose **Use this version** to activate a result for chat. |
| **Compiled program** | Saved DSPy predictor state for the agent, including instructions optimized by GEPA. Fleet binds models and tools when it runs the program. |
| **Calibrated gate** | Decision settings tuned with ReAnchor for the skill selector or memory gate. Fleet falls back to defaults when the decision model or relevant criteria no longer match. |
| **Holdout split** | Cases reserved for measuring performance after tuning. Training cases guide optimization. For the agent, validation cases guide candidate selection. |

See the [evaluation guide](docs/evaluation.md) for datasets, scoring and version selection.
