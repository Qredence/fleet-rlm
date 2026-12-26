"""Unit tests for Fleet-RLM's bundled Office & Document skills and helper scripts."""

from __future__ import annotations

import ast
import importlib.util
import io
import json
import shutil
import subprocess
import sys
import zipfile
from dataclasses import dataclass
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from fleet_rlm.skills import SkillRegistry, render_active_skills

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_DIR.parent
SKILLS_DIR = BACKEND_DIR / "skills"
OFFICE_SKILLS = ("pdf", "xlsx", "docx", "pptx")

BANNED_MODULES = frozenset(
    {
        "pdfplumber",
        "reportlab",
        "fitz",
        "pymupdf",
        "markitdown",
        "defusedxml",
        "seaborn",
        "statsmodels",
        "pingouin",
        "plotly",
        "duckdb",
        "polars",
    }
)
BANNED_TEXT_TERMS = (
    "pdfplumber",
    "reportlab",
    "pymupdf",
    "fitz",
    "markitdown",
    "pandoc",
    "docx-js",
    "pptxgenjs",
    "defusedxml",
    "pip install",
    "seaborn",
    "statsmodels",
    "pingouin",
    "plotly",
    "duckdb",
    "polars",
)


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_fixtures():
    return _load_module(
        "fleet_eval_fixtures_office_test", BACKEND_DIR / "eval_datasets/fixtures.py"
    )


def _build_depot_pdf_bytes() -> bytes:
    """Build a synthetic 3-page PDF matching `bundled_skill_cases._pdf()`."""
    from matplotlib.backends.backend_pdf import PdfPages
    from matplotlib.figure import Figure
    from PIL import ImageFont

    stream = io.BytesIO()
    with PdfPages(stream) as pdf:
        page = Figure(figsize=(4, 3))
        page.text(0.1, 0.8, "North depot shipped 42 crates.")
        pdf.savefig(page)

        scan = Figure(figsize=(4, 3))
        image = Image.new("L", (700, 140), "white")
        ImageDraw.Draw(image).text(
            (18, 40), "Seal code: VA74", font=ImageFont.load_default(size=50), fill=0
        )
        scan.subplots().imshow(image, cmap="gray", vmin=0, vmax=255)
        scan.axes[0].set_axis_off()
        pdf.savefig(scan)

        illustration = Figure(figsize=(4, 3))
        illustration.subplots().imshow([[0, 1], [1, 0]], cmap="gray")
        illustration.axes[0].set_axis_off()
        pdf.savefig(illustration)
    return stream.getvalue()


# ---------------------------------------------------------------------------
# Skill frontmatter, preview budget, notices, and package-boundary gates
# ---------------------------------------------------------------------------


def test_office_skills_frontmatter_budget_and_deleted_document_extraction():
    assert not (SKILLS_DIR / "document-extraction").exists()

    registry = SkillRegistry.load(SKILLS_DIR)
    by_name = {skill.name: skill for skill in registry.skills}
    assert "document-extraction" not in by_name

    rendered_sections: dict[str, str] = {}
    for name in OFFICE_SKILLS:
        assert name in by_name, f"Missing office skill: {name}"
        skill = by_name[name]
        assert len(skill.description) <= 300, f"{name} description exceeds 300 chars"
        assert 1100 <= len(skill.body) <= 1800, f"{name} body is {len(skill.body)} chars"
        assert "do not print" in skill.body.lower()

        support = sorted(
            p.relative_to(SKILLS_DIR / name).as_posix()
            for sub in ("scripts", "references")
            if (SKILLS_DIR / name / sub).is_dir()
            for p in (SKILLS_DIR / name / sub).rglob("*")
            if p.is_file() and "__pycache__" not in p.parts
        )
        assert support, f"{name} must include scripts/ and references/"
        header = (
            f"## {name}\nSkill dir: /tmp/fleet-skills/{name} "
            f"({', '.join(support)}; run scripts directly, do not dump source/refs unless stuck)\n"
        )
        rendered_sections[name] = header + skill.body

    for idx, left in enumerate(OFFICE_SKILLS):
        for right in OFFICE_SKILLS[idx + 1 :]:
            pair_text = rendered_sections[left] + "\n\n" + rendered_sections[right]
            assert len(pair_text) <= 4000, f"Pair ({left}, {right}) exceeds 4000 preview chars"


def test_pptx_skill_import_lines_work_as_written(monkeypatch):
    skills = [s for s in SkillRegistry.load(SKILLS_DIR).skills if s.name in ("docx", "pptx")]
    active_skills = render_active_skills(
        skills, skill_dirs={skill.name: str(SKILLS_DIR / skill.name) for skill in skills}
    )
    pptx = next(skill for skill in skills if skill.name == "pptx")
    snippet = pptx.body.split("```python\n")[1].split("```")[0]
    monkeypatch.setattr(sys, "path", list(sys.path))
    namespace = {"active_skills": active_skills}
    exec(snippet, namespace)
    assert namespace["skill_dir"] == str(SKILLS_DIR / "pptx")
    assert callable(namespace["render_pptx_slides"])


def test_office_skills_have_no_banned_imports_or_terms_and_isolate_soffice():
    notices = SKILLS_DIR / "THIRD_PARTY_NOTICES.md"
    assert notices.is_file()
    notices_text = notices.read_text(encoding="utf-8")
    for required in (
        "Apache",
        "MIT",
        "anthropics/skills",
        "anthropics/knowledge-work-plugins",
        "openai/skills",
        "K-Dense-AI/scientific-agent-skills",
        "bytedance/deer-flow",
        "NousResearch/hermes-agent",
        "recalc.py",
    ):
        assert required in notices_text

    files_to_scan: list[Path] = [notices]
    for name in OFFICE_SKILLS:
        for path in sorted((SKILLS_DIR / name).rglob("*")):
            if path.is_file() and path.suffix != ".pptx" and "__pycache__" not in path.parts:
                files_to_scan.append(path)

    for path in files_to_scan:
        raw = path.read_text(encoding="utf-8")
        lowered = raw.lower()
        for banned in BANNED_TEXT_TERMS:
            assert banned not in lowered, f"Banned term {banned!r} found in {path}"
        if path.suffix == ".py":
            tree = ast.parse(raw, filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        assert alias.name.split(".")[0] not in BANNED_MODULES
                elif isinstance(node, ast.ImportFrom) and node.module:
                    assert node.module.split(".")[0] not in BANNED_MODULES
            if '"soffice"' in raw or "'soffice'" in raw:
                assert "-env:UserInstallation=" in raw, f"Missing isolated profile in {path}"


# ---------------------------------------------------------------------------
# PDF skill helper tests
# ---------------------------------------------------------------------------


def test_pdf_tools_pure_python_classification_and_spec_validation():
    pdf_tools = _load_module("pdf_tools", SKILLS_DIR / "pdf/scripts/pdf_tools.py")

    assert pdf_tools.is_usable_embedded_text("North depot shipped 42 crates.") is True
    assert pdf_tools.is_usable_embedded_text("   \n\t ") is False
    assert pdf_tools.is_usable_embedded_text("!") is False

    tsv_sample = (
        "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\t"
        "left\ttop\twidth\theight\tconf\ttext\n"
        "5\t1\t1\t1\t1\t1\t10\t20\t40\t18\t94.2\tSeal\n"
        "5\t1\t1\t1\t1\t2\t55\t20\t48\t18\t93.1\tcode:\n"
        "5\t1\t1\t1\t1\t3\t108\t20\t52\t18\t91.0\tVA74\n"
    )
    text, words = pdf_tools.parse_tesseract_tsv(tsv_sample)
    assert text == "Seal code: VA74"
    assert len(words) == 3
    assert pdf_tools.has_readable_ocr_text(text, words) is True
    assert pdf_tools.has_readable_ocr_text("", []) is False
    assert pdf_tools.has_readable_ocr_text("x", [{"text": "x", "conf": 15.0}]) is False
    assert pdf_tools.has_readable_ocr_text("SLAM", [{"text": "SLAM", "conf": 66.7}]) is True

    agreed = pdf_tools.reconcile_short_code_reads(
        "Seal code: VA74", "Seal code: VA74", label_hint="Seal code"
    )
    assert agreed["agreed"] is True
    assert agreed["value"] == "VA74"
    assert agreed["uncertain"] is False

    disagreed = pdf_tools.reconcile_short_code_reads(
        "Seal code: VA74", "Seal code: VA7A", label_hint="Seal code"
    )
    assert disagreed["agreed"] is False
    assert disagreed["value"] is None
    assert disagreed["uncertain"] is True

    normalized = pdf_tools.normalize_assemble_specs(
        [("a.pdf", 2), ("a.pdf", 3, 90), {"source_path": "b.pdf", "page": 1, "rotate_cw": -90}]
    )
    assert normalized == [(Path("a.pdf"), 2, 0), (Path("a.pdf"), 3, 90), (Path("b.pdf"), 1, -90)]
    with pytest.raises(ValueError, match="multiple of 90"):
        pdf_tools.normalize_assemble_specs([("a.pdf", 1, 45)])
    with pytest.raises(ValueError, match=">= 1"):
        pdf_tools.normalize_assemble_specs([("a.pdf", 0, 0)])


@pytest.mark.skipif(
    shutil.which("pdftoppm") is None or shutil.which("tesseract") is None,
    reason="pdftoppm and tesseract are required for live PDF OCR tests",
)
def test_pdf_tools_inspect_and_short_code_on_synthetic_pdfs(tmp_path):
    pdf_tools = _load_module("pdf_tools", SKILLS_DIR / "pdf/scripts/pdf_tools.py")
    fixtures = _load_fixtures()

    depot_path = tmp_path / "depot.pdf"
    depot_path.write_bytes(_build_depot_pdf_bytes())

    pages = pdf_tools.inspect_pages(depot_path, ocr_dpi=200)
    assert [p["page"] for p in pages] == [1, 2, 3]
    assert pages[0]["has_usable_text"] is True
    assert "42 crates" in pages[0]["embedded_text"]
    assert [p["page"] for p in pages if p["needs_ocr"]] == [2]
    assert "VA74" in pages[1]["ocr_text"]
    assert pages[2]["needs_ocr"] is False

    short = pdf_tools.ocr_short_code(depot_path, 2, label_hint="Seal code")
    assert short["page"] == 2
    assert short["agreed"] is True
    assert short["value"] == "VA74"

    # Also verify facility_packet.pdf from eval_datasets/fixtures.py (pages 2 & 4 scan).
    facility_path = tmp_path / "facility_packet.pdf"
    facility_path.write_bytes(
        fixtures._fixture_doc_pdf_ocr_covenants()["files"]["facility_packet.pdf"]
    )
    fac_pages = pdf_tools.inspect_pages(facility_path, ocr_dpi=200)
    assert [p["page"] for p in fac_pages if p["needs_ocr"]] == [2, 4]

    # Verify CLI invocation emits JSON.
    proc = subprocess.run(
        [sys.executable, str(SKILLS_DIR / "pdf/scripts/pdf_tools.py"), "inspect", str(depot_path)],
        capture_output=True,
        text=True,
        check=True,
    )
    cli_payload = json.loads(proc.stdout)
    assert cli_payload["ocr_pages"] == [2]


def test_pdf_tools_assemble_and_verify_rotation(tmp_path):
    pypdf = pytest.importorskip("pypdf")
    pdf_tools = _load_module("pdf_tools", SKILLS_DIR / "pdf/scripts/pdf_tools.py")

    depot_path = tmp_path / "depot.pdf"
    depot_path.write_bytes(_build_depot_pdf_bytes())

    appendix = tmp_path / "appendix.pdf"
    report = pdf_tools.assemble_pdf([(depot_path, 3, 90), (depot_path, 1, 0)], appendix)
    assert report["verified"] is True
    assert report["source_pages"] == [3, 1]
    assert report["pages"][0]["output_rotation"] == 90
    assert report["pages"][0]["rotation_ok"] is True
    if shutil.which("pdftoppm") is not None:
        assert report["pages"][0]["visual_ok"] is True
        assert report["pages"][1]["visual_ok"] is True

    reader = pypdf.PdfReader(str(appendix))
    assert len(reader.pages) == 2
    assert reader.pages[0].rotation % 360 == 90
    assert "42 crates" in (reader.pages[1].extract_text() or "")


# ---------------------------------------------------------------------------
# XLSX skill helper tests (`audit_workbook.py` + `recalc.py`)
# ---------------------------------------------------------------------------


def test_audit_workbook_hidden_merged_missing_cache_and_off_by_one_sum(tmp_path):
    audit_mod = _load_module("audit_workbook", SKILLS_DIR / "xlsx/scripts/audit_workbook.py")
    fixtures = _load_fixtures()

    # 1. Off-by-one SUM(A2:A2) in A4 omitting hidden A3=8 (matching catalog_skill_cases ledger).
    off_by_one_bytes = fixtures._build_xlsx(
        [
            fixtures.SheetSpec(
                name="Detail",
                rows=(
                    ("Amount",),
                    (12,),
                    (8,),
                    (fixtures.FormulaCell("=SUM(A2:A2)", cached=None),),
                ),
                hidden_rows=(3,),
                merged_ranges=("B1:C1",),
            ),
            fixtures.SheetSpec(name="Summary", rows=((20,),)),
        ]
    )
    ledger_path = tmp_path / "ledger.xlsx"
    ledger_path.write_bytes(off_by_one_bytes)

    report = audit_mod.audit_workbook(ledger_path)
    detail = report["sheets"]["Detail"]
    assert detail["hidden_rows"] == [3]
    assert detail["merged_ranges"] == ["B1:C1"]
    assert report["missing_cache_cells"] == ["Detail!A4"]
    assert len(detail["formulas"]) == 1
    omission = detail["formulas"][0]["suspected_range_omission"]
    assert omission == {
        "range": "A2:A2",
        "omitted_cells": ["A3"],
        "range_sum": 12,
        "full_sum": 20,
        "suggested_range": "A2:A3",
    }
    assert detail["numeric_column_summaries"]["A"]["all_rows_sum"] == 20
    assert detail["numeric_column_summaries"]["A"]["visible_rows_sum"] == 12

    # 2. Cross-sheet + merged + hidden rows fixture (`budget_west.xlsx`).
    budget_path = tmp_path / "budget_west.xlsx"
    budget_path.write_bytes(fixtures._fixture_xls_merged_crosssheet()["files"]["budget_west.xlsx"])
    budget_report = audit_mod.audit_workbook(budget_path)
    assert budget_report["sheets"]["Ops"]["hidden_rows"] == [5]
    assert budget_report["sheets"]["Ops"]["merged_ranges"] == ["A1:C1"]
    assert budget_report["sheets"]["Ops"]["numeric_column_summaries"]["B"]["all_rows_sum"] == 615
    assert (
        budget_report["sheets"]["Ops"]["numeric_column_summaries"]["B"]["visible_rows_sum"] == 500
    )
    assert budget_report["sheets"]["Executive"]["cross_sheet_refs"] == [
        {"cell": "B2", "formula": "=Ops!B7", "targets": ["Ops!B7"]}
    ]
    assert budget_report["sheets"]["Executive"]["formulas"][0]["cached_value"] == 500
    assert budget_report["missing_cache_cells"] == ["Ops!B7"]

    # 3. Verify CLI JSON output.
    proc = subprocess.run(
        [
            sys.executable,
            str(SKILLS_DIR / "xlsx/scripts/audit_workbook.py"),
            str(ledger_path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    cli_report = json.loads(proc.stdout)
    assert cli_report["missing_cache_cells"] == ["Detail!A4"]


def test_audit_workbook_openpyxl_matches_stdlib(tmp_path):
    pytest.importorskip("openpyxl")
    audit_mod = _load_module("audit_workbook", SKILLS_DIR / "xlsx/scripts/audit_workbook.py")
    fixtures = _load_fixtures()

    budget_path = tmp_path / "budget_west.xlsx"
    budget_path.write_bytes(fixtures._fixture_xls_merged_crosssheet()["files"]["budget_west.xlsx"])

    res_openpyxl = audit_mod.audit_workbook(budget_path, prefer_openpyxl=True)
    res_stdlib = audit_mod.audit_workbook(budget_path, prefer_openpyxl=False)
    assert res_openpyxl["engine"] == "openpyxl"
    assert res_stdlib["engine"] == "stdlib"
    assert res_openpyxl["sheets"] == res_stdlib["sheets"]
    assert res_openpyxl["missing_cache_cells"] == res_stdlib["missing_cache_cells"]


def test_audit_workbook_stdlib_shared_formulas_and_skips_non_worksheet_rels(tmp_path):
    audit_mod = _load_module("audit_workbook", SKILLS_DIR / "xlsx/scripts/audit_workbook.py")

    wb_path = tmp_path / "shared_and_chartsheet.xlsx"
    with zipfile.ZipFile(wb_path, "w") as archive:
        archive.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            "<sheets>"
            '<sheet name="Data" sheetId="1" r:id="rId1"/>'
            '<sheet name="ChartTab" sheetId="2" r:id="rId2"/>'
            "</sheets>"
            "</workbook>",
        )
        archive.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            'Target="worksheets/sheet1.xml"/>'
            '<Relationship Id="rId2" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/chartsheet" '
            'Target="chartsheets/sheet1.xml"/>'
            "</Relationships>",
        )
        archive.writestr(
            "xl/worksheets/sheet1.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            "<sheetData>"
            '<row r="2">'
            '<c r="A2"><v>10</v></c>'
            '<c r="B2"><v>5</v></c>'
            '<c r="C2"><f t="shared" ref="C2:C3" si="0">A2+B2</f><v>15</v></c>'
            "</row>"
            '<row r="3">'
            '<c r="A3"><v>20</v></c>'
            '<c r="B3"><v>8</v></c>'
            '<c r="C3"><f t="shared" si="0"/><v>28</v></c>'
            "</row>"
            '<row r="4">'
            '<c r="C4"><f t="shared" si="9"/></c>'
            "</row>"
            "</sheetData>"
            "</worksheet>",
        )

    report = audit_mod.audit_workbook(wb_path, prefer_openpyxl=False)
    assert report["engine"] == "stdlib"
    assert report["sheet_names"] == ["Data"]
    formulas = {entry["cell"]: entry["formula"] for entry in report["sheets"]["Data"]["formulas"]}
    assert formulas == {
        "C2": "=A2+B2",
        "C3": "=A3+B3",
        "C4": "=",
    }
    by_cell = {entry["cell"]: entry for entry in report["sheets"]["Data"]["formulas"]}
    assert by_cell["C2"]["shared_index"] == "0"
    assert by_cell["C2"]["shared_master"] == "C2"
    assert by_cell["C3"]["shared_index"] == "0"
    assert by_cell["C3"]["shared_master"] == "C2"
    assert by_cell["C4"]["shared_index"] == "9"
    assert by_cell["C4"]["shared_master"] is None


def test_docx_and_pptx_render_unlink_stale_pngs(tmp_path, monkeypatch):
    docx_tools = _load_module("docx_tools", SKILLS_DIR / "docx/scripts/docx_tools.py")
    pptx_tools = _load_module("pptx_tools", SKILLS_DIR / "pptx/scripts/pptx_tools.py")
    monkeypatch.setattr(pptx_tools, "find_layout_problems", lambda *_a, **_kw: [])

    def _write_nonblank_png(path: Path) -> None:
        img = Image.new("RGB", (120, 120), "white")
        ImageDraw.Draw(img).rectangle([10, 10, 50, 50], fill="black")
        img.save(path)

    for mod, ext, prefix, fn_name in (
        (docx_tools, ".docx", "page", "render_docx_pages"),
        (pptx_tools, ".pptx", "slide", "render_pptx_slides"),
    ):
        src = tmp_path / f"short{ext}"
        src.write_bytes(b"placeholder")
        out_dir = tmp_path / f"{prefix}-out"
        out_dir.mkdir()
        _write_nonblank_png(out_dir / f"{prefix}-1.png")
        _write_nonblank_png(out_dir / f"{prefix}-2.png")

        def _fake_run(cmd, *, _ext=ext, _prefix=prefix, _out_dir=out_dir, **_kwargs):
            if cmd[0] == "soffice":
                (_out_dir / "short.pdf").write_bytes(b"%PDF-1.4")
            elif cmd[0] == "pdftoppm":
                assert not (_out_dir / f"{_prefix}-1.png").exists()
                assert not (_out_dir / f"{_prefix}-2.png").exists()
                _write_nonblank_png(_out_dir / f"{_prefix}-1.png")
            else:
                raise AssertionError(f"Unexpected command: {cmd!r}")
            return subprocess.CompletedProcess(cmd, 0)

        monkeypatch.setattr(mod.subprocess, "run", _fake_run)
        result = getattr(mod, fn_name)(src, out_dir, dpi=120)
        count_key = "page_count" if prefix == "page" else "slide_count"
        assert result[count_key] == 1
        assert not (out_dir / f"{prefix}-2.png").exists()


def test_recalc_xml_injection_and_error_reporting(tmp_path):
    recalc_mod = _load_module("recalc", SKILLS_DIR / "xlsx/scripts/recalc.py")
    audit_mod = _load_module("audit_workbook", SKILLS_DIR / "xlsx/scripts/audit_workbook.py")
    fixtures = _load_fixtures()

    # Build an uncached workbook preserving hidden rows & merged cells, plus a computed copy.
    original = tmp_path / "original.xlsx"
    original.write_bytes(
        fixtures._build_xlsx(
            [
                fixtures.SheetSpec(
                    name="Detail",
                    rows=(
                        ("Header", None),
                        (12, None),
                        (8, None),
                        (fixtures.FormulaCell("=SUM(A2:A3)", cached=None), None),
                    ),
                    hidden_rows=(3,),
                    merged_ranges=("A1:B1",),
                )
            ]
        )
    )
    computed_copy = tmp_path / "computed.xlsx"
    computed_copy.write_bytes(
        fixtures._build_xlsx(
            [
                fixtures.SheetSpec(
                    name="Detail",
                    rows=(
                        ("Header", None),
                        (12, None),
                        (8, None),
                        (fixtures.FormulaCell("=SUM(A2:A3)", cached=20), None),
                    ),
                )
            ]
        )
    )

    found = recalc_mod._write_values(original, computed_copy)
    report = recalc_mod._report(original, found)
    assert report == {
        "status": "success",
        "total_errors": 0,
        "error_summary": {},
        "total_formulas": 1,
    }

    # Confirm cached value was injected while formula, hidden row, and merged range survived.
    audited = audit_mod.audit_workbook(original, prefer_openpyxl=False)
    detail = audited["sheets"]["Detail"]
    assert detail["hidden_rows"] == [3]
    assert detail["merged_ranges"] == ["A1:B1"]
    assert detail["formulas"][0]["formula"] == "=SUM(A2:A3)"
    assert detail["formulas"][0]["cached_value"] == 20
    assert detail["formulas"][0]["cache_missing"] is False

    # Error-reporting test: Excel error strings + unbalanced brackets.
    err_book = tmp_path / "errors.xlsx"
    err_book.write_bytes(
        fixtures._build_xlsx(
            [
                fixtures.SheetSpec(
                    name="Calc",
                    rows=(
                        (fixtures.FormulaCell("=1/0", cached="#DIV/0!"),),
                        (fixtures.FormulaCell("=MissingSheet!A1", cached="#REF!"),),
                    ),
                )
            ]
        )
    )
    err_report = recalc_mod._report(err_book, {recalc_mod.UNBALANCED: ["Calc!B1"]})
    assert err_report["status"] == "errors_found"
    assert err_report["total_errors"] == 3
    assert err_report["total_formulas"] == 2
    assert err_report["error_summary"]["#DIV/0!"]["locations"] == ["Calc!A1"]
    assert err_report["error_summary"]["#REF!"]["locations"] == ["Calc!A2"]
    assert err_report["error_summary"][recalc_mod.UNBALANCED]["locations"] == ["Calc!B1"]

    # Non-existent file & non-workbook return {"error": ...} without "status".
    missing_res = recalc_mod.recalc(tmp_path / "does-not-exist.xlsx")
    assert "error" in missing_res and "status" not in missing_res
    not_xlsx = tmp_path / "plain.txt"
    not_xlsx.write_text("hello", encoding="utf-8")
    bad_res = recalc_mod.recalc(not_xlsx)
    assert "error" in bad_res and "status" not in bad_res


@pytest.mark.skipif(
    shutil.which("soffice") is None,
    reason="LibreOffice soffice is required for live workbook recalculation",
)
@pytest.mark.parametrize("cached", [None, 999], ids=["missing", "stale"])
def test_recalc_live_soffice(tmp_path, cached):
    recalc_mod = _load_module("recalc", SKILLS_DIR / "xlsx/scripts/recalc.py")
    audit_mod = _load_module("audit_workbook", SKILLS_DIR / "xlsx/scripts/audit_workbook.py")
    fixtures = _load_fixtures()

    wb_path = tmp_path / "live.xlsx"
    wb_path.write_bytes(
        fixtures._build_xlsx(
            [
                fixtures.SheetSpec(
                    name="Inputs",
                    rows=(
                        ("Amount",),
                        (12,),
                        (8,),
                        (fixtures.FormulaCell("=SUM(A2:A3)", cached=cached),),
                    ),
                    hidden_rows=(3,),
                )
            ]
        )
    )
    res = recalc_mod.recalc(wb_path, timeout=45)
    assert res.get("status") == "success", res
    assert res["total_errors"] == 0
    assert res["total_formulas"] == 1
    audited = audit_mod.audit_workbook(wb_path)
    assert audited["sheets"]["Inputs"]["hidden_rows"] == [3]
    assert audited["sheets"]["Inputs"]["formulas"][0]["cached_value"] == 20


# ---------------------------------------------------------------------------
# DOCX skill helper tests
# ---------------------------------------------------------------------------


@dataclass
class _FakeRun:
    text: str
    bold: bool = False
    italic: bool = False


def test_docx_tools_run_preservation_and_nonblank_png(tmp_path):
    docx_tools = _load_module("docx_tools", SKILLS_DIR / "docx/scripts/docx_tools.py")

    # Styled runs matching catalog_skill_cases.py `word-styled-edit`:
    runs = [
        _FakeRun("Confirmed intake: "),
        _FakeRun("40", bold=True),
        _FakeRun(" crates", italic=True),
    ]
    counts = docx_tools.apply_run_replacements(runs, [("40 crates", "41 crates")])
    assert counts == {"40 crates": 1}
    assert "".join(r.text for r in runs) == "Confirmed intake: 41 crates"
    assert runs[1].text == "41" and runs[1].bold is True
    assert runs[2].text == " crates" and runs[2].italic is True

    # Fragmented runs across Word revision splits:
    frag_runs = [_FakeRun("Draft "), _FakeRun("count: 9"), _FakeRun(" crates")]
    docx_tools.apply_run_replacements(frag_runs, [("9 crates", "42 crates")])
    assert "".join(r.text for r in frag_runs) == "Draft count: 42 crates"

    # Single-pass replacement must not double-replace when `old in new`:
    grow_runs = [_FakeRun("40", bold=True), _FakeRun(" crates", italic=True)]
    grow_counts = docx_tools.apply_run_replacements(grow_runs, [("40", "400")])
    assert grow_counts == {"40": 1}
    assert grow_runs[0].text == "400" and grow_runs[0].bold is True
    assert grow_runs[1].text == " crates" and grow_runs[1].italic is True

    ver_runs = [_FakeRun("v1"), _FakeRun(" draft")]
    assert docx_tools.apply_run_replacements(ver_runs, [("v1", "v10")]) == {"v1": 1}
    assert [r.text for r in ver_runs] == ["v10", " draft"]

    multi_runs = [_FakeRun("40"), _FakeRun(" and 40")]
    assert docx_tools.apply_run_replacements(multi_runs, [("40", "400")]) == {"40": 2}
    assert [r.text for r in multi_runs] == ["400", " and 400"]

    prefix_runs = [_FakeRun("40", bold=True)]
    assert docx_tools.apply_run_replacements(prefix_runs, [("40", "x40")]) == {"40": 1}
    assert prefix_runs[0].text == "x40" and prefix_runs[0].bold is True

    # Nonblank PNG verification helper + isolated soffice command check.
    blank_png = tmp_path / "blank.png"
    Image.new("RGB", (200, 200), "white").save(blank_png)
    assert docx_tools.verify_nonblank_png(blank_png)["nonblank"] is False

    drawn_png = tmp_path / "drawn.png"
    img = Image.new("RGB", (200, 200), "white")
    ImageDraw.Draw(img).rectangle([20, 20, 80, 80], fill="black")
    img.save(drawn_png)
    assert docx_tools.verify_nonblank_png(drawn_png)["nonblank"] is True

    cmd = docx_tools.build_soffice_pdf_cmd(
        tmp_path / "a.docx", tmp_path / "out", tmp_path / "profile"
    )
    assert any(arg.startswith("-env:UserInstallation=file://") for arg in cmd)


def test_docx_tools_roundtrip_with_python_docx(tmp_path):
    docx = pytest.importorskip("docx")
    docx_tools = _load_module("docx_tools", SKILLS_DIR / "docx/scripts/docx_tools.py")

    src = tmp_path / "status.docx"
    dst = tmp_path / "status-final.docx"
    doc = docx.Document()
    doc.add_heading("Depot operations", level=1)
    para = doc.add_paragraph()
    para.add_run("Confirmed intake: ")
    para.add_run("40").bold = True
    para.add_run(" crates").italic = True
    doc.add_table(rows=1, cols=1).cell(0, 0).text = "Ticket OPS-14"
    doc.save(str(src))

    inspected = docx_tools.inspect_docx(src)
    assert inspected["paragraph_count"] == 2
    assert inspected["table_count"] == 1
    assert inspected["paragraphs"][0]["style"] == "Heading 1"

    summary = docx_tools.replace_run_text(src, dst, {"40 crates": "41 crates"})
    assert summary["replacements_applied"] == 1

    reopened = docx.Document(str(dst))
    runs = reopened.paragraphs[1].runs
    assert reopened.paragraphs[0].text == "Depot operations"
    assert reopened.paragraphs[0].style.name == "Heading 1"
    assert reopened.paragraphs[1].text == "Confirmed intake: 41 crates"
    assert any("41" in r.text and r.bold for r in runs)
    assert any("crates" in r.text and r.italic for r in runs)
    assert reopened.tables[0].cell(0, 0).text == "Ticket OPS-14"


@pytest.mark.skipif(
    shutil.which("soffice") is None or shutil.which("pdftoppm") is None,
    reason="soffice and pdftoppm are required for live DOCX rendering",
)
def test_docx_tools_live_render(tmp_path):
    docx = pytest.importorskip("docx")
    docx_tools = _load_module("docx_tools", SKILLS_DIR / "docx/scripts/docx_tools.py")

    src = tmp_path / "sample.docx"
    doc = docx.Document()
    doc.add_heading("Depot review", level=1)
    doc.add_paragraph("42 crates dispatched.")
    doc.save(str(src))

    rendered = docx_tools.render_docx_pages(src, tmp_path / "rendered", dpi=120)
    assert rendered["page_count"] == 1
    assert rendered["all_nonblank"] is True


# ---------------------------------------------------------------------------
# PPTX skill helper tests
# ---------------------------------------------------------------------------


def test_pptx_tools_series_merge_and_soffice_isolation(tmp_path):
    pptx_tools = _load_module("pptx_tools", SKILLS_DIR / "pptx/scripts/pptx_tools.py")

    cats = ["Shipped", "Received"]
    existing = [("Crates", [42, 38])]

    assert pptx_tools.resolve_chart_series_updates(cats, existing, {"Crates": [42, 40]}) == [
        ("Crates", [42, 40])
    ]
    assert pptx_tools.resolve_chart_series_updates(
        cats, existing, {"Crates": {"Received": 40}}
    ) == [("Crates", [42, 40])]

    with pytest.raises(KeyError, match="Unknown series"):
        pptx_tools.resolve_chart_series_updates(cats, existing, {"Missing": [1, 2]})
    with pytest.raises(KeyError, match="Unknown categories"):
        pptx_tools.resolve_chart_series_updates(cats, existing, {"Crates": {"Other": 1}})
    with pytest.raises(ValueError, match="expects 2 values"):
        pptx_tools.resolve_chart_series_updates(cats, existing, {"Crates": [42]})

    cmd = pptx_tools.build_soffice_pdf_cmd(
        tmp_path / "deck.pptx", tmp_path / "out", tmp_path / "profile"
    )
    assert any(arg.startswith("-env:UserInstallation=file://") for arg in cmd)


def test_pptx_tools_chart_edit_preserves_order_caption_and_appendix(tmp_path):
    pptx = pytest.importorskip("pptx")
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE
    from pptx.util import Inches

    pptx_tools = _load_module("pptx_tools", SKILLS_DIR / "pptx/scripts/pptx_tools.py")

    src = tmp_path / "throughput.pptx"
    dst = tmp_path / "throughput-final.pptx"

    deck = pptx.Presentation()
    slide0 = deck.slides.add_slide(deck.slide_layouts[5])
    slide0.shapes.title.text = "Depot throughput"
    chart_data = CategoryChartData()
    chart_data.categories = ["Shipped", "Received"]
    chart_data.add_series("Crates", [42, 38])
    slide0.shapes.add_chart(
        XL_CHART_TYPE.COLUMN_CLUSTERED,
        Inches(1),
        Inches(1.5),
        Inches(7),
        Inches(4),
        chart_data,
    )
    slide0.shapes.add_textbox(
        Inches(1), Inches(6), Inches(7), Inches(0.5)
    ).text = "Source: depot log, section 2"
    deck.slides.add_slide(deck.slide_layouts[5]).shapes.title.text = "Appendix F17"
    deck.save(str(src))

    inspected = pptx_tools.inspect_pptx(src)
    assert inspected["slide_count"] == 2
    assert inspected["slides"][0]["charts"][0]["categories"] == ["Shipped", "Received"]

    result = pptx_tools.update_chart_series(src, dst, 0, {"Crates": {"Received": 40}})
    assert result["categories"] == ["Shipped", "Received"]
    assert result["series"] == [{"name": "Crates", "values": [42, 40]}]

    reopened = pptx.Presentation(str(dst))
    assert len(reopened.slides) == 2
    charts = [shape.chart for shape in reopened.slides[0].shapes if shape.has_chart]
    assert len(charts) == 1
    assert [c.label for c in charts[0].plots[0].categories] == ["Shipped", "Received"]
    assert list(charts[0].series[0].values) == [42, 40]
    slide0_text = " ".join(s.text for s in reopened.slides[0].shapes if s.has_text_frame)
    slide1_text = " ".join(s.text for s in reopened.slides[1].shapes if s.has_text_frame)
    assert "depot log, section 2" in slide0_text
    assert slide1_text == "Appendix F17"


@pytest.mark.skipif(
    any(shutil.which(tool) is None for tool in ("soffice", "pdftoppm", "pdftotext")),
    reason="soffice, pdftoppm, and pdftotext are required for live PPTX rendering",
)
def test_pptx_tools_render_checks_the_layout(tmp_path):
    pptx = pytest.importorskip("pptx")
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE
    from pptx.enum.shapes import PP_PLACEHOLDER
    from pptx.util import Inches

    pptx_tools = _load_module("pptx_tools", SKILLS_DIR / "pptx/scripts/pptx_tools.py")
    sentence = "Two of the 42 crates that left the north depot are still unaccounted for"
    chart_data = CategoryChartData()
    chart_data.categories = ["Shipped", "Received"]
    chart_data.add_series("Crates", [42, 40])
    deck = pptx.Presentation(str(SKILLS_DIR / "pptx/references/briefing.pptx"))
    assert len(deck.slides) == 0

    def add(layout, rows=12, cols=3, cell="North depot"):
        slide = deck.slides.add_slide(deck.slide_layouts.get_by_name(layout))
        frame = None
        for box in list(slide.placeholders):
            slot = box.placeholder_format
            if slot.type == PP_PLACEHOLDER.TABLE:
                frame = box.insert_table(rows, cols)
                for table_cell in frame.table.iter_cells():
                    table_cell.text = cell
            elif slot.type == PP_PLACEHOLDER.CHART:
                box.insert_chart(XL_CHART_TYPE.COLUMN_CLUSTERED, chart_data)
            elif layout in ("Two columns", "Key numbers") and slot.idx in (1, 3, 5):
                box.text = "42 crates"  # headings and figures take one line
            else:
                box.text = sentence
        return slide, frame

    layouts = ["Title", "Section", "Bullets", "Two columns", "Table", "Chart", "Key numbers"]
    assert [layout.name for layout in deck.slide_layouts] == layouts
    for layout in layouts:
        add(layout)
    add("Table", rows=100, cols=1, cell="S")  # a string passed where rows were expected
    _, wide = add("Table")
    wide.table.columns[0].width = Inches(15)
    add("Table", rows=9, cols=2, cell=sentence * 3)  # the rows only grow once they are rendered
    covered, _ = add("Bullets")
    covered.shapes.add_textbox(Inches(1), Inches(1.7), Inches(9), Inches(1)).text = sentence
    # The text went to the layout, so the slide's own placeholder stays empty.
    blank = deck.slides.add_slide(deck.slide_layouts.get_by_name("Bullets"))
    blank.placeholders[0].text = blank.placeholders[9].text = sentence
    blank.slide_layout.placeholders.get(1).text = sentence
    src = tmp_path / "briefing.pptx"
    deck.save(str(src))

    with pytest.raises(ValueError, match="split the slide") as failure:
        pptx_tools.render_pptx_slides(src, tmp_path / "rendered")
    problems = str(failure.value).splitlines()[1:]
    assert [line.partition(":")[0] for line in problems] == [f"slide {n}" for n in range(8, 13)]
    for line, flaw in zip(
        problems,
        ("past the bottom", "past the right", "past the bottom", "overlaps", "are empty"),
        strict=True,
    ):
        assert flaw in line

    rendered = pptx_tools.render_pptx_slides(src, tmp_path / "rendered", untouched=range(8, 13))
    assert rendered["slide_count"] == len(rendered["slides"]) == 12


def test_docx_preserves_non_text_xml_and_deduplicates_paragraphs(tmp_path):
    import sys
    import types
    import xml.etree.ElementTree as ET
    from types import SimpleNamespace

    docx_tools = _load_module("docx_tools", SKILLS_DIR / "docx/scripts/docx_tools.py")
    w_ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"

    fake_docx = types.ModuleType("docx")
    fake_oxml = types.ModuleType("docx.oxml")
    fake_oxml.OxmlElement = lambda tag: ET.Element(f"{w_ns}{tag.split(':', 1)[-1]}")  # type: ignore[attr-defined]
    prev_docx = sys.modules.get("docx")
    prev_oxml = sys.modules.get("docx.oxml")
    sys.modules["docx"] = fake_docx
    sys.modules["docx.oxml"] = fake_oxml
    try:
        # Pure-XML ElementTree run simulation verifying _set_run_text keeps <w:drawing>.
        r_el = ET.Element(f"{w_ns}r")
        ET.SubElement(r_el, f"{w_ns}drawing")
        t_el = ET.SubElement(r_el, f"{w_ns}t")
        t_el.text = "40 crates"

        class _FakeRun:
            def __init__(self, el):
                self._r = el

            @property
            def text(self):
                return "".join(node.text or "" for node in self._r.iter(f"{w_ns}t"))

            @text.setter
            def text(self, _value):
                raise AssertionError("run.text setter must not be called when _r is present")

        fake_run = _FakeRun(r_el)
        counts = docx_tools.apply_run_replacements([fake_run], [("40", "400")])
        assert counts == {"40": 1}
        assert fake_run.text == "400 crates"
        assert r_el.find(f"{w_ns}drawing") is not None

        # Tab and line-break elements are rebuilt alongside text while page breaks stay intact.
        tab_r = ET.Element(f"{w_ns}r")
        ET.SubElement(tab_r, f"{w_ns}drawing")
        ET.SubElement(tab_r, f"{w_ns}br", {f"{w_ns}type": "page"})
        t1 = ET.SubElement(tab_r, f"{w_ns}t")
        t1.text = "40"
        ET.SubElement(tab_r, f"{w_ns}tab")
        t2 = ET.SubElement(tab_r, f"{w_ns}t")
        t2.text = "crates"

        class _TabRun:
            def __init__(self, el):
                self._r = el

            @property
            def text(self):
                out = []
                for child in self._r:
                    if child.tag == f"{w_ns}t":
                        out.append(child.text or "")
                    elif child.tag == f"{w_ns}tab":
                        out.append("\t")
                    elif child.tag == f"{w_ns}cr" or (
                        child.tag == f"{w_ns}br"
                        and child.get(f"{w_ns}type") in (None, "textWrapping")
                    ):
                        out.append("\n")
                return "".join(out)

        tab_run = _TabRun(tab_r)
        assert docx_tools.apply_run_replacements([tab_run], [("40", "41")]) == {"40": 1}
        assert tab_run.text == "41\tcrates"
        assert docx_tools.apply_run_replacements([tab_run], [("\t", "")]) == {"\t": 1}
        assert tab_run.text == "41crates"
        assert tab_r.find(f"{w_ns}drawing") is not None
        assert any(
            child.tag == f"{w_ns}br" and child.get(f"{w_ns}type") == "page" for child in tab_r
        )
    finally:
        if prev_docx is None:
            sys.modules.pop("docx", None)
        else:
            sys.modules["docx"] = prev_docx
        if prev_oxml is None:
            sys.modules.pop("docx.oxml", None)
        else:
            sys.modules["docx.oxml"] = prev_oxml

    # Deduplicate shared XML paragraphs (vertically merged cell / linked header).
    shared_xml = object()
    p1 = SimpleNamespace(_p=shared_xml, runs=[SimpleNamespace(text="40")])
    p2 = SimpleNamespace(_p=shared_xml, runs=p1.runs)
    p3 = SimpleNamespace(_p=object(), runs=[SimpleNamespace(text="40")])
    seen: set[int] = set()
    unique = []
    for para in (p1, p2, p3):
        if id(para._p) in seen:
            continue
        seen.add(id(para._p))
        unique.append(para)
    assert len(unique) == 2
    assert docx_tools.apply_run_replacements(unique[0].runs, [("40", "400")]) == {"40": 1}
    assert docx_tools.apply_run_replacements(unique[1].runs, [("40", "400")]) == {"40": 1}


def test_render_unlinks_stale_pdf_before_soffice(tmp_path, monkeypatch):
    from types import SimpleNamespace

    docx_tools = _load_module("docx_tools", SKILLS_DIR / "docx/scripts/docx_tools.py")
    pptx_tools = _load_module("pptx_tools", SKILLS_DIR / "pptx/scripts/pptx_tools.py")
    monkeypatch.setattr(pptx_tools, "find_layout_problems", lambda *_a, **_kw: [])

    for mod, ext, fn_name in (
        (docx_tools, ".docx", "render_docx_pages"),
        (pptx_tools, ".pptx", "render_pptx_slides"),
    ):
        src = tmp_path / f"stale{ext}"
        src.write_bytes(b"src")
        out_dir = tmp_path / f"pdf-out-{ext[1:]}"
        out_dir.mkdir()
        stale_pdf = out_dir / "stale.pdf"
        stale_pdf.write_bytes(b"%PDF-old")

        def _noop_soffice(cmd, *, _pdf=stale_pdf, **_kwargs):
            assert cmd[0] == "soffice"
            assert not _pdf.exists()
            return SimpleNamespace(returncode=0, stdout="")

        monkeypatch.setattr(mod.subprocess, "run", _noop_soffice)
        with pytest.raises(RuntimeError, match="did not produce expected PDF"):
            getattr(mod, fn_name)(src, out_dir)


def test_pdf_inspect_flags_short_overlay_on_scanned_image(tmp_path, monkeypatch):
    pdf_tools = _load_module("pdf_tools", SKILLS_DIR / "pdf/scripts/pdf_tools.py")
    pdf_file = tmp_path / "scan_with_footer.pdf"
    pdf_file.write_bytes(b"%PDF-1.4")

    monkeypatch.setattr(pdf_tools, "_extract_embedded_pages", lambda _p: [("12", 0)])
    monkeypatch.setattr(pdf_tools, "_extract_page_image_flags", lambda _p: [True])
    monkeypatch.setattr(pdf_tools.shutil, "which", lambda _cmd: "/usr/bin/tool")
    monkeypatch.setattr(pdf_tools, "render_page_png", lambda *_a, **_kw: b"png")
    monkeypatch.setattr(
        pdf_tools,
        "run_tesseract_tsv",
        lambda _b: ("Scanned body text", [{"text": "Scanned", "conf": 95.0}]),
    )
    rows = pdf_tools.inspect_pages(pdf_file)
    assert rows[0]["has_usable_text"] is False
    assert rows[0]["needs_ocr"] is True
    assert rows[0]["ocr_text"] == "Scanned body text"


def test_pptx_multilevel_category_helpers():
    import xml.etree.ElementTree as ET
    from types import SimpleNamespace

    pptx_tools = _load_module("pptx_tools", SKILLS_DIR / "pptx/scripts/pptx_tools.py")
    c_ns = "{http://schemas.openxmlformats.org/drawingml/2006/chart}"
    plot_el = ET.fromstring(
        f'<c:barChart xmlns:c="{c_ns[1:-1]}">'
        "<c:ser><c:cat><c:multiLvlStrRef><c:multiLvlStrCache>"
        '<c:ptCount val="4"/>'
        '<c:lvl><c:pt idx="0"><c:v>Q1</c:v></c:pt><c:pt idx="1"><c:v>Q2</c:v></c:pt>'
        '<c:pt idx="2"><c:v>Q1</c:v></c:pt><c:pt idx="3"><c:v>Q2</c:v></c:pt></c:lvl>'
        '<c:lvl><c:pt idx="0"><c:v>2025</c:v></c:pt><c:pt idx="2"><c:v>2026</c:v></c:pt></c:lvl>'
        "</c:multiLvlStrCache></c:multiLvlStrRef></c:cat></c:ser>"
        "</c:barChart>"
    )
    levels = pptx_tools._extract_category_levels(SimpleNamespace(_element=plot_el))
    assert levels == [[(0, "Q1"), (1, "Q2"), (2, "Q1"), (3, "Q2")], [(0, "2025"), (2, "2026")]]

    tree: list[tuple[str, list[str]]] = []

    class _FakeNode:
        def __init__(self, label: str):
            self.children: list[str] = []
            tree.append((label, self.children))

        def add_sub_category(self, label: str):
            self.children.append(label)
            return SimpleNamespace(add_sub_category=lambda _lbl: None)

    class _FakeChartData:
        def add_category(self, label: str):
            return _FakeNode(label)

    pptx_tools._apply_chart_categories(_FakeChartData(), ["Q1", "Q2", "Q1", "Q2"], levels)
    assert tree == [("2025", ["Q1", "Q2"]), ("2026", ["Q1", "Q2"])]


def test_audit_workbook_shared_formula_translation_and_recalc_exactness():
    audit_mod = _load_module("audit_workbook", SKILLS_DIR / "xlsx/scripts/audit_workbook.py")
    recalc_mod = _load_module("recalc", SKILLS_DIR / "xlsx/scripts/recalc.py")

    # Relative translation preserves absolute anchors, quoted literals, sheets, and table refs.
    assert audit_mod._translate_formula("=A2+$B$2+'A2'!C2", "D2", "E5") == "=B5+$B$2+'A2'!D5"
    assert audit_mod._translate_formula('=IF(A2>0,"A2",B2)', "C2", "C3") == '=IF(A3>0,"A2",B3)'
    assert audit_mod._translate_formula("=S1!A2+Table1[A2]", "C2", "C3") == "=S1!A3+Table1[A2]"

    # Exact numeric comparison must not hide 1-unit differences at 1e14.
    assert recalc_mod._same_value(b"n", b"100000000000000", b"n", b"100000000000001") is False
    assert recalc_mod._same_value(b"n", b"15", b"n", b"15.0") is True

    # Missing numeric array result cells are inserted in worksheet order.
    xml = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        b'<sheetData><row r="1">'
        b'<c r="B1"><f t="array" ref="B1:B2">A1:A2*2</f></c>'
        b"</row></sheetData>"
        b"</worksheet>"
    )
    found: dict[str, list[str]] = {"#NAME?": [], recalc_mod.UNBALANCED: [], "not_computed": []}
    spliced = recalc_mod._splice(
        xml,
        computed={(1, 2): (b"n", b"10"), (2, 2): (b"n", b"20")},
        lacked=set(),
        array_cells={(1, 2): (1, 2), (2, 2): (1, 2)},
        sheet_name="Sheet1",
        reaching=frozenset(),
        found=found,
    )
    assert b'<c r="B2"><v>20</v></c>' in spliced
    assert b'<row r="2"><c r="B2"><v>20</v></c></row>' in spliced
    assert found["not_computed"] == []

    # Implicit row numbers (no r attr) are tracked, and inserted error cells are not double-counted.
    implicit_xml = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        b"<sheetData>"
        b'<row><c r="B1"><f t="array" ref="B1:B2">A1:A2/0</f></c></row>'
        b"<row><c><v>1</v></c></row>"
        b"</sheetData></worksheet>"
    )
    err_found: dict[str, list[str]] = {"#NAME?": [], recalc_mod.UNBALANCED: [], "not_computed": []}
    err_spliced = recalc_mod._splice(
        implicit_xml,
        computed={(1, 2): (b"n", b"10"), (2, 2): (b"e", b"#DIV/0!")},
        lacked=set(),
        array_cells={(1, 2): (1, 2), (2, 2): (1, 2)},
        sheet_name="Sheet1",
        reaching=frozenset(),
        found=err_found,
    )
    assert err_spliced.count(b"<row") == 2
    assert b'<c r="B2" t="e"><v>#DIV/0!</v></c>' in err_spliced
    assert "#DIV/0!" not in err_found


def test_audit_workbook_openpyxl_skips_chartsheets_and_literal_equals(tmp_path, monkeypatch):
    import sys
    import types
    from types import SimpleNamespace
    from typing import Any

    audit_mod = _load_module("audit_workbook", SKILLS_DIR / "xlsx/scripts/audit_workbook.py")
    wb_path = tmp_path / "sparse.xlsx"
    wb_path.write_bytes(b"placeholder")

    class _ArrayFormula:
        def __init__(self, text: str):
            self.text = text

    class _Cell:
        def __init__(self, coord: str, value: Any, data_type: str):
            self.coordinate = coord
            self.value = value
            self.data_type = data_type

    class _Sheet:
        def __init__(self, title: str, cells: dict[tuple[int, int], _Cell]):
            self.title = title
            self._cells = cells
            self.row_dimensions: dict[int, Any] = {}
            self.merged_cells = SimpleNamespace(ranges=[])
            self.max_row = 100
            self.max_column = 100

        def iter_rows(self):
            raise AssertionError("sparse traversal must not call iter_rows()")

        def __getitem__(self, coord: str):
            for cell in self._cells.values():
                if cell.coordinate == coord:
                    return cell
            return _Cell(coord, None, "n")

    ws_f = _Sheet(
        "Data",
        {
            (1, 1): _Cell("A1", "=literal", "s"),
            (2, 1): _Cell("A2", "=SUM(B1:B2)", "f"),
            (3, 1): _Cell("A3", _ArrayFormula("B1:B2*2"), "f"),
        },
    )
    ws_c = _Sheet(
        "Data",
        {
            (1, 1): _Cell("A1", "=literal", "s"),
            (2, 1): _Cell("A2", 15, "n"),
            (3, 1): _Cell("A3", 4, "n"),
        },
    )

    class _Workbook:
        def __init__(self, data_only: bool):
            self.sheetnames = ["Data", "Chart1"]
            self.worksheets = [ws_c if data_only else ws_f]

        def __getitem__(self, name: str):
            assert name == "Data"
            return self.worksheets[0]

        def close(self):
            return None

    fake_openpyxl = types.ModuleType("openpyxl")
    fake_openpyxl.load_workbook = lambda _path, data_only=False: _Workbook(data_only)  # type: ignore[attr-defined]
    fake_ws = types.ModuleType("openpyxl.worksheet")
    fake_formula = types.ModuleType("openpyxl.worksheet.formula")
    fake_formula.ArrayFormula = _ArrayFormula  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "openpyxl", fake_openpyxl)
    monkeypatch.setitem(sys.modules, "openpyxl.worksheet", fake_ws)
    monkeypatch.setitem(sys.modules, "openpyxl.worksheet.formula", fake_formula)

    report = audit_mod.audit_workbook(wb_path, prefer_openpyxl=True)
    assert report["engine"] == "openpyxl"
    assert report["sheet_names"] == ["Data"]
    formula_coords = [f["cell"] for f in report["sheets"]["Data"]["formulas"]]
    assert formula_coords == ["A2", "A3"]
    assert report["sheets"]["Data"]["max_row"] == 100
    assert report["sheets"]["Data"]["max_column"] == 100
