---
name: chart-visualization
description: Create a chart, plot, heatmap, or publication figure (PNG or SVG) from data when the deliverable is a visual image artifact, not a conceptual explanation.
---

## Encoding & minimal-cell execution
Do not print `scripts/` source or `references/` files unless stuck; combine compute, plot, save, verify, and `SUBMIT` in minimal cells. Pick an encoding matched to the question (zero baseline for bars; axis units; clear series labels). Before saving, verify plotted bar heights, coordinates, or series against calculated source values **in plotting order** — a correct annotation can sit on a swapped bar.

## Headless Matplotlib & helper API
Import helpers directly:
`sys.path.insert(0, f"{skill_dir}/scripts"); from verify_chart import apply_clean_style, verify_png, verify_svg`
Call `apply_clean_style(svg_text=True)` before importing `pyplot` to set Matplotlib's `Agg` backend, colorblind-safe Okabe-Ito palette, clean spines, white background, and `svg.fonttype = "none"` (keeps SVG `<text>` machine-readable). Use `layout="constrained"` (never mix `tight_layout()`), give annotated bars 15–20% headroom, save under `/workspace/artifacts` (PNG >= 150 DPI by default, or requested SVG), and call `plt.close(fig)`.

## Post-save verification & fallback
- **PNG:** `verify_png(path, min_size=100)` checks Pillow PNG format, dimensions, and nonblank pixel variance.
- **SVG:** `verify_svg(path, expected_labels=..., expected_bars=...)` checks XML `<text>` labels and plotted bar height ratios by x-position.
Use visual review (`llm_query` with the saved PNG) when available/requested to check clipping or overlap; if vision fails or is unavailable, keep the verified artifact and report visual review as unavailable. Return the verified artifact path.
