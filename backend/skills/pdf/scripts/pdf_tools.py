"""PDF inspection, OCR verification, and page-assembly helpers for Fleet-RLM.

Uses only packages and binaries shipped in the Fleet Daytona sandbox:
`pypdf`, `Pillow`, Poppler (`pdftoppm`, `pdftotext`, `pdfinfo`), and `tesseract`.
"""

from __future__ import annotations

import argparse
import io
import json
import re
import shutil
import subprocess
import tempfile
from collections import defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from PIL import Image, ImageChops, ImageOps, ImageStat

_MIN_EMBEDDED_ALNUM = 2
_SHORT_OVERLAY_MAX_ALNUM = 80
_MIN_SCAN_IMAGE_DIM = 150
_MIN_OCR_CONFIDENCE = 45.0


def is_usable_embedded_text(text: str) -> bool:
    """Return True when a PDF page's embedded text layer holds readable content."""
    stripped = text.strip()
    if not stripped:
        return False
    alnum_count = sum(ch.isalnum() for ch in stripped)
    return alnum_count >= _MIN_EMBEDDED_ALNUM


def parse_tesseract_tsv(tsv_text: str) -> tuple[str, list[dict[str, Any]]]:
    """Parse `tesseract stdin stdout tsv` output into line-grouped text and word boxes."""
    lines_map: dict[tuple[int, int, int], list[tuple[int, str]]] = defaultdict(list)
    words: list[dict[str, Any]] = []
    for raw_line in tsv_text.splitlines()[1:]:
        parts = raw_line.split("\t")
        if len(parts) != 12:
            continue
        text = parts[11].strip()
        if not text:
            continue
        try:
            block_num = int(parts[2])
            par_num = int(parts[3])
            line_num = int(parts[4])
            word_num = int(parts[5])
            left = int(parts[6])
            top = int(parts[7])
            width = int(parts[8])
            height = int(parts[9])
            conf = float(parts[10])
        except ValueError:
            continue
        lines_map[(block_num, par_num, line_num)].append((word_num, text))
        words.append(
            {
                "block": block_num,
                "par": par_num,
                "line": line_num,
                "word": word_num,
                "left": left,
                "top": top,
                "width": width,
                "height": height,
                "conf": conf,
                "text": text,
            }
        )

    ordered_lines: list[str] = []
    for key in sorted(lines_map):
        tokens = [tok for _, tok in sorted(lines_map[key], key=lambda item: item[0])]
        ordered_lines.append(" ".join(tokens))
    return "\n".join(ordered_lines).strip(), words


def has_readable_ocr_text(
    ocr_text: str,
    words: Sequence[Mapping[str, Any]] | None = None,
) -> bool:
    """Distinguish scanned text pages from textless illustrations or noise."""
    if words is not None:
        confident_alnum = [
            "".join(ch for ch in str(word["text"]) if ch.isalnum())
            for word in words
            if float(word.get("conf", -1.0)) >= _MIN_OCR_CONFIDENCE
        ]
        confident_alnum = [tok for tok in confident_alnum if tok]
        if any(len(tok) >= 3 for tok in confident_alnum):
            return True
        if len([tok for tok in confident_alnum if len(tok) >= 2]) >= 2:
            return True
        return False

    tokens = re.findall(r"[A-Za-z0-9]+", ocr_text)
    if any(len(tok) >= 3 for tok in tokens):
        return True
    return len([tok for tok in tokens if len(tok) >= 2]) >= 2


def render_page_png(pdf_path: str | Path, page_1based: int, *, dpi: int = 200) -> bytes:
    """Render a single 1-based PDF page to PNG bytes via `pdftoppm`."""
    page_str = str(page_1based)
    result = subprocess.run(
        [
            "pdftoppm",
            "-f",
            page_str,
            "-l",
            page_str,
            "-r",
            str(dpi),
            "-singlefile",
            "-png",
            str(pdf_path),
        ],
        capture_output=True,
        check=True,
        timeout=60,
    )
    return result.stdout


def run_tesseract_tsv(png_bytes: bytes) -> tuple[str, list[dict[str, Any]]]:
    """Run Tesseract TSV extraction on PNG bytes and return `(text, words)`."""
    result = subprocess.run(
        ["tesseract", "stdin", "stdout", "tsv"],
        input=png_bytes,
        capture_output=True,
        check=True,
        timeout=60,
    )
    return parse_tesseract_tsv(result.stdout.decode("utf-8", errors="replace"))


def run_tesseract_line(png_bytes: bytes, *, psm: int = 7) -> str:
    """Run single-line Tesseract (`--psm 7` by default) on cropped PNG bytes."""
    result = subprocess.run(
        ["tesseract", "stdin", "stdout", "--psm", str(psm)],
        input=png_bytes,
        capture_output=True,
        check=True,
        timeout=60,
    )
    return result.stdout.decode("utf-8", errors="replace").strip()


def _page_has_substantial_image(page: Any) -> bool:
    """Return True when a PDF page contains a large embedded raster image XObject."""
    try:
        resources = page.get("/Resources")
        if resources is None:
            return False
        resources_obj = resources.get_object()
        xobjects = resources_obj.get("/XObject") if hasattr(resources_obj, "get") else None
        if xobjects is None:
            return False
        xobjects_obj = xobjects.get_object()
        for entry in xobjects_obj.values():
            obj = entry.get_object()
            if obj.get("/Subtype") == "/Image":
                width = int(obj.get("/Width") or 0)
                height = int(obj.get("/Height") or 0)
                if width >= _MIN_SCAN_IMAGE_DIM and height >= _MIN_SCAN_IMAGE_DIM:
                    return True
    except Exception:
        return False
    return False


def _extract_embedded_pages(pdf_path: Path) -> list[tuple[str, int]]:
    """Return `(embedded_text, rotation)` per page using `pypdf` or Poppler fallback."""
    try:
        from pypdf import PdfReader
    except ImportError:
        return _extract_embedded_pages_poppler(pdf_path)

    reader = PdfReader(str(pdf_path))
    pages: list[tuple[str, int]] = []
    for page in reader.pages:
        text = page.extract_text() or ""
        rotation = int(page.rotation or 0) % 360
        pages.append((text, rotation))
    return pages


def _extract_page_image_flags(pdf_path: Path) -> list[bool]:
    """Return per-page booleans indicating substantial embedded raster image content."""
    try:
        from pypdf import PdfReader
    except ImportError:
        return []
    reader = PdfReader(str(pdf_path))
    return [_page_has_substantial_image(page) for page in reader.pages]


def _extract_embedded_pages_poppler(pdf_path: Path) -> list[tuple[str, int]]:
    """Fallback embedded-text reader via `pdfinfo` and `pdftotext` when `pypdf` is absent."""
    info = subprocess.run(
        ["pdfinfo", str(pdf_path)],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    ).stdout
    match = re.search(r"^Pages:\s+(\d+)", info, flags=re.MULTILINE)
    if match is None:
        raise RuntimeError(f"Could not determine page count from pdfinfo for {pdf_path}")
    page_count = int(match.group(1))
    rot_match = re.search(r"^Page rot:\s+(-?\d+)", info, flags=re.MULTILINE)
    default_rot = int(rot_match.group(1)) % 360 if rot_match else 0

    pages: list[tuple[str, int]] = []
    for page_num in range(1, page_count + 1):
        text = subprocess.run(
            ["pdftotext", "-f", str(page_num), "-l", str(page_num), str(pdf_path), "-"],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        ).stdout
        pages.append((text, default_rot))
    return pages


def inspect_pages(pdf_path: str | Path, ocr_dpi: int = 200) -> list[dict[str, Any]]:
    """Build a 1-based page table distinguishing embedded text, scans, and illustrations."""
    source = Path(pdf_path)
    if not source.is_file():
        raise FileNotFoundError(f"PDF not found: {source}")

    embedded_pages = _extract_embedded_pages(source)
    image_flags = _extract_page_image_flags(source)
    has_ocr_tools = shutil.which("pdftoppm") is not None and shutil.which("tesseract") is not None
    rows: list[dict[str, Any]] = []

    for page_num, (embedded_text, rotation) in enumerate(embedded_pages, start=1):
        has_image = image_flags[page_num - 1] if page_num - 1 < len(image_flags) else False
        alnum_count = sum(ch.isalnum() for ch in embedded_text)
        short_overlay_on_scan = has_image and alnum_count < _SHORT_OVERLAY_MAX_ALNUM
        usable = is_usable_embedded_text(embedded_text) and not short_overlay_on_scan
        ocr_text = ""
        needs_ocr = False
        if not usable:
            if not has_ocr_tools:
                raise RuntimeError(
                    "pdftoppm and tesseract are required to inspect image-only PDF pages"
                )
            png_bytes = render_page_png(source, page_num, dpi=ocr_dpi)
            ocr_text, words = run_tesseract_tsv(png_bytes)
            needs_ocr = has_readable_ocr_text(ocr_text, words)
            if not needs_ocr:
                ocr_text = ""

        rows.append(
            {
                "page": page_num,
                "embedded_text": embedded_text.strip(),
                "has_usable_text": usable,
                "needs_ocr": needs_ocr,
                "ocr_text": ocr_text,
                "rotation": rotation,
            }
        )
    return rows


def crop_label_region(
    image: Image.Image,
    words: Sequence[Mapping[str, Any]],
    label_hint: str | None = None,
    *,
    margin_px: int = 18,
) -> Image.Image:
    """Crop the target text line (with a clean white margin) for single-line OCR verification."""
    lines: dict[tuple[int, int, int], list[Mapping[str, Any]]] = defaultdict(list)
    for word in words:
        key = (int(word["block"]), int(word["par"]), int(word["line"]))
        lines[key].append(word)

    selected_words: list[Mapping[str, Any]] = []
    if lines:
        ordered_lines = [
            (key, sorted(line_words, key=lambda item: int(item["word"])))
            for key, line_words in sorted(lines.items())
        ]
        if label_hint:
            hint_lower = label_hint.casefold()
            for _, line_words in ordered_lines:
                joined = " ".join(str(w["text"]) for w in line_words).casefold()
                if hint_lower in joined:
                    selected_words = list(line_words)
                    break
        if not selected_words:
            # Prefer the highest-confidence line containing alphanumeric tokens.
            selected_words = list(
                max(
                    ordered_lines,
                    key=lambda item: (
                        sum(sum(ch.isalnum() for ch in str(w["text"])) for w in item[1]),
                        sum(float(w.get("conf", 0.0)) for w in item[1]),
                    ),
                )[1]
            )

    if selected_words:
        left = min(int(w["left"]) for w in selected_words)
        top = min(int(w["top"]) for w in selected_words)
        right = max(int(w["left"]) + int(w["width"]) for w in selected_words)
        bottom = max(int(w["top"]) + int(w["height"]) for w in selected_words)
        box = (
            max(0, left - margin_px),
            max(0, top - margin_px),
            min(image.width, right + margin_px),
            min(image.height, bottom + margin_px),
        )
        cropped = image.crop(box)
    else:
        # Fallback: tight non-white content bounding box.
        gray = image.convert("L")
        inverted = ImageOps.invert(gray)
        bbox = inverted.getbbox()
        cropped = image.crop(bbox) if bbox else image

    return ImageOps.expand(cropped.convert("RGB"), border=margin_px, fill="white")


def extract_code_candidate(line_text: str, label_hint: str | None = None) -> str:
    """Extract the identifier value from a single-line OCR reading."""
    cleaned = " ".join(line_text.split())
    if not cleaned:
        return ""
    if label_hint:
        pattern = re.compile(re.escape(label_hint) + r"\s*[:#=-]?\s*(.+)$", flags=re.IGNORECASE)
        if match := pattern.search(cleaned):
            return match.group(1).strip()
    if ":" in cleaned:
        return cleaned.split(":", 1)[1].strip()
    return cleaned


def reconcile_short_code_reads(
    read_200: str,
    read_300: str,
    *,
    label_hint: str | None = None,
) -> dict[str, Any]:
    """Compare 200 DPI and 300 DPI single-line OCR transcriptions for short identifiers."""
    norm_200 = " ".join(read_200.split())
    norm_300 = " ".join(read_300.split())
    val_200 = extract_code_candidate(norm_200, label_hint)
    val_300 = extract_code_candidate(norm_300, label_hint)
    agreed = bool(val_200) and val_200 == val_300
    return {
        "line_200dpi": norm_200,
        "line_300dpi": norm_300,
        "value_200dpi": val_200,
        "value_300dpi": val_300,
        "agreed": agreed,
        "value": val_300 if agreed else None,
        "uncertain": not agreed,
    }


def ocr_short_code(
    pdf_path: str | Path,
    page_1based: int,
    label_hint: str | None = None,
) -> dict[str, Any]:
    """Verify a short scanned identifier by cropping and OCRing at both 200 and 300 DPI."""
    source = Path(pdf_path)
    if not source.is_file():
        raise FileNotFoundError(f"PDF not found: {source}")
    if page_1based < 1:
        raise ValueError(f"page_1based must be >= 1, got {page_1based}")

    readings: dict[int, str] = {}
    for dpi in (200, 300):
        png_bytes = render_page_png(source, page_1based, dpi=dpi)
        _, words = run_tesseract_tsv(png_bytes)
        with Image.open(io.BytesIO(png_bytes)) as image:
            cropped = crop_label_region(
                image,
                words,
                label_hint=label_hint,
                margin_px=max(12, int(dpi * 0.08)),
            )
            crop_buf = io.BytesIO()
            cropped.save(crop_buf, format="PNG")
        readings[dpi] = run_tesseract_line(crop_buf.getvalue(), psm=7)

    result = reconcile_short_code_reads(readings[200], readings[300], label_hint=label_hint)
    return {
        "source_path": str(source),
        "page": page_1based,
        "label_hint": label_hint,
        **result,
    }


def normalize_assemble_specs(
    specs: Sequence[tuple[str | Path, int, int] | tuple[str | Path, int] | Mapping[str, Any]],
) -> list[tuple[Path, int, int]]:
    """Validate and normalize `(source_path, page_1based, rotate_cw)` page assembly specs."""
    if not specs:
        raise ValueError("specs must contain at least one page entry")
    normalized: list[tuple[Path, int, int]] = []
    for index, item in enumerate(specs, start=1):
        if isinstance(item, Mapping):
            raw_path = item["source_path"]
            page_num = int(item["page"])
            rotate_cw = int(item.get("rotate_cw", 0))
        elif len(item) == 2:
            raw_path, page_num = item[0], int(item[1])
            rotate_cw = 0
        elif len(item) == 3:
            raw_path, page_num, rotate_cw = item[0], int(item[1]), int(item[2])
        else:
            raise ValueError(f"Spec #{index} must be (source_path, page_1based[, rotate_cw])")

        if page_num < 1:
            raise ValueError(f"Spec #{index}: page_1based must be >= 1, got {page_num}")
        if rotate_cw % 90 != 0:
            raise ValueError(f"Spec #{index}: rotate_cw must be a multiple of 90, got {rotate_cw}")
        normalized.append((Path(raw_path), page_num, rotate_cw))
    return normalized


def _transpose_clockwise(image: Image.Image, degrees_cw: int) -> Image.Image:
    """Rotate a PIL image clockwise by a multiple of 90 degrees."""
    deg = degrees_cw % 360
    if deg == 90:
        return image.transpose(Image.Transpose.ROTATE_270)
    if deg == 180:
        return image.transpose(Image.Transpose.ROTATE_180)
    if deg == 270:
        return image.transpose(Image.Transpose.ROTATE_90)
    return image


def _normalize_text_for_match(text: str) -> str:
    return " ".join(text.split())


def assemble_pdf(
    specs: Sequence[tuple[str | Path, int, int] | tuple[str | Path, int] | Mapping[str, Any]],
    output_path: str | Path,
    *,
    verify_dpi: int = 60,
    max_pixel_diff: float = 2.0,
) -> dict[str, Any]:
    """Assemble selected pages with clockwise rotation, save, reopen, and verify every page."""
    from pypdf import PdfReader, PdfWriter

    normalized = normalize_assemble_specs(specs)
    readers: dict[Path, PdfReader] = {}
    writer = PdfWriter()
    expected_records: list[dict[str, Any]] = []

    for source_path, page_1based, rotate_cw in normalized:
        resolved = source_path.resolve()
        if resolved not in readers:
            if not resolved.is_file():
                raise FileNotFoundError(f"Source PDF not found: {source_path}")
            readers[resolved] = PdfReader(str(resolved))
        reader = readers[resolved]
        if page_1based > len(reader.pages):
            raise IndexError(
                f"{source_path} has {len(reader.pages)} pages; requested page {page_1based}"
            )
        src_page = reader.pages[page_1based - 1]
        src_rotation = int(src_page.rotation or 0) % 360
        src_text = src_page.extract_text() or ""

        out_page = writer.add_page(src_page)
        if rotate_cw:
            out_page.rotate(rotate_cw)
        out_rotation = int(out_page.rotation or 0) % 360
        if (out_rotation - src_rotation) % 360 != rotate_cw % 360:
            raise RuntimeError(
                f"Rotation mismatch before save for {source_path} p{page_1based}: "
                f"expected delta {rotate_cw % 360}, got {(out_rotation - src_rotation) % 360}"
            )
        expected_records.append(
            {
                "source_path": resolved,
                "source_page": page_1based,
                "rotate_cw": rotate_cw,
                "source_rotation": src_rotation,
                "source_text": src_text,
            }
        )

    destination = Path(output_path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("wb") as handle:
        writer.write(handle)

    reopened = PdfReader(str(destination))
    if len(reopened.pages) != len(expected_records):
        raise RuntimeError(
            f"Page count mismatch on reopen: expected {len(expected_records)}, "
            f"got {len(reopened.pages)}"
        )

    can_render = shutil.which("pdftoppm") is not None
    verified_pages: list[dict[str, Any]] = []
    all_ok = True

    with tempfile.TemporaryDirectory(prefix="pdf-verify-") as tmp:
        tmp_root = Path(tmp)
        for out_idx, record in enumerate(expected_records, start=1):
            out_page = reopened.pages[out_idx - 1]
            actual_rotation = int(out_page.rotation or 0) % 360
            expected_delta = record["rotate_cw"] % 360
            rotation_ok = (actual_rotation - record["source_rotation"]) % 360 == expected_delta

            src_norm = _normalize_text_for_match(record["source_text"])
            out_norm = _normalize_text_for_match(out_page.extract_text() or "")
            text_ok = (not src_norm) or (src_norm == out_norm)

            visual_ok: bool | None = None
            max_diff: float | None = None
            if can_render:
                src_png = render_page_png(
                    record["source_path"], record["source_page"], dpi=verify_dpi
                )
                out_png = render_page_png(destination, out_idx, dpi=verify_dpi)
                src_file = tmp_root / f"src-{out_idx}.png"
                out_file = tmp_root / f"out-{out_idx}.png"
                src_file.write_bytes(src_png)
                out_file.write_bytes(out_png)
                with Image.open(src_file) as src_img, Image.open(out_file) as out_img:
                    expected_img = _transpose_clockwise(src_img.convert("RGB"), record["rotate_cw"])
                    actual_img = out_img.convert("RGB")
                    if actual_img.size != expected_img.size:
                        visual_ok = False
                    else:
                        diff = ImageChops.difference(actual_img, expected_img)
                        max_diff = round(max(ImageStat.Stat(diff).mean), 4)
                        visual_ok = max_diff <= max_pixel_diff

            page_ok = rotation_ok and text_ok and (visual_ok is not False)
            all_ok = all_ok and page_ok
            verified_pages.append(
                {
                    "output_page": out_idx,
                    "source_path": str(record["source_path"]),
                    "source_page": record["source_page"],
                    "rotate_cw": record["rotate_cw"],
                    "source_rotation": record["source_rotation"],
                    "output_rotation": actual_rotation,
                    "rotation_ok": rotation_ok,
                    "text_ok": text_ok,
                    "visual_ok": visual_ok,
                    "max_channel_diff": max_diff,
                }
            )

    if not all_ok:
        raise RuntimeError(
            f"Assembled PDF failed verification: {json.dumps(verified_pages, indent=2)}"
        )

    return {
        "output_path": str(destination),
        "page_count": len(verified_pages),
        "source_pages": [row["source_page"] for row in verified_pages],
        "verified": all_ok,
        "pages": verified_pages,
    }


def _parse_spec_arg(raw: str) -> tuple[str, int, int]:
    """Parse CLI spec `<path>:<page_1based>[:<rotate_cw>]`."""
    parts = raw.rsplit(":", 2)
    if len(parts) == 2:
        return parts[0], int(parts[1]), 0
    if len(parts) == 3:
        try:
            return parts[0], int(parts[1]), int(parts[2])
        except ValueError:
            pass
    head, page_str = raw.rsplit(":", 1)
    return head, int(page_str), 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Inspect, OCR, and assemble PDF files.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_inspect = subparsers.add_parser("inspect", help="Build a 1-based page table with OCR triage.")
    p_inspect.add_argument("pdf_path", help="Input PDF path")
    p_inspect.add_argument("--dpi", type=int, default=200, help="OCR render DPI (default 200)")

    p_code = subparsers.add_parser(
        "ocr-code", help="Dual-DPI single-line OCR check for short scanned identifiers."
    )
    p_code.add_argument("pdf_path", help="Input PDF path")
    p_code.add_argument("page", type=int, help="1-based physical page number")
    p_code.add_argument("--label", default=None, help="Optional label hint on the target line")

    p_asm = subparsers.add_parser(
        "assemble", help="Merge, reorder, and rotate pages into a verified PDF."
    )
    p_asm.add_argument("output_path", help="Output PDF path")
    p_asm.add_argument(
        "specs",
        nargs="+",
        help="Page specs as <pdf_path>:<page_1based>[:<rotate_cw>]",
    )

    args = parser.parse_args(argv)
    if args.command == "inspect":
        pages = inspect_pages(args.pdf_path, ocr_dpi=args.dpi)
        payload = {
            "path": str(args.pdf_path),
            "page_count": len(pages),
            "ocr_pages": [row["page"] for row in pages if row["needs_ocr"]],
            "pages": pages,
        }
    elif args.command == "ocr-code":
        payload = ocr_short_code(args.pdf_path, args.page, label_hint=args.label)
    else:
        parsed_specs = [_parse_spec_arg(item) for item in args.specs]
        payload = assemble_pdf(parsed_specs, args.output_path)

    print(json.dumps(payload, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
