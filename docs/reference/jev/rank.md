# One request, two kinds of evidence

**Which crop is closest?** Jev orders up to twelve possibilities. **Is the shape actually there?** Code checks how far the ink would have to move. A weak visual score can still win. A confident guess can still fail.

## Follow a decision

1. [Retrieve](../../jev_finder/finder.py) a mix of isolated contours and multiscale windows. Keep the crop and the original board coordinates together. No proposals means zero requests.
2. [Ask Jev](../../jev_finder/ranking.py) one Noul per crop in one multipart request. The reference lives in shared state. Each question names one candidate image. Sort by descending Noul, keeping proposal order for ties.
3. Fit each ink mask to a 64 × 64 canvas with a four-pixel margin. Threshold at half its own peak. OpenCV's 5 × 5 L2 distance transform approximates the distance of every pixel to the nearest ink pixel.
4. For every reference ink pixel, look up the distance to candidate ink. Repeat in reverse. The maximum of both sets is the **stroke error**. One direction catches a missing stroke and the other catches an added one.
5. Accept the first of the three highest-ranked eligible crops whose error is at most four pixels. Abstain if none passes or another eligible, geometrically valid crop ties the winner, even outside the first three. Save distances for the full pool so a reviewer can remove Jev and rescore the same proposals.

This approximates the symmetric [Hausdorff distance](https://people.eecs.berkeley.edu/~malik/cs294/Huttenlocher93.pdf) on normalized masks. Four pixels is a [Round 1 development tolerance](../RESEARCH.md#round-1-development-replay), one sixteenth of the canvas width. It is **not** a calibrated probability of presence. A speck of noise can veto a real match. A pair of subtly different symbols can pass together.

**Inspect the cutoff.** Download the [Round 2 miss (frozen Round 2 solver)](https://github.com/josh-p-dev/jev_logo_finder/releases/download/blind-exam-v2-rc1/Rank-five.html) and open it locally. In the ranked list, compare crop five with the first three. Its 1.4 px error passes the stroke check, but its rank excludes it. This was the only miss in [144 blind queries](../RESEARCH.md#blind-round-2). The [offline scorer](../../blind_exam/README.md#reproduce-round-2) also checks the full pool without Jev.

## Multimodal visual-context & spatial grounding (`--where`)

When `--where` is provided on `--mode rank`, [`jev_finder/ranking.py`](../../jev_finder/ranking.py) keeps shared `state` strictly to `{"reference": "img-target"}` (so `--where` never perturbs visual similarity scores) and sends **one `POST /v1/systemone` multipart request** containing:

1. **Tight stroke crops** (`280 × 280` baseline JPEG) for each candidate's visual-identity `noul` (`"0".."11"`).
2. **Wide board-aspect-aware visual-context crops** (`420 × 280` on 16:9 boards, `280 × 280` on square boards, strictly within `280..1568 px`, framed with an achromatic black-and-white double-outline target box) for contrastive scene-context `noul` (`"w0".."w11"`).
3. **Atomic Jev-judged routing** in the same request (`need_visual`, `need_position`, and per-occupied-quadrant `pos_<quadrant>` `noul` checks) — zero hardcoded keyword parsing. Deterministic code combines visual-context and board-position gates (`visual_context`, `board_position`, or `min(vis, pos)` for hybrid prompts), ranks eligible candidates (`eligible_score > 0.50`) by joint probability $P(\text{visual}) \times P(\text{eligible})$, and abstains cleanly (`box_xywh: null`, `exit 2`) if no verified copy satisfies `--where`.

```sh
# Example: visual-context or spatial filter on any board in one live request (requires TYPESAFE_API_KEY)
python finder.py board.png reference.png --mode rank --where "inside the dark header banner" --replay
```

For offline inspection without an API key, recorded spatial tie-break receipts on the doubled hero board are preserved in [`example/left.json`](../../example/left.json) (`"only the left copy"`, `0.58` vs `0.05`, `3,521` tokens) and [`example/right.json`](../../example/right.json) (`"in the right half of the board"`, `0.03` vs `0.84`, `3,524` tokens). Open the [live comparison](https://josh-p-dev.github.io/jev_logo_finder/intent.html) or build it locally with `python scripts/intent_demo.py` (writes `results/intent.html`), or inspect either JSON directly with [`jev_finder/replay.py`](../../jev_finder/replay.py).

## Audit a fresh deal

For **Round 2** use the [frozen kit](../../blind_exam/README.md#reproduce-round-2). Subsequent versions hash `jev_finder/fast_cv.py` as well. They can produce different candidate crops. Never reuse a live score for a different crop.

The [protocol](https://github.com/josh-p-dev/jev_logo_finder/issues/20) freezes code before a separate evaluator draws new groups. The runner sees only content-addressed images and shuffled queries. It has no location prompt, answer key, group memberships or board-level quota. Use the same Python environment for both logs. Output paths must be new.

```sh
python scripts/blind_predict.py inputs wide.jsonl --method wide
python scripts/blind_predict.py inputs jev-rank.jsonl --method jev-rank --live
```

Publish both printed SHA-256 digests **before** the evaluator reveals the key. Preserve a partial log on failure. The live command sends the crops to TypeSafe. The following command works offline after reveal.

```sh
python scripts/blind_compare.py inputs KEY.json wide.jsonl jev-rank.jsonl --commitment commitment.txt
```

The evaluator's commitment contains the question count, manifest digest and key digest as printed by the [released dealer](https://github.com/josh-p-dev/jev_logo_finder/releases/tag/blind-exam-v1). The scorer checks those commitments, source hashes, environment agreement, query order and matching proposal boxes. Compare the printed log digests to the published ones. A digest binds a file to its contents. It cannot prove who had access to the labels.

A clean board requires two locations at intersection over union ≥ 0.5 plus a correct abstention. Count every regression as well as every fix. The same references recur across boards in a group. Treat the 16 groups as the independent draws.
