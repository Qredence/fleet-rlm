# Security Policy

## Supported Versions

| Version | Supported |
| --- | --- |
| 0.15.x | Current maintenance line |
| < 0.15 | Upgrade to the current line |

The source version is defined in [backend/pyproject.toml](backend/pyproject.toml).
This table identifies the maintenance line, not a claim that a particular
checkout has passed a security audit. See [AGENTS.md](AGENTS.md) for validation.

## Deployment Access

Keep development servers bound to loopback. Fleet allows tokenless API access
only for direct loopback requests in local mode when no workspace token is
configured. Do not expose a local development server through a public proxy.

For a shared deployment, serve Fleet over HTTPS and set
`FLEET_SHARED_DEPLOYMENT=true`. Configure distinct, nonempty tokens:
`FLEET_API_BEARER_TOKEN` for workspace access and
`FLEET_PROVIDER_ADMIN_TOKEN` for provider administration. Fleet checks these
settings at startup. Keep health probes (`/healthz` and `/readyz`) on internal
ingress where possible; they do not require bearer authentication.

Follow the [shared deployment runbook](docs/runbooks/operating-fleet-rlm.md#configure-providers-and-shared-access)
for proxy setup and credential handling.

## Reporting a Vulnerability

If you discover a security vulnerability in Fleet-RLM, please report it privately.
Sanitize reproduction steps and leave out credentials, `.env` values,
private trace content, and raw provider errors.

**Email:** [contact@qredence.ai](mailto:contact@qredence.ai)

Please include:

- A description of the vulnerability
- Steps to reproduce the issue
- The potential impact
- Any suggested fixes (optional)

We will acknowledge receipt within **48 hours** and aim to provide an initial assessment within **5 business days**. If the vulnerability is accepted, we will work on a fix and coordinate disclosure. If declined, we will explain our reasoning.

Please do **not** open a public GitHub issue for security vulnerabilities.
