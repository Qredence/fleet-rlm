# Fleet RLM benchmark findings

Fleet RLM’s clearest advantage is giving the model a workspace where it can inspect files, write code, and compute over more data than a single model request can hold. The December 2026 evaluations showed a clear advantage on structured, code-friendly tasks. On public OOLONG, where many rows require semantic judgment, the score advantage varied and Fleet took longer.

The Fleet arms used the frontend and FastAPI serving path. The cache comparison used FastAPI directly. The Fleet holdout stayed sealed and GEPA was skipped. The [evaluation baseline](evaluation-baseline.md) records the original product benchmark and earlier offline diagnostics. The [evaluation guide](evaluation.md) gives reproduction steps.

## What Fleet can do beyond Luna’s input window

The measured extension used 12 generated cases across three sizes, with two repeats per arm and 72 outcomes in total. The direct endpoint accepted a probe with 921,081 input tokens and rejected a probe near 929,667 for context length. The largest corpus tier was set about 15% above the accepted probe. Each arm used GPT‑6 Luna at medium effort and an 8,192-token completion cap per Luna request. Fleet and fixed chunking shared the same per-case token, request, and time ceilings.

| Corpus size | Fleet RLM | Fixed chunking + Luna | Direct Luna |
| --- | ---: | ---: | ---: |
| 250K tokens | 8/8 exact | 2/8 exact | 4/8 exact |
| 500K tokens | 8/8 exact | 4/8 exact | 4/8 exact |
| 1.059M tokens | 8/8 exact | 4/8 exact | 8/8 context-length rejections |

Both multi-call approaches passed all four join outcomes at 1.059M. Fleet’s 50 percentage point lead came from aggregation, where Fleet passed all four outcomes and fixed chunking passed none. Fixed chunking sent each chunk to Luna for record extraction and then merged the results. Fleet used Python over the workspace files to compute the answers. Its traces recorded zero delegated model queries and zero child RLM runs in this suite.

At 1.059M, Fleet’s median turn runtime was **15.5 s** and the fixed control’s median elapsed time was **47.8 s**. Fleet’s timing starts after the files are uploaded. Across eight outcomes, Fleet made **38 Luna requests and 8 auxiliary model requests**. The fixed control made **259 Luna requests**. Fleet sent about **223K cumulative Luna input tokens** versus **8.13M** for fixed chunking, including about 129K and 3.87M provider-cached input tokens, respectively. Fleet’s own model cache was disabled. Estimated Luna charges were about **$0.012 vs. $0.62**, based on reported usage and published rates. The estimates exclude Daytona and auxiliary model calls.

The result establishes reach and an advantage over this fixed workflow on the generated suite. The controlled wording and structured records made the cases amenable to code. Performance on messy documents, harder semantic judgments, and other models remains open, as does the incremental value of child RLM execution.

## What public OOLONG shows

| Frontend comparison | Fleet mean official score | Direct mean official score | Fleet / direct exact | Fleet / direct median time |
| --- | ---: | ---: | ---: | ---: |
| 1K–4K, 32 paired outcomes | 85.56% | 87.30% | 25/32 · 24/32 | 16.3 s · 4.9 s |
| 8K, 8 paired outcomes | 80.27% | 66.41% | 6/8 · 4/8 | 49.9 s · 15.8 s |
| 16K, 8 paired outcomes | 56.96% | 53.32% | 4/8 · 3/8 | 142.0 s · 19.6 s |

The short and long samples used different questions. Both comparisons used medium effort, and the long rerun verified the same explicit 8,192-token completion cap per Luna call. The short comparison used that explicit cap on direct Luna while Fleet traces showed no explicit per-call cap. Fleet received context as workspace files, while direct Luna received the same context inline. Fleet’s latency measures turn runtime and direct latency measures HTTP round trip.

Fleet’s overall lead on the long sample was **8.75 percentage points**, with most of it at 8K. At 16K, one direct response used all 8,192 completion tokens and returned an empty answer. Direct led by 0.36 points across the other seven 16K pairs. The 16K Fleet turns made 211 Luna calls, showing how much inference semantic aggregation can require.

The long sample’s gain was categorical. Fleet scored **87.50% vs. 62.50%** on categorical questions and **49.73% vs. 57.23%** on numeric questions despite more exact numeric answers (3/8 vs. 2/8). OOLONG’s partial credit for near misses can make exact counts and mean scores move in different directions. Fleet recorded zero model-cache hits, 139 delegated model queries, and zero child RLM runs across the 16 turns.

One 266-row Fleet turn detected that an intermediate step had produced only 264 labels. Fleet continued and returned 144 against a gold count of 140. An earlier trace for case 13000034 also showed how final answer scoring can hide gaps: Fleet picked the correct category with only 173 distinct rows covered out of 188. Track exact answers and official partial credit alongside missing rows, duplicate labels, and verified row coverage. Record coverage as unknown when traces cannot establish it.

## Cache effects and product implications

In the separate medium-effort FastAPI cache comparison, Fleet’s median fell from **58.3 s to 20.3 s** while the mean official score moved from **68.39% to 68.77%**. Both runs had 8/16 exact answers. The uncached run recorded zero hits across 302 Fleet model calls. The cached run recorded **163 hits across 310 calls**, including every call on repeat two. Fresh sessions can reuse model responses when the cache is enabled. Report Fleet cache hits and provider prompt caching separately when comparing inference runs.

- Use direct Luna for inputs that fit comfortably and can be answered in one pass. Direct was faster on public OOLONG and scored slightly higher on the official metric for the short sample.
- Use Fleet when the task benefits from programmatic file access, especially joins, verifiable counts, and collections beyond the direct input limit. Keep a fixed workflow as the comparison when the decomposition is already known.
- Prioritize row coverage and cost per correct answer for hard semantic aggregation. Compare Fleet with and without child RLM execution on less templated documents, under the same total budget, to measure what recursion adds.

Local run artifacts are under `.fleet-evidence/beyond-window/`, `.fleet-evidence/oolong-long-frontend-matched/`, `.fleet-evidence/oolong-expanded-frontend/`, and `.fleet-evidence/fleet-oolong-api-cached-medium/`.
