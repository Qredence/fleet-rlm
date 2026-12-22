"""Guarded statistical inference, OLS diagnostics, and equation residual checks."""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from scipy import stats


def _drop_nans_strict(values: Any) -> tuple[np.ndarray, int, bool]:
    """Convert to float64, drop NaNs without imputation, and flag +/-inf entries."""
    arr = np.asarray(values, dtype=float).ravel()
    nan_mask = np.isnan(arr)
    cleaned = arr[~nan_mask]
    has_inf = bool(np.any(~np.isfinite(cleaned)))
    return cleaned, int(nan_mask.sum()), has_inf


def _invalid_welch(
    control_n: int,
    treatment_n: int,
    dropped_nan_count: int,
    alpha: float,
    reason: str,
    *,
    zero_variance: bool = False,
) -> dict[str, Any]:
    return {
        "valid": False,
        "control_n": control_n,
        "treatment_n": treatment_n,
        "dropped_nan_count": dropped_nan_count,
        "t": None,
        "df": None,
        "p": None,
        "alpha": float(alpha),
        "significant": None,
        "reason": reason,
        "reason_zero_variance": zero_variance,
    }


def welch_ttest_guarded(
    control: Sequence[float] | np.ndarray | pd.Series,
    treatment: Sequence[float] | np.ndarray | pd.Series,
    alpha: float = 0.05,
) -> dict[str, Any]:
    """Two-sided independent Welch t-test (control - treatment) with strict validity guards."""
    c, c_nans, c_inf = _drop_nans_strict(control)
    t, t_nans, t_inf = _drop_nans_strict(treatment)
    dropped = c_nans + t_nans
    n_c, n_t = int(len(c)), int(len(t))

    if c_inf or t_inf:
        return _invalid_welch(n_c, n_t, dropped, alpha, "non_finite_input")
    if n_c < 2 or n_t < 2:
        return _invalid_welch(n_c, n_t, dropped, alpha, "insufficient_sample_size")

    var_c = float(np.var(c, ddof=1))
    var_t = float(np.var(t, ddof=1))
    if var_c == 0.0 or var_t == 0.0:
        return _invalid_welch(n_c, n_t, dropped, alpha, "zero_variance", zero_variance=True)

    se_c = var_c / n_c
    se_t = var_t / n_t
    scale = max(se_c, se_t)
    sc = se_c / scale
    st = se_t / scale
    se_total = math.sqrt(scale) * math.sqrt(sc + st)
    mean_c = float(np.mean(c))
    mean_t = float(np.mean(t))
    t_stat = (mean_c - mean_t) / se_total
    denom = (sc**2) / (n_c - 1) + (st**2) / (n_t - 1)
    df = ((sc + st) ** 2) / denom if denom > 0.0 else math.nan
    p_val = float(2.0 * stats.t.sf(abs(t_stat), df)) if math.isfinite(df) else math.nan
    if not (math.isfinite(t_stat) and math.isfinite(df) and math.isfinite(p_val)):
        return _invalid_welch(n_c, n_t, dropped, alpha, "non_finite_result")

    return {
        "valid": True,
        "control_n": n_c,
        "treatment_n": n_t,
        "dropped_nan_count": dropped,
        "control_mean": mean_c,
        "treatment_mean": mean_t,
        "mean_diff": mean_c - mean_t,
        "control_var": var_c,
        "treatment_var": var_t,
        "t": float(t_stat),
        "df": float(df),
        "p": p_val,
        "alpha": float(alpha),
        "significant": bool(p_val < alpha),
        "reason": None,
        "reason_zero_variance": False,
    }


def _prepare_ols_arrays(
    X: pd.DataFrame | np.ndarray | Sequence[Sequence[float]],
    y: pd.Series | np.ndarray | Sequence[float],
    feature_names: Sequence[str] | None,
) -> tuple[np.ndarray, np.ndarray, list[str]]:
    if isinstance(X, pd.DataFrame):
        names = [str(c) for c in (feature_names or X.columns)]
        x_arr = X.to_numpy(dtype=float)
    else:
        x_arr = np.asarray(X, dtype=float)
        if x_arr.ndim == 1:
            x_arr = x_arr.reshape(-1, 1)
        names = (
            [str(n) for n in feature_names]
            if feature_names is not None
            else [f"x{i}" for i in range(x_arr.shape[1])]
        )
    y_arr = np.asarray(y, dtype=float).ravel()
    if x_arr.shape[0] != y_arr.shape[0]:
        raise ValueError(f"Row mismatch: X has {x_arr.shape[0]} rows, y has {y_arr.shape[0]}")
    if len(names) != x_arr.shape[1]:
        raise ValueError(f"Expected {x_arr.shape[1]} feature names, got {len(names)}")
    return x_arr, y_arr, names


def ols_with_diagnostics(
    X: pd.DataFrame | np.ndarray | Sequence[Sequence[float]],
    y: pd.Series | np.ndarray | Sequence[float],
    feature_names: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Fit OLS with intercept after dropping NaN rows; verify residual sum near zero."""
    x_arr, y_arr, names = _prepare_ols_arrays(X, y, feature_names)
    nan_rows = np.isnan(y_arr) | np.any(np.isnan(x_arr), axis=1)
    x_clean = x_arr[~nan_rows]
    y_clean = y_arr[~nan_rows]
    n_used = int(len(y_clean))
    dropped_rows = int(nan_rows.sum())

    if np.any(~np.isfinite(x_clean)) or np.any(~np.isfinite(y_clean)):
        return {
            "valid": False,
            "n_used": n_used,
            "dropped_rows": dropped_rows,
            "reason": "non_finite_input",
        }

    design = np.column_stack([np.ones(n_used, dtype=float), x_clean])
    k = design.shape[1]
    if n_used <= k or int(np.linalg.matrix_rank(design)) < k:
        return {
            "valid": False,
            "n_used": n_used,
            "dropped_rows": dropped_rows,
            "reason": "insufficient_df_or_rank_deficient",
        }

    x_mean = np.mean(x_clean, axis=0)
    y_mean = float(np.mean(y_clean))
    x_centered = x_clean - x_mean
    y_centered = y_clean - y_mean
    slopes, *_ = np.linalg.lstsq(x_centered, y_centered, rcond=None)
    intercept = float(y_mean - float(x_mean @ slopes))
    beta = np.concatenate(([intercept], slopes))
    residuals = y_clean - (intercept + x_clean @ slopes)
    residual_sum = float(residuals.sum())
    resid_tol = max(1e-8, 1e-10 * float(np.sum(np.abs(y_clean))))
    if abs(residual_sum) >= resid_tol:
        return {
            "valid": False,
            "n_used": n_used,
            "dropped_rows": dropped_rows,
            "residual_sum": residual_sum,
            "residuals_sum_zero": False,
            "reason": (
                f"numerical_failure: OLS residual sum {residual_sum} exceeds tolerance {resid_tol}"
            ),
        }

    df_resid = n_used - k
    sse = float(np.sum(residuals**2))
    sst = float(np.sum(y_centered**2))
    r_squared = 1.0 - sse / sst if sst > 0.0 else (1.0 if sse == 0.0 else 0.0)
    adj_r_squared = 1.0 - (1.0 - r_squared) * (n_used - 1) / df_resid

    sigma2 = sse / df_resid
    _, singular, vt = np.linalg.svd(x_centered, full_matrices=False)
    inv_xx = (vt.T / (singular**2)) @ vt
    slope_cov = sigma2 * inv_xx
    intercept_var = sigma2 * (1.0 / n_used + float(x_mean @ inv_xx @ x_mean))
    se = np.sqrt(np.maximum(np.concatenate(([intercept_var], np.diag(slope_cov))), 0.0))
    all_names = ["intercept", *names]
    t_out: dict[str, float | None] = {}
    p_out: dict[str, float | None] = {}
    for name, coef, err in zip(all_names, beta, se, strict=True):
        if err > 0.0 and math.isfinite(err):
            t_val = float(coef / err)
            p_val = float(2.0 * stats.t.sf(abs(t_val), df=df_resid))
            t_out[name] = t_val if math.isfinite(t_val) else None
            p_out[name] = p_val if math.isfinite(p_val) else None
        else:
            t_out[name] = None
            p_out[name] = None

    return {
        "valid": True,
        "n_used": n_used,
        "dropped_rows": dropped_rows,
        "df_resid": int(df_resid),
        "intercept": float(beta[0]),
        "slopes": {name: float(val) for name, val in zip(names, beta[1:], strict=True)},
        "std_errors": {name: float(val) for name, val in zip(all_names, se, strict=True)},
        "t_stats": t_out,
        "p_values": p_out,
        "r_squared": float(r_squared),
        "adj_r_squared": float(adj_r_squared),
        "residual_sum": residual_sum,
        "residuals_sum_zero": bool(abs(residual_sum) < resid_tol),
        "rmse": float(math.sqrt(sse / n_used)),
    }


def check_root_residual(
    fn: Callable[[Any], Any],
    root: float | Sequence[float] | np.ndarray,
    tol: float = 1e-9,
) -> dict[str, Any]:
    """Substitute a candidate root into ``fn`` and check finite residual against ``tol``."""
    raw = fn(root)
    arr = np.atleast_1d(np.asarray(raw, dtype=float)).ravel()
    finite = bool(np.all(np.isfinite(arr)))
    max_abs = float(np.max(np.abs(arr))) if finite and arr.size else math.inf
    l2_norm = float(np.linalg.norm(arr)) if finite and arr.size else math.inf
    return {
        "converged": bool(finite and max_abs <= tol),
        "finite": finite,
        "max_abs_residual": max_abs if math.isfinite(max_abs) else None,
        "l2_norm": l2_norm if math.isfinite(l2_norm) else None,
        "tol": float(tol),
        "residual": float(arr[0])
        if arr.size == 1 and finite
        else (arr.tolist() if finite else None),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run guarded Welch t-test or OLS on a CSV file.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    welch_p = sub.add_parser("welch", help="Two-sided independent Welch t-test")
    welch_p.add_argument("csv_path", type=Path)
    welch_p.add_argument("control_col")
    welch_p.add_argument("treatment_col")
    welch_p.add_argument("--alpha", type=float, default=0.05)

    ols_p = sub.add_parser("ols", help="Ordinary least squares with residual diagnostics")
    ols_p.add_argument("csv_path", type=Path)
    ols_p.add_argument("--target", required=True)
    ols_p.add_argument("--features", nargs="+", required=True)

    args = parser.parse_args(argv)
    df = pd.read_csv(args.csv_path)
    if args.cmd == "welch":
        result = welch_ttest_guarded(df[args.control_col], df[args.treatment_col], alpha=args.alpha)
    else:
        result = ols_with_diagnostics(df[args.features], df[args.target], args.features)
    print(json.dumps(result, indent=2))
    return 0 if result.get("valid") else 1


if __name__ == "__main__":
    sys.exit(main())
