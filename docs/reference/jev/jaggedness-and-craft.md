# Jev Model Jaggedness, Engineering Craft & Eval Discipline

> Verified against `docs.typesafe.ai/model-jaggedness`, `typesafe-ai/skills/SKILL.md`, and `typesafe.ai/blog/{jev-1-14,antibenchmaxxing}`.

## The 9 Documented Failure Modes & Exact Workarounds

| # | Failure Mode | What Goes Wrong | Canonical Workaround |
| - | - | - | - |
| 1 | **Literal reading** | Jev answers the exact literal words written, not unstated intent or implied exceptions. | Write exact conditions and explicit boundary cases in `criteria`; split interpretive leaps into 2 literal questions combined in code. |
| 2 | **Math, counting & numbers** | Jev cannot reliably count items/characters, compare RGB/hex proximity, or interpolate exact numbers from `Score`. | Count/compute in code. For semantic counts ("how many items are fruit?"), ask one `Noul` per item in one request and sum `noul > threshold` in Python. Convert numeric values to semantic buckets/labels first. |
| 3 | **Date & time comparison** | Dates are read as text, not ordered quantities. | Extract date components with closed-set `Choice` questions (month/day/year + `"not_stated"`); do all calendar arithmetic and ordering in code. |
| 4 | **Indirection / multi-hop** | Double negatives, properties-of-properties, and System-2 multi-step chains lose accuracy. | Reduce hops; point directly at state fields by backticked path; break into atomic System-1 steps orchestrated in code. |
| 5 | **Large irrelevant state** | Context rot: unrelated details act as distractors even well inside the `64k`/`262k` token limit. | Pre-filter and crop in code first; send only the evidence needed for the question. |
| 6 | **Adversarial content** | `state` is not treated as hostile by default; prompt-injection-style text can steer answers. | Write explicit criteria and test adversarial inputs before deploying. |
| 7 | **Contradictory instructions & criteria** | E.g., a `Noul` where `true` maps to "no" confuses calibration. | Align phrasing so `true` = yes and criteria directly extend `instructions`. |
| 8 | **Choice option order bias** | Jev can lean toward options listed **earlier** in `criteria`. | **Permute / cyclically rotate option order** across parallel calls (or verify invariance) when high accuracy or fairness matters. |
| 9 | **Generation** | Jev is not trained to generate text; chaining choices to spell strings is slow and weak. | Enumerate/propose candidates deterministically (regex, CV, parser, or LLM) and let Jev *select*, *score*, or *verify*. |

> **Multimodal caveat (from `jev-1-14` blog):** All vision-language models (Jev included) are less reliable on multimodal inputs than pure text. Decomposing visual questions into the simplest possible atomic judgments (and zooming/cropping tightly) yields outsized accuracy gains.

## Debugging Checklist (Check in This Exact Order)

When Jev returns a surprising answer:
1. **Check the request in memory.** Verify asset bindings, image dimensions, and allowlisted feature headers. Exclude authorization headers, cookies, and private inputs from logs.
2. **Apply the Human Test to `state`:** Can a human clearly distinguish the target from the crops/image at the resolution sent? (Blurry 20px icons in a 1568px image fail the human test!)
3. **Check candidate recall:** Is the true target actually present among the candidates/options?
4. **Check question scope:** Is one question secretly hiding 2+ judgments or an `"and"`/`"or"`?
5. **Only then adjust wording** — add concrete contrastive boundary definitions (`what` / `not_for` / visual cues).

## Yellow Flags ("Prompt Gymnastics")

TypeSafe explicitly warns against overfitting questions to a test fixture:
- Criteria naming specific test items or accruing ad-hoc clauses per failing example.
- Caveats explaining away a model quirk instead of fixing state/decomposition.
- Thresholds over-tuned to a handful of examples.
- Unit tests asserting exact floating-point probabilities.
- Code that silently overrides Jev answers or swallows API failures as `"no"`.

**The structural fix is almost always better state (better crop/zoom/contrast), a separate question, or deterministic code.**

## TypeSafe's Anti-Benchmaxxing Eval Ethos

From Diogo Almeida's [`antibenchmaxxing`](https://typesafe.ai/blog/antibenchmaxxing) and `jev-1-14` launch post:
- **Never optimize for one public puzzle.** Build private, blind, unseen holdout tests (varied colors, scales, polarities, noise, near-misses, **and target-absent controls**).
- **Publish caveats and failure modes honestly** alongside strengths — including cases where your system abstains or breaks.
- **Record enough to reproduce the run.** Save the model version, options, input hashes, and sanitized outputs. Use public or synthetic examples for published replays.
- **Measure order sensitivity.** Rotating positions can reduce order bias. The same model can still make correlated errors across views, so report disagreements and evaluate the combined decision on held-out examples.
