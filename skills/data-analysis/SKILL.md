---
name: data-analysis
description: Filter, clean, deduplicate, join, group, reconcile, or summarize tabular records from CSV, Parquet, or spreadsheet rows. Use when answering record-level totals or aggregations, including reading workbook rows without editing or auditing Excel formulas.
---

## Discovery & minimal-cell execution
Do not print `scripts/` source or `references/` files unless stuck; combine load, clean, reconcile, artifact export, and `SUBMIT` in minimal cells. Read paths in `files_manifest`. If a project file is unattached, call `list_project_files` and `open_project_file` together and read the returned local path (filesystem scans miss remote project files). If a requested file is absent from `/workspace/files`, report it missing exactly as asked and never fabricate rows or totals.

## Cleaning, grouping & helper API
Use `pandas`/`pyarrow` (or read-only `openpyxl` `data_only=True` for workbook rows). Import helpers directly:
`sys.path.insert(0, f"{skill_dir}/scripts"); from tabular_audit import profile_table, clean_numeric, deduplicate_latest, reconcile_partition`
- `clean_numeric(series) -> (numeric, invalid_mask)` strips whitespace, commas, and currency markers without coercing bad text to zero.
- `deduplicate_latest(df, key_cols, order_col) -> (deduped, removed_mask)`.
- Strip string keys; explicitly decide whether null/blank keys form a group or an excluded bucket and report that choice.

## Reconciliation & output
Sum the unfiltered valid amount column before filtering (unless caller narrows the source) and report it separately from the included subtotal. Place each excluded row in one mutually exclusive bucket (duplicates, void/cancelled, missing key, unmatched join, invalid amount) and assert conservation via `reconcile_partition(df, included_mask, amount_col, exclude_buckets)`. Save requested CSV/JSON tables under `/workspace/artifacts`, reopen to verify, and return paths with filters and units.
