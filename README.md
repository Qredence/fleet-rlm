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
- **Projects.** Share sources, results, and knowledge across threads.
- **Skills.** Type `/` to pin a bundled skill such as `/xlsx` or `/report-writing`, or install your own.
- **Memory and optimization.** Review what Fleet remembers and tune its prompts with DSPy.

On generated 1.059M-token file sets, too large for GPT-6 Luna’s context window, Fleet with Luna got 8 of 8 runs right. Fixed chunking got 4 of 8. [See all results](./docs/evaluation.md#results-of-record), including where Fleet is slower or trails.

## Quick start

| Requirement | Details |
| --- | --- |
| **Python** | 3.13 or 3.14, with [uv](https://docs.astral.sh/uv/) |
| **Node.js** | The version in [`.node-version`](./.node-version), with pnpm 12 |
| **Neon** | Postgres 18 and a private Object Storage bucket on the same branch |
| **API keys** | Daytona v2 and an LLM provider |
| **Optional** | TypeSafe for automatic skill selection and memory, Tavily for web research |

**1. Install and configure.** `init` asks for a pooled and a direct Postgres URL. Both must point to the same Neon branch and database.

```bash
git clone https://github.com/Qredence/fleet-rlm.git
cd fleet-rlm/backend
uv sync --locked
uv run fleet-rlm init      # guided setup: writes backend/.env and checks each service
uv run fleet-rlm sandbox   # build the Daytona sandbox image
uv run fleet-rlm migrate   # apply database migrations
cd ../frontend
pnpm install --frozen-lockfile
pnpm build                 # the web app, which the backend serves
```

**2. Start Fleet** from `backend/`

```bash
uv run fleet-rlm serve
```

Open [localhost:8000](http://localhost:8000), upload a spreadsheet, and ask Fleet to check for missing data, chart a trend, and export the cleaned rows.

<details>
<summary><strong>Install from PyPI</strong></summary>

<br>

Releases after 0.16.0 include the web app, so they need neither Node.js nor a clone. Install with `uv tool install fleet-rlm`, then follow [Run Fleet from PyPI](./docs/runbooks/operating-fleet-rlm.md#run-fleet-from-pypi). Version 0.16.0 and earlier contain only the API.

</details>

<details>
<summary><strong>Develop Fleet</strong></summary>

<br>

Run `make dev-backend` and `make dev-frontend` in two terminals from the repository root, then open [localhost:5173](http://localhost:5173). Both reload as you edit.

</details>

<details>
<summary><strong>Upgrade an existing installation</strong></summary>

<br>

Coming from 0.14.0? [Back up your workspace](./CHANGELOG.md#upgrade-from-0140) first. Then run these from `backend/` and restart Fleet:

```bash
uv sync --locked
uv run fleet-rlm sandbox   # build the sandbox image for this version
uv run fleet-rlm migrate   # apply database migrations
cd ../frontend
pnpm install --frozen-lockfile
pnpm build                 # rebuild the web app
```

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
