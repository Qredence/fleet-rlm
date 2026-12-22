# python-pptx Briefing and Chart Editing Patterns

Patterns for building and revising `.pptx` presentations with `python-pptx`, Pillow, LibreOffice (`soffice`), and Poppler (`pdftoppm`).

## 1. Updating an Embedded Chart Safely

Never replace an editable native chart with a static image when updating numbers. Use `update_chart_series` from `scripts/pptx_tools.py` so `CategoryChartData` preserves original category order, captions, and sibling slides:

```python
import sys

sys.path.insert(0, f"{skill_dir}/scripts")
from pptx_tools import inspect_pptx, update_chart_series, render_pptx_slides

info = inspect_pptx("/workspace/files/throughput.pptx")
# Pass either full list aligned to existing categories OR a {category: value} dict:
result = update_chart_series(
    "/workspace/files/throughput.pptx",
    "/workspace/artifacts/throughput-final.pptx",
    slide_index=0,
    series_updates={"Crates": {"Received": 40}},
    chart_index=0,
)
assert result["categories"] == ["Shipped", "Received"]
assert result["series"] == [{"name": "Crates", "values": [42, 40]}]
```

## 2. Targeted Title and Text Edits (Preserving Sibling Slides)

```python
from pptx import Presentation

deck = Presentation("/workspace/files/template.pptx")
title_tf = deck.slides[0].shapes.title.text_frame
if title_tf.paragraphs and title_tf.paragraphs[0].runs:
    title_tf.paragraphs[0].runs[0].text = "Dispatch update"
    for extra in title_tf.paragraphs[0].runs[1:]:
        extra.text = ""
else:
    deck.slides[0].shapes.title.text = "Dispatch update"

deck.save("/workspace/artifacts/updated.pptx")
```

Verify every slide after reopening:
- Slide count unchanged.
- Target slide carries the new title/figures and original source caption.
- Appendix or sibling slides remain byte-equivalent in text and layout.

## 3. Building a Structured Briefing Deck

Give each slide one clear takeaway title, key supporting figure(s), and an explicit source footer:

```python
from pptx import Presentation
from pptx.util import Inches, Pt

deck = Presentation()
layout = deck.slide_layouts[1]  # Title and Content

slide1 = deck.slides.add_slide(layout)
slide1.shapes.title.text = "Dispatch: 42 crates shipped"
tf1 = slide1.placeholders[1].text_frame
tf1.text = "42 crates dispatched according to Dispatch log, section 2."
p1 = tf1.add_paragraph()
p1.text = "Source: Dispatch log, section 2"
p1.font.size = Pt(14)

slide2 = deck.slides.add_slide(layout)
slide2.shapes.title.text = "Intake: 40 crates received (2 unconfirmed)"
tf2 = slide2.placeholders[1].text_frame
tf2.text = "40 crates confirmed received in Intake log, section 4."
p2 = tf2.add_paragraph()
p2.text = "Unresolved gap: 2 crates remain unconfirmed pending inspection."
p3 = tf2.add_paragraph()
p3.text = "Source: Intake log, section 4"
p3.font.size = Pt(14)

deck.save("/workspace/artifacts/briefing.pptx")
```

## 4. Isolated LibreOffice Render and Overflow Verification

```python
import tempfile
from pypdf import PdfReader

with tempfile.TemporaryDirectory() as tmp:
    rendered = render_pptx_slides("/workspace/artifacts/briefing.pptx", tmp, dpi=150)
    assert rendered["slide_count"] == 2
    assert rendered["all_nonblank"] is True
    pages = [p.extract_text() or "" for p in PdfReader(rendered["pdf_path"]).pages]
    assert "42" in pages[0]
    assert "40" in pages[1]
```

### Overflow & QA Checklist
- Slide count in rendered PDF equals `len(deck.slides)`.
- Every rendered PNG passes `nonblank == True` and `min(width, height) >= 100`.
- Keep text boxes inside slide bounds with comfortable margins (`left >= 0.5"`, `left + width <= slide_width - 0.5"`, `top + height <= slide_height - 0.4"`).
- Enable `text_frame.word_wrap = True` on custom text boxes so long lines never clip off the right edge.
