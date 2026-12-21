---
name: chart-visualization
description: Create a chart, plot, heatmap, or publication figure (PNG or SVG) from data when the deliverable is a visual image artifact, not a conceptual explanation.
---

## Encoding & data fidelity
Pick an encoding that answers the question (zero baseline for bars; axis units; clear series labels). Before saving, verify plotted bar heights, point coordinates, or line series against the calculated source values **in plotting order** — a correct label can sit on a swapped bar.

## Headless Matplotlib rendering
Use Matplotlib's `Agg` backend and `layout="constrained"` (never mix `tight_layout()`). Add `<skill_dir>/scripts` to `sys.path` and call `verify_chart.apply_clean_style(svg_text=True)` for colorblind-safe Okabe-Ito defaults, clean spines, white backgrounds, and `svg.fonttype = "none"` so SVG `<text>` stays machine-readable. Give annotated bars 15–20% headroom so labels never clip. Save under `/workspace/artifacts` (PNG >= 150 DPI by default, or requested SVG) and call `plt.close(fig)`.

## Post-save verification & fallback
Verify immediately via `scripts/verify_chart.py`:
- **PNG:** `verify_png(path, min_size=100)` reopens with Pillow to confirm PNG format, minimum size, and nonblank pixel variance.
- **SVG:** `verify_svg(path, expected_labels=..., expected_bars=...)` checks XML `<text>` labels and plotted bar patch height ratios by x-position.

Use visual review (`llm_query` with the saved PNG) when available or requested to check clipping/overlap; if vision fails or is unavailable, keep the verified artifact and report visual review as unavailable. Return the verified artifact path. See `references/chart_recipes.md`.
