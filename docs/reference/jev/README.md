# Jev 1.16 integration guide

> **Snapshot date:** 2026-12-16 · **Live model:** `jev-1.16.0` (LTSafe through 2028-12-16) · **API:** `https://api.typesafe.ai/v1/systemone`
> **Upstream sources:** [`docs.typesafe.ai/llms.txt`](https://docs.typesafe.ai/llms.txt), [`api.typesafe.ai/openapi.json`](https://api.typesafe.ai/openapi.json), [`docs.typesafe.ai/models`](https://docs.typesafe.ai/models), [`docs.typesafe.ai/changelog`](https://docs.typesafe.ai/changelog), [`github.com/typesafe-ai/skills`](https://github.com/typesafe-ai/skills).

Start with the [search playbook](vision-search-playbook.md) to trace a decision through the finder. For other applications, use the table to find the relevant API contract. This is a dated snapshot. Check the upstream sources for changes before adopting another model version.

From the repository root, install `jsonschema==4.25.1` and run `python scripts/check_docs.py` to validate the JSON examples and relative links offline.

## Quick Routing Table (Progressive Disclosure)

Read only the module you need for the current task:

| File | Read this when you need… |
| - | - |
| [`rank.md`](rank.md) | A single request combining visual ranking and natural-language location filters, deterministic verification and blinded controls |
| [`api-reference.md`](api-reference.md) | Endpoints, auth, Danger-Zone headers, multipart vs base64, gzip/zstd compression, error codes, models, pricing, context & rate limits |
| [`primitives-and-confidence.md`](primitives-and-confidence.md) | Exact request/response schemas for `noul`, `choice`, `score`, `box`; structured JSON `instructions`/`criteria`; exact confidence math; probability vs confidence gating |
| [`images-and-box.md`](images-and-box.md) | Complete multimodal & `box` spec: placing images in `state`, `instructions`, and `criteria`; hard pixel/size limits (`280–1568 px`, `32 MiB`); preprocessing; box coordinate unmapping |
| [`patterns-and-cookbooks.md`](patterns-and-cookbooks.md) | All 7 official System One patterns + distilled recipes from vision, bounding-box zoom, parallel-question, beam-search, and infinite-cardinality cookbooks |
| [`jaggedness-and-craft.md`](jaggedness-and-craft.md) | All 9 documented Jev failure modes & workarounds, prompt-gymnastics yellow flags, and TypeSafe's anti-benchmaxxing eval discipline |
| [`python-sdk.md`](python-sdk.md) | `typesafe-sdk` sync/async clients, `Image` & `attach_assets`, typed Pydantic response models, `RetryPolicy`, `zstd`/`aiohttp`/HTTP2 tuning, gateways |
| [`vision-search-playbook.md`](vision-search-playbook.md) | High-leverage Jev 1.14 architectures for visual search (Images-in-Criteria `Choice`, Single-Request `Noul` fan-out, Pure-Jev Hierarchical Tile Beam Search, Zoom-Refine `Box`) |
| [`official-skill.md`](official-skill.md) | [Original TypeSafe AI skill](https://github.com/typesafe-ai/skills/blob/main/skills/typesafe-ai/SKILL.md) · [MIT license and copyright notice](LICENSE-typesafe.txt) |
| [`openapi.json`](openapi.json) | Exact OpenAPI 3.1.0 schema fetched from `https://api.typesafe.ai/openapi.json` |
| [`llms.txt`](llms.txt) | Full 155-page upstream doc index (append `.md` to any `docs.typesafe.ai` path to fetch live Markdown) |

## 60-Second Jev 1.16 Cheat Sheet

1. **System One, not a chatbot:** Jev never generates prose or code. You send `state` (text, JSON, images) + named `questions` → Jev evaluates all questions **in parallel** over the single encoded `state` and returns **typed, RLCD-calibrated probabilities**.
2. **Judgments from Jev, decisions in code:** Put narrow, atomic perceptual/semantic judgments in Jev; keep geometry, arithmetic, loops, search trees, thresholds, and side effects in deterministic code.
3. **Pricing & speed:** **50% off `jev-1.16.0` through Dec 31, 2026 UTC (`$0.021 / 1M input tokens`)**; standard rate `$0.042 / 1M input tokens` (`$42 / 1B`) from Jan 1, 2027 UTC. **Output tokens are free.** Batching many questions into one request over shared `state` pays for `state` once and runs in parallel. [TypeSafe’s 13-question GDPR text benchmark](https://docs.typesafe.ai/cookbooks/parallel_questions) measured 12.2× lower cost and 11.8× faster execution than sequential requests. Measure image workloads separately.
4. **Four primitives:**
   - `noul` → `{"type": "noul", "noul": 0.0..1.0}` (yes/no probability; no separate `confidence`; starting thresholds `> 0.7` yes, `< 0.3` no, middle = uncertain).
   - `choice` → `{"type": "choice", "choice": str, "confidence": 0..1, "probabilities": {opt: p}}` (1–255 options; always picks one → pair with a **companion Noul** for null/absent detection).
   - `score` → `{"type": "score", "score": float, "confidence": 0..1, "legend": {...}, "probabilities": {...}}` (1–10 ordered levels, 0-indexed; `score = sum(i * p_i)`).
   - `box` → `{"type": "box", "box": {top, bottom, left, right}, "confidence": 0..1 | null}` (**requires `jev-1.14.0` or later (`jev-1.16.0` LTSafe recommended)** + `TypeSafe-Danger-Zone-Images: true`; edges are fractions `0..1` from top-left; always returns a box → pair with a **companion Noul**).
5. **Composable Images superpower:** Any image in `assets` can be substituted via its reference key anywhere in `state`, `instructions`, **and `criteria`** (e.g., images as `Choice` options or `Noul`/`Score` examples).
6. **Hard image constraints:** Still PNG or JPEG (this project uses baseline JPEG); **each side `280..1568 px`**; total pixels `78,400..2,458,624`; `<= 16 MiB/file`, `<= 32 MiB` body / all processed images / expanded request; EXIF is stripped (transpose pixels before upload); prefer **`multipart/form-data`** over base64 (avoids +33% overhead).
7. **Top 3 gotchas to avoid:**
   - Never gate solely on `choice.confidence` when you mean `choice.probabilities[choice.choice]` or `p_max / p_second` (requires a nonzero runner-up).
   - `Choice` option order can lean toward earlier options → permute/rotate option order to verify consistency.
   - Question IDs are **not** sent to the model; `Choice` option names **are** sent (prefer meaningful names over positional letters when applicable, or balance positions explicitly).
