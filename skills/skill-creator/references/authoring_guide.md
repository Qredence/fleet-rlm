# Fleet Skill Authoring & Verification Guide

Use this guide alongside `scripts/validate_skill.py` when creating, revising, or reviewing reusable Fleet `SKILL.md` candidates.

## 1. Crafting Trigger Descriptions for Jev Routing

Fleet's automatic selector evaluates each skill independently using its `name` and `description` via a binary `Noul` gate. Good descriptions stay **<= 300 characters** and specify:
1. **Core workflow & deliverable**: Concrete actions and output format (e.g., "Filter, clean, and reconcile tabular records" or "Create a PNG/SVG chart").
2. **Distinguishing trigger**: When to activate even if the user speaks implicitly.
3. **Crisp boundary**: What does *not* belong (e.g., conceptual questions, adjacent sibling skills) without stuffing keywords that conflict with valid implicit requests.

Keep the body lean (target `<= 1,900` chars for bundled skills; always well within `4,000` chars single-skill preview and `64 KiB` install cap) so the RLM sees the full workflow without slicing turns. Put only instructions that change what the agent does in `SKILL.md`.

## 2. Near-Miss & Behavioral Test Matrix

Before testing a candidate skill, define at least 4 cases and their expected outcomes upfront:

| Case Type | Purpose | Example (Threshold or Chart Skill) |
| --- | --- | --- |
| Representative target | Confirms workflow improves real output | Check swapped-bar SVG against CSV -> detects mismatch with exact discrepancies |
| Matching / positive control | Confirms zero false positives | Check accurate SVG against CSV -> reports `match` with empty discrepancies |
| Edge / threshold pair | Tests both sides of any rule boundary | Value strictly below threshold vs at/above threshold (`499 g` vs `500 g`) |
| Near-miss routing control | Confirms skill does not over-trigger | Conceptual question ("What does a chart check mean?") or adjacent task -> routes elsewhere |

## 3. Paired A/B Testing Protocol

When an isolated test run is authorized and available:
1. Run the **pinned candidate** and the **baseline** (previous version for a revision, or no skill for a new skill) on the **exact same inputs, files, and model settings**.
2. Inspect the **actual saved artifact and parsed output**, never the model's self-report that checks passed.
3. Test **automatic routing** separately on fresh target and near-miss prompts.
4. Revise only the general workflow instruction responsible for any miss — never add one-off example-specific rules.
5. In the final summary, separate **file validity**, **observed behavior**, and **automatic selection**, explicitly marking any check that did not run as **not run**.

## 4. Memory-Scope Hygiene & Redaction

When synthesizing a skill from session/project memories:
- Include **only** approved in-scope rules. Preserve exact conditions, scopes, thresholds, and verbatim required tokens.
- Never include pending/unapproved drafts, global preferences, out-of-scope rules, or private identifiers (account IDs, customer names, secret tokens) anywhere in:
  - the `SKILL.md` file itself,
  - validation examples or test snippets inside the skill,
  - or the final handoff message (including omission lists!).
- Run `validate_skill.py` with `--required-tokens` and `--forbidden-tokens`:
  ```bash
  python "<skill_dir>/scripts/validate_skill.py" /workspace/artifacts/<name>/SKILL.md \
    --required-tokens <EXACT_TOKEN> \
    --forbidden-tokens <OUT_OF_SCOPE_TOKEN>
  ```
- When the memory-scope check passes, report **only** `"scope check passed"` for that check — do not quote excluded tokens or describe what was omitted.
