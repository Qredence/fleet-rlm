# Third-Party Notices for Fleet-RLM Bundled Skills

Fleet-RLM's bundled skills incorporate adapted code and workflow patterns from the open-source projects listed below. All bundled scripts and instructions are scoped strictly to packages shipped in the Fleet Daytona sandbox image.

## Apache-2.0 Licensed Sources

### `anthropics/skills`
- **Repository:** https://github.com/anthropics/skills
- **License:** Apache License, Version 2.0 (https://www.apache.org/licenses/LICENSE-2.0)
- **Adapted components:**
  - `xlsx/scripts/recalc.py` — Adapted from `skills/xlsx/scripts/recalc.py` (Copyright Anthropic). Modified for Fleet-RLM to remove external helper imports, inline isolated LibreOffice user-profile execution (`-env:UserInstallation=file://...`), use Python's standard library XML parser with UTF-8 and DTD checks, and force recalculation on load during `--convert-to xlsx` conversion.
  - Workflow conventions and reference patterns in `pdf`, `xlsx`, `docx`, `pptx`, and `skill-creator`.

### `anthropics/knowledge-work-plugins`
- **Repository:** https://github.com/anthropics/knowledge-work-plugins
- **License:** Apache License, Version 2.0 (https://www.apache.org/licenses/LICENSE-2.0)
- **Adapted components:**
  - Analytical validation, reconciliation, and visualization design workflow patterns in `data-analysis` and `chart-visualization`.

### `openai/skills`
- **Repository:** https://github.com/openai/skills
- **License:** Apache License, Version 2.0 (https://www.apache.org/licenses/LICENSE-2.0)
- **Adapted components:**
  - Poppler visual rendering and layout-verification checklist patterns in `pdf`.

## MIT Licensed Sources

### `K-Dense-AI/scientific-agent-skills`
- **Repository:** https://github.com/K-Dense-AI/scientific-agent-skills
- **License:** MIT License (with selected Markdown/diagram references under Apache-2.0)
- **Adapted components:**
  - Scientific figure integrity, accessible encoding, statistical assumption-checking, and exploratory analysis discipline in `chart-visualization`, `scientific-computing`, and `data-analysis`.

### `bytedance/deer-flow`
- **Repository:** https://github.com/bytedance/deer-flow
- **License:** MIT License
- **Adapted components:**
  - Structured multi-source research budgeting, staged verification, and tabular inspection patterns in `web-research`, `data-analysis`, and `report-writing`.

### `NousResearch/hermes-agent`
- **Repository:** https://github.com/NousResearch/hermes-agent
- **License:** MIT License
- **Adapted components:**
  - Grounded citation provenance, read-state discipline, and CLI-helper verification structure across `pdf`, `xlsx`, `docx`, `pptx`, `report-writing`, and `web-research`.
