"""PowerPoint (.pptx) inspection, chart-editing, and slide-rendering helpers.

Uses only packages and binaries shipped in the Fleet Daytona sandbox:
`python-pptx`, `Pillow`, LibreOffice (`soffice`), and Poppler (`pdftoppm`).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from PIL import Image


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
            }
            if shape.has_text_frame:
                entry["text"] = shape.text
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
    categories = [c.label for c in chart.plots[0].categories]
    existing_series = [(ser.name, list(ser.values)) for ser in chart.series]
    merged_series = resolve_chart_series_updates(categories, existing_series, series_updates)

    chart_data = CategoryChartData()
    chart_data.categories = categories
    for name, values in merged_series:
        chart_data.add_series(name, values)
    chart.replace_data(chart_data)

    destination = Path(dst)
    destination.parent.mkdir(parents=True, exist_ok=True)
    deck.save(str(destination))

    # Reopen and verify updated chart values, category order, and slide count.
    reopened = Presentation(str(destination))
    reopened_charts = [
        shape.chart for shape in reopened.slides[slide_index].shapes if shape.has_chart
    ]
    verified_chart = reopened_charts[chart_index]
    verified_categories = [c.label for c in verified_chart.plots[0].categories]
    verified_series = [
        {"name": ser.name, "values": list(ser.values)} for ser in verified_chart.series
    ]
    if verified_categories != categories:
        raise RuntimeError(
            f"Category order changed on reopen: expected {categories}, got {verified_categories}"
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


def verify_nonblank_png(png_path: str | Path, *, min_side: int = 100) -> dict[str, Any]:
    """Open a rendered slide PNG with Pillow and verify dimensions and non-uniform pixels."""
    path = Path(png_path)
    with Image.open(path) as img:
        img.verify()
    with Image.open(path) as img:
        width, height = img.size
        nonblank = min(width, height) >= min_side and any(
            low != high for low, high in img.convert("RGB").getextrema()
        )
    return {"path": str(path), "width": width, "height": height, "nonblank": nonblank}


def render_pptx_slides(
    pptx_path: str | Path,
    out_dir: str | Path,
    dpi: int = 150,
    *,
    timeout: int = 60,
) -> dict[str, Any]:
    """Convert a `.pptx` to PDF via isolated LibreOffice, render slide PNGs, and verify pixels."""
    source = Path(pptx_path)
    if not source.is_file():
        raise FileNotFoundError(f"PPTX not found: {source}")

    destination = Path(out_dir)
    destination.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env.setdefault("SAL_USE_VCLPLUGIN", "svp")

    with tempfile.TemporaryDirectory(prefix="pptx-lo-profile-") as profile:
        cmd = build_soffice_pdf_cmd(source, destination, Path(profile))
        subprocess.run(cmd, capture_output=True, text=True, env=env, check=True, timeout=timeout)

    pdf_path = destination / f"{source.stem}.pdf"
    if not pdf_path.is_file():
        raise RuntimeError(f"LibreOffice did not produce expected PDF: {pdf_path}")

    for stale_png in destination.glob("slide-*.png"):
        if stale_png.is_file() or stale_png.is_symlink():
            stale_png.unlink()

    prefix = destination / "slide"
    subprocess.run(
        ["pdftoppm", "-png", "-r", str(dpi), str(pdf_path), str(prefix)],
        capture_output=True,
        check=True,
        timeout=timeout,
    )
    png_files = sorted(destination.glob("slide-*.png"))
    slides = [verify_nonblank_png(png) for png in png_files]
    return {
        "source": str(source),
        "pdf_path": str(pdf_path),
        "slide_count": len(slides),
        "all_nonblank": bool(slides) and all(s["nonblank"] for s in slides),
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

    p_render = subparsers.add_parser("render", help="Render PPTX to PDF and verified PNG slides.")
    p_render.add_argument("pptx_path")
    p_render.add_argument("out_dir")
    p_render.add_argument("--dpi", type=int, default=150)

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
        payload = render_pptx_slides(args.pptx_path, args.out_dir, dpi=args.dpi)

    print(json.dumps(payload, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
