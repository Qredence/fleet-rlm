# openpyxl & LibreOffice Formula Reference

Practical rules for building, editing, auditing, and recalculating `.xlsx`/`.xlsm` files with `openpyxl` and headless LibreOffice (`soffice`).

## 1. Dual-Mode Inspection (`data_only=False` vs `data_only=True`)

- `load_workbook(path, data_only=False)` returns formula strings (e.g., `"=SUM(B2:B6)"`) and preserves formulas on save, but exposes no cached values.
- `load_workbook(path, data_only=True)` returns the last cached result saved by Excel/LibreOffice (or `None` if uncached), and strips every formula string.
- **Never save a workbook opened with `data_only=True` over a formula workbook**: every formula is replaced with its static cached value (or `None`).
- A freshly saved `openpyxl` workbook has **no cached values** on formula cells until recalculated via `scripts/recalc.py`.

## 2. Formulas That Survive Headless Recalculation

- **Prefer Excel-2007-era functions** (no prefix needed, universal in Excel and LibreOffice):
  `SUM`, `SUBTOTAL`, `SUMIF`, `SUMIFS`, `COUNTIF`, `COUNTIFS`, `AVERAGE`, `IF`, `IFERROR`, `INDEX`, `MATCH`, `VLOOKUP`, `SUMPRODUCT`, `ROUND`, `MIN`, `MAX`.
- **Six post-2007 functions require the `_xlfn.` prefix** when written through `openpyxl` (written bare, Excel/LibreOffice evaluate them as `#NAME?`):
  `_xlfn.TEXTJOIN`, `_xlfn.CONCAT`, `_xlfn.IFS`, `_xlfn.SWITCH`, `_xlfn.MAXIFS`, `_xlfn.MINIFS`.
- **Avoid dynamic-array functions in formulas** (`XLOOKUP`, `XMATCH`, `SORT`, `SORTBY`, `FILTER`, `UNIQUE`, `SEQUENCE`, `LET`, `LAMBDA`): LibreOffice Calc may leave them uncomputed (`not_computed` in `recalc.py`), and `openpyxl` writes no dynamic-array spill metadata. Use `INDEX`/`MATCH` for lookups and sort, filter, or deduplicate data in Python before writing rows.
- **Quote sheet names containing spaces or punctuation** in cross-sheet references:
  `='Assumptions Inputs'!$B$5` (unquoted names with spaces evaluate to `#VALUE!`).
- **Sheet names must be <= 31 characters** and cannot contain `: \ / ? * [ ]`.

## 3. Hidden Rows, `SUM` vs `SUBTOTAL`, and Off-by-One Ranges

- `SUM(B2:B6)` includes hidden rows; `SUBTOTAL(109, B2:B6)` sums only visible rows (109 excludes manually hidden rows).
- A syntactically valid formula with zero Excel errors can still be wrong — for example `=SUM(A2:A2)` in `A4` silently omits `A3`. Always check `audit_workbook.py`'s `suspected_range_issues` and reconcile against independent Python sums.
- Preserve existing `ws.row_dimensions[r].hidden = True` settings when repairing an uploaded workbook.

## 4. Common `openpyxl` Pitfalls

- **Merged cells**: Only the top-left anchor cell of a merged range (`A1` in `A1:C1`) is writable. Every other cell in the range is a read-only `MergedCell`.
- **Macro workbooks (`.xlsm`)**: Pass `keep_vba=True` to `load_workbook` or macros are stripped on save.
- **Mixed-format cell text**: Pass `rich_text=True` to `load_workbook` if cells mix bold/italic inline runs; otherwise openpyxl flattens rich text to plain strings.
- **Explicit `number_format`**: New formula cells inherit `General`, displaying dates as serial integers (`45337`) and percentages as decimals (`0.15`). Set explicit formats such as `$#,##0`, `0.0%` (store fractions like `0.15`), or `yyyy-mm-dd`.
- **Formula verification via perturbation**: After running `recalc.py` on the final deliverable, copy the file to `/tmp`, increment each key input cell (e.g., `+10`), recalculate the disposable copy with `recalc.py`, reopen with `data_only=True`, and assert the dependent total shifted by the exact expected amount.

## 5. Interpreting `recalc.py` JSON Output

```json
{
  "status": "success",
  "total_errors": 0,
  "error_summary": {},
  "total_formulas": 4
}
```

- `"error"` key present (no `"status"`): LibreOffice failed and the file was NOT recalculated (non-zero exit).
- `"status": "errors_found"`: exits 0, so always check `result["status"] == "success"`, `result["total_errors"] == 0`, and `not result.get("not_computed")` explicitly!
- `"not_computed"`: lists formulas LibreOffice could not evaluate (unsupported function, external workbook link, or uninserted sparse array result). Replace unsupported functions with Excel-2007 equivalents whenever possible; before `SUBMIT`, either clear `not_computed` or explicitly identify every affected cell as unverified (do not treat an independent local-total perturbation as verification of `not_computed` cells).
