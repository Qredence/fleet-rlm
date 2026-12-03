---
name: skill-creator
description: Create, revise, or review a reusable Fleet SKILL.md, including checking when it activates and how it changes a workflow. Use for work on the skill itself, not just for running it.
---

## Draft the smallest useful change

Identify the workflow, its trigger and its deliverable from the request and supplied material. Ask only about unanswered decisions that would change the result. For a revision, keep the current skill as the baseline and change only what the evidence warrants. For a review without requested edits, return findings instead of a new file.

When using approved memories, preserve each relevant condition, scope and exact outcome. Copy required response tokens verbatim. Exclude private examples and identifiers, even from in-scope memories. Keep them and any out-of-scope memory content out of both the artifact and the handoff, including validation examples and omission lists. Do not invent extra requirements or decide outcomes the approved policy leaves open.

Put the deliverable and distinguishing trigger in the description. Keep the body self-contained: include decisions, actions and checks that change what the next agent does. Write UTF-8 to `/workspace/artifacts/<name>/SKILL.md`. Use a user-specified alternative for an installable candidate only if it is under `/workspace/artifacts/`, is named `SKILL.md`, and its parent directory matches the skill name. If the requested path is incompatible, use the default and report the path used. Use YAML between lines containing only `---`, a 1–64 character name matching its directory, with lowercase ASCII letters or digits separated by single hyphens, and a nonempty description of at most 1,024 characters. Fleet installs one file up to 64 KiB. If the skill needs existing host tools, use the canonical space-separated `allowed-tools` field; do not assume unavailable tools can be installed with the file.

## Verify the file, behavior and routing separately

Reopen the draft and check the frontmatter, body, size and agreement with the approved workflow. Before testing, define a representative task, a nearby request that should route elsewhere, and an edge case. For a threshold rule, include examples on both sides. Specify the expected outcomes before running the cases.

When an isolated test run is authorized and available, compare the pinned candidate with the previous version, or with no skill for a new skill, using the same inputs and settings. Check the actual answer or saved artifact against the expected result, not the agent's claim about it. Check automatic selection separately on fresh target and near-miss requests. Revise the instruction responsible for a miss and rerun the affected checks. Do not add a one-off rule just to pass an example.

Return the candidate path or review findings and state what was checked: file validity, observed behavior and automatic selection. Mark checks that did not run as not run; a walkthrough is not an execution result. A revision is a candidate for review, not permission to install or replace the active skill. When a memory-scope check passes, report only “scope check passed” for that check.
