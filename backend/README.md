# Fleet-RLM

An open-source workspace for running recursive language models on your files, research, and code.

The agent writes and runs Python in an isolated [Daytona](https://www.daytona.io) sandbox, hands parts of a task to subagents, and streams every step back to you. It builds on [Recursive Language Models](https://arxiv.org/abs/2512.24601) and DSPy's `dspy.RLM`.

This package contains the FastAPI backend, the web app, database migrations, bundled skills, and the files that build the sandbox image. You don't need Node.js or a clone of the repository.

![A Fleet-RLM project: a thread that cleaned and charted a sales spreadsheet, beside the project's shared context panel](https://raw.githubusercontent.com/Qredence/fleet-rlm/main/docs/assets/workspace-light.png)

## What you need

- macOS or Linux, with [uv](https://docs.astral.sh/uv/). It also provides Python 3.14 (3.13 is also supported).
- [Neon](https://neon.com): a Postgres 18 database, a private Object Storage bucket, and optional branch-scoped AI Gateway on the same branch.
- A [Daytona](https://www.daytona.io) v2 API key.
- Either Neon AI Gateway or an API key for an LLM provider (or a local model server).
- Optional: a TypeSafe key for automatic skill selection and memory (or via Neon AI Gateway), and a Tavily key for web research.

## Install

```bash
uv tool install --python 3.14 fleet-rlm
```

Keep `--python 3.14` (3.13 is also supported). With an older Python, uv would install an old Fleet release.

Run Fleet from a folder of its own. It reads its settings and keys from the `.env` file there.

```bash
mkdir my-fleet && cd my-fleet
fleet-rlm init      # guided setup: writes .env and checks each service
fleet-rlm sandbox   # build the Daytona sandbox image
fleet-rlm migrate   # apply database migrations
fleet-rlm serve     # start Fleet
```

Open [localhost:8000](http://localhost:8000), upload a spreadsheet, and ask Fleet to check for missing data, chart a trend, and export the cleaned rows.

## Upgrade

Back up your database first, and read the [changelog](https://github.com/Qredence/fleet-rlm/blob/main/CHANGELOG.md) for steps that a release needs. Then, from the folder that holds `.env`:

```bash
uv tool upgrade fleet-rlm
fleet-rlm sandbox
fleet-rlm migrate
fleet-rlm serve
```

## Learn more

- [Operating guide](https://github.com/Qredence/fleet-rlm/blob/main/docs/runbooks/operating-fleet-rlm.md): providers, shared deployments, and limits
- [All settings](https://github.com/Qredence/fleet-rlm/blob/main/backend/.env.example)
- [Documentation](https://docs.qredence.ai/fleet-rlm/overview)
- [Source code and issues](https://github.com/Qredence/fleet-rlm)

Fleet-RLM is released under the MIT license.
