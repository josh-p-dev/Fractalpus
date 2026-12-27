# How the finder uses Jev

A request can ask several questions about one image. A search can also send several requests at once. Those are separate choices. The first saves repeated input, the second reduces time spent waiting for independent views. Measure both with `metrics.requests` and `metrics.waves` in the report.

## Choose a route

| Input | Flag | First question | Escalation |
| --- | --- | --- | --- |
| Logo matching | `--mode auto` | Compare two crops only when the best squared descriptor distance is less than half the second best and only the leader passes the stroke check. | Otherwise use [Rank verification](rank.md) on up to 12 proposals by default. Use the pyramid only when no local proposals exist. |
| One request or a location hint | [`--mode rank`](rank.md) | How closely does each crop match? Optional `--where` asks which quadrants fit a phrase. | No grids. Verify ink displacement and abstain on failure. |
| Touching or disconnected marks | `--screen 12` | Which individual crops match? | Judge up to four in balanced grids |
| Separated icons | Default | Where is the reference in this 2 × 2 grid, and is it present? | Verify a split with individual crops |
| Unknown segmentation | `--mode pure` | Where is the reference in each overlapping tile? | Zoom, compare visible and masked views, optionally recenter |

The target can be missing. Each result represents one prediction or an abstention. Auto abstains if all scores are below 0.25, if no shortlisted crop passes the stroke check, or if verified winners tie. Setting `--screen` to 5–16 in Auto skips the two-crop probe and ranks that many proposals at most. Pure can miss a small mark or localize a similar one. Live modes send image data to TypeSafe. Auto and pure can send portions of the original board including its surroundings.

## Pay for the reference once

In [`ranking.ask`](../../jev_finder/ranking.py), the reference belongs to shared `state`. Each Noul question has its own candidate image in `instructions`. Keep the image reference keys distinct and independent of the local ranking. The score measures the match for one crop, so all crops may score low or several may score high. A fixed threshold cannot guarantee a false-positive rate on a new domain.

An alternative is to put images directly in `Choice.criteria`. The [SDK example](python-sdk.md) demonstrates this. Choice always picks an option, so include a separate presence question. The solver uses Choice for quadrants and individual Nouls for the screen.

## Test a location twice

In grid mode, always choosing the same quadrant in both heads gives every candidate exactly two votes across the four layouts. Before using individual crop scores to resolve a split, the solver requires more than half of all votes to land on real candidates and at least one candidate to exceed that two-vote baseline. Position alone cannot trigger the rescue.

[`pyramid.search`](../../jev_finder/pyramid.py) creates overlapping views and retains a narrow beam on large boards. A Box and a companion Noul share each tile. Map fractional coordinates through the actual rounded resize and padding. Merge overlapping predictions in board coordinates before zooming.

In the verification request each close-up gets a Box, a visible Noul, and a second Noul after masking the proposed region. A candidate must score above 0.5 when visible, at most 0.5 when hidden, and overlap the original proposal by at least 0.25 IoU. Multiple spatially distinct accepted proposals lead to abstention. The mask can also erase surrounding cues. A drop in score is a diagnostic, not proof of identity.

## Verify a description with Find One or Find All

Both modes use [the same verification policy](../../jev_finder/pyramid.py). A tight crop helps identify local structure. The surrounding view lets Jev evaluate the whole description, including actions and relationships. Masking measures how much the proposed location matters. A lookalike can also produce a large drop.

The finder batches borderline matches and promising rejections into an extra round of wider views. It keeps the original mask, neighboring masks and reference images fixed. A wider view can expand an already verified box when it confirms the same subject even if the original mask covers only part of it.

For text searches the finder also moves the candidate off center in two crops and asks Jev to locate the subject again. A source tile contributes at most one presence score, even when searched repeatedly. Each shifted view gets a presence question, a detail question and a masked presence question alongside the Box. If presence and detail both fall below 0.30 in either shifted view, the forced box cannot confirm the candidate. Uncertain answers can still support a match when the centered views agree and a shift confirms the location and masking effect.

The verifier compares the shifted boxes with the original mask and each other. A smaller subject can lie inside a larger object, especially in a description involving a relationship. In that case the verifier checks coverage of the smaller box, limits the scale and aspect change, and requires both centered evidence and a shifted deletion at the same location. If the original mask is too large to verify the subject but refinement and verification locate the same detail, the finder can try a fresh mask around that detail. A retry inherits at most one lead from the larger region. Reference searches keep the reference-based identity check.

Each verification pass can add up to four shifted searches in Find One or sixteen in Find All, each batching both views. Inspect `source_scores`, `relocations`, `first_check` and `context_check` on disputed candidates. For `verification_method="relocated"`, the two detail scores describe the shifted searches. The centered choice and grade remain available for diagnosis.

This review can increase latency and request count. Check `metrics.waves` and `metrics.requests`. The final event for each candidate records the failed checks and retains both views' evidence when reviewed. Find One reports `ambiguous_match` when several distinct locations pass without a clear winner. Studio shows those alternatives separately and leaves the confirmed count at zero.

When validating a change, check the individual boxes on fresh runs as well as recorded answers. A different accepted box changes which pixels are hidden in the next Find All pass. An old replay can explain the earlier decision but cannot predict Jev's answer on the changed image.

## Change one thing and measure it

1. Start with [the image contract](images-and-box.md) and [the question schemas](primitives-and-confidence.md). Use [the multipart client](../../jev_finder/jev.py) to inspect the actual encoding and retry policy.
2. Freeze the input manifest and the expected boxes before testing. Track present misses, wrong locations, absent false alarms, payload bytes, input tokens and time separately.
3. Keep changes to thresholds separate from the first evaluation. Include close decoys, rotations, frames and a version with the target removed. Review actual disagreements before attributing a success to Jev.
4. Run `python -m unittest discover -s tests -v`. HTTP replies in these tests are simulated. Use live measurements for claims about model quality.

See TypeSafe's [image guide](https://docs.typesafe.ai/images), [Box primitive](https://docs.typesafe.ai/primitives/box) and [parallel questions cookbook](https://docs.typesafe.ai/cookbooks/parallel_questions).
