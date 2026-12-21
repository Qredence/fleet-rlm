---
name: pdf
description: Read, cite, OCR-scan, split, merge, reorder, or rotate PDF files and exhibits. Use for extracting figures, tables, or scanned text with 1-based page citations from .pdf files, identifying OCR pages, or assembling transformed PDFs. Not for plain .txt or .md files.
---

Use `<skill_dir>/scripts/pdf_tools.py` (`sys.path.insert(0, f"{skill_dir}/scripts")` or `python <skill_dir>/scripts/pdf_tools.py ...`, where `skill_dir` is `Skill dir:` above).

## Inspect and cite

1. Build a full 1-based physical page table with `inspect_pages(pdf_path)`. Keep the 1-based page bound to the exact matching passage and quantity from extraction through `SUBMIT`; assert the passage appears on the cited page before submitting.
2. Separate counts from illustration locations (`source_page` is where the number is stated in context) and independently check itemized tables against printed subtotals.
3. For `ocr_pages`, inspect every page without usable embedded text even after finding requested values elsewhere. `inspect_pages` renders those pages (`pdftoppm`) and runs `tesseract` TSV so `needs_ocr` is `True` only for readable scanned text, excluding textless illustrations and checkerboards.
4. For short scanned IDs (codes, seals), run `ocr_short_code(pdf_path, page_1based, label_hint=...)` (200 & 300 DPI line crops with `tesseract --psm 7`). Refine the crop or report uncertainty if readings disagree.

## Assemble, split, reorder, and rotate

1. Map every exhibit to `(source_path, page_1based, rotate_cw)` first (using `inspect_pages` to locate scans). In `pypdf`, positive angles rotate clockwise and negative counterclockwise; verify `(out_rot - src_rot) % 360 == rotate_cw % 360`.
2. Call `assemble_pdf(specs, "/workspace/artifacts/<name>.pdf")` to build with `PdfWriter`, save, reopen, and verify rotation, text, and rendered page pixels against each source page.

See `<skill_dir>/references/recipes.md` for citation snippets, `pdftotext -layout` tables, and pixel checks. End with `SUBMIT(answer, artifact_paths)` (`json.dumps` for JSON; `[]` if read-only).
