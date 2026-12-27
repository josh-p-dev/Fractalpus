# Jev Multimodal Images & Box Localization Reference

> Verified against `docs.typesafe.ai/images`, `docs.typesafe.ai/primitives/box`, `api.typesafe.ai/openapi.json`, and the official vision cookbooks.

**Feature status:** Dreamer-ready preview. Every request with an image asset or a `box` question **must** send:

```http
TypeSafe-Danger-Zone-Images: true
```

- Images work on **`jev-1.13.0`**, **`jev-1.14.0`**, and **`jev-1.16.0`** (improved image handling in 1.16).
- **`box` questions require `jev-1.14.0` or later (`jev-1.16.0` LTSafe recommended)**.

## Composable Image Placement (The Superpower)

Images work via exact find-and-replace from the top-level `assets` map. An image reference can appear **anywhere text can go**:

1. **In `state`:** Shared by all questions in the request. Encoded and billed **once**. Reference by path in backticks (e.g., `` `board` ``, `` `frames[2].frame` ``).
2. **In `question.instructions`:** Sent only with that question — ideal for comparing one shared `state` image against $N$ different candidate/reference crops in **one single parallel request** (see `cookbooks/ocr_confidence_bounding_boxes`).
3. **In `question.criteria`:** Define `choice` options, `score` levels, or `noul` `true`/`false` definitions **directly by example images** (standalone image ref, or structured object `{"description": "...", "examples": ["<ref1>", "<ref2>"]}`).

### Reference Substitution Rules

- **Use collision-free keys** (e.g., per-image UUIDs or `<delimited>` tokens). Short words like `cat` would replace inside `category`.
- **Every asset in `assets` must be referenced** somewhere in `state`, `instructions`, or `criteria` (unreferenced assets → `400`).
- **Whole string values match first**; inside longer strings, replacement runs left-to-right without overlap.
- **Object keys are NOT replaced** (never put an image reference as a `choice` option key or question ID; put it in the option's *value*).
- **Each occurrence adds another copy** of the image to what the model reads and counts toward the `32 MiB` expanded request limit and token budget. Put images shared across many questions into `state` once instead of repeating them in every question's `instructions`.
- **Key byte limits:** `<= 1,024` UTF-8 bytes per reference key; `<= 65,536` UTF-8 bytes for all reference keys combined; non-empty and non-whitespace.
- **Answers echo the reference string**, not image bytes (e.g., inside a `score.legend`).

## Hard Limits (Inclusive — Never Auto-Resized)

If *any* image violates a limit, the **entire request fails** with no partial answers:

| Limit | Exact Bound | Violation Status |
| - | - | - |
| Formats | PNG (still only; animated PNG rejected) or JPEG (prefer 8-bit baseline; re-save progressive JPEGs as baseline) | `400` |
| File size | `<= 16 MiB` per image (decoded size if base64) | `413` |
| Width & height | **`280` to `1568` px** on *each* side (`< 280` → `400`, `> 1568` → `413`) | `400` / `413` |
| Total pixels (`W × H`) | **`78,400` to `2,458,624` px** (`280²` to `1568²`) | `400` / `413` |
| Request body | `<= 32 MiB` (JSON + base64 + multipart framing; headers excluded; compression does not raise cap) | `413` |
| All processed images | `<= 32 MiB` combined *after server re-encoding* (can exceed compressed upload size!) | `413` |
| Expanded request | `<= 32 MiB` after every reference is replaced by its processed image (repeated refs multiply!) | `413` |
| Context tokens | Images consume input tokens toward `64k/32k` (`262k` with long-context header) | `400` (`max_tokens_exceeded`) |

> **Critical for this repo's fixtures:**
> - `assets/HZicDELakAAsa1W.jpg` is `1671 × 941` (`1671 > 1568` → `413` if uploaded raw without tiling/resizing!).
> - `assets/typesafeLogo.png` is `148 × 148` (`148 < 280` → `400` if uploaded raw without upscaling/padding to `>= 280`!).

## Canonical Image Preparation & Box Coordinate Unmapping

EXIF metadata is stripped by the API without applying EXIF rotation — **always transpose pixels upright before sending**.

When a crop is smaller than `280 px` on either side, upscale or center-pad onto a canvas of at least `280 × 280`, record its normalized `frame = (fx, fy, fw, fh)` on the canvas, and map any returned `box` back cleanly:

```python
import io
from PIL import Image as PILImage, ImageOps
from typesafe_sdk import Image

MIN_SIDE, MAX_SIDE = 280, 1568

def prepare_image(
    pic: PILImage.Image,
    upscale_to: int | None = None,
    pad_color: tuple[int, int, int] = (0, 0, 0),
    fmt: str = "PNG",
) -> tuple[Image, tuple[float, float, float, float]]:
    """Return (typesafe_sdk.Image, frame=(fx, fy, fw, fh)) guaranteed inside [280, 1568]."""
    pic = ImageOps.exif_transpose(pic).convert("RGB")
    if upscale_to and max(pic.size) < min(upscale_to, MAX_SIDE):
        scale = min(upscale_to, MAX_SIDE) / max(pic.size)
        pic = pic.resize((round(pic.width * scale), round(pic.height * scale)), PILImage.LANCZOS)
    pic.thumbnail((MAX_SIDE, MAX_SIDE), PILImage.LANCZOS)
    frame = (0.0, 0.0, 1.0, 1.0)
    if min(pic.size) < MIN_SIDE:
        cw, ch = max(pic.width, MIN_SIDE), max(pic.height, MIN_SIDE)
        canvas = PILImage.new("RGB", (cw, ch), pad_color)
        x, y = (cw - pic.width) // 2, (ch - pic.height) // 2
        canvas.paste(pic, (x, y))
        frame = (x / cw, y / ch, pic.width / cw, pic.height / ch)
        pic = canvas
    buf = io.BytesIO()
    if fmt.upper() == "JPEG":
        pic.save(buf, "JPEG", quality=90)  # baseline JPEG
    else:
        pic.save(buf, "PNG", compress_level=1)
    return Image(buf.getvalue()), frame

def unmap_box(box: dict, frame: tuple[float, float, float, float], region: dict) -> dict | None:
    """Return full-image edges or None if the box misses the crop."""
    fx, fy, fw, fh = frame
    rw, rh = region["right"] - region["left"], region["bottom"] - region["top"]
    if min(fw, fh, rw, rh) <= 0:
        raise ValueError("Frame and region must have positive dimensions")
    # Intersect with the content frame before composing the crop transform.
    l, r = max(box["left"], fx), min(box["right"], fx + fw)
    t, b = max(box["top"], fy), min(box["bottom"], fy + fh)
    if r <= l or b <= t:
        return None
    return {
        "left":   region["left"] + (l - fx) / fw * rw,
        "top":    region["top"]  + (t - fy) / fh * rh,
        "right":  region["left"] + (r - fx) / fw * rw,
        "bottom": region["top"]  + (b - fy) / fh * rh,
    }
```

## Official TypeSafe Vision Patterns (from `docs.typesafe.ai/images` & `box`)

| Pattern | Mechanism | Where images go |
| - | - | - |
| **Search a large image** | Tile the image into regions; ask a `Choice` with the tiles as its options; recurse on top tile(s) until target fills the tile, then `Box` and map edges back. | `criteria` (tiles) + `state` (reference) |
| **Compare against a known picture** | Ask `Noul` / `Box` comparing `state` image against a reference image. | Known target in `instructions` (or `state` if reused across many questions) |
| **Define options by example** | Each `Choice` option value is an image ref (or `{"description", "examples": [refs]}`). | `criteria` |
| **Look closer when needed (Zoom-Refine)** | Pass 1: coarse `Box` + `Noul` on full/tiled image. Pass 2: crop `3×` region around Pass 1 box, upscale, re-`Box` (all regions packed into one request via per-question `instructions`). Pass 3: crop tight box and verify with `Noul`. | Pass 1: `state`; Passes 2–3: per-question `instructions` |
| **Companion `Noul` for `Box`** | Always pair `Box` with a `Noul` asking whether the target exists in the image; ignore `Box` when `Noul` is low. | Same request |
| **Multiple identical targets** | Pair `Box` with `Choice` (`none`, `one`, `several`); when `several`, split image into regions and re-query. | Same request |

> **Important `Box` quirk from `cookbooks/feeder_watch`:** Asking for `"the leftmost bird"` vs `"the rightmost bird"` by position alone can collapse onto the same prominent object. Identifying targets by **visual appearance / reference image** works much better than bare positional descriptions.
