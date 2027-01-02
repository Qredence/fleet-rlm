---
name: report-writing
description: Write a standalone sourced report, decision memo, or Markdown handoff brief from supplied or researched findings for a named audience. Not for explaining memo terminology or producing .docx/.pptx files.
---

## Structure & minimal-cell execution
Do not print `references/` files unless stuck; read inputs, write the Markdown artifact, reopen to verify traceability, and call `SUBMIT` in minimal cells. Open immediately with the conclusion, status, or decision the named audience needs — never bury the takeaway under background prose. Match length and tone to the request (one-page handoff brief or executive decision memo) so the document stands on its own without reopening raw files.

## Sourcing, figures & uncertainty
Pair every quantitative figure with its **unit**, **period or scope**, and **exact source location** (filename plus section/page/table, or verified inline Markdown URL). Separate facts established by sources from hypotheses, possible explanations, and open uncertainties that matter to the decision. When sources disagree, show **both** values with source locations and state the exact verification check that would resolve the conflict. Never invent missing figures or hide gaps.

## Save & traceability audit
Save the Markdown file under `/workspace/artifacts` (e.g., `/workspace/artifacts/handoff.md`). Reopen it from disk and confirm:
- the opening states the headline conclusion/decision,
- every material figure traces to a source location with unit and period,
- unresolved uncertainties and disagreements are surfaced explicitly, and
- no placeholders or broken links remain.
Return the verified artifact path.
