# Matplotlib Chart Recipes & Verification Checklist

Use Matplotlib (`Agg` backend), NumPy, Pandas, and `scripts/verify_chart.py`.

## 1. Chart Selection Guide

| Data Question | Recommended Chart | Matplotlib Call | Key Invariant |
| --- | --- | --- | --- |
| Category comparison (<= 8 bars) | Vertical bar | `ax.bar` | Start y-axis at 0; verify bar heights match data order |
| Ranked or long category labels | Horizontal bar | `ax.barh` | Sort ascending so top rank sits at top; start x-axis at 0 |
| Multi-metric category comparison | Grouped bar | `ax.bar(x ± w/2, ...)` | Distinct Okabe-Ito hues + legend + zero baseline |
| Trend over time | Multi-line plot | `ax.plot` | Add threshold with `ax.axhline`; format dates cleanly |
| Two-variable relationship | Scatter plot | `ax.scatter` | Label units; note log scale via `set_xscale("log")` if used |
| Distribution (1 group) | Histogram | `ax.hist` | Add median/mean `ax.axvline`; state bin count |
| Distribution across groups | Boxplot | `ax.boxplot(..., tick_labels=...)` | Disclose sample sizes and dropped NaNs |
| Precomputed matrix / correlation | Annotated heatmap | `ax.imshow` + `fig.colorbar` | Set symmetric `vmin`/`vmax` for diverging values |
| Composition over time | Stacked area | `ax.stackplot` | Place legend outside or in clear whitespace |
| Two aligned time-series scales | Dual stacked panels | `plt.subplots(2, 1, sharex=True)` | Prefer two shared-x panels over dual y-axes |

## 2. Annotated Bar Chart (SVG or PNG)

```python
import sys

sys.path.insert(0, f"{skill_dir}/scripts")
from verify_chart import OKABE_ITO, apply_clean_style, verify_svg

apply_clean_style(svg_text=True)
import matplotlib.pyplot as plt

categories = ["North", "South", "West"]
values = [310, 240, 190]

fig, ax = plt.subplots(figsize=(7, 4.5), layout="constrained")
bars = ax.bar(categories, values, color=OKABE_ITO[0], width=0.55)
ax.set_xlabel("Region")
ax.set_ylabel("Revenue EUR")
ax.set_ylim(0, max(values) * 1.18)

# Verify bar heights match source values in plotting order before labeling
for bar, cat, val in zip(bars, categories, values, strict=True):
    assert abs(bar.get_height() - val) < 1e-9
    ax.text(
        bar.get_x() + bar.get_width() / 2,
        bar.get_height() + max(values) * 0.025,
        f"{cat} {val:g}",
        ha="center",
        va="bottom",
    )

out = "/workspace/artifacts/q1_revenue.svg"
fig.savefig(out, format="svg")
plt.close(fig)

check = verify_svg(
    out,
    expected_labels=["Region", "Revenue EUR", "North 310", "South 240", "West 190"],
    expected_bars={"North": 310, "South": 240, "West": 190},
)
assert check["valid"], check
```

## 3. Grouped Bar Chart & Horizontal Bar Annotations

```python
import numpy as np

x = np.arange(len(services))
width = 0.36
fig, ax = plt.subplots(figsize=(7.5, 4.5), layout="constrained")
b1 = ax.bar(x - width / 2, p50_vals, width, label="p50 (ms)", color=OKABE_ITO[0])
b2 = ax.bar(x + width / 2, p95_vals, width, label="p95 (ms)", color=OKABE_ITO[1])
ax.set_xticks(x, services)
ax.set_ylabel("Latency (ms)")
ax.set_ylim(0, max(p95_vals) * 1.18)
ax.legend()
for container in (b1, b2):
    ax.bar_label(container, padding=3, fmt="%.0f")
```

For horizontal bars (`ax.barh`), place labels slightly past `bar.get_width()` with `ha="left", va="center"` and expand `ax.set_xlim(0, max_val * 1.18)` so right-edge labels never clip.

## 4. Dual-Panel & Time-Series Styling

```python
fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(8, 6), sharex=True, layout="constrained")
ax1.plot(dates, tide_m, color=OKABE_ITO[0], linewidth=2, label="Tide height (m)")
ax1.set_ylabel("Tide Height (m)")
ax2.plot(dates, wind_kt, color=OKABE_ITO[3], linewidth=2, linestyle="--", label="Wind speed (kt)")
ax2.set_ylabel("Wind Speed (kt)")
ax2.set_xlabel("Timestamp")
fig.autofmt_xdate()
```

## 5. Anti-Overlap & Visual Review Fallback Checklist

- Always use `layout="constrained"` (never mix with `plt.tight_layout()`).
- Give bar/line ceilings 15–20% headroom (`set_ylim(0, max_val * 1.18)`) so value labels never touch the top border.
- Run `verify_png(out, min_size=100)` for PNG or `verify_svg(out, ...)` for SVG immediately after `fig.savefig` + `plt.close(fig)`.
- If visual review via `llm_query` is requested or available, call it once on the saved PNG to check clipping/overlap; if vision fails or is unavailable, keep the verified artifact and explicitly report `visual_review: "unavailable"`.
