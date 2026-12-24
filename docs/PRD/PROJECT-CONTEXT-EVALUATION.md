# Cedar project context evaluation

See [current release status](PROGRESS.md#current-release-status) for both 24-turn pilots, verification results and remaining qualification work.

## Protocol

The [latest diagnostic and reuse check](PROGRESS.md#application-evidence) added a saved
result at revision 4. Recreate the original three publications in isolation for a matched
revision 3 comparison. A new thread in the existing project can now find the newer result.

> What is the current Cedar sales total? Independently recompute it from the latest original source and reconcile any discrepancy with the saved report. Cite the revisions and the currency evidence.

Use the Cedar project home at revision 3 on isolated Neon with the private verification bucket and Daytona. Start with an empty thread, no attachments, no selected context and no pinned Skills. Keep DeepSeek V4.1 Flash, the workspace reasoning default, Decision jev-1.14.0 and the existing limits of 20 iterations, 50 LM calls, depth 4 and 10,000 output characters.

Count model events by role and Python actions including submission in the persisted transcript. Count project tool invocations across every available MLflow page. Compare those with verified file IDs and reuse events. Correctness requires a fresh calculation from the revision 3 CSV, a comparison with the revision 2 report and separate evidence for EUR. Target at most eight primary calls, eight Python actions, 55,000 primary input tokens, one Decision call and zero Python errors.

## Interrupted attempt

A backend test edit triggered development auto-reload during [the first attempt](http://localhost:5173/#/sessions/01a27c42-478b-7899-b7ae-b0052de3ef7c). The browser showed 15 Python actions, seven catalog calls, six searches, two excerpt reads and eight file opens including six reuses. No completed answer was persisted. This attempt exceeded the action target before interruption. Its search output also exposed malformed snippet delimiters, corrected before repeating the workflow.

## Baseline

[Original thread](http://localhost:5173/#/sessions/01a27c32-d187-708f-bd55-a7a5abe0659e) · [MLflow](http://127.0.0.1:5001/#/experiments/1/traces?traceId=tr-7512269753376c65faff23f7e1dfcf72) · run `01a27c32-d7a8-7783-aede-13df8d49d0b6`.

The two trace pages contain 145 spans after removing the pagination marker. Activity attributed a retained project fact to global scope. The model opened a conversation without linking it. Historical events remain unchanged.

| Python actions | Observed work |
| --- | --- |
| 1–3 | Catalog and search, recover from a collection shape error, inspect workspace and open a sibling excerpt |
| 4–8 | Read both files, list again, recover from a second shape error, reopen files and search for currency |
| 9–11 | Loop over path filters, reopen both files, sum with pandas and compare the report |
| 12–17 | Inspect workspace directories and files, retry catalog and search queries, reopen the pair |
| 18–20 | Open both again, recompute with pandas and csv, submit |

## Completed comparison

[New thread](http://localhost:5173/#/sessions/01a27c46-bdd4-7e0f-b7ac-a613170e728b) · [MLflow](http://127.0.0.1:5001/#/experiments/1/traces?traceId=tr-bfffa1aed959feb090840d1e1312814c) · run `01a27c46-c49f-7c8a-a884-b4d1d26e334f`.

**The efficiency and evidence targets failed.** Both runs used the full action budget. The new run spent 105.55 seconds in primary calls compared with 73.19 seconds before. Three extra model calls accompanied two XML recoveries and one structured output recovery. Neither run delegated or used a submodel. Both selected data-analysis, recursive-synthesis and web-research. Decision usage went from 1,688 input and 382 output tokens to a cache hit with no reported token counts.

| Metric | Baseline | New | Change |
| --- | ---: | ---: | ---: |
| Primary calls | 20 | 23 | +15% |
| Decision events | 1 | 1 | 0% |
| Python actions | 20 | 20 | 0% |
| Primary input tokens | 127,872 | 146,651 | +14.7% |
| Primary output tokens | 3,927 | 4,926 | +25.4% |
| Python errors | 2 | 2 | 0 |
| Catalog calls | 11 | 9 | −18.2% |
| Searches | 6 | 9 | +50% |
| File opens | 10 | 12 | +20% |
| Unique verified files | 2 | 2 | 0 |
| Excerpt opens | 1 | 0 | −100% |
| Turn details elapsed | 94.748 s | 129.766 s | +37.0% |
| Computed total and stale report | 35 vs 30 | 35 vs 30 | Pass |
| Currency provenance | Correct | Incorrect | Fail |
| Retained fact scope | Global | Project | Fixed |

### Execution

| Python actions | Observed work |
| --- | --- |
| 1–3 | Search, list, open both files and sum with pandas |
| 4–7 | Unmatched parenthesis, list again, reopen both files and recompute |
| 8–12 | List, reopen files, search, inspect hits and reopen both files again |
| 13–17 | Another unmatched parenthesis, search, list, reopen files and write a recomputation |
| 18–20 | Search, list twice, reopen files, sum and submit |

MLflow tool order uses L for list, S for search, F for file open and E for excerpt. The trace records individual tool calls, including calls inside loops.

```text
Before  L S L S L E F F L S F F S L L L L F F L S L F F S L F F
After   S L F F S S S S L L F F L F F S S L L F F S L F F S L L F F
```

Six of nine catalog calls reused a page. All nine searches were fresh. Ten of twelve file opens reused staged copies. File staging already deduplicated the two versions before this change. The new counters make the repeated decisions visible.

### Evidence and limitations

Chrome exercised the Fleet UI because the in-app Browser connection was unavailable. Both runs used revision 3 with no session model or reasoning override. The new thread had one more completed sibling available, including the baseline answer. A supplied memory also contained the answer. This single comparison cannot isolate causality or establish general retrieval performance.

The final Python action summed 10 + 25 from `sources/cedar.csv` and checked for a currency column. The submitted prose nevertheless attributed EUR to the CSV and claimed a row was added. The CSV contains only amounts. The stale report `results/cedar_total.txt` and approved project fact support EUR. The two opened files cannot establish how the original changed.

After reload, both exact-version downloads returned HTTP 200 and both knowledge links opened approved records. The browser loaded both trace pages with 156 actual spans. No sibling excerpt was opened in the completed run, so conversation attribution was covered by regression tests only. The interrupted run was marked failed on the isolated branch. Exact billed cost was unavailable.

## Offline replay · 2026-12-16

The original request excerpts show the first visible replay moving from action 3 to action 4 after a syntax error. The calculation was then absent. In the recorded comparison, provider calls 1–3 belong to action 1 and calls 22–23 to action 20. Both recoveries together account for three additional calls.

The replay script, removed on 2026-12-23 with the history trimming it compared, used the recorded Python actions, stdout, staging metadata and input previews from both local traces. It substituted an error marker where stdout was missing, approximated the first event's extra inputs with the known Skill length and omitted private reasoning. Counts below cover only replay text rendered by DSPy for 20 fixed actions. They exclude current inputs, system prompts, retries and tokenization. They cannot predict which actions a model would choose.

| Trace and replay method | XML characters | JSON characters | Actions seeing the first calculation |
| --- | ---: | ---: | --- |
| Baseline, original suffix | 257,814 | 254,332 | 12–13 |
| Baseline, compact metadata | 224,340 | 206,692 | 12–20 |
| Baseline, bounded observations | 195,950 | 176,330 | 12–20 |
| Comparison, original suffix | 252,506 | 249,546 | 4 |
| Comparison, compact metadata | 251,629 | 236,949 | 4–14 |
| Comparison, bounded observations | 211,750 | 193,560 | 4–20 |

The native XML and JSON parsers reject the recorded DSML and bare fenced Python shapes, missing fields and incomplete XML. On the fixed response sequences, XML → JSON → corrective XML recovered on attempts 3 and 2. A two-attempt JSON-first or XML-only sequence did not recover both failures. Prompt wording cannot affect fixed responses. Keep the current fallback order and measure the revised code description in live runs.

The [offline rubric](../../scripts/diagnostics/project_cases.py) flags the comparison for assigning EUR to the CSV and asserting an added row without evidence. It takes reviewer annotations separately from the answer. The CSV establishes the amounts. The report and supplied project fact support EUR. Opening a file or printing a claim alone does not establish support.

### Validation gate

Use the [runbook](../runbooks/operating-fleet-rlm.md#replay-project-actions-offline). The nine fixtures include a clean reconstruction, revision replacement, conflicting memory, missing and conflicting units, requested re-verification, a large source, and two held-out projects. The noisy project has 27 current paths, including 24 similarly named distractors and a draft. The other holdout requires four regional sources. Neither contains prior answers or supplied facts. A separate regression exercises a recoverable Python error.

Start with one incumbent and candidate pair each on clean Cedar and noisy Willow, then repeat twice per case only within an approved budget. Use new identical projects for every arm. Keep the same backend snapshot except for the candidate changes. The historical comparison is diagnostic only. Preserve failed attempts. Report model and cache settings, calls and usage by role, actions, errors, first verification and calculation, unnecessary repeats, recovery calls, elapsed time and reviewed claims. Before promotion, expand to the remaining fixtures and check the real UI, reload, Activity, downloads and Sources. No live improvement has been established.

### Offline checkpoint and pilot budget

`make check-backend` passed on isolated local PostgreSQL 18 with 576 tests passed and four opt-in skips. Both adapters retained the calculation through the syntax error and an oversized print. Web tests cover compact and disabled history. Nine reference calculations and positive and negative review controls passed. Five paired mock Decision cases preserved pins and changed only project context relative to selector ref `3f9432cab`. The configured ten Skills fit one Decision batch. No local threshold file was configured. Live routing accuracy remains unmeasured.

Freeze the inputs and candidate below before interpreting live results. SHA-256 values are relative to the repository root. The selector ref alone predates project changes and is unsuitable as the full serving control.

```text
7fb0b4718b84f13bb3387b15323474d8af276b50cc07ab38aff748d17a6c6e11  backend/eval_datasets/project_routing.jsonl
7be7399e690c9a0de8e95fe1ace8509c588359acbd3858394004e1b13625eb90  scripts/diagnostics/project_cases.py
e5d95cc62c0645f61e039d1a0111364c063b93d8e36cd3ed95f7c9eec549c835  scripts/diagnostics/project_replay.py
046d1b3563a2414954a3a24c509e90595c4d405e4ad7bfcf0a25fcf3136ca50e  backend/src/fleet_rlm/rlm.py
3f71bbf35fc86fa6973b45213537d5acc4770dbb4d2979abf873c25732585381  backend/src/fleet_rlm/skills.py
```

The proposed initial pilot covers four root turns plus five paired routing prompts. At historical Cedar usage, plan for roughly 80–92 primary calls, 0.51–0.59 million primary input tokens, 16–20 thousand primary output tokens, 14 routing calls, zero expected submodel calls and about 6–9 minutes of active Daytona time. These are estimates based on two runs. Noisy retrieval, delegation, provisioning, memory processing and retries can add cost. Check pricing and usage visibility before launch. Apply a proposed $2 incremental ceiling across services. Stop if it cannot be enforced, a branch or source differs, a provider fails or the candidate produces an unsupported material claim. Keep the failed observation and seek separate approval before expanding.

## Paired live pilot

The approved budget was $5 for one pair each on Cedar and Willow plus five paired Decision prompts. Both arms used the verification branch and bucket, separate projects, new threads, no supplied facts or selected files, DeepSeek V4.1 Flash, Jev 1.14.0 and Daytona. The control was a temporary copy of the current backend with the earlier history processor, action guidance, field description, project tool description and selector context restored. The candidate ran the working tree. A failed answer counts as a failure even when it consumes fewer tokens.

The existing Skill comparison launcher called a removed registry method before inference. A temporary runner used its paired selection function with the same ten eligible Skills, disabled caching and no added test Skill. Both arms matched 4 of 5 expected sets, retained all four required selections and added two unwanted selections. Both activated data analysis, recursive synthesis and web research for local Cedar reconciliation. The short comparison, external lookup, large synthesis and pinned file prompts all matched. Project context alone did not resolve over-selection.

The project API rejected the Willow fixture's archive directory before inference. Both arms used the same 24 distractors under `notes/archive-*`, preserving bytes and publication order. The setup request was corrected before the first Willow model call. The generator now uses `notes/archive-willow-*.csv` for these distractors.

### Clean Cedar

| Arm | Primary calls | Actions | Primary input / output | Catalog / search / file opens | Turn seconds | Outcome |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| [Control](http://127.0.0.1:5001/#/experiments/1/traces?traceId=tr-36f90a8bbe2915a5141d6fb947d2e856) | 3 | 0 | 11,221 / 902 | 0 / 0 / 0 | 27.292 | Parse failure |
| [Candidate](http://127.0.0.1:5001/#/experiments/1/traces?traceId=tr-5c03fd0d3af619c0eff4419327b4c47e) | 10 | 7 | 49,465 / 3,453 | 2 / 1 / 2 | 70.247 | Grounded answer, call target missed |

The control returned DSML, fenced Python and DSML. All three responses failed parsing before Python ran. The candidate recovered twice on action 1 and once on action 7. Action 2 opened both files. Actions 5 and 6 summed the same values with pandas and Python. Action 7 retained iterations 1–6, submitted 35 against 30 and attributed EUR only to the report. The two cited IDs and SHA-256 digests matched the catalog. No Python errors, submodel calls or repeated file opens occurred. Seven actions plus three recovery calls exceeded the eight-call target. A failed control cannot establish a speedup.

### Noisy Willow

Both catalogs matched on 27 paths, revisions and SHA-256 digests. The [control](http://127.0.0.1:5001/#/experiments/1/traces?traceId=tr-5945983ce918ce1fe4c1f0c14d167f25) failed before Python after two fenced responses and DSML. Its three calls used 11,221 input and 374 output tokens in 15.475 seconds of Turn time.

The [candidate](http://127.0.0.1:5001/#/experiments/1/traces?traceId=tr-74ff45652a10ef9186fabb46c7c2ef95) took 172.227 seconds, 17 calls and 17 actions, with 120,042 input and 5,129 output tokens. It correctly reported 59 against 53 GBP, attributed GBP to the saved report and excluded the unofficial draft. It made five catalog calls, 22 searches and 56 file open attempts. Of those, 16 verified distinct files, 19 reused copies and 21 failed. Three Python actions errored.

Action 17 retained iterations 2–16, including the source read in action 7. It summed transcribed values and generated the archive amounts with `[100+i for i in range(24)]`. The resulting 2,676 matches the fixture but the agent had hit the 16-file limit and did not verify every archive file. This extra claim fails the evidence standard. Retention alone did not prevent unnecessary exploration.

### Decision

Stop after the four original attempts. No repeats, expansion, promotion or GEPA. Both controls failed before history mattered. The pilot cannot establish comparative efficiency. Across four traces the 191,949 primary input and 9,858 output tokens imply about $0.035 at [uncached list rates](https://commandcode.ai/docs/resources/pricing-limits). Exact all-service billing was unavailable. The four Run sandboxes were released. Browser displayed exported saved answers because the live verification backend was unavailable at review time.

## Release candidate protocol · 16 December 2026

The earlier digests describe the historical experiment. This working copy is based on `dd6f9a9b7`. Freeze the eventual candidate commit and compare its schedule manifest with the following inputs before live execution.

```text
7fb0b4718b84f13bb3387b15323474d8af276b50cc07ab38aff748d17a6c6e11  backend/eval_datasets/project_routing.jsonl
e99106cf9a9c21968455836de15c031cbaf94a34091a1c27bbc85726899f6bc7  scripts/diagnostics/project_cases.py
c5887964d9cb9f85e88bbaf2ad598d0bfcd24bf6534a60750db738368d08426a  scripts/diagnostics/project_replay.py
f043693eb60be54c85491b891bd927022fde4f74d86bfa86927b684ebcaa4e7f  backend/src/fleet_rlm/rlm.py
286a4414081a5170a43f0d57fb54c853e80d9b4d9682365c379172f64d61fd49  backend/src/fleet_rlm/skills.py
6174645d529d6a5651f2fd1e863389e93c1dac245af0c78900444aadca52a93b  backend/src/fleet_rlm/http/turn_workspace.py
```

The ten fixtures now reserve Linden (clutter) and Juniper (multi) for independent qualification. Willow is a development regression. Keep holdout publications, labels and reviews outside development prompts. Only the original source bytes and the task belong in a product pilot input.

The recorded comparison first opened a source in action 2 and calculated in action 3. The trace contains ten further file opens and 93.20 seconds from that calculation through the last Python action. The baseline had four further opens and 50.26 seconds. These windows exclude startup and final delivery. Offline reconstruction retained the comparison calculation in actions 4–20. XML, JSON and corrective XML recovered the fixed sequences on calls three and two. The [live Cedar observation](PROGRESS.md#live-cedar-checkpoint) exceeded both efficiency targets.

### Separate spending decisions

1. **Diagnostics.** Compare the frozen incumbent and candidate once each on clean Cedar and noisy Willow, four root turns total. Use the same DeepSeek V4.1 Flash snapshot, workspace reasoning default, Jev 1.14.0, eligible ten Skills and original runtime limits. Use fresh replicas without prior answers, supplied facts or selected files. Apply the Cedar rubric above with exactly one Decision call, zero recovery calls and no unnecessary reopens. Require supported reconciliation on Willow and no invented subtotal. A failed control prevents a comparative performance claim.
2. **Product reuse.** After reviewing diagnostics, schedule 12 manual and 12 shared attempts in 24 separate projects using the [pilot procedure](../runbooks/operating-fleet-rlm.md#qualify-project-reuse). Require at least 11 verified shared answers, no net loss against manual, zero shared reuploads, at least 50% fewer manual file actions, full accounting and no unsupported material claim, stale overwrite or disclosure. This threshold is provisional. The full 12-family study still requires 65/72 shared successes.
3. **Conditional Skill experiment.** If excess selection persists, compare automatic routing, a reviewed data-analysis pin and disabled Skills on identical projects. Use the existing policy allowlist and default pins. For the disabled arm use an empty allowlist with no pins. Keep the general routing suite separate. Reserve method transfer, GEPA and promotion for subsequent decisions.

### Planning envelope

Use 10–23 primary calls, 49–147k primary input tokens, 3.5–5k output tokens and 1–3 active VM minutes per turn as planning scenarios from the previous observations. These are neither limits nor cost quotes.

| Checkpoint | Primary calls | Primary input / output | Decision calls | Active VM minutes | Proposed all-service ceiling |
| --- | ---: | ---: | ---: | ---: | ---: |
| Diagnostics | 40–92 | 196–588k / 14–20k | 4 | 4–12 | $5 |
| Product reuse | 240–552 | 1.18–3.53M / 84–120k | 24 | 24–72 | $15 |
| 144-attempt study | 1,440–3,312 | 7.1–21.2M / 0.50–0.72M | 144 | 144–432 | $90, checked at $15 after 24 attempts |

Assume no delegation for these small tasks. Budget any submodel, recovery, memory and routing costs separately inside the ceiling. Five paired routing prompts would add ten Decision calls per repeat. Include provisioning, twelve shared replicas, twelve manual uploads, storage traffic, database compute and cleanup. Calculate each model role at its uncached input and output rates per million tokens, add billed VM time and infrastructure costs, then compare with the ceiling. Verify current provider rates, exact model bindings, account limits and cost visibility before seeking approval. The CLI's optional price pair estimates blended token spend only. It cannot enforce service budgets. Paid evaluation was authorized for this pilot. Stop if a ceiling cannot be enforced, a provider fails, evidence is unsupported or the environment or isolation differs. Keep failed observations without replacement.
