# Scientific Computing Methods, Assumptions & Recipes

Use `numpy`, `scipy`, `pandas`, `mpmath`/`gmpy2`, and `scripts/stats_tools.py`. Never impute missing values silently; drop NaNs explicitly and report counts.

## 1. Statistical Test Decision Tree

| Question / Design | Primary Method | SciPy / Helper | Required Guardrails |
| --- | --- | --- | --- |
| 2 independent group means | Welch two-sample t-test | `stats_tools.welch_ttest_guarded` | Independent observations, finite values, `n >= 2` per group, non-zero variances |
| 2 paired measurements | Paired t-test + Wilcoxon check | `stats.ttest_rel`, `stats.wilcoxon` | Equal aligned lengths after dropping paired NaNs, non-zero differences |
| 2 independent skewed/ordinal groups | Mann-Whitney U | `stats.mannwhitneyu(..., alternative="two-sided")` | Independent observations, `n >= 1` per group, check ties & exact/asymptotic method |
| 3+ independent group means | One-way ANOVA | `stats.f_oneway` (check variance with `stats.levene`) | `n >= 2` per group, finite values, report group sizes and variance screen |
| 2 categorical variables (counts) | Chi-square independence | `stats.chi2_contingency` | Non-negative counts, report minimum expected cell count (flag if `< 5`) |
| 2 independent proportions | Two-proportion z-test | Pooled SE `sqrt(p_hat*(1-p_hat)*(1/n1+1/n2))` | Finite binary counts, `0 < p_hat < 1`, non-zero SE |
| Linear relationship (1+ predictors) | OLS regression | `stats_tools.ols_with_diagnostics` | Drop NaN rows, `n > k`, full rank, verify `residuals_sum_zero` (`abs(residuals.sum()) < max(1e-8, 1e-10 * sum(abs(y)))`), report `R²` & p-values |

## 2. Nonlinear Regression, Roots, Optimization & ODEs

- **Nonlinear least squares (`scipy.optimize.curve_fit`)**:
  ```python
  from scipy.optimize import curve_fit
  import numpy as np

  popt, pcov = curve_fit(model_fn, x_clean, y_clean, p0=initial_guess)
  perr = np.sqrt(np.diag(pcov))
  residuals = y_clean - model_fn(x_clean, *popt)
  ```
  Verify finite covariance, inspect residual magnitude, and report parameter estimates with standard errors.
- **Root / nonlinear system solving (`brentq`, `root`)**:
  ```python
  from scipy.optimize import root

  sol = root(system_fn, x0, method="hybr")
  assert sol.success
  check = check_root_residual(system_fn, sol.x, tol=1e-9)
  assert check["converged"], check
  ```
- **Constrained optimization (`scipy.optimize.minimize`)**:
  Use `method="SLSQP"` (or `trust-constr` / `linprog` for LPs). Always verify `res.success`, primal feasibility of every equality/inequality constraint (e.g., `abs(sum(w) - 1.0) < 1e-9`, `w >= -1e-9`), and objective value against a sanity baseline.
- **ODE integration (`scipy.integrate.solve_ivp`)**:
  Solve with tight tolerances (`rtol=1e-9, atol=1e-12`, e.g. `RK45` or `Radau` for stiff systems) and cross-check the endpoint or energy bound with a tighter tolerance / smaller `max_step` to confirm numerical convergence.

## 3. Microgrid / Sequential Dispatch Sensitivity Analysis

When comparing baseline vs sensitivity dispatch schedules:

```python
same_dispatch = baseline_actions == sensitivity_actions
if same_dispatch:
    comparison_sentence = (
        "The sensitivity run produces the exact same dispatch action sequence as the baseline "
        f"(total cost changes from {base_cost:.2f} to {sens_cost:.2f})."
    )
else:
    changed = [
        t
        for t, (a, b) in enumerate(zip(baseline_actions, sensitivity_actions, strict=True))
        if a != b
    ]
    comparison_sentence = (
        f"The dispatch action sequence changes at step(s) {changed} "
        f"(total cost changes from {base_cost:.2f} to {sens_cost:.2f})."
    )
```

- Compare the **full validated action sequences** in Python (`==`), never just total costs.
- Equal action sequences mean the **same dispatch**, even when total cost differs.
- Reuse that **one** generated `comparison_sentence` verbatim in both the written report artifact and `SUBMIT`.
