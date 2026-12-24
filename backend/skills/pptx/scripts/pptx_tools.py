"""PowerPoint (.pptx) inspection, chart-editing, and slide-rendering helpers.

Uses only packages and binaries shipped in the Fleet Daytona sandbox:
`python-pptx`, LibreOffice (`soffice`), and Poppler (`pdftoppm`, `pdftotext`).
"""

from __future__ import annotations

import argparse
import html
import json
import math
import os
import re
import subprocess
import tempfile
from collections.abc import Collection, Mapping, Sequence
from itertools import combinations
from pathlib import Path
from typing import Any

_C_NS = "{http://schemas.openxmlformats.org/drawingml/2006/chart}"
_EMU = 914400  # per inch


def _extract_category_levels(plot: Any) -> list[list[tuple[int, str]]]:
    """Extract bottom-up `<c:multiLvlStrRef>` levels from a chart plot XML element, if present."""
    plot_el = getattr(plot, "_element", None)
    if plot_el is None:
        return []
    cache = plot_el.find(f".//{_C_NS}multiLvlStrRef/{_C_NS}multiLvlStrCache")
    if cache is None:
        return []
    levels: list[list[tuple[int, str]]] = []
    for lvl in cache.findall(f"{_C_NS}lvl"):
        pts: list[tuple[int, str]] = []
        for pt in lvl.findall(f"{_C_NS}pt"):
            idx_attr = pt.get("idx")
            val_el = pt.find(f"{_C_NS}v")
            if idx_attr is None:
                continue
            pts.append((int(idx_attr), (val_el.text or "") if val_el is not None else ""))
        pts.sort(key=lambda item: item[0])
        if pts:
            levels.append(pts)
    return levels


def _populate_multilevel_categories(
    levels: Sequence[Sequence[tuple[int, str]]],
    leaf_count: int,
    parent: Any,
    *,
    level_idx: int | None = None,
    start: int = 0,
    end: int | None = None,
) -> None:
    """Populate `CategoryChartData.categories` from bottom-up `<c:lvl>` entries."""
    cur_level = len(levels) - 1 if level_idx is None else level_idx
    stop = leaf_count if end is None else end
    entries = [(idx, label) for idx, label in levels[cur_level] if start <= idx < stop]
    for pos, (idx, label) in enumerate(entries):
        next_stop = entries[pos + 1][0] if pos + 1 < len(entries) else stop
        node = (
            parent.add_category(label)
            if hasattr(parent, "add_category")
            else parent.add_sub_category(label)
        )
        if cur_level > 0:
            _populate_multilevel_categories(
                levels,
                leaf_count,
                node,
                level_idx=cur_level - 1,
                start=idx,
                end=next_stop,
            )


def _apply_chart_categories(
    chart_data: Any,
    flat_categories: Sequence[str],
    levels: Sequence[Sequence[tuple[int, str]]],
) -> None:
    if len(levels) > 1 and flat_categories:
        _populate_multilevel_categories(levels, len(flat_categories), chart_data)
    else:
        chart_data.categories = list(flat_categories)


def resolve_chart_series_updates(
    categories: Sequence[str],
    existing_series: Sequence[tuple[str, Sequence[Any]]],
    series_updates: Mapping[str, Sequence[Any] | Mapping[str, Any]],
) -> list[tuple[str, list[Any]]]:
    """Merge chart series updates while preserving original category and series order.

    Each entry in `series_updates` maps an existing series name to either:
    - a full sequence of values aligned 1:1 with `categories`, or
    - a dict mapping specific category labels to updated numeric values (retaining others).
    """
    existing_names = {name for name, _ in existing_series}
    unknown = set(series_updates) - existing_names
    if unknown:
        raise KeyError(
            f"Unknown series {sorted(unknown)}; available series: {sorted(existing_names)}"
        )

    cat_list = list(categories)
    resolved: list[tuple[str, list[Any]]] = []
    for name, values in existing_series:
        current = list(values)
        if name not in series_updates:
            resolved.append((name, current))
            continue

        update = series_updates[name]
        if isinstance(update, Mapping):
            unknown_cats = set(update) - set(cat_list)
            if unknown_cats:
                raise KeyError(
                    f"Unknown categories {sorted(unknown_cats)} for series {name!r}; "
                    f"available categories: {cat_list}"
                )
            updated = [
                update[cat] if cat in update else current[idx] for idx, cat in enumerate(cat_list)
            ]
        else:
            updated = list(update)
            if len(updated) != len(cat_list):
                raise ValueError(
                    f"Series {name!r} expects {len(cat_list)} values for categories "
                    f"{cat_list}, got {len(updated)}"
                )
        resolved.append((name, updated))
    return resolved


def inspect_pptx(path: str | Path) -> dict[str, Any]:
    """Return structured JSON describing slides, titles, text shapes, charts, tables, and notes."""
    from pptx import Presentation

    source = Path(path)
    if not source.is_file():
        raise FileNotFoundError(f"PPTX not found: {source}")

    deck = Presentation(str(source))
    slides_info = []
    for s_idx, slide in enumerate(deck.slides):
        title_shape = slide.shapes.title
        title_text = title_shape.text if title_shape is not None else None
        shapes_info = []
        charts_info = []
        chart_idx = 0
        for sh_idx, shape in enumerate(slide.shapes):
            entry: dict[str, Any] = {
                "index": sh_idx,
                "name": shape.name,
                "shape_type": str(shape.shape_type),
                "has_text_frame": shape.has_text_frame,
                "has_chart": shape.has_chart,
                "has_table": shape.has_table,
                "text": shape.text if shape.has_text_frame else "",
            }
            if shape.has_chart:
                chart = shape.chart
                categories = [c.label for c in chart.plots[0].categories] if chart.plots else []
                series = [{"name": ser.name, "values": list(ser.values)} for ser in chart.series]
                charts_info.append(
                    {
                        "chart_index": chart_idx,
                        "shape_name": shape.name,
                        "chart_type": str(chart.chart_type),
                        "categories": categories,
                        "series": series,
                    }
                )
                chart_idx += 1
            if shape.has_table:
                entry["table_rows"] = [
                    [cell.text for cell in row.cells] for row in shape.table.rows
                ]
            shapes_info.append(entry)

        notes_text = ""
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame is not None:
            notes_text = slide.notes_slide.notes_text_frame.text

        slides_info.append(
            {
                "slide_index": s_idx,
                "slide_number": s_idx + 1,
                "layout": slide.slide_layout.name if slide.slide_layout is not None else None,
                "title": title_text,
                "shapes": shapes_info,
                "charts": charts_info,
                "notes": notes_text,
            }
        )

    return {
        "path": str(source),
        "slide_count": len(slides_info),
        "slide_width_in": round(deck.slide_width.inches, 2) if deck.slide_width else None,
        "slide_height_in": round(deck.slide_height.inches, 2) if deck.slide_height else None,
        "slides": slides_info,
    }


def update_chart_series(
    src: str | Path,
    dst: str | Path,
    slide_index: int,
    series_updates: Mapping[str, Sequence[Any] | Mapping[str, Any]],
    chart_index: int = 0,
) -> dict[str, Any]:
    """Update an embedded chart's series, preserving categories, captions, and sibling slides."""
    from pptx import Presentation
    from pptx.chart.data import CategoryChartData

    source = Path(src)
    if not source.is_file():
        raise FileNotFoundError(f"PPTX not found: {source}")

    deck = Presentation(str(source))
    if not 0 <= slide_index < len(deck.slides):
        raise IndexError(
            f"slide_index {slide_index} out of range for deck with {len(deck.slides)} slides"
        )

    slide = deck.slides[slide_index]
    charts = [shape.chart for shape in slide.shapes if shape.has_chart]
    if not 0 <= chart_index < len(charts):
        raise IndexError(
            f"chart_index {chart_index} out of range for slide {slide_index} "
            f"with {len(charts)} chart(s)"
        )

    chart = charts[chart_index]
    plot = chart.plots[0]
    categories = [c.label for c in plot.categories]
    category_levels = _extract_category_levels(plot)
    existing_series = [(ser.name, list(ser.values)) for ser in chart.series]
    merged_series = resolve_chart_series_updates(categories, existing_series, series_updates)

    chart_data = CategoryChartData()
    _apply_chart_categories(chart_data, categories, category_levels)
    for name, values in merged_series:
        chart_data.add_series(name, values)
    chart.replace_data(chart_data)

    destination = Path(dst)
    destination.parent.mkdir(parents=True, exist_ok=True)
    deck.save(str(destination))

    # Reopen and verify updated chart values, category order/hierarchy, and slide count.
    reopened = Presentation(str(destination))
    reopened_charts = [
        shape.chart for shape in reopened.slides[slide_index].shapes if shape.has_chart
    ]
    verified_chart = reopened_charts[chart_index]
    verified_plot = verified_chart.plots[0]
    verified_categories = [c.label for c in verified_plot.categories]
    verified_levels = _extract_category_levels(verified_plot)
    verified_series = [
        {"name": ser.name, "values": list(ser.values)} for ser in verified_chart.series
    ]
    if verified_categories != categories:
        raise RuntimeError(
            f"Category order changed on reopen: expected {categories}, got {verified_categories}"
        )
    if len(category_levels) > 1 and verified_levels != category_levels:
        raise RuntimeError(
            "Category hierarchy changed on reopen: "
            f"expected {category_levels}, got {verified_levels}"
        )

    return {
        "source": str(source),
        "destination": str(destination),
        "slide_index": slide_index,
        "chart_index": chart_index,
        "slide_count": len(reopened.slides),
        "categories": verified_categories,
        "series": verified_series,
    }


def build_soffice_pdf_cmd(source: Path, out_dir: Path, profile_dir: Path) -> list[str]:
    """Build a headless LibreOffice PDF conversion command with an isolated user profile."""
    return [
        "soffice",
        f"-env:UserInstallation={profile_dir.as_uri()}",
        "--headless",
        "--norestore",
        "--convert-to",
        "pdf",
        "--outdir",
        str(out_dir),
        str(source),
    ]


def _run(cmd: list[str], timeout: int) -> str:
    fonts = Path(__file__).with_name("fonts.conf")
    env = {"SAL_USE_VCLPLUGIN": "svp", **os.environ, "FONTCONFIG_FILE": str(fonts)}
    return subprocess.run(
        cmd, capture_output=True, text=True, env=env, check=True, timeout=timeout
    ).stdout


def _shape_box(shape: Any) -> list[float] | None:
    """Return the left, top, right, and bottom of a shape in inches, allowing for its rotation."""
    if None in (shape.left, shape.top, shape.width, shape.height):
        return None
    turn = math.radians(shape.rotation)
    sin, cos = abs(math.sin(turn)), abs(math.cos(turn))
    half_w = (shape.width * cos + shape.height * sin) / 2
    half_h = (shape.width * sin + shape.height * cos) / 2
    x, y = shape.left + shape.width / 2, shape.top + shape.height / 2
    return [side / _EMU for side in (x - half_w, y - half_h, x + half_w, y + half_h)]


def _covers(a: Sequence[float], b: Sequence[float]) -> bool:
    """Tell words on top of each other from tightly set lines and letter-spaced words."""
    wide = min(a[2], b[2]) - max(a[0], b[0])
    high = min(a[3], b[3]) - max(a[1], b[1])
    return wide > 0.5 * min(a[2] - a[0], b[2] - b[0]) and high > 0.3 * min(a[3] - a[1], b[3] - b[1])


def find_layout_problems(
    pptx_path: str | Path, work_dir: Path, *, untouched: Collection[int] = (), timeout: int = 60
) -> list[str]:
    """Describe every slide with an empty placeholder, content past an edge, or overlapping text.

    A page cuts off whatever leaves it, so words are measured on a temporary copy that has the same
    shapes on a larger canvas.
    """
    from pptx import Presentation

    deck = Presentation(str(pptx_path))
    width, height = deck.slide_width, deck.slide_height
    shapes = [
        [(f"shape {s.name!r}", box) for s in slide.shapes if (box := _shape_box(s))]
        for slide in deck.slides
    ]
    empty = [
        [
            box.placeholder_format.idx
            for box in slide.placeholders
            if box.has_text_frame and not box.text_frame.text.strip()
        ]
        for slide in deck.slides
    ]

    margin = min(10 * _EMU, (56 * _EMU - max(width, height)) // 2)  # 56 in is the largest slide
    deck.slide_width, deck.slide_height = width + 2 * margin, height + 2 * margin
    layouts = [part for m in deck.slide_masters for part in (m, *m.slide_layouts)]
    for part in (*deck.slides, *layouts):
        for off in part._element.xpath(
            ".//a:off[count(ancestor::p:grpSp) = count(../parent::p:grpSpPr)]"  # not inside a group
        ):
            off.x, off.y = off.x + margin, off.y + margin
    for slide in deck.slides:
        slide._element.set("showMasterSp", "0")  # the template's own artwork and notes
        slide._element.set("show", "1")  # a hidden slide would get no page
    canvas = work_dir / "canvas.pptx"
    deck.save(str(canvas))
    _run(build_soffice_pdf_cmd(canvas, work_dir, work_dir / "profile"), timeout)
    pdf = str(canvas.with_suffix(".pdf"))
    pages = _run(["pdftotext", "-raw", "-bbox", "-nodiag", pdf, "-"], timeout).split("<page ")[1:]

    problems = []
    for number, (boxes, blanks, page) in enumerate(zip(shapes, empty, pages, strict=True), start=1):
        if number in untouched:
            continue
        words = [
            (f"text {html.unescape(word)!r}", [float(v) / 72 - margin / _EMU for v in box])
            for *box, word in re.findall(
                r'<word xMin="(.+?)" yMin="(.+?)" xMax="(.+?)" yMax="(.+?)">(.*?)</word>', page
            )
        ]
        worst: dict[str, tuple[float, str]] = {}
        for name, (left, top, right, bottom) in (*boxes, *words):
            for edge, past in (
                ("left", -left),
                ("top", -top),
                ("right", right - width / _EMU),
                ("bottom", bottom - height / _EMU),
            ):
                if past > max(0.05, worst.get(edge, (0.0, ""))[0]):
                    worst[edge] = past, name
        found = [f"{name} is {past:.1f} in past the {e} edge" for e, (past, name) in worst.items()]
        if blanks:
            found.append(f"placeholders {blanks} are empty")
        pairs = [(a, b) for (a, box), (b, other) in combinations(words, 2) if _covers(box, other)]
        if pairs:
            a, b = max(pairs, key=lambda pair: min(map(len, pair)))
            found.append(f"{a} overlaps {b} ({len(pairs)} overlaps)")
        if found:
            problems.append(f"slide {number}: {'; '.join(found)}")
    return problems


def render_pptx_slides(
    pptx_path: str | Path,
    out_dir: str | Path,
    dpi: int = 150,
    *,
    untouched: Collection[int] = (),
    timeout: int = 60,
) -> dict[str, Any]:
    """Check the layout of a `.pptx`, then render it to a PDF and one PNG per slide.

    `untouched` holds the 1-based numbers of supplied slides to leave out of the check because
    they were not changed.
    """
    source = Path(pptx_path)
    if not source.is_file():
        raise FileNotFoundError(f"PPTX not found: {source}")

    destination = Path(out_dir)
    destination.mkdir(parents=True, exist_ok=True)
    pdf_path = destination / f"{source.stem}.pdf"
    for stale in (pdf_path, *destination.glob("slide-*.png")):
        stale.unlink(missing_ok=True)

    with tempfile.TemporaryDirectory(prefix="pptx-render-") as work:
        problems = find_layout_problems(source, Path(work), untouched=untouched, timeout=timeout)
        if problems:
            raise ValueError(
                "Reword the text or split the slide, and fill or delete the slide's own "
                "placeholders that are empty, then render again. In a supplied deck, "
                "untouched=[...] skips slides that were already like this.\n" + "\n".join(problems)
            )
        _run(build_soffice_pdf_cmd(source, destination, Path(work) / "profile"), timeout)

    if not pdf_path.is_file():
        raise RuntimeError(f"LibreOffice did not produce expected PDF: {pdf_path}")
    _run(["pdftoppm", "-png", "-r", str(dpi), str(pdf_path), str(destination / "slide")], timeout)
    slides = [str(png) for png in sorted(destination.glob("slide-*.png"))]
    return {
        "source": str(source),
        "pdf_path": str(pdf_path),
        "slide_count": len(slides),
        "slides": slides,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Inspect, edit, and render PowerPoint decks.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_inspect = subparsers.add_parser("inspect", help="Inspect slides, titles, shapes, and charts.")
    p_inspect.add_argument("pptx_path")

    p_chart = subparsers.add_parser("update-chart", help="Update an embedded chart's series.")
    p_chart.add_argument("src")
    p_chart.add_argument("dst")
    p_chart.add_argument("--slide-index", type=int, required=True, help="0-based slide index")
    p_chart.add_argument("--chart-index", type=int, default=0, help="0-based chart index")
    p_chart.add_argument(
        "--series-json",
        required=True,
        help="JSON object mapping series name to value list or {category: value} dict",
    )

    p_render = subparsers.add_parser("render", help="Check the layout, then render PDF and PNGs.")
    p_render.add_argument("pptx_path")
    p_render.add_argument("out_dir")
    p_render.add_argument("--dpi", type=int, default=150)
    p_render.add_argument(
        "--untouched", type=int, nargs="*", default=[], help="1-based slides not to check"
    )

    args = parser.parse_args(argv)
    if args.command == "inspect":
        payload = inspect_pptx(args.pptx_path)
    elif args.command == "update-chart":
        updates = json.loads(args.series_json)
        if not isinstance(updates, dict):
            raise ValueError("--series-json must be a JSON object")
        payload = update_chart_series(
            args.src,
            args.dst,
            args.slide_index,
            updates,
            chart_index=args.chart_index,
        )
    else:
        payload = render_pptx_slides(
            args.pptx_path, args.out_dir, dpi=args.dpi, untouched=args.untouched
        )

    print(json.dumps(payload, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
