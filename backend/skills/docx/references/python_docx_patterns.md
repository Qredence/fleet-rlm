# python-docx Authoring and Editing Patterns

Patterns for creating and updating `.docx` files using `python-docx`, Pillow, LibreOffice (`soffice`), and Poppler (`pdftoppm`).

## 1. Preserving Run Formatting on Edits

In WordprocessingML, a single paragraph holds multiple `<w:r>` runs with independent bold, italic, underline, color, and font settings. Assigning `paragraph.text = "..."` deletes all existing runs and creates one unstyled run.

Use `replace_run_text` from `scripts/docx_tools.py` (or edit `run.text` directly):

```python
import sys

sys.path.insert(0, f"{skill_dir}/scripts")
from docx_tools import inspect_docx, replace_run_text, render_docx_pages

info = inspect_docx("/workspace/files/status.docx")
replace_run_text(
    "/workspace/files/status.docx",
    "/workspace/artifacts/status-final.docx",
    {"40": "41"},  # also safe with {"40 crates": "41 crates"} — minimal span keeps italic " crates"
)
```

Verify the saved runs on reopen:

```python
from docx import Document

doc = Document("/workspace/artifacts/status-final.docx")
runs = doc.paragraphs[1].runs
assert doc.paragraphs[0].style.name == "Heading 1"
assert doc.paragraphs[1].text == "Confirmed intake: 41 crates"
assert any("41" in r.text and r.bold for r in runs)
assert any("crates" in r.text and r.italic for r in runs)
```

## 2. Creating Structured Reports with Native Styles

Use native styles so headings, tables, and page breaks convert cleanly to PDF and remain editable in Word:

```python
from docx import Document
from docx.shared import Inches, Pt

doc = Document()
doc.add_heading("Depot Operations Summary", level=0)  # Title style
doc.add_heading("Key Counts", level=1)  # Heading 1 style

p = doc.add_paragraph()
p.add_run("Dispatched: ").bold = True
p.add_run("42 crates (Dispatch log, section 2).")

table = doc.add_table(rows=3, cols=3)
table.style = "Table Grid"
headers = ["Stage", "Count", "Source"]
rows = [
    ["Shipped", "42 crates", "Dispatch log, section 2"],
    ["Received", "40 crates", "Intake log, section 4"],
]
for idx, text in enumerate(headers):
    cell = table.rows[0].cells[idx]
    cell.paragraphs[0].add_run(text).bold = True
for r_idx, row_vals in enumerate(rows, start=1):
    for c_idx, val in enumerate(row_vals):
        table.rows[r_idx].cells[c_idx].text = val

widths = [Inches(1.8), Inches(1.6), Inches(3.1)]
for row in table.rows:
    for cell, width in zip(row.cells, widths, strict=True):
        cell.width = width

doc.add_heading("Open Uncertainty", level=1)
doc.add_paragraph("Two crates remain unconfirmed pending intake reconciliation.")
doc.save("/workspace/artifacts/depot.docx")
```

## 3. Isolated LibreOffice Visual Verification

Always pass `-env:UserInstallation=file://<tempdir>` to `soffice` so parallel sandboxes never collide on profile locks:

```python
import tempfile
from pypdf import PdfReader

with tempfile.TemporaryDirectory() as tmp:
    render = render_docx_pages("/workspace/artifacts/depot.docx", tmp, dpi=150)
    assert render["page_count"] == 1
    assert render["all_nonblank"] is True
    pdf_text = "\n".join(p.extract_text() or "" for p in PdfReader(render["pdf_path"]).pages)
    assert "42" in pdf_text and "40" in pdf_text
```

### Visual Checklist
- Expected page count (no accidental overflow onto a near-blank trailing page).
- Every required heading, figure, citation, and table cell appears in the rendered PDF text.
- Styled runs retained (`bold`/`italic`), and removed draft values do not appear anywhere in paragraphs or tables.
