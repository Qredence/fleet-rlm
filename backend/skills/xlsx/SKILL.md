---
name: xlsx
description: Create, edit, repair, recalculate, or audit Excel (.xlsx/.xlsm) workbooks for formulas, hidden rows, merged cells, missing or stale cached values, and sheet discrepancies. Not for read-only tabular summaries or record totals from an unchanged spreadsheet.
---

Use `<skill_dir>/scripts/` (`audit_workbook.py`, `recalc.py`, where `skill_dir` is `Skill dir:` above).

## Audit an existing workbook

1. Run `audit_workbook(path)` (`python <skill_dir>/scripts/audit_workbook.py <file.xlsx>`). It dual-opens `openpyxl` (`data_only=False` and `data_only=True`) and reports per-sheet 1-based `hidden_rows`, `merged_ranges`, `formulas`, `cross_sheet_refs`, `missing_cache_cells`, and `suspected_range_issues` (such as off-by-one `SUM` ranges omitting a trailing or hidden row).
2. Recompute all-row and visible-only totals independently from raw source cells. Mark missing caches `null`/unverified, report exact formulas and discrepancies (`actual - reported` or requested direction), and leave the input untouched.

## Create, edit, or repair

1. Edit a copy or create a fresh `openpyxl.Workbook()`, matching template sheet names, styles, merged anchors, and hidden rows. Never save a `data_only=True` workbook over a formula workbook — that permanently replaces formulas with values.
2. Write live Excel-2007-compatible formulas (`SUM`, `SUBTOTAL`, `SUMIFS`, `INDEX`/`MATCH`, `IFERROR`, `SUMPRODUCT`) for calculated cells; never hardcode totals. Save under `/workspace/artifacts/`.

## Recalculate and verify

1. Run `python <skill_dir>/scripts/recalc.py <output.xlsx>` (isolated LibreOffice profile; splices computed caches back into XML preserving layout and hidden rows). Require `"status": "success"` and `total_errors == 0`.
2. Reopen in both modes to confirm formulas, caches, layout, and hidden rows survived. Perturb an input on a disposable copy, recalculate, and confirm the formula updates as expected.

See `<skill_dir>/references/openpyxl_gotchas.md` for `_xlfn.` functions, merged writes, `rich_text=True`, and number formats.
