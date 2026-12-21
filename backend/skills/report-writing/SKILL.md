---
name: report-writing
description: Write a standalone sourced report, decision memo, or Markdown handoff brief from supplied or researched findings for a named audience. Not for explaining memo terminology or producing .docx/.pptx files.
---

## Structure for the named audience
Open immediately with the conclusion, status, or decision the named audience needs — never bury the takeaway under methodology or background prose. Match length and format to the request (for example, a concise one-page handoff brief or executive decision memo) so the document stands cleanly on its own without requiring the reader to reopen raw files.

## Sourcing, figures & uncertainty
Pair every quantitative figure with its **unit**, **time period or scope**, and **exact source location** (filename plus section, page, or table, or a verified inline Markdown URL). Clearly separate facts established by the supplied sources from hypotheses, possible explanations, and open uncertainties that affect the decision. When sources disagree, show **both** values alongside their source locations and state the exact verification step that would resolve the conflict. Never invent missing figures or hide gaps.

## Save & traceability audit
Save the requested Markdown file under `/workspace/artifacts` (for example, `/workspace/artifacts/handoff.md`). Before returning, reopen the saved Markdown file from disk and verify that:
- the opening states the headline conclusion/decision,
- every material claim and number traces back to a cited source location with its unit and period,
- unresolved uncertainties and disagreements are explicitly surfaced, and
- no placeholders or broken links remain.

Return the verified artifact path. Consult `references/report_templates.md` in `<skill_dir>` for one-page handoff brief and executive decision memo templates plus the traceability checklist.
