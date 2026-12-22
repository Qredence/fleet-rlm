---
name: pdf
description: Read, cite, OCR-scan, split, merge, reorder, or rotate PDF files and exhibits. Use for extracting figures, tables, or scanned text with 1-based page citations from .pdf files, identifying OCR pages, or assembling transformed PDFs. Not for plain .txt or .md files.
---

Import helpers directly (`skill_dir` = `Skill dir:` above); **do not print `scripts/` or `references/` unless a call errors**. Combine inspect, compute, verify, and `SUBMIT` in 1–2 Python cells.

```python
sys.path.insert(0, f"{skill_dir}/scripts")
from pdf_tools import assemble_pdf, inspect_pages, ocr_short_code
# inspect_pages(pdf_path, ocr_dpi=200) -> [{"page","embedded_text","has_usable_text","needs_ocr","ocr_text","rotation"}]
# ocr_short_code(pdf_path, page_1based, label_hint=None) -> {"value","agreed","uncertain","line_200dpi","line_300dpi","page"}
# assemble_pdf([(src, page_1based, rotate_cw), ...], out_path) -> {"output_path","page_count","source_pages","verified","pages"}
```

## Inspect and cite

1. Run `inspect_pages(pdf_path)` first for a 1-based physical page table. Keep the 1-based page bound to the matching passage and quantity through `SUBMIT`; assert the passage appears on the cited page.
2. Distinguish counts from illustrations (`source_page` is where the number is stated) and reconcile itemized tables against printed subtotals.
3. Set `ocr_pages = [p["page"] for p in pages if p["needs_ocr"]]` across all pages (excludes textless illustrations/checkerboards). For short scanned IDs, verify with `ocr_short_code` (200 & 300 DPI `--psm 7`).

## Assemble, split, reorder, and rotate

1. Map exhibits to `(src, page_1based, rotate_cw)` (`pypdf`: positive=CW, negative=CCW, mod 360) and call `assemble_pdf(specs, "/workspace/artifacts/<name>.pdf")` (saves, reopens, checks rotation, text, and pixels).

End with `SUBMIT(answer, artifact_paths)` (`json.dumps` for JSON; `[]` if read-only).
