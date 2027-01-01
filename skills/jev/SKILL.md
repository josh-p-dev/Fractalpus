---
name: jev
description: Build, lint, and optimize Jev 1.16.0 LTSafe System-One packs (noul, choice. Score, box) with calibrated probabilities, multimodal images, and anti-jaggedness craft. (Fractalpus)
autonomic_hooks: ["pre_dispatch", "decision_gate", "post_tool_use"]
produces: ["TruthCheckReceiptV1"]
consumes: ["IntentGapBundleV1", "TrialBriefV1"]
triggers: ["jev", "system-one", "calibrated-gate", "decision-boundary"]
cli_verb: "fractalpus jev"
disable-slash-command: true
---

# `[jev](slashCommand;jev)` — Agent-Native Jev 1.16.0 LTSafe System-One Mastery

## Delegate-By-Level (Fractalpus-Native)
- **When invoked at `L0`:** Ask any needed user questions first, then delegate multi-step execution, healing, auditing, or editing to `@cos-*` / `L1` (`fractalpus bus launch-one --level L1 --role <role>`) or invoke **ONE** `$0` SmartScript (`fractalpus smartscripts run <name>`). Never run manual doctor, branch, scan, or source-edit commands directly at `L0`.

> **Model:** `jev-1.16.0` (LTSafe through `2028-12-16`) · **Hosted API:** `<JEV_API_BASE>/v1/systemone` (`JEV_API_BASE` from `fractalpus.config.json`; paid hosted HTTPS service — **never** local, in-process, or `$0` execution)
> **Pricing:** **`$0.021 / 1M` input tokens** (50% promo through **`2026-12-31 UTC`**), **`$0.042 / 1M` input tokens** standard from `2027-01-01 UTC`, **`$0` free output tokens**.
> **Context:** `64k` / `32k` default; `262k` long-context via `TypeSafe-Danger-Zone-Long-Context: true`.
> **Primitives:** `noul` · `choice` · `score` · `box` · **Modalities:** Text + Images (`280–1568 px`/side, `<= 16 MiB/file`, `<= 32 MiB` total, `TypeSafe-Danger-Zone-Images: true`).

## 1. Progressive Disclosure — Vendored Reference Docs
MIT-licensed TypeSafe AI documentation vendored in [`docs/reference/jev/`](../../docs/reference/jev/README.md) ([`LICENSE-typesafe.txt`](../../docs/reference/jev/LICENSE-typesafe.txt)):

| Reference | When to read |
| :--- | :--- |
| [`docs/reference/jev/README.md`](../../docs/reference/jev/README.md) | 60-second Jev 1.16 cheat sheet and routing table |
| [`docs/reference/jev/api-reference.md`](../../docs/reference/jev/api-reference.md) | Endpoints, auth, Danger-Zone headers, multipart vs base64, gzip/zstd, pricing, rate limits |
| [`docs/reference/jev/primitives-and-confidence.md`](../../docs/reference/jev/primitives-and-confidence.md) | Exact `noul`/`choice`/`score`/`box` schemas, confidence math, probability vs confidence gating |
| [`docs/reference/jev/images-and-box.md`](../../docs/reference/jev/images-and-box.md) | Multimodal `assets` bindings in `state`/`instructions`/`criteria`, pixel limits, box unmapping |
| [`docs/reference/jev/patterns-and-cookbooks.md`](../../docs/reference/jev/patterns-and-cookbooks.md) | Official System-One patterns, parallel-question batching, zoom-refine, beam search |
| [`docs/reference/jev/jaggedness-and-craft.md`](../../docs/reference/jev/jaggedness-and-craft.md) | All 9 documented failure modes, prompt-gymnastics yellow flags, anti-benchmaxxing evals |
| [`docs/reference/jev/rank.md`](../../docs/reference/jev/rank.md) | Single-request visual ranking + natural-language filters + blinded controls |
| [`docs/reference/jev/vision-search-playbook.md`](../../docs/reference/jev/vision-search-playbook.md) | Images-in-Criteria `Choice`, Single-Request `Noul` fan-out, Hierarchical Tile Beam Search |
| [`docs/reference/jev/llms.txt`](../../docs/reference/jev/llms.txt) | Full upstream `docs.typesafe.ai` page index |

## 2. Rev 82 Autonomic Brain & Core Law: LLM Proposes · Jev Judges · Blood S0 Counts/Verifies
- **Rev 82 Autonomic Triggering (Zero Babysitting):** Hosted `jev-1.16.0` S1 gates fire autonomously at runtime/wave/tool boundaries (hooks, routing, PR triage, visual QA, 7-Noul sandbag inquisition, and `SS-09..SS-11` CI audits) paired with **Blood S0** pre-filtering/counting and **`$0.02/1M` DeepSeek `:floor` S2** proposals/escalations — never waiting on a shelf for a human `[jev](slashCommand;jev)` command.
1. **LLM / parser / CV proposes** candidates deterministically or via uncapped embedded OpenRouter `:floor` S2 (`fractalpus intel` / `HyperSquadRunner`).
2. **Hosted `jev-1.16.0` judges** narrow, atomic questions batched in parallel over shared `state` (paying for `state` once) and returns RLCD-calibrated probabilities.
3. **Blood S0 / Python code counts, thresholds, permutes, and verifies** all arithmetic, dates, geometry, and side effects.

### Exact Wire & Adapter Contract (Zero HTTP-422 Drift!)
- **`noul`:** Positive phrasing (`true` = yes), concrete `false` situation (never `"not true"`), no separate `confidence` field (`abs(2 * p - 1)` if needed).
- **`choice` (CRITICAL):** **REQUIRES a non-empty `criteria` mapping** (`1 <= len(criteria) <= 255`, descriptive semantic option keys — NEVER omit `criteria` or pass bare `A`/`B` positional labels!) and returns a **singular `decision.answer`** object (`{"type": "choice", "choice": "<key>", "confidence": ..., "probabilities": {...}}`). Always pair with a companion `noul` when target may be absent, and cyclically permute option order (`fractalpus jev-craft permute`) to kill option-order bias.
- **`score`:** `1–10` ordered, independently interpretable concrete levels (no `"worse than previous"`); inspect full `probabilities` distribution, not just expected value.
- **`box`:** Takes **no `criteria`**; always pair with a companion `noul` in the same request.

## 3. Mandatory 3-Outcome (`act`/`escalate`/`hold`) Gates & `SS-09..SS-11` Testing
- **BAN Blind `0.5` Binary Cutoffs:** Every consequential Jev gate MUST emit **3 calibrated outcomes**:
  - **`act`** (high calibrated certainty, e.g. `ConformalGate` `p >= 0.80`): execute autonomous action.
  - **`escalate`** (uncertain band, e.g. `0.40 < p < 0.80`): escalate to embedded OpenRouter `:floor` S2, frontier agent, or human.
  - **`hold`** (low calibrated certainty, e.g. `p <= 0.40`): block/reject safely.
- **Perturbation Testing (`SS-09..SS-11`) Is Mandatory:** Before shipping any Jev pack or intelligent gate, run:
  ```bash
  fractalpus perturbation audit --input pack.json --json
  fractalpus perturbation audit --repo . --json
  fractalpus perturbation scoreboard --repo . --format markdown
  ```
  - **`SS-09` (Polarity Flip):** Inverting ground-truth evidence must flip calibrated probabilities (catches cosmetic pass-throughs and ignored `state`).
  - **`SS-10` (Cyclic Choice Permutation):** Rotating `choice` `criteria` order must stay within probability drift tolerance.
  - **`SS-11` (Non-Degenerate 3-Outcome + SS-31 Credit):** All three bands (`act` / `escalate` / `hold`) must be genuinely reachable and earn evidence-backed effectiveness credit.

## 4. Live-Auto Default, Honest Hosted Receipts & Vision Provenance (Bucket-A)
- **Live-Auto by Default (Zero Offline Cosplay!):** Whenever configured (`[setup-keys](slashCommand;setup-keys)` / `JEV_API_KEY`), invoke hosted `jev-1.16.0` live automatically. **NEVER** silently substitute a deterministic fallback or mock stub and label it `jev_system1` or `live_verified`. If keys or network are unavailable, explicitly tag `deterministic_fallback` / degraded.
- **Tamper-Evident Receipt Ledger (`.ops/jev_receipts.jsonl`):** Every live call appends a hash-chained receipt (`answered_model`, `call_id`, `input_tokens`, `latency_ms`, `cost_provenance: "hosted_api_receipt"`), verified via `fractalpus.jev_receipts.verify_receipt_chain` and `fractalpus capabilities --verify-live`.
- **Vision Provenance & Privacy Compliance:** Every multimodal vision call enforces `validate_capture_provenance` (`repo_static_asset` vs private desktop/browser capture) and `mask_sensitive_image_rects` before egress. Real captures stay strictly private under `.ops/captures/` (excluded from git; never committed or published).

## 5. The 9 Documented Jaggedness Failure Modes (Distilled)
1. **Literal reading:** Write explicit `what` / `not_for` boundaries; split interpretive leaps into 2 literal questions combined in code.
2. **Math, counting & numbers:** **Code counts.** For semantic counts, use single-request `noul` fan-out and sum `noul > threshold` in code.
3. **Date & time comparison:** Extract components with closed-set `choice`; **code compares dates**.
4. **Indirection / multi-hop:** No double negatives or S2 chains; reference backticked `state` paths directly.
5. **Large irrelevant `state` (context rot):** Pre-crop and pre-filter `state` in code before sending.
6. **Adversarial content:** Write explicit criteria and test target-absent/adversarial controls.
7. **Contradictory instructions & criteria:** Never invert a `noul` so `true` means `"no"`; always align `true` = yes.
8. **Choice option order bias:** Use cyclic `choice` permutation (`fractalpus jev-craft permute`) and average probabilities.
9. **Generation:** Jev never generates prose or code — **LLM proposes + Jev judges + Blood S0 counts/verifies**.

## 6. Composable CLI & Cross-Organism Wiring
```bash
# Lint pack JSON for all 9 jaggedness traps
fractalpus jev-craft lint --input pack.json --json

# Generate cyclic Choice option permutations to eliminate order bias
fractalpus jev-craft permute --input choice_question.json --json

# Recommend canonical Jev 1.16.0 patterns or design a starter pack
fractalpus jev-craft patterns --task "count defects across 20 product crops" --json
fractalpus jev-craft design --prompt "triage PR diffs for security regressions" --json

# Estimate honest hosted input cost ($0.021 promo through 2026-12-31 UTC vs $0.042 std; output=$0)
fractalpus jev-craft cost --input-tokens 1000000 --json

# Empirical calibration loop: lint, cyclic Choice permutation stability, SS-09..SS-11 sensitivity, Brier/F1/SS-31 threshold tuning
fractalpus jev-craft tune --pack pack.json --outcomes outcomes.json --perturbations perturbations.json --json

# Instant atomic N-1 rollback from the versioned tuning receipt
fractalpus jev-craft rollback --node my_node --json

# Audit SS-09..SS-11 perturbation compliance & render 1-Page Legible Net Scoreboard
fractalpus perturbation audit --input pack.json --json
fractalpus perturbation scoreboard --repo . --format markdown

# Self-optimize rubrics from observed outcomes & compile negative-ledger antibodies
fractalpus rubric-antibodies --help
```

## 7. Empirical Calibration & Instant N-1 Rollback (`jev-craft tune` / `rollback`)
Use the empirical tuning loop whenever labeled outcomes accumulate for a Jev `1.16.0` decision node:
- **`fractalpus jev-craft tune`** runs four gates in order and writes a secret-scrubbed, SHA-256 hash-chained receipt under `.ops/jev_tuning/<node_id>.receipt.json` (git-excluded via `.git/info/exclude`):
  1. **Jaggedness Lint:** validates pack hygiene against all 9 failure modes.
  2. **Cyclic `Choice` Permutation Stability:** rotates `choice` `criteria` order to detect order bias (`order_bias_detected` / `stable`).
  3. **`SS-09..SS-11` Perturbation Sensitivity:** fail-closed check requiring distinct `PASS` / `FAIL` / `CANNOT_TELL` variants (live evaluator or pre-recorded observations) to flip downstream behavior.
  4. **Brier / F1 / SS-31 Threshold Calibration:** sweeps candidate thresholds optimizing utility (`f1 - 0.15 * missed_prevented_failures`) alongside Brier score, precision, and recall. Pass `--no-promote` to evaluate without promoting.
- **`fractalpus jev-craft rollback --node <id>`** atomically restores the previous `N-1` snapshot (`previous_snapshot`) from the receipt and records the restored hash (exit code `0` on success, `1` if missing).

Cross-wire Jev packs into `[smartscripts](slashCommand;smartscripts)` (`jev_s1` DAG nodes), `[borax-party](slashCommand;borax-party)` & `[exorcise](slashCommand;exorcise)` (7-Noul Frontier Sandbag Inquisitor), `[ghost-hands](slashCommand;ghost-hands)` (`fractalpus hands` visual grounding), and `[rsi-loop](slashCommand;rsi-loop)` (`evo-daemon` & `crystallize` ConformalGate).
