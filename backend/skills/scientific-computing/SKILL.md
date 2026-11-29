---
name: scientific-computing
description: Run statistical tests, regression, numerical optimization, or equation solving when the answer depends on inference or numerical accuracy.
---

Respect the task's dependency constraints. Use NumPy or SciPy when allowed and helpful. Check finite inputs, sample size, units and the assumptions that affect interpretation. For example, check independence before applying a two-sample Welch test.

When the task preview has all required inputs, use them directly in the solver cell. If the work fits in one cell, solve, run the requested independent checks, write and check the artifacts, and call SUBMIT with the computed results and artifact paths in that cell. Require agreement before reporting validation success. Across cells, retain and reuse the validated results, check status and paths.

For sensitivity analysis, compare the full validated action sequences in Python. Generate one comparison sentence from equality or the changed steps. Use that sentence in both the report and SUBMIT. Equal sequences mean the same dispatch, even when the cost differs.

For a root, substitute the solution into the original equation and check the residual at the problem’s scale. For inference, check the estimate, sample sizes and uncertainty using the chosen method. Report the method and relevant diagnostics, including uncertainty or convergence where applicable. Explain how invalid inputs limit the conclusion.
