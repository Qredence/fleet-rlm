"""Tabular profiling, numeric cleaning, deduplication, and partition reconciliation."""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

_CURRENCY_PREFIX_RE = re.compile(
    r"^(?:USD|EUR|GBP|CHF|CAD|AUD|JPY|CNY|SEK|NOK|DKK)\s+", re.IGNORECASE
)
_CURRENCY_SUFFIX_RE = re.compile(
    r"\s+(?:USD|EUR|GBP|CHF|CAD|AUD|JPY|CNY|SEK|NOK|DKK)$", re.IGNORECASE
)
_CURRENCY_SYMBOLS_RE = re.compile(r"[$€£¥]")
_PAREN_NEG_RE = re.compile(r"^\(([^()]+)\)$")


def profile_table(df: pd.DataFrame, *, sample_size: int = 3) -> dict[str, Any]:
    """Return schema, null/blank counts, duplicates, and sample values for a DataFrame."""
    columns: dict[str, dict[str, Any]] = {}
    for col in df.columns:
        series = df[col]
        null_count = int(series.isna().sum())
        non_null = series.dropna()
        blank_count = _count_blank_strings(non_null)
        samples = [str(v) for v in non_null.head(sample_size).tolist()]
        columns[str(col)] = {
            "dtype": str(series.dtype),
            "non_null_count": int(len(non_null)),
            "null_count": null_count,
            "blank_string_count": blank_count,
            "unique_count": int(non_null.nunique(dropna=True)),
            "sample_values": samples,
        }
    return {
        "row_count": int(len(df)),
        "column_count": int(len(df.columns)),
        "duplicate_row_count": int(df.duplicated().sum()),
        "columns": columns,
    }


def _count_blank_strings(non_null: pd.Series) -> int:
    if not len(non_null):
        return 0
    if pd.api.types.is_string_dtype(non_null.dtype) or non_null.dtype == object:
        return int(sum(isinstance(v, str) and not v.strip() for v in non_null))
    return 0


def _parse_single_numeric(value: Any) -> float:
    if value is None or isinstance(value, bool):
        return math.nan
    if isinstance(value, (int, float, np.integer, np.floating)):
        number = float(value)
        return number if math.isfinite(number) else math.nan
    text = str(value).replace("\u00a0", " ").strip()
    if not text:
        return math.nan
    negative = False
    paren_match = _PAREN_NEG_RE.fullmatch(text)
    if paren_match:
        negative = True
        text = paren_match.group(1).strip()
    text = _CURRENCY_PREFIX_RE.sub("", text)
    text = _CURRENCY_SUFFIX_RE.sub("", text)
    text = _CURRENCY_SYMBOLS_RE.sub("", text).replace(",", "").strip()
    if not text:
        return math.nan
    try:
        number = float(text)
    except ValueError:
        return math.nan
    if not math.isfinite(number):
        return math.nan
    return -abs(number) if negative else number


def clean_numeric(series: pd.Series) -> tuple[pd.Series, pd.Series]:
    """Strip whitespace, commas, and currency markers; return ``(numeric_series, invalid_mask)``."""
    parsed = [_parse_single_numeric(value) for value in series.tolist()]
    numeric = pd.Series(parsed, index=series.index, dtype="float64", name=series.name)
    invalid_mask = numeric.isna()
    return numeric, invalid_mask


def _temp_col_name(existing: set[str], base: str) -> str:
    candidate = base
    while candidate in existing:
        candidate = f"_{candidate}_"
    existing.add(candidate)
    return candidate


def deduplicate_latest(
    df: pd.DataFrame,
    key_cols: Sequence[str],
    order_col: str | None = None,
) -> tuple[pd.DataFrame, pd.Series]:
    """Deduplicate by ``key_cols`` keeping the latest ``order_col`` row."""
    if not key_cols:
        raise ValueError("key_cols must contain at least one column name")
    work = df.copy()
    existing_cols = {str(col) for col in work.columns}
    pos_col = _temp_col_name(existing_cols, "__fleet_orig_pos__")
    work[pos_col] = np.arange(len(work))
    if order_col is not None:
        sort_col = _temp_col_name(existing_cols, "__fleet_sort_key__")
        try:
            sort_key = pd.to_datetime(work[order_col], errors="coerce", format="mixed")
        except (TypeError, ValueError):
            sort_key = pd.to_datetime(work[order_col], errors="coerce")
        work[sort_col] = sort_key if sort_key.notna().any() else work[order_col]
        work = work.sort_values(
            [sort_col, pos_col],
            ascending=[True, True],
            na_position="first",
            kind="mergesort",
        )
    keep_pos = set(work.drop_duplicates(subset=list(key_cols), keep="last")[pos_col].tolist())
    removed_values = np.array([pos not in keep_pos for pos in range(len(df))], dtype=bool)
    removed_mask = pd.Series(removed_values, index=df.index, dtype=bool)
    return df.iloc[~removed_values].copy(), removed_mask


def _validate_bool_mask(mask: pd.Series, index: pd.Index, name: str) -> pd.Series:
    if not isinstance(mask, pd.Series):
        mask = pd.Series(mask, index=index)
    if not mask.index.equals(index):
        raise ValueError(f"Mask {name!r} index does not match source_df index")
    if mask.isna().any():
        raise ValueError(f"Mask {name!r} contains NA values")
    return mask.astype(bool)


def _check_partition_coverage(
    index: pd.Index,
    included: pd.Series,
    buckets: Mapping[str, pd.Series],
) -> None:
    counts = included.astype(int).copy()
    for bucket_mask in buckets.values():
        counts = counts + bucket_mask.astype(int)
    overlapped = counts[counts > 1]
    if len(overlapped):
        raise ValueError(
            f"Overlapping partition masks: {len(overlapped)} row(s) counted more than once "
            f"(first index: {overlapped.index[0]!r})"
        )
    unaccounted = counts[counts == 0]
    if len(unaccounted):
        raise ValueError(
            f"Incomplete partition masks: {len(unaccounted)} row(s) not accounted for "
            f"(first index: {unaccounted.index[0]!r})"
        )


def reconcile_partition(
    source_df: pd.DataFrame,
    included_mask: pd.Series,
    amount_col: str,
    exclude_buckets: Mapping[str, pd.Series],
    *,
    abs_tol: float = 1e-6,
) -> dict[str, Any]:
    """Assert exact row-count and amount conservation across included and excluded buckets."""
    if amount_col not in source_df.columns:
        raise ValueError(f"Amount column {amount_col!r} not found in source_df")
    index = source_df.index
    included = _validate_bool_mask(included_mask, index, "included_mask")
    buckets = {
        str(name): _validate_bool_mask(mask, index, str(name))
        for name, mask in exclude_buckets.items()
    }
    _check_partition_coverage(index, included, buckets)

    numeric, invalid_mask = clean_numeric(source_df[amount_col])
    if (included & invalid_mask).any():
        bad_count = int((included & invalid_mask).sum())
        raise ValueError(f"Included partition contains {bad_count} row(s) with invalid amounts")

    valid_mask = ~invalid_mask
    source_valid_total = math.fsum(numeric[valid_mask])
    included_total = math.fsum(numeric[included & valid_mask])
    excluded_rows = {name: int(mask.sum()) for name, mask in buckets.items()}
    excluded_totals = {
        name: math.fsum(numeric[mask & valid_mask]) for name, mask in buckets.items()
    }

    row_sum = int(included.sum()) + sum(excluded_rows.values())
    if row_sum != len(source_df):
        raise ValueError(f"Row conservation failed: {row_sum} != {len(source_df)}")
    amount_sum = math.fsum([included_total, *excluded_totals.values()])
    if not math.isclose(amount_sum, source_valid_total, rel_tol=0.0, abs_tol=abs_tol):
        raise ValueError(
            f"Amount conservation failed: {amount_sum} != {source_valid_total} (tol={abs_tol})"
        )

    return {
        "reconciled": True,
        "source_rows": int(len(source_df)),
        "included_rows": int(included.sum()),
        "excluded_rows": excluded_rows,
        "excluded_rows_total": int(sum(excluded_rows.values())),
        "source_valid_total": source_valid_total,
        "included_total": included_total,
        "excluded_totals": excluded_totals,
        "invalid_amount_rows": int(invalid_mask.sum()),
    }


def _load_table(path: Path) -> pd.DataFrame:
    suffix = path.suffix.lower()
    if suffix == ".parquet":
        return pd.read_parquet(path)
    if suffix in {".csv", ".tsv"}:
        return pd.read_csv(path, sep="\t" if suffix == ".tsv" else ",")
    raise ValueError(f"Unsupported tabular format: {path.suffix}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Profile a CSV, TSV, or Parquet table.")
    parser.add_argument("path", type=Path, help="Path to CSV, TSV, or Parquet file")
    args = parser.parse_args(argv)
    df = _load_table(args.path)
    print(json.dumps(profile_table(df), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
