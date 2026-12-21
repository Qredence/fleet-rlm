---
name: pptx
description: Create PowerPoint (.pptx) briefing decks or update supplied .pptx templates, titles, and embedded charts while preserving layouts, sibling slides, category order, and captions. Use when building or editing a .pptx file; not for standalone PNG/SVG charts.
---

Use `<skill_dir>/scripts/pptx_tools.py` (`sys.path.insert(0, f"{skill_dir}/scripts")` or CLI, where `skill_dir` is `Skill dir:` above).

## Inspect and edit existing decks

1. Call `inspect_pptx(path)` first to map 0-based slide indices, layouts, titles, text shapes, embedded chart categories/series, and appendix slides.
2. Open templates with `python-pptx` and change only the target slide or shape, preserving sibling slides, source captions, notes, and layouts. Update `run.text` rather than `text_frame.text` when keeping run styles intact.
3. For embedded charts, call `update_chart_series(src, dst, slide_index, series_updates, chart_index=0)` from `scripts/pptx_tools.py` — rebuilds `CategoryChartData` preserving category order, captions, and sibling slides, then reopens to verify. Save under `/workspace/artifacts/`.

## Create new briefing decks

1. Map each topic to its requested slide order with a concise takeaway title, supporting figure, and source citation; explicitly flag unresolved gaps. Keep shapes inside slide bounds and save under `/workspace/artifacts/`.

## Verify before submitting

1. Reopen with `inspect_pptx(dst)` to confirm slide count, order, titles, figures, chart categories/values, captions, and unchanged sibling slides.
2. Run `render_pptx_slides(dst, tmp_dir)` (isolated LibreOffice -> PDF -> `pdftoppm -png` + Pillow nonblank checks) and verify `pypdf` text on each rendered PDF page matches expected tokens without overflow or blank slides.

See `<skill_dir>/references/deck_patterns.md` for layout rules, chart updates, and overflow checks. Finish with `SUBMIT(answer, [artifact_path])`.
