# PDF Extraction, OCR, and Assembly Recipes

All recipes use only tools installed in the Fleet Daytona sandbox (`pypdf`, `Pillow`, `pdftoppm`, `pdftotext`, `pdfinfo`, `tesseract`).

## 1. Pattern-Bound Citations (1-Based Physical Pages)

Bind every extracted quantity to its 1-based physical page and verbatim snippet from extraction through `SUBMIT`:

```python
import re
from pypdf import PdfReader

reader = PdfReader("/workspace/files/report.pdf")
pages = [(i, page.extract_text() or "") for i, page in enumerate(reader.pages, start=1)]

pattern = re.compile(r"(?P<value>\d[\d,]*(?:\.\d+)?)\s+crates\b", re.IGNORECASE)
matches = [
    (page_num, match.group("value"), match.group(0))
    for page_num, text in pages
    for match in pattern.finditer(text)
]

page_number, raw_value, passage = matches[0]
assert passage in (reader.pages[page_number - 1].extract_text() or "")
```

When reconciling itemized tables against printed subtotals:
- Sum the extracted line items directly in Python.
- Compare `itemized_sum` with `printed_subtotal`, computing `discrepancy = itemized_sum - printed_subtotal`.
- Cite the exact 1-based page where the table appears separately from any metadata page (such as an effective date or call date on a later page).

## 2. Layout-Preserving Table Extraction (`pdftotext -layout`)

When `pypdf` flattens multi-column tables, call Poppler's `pdftotext -layout` for specific 1-based pages:

```python
import subprocess

layout_text = subprocess.run(
    ["pdftotext", "-layout", "-f", "3", "-l", "3", "/workspace/files/report.pdf", "-"],
    capture_output=True,
    text=True,
    check=True,
).stdout
for line in layout_text.splitlines():
    if line.strip():
        print(line)
```

Split columns by runs of two or more spaces (`re.split(r"\s{2,}", line.strip())`) rather than single spaces so multi-word row labels stay intact.

## 3. Full Page-Table OCR Triage

Always classify every page lacking usable embedded text rather than stopping after the first match:

```python
import sys

sys.path.insert(0, f"{skill_dir}/scripts")
from pdf_tools import inspect_pages, ocr_short_code

rows = inspect_pages("/workspace/files/depot.pdf", ocr_dpi=200)
ocr_pages = [row["page"] for row in rows if row["needs_ocr"]]
code_check = ocr_short_code("/workspace/files/depot.pdf", 2, label_hint="Seal code")
```

Why `inspect_pages` uses Tesseract TSV instead of `--psm 6`:
- Default page segmentation (`--psm 3` with `tsv`) reports per-word confidence scores.
- Textless illustrations (diagrams, checkerboards, dividers) produce zero confident alphanumeric words and are excluded from `ocr_pages`.
- Scanned text pages (including short codes and stamped notes) produce confident tokens and are included in `ocr_pages`.

## 4. Assembly, Rotation, and Visual Pixel Verification

`pypdf`'s `page.rotate(angle)` rotates clockwise for positive angles (`90`, `180`, `270`) and counterclockwise for negative angles (`-90`). When verifying pixels with Pillow, note that Pillow's `Image.Transpose.ROTATE_270` equals 90 degrees clockwise (Pillow measures rotation counterclockwise).

```python
import sys

sys.path.insert(0, f"{skill_dir}/scripts")
from pdf_tools import assemble_pdf

report = assemble_pdf(
    [
        ("/workspace/files/depot.pdf", 3, 90),  # original page 3 rotated 90 deg CW
        ("/workspace/files/depot.pdf", 1, 0),  # original page 1 upright
    ],
    "/workspace/artifacts/appendix.pdf",
)
assert report["verified"] is True
assert report["source_pages"] == [3, 1]
```

`assemble_pdf` reopens the written PDF, checks page count, rotation deltas mod 360, embedded text equivalence, and renders both source and output pages via `pdftoppm -png -r 60` to verify image dimensions and mean channel difference (`<= 2.0`).
