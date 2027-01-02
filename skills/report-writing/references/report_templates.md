# Markdown Report & Decision Memo Templates

Save standalone Markdown deliverables under `/workspace/artifacts` and reopen the saved file to run the traceability audit before returning the path.

## Template 1: One-Page Operational Handoff Brief

```markdown
# <Topic> — Handoff Brief

**Audience:** <Named audience / role>
**Period / Scope:** <Timeframe and files covered>

## Key Conclusion & Immediate Action
<1–3 sentences leading with the verified status, decision, or action required.>

## Verified Findings
| Metric / Item | Value & Unit | Period / Scope | Source Location |
| --- | --- | --- | --- |
| <e.g., Crates shipped> | <42 crates> | <Current shift> | <findings.txt, Dispatch log, section 2> |
| <e.g., Crates received> | <40 crates> | <Current shift> | <findings.txt, Intake log, section 4> |

## Discrepancies & Uncertainties
- **Unresolved variance:** <e.g., 2 crates unconfirmed between dispatch (42) and intake (40).>
- **Evidence vs. hypothesis:** <Clearly separate what sources directly state from plausible causes.>
- **Resolution path:** <Exact verification check or owner needed to close the gap.>

## Next Steps
1. <Concrete action with owner/check.>
```

## Template 2: Executive Decision Memo

```markdown
# Decision Memo: <Decision Title>

**To:** <Named audience>
**Recommendation:** <Clear go / no-go / option choice in one sentence>

## Executive Summary
<Conclusion-first paragraph summarizing the decision, headline numbers with units/periods, and the single most important risk or uncertainty.>

## Evidence Base
- **<Finding 1>:** <Value + unit + period> ([<Source title>](<exact-url-or-file-section>)).
- **<Finding 2>:** <Value + unit + period> (<filename, section/page>).

## Conflicting Data & Alternative Interpretations
- **Disagreement:** <Source A reports X; Source B reports Y.>
- **What resolves it:** <Specific primary record, audit, or inspection required.>

## Decision Impact & Open Risks
- **Verified constraint:** <Directly evidenced fact.>
- **Open uncertainty:** <Unverified item explicitly labeled as unverified — never guessed.>
```

## Traceability Audit Checklist (Run After Saving)

Reopen the saved Markdown file from `/workspace/artifacts/...` and verify:
- [ ] Opens with the conclusion/decision the named audience needs.
- [ ] Every material number appears beside its unit, period/scope, and exact source location (filename + section/page or verified Markdown URL).
- [ ] Verified evidence is explicitly separated from hypotheses or possible explanations.
- [ ] Conflicting sources show both values and the specific resolution path.
- [ ] Zero leftover placeholders (`<...>`, `TBD`, `TODO`) and valid Markdown formatting.
