---
name: pptx
description: Create PowerPoint (.pptx) briefing decks or update supplied .pptx templates, titles, and embedded charts while preserving layouts, sibling slides, category order, and captions. Use when building or editing a .pptx file; not for standalone PNG/SVG charts.
---

Import helpers directly (`skill_dir` = `Skill dir:` above); **do not print `scripts/` or `references/` unless a call errors**. Inspect in cell 1, then edit/create, verify, and `SUBMIT` in cell 2.

```python
sys.path.insert(0, f"{skill_dir}/scripts")
from pptx_tools import inspect_pptx, render_pptx_slides, update_chart_series
# inspect_pptx(path) -> {"slide_count","slides":[{"slide_index","title","layout","shapes","charts","notes"}]}
# update_chart_series(src, dst, slide_index, {series: [vals]|{cat: val}}, chart_index=0) -> {"destination","slide_count","categories","series"}
# render_pptx_slides(pptx_path, out_dir, dpi=150) -> {"pdf_path","slide_count","all_nonblank","slides"}
```

## Inspect and edit existing decks

1. Call `inspect_pptx(path)` to map 0-based slide indices, titles, shapes, embedded chart categories/series, and appendix slides.
2. Edit only the target slide/shape with `python-pptx`, preserving sibling slides, captions, notes, and layouts (`run.text` keeps run styling).
3. For embedded charts, call `update_chart_series(...)` (rebuilds `CategoryChartData` preserving category order, captions, and sibling slides, and verifies on reopen). Save under `/workspace/artifacts/`.

## Create new briefing decks

1. Build slides in requested order with a takeaway title, supporting figure, source citation, and unresolved gaps inside slide bounds under `/workspace/artifacts/`.

## Verify before submitting

1. Reopen with `inspect_pptx(dst)` to confirm slide count, order, titles, chart values/categories, captions, and sibling slides.
2. Run `render_pptx_slides(dst, tmp_dir)` (isolated LibreOffice -> PDF -> PNG nonblank check) and verify `pypdf` per-slide text, then `SUBMIT(answer, [artifact_path])`.
