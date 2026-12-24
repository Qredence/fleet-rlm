---
name: pptx
description: Create PowerPoint (.pptx) briefing decks or update supplied .pptx templates, titles, and embedded charts while preserving layouts, sibling slides, category order, and captions. Use when building or editing a .pptx file; not for standalone PNG/SVG charts.
---

Run these lines as written. Do not print the skill's files.

```python
import sys

skill_dir = active_skills.split("## pptx\nSkill dir: ")[1].split(" (")[0]
sys.path.insert(0, f"{skill_dir}/scripts")
from pptx_tools import inspect_pptx, render_pptx_slides, update_chart_series
# inspect_pptx(path) -> {"slides":[{"slide_index","title","layout","shapes","charts","notes"}]}
# update_chart_series(src, dst, slide_index, {series: [vals]|{cat: val}}, chart_index=0)
```

## Edit a deck

Cell 1: `inspect_pptx(path)`. Cell 2: edit only the target (`run.text` and `update_chart_series` keep styling).

## Build a deck

1. If the request lacks facts, look up the original source. An earlier brief is not one. Outline one message per slide: full-sentence title, evidence, source, gaps. Prefer tables and charts.
2. Open `Presentation(f"{skill_dir}/references/briefing.pptx")`, or the user's deck: print its layouts' `idx`. If drawn on `Blank`, rebuild in the template and say so.
3. `add_slide(deck.slide_layouts.get_by_name(name))`, fill only the slide's `placeholders[idx]`: no text boxes, fonts, sizes, colors. Save often. Template `idx`: 0 title, 9 source file or page:
   - `Title`, `Section`: 1 text. `Bullets`: 1, a line per bullet. `Two columns`: 1, 3 headings; 2, 4 bullets. Never type `•`.
   - `Key numbers`: 1, 3, 5 figures; 2, 4, 6 labels.
   - `Table`: 1 `.insert_table(rows, cols).table`. `Chart`: 1 `.insert_chart(type, data).chart`; label values, no title or gridlines, bars from 0.
4. Reword or split what doesn't fit, never slice it. Delete empty placeholders.

## Verify

Save in `/workspace/artifacts/`. Check text with `inspect_pptx(dst)`. `render_pptx_slides(dst, tmp_dir)` raises if content leaves a slide or overlaps: fix it, never catch it. `untouched=[1, 2]` skips unedited slides.
