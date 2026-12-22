"""Excel formula recalculation and error scanner using headless LibreOffice.

Adapted for Fleet-RLM from `anthropics/skills/skills/xlsx/scripts/recalc.py`
(Apache-2.0 License, Copyright Anthropic). Modified to remove external helper
dependencies, enforce isolated LibreOffice user profiles inline, use the Python
standard library XML parser with DTD guards, and add a `--convert-to xlsx`
fallback when headless macro execution does not rewrite the working copy.

LibreOffice recalculates a copy of the workbook; only computed cached values are
spliced back into the original workbook XML so formatting, styles, merged cells,
and hidden rows remain untouched.
"""

from __future__ import annotations

import contextlib
import copy
import html
import io
import json
import os
import platform
import posixpath
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import zipfile
from collections.abc import Sequence
from decimal import Decimal, InvalidOperation
from pathlib import Path
from xml.etree import ElementTree as ET
from xml.parsers import expat

MACRO_FILENAME = "Module1.xba"
SOFFICE_MISSING = "soffice not found on PATH; LibreOffice is required to recalculate"
MAX_LOCATIONS = 100

RECALCULATE_MACRO = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<!DOCTYPE script:module PUBLIC "-//OpenOffice.org//DTD OfficeDocument 1.0//EN" "module.dtd">\n'
    '<script:module xmlns:script="http://openoffice.org/2000/script" '
    'script:name="Module1" script:language="StarBasic">\n'
    "    Sub RecalculateAndSave()\n"
    "      ThisComponent.calculateAll()\n"
    "      ThisComponent.store()\n"
    "      ThisComponent.close(True)\n"
    "    End Sub\n"
    "</script:module>"
)

EXCEL_ERRORS = ["#VALUE!", "#DIV/0!", "#REF!", "#NAME?", "#NULL!", "#NUM!", "#N/A"]

_MAIN_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_CELL_REF_RE = re.compile(r"([A-Z]{1,3})([0-9]+)")
MAX_MERGE_CHECKS = 1_000_000
_MERGE_RE = re.compile(rb'<(?:\w+:)?mergeCell\b[^>]*\bref="([^"]*)"')

MAX_ARRAY_CELLS = 1_000_000
_ATTRS = rb"""((?:[^>"']|"[^"]*"|'[^']*')*?)"""
_ROW_OR_CELL_RE = re.compile(
    rb"<((?:\w+:)?)(?:row(?=[\s/>])" + _ATTRS + rb"/?>"
    rb"|c(?=[\s/>])" + _ATTRS + rb"(?:/>|>(.*?)</\1c\s*>))",
    re.DOTALL,
)
_F_RE = re.compile(
    rb"<(?:\w+:)?f(?=[\s/>])" + _ATTRS + rb"(?:/>|>(.*?)</(?:\w+:)?f\s*>)", re.DOTALL
)
_V_RE = re.compile(rb"<(?:\w+:)?v(?=[\s/>])[^>]*?(?:/>|>(.*?)</(?:\w+:)?v\s*>)", re.DOTALL)
_T_OR_VM_RE = re.compile(rb"""\s(?:t|vm)\s*=\s*(?:"[^"]*"|'[^']*')""")
_EXT_LST_RE = re.compile(rb"<(?:\w+:)?extLst\b.*</(?:\w+:)?extLst\s*>", re.DOTALL)
_NAME_ERROR = (b"e", b"#NAME?")
_STRING_RE = re.compile(r'"[^"]*"')
_QUOTED_RE = re.compile(r""""[^"]*"|'[^']*'|\[[^\[\]]*\]""")
_CALL_RE = re.compile(r"(?<![\w.])([A-Za-z_][\w.]*)\(")
_DELIMS = r"\s+\-*/^&=<>(),;:!%{}#@~|"
_WORD_RE = re.compile(rf"(?<![^{_DELIMS}])[^{_DELIMS}]+(?![^{_DELIMS}]|[(!])")
_EXTERNAL_REF_RE = re.compile(r"""(?<![\w"\[])'?\[[1-9]\d*\][^!"\[\]]*'?!""")
_PREFIX_RE = re.compile(r"^(?:_xlfn\.|_xlws\.)+", re.IGNORECASE)
UNBALANCED = "unbalanced brackets"
TOO_LONG = "sheet name over 31 characters"

_STORED_BARE = frozenset(
    "CUBEVALUE CUBEMEMBER CUBESET CUBESETCOUNT CUBERANKEDMEMBER CUBEKPIMEMBER CUBEMEMBERPROPERTY "
    "RTD CALL DBCS PHONETIC REGISTER.ID SQL.REQUEST USDOLLAR BAHTTEXT ECMA.CEILING".split()
)
LIBREOFFICE_LACKS = _STORED_BARE | frozenset(
    "XLOOKUP XMATCH SORT SORTBY FILTER UNIQUE SEQUENCE RANDARRAY LET LAMBDA MAP REDUCE SCAN "
    "MAKEARRAY BYROW BYCOL ISOMITTED TEXTBEFORE TEXTAFTER TEXTSPLIT VSTACK HSTACK TOROW TOCOL "
    "WRAPROWS WRAPCOLS TAKE DROP CHOOSEROWS CHOOSECOLS EXPAND VALUETOTEXT ARRAYTOTEXT REGEXTEST "
    "REGEXEXTRACT REGEXREPLACE PERCENTOF GROUPBY PIVOTBY TRIMRANGE IMAGE STOCKHISTORY FIELDVALUE "
    "PY COPILOT TRANSLATE DETECTLANGUAGE ANCHORARRAY SINGLE BINOM.DIST.RANGE IMCOSH IMCOT IMCSC "
    "IMCSCH IMSEC IMSECH IMSINH IMTAN QUERYSTRING".split()
)


def _attr_re(name: bytes) -> re.Pattern[bytes]:
    return re.compile(rb"\s" + name + rb"""\s*=\s*(?:"([^"]*)"|'([^']*)')""")


_R_RE, _T_RE, _REF_RE, _SI_RE = (
    _attr_re(b"r"),
    _attr_re(b"t"),
    _attr_re(b"ref"),
    _attr_re(b"si"),
)


def _get_soffice_env() -> dict[str, str]:
    env = os.environ.copy()
    env.setdefault("SAL_USE_VCLPLUGIN", "svp")
    return env


def _run_soffice(args: list[str], *, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["soffice", *args],
        capture_output=True,
        text=True,
        env=_get_soffice_env(),
        timeout=timeout,
        check=False,
    )


def has_gtimeout() -> bool:
    try:
        subprocess.run(["gtimeout", "--version"], capture_output=True, timeout=1, check=False)
        return True
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False


def _stamp(path: str | Path) -> tuple[int, int]:
    st = os.stat(path)
    return st.st_mtime_ns, st.st_size


def setup_libreoffice_macro(profile_dir: Path, timeout: int = 30) -> tuple[str | None, str | None]:
    url = profile_dir.as_uri()
    try:
        _run_soffice(
            ["--headless", "--terminate_after_init", f"-env:UserInstallation={url}"],
            timeout=timeout,
        )
    except FileNotFoundError:
        return None, SOFFICE_MISSING
    except subprocess.TimeoutExpired:
        return None, "LibreOffice timed out creating its profile; formulas were NOT recalculated"

    macro_dir = profile_dir / "user" / "basic" / "Standard"
    if not macro_dir.exists():
        return None, "LibreOffice did not create a usable profile; formulas were NOT recalculated"

    try:
        (macro_dir / MACRO_FILENAME).write_text(RECALCULATE_MACRO, encoding="utf-8")
    except OSError as exc:
        return None, f"Could not install the recalculation macro: {exc}"

    return url, None


def _existing_cells(ws) -> list:
    if not hasattr(ws, "iter_rows"):
        return []
    return [ws._cells[key] for key in sorted(ws._cells)]


def _utf8_or_refuse(data: bytes, what: str) -> None:
    declared = re.search(rb"""<\?xml[^>]*\sencoding\s*=\s*["']([^"']+)""", data[:200])
    utf8 = declared is None or declared[1].lower().replace(b"-", b"") == b"utf8"
    if data[:2] in (b"\xff\xfe", b"\xfe\xff") or b"\x00" in data[:64] or not utf8:
        raise ValueError(f"{what} is not in UTF-8, which is all this script can read")


def _reject_dtd(data: bytes, what: str) -> None:
    if b"<!DOCTYPE" in data or b"<!ENTITY" in data:
        raise ValueError(f"{what} contains a DTD/ENTITY declaration, which is not permitted")


def _xml(data: bytes, what: str = "an XML part") -> ET.Element:
    _utf8_or_refuse(data, what)
    _reject_dtd(data, what)
    return ET.fromstring(data)


def _is_workbook(path: str | Path) -> bool:
    try:
        with zipfile.ZipFile(path) as archive:
            return _workbook_part(archive) is not None
    except Exception:
        return False


def _part_that_is_not_xml(path: str | Path) -> str | None:
    with zipfile.ZipFile(path) as archive:
        for item in archive.infolist():
            if not item.filename.endswith((".xml", ".rels")) or item.file_size > 50_000_000:
                continue
            data = archive.read(item)
            plain = data.replace(b"\x00", b"") if b"\x00" in data[:64] else data
            if b"<!" in plain:
                continue
            try:
                expat.ParserCreate().Parse(data, True)
            except expat.ExpatError as exc:
                return f"{item.filename} is not well-formed XML: {exc}"
    return None


def _has_formulas(path: str | Path) -> bool:
    try:
        with zipfile.ZipFile(path) as archive:
            for _, part_name in _worksheets(archive, any_namespace=True):
                raw = archive.read(part_name)
                plain = raw.replace(b"\x00", b"") if b"\x00" in raw[:64] else raw
                if re.search(rb"<(?:\w+:)?f[\s/>]", plain):
                    return True
                if b"<!" not in plain:
                    expat.ParserCreate().Parse(raw, True)
        return False
    except Exception:
        return True


def _convert_copy_to_xlsx(
    copy_path: str,
    profile_url: str,
    out_dir: Path,
    timeout: int,
) -> tuple[str | None, str | None]:
    """Fallback recalculation using headless LibreOffice `--convert-to xlsx`."""
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        "soffice",
        "--headless",
        "--norestore",
        f"-env:UserInstallation={profile_url}",
        "--convert-to",
        "xlsx",
        "--outdir",
        str(out_dir),
        copy_path,
    ]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            env=_get_soffice_env(),
            timeout=timeout + 15,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return None, (
            f"LibreOffice timed out after {timeout}s; formulas were NOT recalculated. "
            "Re-run with a longer timeout."
        )
    except FileNotFoundError:
        return None, SOFFICE_MISSING

    if result.returncode != 0:
        detail = (result.stderr or "").strip() or f"soffice exited {result.returncode}"
        return None, f"LibreOffice failed to convert copy: {detail}"

    converted = out_dir / (Path(copy_path).stem + ".xlsx")
    if not converted.is_file():
        return None, "LibreOffice conversion produced no recalculated .xlsx output"
    return str(converted), None


def recalc(filename: str | Path, timeout: int = 30) -> dict:
    """Recalculate all formulas in an Excel workbook and return structured JSON diagnostics."""
    file_path = Path(filename)
    if not file_path.exists():
        return {"error": f"File {filename} does not exist"}

    abs_path = os.path.realpath(file_path)

    if not _is_workbook(abs_path):
        return {"error": f"{filename} is not an .xlsx or .xlsm workbook; recalc.py cannot read it"}

    if not _has_formulas(abs_path):
        report = _report(str(filename))
        if "error" not in report:
            return report
        broken = _part_that_is_not_xml(abs_path)
        if broken:
            return {"error": f"{broken}; {filename} is unchanged"}
        return {"status": "success", "total_errors": 0, "error_summary": {}, "total_formulas": 0}

    if not (os.access(abs_path, os.W_OK) and os.access(os.path.dirname(abs_path), os.W_OK)):
        return {"error": f"{filename} or its folder is not writable; recalc.py needs both"}

    if shutil.which("soffice") is None:
        return {"error": SOFFICE_MISSING}

    with tempfile.TemporaryDirectory(prefix="recalc-lo-", ignore_cleanup_errors=True) as work:
        work_path = Path(work)
        copy_file = work_path / "copy" / os.path.basename(abs_path)
        profile_dir = work_path / "profile"
        try:
            copy_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(abs_path, copy_file)
            profile_dir.mkdir()
        except OSError as exc:
            return {"error": f"Could not copy {filename} for LibreOffice to work on: {exc}"}
        return _recalc_with_profile(
            str(filename), abs_path, str(copy_file), timeout, profile_dir, work_path / "converted"
        )


def _recalc_with_profile(
    filename: str,
    abs_path: str,
    copy_path: str,
    timeout: int,
    profile_dir: Path,
    convert_dir: Path,
) -> dict:
    started = time.monotonic()
    profile_url, err = setup_libreoffice_macro(profile_dir, timeout=timeout)
    remaining = max(5, int(timeout - (time.monotonic() - started)))

    recalculated_source: str | None = None
    if err is None and profile_url is not None:
        before = _stamp(copy_path)
        cmd = [
            "soffice",
            "--headless",
            "--norestore",
            f"-env:UserInstallation={profile_url}",
            "vnd.sun.star.script:Standard.Module1.RecalculateAndSave?language=Basic&location=application",
            copy_path,
        ]
        if platform.system() == "Linux" and shutil.which("timeout"):
            cmd = ["timeout", str(remaining), *cmd]
        elif platform.system() == "Darwin" and has_gtimeout():
            cmd = ["gtimeout", str(remaining), *cmd]

        timed_out = (
            f"LibreOffice timed out after {remaining}s; formulas were NOT recalculated. "
            "Re-run with a longer timeout."
        )
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                env=_get_soffice_env(),
                timeout=remaining + 15,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return {"error": timed_out}
        except FileNotFoundError:
            return {"error": SOFFICE_MISSING}

        if result.returncode == 124:
            return {"error": timed_out}

        try:
            rewritten = result.returncode == 0 and _stamp(copy_path) != before
        except OSError:
            rewritten = False
        if rewritten:
            recalculated_source = copy_path

    if recalculated_source is None:
        if err == SOFFICE_MISSING:
            return {"error": SOFFICE_MISSING}
        fallback_profile = profile_dir.parent / "profile-convert"
        fallback_profile.mkdir(exist_ok=True)
        converted, conv_err = _convert_copy_to_xlsx(
            copy_path, fallback_profile.as_uri(), convert_dir, remaining
        )
        if conv_err is not None or converted is None:
            return {"error": conv_err or err or "LibreOffice recalculation failed"}
        recalculated_source = converted

    try:
        found = _write_values(abs_path, recalculated_source)
    except Exception as exc:
        why = f"which is unchanged: {str(exc) or type(exc).__name__}"
        return {"error": f"Could not write the new values into {filename}, {why}"}

    return _report(filename, found)


def _error_in(text: str) -> str | None:
    if "#" in text:
        for err in EXCEL_ERRORS:
            if err in text:
                return err
    return None


def _rich_text(node: ET.Element) -> str:
    runs = node.findall(f"{_MAIN_NS}t") + node.findall(f"{_MAIN_NS}r/{_MAIN_NS}t")
    return "".join(t.text or "" for t in runs)


def _row_major(coordinate: str) -> tuple[int, int]:
    address = _CELL_REF_RE.fullmatch(coordinate)
    if address is None:
        raise ValueError(f"{coordinate[:20]!r} is not the address of a cell")
    column, row = address.groups()
    number = 0
    for letter in column:
        number = number * 26 + ord(letter) - ord("A") + 1
    return int(row), number


def _merged_ranges(sheet_xml: bytes) -> list[tuple[int, int, int, int]]:
    ranges = []
    for ref in _MERGE_RE.findall(sheet_xml):
        first, _, last = ref.decode().partition(":")
        if last:
            ranges.append((*_row_major(first), *_row_major(last)))
    return ranges


def _hidden_by_a_merge(
    merged: list[tuple[int, int, int, int]],
    row: int,
    column: int,
) -> bool:
    return any(
        top <= row <= bottom and left <= column <= right and (row, column) != (top, left)
        for top, left, bottom, right in merged
    )


def _workbook_part(archive: zipfile.ZipFile) -> str | None:
    if "_rels/.rels" not in archive.namelist():
        return None
    for rel in _xml(archive.read("_rels/.rels"), "_rels/.rels"):
        if rel.get("Type", "").endswith("/officeDocument"):
            name = posixpath.normpath(rel.get("Target", "")).lstrip("/")
            return name if name in archive.namelist() else None
    return None


def _workbook_xml(archive: zipfile.ZipFile) -> ET.Element:
    name = _workbook_part(archive)
    if name is None:
        raise ValueError("the package names no workbook part")
    if archive.getinfo(name).file_size > 50_000_000:
        raise ValueError(f"{name} is too large to be a workbook's")
    return _xml(archive.read(name), name)


def _worksheets(archive: zipfile.ZipFile, any_namespace: bool = False) -> list[tuple[str, str]]:
    workbook = _workbook_xml(archive)
    if not any_namespace and workbook.tag != f"{_MAIN_NS}workbook":
        namespace = workbook.tag.partition("}")[0].lstrip("{")
        if "/ooxml/" in namespace:
            raise ValueError("it is in Strict Open XML format, which this script cannot edit")
        raise ValueError(f"its XML is in a namespace this script does not read ({namespace})")
    wb_part = _workbook_part(archive)
    assert wb_part is not None
    folder, file_name = posixpath.split(wb_part)
    rels_name = posixpath.join(folder, "_rels", f"{file_name}.rels")
    rels = {rel.get("Id"): rel for rel in _xml(archive.read(rels_name), rels_name)}
    found: list[tuple[str, str]] = []
    for sheet in workbook.iter():
        if not sheet.tag.endswith("}sheet"):
            continue
        rel_id = next((value for key, value in sheet.attrib.items() if key.endswith("}id")), None)
        rel = rels.get(rel_id)
        if rel is None or not rel.get("Type", "").endswith("/worksheet"):
            continue
        target = rel.get("Target", "")
        if target.startswith("/"):
            part_name = target.lstrip("/")
        else:
            part_name = posixpath.normpath(posixpath.join(folder, target))
        found.append((sheet.get("name") or "", part_name))
    return found


def _sheet_names(archive: zipfile.ZipFile) -> list[str]:
    return [s.get("name") or "" for s in _workbook_xml(archive).iter() if s.tag.endswith("}sheet")]


def _scan_xml(filename: str | Path) -> tuple[dict[str, list[str]], int]:
    error_details: dict[str, list[str]] = {err: [] for err in EXCEL_ERRORS}
    formula_count = 0
    merge_checks = 0

    with zipfile.ZipFile(filename) as archive:
        shared_errors: dict[int, str] = {}
        shared_equals: set[int] = set()
        if "xl/sharedStrings.xml" in archive.namelist():
            raw_ss = archive.read("xl/sharedStrings.xml")
            _utf8_or_refuse(raw_ss, "xl/sharedStrings.xml")
            _reject_dtd(raw_ss, "xl/sharedStrings.xml")
            index = 0
            for _, node in ET.iterparse(io.BytesIO(raw_ss)):
                if node.tag != f"{_MAIN_NS}si":
                    continue
                text = _rich_text(node).replace("x005F_", "")
                err = _error_in(text)
                if err:
                    shared_errors[index] = err
                if text.startswith("="):
                    shared_equals.add(index)
                index += 1
                node.clear()

        for sheet_name, part_name in _worksheets(archive):
            found = []
            xml = archive.read(part_name)
            _utf8_or_refuse(xml, part_name)
            _reject_dtd(xml, part_name)
            merged = _merged_ranges(xml)
            for _, node in ET.iterparse(io.BytesIO(xml)):
                if node.tag == f"{_MAIN_NS}row":
                    node.clear()
                if node.tag != f"{_MAIN_NS}c":
                    continue
                coord = node.get("r")
                if coord is None:
                    raise ValueError("a cell without its address")
                formula = node.find(f"{_MAIN_NS}f")
                is_formula = formula is not None and formula.get("t") != "dataTable"
                err = None
                cell_type = node.get("t", "n")
                if cell_type == "s":
                    v_text = node.findtext(f"{_MAIN_NS}v")
                    if v_text is not None:
                        ss_idx = int(v_text)
                        err = shared_errors.get(ss_idx)
                        is_formula = is_formula or (formula is None and ss_idx in shared_equals)
                elif cell_type not in ("n", "b", "d"):
                    inline = node.find(f"{_MAIN_NS}is")
                    text = node.findtext(f"{_MAIN_NS}v") if inline is None else _rich_text(inline)
                    err = _error_in(text or "")
                    is_formula = is_formula or (formula is None and (text or "").startswith("="))
                if not is_formula and not err:
                    continue
                row, column = _row_major(coord)
                merge_checks += len(merged)
                if merge_checks > MAX_MERGE_CHECKS:
                    raise ValueError("too many merged ranges for this many cells")
                if _hidden_by_a_merge(merged, row, column):
                    continue
                formula_count += int(is_formula)
                if err:
                    found.append(((row, column), err, coord))
            for _, err, coordinate in sorted(found):
                error_details[err].append(f"{sheet_name}!{coordinate}")

    return error_details, formula_count


def _scan_with_openpyxl(filename: str | Path) -> tuple[dict[str, list[str]], int]:
    from openpyxl import load_workbook
    from openpyxl.worksheet.formula import ArrayFormula

    error_details: dict[str, list[str]] = {err: [] for err in EXCEL_ERRORS}
    wb = load_workbook(filename, data_only=True)
    for sheet_name in wb.sheetnames:
        ws = wb[sheet_name]
        for cell in _existing_cells(ws):
            if isinstance(cell.value, str):
                err = _error_in(cell.value)
                if err:
                    error_details[err].append(f"{sheet_name}!{cell.coordinate}")
    wb.close()

    wb_formulas = load_workbook(filename, data_only=False)
    formula_count = 0
    for sheet_name in wb_formulas.sheetnames:
        ws = wb_formulas[sheet_name]
        for cell in _existing_cells(ws):
            val = cell.value
            if isinstance(val, ArrayFormula):
                val = val.text
            if isinstance(val, str) and val.startswith("="):
                formula_count += 1
    wb_formulas.close()

    return error_details, formula_count


def _sheet_names_too_long(filename: str | Path) -> list[str]:
    try:
        with zipfile.ZipFile(filename) as archive:
            return [name for name in _sheet_names(archive) if len(name or "") > 31]
    except Exception:
        return []


def _report(filename: str | Path, found: dict[str, list[str]] | None = None) -> dict:
    try:
        try:
            error_details, formula_count = _scan_xml(filename)
        except Exception:
            error_details, formula_count = _scan_with_openpyxl(filename)
    except Exception as exc:
        return {"error": str(exc)}

    found = found or {}
    kept = found.get("not_computed", [])
    apart = set(kept) | set(found.get("#NAME?", ()))
    in_file = [where for where in error_details["#NAME?"] if where not in apart]
    error_details["#NAME?"] = in_file + found.get("#NAME?", [])
    for error in EXCEL_ERRORS:
        if error != "#NAME?":
            error_details[error] += found.get(error, [])
    error_details[UNBALANCED] = found.get(UNBALANCED, [])
    error_details[TOO_LONG] = _sheet_names_too_long(filename)

    total_errors = sum(len(locations) for locations in error_details.values())
    result: dict = {
        "status": "success" if total_errors == 0 else "errors_found",
        "total_errors": total_errors,
        "error_summary": {},
    }

    for err_type, locations in error_details.items():
        if locations:
            entry: dict = {"count": len(locations), "locations": locations[:MAX_LOCATIONS]}
            if len(locations) > MAX_LOCATIONS:
                entry["locations_truncated"] = len(locations) - MAX_LOCATIONS
            result["error_summary"][err_type] = entry

    result["total_formulas"] = formula_count
    if kept:
        result["not_computed"] = {"count": len(kept), "locations": kept[:MAX_LOCATIONS]}
        if len(kept) > MAX_LOCATIONS:
            result["not_computed"]["locations_truncated"] = len(kept) - MAX_LOCATIONS
    return result


def _attr(pattern: re.Pattern[bytes], attrs: bytes) -> bytes | None:
    match = pattern.search(attrs)
    if match is None:
        return None
    return match[1] if match[1] is not None else match[2]


def _sheet_data_span(xml: bytes) -> tuple[int, int] | None:
    if b"<!" in xml:
        return None
    parser = expat.ParserCreate(namespace_separator="}")
    depth, found = [0], []

    def start(name: str, _attributes: dict) -> None:
        depth[0] += 1
        if depth[0] == 2 and name == _MAIN_NS[1:] + "sheetData" and not found:
            found.append(parser.CurrentByteIndex)

    def end(name: str) -> None:
        if depth[0] == 2 and name == _MAIN_NS[1:] + "sheetData" and len(found) == 1:
            found.append(parser.CurrentByteIndex)
        depth[0] -= 1

    parser.StartElementHandler, parser.EndElementHandler = start, end
    parser.Parse(xml, True)
    return (found[0], found[1]) if len(found) == 2 else None


def _cells(xml: bytes):
    span = _sheet_data_span(xml)
    row = column = 0
    for match in _ROW_OR_CELL_RE.finditer(xml, *span) if span else ():
        if match[3] is None:
            number = _attr(_R_RE, match[2])
            row, column = int(number) if number else row + 1, 0
            continue
        ref = _attr(_R_RE, match[3])
        if ref:
            row, column = _row_major(ref.decode())
        else:
            column += 1
        yield row, column, match


def _sheet_xml(archive: zipfile.ZipFile, part_name: str) -> bytes:
    xml = archive.read(part_name)
    _utf8_or_refuse(xml, part_name)
    body = xml[3:] if xml.startswith(b"\xef\xbb\xbf") else xml
    if b"<!" in xml or body.count(b"<?") > bool(re.match(rb"<\?xml\s", body)):
        raise ValueError(
            f"{part_name} holds a comment, CDATA, a DTD or a processing instruction, which this "
            "script cannot edit. Load and save the workbook with openpyxl first, or leave it as is"
        )
    try:
        expat.ParserCreate().Parse(xml, True)
    except expat.ExpatError as exc:
        raise ValueError(f"{part_name} is not well-formed XML: {exc}") from None
    return xml


def _array_cells(xml: bytes, budget: int) -> dict[tuple[int, int], tuple[int, int]]:
    cells: dict[tuple[int, int], tuple[int, int]] = {}
    for formula in _F_RE.finditer(xml):
        if _attr(_T_RE, formula[1]) not in (b"array", b"dataTable"):
            continue
        first, _, last = (_attr(_REF_RE, formula[1]) or b"").decode().partition(":")
        if not last:
            continue
        (top, left), (bottom, right) = _row_major(first), _row_major(last)
        if bottom < top or right < left:
            continue
        if len(cells) + (bottom - top + 1) * (right - left + 1) > budget:
            continue
        cells.update(
            ((r, c), (top, left)) for r in range(top, bottom + 1) for c in range(left, right + 1)
        )
    return cells


def _computed(
    copy_path: str | Path,
    array_cells: dict[str, dict[tuple[int, int], tuple[int, int]]],
    names: list[str],
) -> tuple[dict[str, dict[tuple[int, int], tuple[bytes, bytes]]], dict[str, set[tuple[int, int]]]]:
    computed: dict[str, dict[tuple[int, int], tuple[bytes, bytes]]] = {}
    lacked: dict[str, set[tuple[int, int]]] = {}
    with zipfile.ZipFile(copy_path) as archive:
        strings: list[str] | None = None
        its_names = _sheet_names(archive)
        by_name = {ours.casefold(): ours for ours in names}
        ours = {its: by_name[its.casefold()] for its in its_names if its.casefold() in by_name}
        if len(its_names) == len(names):
            for its, in_that_place in zip(its_names, names, strict=True):
                if its not in ours and in_that_place not in ours.values():
                    ours[its] = in_that_place
        for name, part_name in _worksheets(archive):
            name = ours.get(name, name)
            cells = computed.setdefault(name, {})
            lacks = lacked.setdefault(name, set())
            wanted = array_cells.get(name, ())
            for row, column, match in _cells(archive.read(part_name)):
                content = match[4] or b""
                if (row, column) not in wanted and not _F_RE.search(content):
                    continue
                val = _V_RE.search(content)
                kind, text = _attr(_T_RE, match[3]) or b"n", val and val[1]
                if text is not None and kind == b"s":
                    if strings is None:
                        shared = _xml(archive.read("xl/sharedStrings.xml"), "xl/sharedStrings.xml")
                        strings = [_rich_text(si) for si in shared.iter(f"{_MAIN_NS}si")]
                    kind, text = b"str", html.escape(strings[int(text)], quote=False).encode()
                formula = _F_RE.search(content)
                its_formula = (formula and formula[2]) or b""
                if re.search(rb"[a-z]", its_formula):
                    called = [_PREFIX_RE.sub("", n) for n in _called(_text(its_formula))]
                    if any(n != n.upper() and n.upper() in LIBREOFFICE_LACKS for n in called):
                        lacks.add((row, column))
                    if _calls_its_own(_text(its_formula)):
                        kind, text = _NAME_ERROR
                if text is not None and (kind == b"str" or (text and kind in (b"n", b"b", b"e"))):
                    cells[row, column] = (kind, text)
    return computed, lacked


def _same_value(old_kind: bytes, old: bytes | None, kind: bytes, text: bytes) -> bool:
    if old is None:
        return False
    if (old_kind, old) == (kind, text):
        return True
    if {old_kind, kind} <= {b"n", b"b"}:
        if old_kind != kind:
            return False
        try:
            return Decimal(old.decode()) == Decimal(text.decode())
        except (InvalidOperation, UnicodeDecodeError):
            return False
    return old_kind == kind and html.unescape(old.decode()) == html.unescape(text.decode())


def _cell_with_value(
    match: re.Match[bytes], formula: re.Match[bytes] | None, kind: bytes, text: bytes
) -> bytes:
    prefix = match[1] or b""
    attrs = _T_OR_VM_RE.sub(b"", match[3])
    if kind != b"n":
        attrs += b' t="' + kind + b'"'
    kept = b"" if formula is None else match[4][: formula.end()]
    ext_lst = _EXT_LST_RE.search(match[4] or b"")
    rest = ext_lst[0] if ext_lst else b""
    return b"<%sc%s>%s<%sv>%s</%sv>%s</%sc>" % (
        prefix,
        attrs,
        kept,
        prefix,
        text,
        prefix,
        rest,
        prefix,
    )


def _coordinate(row: int, column: int) -> str:
    letters = ""
    while column:
        column, index = divmod(column - 1, 26)
        letters = chr(ord("A") + index) + letters
    return f"{letters}{row}"


def _text(formula: bytes) -> str:
    text = formula.decode()
    for entity, character in (("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"'), ("&apos;", "'")):
        text = text.replace(entity, character)
    return text.replace("&amp;", "&")


def _called(formula: str) -> list[str]:
    names = _CALL_RE.findall(_QUOTED_RE.sub("", formula))
    return [name for name in names if not name.lower().startswith("_xlpm.")]


def _lacking(name: str) -> bool | None:
    bare = _PREFIX_RE.sub("", name)
    if bare.upper() not in LIBREOFFICE_LACKS:
        return None
    return bare != name or bare.upper() in _STORED_BARE


def _calls_its_own(formula: str) -> bool:
    names = [_PREFIX_RE.sub("", name) for name in _called(formula)]
    return any(name != name.upper() and name != name.lower() for name in names)


def _unbalanced(formula: str) -> bool:
    bare = _QUOTED_RE.sub("", formula)
    return bare.count("(") != bare.count(")")


def _reads_another_workbook(formula: str, reaching: set[str] | frozenset[str]) -> bool:
    plain = _STRING_RE.sub("", formula)
    if _EXTERNAL_REF_RE.search(plain):
        return True
    words = _WORD_RE.findall(_QUOTED_RE.sub("", plain)) if reaching else ()
    return any(word.lower() in reaching for word in words)


def _names_reaching_another_workbook(archive: zipfile.ZipFile) -> set[str]:
    reaching: set[str] = set()
    used_by: dict[str, set[str]] = {}
    for name in _workbook_xml(archive).iter(f"{_MAIN_NS}definedName"):
        key, plain = name.get("name", "").lower(), _STRING_RE.sub("", name.text or "")
        if _EXTERNAL_REF_RE.search(plain):
            reaching.add(key)
        for word in _WORD_RE.findall(_QUOTED_RE.sub("", plain)):
            used_by.setdefault(word.lower(), set()).add(key)
    todo = list(reaching)
    while todo:
        for user in used_by.get(todo.pop(), ()):
            if user not in reaching:
                reaching.add(user)
                todo.append(user)
    return reaching


def _verdict(formula: str, reaching: set[str] | frozenset[str] = frozenset()) -> str | None:
    lacking = [_lacking(name) for name in _called(formula)]
    if False in lacking:
        return "mistake"
    if _reads_another_workbook(formula, reaching):
        return "link"
    return "lacks" if True in lacking else None


_ROW_BLOCK_RE = re.compile(
    rb"<((?:\w+:)?row)(?=[\s/>])" + _ATTRS + rb"(?:/>|>(.*?)</\1\s*>)", re.DOTALL
)


def _new_cell_xml(prefix: bytes, row: int, column: int, kind: bytes, text: bytes) -> bytes:
    coord = _coordinate(row, column).encode()
    type_attr = b"" if kind == b"n" else b' t="' + kind + b'"'
    return b'<%sc r="%s"%s><%sv>%s</%sv></%sc>' % (
        prefix,
        coord,
        type_attr,
        prefix,
        text,
        prefix,
        prefix,
    )


def _insert_cells_in_row(
    row_xml: bytes, prefix: bytes, row: int, to_insert: Sequence[tuple[int, bytes, bytes]]
) -> bytes:
    row_match = _ROW_BLOCK_RE.fullmatch(row_xml)
    if row_match is None:
        return row_xml
    tag, attrs, body = row_match[1], row_match[2], row_match[3]
    if body is None:
        inserted = b"".join(
            _new_cell_xml(prefix, row, col, kind, text) for col, kind, text in to_insert
        )
        return b"<%s%s>%s</%s>" % (tag, attrs, inserted, tag)
    out: list[bytes] = []
    pos = 0
    pending = list(sorted(to_insert, key=lambda item: item[0]))
    p_idx = 0
    prev_col = 0
    for c_match in re.finditer(
        rb"<((?:\w+:)?c)(?=[\s/>])" + _ATTRS + rb"(?:/>|>(.*?)</\1\s*>)", body, re.DOTALL
    ):
        ref = _attr(_R_RE, c_match[2])
        col_num: int | None = None
        if ref:
            ref_match = _CELL_REF_RE.fullmatch(ref.decode("ascii", errors="ignore"))
            if ref_match:
                col_num = 0
                for ch in ref_match[1]:
                    col_num = col_num * 26 + (ord(ch) - ord("A") + 1)
        if col_num is None:
            col_num = prev_col + 1
        prev_col = col_num
        while p_idx < len(pending) and pending[p_idx][0] < col_num:
            col, kind, text = pending[p_idx]
            out.append(body[pos : c_match.start()])
            pos = c_match.start()
            out.append(_new_cell_xml(prefix, row, col, kind, text))
            p_idx += 1
    out.append(body[pos:])
    while p_idx < len(pending):
        col, kind, text = pending[p_idx]
        out.append(_new_cell_xml(prefix, row, col, kind, text))
        p_idx += 1
    return b"<%s%s>%s</%s>" % (tag, attrs, b"".join(out), tag)


def _insert_missing_array_cells(
    xml: bytes, missing: dict[tuple[int, int], tuple[bytes, bytes]]
) -> bytes | None:
    sd_match = re.search(
        rb"<((?:\w+:)?sheetData)(?=[\s/>])" + _ATTRS + rb"(?:/>|>(.*?)</\1\s*>)", xml, re.DOTALL
    )
    if sd_match is None:
        return None
    sd_tag, sd_attrs, sd_body = sd_match[1], sd_match[2], sd_match[3]
    prefix = sd_tag[:-9]
    by_row: dict[int, list[tuple[int, bytes, bytes]]] = {}
    for (row, col), (kind, text) in sorted(missing.items()):
        by_row.setdefault(row, []).append((col, kind, text))
    pending_rows = sorted(by_row)
    r_idx = 0
    out: list[bytes] = []
    pos = 0
    body = sd_body or b""
    prev_row = 0
    for row_match in _ROW_BLOCK_RE.finditer(body):
        r_attr = _attr(_R_RE, row_match[2])
        cur_row = int(r_attr) if r_attr and r_attr.isdigit() else prev_row + 1
        prev_row = cur_row
        while r_idx < len(pending_rows) and pending_rows[r_idx] < cur_row:
            new_row = pending_rows[r_idx]
            cells = b"".join(
                _new_cell_xml(prefix, new_row, col, kind, text)
                for col, kind, text in by_row[new_row]
            )
            out.append(body[pos : row_match.start()])
            pos = row_match.start()
            out.append(b'<%srow r="%d">%s</%srow>' % (prefix, new_row, cells, prefix))
            r_idx += 1
        if r_idx < len(pending_rows) and pending_rows[r_idx] == cur_row:
            out.append(body[pos : row_match.start()])
            out.append(_insert_cells_in_row(row_match[0], prefix, cur_row, by_row[cur_row]))
            pos = row_match.end()
            r_idx += 1
    out.append(body[pos:])
    while r_idx < len(pending_rows):
        new_row = pending_rows[r_idx]
        cells = b"".join(
            _new_cell_xml(prefix, new_row, col, kind, text) for col, kind, text in by_row[new_row]
        )
        out.append(b'<%srow r="%d">%s</%srow>' % (prefix, new_row, cells, prefix))
        r_idx += 1
    new_sd = b"<%s%s>%s</%s>" % (sd_tag, sd_attrs, b"".join(out), sd_tag)
    return xml[: sd_match.start()] + new_sd + xml[sd_match.end() :]


def _splice(
    xml: bytes,
    computed: dict[tuple[int, int], tuple[bytes, bytes]],
    lacked: set[tuple[int, int]] | tuple[()],
    array_cells: dict[tuple[int, int], tuple[int, int]],
    sheet_name: str,
    reaching: set[str] | frozenset[str],
    found: dict[str, list[str]],
) -> bytes:
    out, done = [], 0
    filling: set[tuple[int, int]] = set()
    filled: set[tuple[int, int]] = set()
    shared: dict[bytes, str | None] = {}
    for row, column, match in _cells(xml):
        content = match[4] or b""
        formula = _F_RE.search(content)
        if formula is None and array_cells.get((row, column)) not in filling:
            continue
        val = _V_RE.search(content, formula.end() if formula else 0)
        old = val and (val[1] or b"")
        kind = _attr(_T_RE, match[3]) or b"n"
        new = computed.get((row, column))
        verdict = None
        where = f"{sheet_name}!{_coordinate(row, column)}"
        if formula is None:
            filled.add((row, column))
        else:
            text, si = _text(formula[2] or b""), _attr(_SI_RE, formula[1])
            verdict = _verdict(text, reaching) if text else (shared.get(si) if si else None)
            if text and si:
                shared[si] = verdict
            if verdict == "lacks" and (row, column) not in lacked:
                verdict = None
            if _unbalanced(text):
                found[UNBALANCED].append(where)
        if verdict or new is None or new == _NAME_ERROR:
            if formula is not None:
                has_value = bool(old) or (old is not None and kind == b"str")
                held = has_value and (kind, old) != _NAME_ERROR
                no_value_held = not verdict and new == _NAME_ERROR and not held
                mistake = verdict == "mistake" or no_value_held
                found["#NAME?" if mistake else "not_computed"].append(where)
            continue
        if formula is not None:
            filling.add((row, column))
        if _same_value(kind, old, *new):
            continue
        out += [xml[done : match.start()], _cell_with_value(match, formula, *new)]
        done = match.end()
    missing_values: dict[tuple[int, int], tuple[bytes, bytes]] = {}
    deferred_errors: list[tuple[str, str]] = []
    for cell, first in array_cells.items():
        new = computed.get(cell)
        held_by_the_sheet = cell == first or cell in filled
        if first not in filling or held_by_the_sheet:
            continue
        if new is None:
            found["not_computed"].append(f"{sheet_name}!{_coordinate(*cell)}")
        elif new[0] == b"e":
            error = new[1].decode()
            if error != "#NAME?" and error in EXCEL_ERRORS:
                deferred_errors.append((error, f"{sheet_name}!{_coordinate(*cell)}"))
            missing_values[cell] = new
        else:
            missing_values[cell] = new
    result = b"".join([*out, xml[done:]]) if out else xml
    if missing_values:
        patched = _insert_missing_array_cells(result, missing_values)
        if patched is None:
            for error, loc in deferred_errors:
                found.setdefault(error, []).append(loc)
            for cell in sorted(missing_values):
                found["not_computed"].append(f"{sheet_name}!{_coordinate(*cell)}")
        else:
            result = patched
    return result


def _replace_parts(path: str | Path, parts: dict[str, bytes]) -> None:
    path_str = str(path)
    handle, new_path = tempfile.mkstemp(
        dir=os.path.dirname(path_str) or ".", prefix=".recalc-", suffix=Path(path_str).suffix
    )
    try:
        with (
            os.fdopen(handle, "wb") as out,
            zipfile.ZipFile(path_str) as old,
            zipfile.ZipFile(out, "w") as new,
        ):
            new.comment = old.comment
            for item in old.infolist():
                if item.filename in parts:
                    new.writestr(item, parts[item.filename])
                    continue
                with old.open(item) as source, new.open(copy.copy(item), "w") as target:
                    shutil.copyfileobj(source, target)
        status = os.stat(path_str)
        with contextlib.suppress(OSError, AttributeError):
            os.chown(new_path, status.st_uid, status.st_gid)
        shutil.copystat(path_str, new_path)
        os.utime(new_path)
        os.replace(new_path, path_str)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(new_path)
        raise


def _write_values(path: str | Path, copy_path: str | Path) -> dict[str, list[str]]:
    with zipfile.ZipFile(path) as archive:
        sheets = _worksheets(archive)
        reaching = _names_reaching_another_workbook(archive)
        array_cells = {}
        for name, part_name in sheets:
            budget = MAX_ARRAY_CELLS - sum(map(len, array_cells.values()))
            array_cells[name] = _array_cells(_sheet_xml(archive, part_name), budget)
        computed, lacked = _computed(copy_path, array_cells, _sheet_names(archive))
        parts: dict[str, bytes] = {}
        found: dict[str, list[str]] = {"#NAME?": [], UNBALANCED: [], "not_computed": []}
        for name, part_name in sheets:
            xml = archive.read(part_name)
            if name not in computed and _F_RE.search(xml):
                raise ValueError(
                    f"LibreOffice's copy has no sheet called {name!r}: it renames or drops some "
                    "sheets, such as one whose name is over 31 characters, so this sheet's "
                    "formulas cannot be recalculated"
                )
            cells = computed.get(name, {})
            lacks = lacked.get(name, ())
            new_xml = _splice(xml, cells, lacks, array_cells[name], name, reaching, found)
            if new_xml is not xml:
                try:
                    expat.ParserCreate().Parse(new_xml, True)
                except expat.ExpatError as exc:
                    raise ValueError(f"editing {part_name} as text broke its XML ({exc})") from None
                parts[part_name] = new_xml
    if parts:
        _replace_parts(path, parts)
    return found


def main() -> None:
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    args = sys.argv[1:]

    if not args:
        print("Usage: python recalc.py <excel_file> [timeout_seconds]")
        sys.exit(1)

    filename = args[0]
    try:
        timeout = int(args[1]) if len(args) > 1 else 30
    except ValueError:
        result = {"error": f"timeout must be an integer number of seconds, got {args[1]!r}"}
        print(json.dumps(result, indent=2))
        sys.exit(1)

    result = recalc(filename, timeout)
    print(json.dumps(result, indent=2))
    sys.exit(1 if "error" in result else 0)


if __name__ == "__main__":
    main()
