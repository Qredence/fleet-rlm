---
name: skill-creator
description: Create, revise, or review a reusable, installable Fleet SKILL.md or portable agent workflow file, including validating activation and behavior. Use for authoring or editing a skill itself, not running it or saving preferences.
---

## Draft the smallest useful change
Identify trigger, deliverable, and workflow changes from the request; ask only about unanswered decisions that change the outcome. Keep the current skill as baseline for revisions and change only what evidence warrants; return findings (no file) for review-only asks.

## Strict memory-scope redaction
Keep **only** approved in-scope rules: preserve conditions, scopes, and exact outcomes, and copy required tokens verbatim. Exclude pending, global, out-of-scope, and private examples/identifiers from **both** artifact and handoff — including validation examples and omission lists. Never invent extra rules or decide open policy outcomes. When a memory-scope check passes, report **only** `"scope check passed"`.

## Fleet single-file install schema
Write UTF-8 (no NUL, <= 64 KiB) to `/workspace/artifacts/<name>/SKILL.md` (accept a custom path only if under `/workspace/artifacts/`, named `SKILL.md`, parent dir == `<name>`; else use default and report it). Use `---` YAML delimiters, kebab-case `name` (1–64 lowercase ASCII/digits with single hyphens matching parent dir), nonempty `description` (<= 1,024 chars; <= 300 recommended), nonempty body, and canonical space-separated `allowed-tools` only for existing host tools.

## Verify file, behavior & routing separately
Run `<skill_dir>/scripts/validate_skill.py` to check schema, size, preview budget, required tokens, and forbidden tokens. Define target, near-miss, and edge/threshold cases upfront. When isolated testing is available, compare pinned candidate vs baseline on actual outputs/artifacts and test routing separately without one-off hacks. Report what ran vs not run (walkthrough != execution); revisions are candidates, not permission to install. See `references/authoring_guide.md`.
