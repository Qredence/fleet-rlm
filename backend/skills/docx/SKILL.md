---
name: docx
description: Create editable Word (.docx) reports or revise supplied .docx templates while preserving styles, bold/italic run formatting, headings, tables, and layout. Use when producing or editing a .docx file; not for Markdown briefs, PDFs, or plain text.
---

Import helpers directly (`skill_dir` = `Skill dir:` above); **do not print `scripts/` or `references/` unless a call errors**. Inspect in cell 1, then edit/create, verify, and `SUBMIT` in cell 2.

```python
sys.path.insert(0, f"{skill_dir}/scripts")
from docx_tools import inspect_docx, render_docx_pages, replace_run_text
# inspect_docx(path) -> {"paragraph_count","table_count","paragraphs":[{"index","style","text","runs"}],"tables"}
# replace_run_text(src, dst, {old: new}, include_tables=True) -> {"destination","replacements_applied","per_pair"}
# render_docx_pages(docx_path, out_dir, dpi=150) -> {"pdf_path","page_count","all_nonblank","pages"}
```

## Inspect and edit existing documents

1. Call `inspect_docx(path)` to map styles (`Title`, `Heading 1`), run formatting (`bold`, `italic`, font), and tables.
2. Edit at the **run level** — never assign `paragraph.text = ...` on styled paragraphs (destroys bold/italic runs). Use `replace_run_text(src, dst, replacements)` to update runs in place while preserving headings, tables, and layout under `/workspace/artifacts/`.

## Create new Word reports

1. Use `python-docx` with native headings (`add_heading`), paragraphs, and tables. Lead with verified counts, cite source sections beside figures, and state unresolved uncertainties. Save under `/workspace/artifacts/`.

## Verify before submitting

1. Reopen with `inspect_docx(dst)` to check updated text, bold/italic runs, headings, and tables.
2. Call `render_docx_pages(dst, tmp_dir)` (isolated LibreOffice -> PDF -> PNG nonblank check) and verify `pypdf` text/page count, then `SUBMIT(answer, [artifact_path])`.
