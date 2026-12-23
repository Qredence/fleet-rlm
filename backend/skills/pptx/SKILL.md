---
name: pptx
description: Create PowerPoint (.pptx) briefing decks or update supplied .pptx templates, titles, and embedded charts while preserving layouts, sibling slides, category order, and captions. Use when building or editing a .pptx file; not for standalone PNG/SVG charts.
---

Run these lines as written. Do not print the skill's files unless a call errors.

```python
import sys

skill_dir = active_skills.split("## pptx\nSkill dir: ")[1].split(" (")[0]
sys.path.insert(0, f"{skill_dir}/scripts")
from pptx_tools import inspect_pptx, render_pptx_slides, update_chart_series
# inspect_pptx(path) -> {"slides":[{"slide_index","title","layout","shapes","charts","notes"}]}
# update_chart_series(src, dst, slide_index, {series: [vals]|{cat: val}}, chart_index=0)
```

## Edit a deck

Cell 1: `inspect_pptx(path)`. Cell 2: edit only the target (`run.text` and `update_chart_series` keep styling and order), then verify.

## Build a deck

1. Outline one message per slide: a full-sentence title, its evidence, source, and gaps. Prefer tables, charts, and figures to bullets.
2. Open `Presentation(f"{skill_dir}/references/briefing.pptx")`, or the user's deck. If theirs is drawn on `Blank`, rebuild it in the template and say so.
3. `add_slide(deck.slide_layouts.get_by_name(name))`, fill only `placeholders[idx]`: no text boxes, fonts, sizes, or colors. Save every few slides. Always 0 title and 9 source file or page, then:
   - `Title`, `Section`, `Bullets`: 1 text. `Two columns`: 1, 3 headings; 2, 4 text. The layout adds bullets: never type `•`.
   - `Key numbers`: 1, 3, 5 figures; 2, 4, 6 labels.
   - `Table`: 1 `.insert_table(rows, cols).table`. `Chart`: 1 `.insert_chart(type, data).chart`; label values, no title or gridlines, bars from 0.
4. Reword or split what does not fit, never slice it. Delete empty placeholders.

## Verify

Save in `/workspace/artifacts/`. `render_pptx_slides(dst, tmp_dir)` raises if content leaves a slide or overlaps: fix the slides it lists, never catch it. `untouched=[1, 2]` skips slides you left alone. Then `SUBMIT(answer, [dst])`.
