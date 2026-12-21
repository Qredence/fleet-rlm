---
name: scientific-computing
description: Run statistical hypothesis tests, regression, uncertainty estimation, numerical optimization, ODE integration, or equation solving when the answer depends on inference, assumption checks, or numerical accuracy — not simple arithmetic.
---

## Input rigor & helpers
Respect dependency constraints and use `numpy` / `scipy` (plus `mpmath`/`gmpy2` for high precision). Never impute NaNs unless asked; drop NaNs per group/row and report analyzed sample sizes and dropped counts. Check finite inputs, sample sizes (`n >= 2` per group for Welch), non-zero group variances, units, and assumptions (e.g., independence for Welch) before inference; refuse invalid inputs explicitly (`valid: false`, `p: null`). Add `<skill_dir>/scripts` to `sys.path` for `stats_tools.py`: `welch_ttest_guarded(control, treatment, alpha=0.05)`, `ols_with_diagnostics(X, y, feature_names)`, and `check_root_residual(fn, root, tol=1e-9)`.

## Execution & dispatch sensitivity
When the task preview supplies all inputs, use them directly in the solver cell. If the work fits in one cell, solve, run requested independent checks, write and check artifacts, and call `SUBMIT` with results and artifact paths in that cell; require agreement before reporting validation success. Across cells, retain and reuse validated results and check status/paths. For dispatch sensitivity analysis, compare full validated action sequences in Python (`==`), generate one comparison sentence from equality or changed steps, and use that exact sentence in both report and `SUBMIT` — equal sequences mean the same dispatch even if cost differs.

## Verification & reporting
Substitute roots into the original equation (`check_root_residual`) at the problem's scale. For OLS, check residuals sum to ~0 and report `R²` and p-values. Report method, estimates, sample sizes, uncertainty, and convergence. See `references/methods_and_assumptions.md`.
