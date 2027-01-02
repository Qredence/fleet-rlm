<div align="center">

<h1>Fleet-RLM</h1>

<p><strong>An open-source workspace for running recursive language models<br>on your files, research, and code.</strong></p>

<p>
  <a href="https://pypi.org/project/fleet-rlm/"><img alt="PyPI version" src="https://img.shields.io/pypi/v/fleet-rlm?style=flat-square&labelColor=262626&color=525252"></a>
  <a href="https://pypi.org/project/fleet-rlm/"><img alt="Supported Python versions" src="https://img.shields.io/pypi/pyversions/fleet-rlm?style=flat-square&labelColor=262626&color=525252"></a>
  <a href="./LICENSE"><img alt="MIT license" src="https://img.shields.io/github/license/Qredence/fleet-rlm?style=flat-square&labelColor=262626&color=525252"></a>
  <a href="https://dspy.ai"><img alt="Built with DSPy" src="https://img.shields.io/badge/built_with-DSPy-525252?style=flat-square&labelColor=262626"></a>
</p>

<p>
  <a href="https://docs.qredence.ai/fleet-rlm/overview">Documentation</a> ·
  <a href="#quick-start">Quick start</a> ·
  <a href="./docs/architecture.md">Architecture</a> ·
  <a href="./CHANGELOG.md">Changelog</a>
</p>

<p>
  <a href="https://neon.com"><picture><source media="(prefers-color-scheme: dark)" srcset="https://neon.com/badges/open-source/sponsored-by-neon-dark.svg"><img src="https://neon.com/badges/open-source/sponsored-by-neon-light.svg" alt="Sponsored by Neon" height="32"></picture></a>
</p>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./docs/assets/workspace-dark.png">
  <img alt="A Fleet-RLM project: a thread that cleaned and charted a sales spreadsheet, beside the project’s shared context panel" src="./docs/assets/workspace-light.png" width="900">
</picture>

</div>

<br>

The agent writes and runs Python in an isolated [Daytona](https://www.daytona.io) sandbox, hands parts of a task to subagents, and streams every step back to you. It builds on [Recursive Language Models](https://arxiv.org/abs/2512.24601) and DSPy’s `dspy.RLM`.

## Features

- **Real files.** Upload spreadsheets, PDFs, Office documents, or code up to 100 MiB. Download charts, reports, and data.
- **Visible work.** Follow the Python, its output, and each subagent live.
- **Projects.** Organize every thread inside a project to share sources, results, Skills, and knowledge, with explicit global promotion for reusable facts, procedures, and Skills.
- **Skills.** Type `/` to pin a bundled skill such as `/xlsx` or `/report-writing`, or install your own.
- **Memory and optimization.** Review what Fleet remembers and tune its prompts with DSPy.

On generated 1.059M-token file sets, too large for GPT-6 Luna’s context window, Fleet with Luna got 8 of 8 runs right. Fixed chunking got 4 of 8. [See all results](./docs/evaluation.md#results-of-record), including where Fleet is slower or trails.

## Quick start

| Requirement | Details |
| --- | --- |
| **uv** | [Install uv](https://docs.astral.sh/uv/). It also provides Python 3.14 |
| **Neon** | Postgres 18, a private Object Storage bucket, and optional branch-scoped AI Gateway |
| **API keys** | Daytona v2 and either Neon AI Gateway or an LLM provider |
| **Optional** | TypeSafe for automatic skill selection and memory (or via Neon AI Gateway), Tavily for web research |

**1. Install and configure.** Run Fleet from a folder of its own, which will hold its `.env` file. `init` asks for a pooled and a direct Postgres URL. Both must point to the same Neon branch and database.

```bash
uv tool install --python 3.14 fleet-rlm
mkdir my-fleet && cd my-fleet
fleet-rlm init      # guided setup: writes .env and checks each service
fleet-rlm sandbox   # build the Daytona sandbox image
fleet-rlm migrate   # apply database migrations
```

**2. Start Fleet** from the same folder

```bash
fleet-rlm serve
```

Open [localhost:8000](http://localhost:8000), create your first project, upload a spreadsheet, and ask Fleet to check for missing data, chart a trend, and export the cleaned rows.

The package includes the web app from version 0.17.0. See [Run Fleet from PyPI](./docs/runbooks/operating-fleet-rlm.md#run-fleet-from-pypi) for what each step does.

<details>
<summary><strong>Install from source</strong></summary>

<br>

You also need Node.js, in the version in [`.node-version`](./.node-version), with pnpm 12.

```bash
git clone https://github.com/Qredence/fleet-rlm.git
cd fleet-rlm/frontend
pnpm install --frozen-lockfile
pnpm build                 # the web app, which the backend serves
cd ..
uv sync --locked
uv run fleet-rlm init      # writes .env in the repository root
uv run fleet-rlm sandbox
uv run fleet-rlm migrate
uv run fleet-rlm serve
```

</details>

<details>
<summary><strong>Develop Fleet</strong></summary>

<br>

Run `make dev-backend` and `make dev-frontend` in two terminals from the repository root, then open [localhost:5173](http://localhost:5173). Both reload as you edit.

</details>

<details>
<summary><strong>Upgrade an existing installation</strong></summary>

<br>

Back up your database, and read the upgrade steps in the [changelog](./CHANGELOG.md). Then stop Fleet and run these from the folder that holds `.env`:

```bash
uv tool upgrade fleet-rlm
fleet-rlm sandbox   # build the sandbox image for this version
fleet-rlm migrate   # apply database migrations
fleet-rlm serve
```

In a clone, run `uv sync --locked` from the repository root instead of the first command, add `uv run` before the others, and rebuild the web app with `pnpm install --frozen-lockfile` and `pnpm build` in `frontend/`.

The source checkout now reads the root `.env`. If you used `backend/.env`, review both files and keep a copy before switching the configuration. If you ran local MLflow from the old layout, keep its database and artifact directory together when moving them to the new working directory.

- **Project-only sessions (`0030`):** stop older workers and snapshot Postgres before running `fleet-rlm migrate`. Migration `0030_project_only_sessions` permanently deletes standalone sessions (`project_id IS NULL`) and legacy `session`/`global` fact memories.
- **Installed skills:** releases before 0.16.0 stored them on disk, and this version doesn't read those files. Import them with 0.16.0 before you upgrade, or install them again.
- **Newer database:** if startup reports a database newer than your installed version, deploy a Fleet-RLM version that supports it.

</details>

## How it works

A React workspace talks to a FastAPI backend, which runs `dspy.RLM` against a Daytona sandbox. Postgres and object storage keep your threads, memories, and files when a sandbox is replaced. Model, database, and storage credentials stay on the host.

## Documentation

| Guide | Covers |
| --- | --- |
| [Architecture](./docs/architecture.md) | Turn lifecycle, storage, runtime boundaries |
| [Operator runbook](./docs/runbooks/operating-fleet-rlm.md) | Deployment, providers, sandbox images, MLflow |
| [Evaluation](./docs/evaluation.md) | Benchmarks and optimization |
| [Glossary](./GLOSSARY.md) | Session, Workspace, Turn, Run |

## Contributing

Read the [contributor guide](./AGENTS.md), then run `make check` before opening a pull request. Report vulnerabilities through the [security policy](./SECURITY.md).

<div align="center">
<br>
<sub><a href="./LICENSE">MIT License</a> · Made by <a href="https://github.com/Qredence">Qredence</a></sub>
</div>
