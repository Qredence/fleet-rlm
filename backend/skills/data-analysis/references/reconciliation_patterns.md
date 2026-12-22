# Tabular Reconciliation Patterns

Use these recipes with `pandas`, `pyarrow`, and `scripts/tabular_audit.py` so every filter, deduplication, and join conserves rows and amounts back to the original source.

## 1. Project File Discovery & Missing-File Refusal

```python
from pathlib import Path

# 1. Inspect files_manifest first for attached workspace inputs.
# 2. If a requested project source is absent from files_manifest, discover and open it:
#    entry, cursor = None, ""
#    while entry is None:
#        catalog = list_project_files(cursor=cursor)
#        entry = next((f for f in catalog["items"] if f["path"] == "sources/ledger.csv"), None)
#        cursor = catalog.get("next_cursor") or ""
#        if not cursor:
#            break
#    if entry is not None:
#        opened = open_project_file(file_id=entry["file_id"])
#        local_path = Path(opened["path"])
# 3. If a requested file is missing from /workspace/files (and project files), stop and
#    return the exact missing-file refusal without fabricating rows.
```

For read-only sums from an Excel workbook when the task concerns record totals rather than formula audits:
```python
import pandas as pd

df = pd.read_excel("/workspace/files/orders.xlsx", sheet_name="Detail", engine="openpyxl")
```

## 2. Priority-Ordered Mutually Exclusive Buckets

Assign each excluded row to **one** bucket in a fixed priority order so counts never double-count and `reconcile_partition` passes cleanly:

```python
import sys

sys.path.insert(0, f"{skill_dir}/scripts")
from tabular_audit import clean_numeric, reconcile_partition

df["region"] = df["region"].astype("string").str.strip()
df["status"] = df["status"].astype("string").str.strip().str.lower()
df["amount_num"], invalid_amt = clean_numeric(df["amount_eur"])

# Priority order: invalid amount -> excluded status -> missing key -> included
void_or_refund = (~invalid_amt) & df["status"].isin(["void", "refunded", "cancelled"])
missing_key = (~invalid_amt) & (~void_or_refund) & (df["region"].isna() | (df["region"] == ""))
included = (~invalid_amt) & (~void_or_refund) & (~missing_key)

audit = reconcile_partition(
    df,
    included,
    "amount_num",
    {
        "invalid_amount": invalid_amt,
        "void_or_refunded": void_or_refund,
        "missing_region": missing_key,
    },
)
```

## 3. Timestamp Deduplication

Always sort deterministically and track removed rows against the original index:

```python
from tabular_audit import deduplicate_latest

deduped_df, removed_mask = deduplicate_latest(
    raw_df,
    key_cols=["shipment_id"],
    order_col="updated_at",
)
# removed_mask aligns to raw_df.index and counts exact duplicate/superseded rows removed.
```

For exact duplicate rows across an entity key without a timestamp (`emp_id`), call `deduplicate_latest(raw_df, key_cols=["emp_id"])` or `raw_df.duplicated(subset=["emp_id"], keep="first")`.

## 4. Unmatched-Join Accounting & Fan-Out Guard

Before joining, verify the lookup table has unique keys so a many-to-many join cannot inflate totals:

```python
assert lookup_df["hub_code"].is_unique, "Lookup key must be unique before m:1 join"

merged = active_df.merge(
    lookup_df[["hub_code", "hub_name"]],
    on="hub_code",
    how="left",
    validate="m:1",
    indicator=True,
)
unmatched_or_null = merged["hub_code"].isna() | (merged["_merge"] == "left_only")
matched = merged.loc[~unmatched_or_null].copy()
```

Verify row count before and after the left join (`len(merged) == len(active_df)`). Report unmatched and null-key counts separately or combined as requested, and verify `included_rows + excluded_rows == source_rows`.

## 5. Null-Key Grouping Rules

- `df.groupby("region")` silently drops `NaN` keys by default (`dropna=True`).
- Always inspect `df["region"].isna().sum()` and blank strings (`""`) first.
- Use `groupby("region", dropna=False)` when missing keys should form an explicit bucket, or separate `missing_key` rows into a named exclusion bucket and report both count and excluded amount.
- When exporting to `/workspace/artifacts` (`.csv` or `.json`), reopen the saved file and confirm valid JSON/CSV structure and reconciled totals.
