---
name: data-analysis
description: Filter, clean, deduplicate, join, group, reconcile, or summarize tabular records from CSV, Parquet, or spreadsheet rows. Use when answering record-level totals or aggregations, including reading workbook rows without editing or auditing Excel formulas.
---

## Discovery & refusal
Read paths in `files_manifest`. If a project file is unattached, call `list_project_files` and `open_project_file` together and read the returned local path (filesystem scans miss remote project files). If a requested file is absent from `/workspace/files`, report it missing exactly as requested and never fabricate rows or totals.

## Cleaning, grouping & helpers
Use `pandas` or `pyarrow` (or read-only `openpyxl` `data_only=True` for workbook rows). Add `<skill_dir>/scripts` to `sys.path` for `tabular_audit.py`: `profile_table(df)` for schema/nulls/duplicates, `clean_numeric(series)` to strip whitespace, commas, and currency markers without coercing bad text to zero, `deduplicate_latest(df, key_cols, order_col)`, and `reconcile_partition(source_df, included_mask, amount_col, exclude_buckets)`. Strip whitespace on string keys. Explicitly decide whether null/blank keys form a group or excluded bucket and report that choice.

## Reconciliation & output
Sum the unfiltered valid amount column before filtering (unless caller narrows the source) and report it separately from the included subtotal. Place each excluded row in one mutually exclusive bucket (duplicates, void/cancelled, missing key, unmatched join, invalid amount) and verify included plus excluded counts and amounts conserve source rows and valid source total in identical units. Save requested CSV/JSON tables under `/workspace/artifacts`, reopen to verify, and return paths with filters and units. See `references/reconciliation_patterns.md`.
