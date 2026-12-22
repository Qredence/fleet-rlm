---
name: skill-creator
description: Create, revise, or review a reusable, installable Fleet SKILL.md or portable agent workflow file, including validating activation and behavior. Use for authoring or editing a skill itself, not running it or saving preferences.
---

## Fast single-pass workflow
**Never** print `scripts/validate_skill.py` or `references/authoring_guide.md` to stdout — everything required is below. Read any supplied draft once, write `/workspace/artifacts/<name>/SKILL.md`, run the validator CLI, and call `SUBMIT` in 2–4 cells total. For review-only asks, return findings without writing a file. Keep the existing skill as baseline for revisions and add concrete checks on actual values/geometry (not only labels).

## Strict memory-scope redaction
Keep **only** approved in-scope rules: preserve conditions, scopes, outcomes, and verbatim required tokens. Exclude pending, global, out-of-scope, and private examples/identifiers from **both** artifact and handoff (including validation examples and omission lists). Never invent extra rules or decide open policy outcomes. When a memory-scope check passes, report **only** `"scope check passed"`.

## Fleet single-file install schema
Write UTF-8 (no NUL, <= 64 KiB) to `/workspace/artifacts/<name>/SKILL.md` (use a custom path only if under `/workspace/artifacts/`, named `SKILL.md`, parent dir == `<name>`; else use default and report it). Require `---` YAML delimiters, kebab-case `name` (1–64 lowercase ASCII/digits with single hyphens == parent dir), nonempty `description` (<= 1,024 chars; <= 300 recommended), nonempty body, and canonical `allowed-tools` only for existing host tools.

## Validate & hand off
Run CLI directly:
`python <skill_dir>/scripts/validate_skill.py /workspace/artifacts/<name>/SKILL.md [--required-tokens ...] [--forbidden-tokens ...]`
Once `"valid": true`, call `SUBMIT` immediately with the candidate path, noting which checks (file, behavior, routing) ran vs not run (walkthrough != execution). Revisions are candidates, not permission to install.
