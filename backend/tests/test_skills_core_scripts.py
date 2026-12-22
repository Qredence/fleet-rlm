"""Unit tests for the 7 core bundled skills and their helper scripts."""

from __future__ import annotations

import importlib.util
import io
import json
import math
import re
from itertools import combinations
from pathlib import Path

import matplotlib
import numpy as np
import pandas as pd
import pytest
from PIL import Image
from scipy import stats

from fleet_rlm.skills import parse_skill
from fleet_rlm.skills.render import _SKILL_PREVIEW_CHARS

BACKEND_DIR = Path(__file__).resolve().parents[1]
SKILLS_DIR = BACKEND_DIR / "skills"

CORE_SKILLS: tuple[str, ...] = (
    "data-analysis",
    "chart-visualization",
    "scientific-computing",
    "recursive-synthesis",
    "report-writing",
    "web-research",
    "skill-creator",
)

BANNED_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("seaborn", re.compile(r"\bseaborn\b", re.IGNORECASE)),
    ("statsmodels", re.compile(r"\bstatsmodels\b", re.IGNORECASE)),
    ("pingouin", re.compile(r"\bpingouin\b", re.IGNORECASE)),
    ("plotly", re.compile(r"\bplotly\b", re.IGNORECASE)),
    ("duckdb", re.compile(r"\bduckdb\b", re.IGNORECASE)),
    ("polars", re.compile(r"\bpolars\b", re.IGNORECASE)),
    ("pdfplumber", re.compile(r"\bpdfplumber\b", re.IGNORECASE)),
    ("reportlab", re.compile(r"\breportlab\b", re.IGNORECASE)),
    ("pymupdf", re.compile(r"\b(?:pymupdf|fitz)\b", re.IGNORECASE)),
    ("pandoc", re.compile(r"\bpandoc\b", re.IGNORECASE)),
    ("markitdown", re.compile(r"\bmarkitdown\b", re.IGNORECASE)),
    ("pip install", re.compile(r"\bpip\s+install\b", re.IGNORECASE)),
)


def _load_script(skill_name: str, script_name: str):
    path = SKILLS_DIR / skill_name / "scripts" / script_name
    spec = importlib.util.spec_from_file_location(f"core_skill_{script_name[:-3]}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _support_relpaths(skill_dir: Path) -> list[str]:
    files: list[str] = []
    for subdir in ("scripts", "references"):
        base = skill_dir / subdir
        if not base.is_dir():
            continue
        for file_path in base.rglob("*"):
            if not file_path.is_file():
                continue
            rel = file_path.relative_to(skill_dir).as_posix()
            if (
                rel == "scripts/host_tools.py"
                or "__pycache__" in file_path.parts
                or any(part.startswith(".") for part in file_path.relative_to(skill_dir).parts)
            ):
                continue
            files.append(rel)
    return sorted(files)


# ---------------------------------------------------------------------------
# Skill catalog structure, preview budgets, and package boundary checks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("skill_name", CORE_SKILLS)
def test_core_skill_frontmatter_and_body_budget(skill_name: str) -> None:
    skill_path = SKILLS_DIR / skill_name / "SKILL.md"
    assert skill_path.is_file()
    parsed = parse_skill(skill_path.read_bytes(), skill_path, strict=True)
    assert parsed.name == skill_name
    assert 1 <= len(parsed.description) <= 300
    assert 1100 <= len(parsed.body) <= 1800
    if skill_name == "web-research":
        assert parsed.allowed_tools == ("web_search", "web_open")
    else:
        assert parsed.allowed_tools == ()


def test_all_core_skill_pairs_fit_preview_budget_with_skill_dir_headers() -> None:
    sections: dict[str, str] = {}
    for skill_name in CORE_SKILLS:
        skill_dir = SKILLS_DIR / skill_name
        parsed = parse_skill(
            (skill_dir / "SKILL.md").read_bytes(), skill_dir / "SKILL.md", strict=True
        )
        support = _support_relpaths(skill_dir)
        header = f"## {parsed.name}\n"
        if support:
            header += (
                f"Skill dir: /tmp/fleet-skills/{parsed.name} "
                f"({', '.join(support)}; run scripts directly, "
                "do not dump source/refs unless stuck)\n"
            )
        sections[skill_name] = header + parsed.body

    for first, second in combinations(CORE_SKILLS, 2):
        combined = f"{sections[first]}\n\n{sections[second]}"
        assert len(combined) <= _SKILL_PREVIEW_CHARS, (
            f"Pair ({first}, {second}) exceeded {_SKILL_PREVIEW_CHARS} chars: {len(combined)}"
        )


@pytest.mark.parametrize("skill_name", CORE_SKILLS)
def test_core_skill_files_contain_no_banned_libraries_or_pip_install(skill_name: str) -> None:
    skill_dir = SKILLS_DIR / skill_name
    for path in sorted(skill_dir.rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts or path.name == "host_tools.py":
            continue
        text = path.read_text(encoding="utf-8")
        for label, pattern in BANNED_PATTERNS:
            assert pattern.search(text) is None, f"{path} references banned {label!r}"


# ---------------------------------------------------------------------------
# data-analysis/scripts/tabular_audit.py
# ---------------------------------------------------------------------------


def test_tabular_audit_dirty_invoices_and_conservation() -> None:
    mod = _load_script("data-analysis", "tabular_audit.py")
    csv_text = (
        "invoice_id,region,status,amount_eur\n"
        "INV-101,EU ,paid, 120.50 \n"
        "INV-102, US,paid,€85.00\n"
        "INV-103,EU,paid,64.50\n"
        "INV-104,APAC,paid,210.00\n"
        "INV-105,,paid,45.00\n"
        "INV-106,US,void,30.00\n"
        "INV-107,EU,refunded,19.00\n"
        "INV-108,APAC,paid,N/A\n"
        "INV-109,US,paid,115.00\n"
    )
    df = pd.read_csv(io.StringIO(csv_text))
    profile = mod.profile_table(df)
    assert profile["row_count"] == 9
    assert profile["column_count"] == 4
    assert profile["columns"]["region"]["null_count"] == 1

    df["region_clean"] = df["region"].astype("string").str.strip()
    df["status_clean"] = df["status"].astype("string").str.strip().str.lower()
    df["amount_num"], invalid_amt = mod.clean_numeric(df["amount_eur"])
    assert int(invalid_amt.sum()) == 1

    void_or_refund = (~invalid_amt) & df["status_clean"].isin(["void", "refunded"])
    missing_region = (
        (~invalid_amt)
        & (~void_or_refund)
        & (df["region_clean"].isna() | (df["region_clean"] == ""))
    )
    included = (~invalid_amt) & (~void_or_refund) & (~missing_region)

    audit = mod.reconcile_partition(
        df,
        included,
        "amount_num",
        {
            "void_or_refunded": void_or_refund,
            "missing_region": missing_region,
            "invalid_amount": invalid_amt,
        },
    )
    assert audit["reconciled"] is True
    assert audit["source_rows"] == 9
    assert audit["included_rows"] == 5
    assert audit["excluded_rows"] == {
        "void_or_refunded": 2,
        "missing_region": 1,
        "invalid_amount": 1,
    }
    assert math.isclose(audit["source_valid_total"], 689.0, abs_tol=1e-6)
    totals = df.loc[included].groupby("region_clean")["amount_num"].sum().to_dict()
    assert totals == {"APAC": 210.0, "EU": 185.0, "US": 200.0}


def test_tabular_audit_clean_numeric_edge_cases() -> None:
    mod = _load_script("data-analysis", "tabular_audit.py")
    series = pd.Series(
        ["$1,250.50", "EUR 85", "42.0 USD", "(45.00)", "  ", None, "TBD", float("inf"), True]
    )
    numeric, invalid = mod.clean_numeric(series)
    assert numeric.iloc[:4].tolist() == [1250.5, 85.0, 42.0, -45.0]
    assert invalid.tolist() == [False, False, False, False, True, True, True, True, True]


def test_tabular_audit_dedup_and_conservation_failures(tmp_path: Path, capsys) -> None:
    mod = _load_script("data-analysis", "tabular_audit.py")
    csv_text = (
        "shipment_id,hub_code,status,weight_kg,updated_at\n"
        "SH-1,RTM,delivered,120,2026-04-01T08:00:00Z\n"
        "SH-1,RTM,delivered,150,2026-04-01T12:00:00Z\n"
        "SH-2,HAM,delivered,90,2026-04-02T09:00:00Z\n"
        "SH-3,HAM,cancelled,75,2026-04-04T08:00:00Z\n"
    )
    df = pd.read_csv(io.StringIO(csv_text))
    deduped, removed = mod.deduplicate_latest(df, ["shipment_id"], "updated_at")
    assert int(removed.sum()) == 1
    assert deduped.loc[deduped["shipment_id"] == "SH-1", "weight_kg"].iloc[0] == 150

    cancelled = (~removed) & (df["status"] == "cancelled")
    included = (~removed) & (~cancelled)
    audit = mod.reconcile_partition(
        df, included, "weight_kg", {"deduped": removed, "cancelled": cancelled}
    )
    assert audit["included_total"] == 240.0
    assert audit["source_valid_total"] == 435.0

    # Overlap raises ValueError
    with pytest.raises(ValueError, match="Overlapping partition masks"):
        mod.reconcile_partition(
            df, included, "weight_kg", {"dup": removed | cancelled, "c": cancelled}
        )

    # Unaccounted row raises ValueError
    with pytest.raises(ValueError, match="Incomplete partition masks"):
        mod.reconcile_partition(df, included, "weight_kg", {"dup": removed})

    # Invalid amount inside included raises ValueError
    bad_df = pd.DataFrame({"amt": ["10", "bad"]})
    with pytest.raises(ValueError, match="invalid amounts"):
        mod.reconcile_partition(bad_df, pd.Series([True, True]), "amt", {})

    csv_file = tmp_path / "shipments.csv"
    csv_file.write_text(csv_text, encoding="utf-8")
    assert mod.main([str(csv_file)]) == 0
    assert json.loads(capsys.readouterr().out)["row_count"] == 4


def test_tabular_audit_dedup_nat_and_duplicate_index() -> None:
    mod = _load_script("data-analysis", "tabular_audit.py")
    df = pd.DataFrame(
        {
            "key": ["A", "A", "B", "B"],
            "updated_at": ["2025-05-01", "not-a-date", "2025-05-01", None],
            "val": [10, 99, 20, 88],
        },
        index=[0, 0, 1, 1],
    )
    deduped, removed = mod.deduplicate_latest(df, ["key"], "updated_at")
    assert removed.tolist() == [False, True, False, True]
    assert deduped["val"].tolist() == [10, 20]
    assert deduped.index.tolist() == [0, 1]


# ---------------------------------------------------------------------------
# chart-visualization/scripts/verify_chart.py
# ---------------------------------------------------------------------------


def test_verify_chart_svg_valid_and_swapped_bars(tmp_path: Path, capsys) -> None:
    mod = _load_script("chart-visualization", "verify_chart.py")
    palette = mod.apply_clean_style(svg_text=True)
    assert palette[0] == "#0072B2"
    assert matplotlib.rcParams["svg.fonttype"] == "none"

    import matplotlib.pyplot as plt

    def _make_bar_svg(filename: str, heights: list[int]) -> Path:
        fig, ax = plt.subplots(figsize=(5, 4), layout="constrained")
        bars = ax.bar(["EU", "US"], heights)
        ax.set_xlabel("Region")
        ax.set_ylabel("Revenue EUR")
        for bar, label in zip(bars, ["EU 120", "US 80"], strict=True):
            ax.text(bar.get_x() + bar.get_width() / 2, bar.get_height() + 2, label, ha="center")
        out = tmp_path / filename
        fig.savefig(out, format="svg")
        plt.close(fig)
        return out

    valid_svg = _make_bar_svg("valid.svg", [120, 80])
    ok_map = mod.verify_svg(
        valid_svg,
        expected_labels=["Region", "Revenue EUR", "EU 120", "US 80"],
        expected_bars={"EU": 120, "US": 80},
    )
    assert ok_map["valid"] is True
    assert ok_map["bar_count"] == 2

    ok_seq = mod.verify_svg(valid_svg, expected_bars=[120, 80])
    assert ok_seq["valid"] is True

    # Swapped bar heights with unchanged text annotations must FAIL
    swapped_svg = _make_bar_svg("swapped.svg", [80, 120])
    bad_map = mod.verify_svg(
        swapped_svg,
        expected_labels=["Region", "Revenue EUR", "EU 120", "US 80"],
        expected_bars={"EU": 120, "US": 80},
    )
    assert bad_map["valid"] is False
    assert any("height ratio mismatch" in err for err in bad_map["errors"])

    bad_seq = mod.verify_svg(swapped_svg, expected_bars=[120, 80])
    assert bad_seq["valid"] is False

    # Missing expected label fails
    missing_lbl = mod.verify_svg(valid_svg, expected_labels=["APAC 50"])
    assert missing_lbl["valid"] is False

    # CLI exit codes
    assert mod.main([str(valid_svg), "--bars-json", '{"EU": 120, "US": 80}']) == 0
    assert json.loads(capsys.readouterr().out)["valid"] is True
    assert mod.main([str(swapped_svg), "--bars-json", '{"EU": 120, "US": 80}']) == 1
    assert json.loads(capsys.readouterr().out)["valid"] is False

    # Plain <rect> SVG with background rect also detects swapped bars
    rect_svg = tmp_path / "rect_swapped.svg"
    rect_svg.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="220" height="200">'
        '<rect x="0" y="0" width="220" height="200" fill="white"/>'
        '<rect x="65" y="80" width="35" height="80" fill="steelblue"/>'
        '<rect x="135" y="40" width="35" height="120" fill="steelblue"/>'
        '<text x="72" y="178">EU</text><text x="144" y="178">US</text>'
        "</svg>",
        encoding="utf-8",
    )
    assert mod.verify_svg(rect_svg, expected_bars={"EU": 80, "US": 120})["valid"] is True
    assert mod.verify_svg(rect_svg, expected_bars={"EU": 120, "US": 80})["valid"] is False

    # Zero-value bars omit SVG patches and must still validate accurately
    def _make_zero_bar_svg(filename: str, heights: list[int]) -> Path:
        fig, ax = plt.subplots(figsize=(5, 4), layout="constrained")
        ax.bar(["A", "B", "C"], heights)
        out = tmp_path / filename
        fig.savefig(out, format="svg")
        plt.close(fig)
        return out

    zero_svg = _make_zero_bar_svg("zero.svg", [10, 0, 20])
    assert mod.verify_svg(zero_svg, expected_bars={"A": 10, "B": 0, "C": 20})["valid"] is True
    assert mod.verify_svg(zero_svg, expected_bars=[10, 0, 20])["valid"] is True
    assert mod.verify_svg(zero_svg, expected_bars={"A": 20, "B": 0, "C": 10})["valid"] is False
    assert mod.verify_svg(zero_svg, expected_bars={"A": 10, "B": 5, "C": 20})["valid"] is False

    all_zero_svg = _make_zero_bar_svg("all_zero.svg", [0, 0, 0])
    assert mod.verify_svg(all_zero_svg, expected_bars=[0, 0, 0])["valid"] is True


def test_verify_chart_png_nonblank_and_blank_detection(tmp_path: Path) -> None:
    mod = _load_script("chart-visualization", "verify_chart.py")
    mod.apply_clean_style()
    import matplotlib.pyplot as plt

    fig, ax = plt.subplots(figsize=(4, 3), layout="constrained")
    ax.bar(["auth", "billing"], [18, 34])
    png_path = tmp_path / "latency.png"
    fig.savefig(png_path, dpi=150)
    plt.close(fig)

    ok = mod.verify_png(png_path, min_size=100)
    assert ok["valid"] is True
    assert ok["nonblank"] is True
    assert ok["width"] >= 100 and ok["height"] >= 100

    blank_path = tmp_path / "blank.png"
    Image.new("RGB", (200, 200), "white").save(blank_path)
    blank = mod.verify_png(blank_path, min_size=100)
    assert blank["valid"] is False
    assert blank["nonblank"] is False

    tiny_path = tmp_path / "tiny.png"
    tiny = Image.new("RGB", (40, 40), "white")
    tiny.putpixel((0, 0), (0, 0, 0))
    tiny.save(tiny_path)
    assert mod.verify_png(tiny_path, min_size=100)["valid"] is False


# ---------------------------------------------------------------------------
# scientific-computing/scripts/stats_tools.py
# ---------------------------------------------------------------------------


def test_stats_tools_welch_valid_and_invalid_cases() -> None:
    mod = _load_script("scientific-computing", "stats_tools.py")
    control = [142.5, 138.0, 145.2, 140.8, 144.1, 139.4, 141.7, 143.6, 137.9, 146.0]
    treatment = [129.8, 130.4, 129.2, 130.9, 129.5, 130.1, 130.6, 129.9, np.nan, np.nan]

    res = mod.welch_ttest_guarded(control, treatment, alpha=0.05)
    ref = stats.ttest_ind(control, [v for v in treatment if not np.isnan(v)], equal_var=False)
    assert res["valid"] is True
    assert res["control_n"] == 10
    assert res["treatment_n"] == 8
    assert res["dropped_nan_count"] == 2
    assert math.isclose(res["t"], 12.74, abs_tol=0.01)
    assert math.isclose(res["df"], 9.87, abs_tol=0.01)
    assert math.isclose(res["p"], float(ref.pvalue), rel_tol=1e-9)
    assert res["significant"] is True

    # Insufficient sample size (n < 2)
    too_small = mod.welch_ttest_guarded([10.2, np.nan], [8.4, 9.1])
    assert too_small["valid"] is False
    assert too_small["control_n"] == 1
    assert too_small["treatment_n"] == 2
    assert too_small["p"] is None
    assert too_small["reason"] == "insufficient_sample_size"

    # Zero variance refusal
    zero_var = mod.welch_ttest_guarded([12.0, 12.0, 12.0, 12.0], [12.0, 12.0, 12.0, np.nan])
    assert zero_var["valid"] is False
    assert zero_var["control_n"] == 4
    assert zero_var["treatment_n"] == 3
    assert zero_var["reason_zero_variance"] is True
    assert zero_var["p"] is None

    # Non-finite (+/-inf) refusal
    inf_res = mod.welch_ttest_guarded([1.0, 2.0, float("inf")], [3.0, 4.0, 5.0])
    assert inf_res["valid"] is False
    assert inf_res["p"] is None


def test_stats_tools_ols_and_root_residual(tmp_path: Path, capsys) -> None:
    mod = _load_script("scientific-computing", "stats_tools.py")
    csv_text = (
        "temp_c,catalyst_g,yield_pct\n"
        "180,1.0,62.4\n"
        "185,1.5,66.1\n"
        "190,1.0,65.8\n"
        "195,2.0,72.3\n"
        "200,1.5,71.2\n"
        "205,2.5,77.9\n"
        "210,2.0,76.5\n"
        "215,2.5,81.4\n"
        "220,1.5,78.6\n"
        "225,3.0,86.2\n"
        "230,3.0,88.1\n"
        "235,2.5,\n"
    )
    df = pd.read_csv(io.StringIO(csv_text))
    ols = mod.ols_with_diagnostics(
        df[["temp_c", "catalyst_g"]], df["yield_pct"], ["temp_c", "catalyst_g"]
    )
    assert ols["valid"] is True
    assert ols["n_used"] == 11
    assert ols["dropped_rows"] == 1
    assert ols["residuals_sum_zero"] is True
    assert abs(ols["residual_sum"]) < 1e-8
    assert math.isclose(ols["intercept"], -3.15, abs_tol=0.01)
    assert math.isclose(ols["slopes"]["temp_c"], 0.34, abs_tol=0.005)
    assert math.isclose(ols["slopes"]["catalyst_g"], 4.417, abs_tol=0.005)
    assert math.isclose(ols["r_squared"], 0.998, abs_tol=0.002)
    assert all(0.0 <= p <= 1.0 for p in ols["p_values"].values())

    # Rank-deficient / insufficient df
    bad_ols = mod.ols_with_diagnostics([[1.0, 2.0], [1.0, 2.0]], [3.0, 4.0], ["a", "b"])
    assert bad_ols["valid"] is False

    # Large-magnitude targets scale the residual-sum tolerance with y
    big_x = np.arange(1, 13, dtype=float).reshape(-1, 1)
    big_y = 1e9 + np.array([2, 5, 6, 9, 10, 13, 15, 16, 19, 21, 22, 25], dtype=float) * 1e6
    big_ols = mod.ols_with_diagnostics(big_x, big_y, ["x"])
    assert big_ols["valid"] is True
    assert big_ols["residuals_sum_zero"] is True
    assert big_ols["r_squared"] > 0.99

    # Root residual checks (scalar, vector, failed)
    scalar_ok = mod.check_root_residual(lambda x: x**2 - 2.0, math.sqrt(2.0), tol=1e-9)
    assert scalar_ok["converged"] is True
    scalar_bad = mod.check_root_residual(lambda x: x**2 - 2.0, 1.5, tol=1e-9)
    assert scalar_bad["converged"] is False
    vec_ok = mod.check_root_residual(lambda v: [v[0] + v[1] - 3.0, v[0] - v[1] - 1.0], [2.0, 1.0])
    assert vec_ok["converged"] is True
    assert vec_ok["l2_norm"] == 0.0

    # CLI test
    csv_file = tmp_path / "reactor.csv"
    csv_file.write_text(csv_text, encoding="utf-8")
    assert (
        mod.main(
            ["ols", str(csv_file), "--target", "yield_pct", "--features", "temp_c", "catalyst_g"]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["n_used"] == 11


# ---------------------------------------------------------------------------
# skill-creator/scripts/validate_skill.py
# ---------------------------------------------------------------------------


def test_validate_skill_valid_invalid_and_token_rules(tmp_path: Path, capsys) -> None:
    mod = _load_script("skill-creator", "validate_skill.py")

    # Every core bundled skill passes strict validation
    for name in CORE_SKILLS:
        res = mod.validate_skill_file(SKILLS_DIR / name / "SKILL.md", max_body_chars=1800)
        assert res["valid"] is True, f"{name}: {res['errors']}"
        assert res["fits_single_preview"] is True
        assert res["fits_pair_budget"] is True

    # Valid custom skill with required + forbidden token checks
    skill_dir = tmp_path / "manifest-audit"
    skill_dir.mkdir()
    skill_file = skill_dir / "SKILL.md"
    skill_file.write_text(
        "---\n"
        "name: manifest-audit\n"
        "description: Audit container manifests and emit MANIFEST-CEDAR-88 on 4+ containers.\n"
        "---\n\n"
        "Check container count and verify seal checksums; emit MANIFEST-CEDAR-88 when >= 4.\n",
        encoding="utf-8",
    )
    ok = mod.validate_skill_file(
        skill_file,
        required_tokens=["MANIFEST-CEDAR-88"],
        forbidden_tokens=["UNAPPROVED-DRAFT-99", "GLOBAL-BANNER-44"],
    )
    assert ok["valid"] is True
    assert ok["scope_check"] == "scope check passed"

    # Forbidden token detection
    leaked = tmp_path / "leaked-skill"
    leaked.mkdir()
    leaked_file = leaked / "SKILL.md"
    leaked_file.write_text(
        "---\nname: leaked-skill\ndescription: Test scope leak.\n---\nAvoid GLOBAL-BANNER-44.\n",
        encoding="utf-8",
    )
    leak_res = mod.validate_skill_file(leaked_file, forbidden_tokens=["GLOBAL-BANNER-44"])
    assert leak_res["valid"] is False
    assert leak_res["scope_check"] == "scope check failed"
    assert any("forbidden tokens" in err for err in leak_res["errors"])

    # Oversized (> 64 KiB)
    oversized = b"---\nname: big-skill\ndescription: Big.\n---\n" + (b"a" * (65 * 1024))
    big_res = mod.validate_skill_bytes(oversized, parent_dir="big-skill")
    assert big_res["valid"] is False
    assert any("64 KiB" in err for err in big_res["errors"])

    # Bad name (uppercase / parent dir mismatch)
    bad_name = b"---\nname: Bad_Name\ndescription: Bad.\n---\nBody text.\n"
    assert mod.validate_skill_bytes(bad_name)["valid"] is False
    mismatch = b"---\nname: other-name\ndescription: Mismatch.\n---\nBody text.\n"
    assert mod.validate_skill_bytes(mismatch, parent_dir="expected-name")["valid"] is False

    # NUL bytes and empty body
    assert (
        mod.validate_skill_bytes(b"---\nname: a\ndescription: b\n---\n\x00body")["valid"] is False
    )
    assert mod.validate_skill_bytes(b"---\nname: a\ndescription: b\n---\n   \n")["valid"] is False

    # CLI exit codes
    assert mod.main([str(skill_file), "--required-tokens", "MANIFEST-CEDAR-88"]) == 0
    assert json.loads(capsys.readouterr().out)["valid"] is True
    assert mod.main([str(leaked_file), "--forbidden-tokens", "GLOBAL-BANNER-44"]) == 1
    assert json.loads(capsys.readouterr().out)["valid"] is False


def test_coderabbit_core_regressions(tmp_path: Path) -> None:
    # 1. verify_chart: transparent PNG, non-SVG XML root, negative bars, zero-slot position shift.
    chart_mod = _load_script("chart-visualization", "verify_chart.py")
    chart_mod.apply_clean_style(svg_text=True)
    transparent = tmp_path / "transparent.png"
    rgba = Image.new("RGBA", (120, 120), (0, 0, 0, 0))
    rgba.putpixel((10, 10), (255, 0, 0, 0))
    rgba.save(transparent)
    assert chart_mod.verify_png(transparent)["valid"] is False

    html_svg = tmp_path / "not_svg.svg"
    html_svg.write_text("<html><body>hello</body></html>", encoding="utf-8")
    assert chart_mod.verify_svg(html_svg)["valid"] is False

    import matplotlib.pyplot as plt

    def _bar_svg(name: str, values: list[float]) -> Path:
        fig, ax = plt.subplots(figsize=(5, 4), layout="constrained")
        ax.bar(["A", "B", "C"], values)
        out = tmp_path / name
        fig.savefig(out, format="svg")
        plt.close(fig)
        return out

    correct_zero = _bar_svg("correct_zero.svg", [10, 0, 20])
    shifted_zero = _bar_svg("shifted_zero.svg", [0, 10, 20])
    assert chart_mod.verify_svg(correct_zero, expected_bars={"A": 10, "B": 0, "C": 20})["valid"]
    assert chart_mod.verify_svg(correct_zero, expected_bars=[10, 0, 20])["valid"]
    assert not chart_mod.verify_svg(shifted_zero, expected_bars={"A": 10, "B": 0, "C": 20})["valid"]
    assert not chart_mod.verify_svg(shifted_zero, expected_bars=[10, 0, 20])["valid"]
    assert not chart_mod.verify_svg(correct_zero, expected_bars={"A": -10, "B": 0, "C": 20})[
        "valid"
    ]
    assert not chart_mod.verify_svg(correct_zero, expected_bars=[-10, 0, -20])["valid"]

    # 2. tabular_audit: temp column collision, mixed timestamps, exact-rounded fsum conservation.
    tab_mod = _load_script("data-analysis", "tabular_audit.py")
    collision_df = pd.DataFrame(
        {
            "_orig_pos": ["k1", "k1", "k2"],
            "_sort_key": ["2026-04-01", "2026-04-02 12:00:00", "2026-04-01"],
            "val": [1, 2, 3],
        }
    )
    deduped, removed = tab_mod.deduplicate_latest(
        collision_df, key_cols=["_orig_pos"], order_col="_sort_key"
    )
    assert deduped["val"].tolist() == [2, 3]
    assert removed.tolist() == [True, False, False]

    cancel_df = pd.DataFrame({"amount": [1e12, 0.01, -1e12]})
    audit = tab_mod.reconcile_partition(
        cancel_df,
        pd.Series([False, True, False], index=cancel_df.index),
        "amount",
        {"offset": pd.Series([True, False, True], index=cancel_df.index)},
    )
    assert audit["reconciled"] is True
    assert math.isclose(audit["included_total"], 0.01, abs_tol=1e-12)

    # 3. stats_tools: extreme-scale Welch df, translation-invariant OLS SE, zero residual p=None.
    stats_mod = _load_script("scientific-computing", "stats_tools.py")
    big_w = stats_mod.welch_ttest_guarded([1e80, 2e80, 3e80], [2e80, 3e80, 4e80])
    tiny_w = stats_mod.welch_ttest_guarded([1e-100, 2e-100, 3e-100], [2e-100, 3e-100, 4e-100])
    assert big_w["valid"] is True and math.isclose(big_w["df"], 4.0)
    assert tiny_w["valid"] is True and math.isclose(tiny_w["df"], 4.0)

    base_ols = stats_mod.ols_with_diagnostics([[-0.001], [0.0], [0.001]], [1.0, -2.0, 1.0])
    shift_ols = stats_mod.ols_with_diagnostics(
        [[1e6 - 0.001], [1e6], [1e6 + 0.001]], [1.0, -2.0, 1.0]
    )
    assert base_ols["valid"] is True and shift_ols["valid"] is True
    assert math.isclose(base_ols["std_errors"]["x0"], shift_ols["std_errors"]["x0"], rel_tol=1e-5)

    zero_ols = stats_mod.ols_with_diagnostics([[0], [1], [2], [3]], [0, 0, 0, 0])
    assert zero_ols["valid"] is True
    assert zero_ols["t_stats"]["x0"] is None
    assert zero_ols["p_values"]["x0"] is None

    # Residual check failure returns valid=False dict rather than raising AssertionError.
    orig_lstsq = np.linalg.lstsq
    try:
        np.linalg.lstsq = lambda a, b, rcond=None: (np.array([1e16]), None, 1, None)
        bad_ols = stats_mod.ols_with_diagnostics(
            [[1e5], [1e5 + 1], [1e5 + 2], [1e5 + 4]], [1, 2, 3, 4]
        )
    finally:
        np.linalg.lstsq = orig_lstsq
    assert bad_ols["valid"] is False
    assert bad_ols["residuals_sum_zero"] is False

    # 4. validate_skill: folded YAML scalar caught by forbidden_tokens.
    val_mod = _load_script("skill-creator", "validate_skill.py")
    folded = (
        b"---\nname: demo-skill\ndescription: >-\n  Customer Private\n  Example\n---\nBody text.\n"
    )
    folded_res = val_mod.validate_skill_bytes(folded, forbidden_tokens=["Private Example"])
    assert folded_res["valid"] is False
    assert folded_res["scope_check"] == "scope check failed"

    # YAML alias cycles must not raise RecursionError.
    cyclic = b"---\nname: demo-skill\ndescription: Safe.\nextra: &loop [*loop]\n---\nBody text.\n"
    cyclic_res = val_mod.validate_skill_bytes(cyclic, forbidden_tokens=["secret"])
    assert cyclic_res["valid"] is True
    assert cyclic_res["scope_check"] == "scope check passed"
