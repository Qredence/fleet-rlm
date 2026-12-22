---
name: scientific-computing
description: Run statistical hypothesis tests, regression, uncertainty estimation, numerical optimization, ODE integration, or equation solving when the answer depends on inference, assumption checks, or numerical accuracy — not simple arithmetic.
---

## Input rigor & helper API
Do not print `scripts/` source or `references/` files unless stuck. Respect dependency constraints; use `numpy`/`scipy` (plus `mpmath`/`gmpy2` for high precision). Never impute NaNs unless asked; drop NaNs per group/row and report analyzed sample sizes and dropped counts. Check finite inputs, sample sizes (`n >= 2` per group for Welch), non-zero variances, units, and assumptions (e.g., independence for Welch) before inference; refuse invalid inputs explicitly (`valid: false`, `p: null`). Import helpers directly:
`sys.path.insert(0, f"{skill_dir}/scripts"); from stats_tools import welch_ttest_guarded, ols_with_diagnostics, check_root_residual`
- `welch_ttest_guarded(control, treatment, alpha=0.05)`
- `ols_with_diagnostics(X, y, feature_names)`
- `check_root_residual(fn, root, tol=1e-9)`

## Single-cell execution & dispatch sensitivity
When the task preview supplies all inputs, use them directly in the solver cell. If work fits in one cell, solve, run independent checks, write/check artifacts, and call `SUBMIT` in that cell; require agreement before reporting validation success. Across cells, reuse validated results and check status/paths. For dispatch sensitivity analysis, compare full validated action sequences in Python (`==`), generate one comparison sentence from equality or changed steps, and reuse that exact sentence in both report and `SUBMIT` — equal sequences mean the same dispatch even if cost differs.

## Verification & reporting
Substitute roots into the original equation (`check_root_residual`) at problem scale. For OLS, verify residuals sum to ~0 and report `R²` and p-values. Report method, estimates, sample sizes, uncertainty, and convergence.
