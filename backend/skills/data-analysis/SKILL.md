---
name: data-analysis
description: Filter, group, reconcile, or summarize tabular records from CSV, Parquet, or spreadsheet exports. Use when the question concerns the records, including totals computed from workbook rows.
---

Read paths in `files_manifest`. For a missing project file, use `list_project_files` and `open_project_file` together and read the returned path. A filesystem scan cannot find remote sources. Inspect column types, units and missing values before choosing grouping keys. Decide whether a missing key forms its own group or excludes a row and report that choice when it affects the result.

Compute the transformation with pandas or PyArrow. Report the filters and units. Save requested derived tables under `/workspace/artifacts` and return their paths.

For grouped and source totals, sum the original amount column before filtering unless the caller narrows the source. Report that value separately from the included subtotal. Count each excluded row once. Verify that included and excluded counts and amounts add back to the original row count and source total in the same units.
