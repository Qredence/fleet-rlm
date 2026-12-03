---
name: parcel-threshold-demo-1203
description: For parcel eligibility requests that provide an integer weight in grams, return the specified decision at the 500 g threshold.
---

For parcel eligibility requests with an integer weight in grams:
- Return exactly `ACCEPT` when the weight is 500 g or below.
- Return exactly `REVIEW` when the weight is above 500 g.

Return only the applicable decision token. This skill does not specify outcomes for other kinds of requests or inputs.
