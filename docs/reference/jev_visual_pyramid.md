# Jev Visual Pyramid

`fractalpus.ghost_hands.jev_vision_pyramid` implements a cost-bounded, fail-closed, coarse-to-fine visual localization and defect-inspection pipeline backed by `jev-1.16.0` image `assets`. When paired with `ElementStore` and `CulModalityRouter`, resolved targets are written back into Tier-0 so repeat lookups run locally in `<1ms` at `$0.00`.

## Architecture Overview

```mermaid
flowchart TD
    IN["Input Frame (PNG) + Query or Rubric"] --> S0["Stage 0: Dirty-Tile Filtering ($0.00 skip)"]
    S0 -->|"Unchanged tiles"| SKIP["Pruned Before API Call"]
    S0 -->|"Dirty / full-frame tiles"| S1["Stage 1: Overlapping Coarse Tile Sweep (batched noul via jev-1.16.0)"]
    S1 -->|"noul < coarse_threshold"| COLD["Pruned Cold Tiles"]
    S1 -->|"Top-K hot tiles"| S2["Stage 2: High-Res Zoom (box + companion noul)"]
    S2 -->|"noul < confirm_threshold or low box conf"| ABS["Fail-Closed Abstain"]
    S2 -->|"Confirmed"| PROJ["Full-Frame Pixel (x, y, w, h) Projection + Deterministic IoU NMS"]
    PROJ --> S3["Stage 3: Tier-3 -> Tier-0 ElementStore Write-Back (<1ms, $0.00 repeat)"]
    S3 --> OUT["VisualPyramidResult (matches, metrics, cache_written)"]
    ABS --> OUT
```

### Stage Breakdown

- **Stage 0 — Dirty-Tile Filtering:** Accepts optional `dirty_rects` in `(x, y, w, h)` pixel coordinates. Tiles that do not intersect any dirty region are skipped at `$0.00` before Stage 1 and counted in `tiles_pruned`.
- **Stage 1 — Overlapping Coarse Tile Sweep:** Generates overlapping tiles (adaptive grid when `coarse_grid=None`, with configurable `overlap_ratio`), encodes tile crops as PNG base64 image `assets`, and screens them via batched `noul` requests against `jev-1.16.0` (respecting `MAX_BODY_BYTES` and `VisionSearchBudget`). Cold tiles below `coarse_threshold` are pruned.
- **Stage 2 — Targeted High-Res Zoom & Localization:** Sends the top-`K` hot tiles with both a `box` localization question and a companion `noul` confirmation question. Confirmed boxes are projected from tile-local normalized `(top, bottom, left, right)` coordinates back to clamped full-frame pixel `(x, y, w, h)` coordinates (`bbox_px`) and full-frame `bbox_norm`, then deduplicated with deterministic IoU NMS (`nms_iou_threshold=0.50`, sorted by `(-confidence, -noul, tile_id, bbox_px)`).
- **Stage 3 — Tier-3 → Tier-0 Compounding Write-Back:** When an `ElementStore` is supplied and the result is not abstained with at least one match, the top match is upserted into Tier-0 with `role_tag="visual_target"`, `visible_text=query`, and `source="jev_visual_pyramid"` metadata for `<1ms`, `$0.00` repeat lookups.

## Pure-Stdlib PNG Engine

`jev_vision_pyramid` has **zero third-party hard dependencies**. It ships a pure-stdlib PNG reader, cropper, and writer built on `zlib` and `struct`, supporting 8-bit RGB (`color_type=2`) and RGBA (`color_type=6`) PNGs across all five scanline filters (`0=None`, `1=Sub`, `2=Up`, `3=Average`, `4=Paeth`).

When Pillow (`PIL.Image`) is installed, the module automatically uses it as a fast path. Pass `force_stdlib=True` to `find_target`, `inspect_visual_defects`, or the PNG helper functions to force and verify the pure-stdlib path explicitly.

## Python API Usage

### Direct Target Localization (`find_target`)

```python
from fractalpus.ghost_hands.element_store import ElementStore
from fractalpus.ghost_hands.jev_vision_pyramid import JevVisualPyramid, VisionSearchBudget

store = ElementStore("<repo>/element_store.sqlite")
budget = VisionSearchBudget(
    max_requests=8,
    max_tiles=32,
    max_cost_usd=0.25,
    max_seconds=30.0,
)
pyramid = JevVisualPyramid(
    model="jev-1.16.0",
    coarse_threshold=0.35,
    confirm_threshold=0.50,
    min_box_confidence=0.40,
    nms_iou_threshold=0.50,
    default_budget=budget,
)

result = pyramid.find_target(
    "<image.png>",
    "Submit button",
    element_store=store,
    app_origin="https://example.app",
    route_pattern="/checkout",
    viewport_hash="1280x720@1x",
    dirty_rects=[(800, 400, 480, 320)],
    budget=budget,
)

if not result.abstained and result.matches:
    top = result.matches[0]
    print(top.bbox_px, top.confidence, top.noul, result.cache_written)
```

### Visual Defect Inspection (`inspect_visual_defects`)

```python
from fractalpus.ghost_hands.jev_vision_pyramid import JevVisualPyramid, VisionSearchBudget

pyramid = JevVisualPyramid()
result = pyramid.inspect_visual_defects(
    "<image.png>",
    "Check for clipped text, overlapping controls, or broken layout.",
    budget=VisionSearchBudget(max_requests=6, max_tiles=24),
)
print(result.abstained, len(result.matches), result.prune_ratio)
```

### Integration with `CulModalityRouter` (`make_jev_vision_handler`)

```python
from fractalpus.ghost_hands.element_store import ElementStore
from fractalpus.ghost_hands.jev_vision_pyramid import JevVisualPyramid, make_jev_vision_handler
from fractalpus.ghost_hands.modality_router import CulModalityRouter

store = ElementStore("<repo>/element_store.sqlite")
pyramid = JevVisualPyramid()
vision_handler = make_jev_vision_handler(
    pyramid,
    element_store=store,
    default_image_path="<image.png>",
    raise_on_budget=True,
    writeback_tier0=True,
)

router = CulModalityRouter(
    element_store=store,
    native_bridge=native_bridge,
    pool_scheduler=pool_scheduler,
    vision_handler=vision_handler,
)
```

## CLI Usage

The CLI is **dry-run by default** and never makes paid API calls unless `--live` is explicitly passed. API credentials are read from the environment and are never printed or logged.

### Find a Visual Target

```bash
# Dry-run (default, $0.00)
python -m fractalpus.ghost_hands.jev_vision_pyramid find \
  --image <image.png> \
  --query "Submit button"

# Live run with Tier-0 ElementStore write-back
python -m fractalpus.ghost_hands.jev_vision_pyramid find \
  --image <image.png> \
  --query "Submit button" \
  --db <repo>/element_store.sqlite \
  --app-origin https://example.app \
  --route /checkout \
  --viewport-hash 1280x720@1x \
  --live
```

### Inspect Visual Defects

```bash
# Dry-run (default, $0.00)
python -m fractalpus.ghost_hands.jev_vision_pyramid inspect \
  --image <image.png> \
  --rubric "Check for clipped text or overlapping buttons"

# Live run
python -m fractalpus.ghost_hands.jev_vision_pyramid inspect \
  --image <image.png> \
  --rubric "Check for clipped text or overlapping buttons" \
  --live
```

## Fail-Closed Safety Rails

- **`KillSwitchError`:** Checked via `kill_switch_fn` before each stage and request. When active, execution aborts immediately with `KillSwitchError`.
- **`VisionSearchBudget` & `BudgetExhaustedError`:** Enforces hard caps on `max_requests`, `max_tiles`, `max_cost_usd`, and `max_seconds`. By default (`raise_on_budget=False`), exhaustion returns an abstained `VisualPyramidResult` with `abstain_reason="budget_exhausted:..."`. When `raise_on_budget=True` (such as inside `make_jev_vision_handler`), `BudgetExhaustedError` is raised so callers like `CulModalityRouter` record budget exhaustion cleanly.
- **Companion `noul` Abstention:** Stage 2 pairs every `box` localization with a companion `noul` check. If `noul < confirm_threshold` or box confidence is below `min_box_confidence`, the pipeline fails closed with `abstained=True` and skips Tier-0 write-back.

## Live E2E Verification Receipts

- **Endpoint:** `https://api.typesafe.ai/v1/systemone` (model `jev-1.16.0`)
- **Evaluation image:** synthetic `1280x720` dark UI dashboard PNG (`2x3` overlapping grid, `overlap_ratio=0.20`, `min_tile_side=512`, `coarse_threshold=0.35`, `top_k=2`, `confirm_threshold=0.50`, `min_box_confidence=0.40`).

### Localization & Abstention Results

| Target | Ground Truth `(x, y, w, h)` | Predicted `(x, y, w, h)` | IoU | Confidence / `noul` | Tile | Pruned | Requests | Latency | Est. Cost |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `"bright red Deploy button in the header"` | `(960, 48, 220, 68)` | `(963, 46, 215, 72)` | **`0.9241`** | `0.96` / `0.97` | `r0c2` | `5/6` (`83.33%`) | `2` | `472.92 ms` | `$0.01` |
| `"bright blue Run Diagnostics button"` | `(140, 480, 280, 76)` | `(138, 477, 282, 82)` | **`0.9203`** | `0.94` / `0.98` | `r1c0` | `5/6` (`83.33%`) | `2` | `412.49 ms` | `$0.01` |
| `"green Delete Account modal button"` (absent) | — | `matches=[]` (`abstained=true`, `no_hot_tiles`) | — | — | — | `6/6` (`100.0%`) | `1` | `301.08 ms` | `$0.005` |

### Tier-3 → Tier-0 Compounding Proof

Verified with `CulModalityRouter` + SQLite `ElementStore` using query `"bright red Deploy button"`:

- **Run 1:** `VISION_FALLBACK` (`tier3_calls=1`, `tier0_calls=0`, `cache_written=true`, `bbox=(963, 51, 215, 62)`, `5/6` pruned `83.33%`, `414.88 ms`, `$0.01`, `jev-1.16.0`)
- **Run 2:** `CACHED_LOCATOR` (`tier3_calls=0`, `tier0_calls=1`, `element_hit=true`, `bbox=(963, 51, 215, 62)`, **`0.7645 ms`**, **`$0.00`**) — **~542x speedup** on repeat lookup.

### Live API Notes

- **Minimum image dimensions:** In `adapter_live_probe.json`, images smaller than `512x512` (e.g. `320x240`) returned HTTP `400` (`Invalid image dimensions.`). Handled by right/bottom padding via `pad_png_min_size(..., min_side=512)` with clamped inverse projection back to the original tile frame.
- **Response shape:** Live `box` responses place `confidence` as a sibling key alongside `box`.
- **Reference probe (`adapter_live_probe.json`):** HTTP `200`, `jev-1.16.0`, `153 ms`, `IoU 0.91259`.
