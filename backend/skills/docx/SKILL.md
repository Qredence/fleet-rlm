---
name: docx
description: Create editable Word (.docx) reports or revise supplied .docx templates while preserving styles, bold/italic run formatting, headings, tables, and layout. Use when producing or editing a .docx file; not for Markdown briefs, PDFs, or plain text.
---

Use `<skill_dir>/scripts/docx_tools.py` (`sys.path.insert(0, f"{skill_dir}/scripts")` or CLI, where `skill_dir` is `Skill dir:` above).

## Inspect and edit existing documents

1. Call `inspect_docx(path)` first to map paragraph indices, styles (`Title`, `Heading 1`), run formatting (`bold`, `italic`, font), and tables.
2. Edit at the **run level** — never assign `paragraph.text = ...` on a styled paragraph because it discards bold/italic runs.
3. Use `replace_run_text(src, dst, replacements)` from `scripts/docx_tools.py` to narrow edits to minimal spans and update formatted runs in place while keeping sibling runs, headings, tables, and layout intact. Save under `/workspace/artifacts/`.

## Create new Word reports

1. Author editable reports with `python-docx` using native headings (`add_heading`), structured paragraphs, and tables.
2. Lead with verified findings, cite source sections beside each material count, and explicitly state unresolved uncertainties. Save under `/workspace/artifacts/`.

## Verify before submitting

1. Reopen with `inspect_docx(dst)` to confirm updated text, preserved bold/italic runs, headings, and tables (and absence of removed draft values).
2. Run `render_docx_pages(dst, tmp_dir)` (isolated headless LibreOffice `-env:UserInstallation=file://...` -> PDF -> `pdftoppm -png` + Pillow nonblank checks) and inspect rendered PDF text (`pypdf`) for clipped content, expected page count, or blank pages.

See `<skill_dir>/references/python_docx_patterns.md` for run preservation, headings, table widths, and visual checklists. Finish with `SUBMIT(answer, [artifact_path])`.
