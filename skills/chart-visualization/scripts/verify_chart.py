"""Headless Matplotlib styling and post-save PNG/SVG chart verification."""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections.abc import Mapping, Sequence
from itertools import pairwise
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

import matplotlib
from cycler import cycler
from PIL import Image, ImageStat

OKABE_ITO: tuple[str, ...] = (
    "#0072B2",
    "#E69F00",
    "#009E73",
    "#D55E00",
    "#CC79A7",
    "#56B4E9",
    "#F0E442",
    "#000000",
)

_COORD_RE = re.compile(r"[ML]\s*([-+\d.eE]+)[ ,]+([-+\d.eE]+)")
_TRANSLATE_RE = re.compile(r"translate\(\s*([-+\d.eE]+)")


def apply_clean_style(*, svg_text: bool = True) -> list[str]:
    """Configure Agg backend, Okabe-Ito palette, clean spines, and editable SVG text."""
    matplotlib.use("Agg")
    matplotlib.rcParams.update(
        {
            "axes.prop_cycle": cycler(color=OKABE_ITO),
            "axes.spines.top": False,
            "axes.spines.right": False,
            "axes.grid": True,
            "axes.axisbelow": True,
            "grid.alpha": 0.25,
            "figure.facecolor": "white",
            "axes.facecolor": "white",
            "font.size": 11,
            "axes.titlesize": 13,
            "axes.labelsize": 11,
            "xtick.labelsize": 10,
            "ytick.labelsize": 10,
            "legend.frameon": False,
            "savefig.facecolor": "white",
            "svg.fonttype": "none" if svg_text else "path",
        }
    )
    return list(OKABE_ITO)


def verify_png(path: str | Path, min_size: int = 100) -> dict[str, Any]:
    """Verify a PNG file via Pillow structure check, minimum dimensions, and pixel variance."""
    target = Path(path)
    errors: list[str] = []
    if not target.is_file():
        return {"valid": False, "path": str(target), "errors": ["PNG file does not exist"]}
    try:
        with Image.open(target) as img:
            fmt = img.format
            width, height = img.size
            if fmt != "PNG":
                errors.append(f"Expected PNG format, got {fmt!r}")
            if min(width, height) < min_size:
                errors.append(f"Image size {(width, height)} smaller than min_size={min_size}")
            img.verify()
        with Image.open(target) as img:
            has_alpha = img.mode in ("RGBA", "LA") or (
                img.mode == "P" and "transparency" in img.info
            )
            if has_alpha:
                rgba = img.convert("RGBA")
                if rgba.getchannel("A").getextrema()[1] == 0:
                    rgb = Image.new("RGB", rgba.size, "white")
                else:
                    background = Image.new("RGBA", rgba.size, "white")
                    background.alpha_composite(rgba)
                    rgb = background.convert("RGB")
            else:
                rgb = img.convert("RGB")
            extrema = rgb.getextrema()
            nonblank = any(low != high for low, high in extrema)
            stddev = [round(v, 4) for v in ImageStat.Stat(rgb).stddev]
            if not nonblank:
                errors.append("PNG image is blank (uniform pixel values)")
    except Exception as error:
        return {
            "valid": False,
            "path": str(target),
            "errors": [f"PNG verification failed: {type(error).__name__}: {error}"],
        }
    return {
        "valid": not errors,
        "path": str(target),
        "format": fmt,
        "width": int(width),
        "height": int(height),
        "nonblank": nonblank,
        "channel_stddev": stddev,
        "errors": errors,
    }


def _text_x_position(node: ElementTree.Element) -> float | None:
    if "x" in node.attrib:
        try:
            return float(node.attrib["x"])
        except ValueError:
            return None
    if match := _TRANSLATE_RE.search(node.get("transform", "")):
        return float(match.group(1))
    return None


def _extract_svg_labels(root: ElementTree.Element) -> list[tuple[str, float | None]]:
    items: list[tuple[str, float | None]] = []
    for node in root.findall(".//{*}text"):
        text = "".join(node.itertext()).strip()
        if text:
            items.append((text, _text_x_position(node)))
    return items


def _extract_xtick_positions(root: ElementTree.Element) -> list[tuple[str, float]]:
    ticks: list[tuple[str, float]] = []
    for group in root.findall(".//{*}g"):
        if not group.get("id", "").startswith("xtick_"):
            continue
        x_pos: float | None = None
        text = ""
        for node in group.findall(".//{*}text"):
            candidate_text = "".join(node.itertext()).strip()
            candidate_x = _text_x_position(node)
            if candidate_x is not None:
                x_pos = candidate_x
                text = candidate_text
                break
        if x_pos is not None:
            ticks.append((text, x_pos))
    return sorted(ticks, key=lambda item: item[1])


def _slot_tolerance(positions: Sequence[float]) -> float | None:
    ordered = sorted(positions)
    gaps = [b - a for a, b in pairwise(ordered) if b - a > 1e-6]
    return 0.45 * min(gaps) if gaps else None


def _extract_matplotlib_bar_patches(root: ElementTree.Element) -> list[tuple[float, float]]:
    bars: list[tuple[float, float]] = []
    for group in root.findall(".//{*}g"):
        if not group.get("id", "").startswith("patch_"):
            continue
        path_node = group.find("{*}path")
        if path_node is None or "clip-path" not in path_node.attrib:
            continue
        coords = _COORD_RE.findall(path_node.get("d", ""))
        xs = sorted({float(x) for x, _ in coords})
        ys = sorted({float(y) for _, y in coords})
        if len(coords) == 4 and len(xs) == 2 and len(ys) == 2:
            width = xs[1] - xs[0]
            height = ys[1] - ys[0]
            if width > 0 and height > 0:
                bars.append((sum(xs) / 2.0, height))
    return sorted(bars, key=lambda bar: bar[0])


def _extract_rect_bars(root: ElementTree.Element) -> list[tuple[float, float]]:
    svg_w = _optional_float(root.get("width"))
    svg_h = _optional_float(root.get("height"))
    bars: list[tuple[float, float]] = []
    stack: list[ElementTree.Element] = [root]
    while stack:
        node = stack.pop()
        tag = node.tag.rsplit("}", 1)[-1]
        if tag in {"defs", "clipPath", "mask", "pattern"}:
            continue
        if tag == "rect":
            fill = node.get("fill", "black").strip().lower()
            if fill not in {"none", "transparent"}:
                try:
                    x = float(node.attrib["x"])
                    width = float(node.attrib["width"])
                    height = float(node.attrib["height"])
                except KeyError, ValueError:
                    pass
                else:
                    is_bg = bool(
                        svg_w and svg_h and width >= svg_w * 0.98 and height >= svg_h * 0.98
                    )
                    if not is_bg and width > 0 and height > 0:
                        bars.append((x + width / 2.0, height))
            continue
        stack.extend(reversed(list(node)))
    return sorted(bars, key=lambda bar: bar[0])


def _optional_float(raw: str | None) -> float | None:
    if raw is None:
        return None
    try:
        return float(re.sub(r"[a-zA-Z%]+$", "", raw.strip()))
    except ValueError:
        return None


def _check_height_ratios(paired: Sequence[tuple[str, float, float]], rel_tol: float) -> list[str]:
    errors: list[str] = []
    positive = [(name, height, expected) for name, height, expected in paired if expected > 0]
    if len(positive) < 2:
        return errors
    ref_name, ref_h, ref_v = positive[0]
    for name, height, expected in positive[1:]:
        if not math.isclose(height * ref_v, ref_h * expected, rel_tol=rel_tol, abs_tol=1e-6):
            errors.append(
                f"Bar height ratio mismatch between {ref_name!r} and {name!r}: "
                f"expected ratio {ref_v / expected:.4f}, plotted ratio {ref_h / height:.4f}"
            )
    return errors


def _check_bar_count(found: int, expected_nonzero: int, expected_total: int) -> list[str]:
    if found == expected_nonzero:
        return []
    kind = "non-zero plotted bars" if expected_nonzero != expected_total else "plotted bars"
    return [f"Expected {expected_nonzero} {kind}, found {found}"]


def _match_bars_mapping(
    bars: Sequence[tuple[float, float]],
    labels: Sequence[tuple[str, float | None]],
    expected_bars: Mapping[str, float],
    rel_tol: float,
    *,
    xticks: Sequence[tuple[str, float]] = (),
) -> list[str]:
    negatives = [str(cat) for cat, val in expected_bars.items() if float(val) < 0.0]
    if negatives:
        return [
            f"Negative expected bar values are not supported for ratio verification: {negatives}"
        ]
    nonzero_expected = {cat: float(val) for cat, val in expected_bars.items() if float(val) > 0.0}
    if errors := _check_bar_count(len(bars), len(nonzero_expected), len(expected_bars)):
        return errors
    if not nonzero_expected:
        return []
    label_x: dict[str, float] = {}
    for text, x_pos in xticks:
        if text:
            label_x.setdefault(text, x_pos)
    for text, x_pos in labels:
        if x_pos is not None:
            label_x.setdefault(text, x_pos)
    all_positions: list[float] = []
    category_xs: dict[str, float] = {}
    for category in expected_bars:
        x_pos = _lookup_category_x(category, label_x)
        if x_pos is not None:
            category_xs[category] = x_pos
            all_positions.append(x_pos)
    slot_tol = _slot_tolerance(all_positions)
    paired: list[tuple[str, float, float]] = []
    used: set[int] = set()
    for category, value in nonzero_expected.items():
        x_pos = category_xs.get(category)
        if x_pos is None:
            return [f"Cannot locate x-position for bar category {category!r}"]
        best_idx = min(
            (i for i in range(len(bars)) if i not in used),
            key=lambda i: abs(bars[i][0] - x_pos),
        )
        if slot_tol is not None and abs(bars[best_idx][0] - x_pos) > slot_tol:
            return [
                f"No plotted bar aligned with category {category!r} at x={x_pos:.2f} "
                f"(nearest bar at x={bars[best_idx][0]:.2f}, tol={slot_tol:.2f})"
            ]
        used.add(best_idx)
        paired.append((str(category), bars[best_idx][1], value))
    return _check_height_ratios(paired, rel_tol)


def _lookup_category_x(category: str, label_x: Mapping[str, float]) -> float | None:
    if category in label_x:
        return label_x[category]
    prefix = f"{category} "
    for text, x_pos in label_x.items():
        if text.startswith(prefix):
            return x_pos
    return None


def _match_bars_sequence(
    bars: Sequence[tuple[float, float]],
    expected_bars: Sequence[float],
    rel_tol: float,
    *,
    slot_xs: Sequence[float] | None = None,
) -> list[str]:
    negatives = [idx for idx, val in enumerate(expected_bars) if float(val) < 0.0]
    if negatives:
        return [
            f"Negative expected bar values are not supported for ratio verification: "
            f"indices {negatives}"
        ]
    nonzero_expected = [
        (idx, float(val)) for idx, val in enumerate(expected_bars) if float(val) > 0.0
    ]
    if errors := _check_bar_count(len(bars), len(nonzero_expected), len(expected_bars)):
        return errors
    if not nonzero_expected:
        return []
    has_zeros = len(nonzero_expected) != len(expected_bars)
    if has_zeros:
        if slot_xs is None or len(slot_xs) != len(expected_bars):
            return [
                "Cannot verify sequence bar positions with zero-value slots without matching "
                "x-tick positions"
            ]
        slot_tol = _slot_tolerance(slot_xs)
        used: set[int] = set()
        paired: list[tuple[str, float, float]] = []
        for orig_idx, val in nonzero_expected:
            target_x = slot_xs[orig_idx]
            best_idx = min(
                (i for i in range(len(bars)) if i not in used),
                key=lambda i: abs(bars[i][0] - target_x),
            )
            if slot_tol is not None and abs(bars[best_idx][0] - target_x) > slot_tol:
                return [
                    f"No plotted bar aligned with bar[{orig_idx}] at x={target_x:.2f} "
                    f"(nearest bar at x={bars[best_idx][0]:.2f}, tol={slot_tol:.2f})"
                ]
            used.add(best_idx)
            paired.append((f"bar[{orig_idx}]", bars[best_idx][1], val))
        return _check_height_ratios(paired, rel_tol)
    paired = [
        (f"bar[{orig_idx}]", bar[1], val)
        for bar, (orig_idx, val) in zip(bars, nonzero_expected, strict=True)
    ]
    return _check_height_ratios(paired, rel_tol)


def verify_svg(
    path: str | Path,
    expected_labels: Sequence[str] = (),
    expected_bars: Mapping[str, float] | Sequence[float] | None = None,
    *,
    rel_tol: float = 0.02,
) -> dict[str, Any]:
    """Verify SVG XML text labels and plotted bar height ratios by x-position."""
    target = Path(path)
    if not target.is_file():
        return {"valid": False, "path": str(target), "errors": ["SVG file does not exist"]}
    try:
        root = ElementTree.fromstring(target.read_bytes())
    except ElementTree.ParseError as error:
        return {"valid": False, "path": str(target), "errors": [f"Invalid SVG XML: {error}"]}

    root_tag = root.tag.rsplit("}", 1)[-1]
    if root_tag.lower() != "svg":
        return {
            "valid": False,
            "path": str(target),
            "errors": [f"Expected <svg> root element, got <{root_tag}>"],
        }

    labels = _extract_svg_labels(root)
    xticks = _extract_xtick_positions(root)
    label_texts = {text for text, _ in labels}
    errors: list[str] = []
    missing_labels = [
        needle
        for needle in expected_labels
        if needle not in label_texts and not any(needle in text for text in label_texts)
    ]
    if missing_labels:
        errors.append(f"Missing expected SVG <text> labels: {missing_labels}")

    is_matplotlib = any(
        group.get("id", "").startswith("axes_") for group in root.findall(".//{*}g")
    )
    bars = (
        _extract_matplotlib_bar_patches(root)
        if is_matplotlib
        else (_extract_matplotlib_bar_patches(root) or _extract_rect_bars(root))
    )
    if expected_bars is not None:
        if isinstance(expected_bars, Mapping):
            errors.extend(_match_bars_mapping(bars, labels, expected_bars, rel_tol, xticks=xticks))
        else:
            slot_xs = [x for _, x in xticks] or None
            errors.extend(_match_bars_sequence(bars, expected_bars, rel_tol, slot_xs=slot_xs))

    return {
        "valid": not errors,
        "path": str(target),
        "text_labels": sorted(label_texts),
        "bar_count": len(bars),
        "bars": [{"x": round(x, 3), "height": round(h, 3)} for x, h in bars],
        "errors": errors,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify a saved PNG or SVG chart artifact.")
    parser.add_argument("path", type=Path, help="Path to PNG or SVG file")
    parser.add_argument("--min-size", type=int, default=100)
    parser.add_argument("--labels", nargs="*", default=())
    parser.add_argument(
        "--bars-json", default=None, help="JSON object or list of expected bar values"
    )
    args = parser.parse_args(argv)

    suffix = args.path.suffix.lower()
    if suffix == ".png":
        result = verify_png(args.path, min_size=args.min_size)
    elif suffix == ".svg":
        expected_bars = json.loads(args.bars_json) if args.bars_json else None
        result = verify_svg(args.path, expected_labels=args.labels, expected_bars=expected_bars)
    else:
        result = {
            "valid": False,
            "path": str(args.path),
            "errors": [f"Unsupported format: {suffix}"],
        }
    print(json.dumps(result, indent=2))
    return 0 if result["valid"] else 1


if __name__ == "__main__":
    sys.exit(main())
