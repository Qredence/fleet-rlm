"""Unit tests for Fleet-RLM's bundled Office & Document skills and helper scripts."""

from __future__ import annotations

import ast
import importlib.util
import io
import json
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from fleet_rlm.skills import SkillRegistry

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
            if path.is_file() and "__pycache__" not in path.parts:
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
def test_recalc_live_soffice(tmp_path):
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
                        (fixtures.FormulaCell("=SUM(A2:A3)", cached=None),),
                    ),
                    hidden_rows=(3,),
                )
            ]
        )
    )
    res = recalc_mod.recalc(wb_path, timeout=45)
    assert res["status"] == "success"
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
    shutil.which("soffice") is None or shutil.which("pdftoppm") is None,
    reason="soffice and pdftoppm are required for live PPTX rendering",
)
def test_pptx_tools_live_render(tmp_path):
    pptx = pytest.importorskip("pptx")
    pptx_tools = _load_module("pptx_tools", SKILLS_DIR / "pptx/scripts/pptx_tools.py")

    src = tmp_path / "briefing.pptx"
    deck = pptx.Presentation()
    deck.slides.add_slide(deck.slide_layouts[5]).shapes.title.text = "Dispatch update"
    deck.slides.add_slide(deck.slide_layouts[5]).shapes.title.text = "Appendix F17"
    deck.save(str(src))

    rendered = pptx_tools.render_pptx_slides(src, tmp_path / "rendered", dpi=120)
    assert rendered["slide_count"] == 2
    assert rendered["all_nonblank"] is True
