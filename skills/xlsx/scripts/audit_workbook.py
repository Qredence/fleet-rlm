"""Dual-mode Excel workbook auditor for Fleet-RLM.

Opens workbooks in both formula mode (`data_only=False`) and cached-value mode
(`data_only=True`) via `openpyxl` (with a standard-library OOXML fallback when
`openpyxl` is unavailable) and reports hidden rows, merged ranges, formulas,
missing caches, cross-sheet references, and potential off-by-one SUM omissions.
"""

from __future__ import annotations

import argparse
import json
import posixpath
import re
import zipfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

_MAIN_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_CELL_RE = re.compile(r"^\$?([A-Z]{1,3})\$?([0-9]+)$")
_SIMPLE_SUM_RE = re.compile(
    r"^\s*=\s*SUM\(\s*\$?([A-Z]{1,3})\$?([0-9]+)\s*:\s*\$?([A-Z]{1,3})\$?([0-9]+)\s*\)\s*$",
    re.IGNORECASE,
)
_CROSS_SHEET_REF_RE = re.compile(
    r"(?:'((?:[^']|'')+)'|([A-Za-z_][A-Za-z0-9_.]*))!(\$?[A-Z]{1,3}\$?[0-9]+(?::\$?[A-Z]{1,3}\$?[0-9]+)?)"
)
_FORMULA_TOKEN_RE = re.compile(
    r'"(?:""|[^"])*"'
    r"|'(?:''|[^'])*'"
    r"|\[[^\]]*\]"
    r"|[A-Za-z_][A-Za-z0-9_.]*!"
    r"|(?<![A-Za-z0-9_])(\$?)([A-Z]{1,3})(\$?)([0-9]+)(?![A-Za-z0-9_(!])"
)


def _col_to_index(col: str) -> int:
    num = 0
    for ch in col.upper():
        num = num * 26 + (ord(ch) - ord("A") + 1)
    return num


def _index_to_col(index: int) -> str:
    chars: list[str] = []
    n = index
    while n > 0:
        n, rem = divmod(n - 1, 26)
        chars.append(chr(ord("A") + rem))
    return "".join(reversed(chars))


def _parse_coord(coord: str) -> tuple[str, int]:
    match = _CELL_RE.fullmatch(coord.strip())
    if match is None:
        raise ValueError(f"Invalid cell coordinate: {coord!r}")
    return match.group(1).upper(), int(match.group(2))


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _clean_number(value: float) -> int | float:
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return round(value, 10) if isinstance(value, float) else value


def _extract_cross_sheet_refs(formula: str) -> list[str]:
    refs: list[str] = []
    for quoted, bare, target in _CROSS_SHEET_REF_RE.findall(formula):
        sheet = quoted.replace("''", "'") if quoted else bare
        ref = f"{sheet}!{target}"
        if ref not in refs:
            refs.append(ref)
    return refs


def _translate_formula(master_formula: str, master_coord: str, target_coord: str) -> str:
    """Translate relative cell references in a shared master formula to `target_coord`."""
    m_col, m_row = _parse_coord(master_coord)
    t_col, t_row = _parse_coord(target_coord)
    dcol = _col_to_index(t_col) - _col_to_index(m_col)
    drow = t_row - m_row

    def _shift(match: re.Match[str]) -> str:
        col_abs, col_str, row_abs, row_str = match.groups()
        if col_str is None:
            return match.group(0)
        new_col_idx = _col_to_index(col_str) + (0 if col_abs else dcol)
        new_row_idx = int(row_str) + (0 if row_abs else drow)
        if new_col_idx < 1 or new_row_idx < 1:
            return match.group(0)
        return f"{col_abs}{_index_to_col(new_col_idx)}{row_abs}{new_row_idx}"

    return _FORMULA_TOKEN_RE.sub(_shift, master_formula)


def _check_sum_range_omission(
    formula_coord: str,
    formula: str,
    raw_cells: Mapping[str, Any],
    formula_coords: set[str],
) -> dict[str, Any] | None:
    """Detect simple vertical/horizontal SUM formulas that stop short of adjacent numeric cells."""
    match = _SIMPLE_SUM_RE.fullmatch(formula)
    if match is None:
        return None
    col1, row1_s, col2, row2_s = match.groups()
    col1, col2 = col1.upper(), col2.upper()
    row1, row2 = int(row1_s), int(row2_s)
    fcol, frow = _parse_coord(formula_coord)

    # Vertical column SUM placed below the summed block: e.g. A4 has =SUM(A2:A2) while A3=8.
    if col1 == col2 == fcol and row1 <= row2 < frow:
        omitted: list[str] = []
        omitted_sum = 0.0
        for r in range(row2 + 1, frow):
            coord = f"{col1}{r}"
            val = raw_cells.get(coord)
            if coord not in formula_coords and _is_number(val):
                omitted.append(coord)
                omitted_sum += float(val)
        if omitted:
            range_sum = sum(
                float(raw_cells[f"{col1}{r}"])
                for r in range(row1, row2 + 1)
                if f"{col1}{r}" not in formula_coords and _is_number(raw_cells.get(f"{col1}{r}"))
            )
            last_row = _parse_coord(omitted[-1])[1]
            return {
                "range": f"{col1}{row1}:{col2}{row2}",
                "omitted_cells": omitted,
                "range_sum": _clean_number(range_sum),
                "full_sum": _clean_number(range_sum + omitted_sum),
                "suggested_range": f"{col1}{row1}:{col1}{last_row}",
            }

    # Horizontal row SUM placed to the right of the summed block.
    if row1 == row2 == frow:
        c1, c2, fc = _col_to_index(col1), _col_to_index(col2), _col_to_index(fcol)
        if c1 <= c2 < fc:
            omitted_h: list[str] = []
            omitted_sum_h = 0.0
            for c in range(c2 + 1, fc):
                coord = f"{_index_to_col(c)}{row1}"
                val = raw_cells.get(coord)
                if coord not in formula_coords and _is_number(val):
                    omitted_h.append(coord)
                    omitted_sum_h += float(val)
            if omitted_h:
                range_sum_h = sum(
                    float(raw_cells[f"{_index_to_col(c)}{row1}"])
                    for c in range(c1, c2 + 1)
                    if f"{_index_to_col(c)}{row1}" not in formula_coords
                    and _is_number(raw_cells.get(f"{_index_to_col(c)}{row1}"))
                )
                return {
                    "range": f"{col1}{row1}:{col2}{row2}",
                    "omitted_cells": omitted_h,
                    "range_sum": _clean_number(range_sum_h),
                    "full_sum": _clean_number(range_sum_h + omitted_sum_h),
                    "suggested_range": f"{col1}{row1}:{omitted_h[-1]}",
                }
    return None


def analyze_sheet_data(
    *,
    raw_cells: Mapping[str, Any],
    cached_cells: Mapping[str, Any],
    formula_cells: Mapping[str, str],
    hidden_rows: Sequence[int],
    merged_ranges: Sequence[str],
    max_row: int,
    max_column: int,
    shared_meta: Mapping[str, Mapping[str, str | None]] | None = None,
) -> dict[str, Any]:
    """Build the standardized audit dictionary for a single worksheet."""
    hidden_sorted = sorted({int(r) for r in hidden_rows})
    hidden_set = set(hidden_sorted)
    merged_sorted = sorted(str(rng) for rng in merged_ranges)
    formula_coords = set(formula_cells)

    formulas: list[dict[str, Any]] = []
    cross_sheet_refs: list[dict[str, Any]] = []

    def _sort_key(coord: str) -> tuple[int, int]:
        col, row = _parse_coord(coord)
        return row, _col_to_index(col)

    for coord in sorted(formula_cells, key=_sort_key):
        formula_str = formula_cells[coord]
        cached_val = cached_cells.get(coord)
        refs = _extract_cross_sheet_refs(formula_str)
        omission = _check_sum_range_omission(coord, formula_str, raw_cells, formula_coords)
        item: dict[str, Any] = {
            "cell": coord,
            "formula": formula_str,
            "cached_value": cached_val,
            "cache_missing": cached_val is None,
            "cross_sheet_refs": refs,
            "suspected_range_omission": omission,
        }
        if shared_meta and coord in shared_meta:
            item.update(shared_meta[coord])
        formulas.append(item)
        if refs:
            cross_sheet_refs.append({"cell": coord, "formula": formula_str, "targets": refs})

    # Summarize numeric non-formula columns split by visible vs hidden rows.
    col_values: dict[str, list[tuple[int, float]]] = {}
    for coord, val in raw_cells.items():
        if coord in formula_coords or not _is_number(val):
            continue
        col, row = _parse_coord(coord)
        col_values.setdefault(col, []).append((row, float(val)))

    numeric_summaries: dict[str, dict[str, Any]] = {}
    for col in sorted(col_values, key=_col_to_index):
        entries = sorted(col_values[col], key=lambda item: item[0])
        all_sum = sum(v for _, v in entries)
        vis_sum = sum(v for r, v in entries if r not in hidden_set)
        hid_sum = sum(v for r, v in entries if r in hidden_set)
        numeric_summaries[col] = {
            "all_rows_sum": _clean_number(all_sum),
            "visible_rows_sum": _clean_number(vis_sum),
            "hidden_rows_sum": _clean_number(hid_sum),
            "non_formula_numeric_rows": [r for r, _ in entries],
        }

    return {
        "max_row": max_row,
        "max_column": max_column,
        "hidden_rows": hidden_sorted,
        "merged_ranges": merged_sorted,
        "formulas": formulas,
        "cross_sheet_refs": cross_sheet_refs,
        "numeric_column_summaries": numeric_summaries,
    }


def _load_sheets_openpyxl(path: Path) -> tuple[list[str], dict[str, dict[str, Any]]]:
    from openpyxl import load_workbook
    from openpyxl.worksheet.formula import ArrayFormula

    wb_formula = load_workbook(path, data_only=False)
    wb_cached = load_workbook(path, data_only=True)
    try:
        worksheets = list(wb_formula.worksheets)
        sheet_names = [ws.title for ws in worksheets]
        sheets: dict[str, dict[str, Any]] = {}
        for ws_f in worksheets:
            name = ws_f.title
            ws_c = wb_cached[name]
            raw_cells: dict[str, Any] = {}
            cached_cells: dict[str, Any] = {}
            formula_cells: dict[str, str] = {}

            for (_, _), cell in sorted(ws_f._cells.items()):
                val = cell.value
                if val is None:
                    continue
                coord = cell.coordinate
                if isinstance(val, ArrayFormula):
                    text = val.text if val.text.startswith("=") else f"={val.text}"
                    formula_cells[coord] = text
                    raw_cells[coord] = text
                    cached_cells[coord] = ws_c[coord].value
                elif cell.data_type == "f" and isinstance(val, str):
                    formula_cells[coord] = val
                    raw_cells[coord] = val
                    cached_cells[coord] = ws_c[coord].value
                else:
                    raw_cells[coord] = val
                    cached_cells[coord] = ws_c[coord].value

            hidden_rows = [
                int(row_idx)
                for row_idx, dim in ws_f.row_dimensions.items()
                if getattr(dim, "hidden", False)
            ]
            merged_ranges = [str(rng) for rng in ws_f.merged_cells.ranges]
            sheets[name] = analyze_sheet_data(
                raw_cells=raw_cells,
                cached_cells=cached_cells,
                formula_cells=formula_cells,
                hidden_rows=hidden_rows,
                merged_ranges=merged_ranges,
                max_row=ws_f.max_row,
                max_column=ws_f.max_column,
            )
        return sheet_names, sheets
    finally:
        wb_formula.close()
        wb_cached.close()


def _parse_xml_number(text: str) -> int | float | str:
    try:
        num = float(text)
    except ValueError:
        return text
    return int(num) if num.is_integer() and "." not in text and "e" not in text.lower() else num


def _load_sheets_stdlib(path: Path) -> tuple[list[str], dict[str, dict[str, Any]]]:
    """Pure-stdlib OOXML fallback mirroring `openpyxl` dual-mode inspection."""
    with zipfile.ZipFile(path) as archive:
        wb_root = ET.fromstring(archive.read("xl/workbook.xml"))
        rels_root = ET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
        rels = {rel.get("Id"): rel for rel in rels_root}

        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in archive.namelist():
            ss_root = ET.fromstring(archive.read("xl/sharedStrings.xml"))
            for si in ss_root.findall(f"{_MAIN_NS}si"):
                parts = [t.text or "" for t in si.iter(f"{_MAIN_NS}t")]
                shared_strings.append("".join(parts))

        sheet_names: list[str] = []
        sheets: dict[str, dict[str, Any]] = {}
        for sheet_el in wb_root.iter(f"{_MAIN_NS}sheet"):
            name = sheet_el.get("name") or ""
            rel_id = next(
                (val for key, val in sheet_el.attrib.items() if key.endswith("}id")),
                None,
            )
            rel = rels.get(rel_id)
            if rel is None or not rel.get("Type", "").endswith("/worksheet"):
                continue
            target = rel.get("Target", "")
            part = (
                target.lstrip("/")
                if target.startswith("/")
                else posixpath.normpath(posixpath.join("xl", target))
            )
            ws_root = ET.fromstring(archive.read(part))
            raw_cells: dict[str, Any] = {}
            cached_cells: dict[str, Any] = {}
            formula_cells: dict[str, str] = {}
            shared_formulas: dict[str, tuple[str, str]] = {}
            shared_meta: dict[str, dict[str, str | None]] = {}
            hidden_rows: list[int] = []
            max_row = 0
            max_col = 0

            sheet_data = ws_root.find(f"{_MAIN_NS}sheetData")
            if sheet_data is not None:
                for row_el in sheet_data.findall(f"{_MAIN_NS}row"):
                    r_attr = row_el.get("r")
                    row_num = int(r_attr) if r_attr else max_row + 1
                    max_row = max(max_row, row_num)
                    if row_el.get("hidden") in ("1", "true", "True"):
                        hidden_rows.append(row_num)
                    for cell_el in row_el.findall(f"{_MAIN_NS}c"):
                        coord = cell_el.get("r")
                        if not coord:
                            continue
                        col_str, c_row = _parse_coord(coord)
                        max_row = max(max_row, c_row)
                        max_col = max(max_col, _col_to_index(col_str))
                        cell_type = cell_el.get("t", "n")
                        f_el = cell_el.find(f"{_MAIN_NS}f")
                        v_el = cell_el.find(f"{_MAIN_NS}v")
                        is_el = cell_el.find(f"{_MAIN_NS}is")

                        cached_val: Any = None
                        if cell_type == "inlineStr" and is_el is not None:
                            cached_val = "".join(t.text or "" for t in is_el.iter(f"{_MAIN_NS}t"))
                        elif v_el is not None and v_el.text is not None:
                            if cell_type == "s":
                                cached_val = shared_strings[int(v_el.text)]
                            elif cell_type == "b":
                                cached_val = v_el.text == "1"
                            elif cell_type in ("str", "e"):
                                cached_val = v_el.text
                            else:
                                cached_val = _parse_xml_number(v_el.text)

                        if f_el is not None:
                            f_text = (f_el.text or "").strip()
                            f_type = f_el.get("t")
                            f_si = f_el.get("si")
                            if f_text:
                                formula = f_text if f_text.startswith("=") else f"={f_text}"
                                if f_type == "shared" and f_si is not None:
                                    shared_formulas[f_si] = (coord, formula)
                                    shared_meta[coord] = {
                                        "shared_index": f_si,
                                        "shared_master": coord,
                                    }
                            elif f_type == "shared" and f_si is not None:
                                if f_si in shared_formulas:
                                    master_coord, master_formula = shared_formulas[f_si]
                                    formula = _translate_formula(
                                        master_formula, master_coord, coord
                                    )
                                    shared_meta[coord] = {
                                        "shared_index": f_si,
                                        "shared_master": master_coord,
                                    }
                                else:
                                    formula = "="
                                    shared_meta[coord] = {
                                        "shared_index": f_si,
                                        "shared_master": None,
                                    }
                            else:
                                formula = "="
                            formula_cells[coord] = formula
                            raw_cells[coord] = formula
                            cached_cells[coord] = cached_val
                        elif cached_val is not None:
                            raw_cells[coord] = cached_val
                            cached_cells[coord] = cached_val

            merged_ranges = [
                mc.get("ref", "")
                for mc in ws_root.findall(f".//{_MAIN_NS}mergeCell")
                if mc.get("ref")
            ]
            sheet_names.append(name)
            sheets[name] = analyze_sheet_data(
                raw_cells=raw_cells,
                cached_cells=cached_cells,
                formula_cells=formula_cells,
                hidden_rows=hidden_rows,
                merged_ranges=merged_ranges,
                max_row=max_row,
                max_column=max_col,
                shared_meta=shared_meta,
            )
    return sheet_names, sheets


def audit_workbook(path: str | Path, *, prefer_openpyxl: bool = True) -> dict[str, Any]:
    """Audit an `.xlsx`/`.xlsm` workbook in formula and cached-value modes."""
    source = Path(path)
    if not source.is_file():
        raise FileNotFoundError(f"Workbook not found: {source}")

    engine = "stdlib"
    if prefer_openpyxl:
        try:
            sheet_names, sheets = _load_sheets_openpyxl(source)
            engine = "openpyxl"
        except ImportError:
            sheet_names, sheets = _load_sheets_stdlib(source)
    else:
        sheet_names, sheets = _load_sheets_stdlib(source)

    missing_cache_cells: list[str] = []
    suspected_range_issues: list[dict[str, Any]] = []
    formula_count = 0

    for sheet_name in sheet_names:
        for entry in sheets[sheet_name]["formulas"]:
            formula_count += 1
            qualified = f"{sheet_name}!{entry['cell']}"
            if entry["cache_missing"]:
                missing_cache_cells.append(qualified)
            if entry["suspected_range_omission"] is not None:
                suspected_range_issues.append(
                    {
                        "cell": qualified,
                        "formula": entry["formula"],
                        **entry["suspected_range_omission"],
                    }
                )

    return {
        "path": str(source),
        "engine": engine,
        "sheet_names": sheet_names,
        "sheets": sheets,
        "formula_count": formula_count,
        "missing_cache_cells": missing_cache_cells,
        "suspected_range_issues": suspected_range_issues,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Dual-mode Excel workbook auditor.")
    parser.add_argument("workbook", help="Path to .xlsx or .xlsm workbook")
    args = parser.parse_args(argv)
    print(json.dumps(audit_workbook(args.workbook), indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
