---
name: xlsx
description: Create, edit, repair, recalculate, or audit Excel (.xlsx/.xlsm) workbooks for formulas, hidden rows, merged cells, missing or stale cached values, and sheet discrepancies. Not for read-only tabular summaries or record totals from an unchanged spreadsheet.
---

Import helpers directly (`skill_dir` = `Skill dir:` above); **do not print `scripts/` or `references/` unless a call errors**. Combine audit/edit, `recalc`, verification, and `SUBMIT` in 1–2 Python cells.

```python
sys.path.insert(0, f"{skill_dir}/scripts")
from audit_workbook import audit_workbook
from recalc import recalc
# audit_workbook(path) -> {"sheet_names","sheets":{name:{"hidden_rows","merged_ranges","formulas","cross_sheet_refs","numeric_column_summaries"}},"missing_cache_cells","suspected_range_issues"}
# recalc(path, timeout=30) -> {"status","total_formulas","total_errors","error_summary","not_computed"}
```

## Audit an existing workbook

1. Call `audit_workbook(path)` (dual-opens `openpyxl` in formula & `data_only` modes) for 1-based `hidden_rows`, `merged_ranges`, `formulas`, `cross_sheet_refs`, `missing_cache_cells`, and off-by-one `SUM` issues.
2. Recompute all-row and visible-only totals independently from raw cells. Report missing caches as `null`, exact formula strings, and discrepancies (`actual - reported` or requested direction); leave inputs untouched.

## Create, edit, recalculate, and verify

1. Work on a copy or fresh `openpyxl.Workbook()`, preserving tab names, styles, merged anchors, and hidden rows; never save a `data_only=True` workbook over formulas. Write live Excel-2007 formulas (`SUM`, `SUBTOTAL`, `SUMIFS`, `INDEX`/`MATCH`, `IFERROR`) under `/workspace/artifacts/`.
2. Run `recalc(out_path)` and assert `status == "success"`, `total_errors == 0`, and `not not_computed` (else flag `not_computed` cells unverified; local-total perturbation won't verify them). Reopen both modes and test a `/tmp` perturbation before `SUBMIT`.
