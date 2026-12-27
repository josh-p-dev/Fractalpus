---
name: jev
description: Build, lint, and optimize Jev 1.16.0 LTSafe System-One packs (noul, choice, score, box) with calibrated probabilities, multimodal images, and anti-jaggedness craft.
---

# Jev 1.16.0 LTSafe — Agent-Native System-One Skill

> **Model:** `jev-1.16.0` (LTSafe through `2028-12-16`) · **API:** `https://api.typesafe.ai/v1/systemone`
> **Pricing:** **`$0.021 / 1M` input tokens** (50% promo through **`2026-12-31 UTC`**), **`$0.042 / 1M` input tokens** standard from `2027-01-01 UTC`, **`$0` free output tokens**.
> **Context:** `64k` / `32k` default; `262k` long-context via `TypeSafe-Danger-Zone-Long-Context: true`.
> **Primitives:** `noul` · `choice` · `score` · `box` · **Modalities:** Text + Images (`280–1568 px`/side, `<= 16 MiB/file`, `<= 32 MiB` total, `TypeSafe-Danger-Zone-Images: true`).

## Progressive Disclosure — Vendored Reference Docs

MIT-licensed TypeSafe AI documentation vendored in [`docs/reference/jev/`](../../docs/reference/jev/README.md) ([`LICENSE-typesafe.txt`](../../docs/reference/jev/LICENSE-typesafe.txt)):

| Reference | When to read |
|---|---|
| [`docs/reference/jev/README.md`](../../docs/reference/jev/README.md) | 60-second Jev 1.16 cheat sheet and routing table |
| [`docs/reference/jev/api-reference.md`](../../docs/reference/jev/api-reference.md) | Endpoints, auth, Danger-Zone headers, multipart vs base64, gzip/zstd, pricing, rate limits |
| [`docs/reference/jev/primitives-and-confidence.md`](../../docs/reference/jev/primitives-and-confidence.md) | Exact `noul`/`choice`/`score`/`box` schemas, confidence math, probability vs confidence gating |
| [`docs/reference/jev/images-and-box.md`](../../docs/reference/jev/images-and-box.md) | Multimodal `assets` bindings in `state`/`instructions`/`criteria`, pixel limits, box unmapping |
| [`docs/reference/jev/patterns-and-cookbooks.md`](../../docs/reference/jev/patterns-and-cookbooks.md) | Official System-One patterns, parallel-question batching, zoom-refine, beam search |
| [`docs/reference/jev/jaggedness-and-craft.md`](../../docs/reference/jev/jaggedness-and-craft.md) | All 9 documented failure modes, prompt-gymnastics yellow flags, anti-benchmaxxing evals |
| [`docs/reference/jev/rank.md`](../../docs/reference/jev/rank.md) | Single-request visual ranking + natural-language filters + blinded controls |
| [`docs/reference/jev/vision-search-playbook.md`](../../docs/reference/jev/vision-search-playbook.md) | Images-in-Criteria `Choice`, Single-Request `Noul` fan-out, Hierarchical Tile Beam Search |
| [`docs/reference/jev/llms.txt`](../../docs/reference/jev/llms.txt) | Full upstream `docs.typesafe.ai` page index |

## Core Architecture Law: LLM Proposes · Jev Judges · Blood S0 Counts/Verifies

Jev is a **System-One perceptual/semantic classifier**, not a generative chatbot:
1. **LLM / parser / CV proposes** candidates deterministically or generatively.
2. **Jev judges** narrow, atomic questions in parallel over shared `state` (paying for `state` once) and returns RLCD-calibrated probabilities.
3. **Blood S0 / Python code counts, compares, thresholds, and verifies** all arithmetic, dates, geometry, and side effects.

## The 9 Documented Jaggedness Failure Modes (Distilled)

1. **Literal reading:** Jev answers the exact words written, not unstated intent. Specify explicit boundary cases (`what` / `not_for`) and split interpretive leaps into 2 literal questions combined in code.
2. **Math, counting & numbers:** Never ask Jev to count items/characters, do arithmetic, or compare RGB/hex proximity. **Code counts.** For semantic counts, use **single-request `Noul` fan-out** (one `noul` per item in one request) and sum `noul > threshold` in code.
3. **Date & time comparison:** Dates are read as text, not ordered quantities. Extract components with closed-set `Choice` questions; **code compares dates**.
4. **Indirection / multi-hop:** Avoid double negatives and System-2 chains. Point directly at backticked state paths and decompose into atomic System-1 steps orchestrated in code.
5. **Large irrelevant state (context rot):** Unrelated details distract even inside `64k`/`262k`. **Pre-crop and pre-filter `state` in code** before sending.
6. **Adversarial content:** `state` is not treated as hostile by default. Write explicit criteria and test adversarial/target-absent controls.
7. **Contradictory instructions & criteria:** Never invert a `Noul` so `true` means `"no"`. Always **align `true` = yes**.
8. **Choice option order bias:** Jev can lean toward options listed earlier in `criteria`. Use **cyclic `Choice` option permutation** across parallel views and average probabilities.
9. **Generation:** Jev does not generate prose or code. **LLM proposes + Jev judges + Blood S0 counts/verifies.**

## Composable CLI Advisor (`fractalpus jev-craft`)

Run the deterministic Jev 1.16.0 craft advisor from any shell or pipeline:

```bash
# Lint a Jev pack JSON for all jaggedness traps (stdin or file)
fractalpus jev-craft lint --input pack.json --json

# Generate cyclic Choice option permutations to eliminate order bias
fractalpus jev-craft permute --input choice_question.json --json

# Match canonical Jev 1.16.0 architecture patterns for a task
fractalpus jev-craft patterns --task "count defects across 20 product crops" --json

# Design a starter Jev 1.16.0 pack (OpenRouter optional; deterministic fallback)
fractalpus jev-craft design --prompt "triage PR diffs for security regressions" --json

# Estimate honest Jev 1.16.0 input cost ($0.021 promo through 2026-12-31 UTC vs $0.042 std)
fractalpus jev-craft cost --input-tokens 1000000 --json
```
