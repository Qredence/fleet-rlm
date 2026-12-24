# python-pptx Briefing and Chart Editing Patterns

Patterns for building and revising `.pptx` presentations with `python-pptx`, LibreOffice (`soffice`), and Poppler (`pdftoppm`, `pdftotext`).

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

## 3. Building a Deck

Write the outline before any code: one message per slide, as a sentence the reader could repeat, with the evidence that supports it, its source, and what is still unknown. Pick the layout that shows that evidence best. If the user asked for a number of slides, that number wins; otherwise open with a `Title` slide and use `Section` slides only in a long deck.

Start from the user's deck when there is one, so the new slides match it; list `deck.slide_layouts` and each layout's `placeholders` to learn its indices. If its slides are drawn on `Blank` layouts, there is no design to reuse: rebuild them from the template and tell the user. Otherwise start from `references/briefing.pptx`, whose fonts, sizes, colors, and slide numbers are already set:

| Layout | Placeholders besides 0 (title) and 9 (source) | Holds about |
| --- | --- | --- |
| `Title` | 1 audience, scope, and date | a 3-line title |
| `Section` | 1 what the section shows | a 2-line title |
| `Bullets` | 1 points | 6 points of one or two lines |
| `Two columns` | 1, 3 one-line headings; 2, 4 points | 5 points a side |
| `Table` | 1 table | 12 one-line rows, header included |
| `Chart` | 1 chart | 1 chart, 8 categories |
| `Key numbers` | 1, 3, 5 figures; 2, 4, 6 labels | exactly 3 figures of up to 8 characters |

```python
from pptx import Presentation
from pptx.chart.data import CategoryChartData
from pptx.enum.chart import XL_CHART_TYPE

deck = Presentation(f"{skill_dir}/references/briefing.pptx")


def add(layout, title, source):
    slide = deck.slides.add_slide(deck.slide_layouts.get_by_name(layout))
    slide.shapes.title.text = title
    slide.placeholders[9].text = f"Source: {source}"
    return slide


slide = add(
    "Bullets", "Two of the 42 crates shipped are still unaccounted for", "Intake log, section 4"
)
slide.placeholders[1].text = "40 crates were confirmed on arrival\nThe other 2 await inspection"
slide.placeholders[1].text_frame.paragraphs[1].level = 1  # detail under the point above

rows = [("Depot", "Shipped", "Received"), ("North", 42, 40), ("South", 17, 17)]
slide = add("Table", "Only the north depot has a gap", "Dispatch and intake logs")
table = slide.placeholders[1].insert_table(len(rows), len(rows[0])).table
for r, row in enumerate(rows):
    for c, value in enumerate(row):
        table.cell(r, c).text = str(value)

data = CategoryChartData()
data.categories = ["Shipped", "Received"]
data.add_series("Crates", (42, 40))
slide = add("Chart", "Two crates went missing between the depots", "Dispatch and intake logs")
chart = slide.placeholders[1].insert_chart(XL_CHART_TYPE.COLUMN_CLUSTERED, data).chart
chart.has_title = False  # the slide title already says it
chart.plots[0].has_data_labels = True  # so the value axis and its gridlines can go
chart.value_axis.visible = chart.value_axis.has_major_gridlines = False
chart.value_axis.minimum_scale = 0  # otherwise 42 can look three times as tall as 40

deck.save("/workspace/artifacts/briefing.pptx")
```

- `insert_table` takes a row count and a column count, and each cell takes one string. A string passed where rows are expected becomes one row per character.
- Column widths must still add up to the width of the placeholder: `table.columns[0].width`.
- `Bullets`, `Table`, and `Chart` cover most evidence. Do not draw text boxes or set fonts, sizes, or colors.
- Delete a placeholder you leave empty: `shape._element.getparent().remove(shape._element)`.

## 4. Layout Check and Rendering

`render_pptx_slides` measures every word and shape before it renders. It raises one error that lists each slide where text or a shape leaves the slide, or where text overlaps other text:

```python
import tempfile

with tempfile.TemporaryDirectory() as tmp:
    rendered = render_pptx_slides("/workspace/artifacts/briefing.pptx", tmp)
    assert rendered["slide_count"] == len(deck.slides)
```

- Fix a slide by rewording it or by moving part of it to a second slide with its own message. Do not slice strings or shrink the text.
- In a supplied deck, list the slides you did not change, counted from 1, so that their own flaws do not stop you: `render_pptx_slides(path, tmp, untouched=[1, 3])`.
- `rendered["pdf_path"]` works with `pypdf`, and `rendered["slides"]` holds the PNG paths.
