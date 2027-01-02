"""Word (.docx) inspection, run-preserving editing, and visual rendering helpers.

Uses only packages and binaries shipped in the Fleet Daytona sandbox:
`python-docx`, `Pillow`, LibreOffice (`soffice`), and Poppler (`pdftoppm`).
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

_W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"


_TEXT_EQUIV_TAGS = frozenset({f"{_W_NS}t", f"{_W_NS}tab", f"{_W_NS}cr"})
_BR_TAG = f"{_W_NS}br"
_BR_TYPE_ATTR = f"{_W_NS}type"


def _is_text_equiv(node: Any) -> bool:
    return node.tag in _TEXT_EQUIV_TAGS or (
        node.tag == _BR_TAG and node.get(_BR_TYPE_ATTR) in (None, "textWrapping")
    )


def _set_run_text(run: Any, new_text: str) -> None:
    """Update text, tab, and line-break nodes in place without deleting drawings or page breaks."""
    run_el = getattr(run, "_r", None)
    if run_el is None:
        run.text = new_text
        return

    from docx.oxml import OxmlElement

    equiv_nodes = [child for child in list(run_el) if _is_text_equiv(child)]
    if equiv_nodes:
        insert_at = list(run_el).index(equiv_nodes[0])
        for node in equiv_nodes:
            run_el.remove(node)
    else:
        insert_at = len(run_el)

    parts: list[Any] = []
    buf: list[str] = []

    def _flush_buf() -> None:
        if not buf:
            return
        segment = "".join(buf)
        buf.clear()
        t_el = OxmlElement("w:t")
        t_el.text = segment
        if segment[0].isspace() or segment[-1].isspace() or "  " in segment:
            t_el.set(_XML_SPACE, "preserve")
        parts.append(t_el)

    for ch in new_text:
        if ch == "\t":
            _flush_buf()
            parts.append(OxmlElement("w:tab"))
        elif ch == "\n":
            _flush_buf()
            parts.append(OxmlElement("w:br"))
        else:
            buf.append(ch)
    _flush_buf()

    for offset, node in enumerate(parts):
        run_el.insert(insert_at + offset, node)


def _minimal_diff_span(old: str, new: str) -> tuple[int, int, str]:
    """Return `(prefix_len, suffix_len, minimal_new)` stripping shared prefix and suffix."""
    prefix = 0
    max_prefix = min(len(old), len(new))
    while prefix < max_prefix and old[prefix] == new[prefix]:
        prefix += 1

    suffix = 0
    max_suffix = min(len(old) - prefix, len(new) - prefix)
    while suffix < max_suffix and old[len(old) - 1 - suffix] == new[len(new) - 1 - suffix]:
        suffix += 1

    minimal_new = new[prefix : len(new) - suffix if suffix else len(new)]
    return prefix, suffix, minimal_new


def apply_run_replacements(
    runs: Sequence[Any],
    replacements: Sequence[tuple[str, str]],
) -> dict[str, int]:
    """Replace target text across run objects in place while preserving run formatting.

    First narrows each replacement to its minimal changed span (stripping common prefix/suffix)
    so replacing `"40 crates"` with `"41 crates"` edits only the bold `"40"` run and leaves
    an adjacent italic `" crates"` run untouched.
    """
    counts: dict[str, int] = {old: 0 for old, _ in replacements}
    if not runs:
        return counts

    for old, new in replacements:
        if not old or old == new:
            continue

        # Single pass over the text advances past newly inserted text to prevent double-replace.
        prefix_len, suffix_len, minimal_new = _minimal_diff_span(old, new)
        search_from = 0
        while True:
            full_text = "".join(run.text for run in runs)
            idx = full_text.find(old, search_from)
            if idx == -1:
                break

            # Edit only the minimal changed window inside the matched substring.
            edit_start = idx + prefix_len
            edit_end = idx + len(old) - suffix_len
            char_map: list[tuple[int, int]] = []
            for run_idx, run in enumerate(runs):
                for char_idx in range(len(run.text)):
                    char_map.append((run_idx, char_idx))

            if edit_start == edit_end:
                # Pure insertion inside `old`; prefer the preceding run when past match start.
                if edit_start > idx:
                    target_run, target_offset = char_map[edit_start - 1]
                    insert_at = target_offset + 1
                elif edit_start < len(char_map):
                    target_run, insert_at = char_map[edit_start]
                else:
                    target_run, insert_at = len(runs) - 1, len(runs[-1].text)
                text = runs[target_run].text
                _set_run_text(runs[target_run], text[:insert_at] + minimal_new + text[insert_at:])
            else:
                first_run, first_offset = char_map[edit_start]
                last_run, last_offset = char_map[edit_end - 1]
                if first_run == last_run:
                    text = runs[first_run].text
                    _set_run_text(
                        runs[first_run],
                        text[:first_offset] + minimal_new + text[last_offset + 1 :],
                    )
                else:
                    first_text = runs[first_run].text
                    last_text = runs[last_run].text
                    _set_run_text(runs[first_run], first_text[:first_offset] + minimal_new)
                    for mid_idx in range(first_run + 1, last_run):
                        _set_run_text(runs[mid_idx], "")
                    _set_run_text(runs[last_run], last_text[last_offset + 1 :])

            counts[old] += 1
            search_from = idx + len(new)

    return counts


def _normalize_replacements(
    replacements: Mapping[str, str] | Sequence[tuple[str, str]],
) -> list[tuple[str, str]]:
    if isinstance(replacements, Mapping):
        return [(str(k), str(v)) for k, v in replacements.items()]
    return [(str(old), str(new)) for old, new in replacements]


def inspect_docx(path: str | Path) -> dict[str, Any]:
    """Return structured JSON describing paragraphs, run formatting, tables, and sections."""
    from docx import Document

    source = Path(path)
    if not source.is_file():
        raise FileNotFoundError(f"DOCX not found: {source}")

    doc = Document(str(source))
    paragraphs = []
    for p_idx, para in enumerate(doc.paragraphs):
        runs = []
        for r_idx, run in enumerate(para.runs):
            size = run.font.size.pt if run.font.size is not None else None
            runs.append(
                {
                    "index": r_idx,
                    "text": run.text,
                    "bold": run.bold,
                    "italic": run.italic,
                    "underline": run.underline,
                    "font_name": run.font.name,
                    "font_size_pt": size,
                }
            )
        paragraphs.append(
            {
                "index": p_idx,
                "style": para.style.name if para.style is not None else None,
                "text": para.text,
                "runs": runs,
            }
        )

    tables = []
    for t_idx, table in enumerate(doc.tables):
        rows = [[cell.text for cell in row.cells] for row in table.rows]
        tables.append({"index": t_idx, "row_count": len(rows), "rows": rows})

    sections = [
        {
            "index": s_idx,
            "page_width_in": round(sec.page_width.inches, 2) if sec.page_width else None,
            "page_height_in": round(sec.page_height.inches, 2) if sec.page_height else None,
        }
        for s_idx, sec in enumerate(doc.sections)
    ]

    return {
        "path": str(source),
        "paragraph_count": len(paragraphs),
        "table_count": len(tables),
        "paragraphs": paragraphs,
        "tables": tables,
        "sections": sections,
    }


def _iter_table_paragraphs(table):
    for row in table.rows:
        seen: set[int] = set()
        for cell in row.cells:
            cell_id = id(cell._tc)
            if cell_id in seen:
                continue
            seen.add(cell_id)
            yield from cell.paragraphs
            for nested in cell.tables:
                yield from _iter_table_paragraphs(nested)


def replace_run_text(
    src: str | Path,
    dst: str | Path,
    replacements: Mapping[str, str] | Sequence[tuple[str, str]],
    *,
    include_tables: bool = True,
    include_headers_footers: bool = False,
) -> dict[str, Any]:
    """Replace text inside a `.docx` preserving styles, headings, tables, and run formatting."""
    from docx import Document

    source = Path(src)
    if not source.is_file():
        raise FileNotFoundError(f"DOCX not found: {source}")

    pairs = _normalize_replacements(replacements)
    doc = Document(str(source))
    totals: dict[str, int] = {old: 0 for old, _ in pairs}

    paragraphs = list(doc.paragraphs)
    if include_tables:
        for table in doc.tables:
            paragraphs.extend(_iter_table_paragraphs(table))
    if include_headers_footers:
        for section in doc.sections:
            for container in (section.header, section.footer):
                paragraphs.extend(container.paragraphs)
                for table in container.tables:
                    paragraphs.extend(_iter_table_paragraphs(table))

    seen_paragraphs: set[int] = set()
    for para in paragraphs:
        para_el = getattr(para, "_p", para)
        para_id = id(para_el)
        if para_id in seen_paragraphs:
            continue
        seen_paragraphs.add(para_id)
        counts = apply_run_replacements(para.runs, pairs)
        for key, count in counts.items():
            totals[key] = totals.get(key, 0) + count

    destination = Path(dst)
    destination.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(destination))

    return {
        "source": str(source),
        "destination": str(destination),
        "replacements_applied": sum(totals.values()),
        "per_pair": totals,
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
    """Open a rendered PNG with Pillow and verify dimensions and non-uniform pixels."""
    path = Path(png_path)
    with Image.open(path) as img:
        img.verify()
    with Image.open(path) as img:
        width, height = img.size
        nonblank = min(width, height) >= min_side and any(
            low != high for low, high in img.convert("RGB").getextrema()
        )
    return {"path": str(path), "width": width, "height": height, "nonblank": nonblank}


def render_docx_pages(
    docx_path: str | Path,
    out_dir: str | Path,
    dpi: int = 150,
    *,
    timeout: int = 60,
) -> dict[str, Any]:
    """Convert a `.docx` to PDF via isolated LibreOffice, render PNGs, and verify nonblank pages."""
    source = Path(docx_path)
    if not source.is_file():
        raise FileNotFoundError(f"DOCX not found: {source}")

    destination = Path(out_dir)
    destination.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env.setdefault("SAL_USE_VCLPLUGIN", "svp")

    pdf_path = destination / f"{source.stem}.pdf"
    if pdf_path.is_file() or pdf_path.is_symlink():
        pdf_path.unlink()

    with tempfile.TemporaryDirectory(prefix="docx-lo-profile-") as profile:
        cmd = build_soffice_pdf_cmd(source, destination, Path(profile))
        subprocess.run(cmd, capture_output=True, text=True, env=env, check=True, timeout=timeout)

    if not pdf_path.is_file():
        raise RuntimeError(f"LibreOffice did not produce expected PDF: {pdf_path}")

    for stale_png in destination.glob("page-*.png"):
        if stale_png.is_file() or stale_png.is_symlink():
            stale_png.unlink()

    prefix = destination / "page"
    subprocess.run(
        ["pdftoppm", "-png", "-r", str(dpi), str(pdf_path), str(prefix)],
        capture_output=True,
        check=True,
        timeout=timeout,
    )
    png_files = sorted(destination.glob("page-*.png"))
    pages = [verify_nonblank_png(png) for png in png_files]
    return {
        "source": str(source),
        "pdf_path": str(pdf_path),
        "page_count": len(pages),
        "all_nonblank": bool(pages) and all(p["nonblank"] for p in pages),
        "pages": pages,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Inspect, edit, and render Word (.docx) files.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_inspect = subparsers.add_parser("inspect", help="Inspect paragraphs, runs, and tables.")
    p_inspect.add_argument("docx_path")

    p_replace = subparsers.add_parser("replace", help="Run-preserving text replacement.")
    p_replace.add_argument("src")
    p_replace.add_argument("dst")
    p_replace.add_argument(
        "--map-json",
        required=True,
        help="JSON object mapping old text to replacement text",
    )
    p_replace.add_argument("--headers-footers", action="store_true")

    p_render = subparsers.add_parser("render", help="Render DOCX to PDF and verified PNG pages.")
    p_render.add_argument("docx_path")
    p_render.add_argument("out_dir")
    p_render.add_argument("--dpi", type=int, default=150)

    args = parser.parse_args(argv)
    if args.command == "inspect":
        payload = inspect_docx(args.docx_path)
    elif args.command == "replace":
        mapping = json.loads(args.map_json)
        if not isinstance(mapping, dict):
            raise ValueError("--map-json must be a JSON object")
        payload = replace_run_text(
            args.src,
            args.dst,
            mapping,
            include_headers_footers=args.headers_footers,
        )
    else:
        payload = render_docx_pages(args.docx_path, args.out_dir, dpi=args.dpi)

    print(json.dumps(payload, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
