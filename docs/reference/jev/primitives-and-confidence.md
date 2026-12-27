# Jev Primitives, Structured Schemas & Confidence Math

> Verified against `api.typesafe.ai/openapi.json` and `docs.typesafe.ai/{primitives,primitives/*,confidence,concepts/state}`.

## State Design

`state` accepts a `string`, JSON `object`, or `array` (and embedded image references).

- **Use named JSON objects** whenever context has multiple parts; reference specific fields in `instructions` with backticked paths (e.g., `` `ticket.messages[0].text` ``, `` `frames[2].frame` ``).
- **The Human Test:** Could a sharp human, shown *only* this `state` and this question, answer intuitively in one second? If not, fix `state` before tweaking wording.
- **Anti-bloat rule:** Jev suffers from context rot when irrelevant fields sit in `state`. Filter/retrieve in code first; send only what the questions need.
- **Question isolation:** Questions in a single request **cannot see each other or each other's answers**, and **question IDs are never sent to the model**. Put all per-question context in `state` (if shared) or inside that question's `instructions`/`criteria` (if question-specific).

## The Four Primitives

### 1. `noul` — Yes / No Probability

- **Use when:** Clean boolean/propositional judgment, checklist over many items, screening gate, or **companion null check** for `choice`/`box`.
- **Not for:** Degrees on a spectrum (`noul = 0.5` means equal probability of yes/no, *not* "medium skill").

Request question

```json
{
  "type": "noul",
  "instructions": "Is the target logo present in `grid`?",
  "criteria": {
    "true": "At least one icon matches `reference` in shape and internal line junctions.",
    "false": "All icons in `grid` are different symbols or decoys."
  }
}
```

Response answer

```json
{ "type": "noul", "noul": 0.92 }
```

- `criteria` is optional (`true` / `false` fields accept string, object, array, or `null`).
- Describe `false` as a **concrete situation**, not `"not true"`.
- Phrase `instructions` positively so high value = yes; avoid double negatives and compound `"and"`/`"or"` questions (split into separate Nouls and combine in code).
- **No separate `confidence` field** (if you need one on the same `0..1` scale as `choice`: `abs(2 * p - 1)`).
- **Starting thresholds:** `>= 0.7` yes, `<= 0.3` no, `(0.3, 0.7)` uncertain / needs review or zoom.

### 2. `choice` — Closed-Set Selection (1–255 Options)

- **Use when:** Picking one option from a fixed unordered set (routing, classification, picking the best candidate crop/tile).
- **Always picks an option**, even when nothing fits → pair with a **companion `noul`** in the same request (recommended over `"none_of_the_above"` / `"other"` in Jev 1.14, which steals probability mass).

Request question

```json
{
  "type": "choice",
  "instructions": "Which candidate matches `reference`?",
  "criteria": {
    "cand_alpha": { "description": "Candidate crop", "image": "<uuid-1>" },
    "cand_beta":  { "description": "Candidate crop", "image": "<uuid-2>" }
  }
}
```

Response answer

```json
{
  "type": "choice",
  "choice": "cand_alpha",
  "confidence": 0.96,
  "probabilities": { "cand_alpha": 0.98, "cand_beta": 0.02 }
}
```

- **Option names ARE sent to the model** (unlike question IDs). Descriptive names help; bare positional names (`A`, `option_1`, `left`) give no semantic signal and can introduce bias.
- Option values may be `null` (model reads option name alone), a `string`, an `object`, or an `array` (and may contain image references!).
- **Hard limit:** `1 <= len(criteria) <= 255`.
- **Option-order bias:** Jev can lean toward earlier options (`model-jaggedness.md`). Permute/rotate order when high precision matters.

### 3. `score` — Ordered Rubric Rating (1–10 Levels)

- **Use when:** Rating a single dimension along ordered, concretely described levels (0-indexed by array order).

Request question

```json
{
  "type": "score",
  "instructions": "How closely does `candidate` match `reference`?",
  "criteria": [
    "Unrelated shape or wrong topology",
    "Similar outer silhouette but different interior line junctions",
    "Exact same symbol structure apart from blur or compression"
  ]
}
```

Response answer

```json
{
  "type": "score",
  "score": 1.84,
  "confidence": 0.76,
  "legend": { "0": "...", "1": "...", "2": "..." },
  "probabilities": { "0": 0.0, "1": 0.16, "2": 0.84 }
}
```

- `score = sum(i * p_i)` (expected value; can fall between integer levels).
- **Every level is evaluated independently** — the model does NOT see level numbers or neighbors. Never write `"worse than previous level"` or bare `["0", "1", "2"]`. Describe concrete situations (and optionally include example text/images per level).
- Keep one dimension per `score`; split multi-factor judgments into multiple parallel `score` questions, use at least two levels per rubric, normalize each by `len(criteria) - 1`, and weight in code.
- **Inspect `probabilities`**, not just `score`: a bimodal `(0.5, 0.0, 0.5)` and a peaked `(0.0, 1.0, 0.0)` both yield `score = 1.0`, distinguishable via `probabilities` and `confidence`.
- Do **not** use `score` to interpolate exact continuous quantities (`model-jaggedness.md`).

### 4. `box` — Spatial Bounding Box (`jev-1.14.0+` / `jev-1.16.0` LTSafe + Images Header)

- **Use when:** Localizing a single target inside an image. Takes **no `criteria`**.
- **Always returns a box**, even if target is absent → **always pair with a companion `noul`** in the same request.

Request question (requires header TypeSafe-Danger-Zone-Images: true)

```json
{
  "type": "box",
  "instructions": "the symbol in `tile` that matches `reference`"
}
```

Response answer

```json
{
  "type": "box",
  "box": { "top": 0.25, "bottom": 0.82, "left": 0.44, "right": 0.84 },
  "confidence": 0.92
}
```

- Coordinates are normalized fractions `0..1` from top-left (`left < right`, `top < bottom`); each edge is the expected value of its predicted position.
- `confidence` is `0..1` or `null` (when unsupported). Tune thresholds on your own images; pad box edges or run a zoomed second pass when confidence is low.
- **One box per question:** To find multiple distinct targets, ask multiple `box` questions in the same request. For multiple identical targets, pair with a `choice` (`none`/`one`/`several`) and split the image when `several`.

## Structured `instructions` and `criteria` (`EntryType`)

All `instructions`, `choice.criteria` values and `noul.criteria.{true,false}` accept `string | object | array | null`. Each `score.criteria` entry must be a string, object or array.

Use structured objects when:
- Separating `question`, `compare`, `focus`, `what`, `not_for`, and `examples` sharpens confusing boundaries.
- Injecting programmatic records/candidates/images cleanly without string interpolation bugs.
- Keeping identical field names across options/levels so the model compares like with like.

## Exact Confidence Formulas & When to Gate on What

For `choice` and `score`, these formulas assume at least two options or levels. A singleton provides no comparison. Report the top-to-second ratio only when a runner-up exists with nonzero probability. Otherwise report the top probability alone.

| Primitive | Exact `confidence` formula | Best gating signal in code |
| - | - | - |
| `noul` | None returned (`abs(2*p - 1)` if needed) | `noul` probability directly (`> 0.7` yes, `< 0.3` no, middle = uncertain). |
| `choice` ($n$ options) | `(p_max - 1/n) / (1 - 1/n)` | **`probabilities[choice]`** and **top-to-second ratio `p_max / p_second`** (measures margin over runner-up; `confidence` ignores runner-up shape!). |
| `score` ($n$ levels, mode $m$) | `max(0, 1 - sum(p_i * abs(i - m)) / MAD_unif)` where `MAD_unif = mean(abs(i - (n-1)/2))` | **`confidence`** to detect bimodal/spread answers; **sum of tail level probabilities** (e.g. `p[3] + p[4]`) when crossing a specific level boundary. |
| `box` | Model-supplied `0..1` or `null` | Companion `noul` for presence; `box.confidence` to trigger zoomed re-boxing or padding. |

> **Rule from TypeSafe `SKILL.md`:** *"Confidence is rarely the gate."* With a fixed number of `choice` options, `confidence` is strictly a linear function of `p_max` — checking both adds zero new information. Prefer `p_max`, `p_max / p_second`, or tail probability sums directly.
