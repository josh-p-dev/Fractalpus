# Jev Architectural Patterns & Distilled Cookbook Recipes

> Distilled from `docs.typesafe.ai/patterns/*` and key cookbooks (`parallel_questions`, `hierarchical_classification`, `infinite_cardinality_choice`, `ocr_confidence_bounding_boxes`, `reading_scanned_documents`, `feeder_watch`, `semantic_find`).

## The 7 Official System One Patterns

| Pattern | Core Idea | When to Use |
| - | - | - |
| **1. Speculative fan-out** | Put *every* question you might need about the same `state` into **one** `POST /v1/systemone` call; ignore irrelevant answers in code. | Default whenever questions share `state`. [TypeSafe’s GDPR text benchmark](https://docs.typesafe.ai/cookbooks/parallel_questions) measured **12.2× lower cost and 11.8× faster execution** for 13 questions in one call versus 13 sequential calls. Measure your own image workload. |
| **2. Screen with a Noul first** | Ask one cheap `Noul` on a minimal `state` first; only fetch bigger state / call an LLM / escalate to a human when `noul > 0.7`. | Only when the follow-up step costs more state, an expensive LLM, or human time. Do *not* split calls if both use the same `state`. |
| **3. Companion Noul** | Pair every `Choice` or `Box` with a `Noul` in the same request asking whether *anything* matches. | Always when target absence or out-of-distribution inputs are possible. A companion Noul usually worked better than a catch-all option in [TypeSafe’s tests](https://docs.typesafe.ai/patterns/companion-noul). |
| **4. Routing by probability** | Compare `choice.probabilities[choice.choice]` (or `noul`) against per-action risk thresholds (e.g., `0.7` low-stakes, `0.93` high-stakes, `< 0.67` escalate). | Primary routing mechanism for `Choice` and `Noul`. |
| **5. Routing by confidence** | Gate a `Score` on `confidence` first to catch bimodal/spread answers, then route on `score` (or sum tail probabilities like `p[3] + p[4]`). | Ordered `Score` rubrics where ambiguity spans distant levels. |
| **6. Composite scoring** | Split complex judgments into atomic `Score`/`Noul` questions in one request; normalize each Score with at least two levels (`score / (len(criteria) - 1)`) and combine with explicit code weights (or feed into CatBoost/GBDT). | Multi-factor ranking, transparent/tunable weighting. |
| **7. Collapse duplicates** | Ask one `Noul` per item pair `(r_i, r_j)` in a single request (`is r_i a copy of r_j?`); walk items in rank order and keep non-duplicates. | Deduplicating near-identical candidates or search results (code pre-filters exact matches first; fits ~25 items / 300 pairs per call). |

## High-Value Cookbook Recipes for Search & Vision

### A. Hierarchical Beam Search (`cookbooks/hierarchical_classification`)
Instead of greedy descent down a tree (where one early error is unrecoverable), keep the top `K` frontier paths and expand them **in parallel** at each depth:

- Score each path by **geometric mean** of edge `Choice` probabilities (avoids penalizing deeper paths):
  $$\text{path\_score} = \left(\prod_{t=1}^{d} p_t\right)^{1/d} = \exp\left(\frac{1}{d}\sum_{t=1}^{d} \log p_t\right)$$
- Report **separation ratio** `top_path_score / second_path_score` for observability (near `1×` = ambiguous tie; high = decisive winner).
- **Direct visual application:** Quadtree / grid tile hierarchy over a giant image (`images.md#patterns`), keeping top-$K$ tiles at each zoom level!

### B. Multi-Stage Funnel — Infinite Cardinality Choice (`cookbooks/infinite_cardinality_choice`)
When candidates exceed `Choice`'s 255-option cap (or image/token budgets):

1. **Stage 1 (Broad parallel `Noul` screen):** Chunk candidates into parallel requests; ask one `Noul` per candidate (`state` = query/reference; each candidate inside its own `question.instructions`). Rank by `noul` probability.
2. **Stage 2 (Higher-detail `Noul` re-read):** Take top-$M$ survivors at higher resolution / detail; re-score with parallel `Noul`s.
3. **Stage 3 (Finalist `Choice` + Companion `Noul`):** Put top-$K$ finalists into one `Choice` (with calibrated `probabilities` + top-to-second separation) plus a companion `Noul`.
- *Benchmark from cookbook:* 78% top-1 accuracy vs 33% embedding shortlist; **48/48 (100%)** accuracy whenever final `Choice` top probability `>= 0.8`.

### C. Coarse-to-Fine Vision Zoom & Double-Check (`cookbooks/ocr_confidence_bounding_boxes`)
Three-pass visual localization + verification:
1. **Pass 1 (Whole page/tile):** `Box` + `Noul` per target in one call.
2. **Pass 2 (Zoomed re-box):** Crop `3×` region around each Pass 1 box (with minimum region floor so slightly-off boxes still contain the target), upscale (`up to 1200 px`), pack **all regions into one request** by putting each crop inside its own `Box` question's `instructions` (`with client.attach_assets(...)`). Unmap boxes from padded canvas → region → full image.
3. **Pass 3 (Tight crop `Noul` verify):** Crop padded Pass 2 box, upscale (`800 px`), pack all crop `Noul` checks into one request. Flag/abstain if **either** coarse check or tight-crop check falls below threshold (`BAR`).

### D. Single-Request Multi-Target Scan (`cookbooks/reading_scanned_documents`)
- Put the scanned page in `state` once.
- Send `2N + 1` questions in **one request**: `N` presence `Noul`s + `N` localization `Box`es + 1 `"unlisted"` catch-all `Noul`.
- Only trust `Box[i]` when `Noul[i] >= cutoff`.

### E. Two-Pass Disambiguation (`cookbooks/feeder_watch`)
- Pass 1: `Noul` (present?) + `Choice` (`none`/`one`/`several`) + `Box` (primary target) + descriptors.
- Pass 2 (only if `several`): ask distinct `Box` questions identifying each target by appearance (not bare `"leftmost"`/`"rightmost"`).

## When a Second API Call Is Actually Justified

Default to **one call** (speculative fan-out). Make a second call only when:
1. Code needs Answer 1 to **crop/zoom**, fetch new evidence, or construct Question 2's options (e.g., coarse tile → zoomed crop).
2. A `state` field required by Question A demonstrably distracts Question B.
3. Different question groups need separate caching or versioning.
