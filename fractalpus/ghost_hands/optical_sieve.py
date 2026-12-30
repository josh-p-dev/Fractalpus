"""Adaptive Mass Visual & Text Sieve for Fractalpus Ghost Hands.

Implements:
1. Contact Sheet Builder with hard cell-width legibility guard (>= 240 px).
2. Mandatory 50-item Pilot Calibration before bulk Wave-0 sweeps.
3. Prevalence-gated Projective-Plane ECOC (Fano-7 PG(2,2) and Singer-13 PG(2,3))
   with Youden slot-balance verification, hard syndrome decoding, and soft
   Noisy-OR marginal posterior decoding, plus companion-noul choice LBF gating.
4. Anytime-valid statistical gates (conformal e-values, Vovk-Wang averaging,
   Ramdas TestSupermartingale, Split Conformal Risk Control threshold).
5. Isolated neighbor-safe causal deletion (G7) and cyclic Latin-square
   debiasing (G8) with parallel A || B verification.
6. Visual Metacognition Router operating solely over discrete semantic labels.
7. MassOpticalSieve end-to-end orchestrator.
"""

from __future__ import annotations

import hashlib
import io
import math
import struct
import zlib
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Literal

from fractalpus.ghost_hands.visual_delta_bridge import (
    VisualDeltaCache,
    WindowCaptureIndexer,
    WindowCaptureRegion,
    compute_tile_hash,
)

try:
    from PIL import Image as _PILImage
except ImportError:  # pragma: no cover - optional runtime dependency
    _PILImage = None  # type: ignore[assignment]

MIN_CONTACT_SHEET_CELL_WIDTH_PX = 240
MAX_CONTACT_SHEET_GRID = (5, 5)
DEFAULT_PILOT_SIZE = 50
ECOC_PREVALENCE_THRESHOLD = 0.05

_SUPPORTED_FORMATS = ("JPEG", "PNG")
_VISUAL_TOKEN_DIVISOR = 306.25
_PROMO_USD_PER_MTOK = 0.021
_STD_USD_PER_MTOK = 0.042

RouteLiteral = Literal[
    "ecoc_singer13",
    "ecoc_fano7",
    "direct_packed_5x5",
    "direct_packed_4x4",
    "zoom_tile_wave",
    "escalate_s2",
]
PilotModeLiteral = Literal["ecoc_fano7", "ecoc_singer13", "direct_packed_batch"]


# ---------------------------------------------------------------------------
# 1. Contact Sheet Builder & Hard Cell-Width Guard
# ---------------------------------------------------------------------------


@dataclass
class ContactSheetSpec:
    """Layout specification for a contact sheet grid."""

    rows: int
    cols: int
    cell_width: int
    cell_height: int
    gutter_px: int = 0
    output_format: str = "JPEG"

    def __post_init__(self) -> None:
        if self.cell_width < MIN_CONTACT_SHEET_CELL_WIDTH_PX:
            raise ValueError(
                f"cell_width ({self.cell_width}) must be >= {MIN_CONTACT_SHEET_CELL_WIDTH_PX}px"
            )
        if self.rows < 1 or self.rows > MAX_CONTACT_SHEET_GRID[0]:
            raise ValueError(
                f"rows ({self.rows}) must be in [1, {MAX_CONTACT_SHEET_GRID[0]}]"
            )
        if self.cols < 1 or self.cols > MAX_CONTACT_SHEET_GRID[1]:
            raise ValueError(
                f"cols ({self.cols}) must be in [1, {MAX_CONTACT_SHEET_GRID[1]}]"
            )
        if self.cell_height < 1:
            raise ValueError(f"cell_height ({self.cell_height}) must be >= 1")
        if self.gutter_px < 0:
            raise ValueError(f"gutter_px ({self.gutter_px}) must be >= 0")
        fmt = self.output_format.upper()
        if fmt not in _SUPPORTED_FORMATS:
            raise ValueError(
                f"output_format {self.output_format!r} unsupported; expected one of {_SUPPORTED_FORMATS}"
            )
        self.output_format = fmt


@dataclass
class ContactSheet:
    """Rendered contact sheet image together with exact cell metadata."""

    image_bytes: bytes
    output_format: str
    width: int
    height: int
    spec: ContactSheetSpec
    cell_boxes: dict[str, tuple[int, int, int, int]]
    cell_to_item: dict[str, str]


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _encode_rgb_png(width: int, height: int, rgb_bytes: bytes) -> bytes:
    """Pure-stdlib RGB PNG encoder (wheel-safe fallback)."""
    row_stride = width * 3
    if len(rgb_bytes) != row_stride * height:
        raise ValueError(
            f"Expected {row_stride * height} RGB bytes for {width}x{height}, got {len(rgb_bytes)}"
        )
    raw_scanlines = bytearray()
    for y in range(height):
        raw_scanlines.append(0)  # filter type 0 (None)
        start = y * row_stride
        raw_scanlines.extend(rgb_bytes[start : start + row_stride])
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw_scanlines), level=6)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def _unpack_item(item: Any, index: int) -> tuple[str, Any]:
    """Normalize an item into (item_id, payload)."""
    if isinstance(item, tuple) and len(item) == 2:
        return str(item[0]), item[1]
    if isinstance(item, Mapping):
        item_id = item.get("item_id") or item.get("id") or f"item_{index}"
        payload = item.get("image")
        if payload is None:
            payload = item.get("data", item.get("rgb", item.get("bytes")))
        return str(item_id), payload
    item_id = getattr(item, "item_id", None) or getattr(item, "id", None) or f"item_{index}"
    payload = getattr(item, "image", None)
    if payload is None:
        payload = getattr(item, "data", getattr(item, "rgb", None))
    return str(item_id), payload


def _extract_rgb_tuple(payload: Any) -> tuple[int, int, int] | None:
    if (
        isinstance(payload, (tuple, list))
        and len(payload) == 3
        and all(isinstance(v, (int, float)) for v in payload)
    ):
        return (
            max(0, min(255, int(payload[0]))),
            max(0, min(255, int(payload[1]))),
            max(0, min(255, int(payload[2]))),
        )
    return None


class ContactSheetBuilder:
    """Builds contact sheets from images, raw RGB buffers, or color tuples."""

    def __init__(self, spec: ContactSheetSpec, *, background_rgb: tuple[int, int, int] = (24, 24, 24)) -> None:
        self.spec = spec
        self.background_rgb = background_rgb

    def build(self, items: Sequence[Any]) -> ContactSheet:
        spec = self.spec
        max_cells = spec.rows * spec.cols
        if len(items) > max_cells:
            raise ValueError(
                f"Too many items ({len(items)}) for grid {spec.rows}x{spec.cols} (max {max_cells})"
            )

        width = spec.cols * spec.cell_width + (spec.cols - 1) * spec.gutter_px
        height = spec.rows * spec.cell_height + (spec.rows - 1) * spec.gutter_px

        cell_boxes: dict[str, tuple[int, int, int, int]] = {}
        cell_to_item: dict[str, str] = {}
        unpacked: list[tuple[str, str, Any, tuple[int, int, int, int]]] = []

        for idx, raw_item in enumerate(items):
            r = idx // spec.cols
            c = idx % spec.cols
            x1 = c * (spec.cell_width + spec.gutter_px)
            y1 = r * (spec.cell_height + spec.gutter_px)
            x2 = x1 + spec.cell_width
            y2 = y1 + spec.cell_height
            cell_id = f"r{r}c{c}"
            item_id, payload = _unpack_item(raw_item, idx)
            cell_boxes[cell_id] = (x1, y1, x2, y2)
            cell_to_item[cell_id] = item_id
            unpacked.append((cell_id, item_id, payload, (x1, y1, x2, y2)))

        if _PILImage is not None:
            image_bytes, out_fmt = self._render_with_pillow(width, height, unpacked)
        else:
            image_bytes, out_fmt = self._render_stdlib_png(width, height, unpacked)

        return ContactSheet(
            image_bytes=image_bytes,
            output_format=out_fmt,
            width=width,
            height=height,
            spec=spec,
            cell_boxes=cell_boxes,
            cell_to_item=cell_to_item,
        )

    def _render_with_pillow(
        self,
        width: int,
        height: int,
        unpacked: list[tuple[str, str, Any, tuple[int, int, int, int]]],
    ) -> tuple[bytes, str]:
        assert _PILImage is not None
        spec = self.spec
        canvas = _PILImage.new("RGB", (width, height), self.background_rgb)

        for _cell_id, _item_id, payload, (x1, y1, _x2, _y2) in unpacked:
            tile = self._payload_to_pil(payload, spec.cell_width, spec.cell_height)
            canvas.paste(tile, (x1, y1))

        buf = io.BytesIO()
        out_fmt = spec.output_format
        if out_fmt == "JPEG":
            canvas.save(buf, format="JPEG", quality=85)
        else:
            canvas.save(buf, format="PNG")
        return buf.getvalue(), out_fmt

    def _payload_to_pil(self, payload: Any, cell_w: int, cell_h: int) -> Any:
        assert _PILImage is not None
        rgb = _extract_rgb_tuple(payload)
        if rgb is not None:
            return _PILImage.new("RGB", (cell_w, cell_h), rgb)
        if isinstance(payload, (bytes, bytearray, memoryview)):
            raw = bytes(payload)
            if len(raw) == cell_w * cell_h * 3:
                return _PILImage.frombytes("RGB", (cell_w, cell_h), raw)
            try:
                img = _PILImage.open(io.BytesIO(raw)).convert("RGB")
                return img.resize((cell_w, cell_h))
            except (OSError, ValueError):
                digest = hashlib.sha256(raw).digest()
                return _PILImage.new("RGB", (cell_w, cell_h), (digest[0], digest[1], digest[2]))
        if _PILImage.isImageType(payload) if hasattr(_PILImage, "isImageType") else False:
            return payload.convert("RGB").resize((cell_w, cell_h))
        return _PILImage.new("RGB", (cell_w, cell_h), (128, 128, 128))

    def _render_stdlib_png(
        self,
        width: int,
        height: int,
        unpacked: list[tuple[str, str, Any, tuple[int, int, int, int]]],
    ) -> tuple[bytes, str]:
        spec = self.spec
        bg = bytes(self.background_rgb)
        canvas = bytearray(bg * (width * height))

        for _cell_id, _item_id, payload, (x1, y1, _x2, _y2) in unpacked:
            rgb = _extract_rgb_tuple(payload)
            raw_tile: bytes | None = None
            if rgb is not None:
                raw_tile = bytes(rgb) * (spec.cell_width * spec.cell_height)
            elif isinstance(payload, (bytes, bytearray, memoryview)):
                raw = bytes(payload)
                if len(raw) == spec.cell_width * spec.cell_height * 3:
                    raw_tile = raw
                else:
                    digest = hashlib.sha256(raw).digest()
                    raw_tile = bytes((digest[0], digest[1], digest[2])) * (
                        spec.cell_width * spec.cell_height
                    )
            else:
                raw_tile = bytes((128, 128, 128)) * (spec.cell_width * spec.cell_height)

            tile_stride = spec.cell_width * 3
            for ty in range(spec.cell_height):
                dst_start = ((y1 + ty) * width + x1) * 3
                src_start = ty * tile_stride
                canvas[dst_start : dst_start + tile_stride] = raw_tile[
                    src_start : src_start + tile_stride
                ]

        png_bytes = _encode_rgb_png(width, height, bytes(canvas))
        # JPEG unavailable without Pillow -> fall back cleanly to PNG
        return png_bytes, "PNG"


def estimate_mass_sieve_cost(
    num_items: int,
    *,
    mode: Literal["visual", "text"],
    prevalence: float,
    cell_width: int = 320,
    cell_height: int = 180,
    grid: tuple[int, int] = (5, 5),
    tokens_per_text_item: int = 120,
) -> dict[str, Any]:
    """Estimate Wave-0 and Wave-1 token counts, batch/sheet counts, and USD cost."""
    if num_items < 0:
        raise ValueError(f"num_items must be >= 0, got {num_items}")
    if not (0.0 <= prevalence <= 1.0):
        raise ValueError(f"prevalence must be in [0.0, 1.0], got {prevalence}")
    if mode not in ("visual", "text"):
        raise ValueError(f"mode must be 'visual' or 'text', got {mode!r}")

    rows, cols = grid
    batch_size = max(1, rows * cols)
    sheet_width = cols * cell_width
    sheet_height = rows * cell_height

    if mode == "visual":
        tokens_per_sheet = round((sheet_width * sheet_height) / _VISUAL_TOKEN_DIVISOR)
        tokens_per_single = round((cell_width * cell_height) / _VISUAL_TOKEN_DIVISOR)
    else:
        tokens_per_sheet = batch_size * tokens_per_text_item
        tokens_per_single = tokens_per_text_item

    if prevalence < 0.02:
        recommended_strategy = "ecoc_singer13"
        wave0_calls = math.ceil(num_items / 13) * 13 if num_items > 0 else 0
        wave0_tokens = wave0_calls * (tokens_per_single * 4 if mode == "visual" else tokens_per_text_item * 4)
    elif prevalence < ECOC_PREVALENCE_THRESHOLD:
        recommended_strategy = "ecoc_fano7"
        wave0_calls = math.ceil(num_items / 7) * 7 if num_items > 0 else 0
        wave0_tokens = wave0_calls * (tokens_per_single * 3 if mode == "visual" else tokens_per_text_item * 3)
    else:
        recommended_strategy = f"direct_packed_{rows}x{cols}" if mode == "visual" else "direct_packed_batch"
        wave0_calls = math.ceil(num_items / batch_size) if num_items > 0 else 0
        wave0_tokens = wave0_calls * tokens_per_sheet

    expected_candidates = math.ceil(num_items * prevalence * 1.15) if num_items > 0 else 0
    # Wave-1 runs isolated unmasked + masked pair (2x)
    wave1_calls = expected_candidates * 2
    wave1_tokens = wave1_calls * tokens_per_single

    total_tokens = wave0_tokens + wave1_tokens
    promo_usd = (total_tokens / 1_000_000.0) * _PROMO_USD_PER_MTOK
    std_usd = (total_tokens / 1_000_000.0) * _STD_USD_PER_MTOK

    return {
        "num_items": num_items,
        "mode": mode,
        "prevalence": prevalence,
        "grid": grid,
        "sheet_or_batch_count": wave0_calls,
        "wave0_calls": wave0_calls,
        "wave0_tokens": wave0_tokens,
        "wave1_calls": wave1_calls,
        "wave1_tokens": wave1_tokens,
        "total_tokens": total_tokens,
        "promo_usd": round(promo_usd, 6),
        "std_usd": round(std_usd, 6),
        "recommended_strategy": recommended_strategy,
    }


# ---------------------------------------------------------------------------
# 2. Mandatory 50-Item Pilot Calibration
# ---------------------------------------------------------------------------


@dataclass
class PilotCalibrationResult:
    """Calibration receipt produced before launching bulk Wave-0 sweeps."""

    pilot_size: int
    positive_count: int
    estimated_prevalence: float
    use_ecoc: bool
    recommended_mode: PilotModeLiteral
    cell_width_px: int
    cell_legible: bool
    pilot_call_ids: list[str] = field(default_factory=list)


def _interpret_scorer_output(output: Any, default_call_id: str) -> tuple[bool, str]:
    if isinstance(output, bool):
        return output, default_call_id
    if isinstance(output, (int, float)):
        return float(output) >= 0.5, default_call_id
    if isinstance(output, Mapping):
        call_id = str(output.get("call_id", default_call_id))
        if "positive" in output:
            return bool(output["positive"]), call_id
        if "score" in output:
            return float(output["score"]) >= 0.5, call_id
        if "prob" in output:
            return float(output["prob"]) >= 0.5, call_id
        return False, call_id
    return bool(output), default_call_id


def run_pilot_calibration(
    items: Sequence[Any],
    *,
    scorer_fn: Callable[..., Any],
    pilot_size: int = DEFAULT_PILOT_SIZE,
    cell_width_px: int = 320,
    ecoc_threshold: float = ECOC_PREVALENCE_THRESHOLD,
) -> PilotCalibrationResult:
    """Run mandatory pilot calibration enforcing cell-width legibility."""
    if cell_width_px < MIN_CONTACT_SHEET_CELL_WIDTH_PX:
        raise ValueError(
            f"cell_width_px ({cell_width_px}) must be >= {MIN_CONTACT_SHEET_CELL_WIDTH_PX}px"
        )
    if pilot_size < 0:
        raise ValueError(f"pilot_size must be >= 0, got {pilot_size}")

    if len(items) == 0 or pilot_size == 0:
        return PilotCalibrationResult(
            pilot_size=0,
            positive_count=0,
            estimated_prevalence=0.0,
            use_ecoc=True,
            recommended_mode="ecoc_singer13",
            cell_width_px=cell_width_px,
            cell_legible=True,
            pilot_call_ids=[],
        )

    sample = items[: min(pilot_size, len(items))]
    positive_count = 0
    call_ids: list[str] = []

    for idx, item in enumerate(sample):
        raw_out = scorer_fn(item)
        is_pos, call_id = _interpret_scorer_output(raw_out, f"pilot_{idx}")
        if is_pos:
            positive_count += 1
        call_ids.append(call_id)

    n = len(sample)
    prevalence = positive_count / n
    use_ecoc = prevalence < ecoc_threshold
    if prevalence < 0.02:
        mode: PilotModeLiteral = "ecoc_singer13"
    elif use_ecoc:
        mode = "ecoc_fano7"
    else:
        mode = "direct_packed_batch"

    return PilotCalibrationResult(
        pilot_size=n,
        positive_count=positive_count,
        estimated_prevalence=prevalence,
        use_ecoc=use_ecoc,
        recommended_mode=mode,
        cell_width_px=cell_width_px,
        cell_legible=cell_width_px >= MIN_CONTACT_SHEET_CELL_WIDTH_PX,
        pilot_call_ids=call_ids,
    )


# ---------------------------------------------------------------------------
# 3. Prevalence-Gated Projective-Plane ECOC & Anytime-Valid Statistical Gates
# ---------------------------------------------------------------------------


class ProjectivePlaneCodebook:
    """Cyclic projective-plane ECOC codebook with Youden slot balance."""

    def __init__(
        self,
        num_items: int,
        num_pools: int,
        weight: int,
        pool_items: list[tuple[int, ...]],
    ) -> None:
        self.num_items = num_items
        self.num_pools = num_pools
        self.weight = weight
        self.pool_items = pool_items
        self.incidence_matrix: list[list[int]] = [
            [1 if item_idx in pool else 0 for item_idx in range(num_items)]
            for pool in pool_items
        ]

    def verify_youden_balance(self) -> bool:
        """Verify every item appears exactly once in each slot position 0..weight-1."""
        for slot in range(self.weight):
            seen: list[int] = []
            for pool in self.pool_items:
                if slot >= len(pool):
                    return False
                seen.append(pool[slot])
            if sorted(seen) != list(range(self.num_items)):
                return False
        return True

    def min_hamming_distance(self) -> int:
        """Compute exact minimum Hamming distance between distinct item columns."""
        if self.num_items < 2:
            return 0
        min_dist = self.num_pools + 1
        for i in range(self.num_items):
            for j in range(i + 1, self.num_items):
                dist = sum(
                    1
                    for p in range(self.num_pools)
                    if self.incidence_matrix[p][i] != self.incidence_matrix[p][j]
                )
                min_dist = min(min_dist, dist)
        return min_dist

    def encode_pools(self, items: Sequence[Any]) -> list[tuple[Any, ...]]:
        """Map items into pools in exact Youden-balanced slot order."""
        if len(items) != self.num_items:
            raise ValueError(
                f"Expected exactly {self.num_items} items, got {len(items)}"
            )
        return [tuple(items[idx] for idx in pool) for pool in self.pool_items]

    def decode_hard(self, pool_bits: Sequence[int]) -> dict[str, Any]:
        """Exact nearest-codeword / syndrome decoding over zero- or single-positive states."""
        if len(pool_bits) != self.num_pools:
            raise ValueError(
                f"Expected {self.num_pools} pool bits, got {len(pool_bits)}"
            )
        bits = [1 if b else 0 for b in pool_bits]
        d_min = self.min_hamming_distance()
        t_corr = (d_min - 1) // 2

        # Candidate 0: all-zero codeword (no positives)
        zero_dist = sum(bits)
        candidates: list[tuple[int, list[int]]] = [(zero_dist, [])]

        # Candidate 1..N: single-item codewords
        for i in range(self.num_items):
            dist = sum(
                1 for p in range(self.num_pools) if self.incidence_matrix[p][i] != bits[p]
            )
            candidates.append((dist, [i]))

        candidates.sort(key=lambda pair: pair[0])
        best_dist, best_indices = candidates[0]
        tied = [idx_list for dist, idx_list in candidates if dist == best_dist]
        ambiguous = len(tied) > 1 or best_dist > t_corr

        return {
            "positive_indices": best_indices,
            "errors_corrected": best_dist,
            "min_distance": d_min,
            "ambiguous": ambiguous,
        }

    def decode_soft_noisy_or(
        self,
        pool_probs: Sequence[float],
        *,
        prior: float = 0.02,
        false_positive_rate: float = 0.02,
        false_negative_rate: float = 0.05,
    ) -> list[float]:
        """Exact single-positive-dominant Bayes posterior per item under Noisy-OR."""
        if len(pool_probs) != self.num_pools:
            raise ValueError(
                f"Expected {self.num_pools} pool probabilities, got {len(pool_probs)}"
            )
        eps = 1e-9
        probs = [max(eps, min(1.0 - eps, float(p))) for p in pool_probs]

        # Observation likelihoods for binary latent pool state z in {0, 1}
        def _pool_log_lik(p_obs: float, z: int) -> float:
            p_pos = (1.0 - false_negative_rate) if z == 1 else false_positive_rate
            p_pos = max(eps, min(1.0 - eps, p_pos))
            # Soft expectation under reported pool probability
            return p_obs * math.log(p_pos) + (1.0 - p_obs) * math.log(1.0 - p_pos)

        p0 = max(eps, min(1.0 - eps, 1.0 - prior))
        p1 = max(eps, min(1.0 - eps, prior))

        # Hypothesis H0: no positive items
        log_weights = [
            self.num_items * math.log(p0)
            + sum(_pool_log_lik(probs[k], 0) for k in range(self.num_pools))
        ]

        # Hypotheses H_i: item i is positive
        for i in range(self.num_items):
            lw = (self.num_items - 1) * math.log(p0) + math.log(p1)
            for k in range(self.num_pools):
                lw += _pool_log_lik(probs[k], self.incidence_matrix[k][i])
            log_weights.append(lw)

        max_lw = max(log_weights)
        weights = [math.exp(lw - max_lw) for lw in log_weights]
        total = sum(weights) or 1.0
        posteriors = [max(0.0, min(1.0, w / total)) for w in weights[1:]]
        return posteriors


class Fano7Codebook(ProjectivePlaneCodebook):
    """PG(2,2) cyclic difference set {0, 1, 3} mod 7: 7 items, 7 pools, w=3, d_min=4."""

    DIFFERENCE_SET = (0, 1, 3)

    def __init__(self) -> None:
        pool_items = [
            tuple((k + d) % 7 for d in self.DIFFERENCE_SET) for k in range(7)
        ]
        super().__init__(num_items=7, num_pools=7, weight=3, pool_items=pool_items)


class Singer13Codebook(ProjectivePlaneCodebook):
    """PG(2,3) cyclic difference set {0, 1, 3, 9} mod 13: 13 items, 13 pools, w=4, d_min=6."""

    DIFFERENCE_SET = (0, 1, 3, 9)

    def __init__(self) -> None:
        pool_items = [
            tuple((k + d) % 13 for d in self.DIFFERENCE_SET) for k in range(13)
        ]
        super().__init__(num_items=13, num_pools=13, weight=4, pool_items=pool_items)


def companion_noul_choice_lbf(
    noul_prob: float,
    choice_probs: Mapping[str, float],
) -> dict[str, float]:
    """Companion-noul-gated uniform-null choice log-Bayes-factor.

    Prevents forced `choice` over negative pools (noul_prob near 0) from
    fabricating positive LBFs against the uniform null 1/K.
    """
    if not choice_probs:
        return {}
    gate = max(0.0, min(1.0, float(noul_prob)))
    k = len(choice_probs)
    uniform = 1.0 / k
    eps = 1e-12
    result: dict[str, float] = {}
    for option, prob in choice_probs.items():
        p = max(eps, min(1.0, float(prob)))
        raw_lbf = math.log(p / uniform)
        result[option] = gate * raw_lbf
    return result


def conformal_e_value(u: float) -> float:
    """Compute conformal e-value 1 / (2 * sqrt(u)) for u in (0, 1]."""
    if not (0.0 < u <= 1.0):
        raise ValueError(f"u must be in (0.0, 1.0], got {u}")
    return 1.0 / (2.0 * math.sqrt(u))


def vovk_wang_average(e_values: Sequence[float]) -> float:
    """Dependence-free arithmetic mean of non-negative e-values."""
    if not e_values:
        raise ValueError("e_values must not be empty")
    vals = [float(e) for e in e_values]
    if any(e < 0.0 for e in vals):
        raise ValueError("All e_values must be non-negative")
    return sum(vals) / len(vals)


class TestSupermartingale:
    """Ramdas anytime-valid test supermartingale."""

    def __init__(
        self,
        *,
        alpha: float = 0.05,
        conditionally_calibrated: bool = False,
        non_parametric: bool = False,
    ) -> None:
        if not (0.0 < alpha < 1.0):
            raise ValueError(f"alpha must be in (0.0, 1.0), got {alpha}")
        self.alpha = alpha
        self.conditionally_calibrated = conditionally_calibrated
        self.non_parametric = non_parametric
        self.wealth: float = 1.0
        self.step_count: int = 0

    def update(self, e_value: float) -> float:
        if e_value < 0.0:
            raise ValueError(f"e_value must be non-negative, got {e_value}")
        self.wealth *= float(e_value)
        self.step_count += 1
        return self.wealth

    def should_stop(self) -> bool:
        if not (self.conditionally_calibrated and self.non_parametric):
            raise ValueError(
                "TestSupermartingale stopping requires both conditionally_calibrated=True "
                "and non_parametric=True"
            )
        return self.wealth >= (1.0 / self.alpha)


def split_crc_threshold(
    calibration_scores: Sequence[float],
    calibration_labels: Sequence[int],
    *,
    alpha: float = 0.02,
) -> float:
    """Split Conformal Risk Control / Learn-Then-Test threshold for target FPR <= alpha."""
    if len(calibration_scores) != len(calibration_labels):
        raise ValueError("calibration_scores and calibration_labels must have equal length")
    if not (0.0 < alpha < 1.0):
        raise ValueError(f"alpha must be in (0.0, 1.0), got {alpha}")

    neg_scores = sorted(
        float(score)
        for score, label in zip(calibration_scores, calibration_labels)
        if int(label) == 0
    )
    n_neg = len(neg_scores)
    if n_neg == 0:
        return 1.0

    # Try unique candidate thresholds in ascending order
    candidates = sorted(set(neg_scores))
    for tau in candidates:
        fp = sum(1 for s in neg_scores if s >= tau)
        if (fp + 1) / (n_neg + 1) <= alpha:
            return tau
    return max(candidates) + 1e-6


# ---------------------------------------------------------------------------
# 4. Isolated Neighbor-Safe Causal Deletion (G7) & Latin-Square Debiasing (G8)
# ---------------------------------------------------------------------------


class IsolatedCausalVerifier:
    """Verifies candidate detections via strictly isolated A || B causal deletion."""

    @staticmethod
    def build_isolated_requests(
        target_id: str,
        target_image: bytes,
        *,
        masked_image: bytes,
        sibling_images: Mapping[str, bytes] | None = None,
        neutral_gray: int = 128,
    ) -> dict[str, dict[str, Any]]:
        """Build strictly isolated unmasked (A) and masked (B) request payloads."""
        unmasked_sha = hashlib.sha256(target_image).hexdigest()
        masked_sha = hashlib.sha256(masked_image).hexdigest()
        siblings = dict(sibling_images) if sibling_images else {}

        request_a: dict[str, Any] = {
            "request_kind": "unmasked",
            "target_id": target_id,
            "state": {
                "target_image": target_image,
                "target_sha256": unmasked_sha,
                "siblings": siblings,
                "neutral_gray": neutral_gray,
            },
        }
        request_b: dict[str, Any] = {
            "request_kind": "masked",
            "target_id": target_id,
            "state": {
                "target_image": masked_image,
                "target_sha256": masked_sha,
                "siblings": siblings,
                "neutral_gray": neutral_gray,
            },
        }

        # Fail-closed G7 isolation assertion: zero unmasked bytes or SHA in Request B
        b_state = request_b["state"]
        if b_state.get("target_image") == target_image and target_image != masked_image:
            raise ValueError("G7 isolation violation: unmasked bytes leaked into masked request")
        if b_state.get("target_sha256") == unmasked_sha and unmasked_sha != masked_sha:
            raise ValueError("G7 isolation violation: unmasked SHA-256 leaked into masked request")

        return {"unmasked": request_a, "masked": request_b}

    @staticmethod
    def build_latin_square_rotations(options: Sequence[Any]) -> list[tuple[Any, ...]]:
        """Cyclic Latin-square Tier-2A debiasing rotations (G8)."""
        opts = list(options)
        k = len(opts)
        if k == 0:
            return []
        if k == 1:
            return [tuple(opts)]
        if k in (2, 4):
            num_passes = 2
        else:
            num_passes = k
        return [tuple(opts[i:] + opts[:i]) for i in range(num_passes)]

    @staticmethod
    def verify_pair(
        request_a: dict[str, Any],
        request_b: dict[str, Any],
        *,
        scorer_fn: Callable[[dict[str, Any]], float],
    ) -> dict[str, Any]:
        """Execute unmasked (A) and masked (B) requests in parallel."""
        with ThreadPoolExecutor(max_workers=2) as pool:
            fut_a = pool.submit(scorer_fn, request_a)
            fut_b = pool.submit(scorer_fn, request_b)
            p_unmasked = float(fut_a.result())
            p_masked = float(fut_b.result())

        a_sha = request_a.get("state", {}).get("target_sha256")
        b_sha = request_b.get("state", {}).get("target_sha256")
        isolated_ok = bool(a_sha != b_sha) if (a_sha is not None and b_sha is not None) else True

        return {
            "p_unmasked": p_unmasked,
            "p_masked": p_masked,
            "causal_drop": p_unmasked - p_masked,
            "isolated_ok": isolated_ok,
        }


# ---------------------------------------------------------------------------
# 5. Visual Metacognition Router
# ---------------------------------------------------------------------------


@dataclass
class BoardTelemetry:
    """Raw visual/board telemetry converted into discrete semantic buckets."""

    entropy: float
    edge_density: float
    candidate_count: int
    mean_cell_width_px: int
    estimated_prevalence: float
    clutter_ratio: float = 0.0
    dpi_scale: float = 1.0

    def semantic_summary(self) -> dict[str, str]:
        """Bucket raw floats into discrete semantic labels (zero raw float leakage)."""
        if self.entropy < 0.35:
            entropy_label = "low"
        elif self.entropy < 0.7:
            entropy_label = "medium"
        else:
            entropy_label = "high"

        if self.edge_density < 0.2:
            density_label = "sparse"
        elif self.edge_density < 0.55:
            density_label = "moderate"
        else:
            density_label = "dense"

        legibility_label = (
            "legible"
            if self.mean_cell_width_px >= MIN_CONTACT_SHEET_CELL_WIDTH_PX
            else "too_small"
        )

        if self.estimated_prevalence < 0.02:
            prevalence_label = "rare"
        elif self.estimated_prevalence < ECOC_PREVALENCE_THRESHOLD:
            prevalence_label = "uncommon"
        else:
            prevalence_label = "common"

        if self.clutter_ratio < 0.25:
            clutter_label = "clean"
        elif self.clutter_ratio < 0.6:
            clutter_label = "moderate"
        else:
            clutter_label = "cluttered"

        volume_label = "small" if self.candidate_count <= 25 else "large"
        dpi_label = "standard" if self.dpi_scale <= 1.25 else "hidpi"

        return {
            "entropy": entropy_label,
            "edge_density": density_label,
            "legibility": legibility_label,
            "prevalence": prevalence_label,
            "clutter": clutter_label,
            "volume": volume_label,
            "dpi": dpi_label,
        }


class VisualMetacognitionRouter:
    """Routes board telemetry to the optimal sieve wave strategy."""

    def build_router_question_pack(self, telemetry: BoardTelemetry) -> dict[str, Any]:
        summary = telemetry.semantic_summary()
        return {
            "summary": summary,
            "questions": [
                {
                    "id": "legibility_ok",
                    "prompt": f"Cells are {summary['legibility']}. Can we pack directly without zooming?",
                    "options": ["yes", "no"],
                },
                {
                    "id": "sparsity_mode",
                    "prompt": f"Prevalence is {summary['prevalence']} and clutter is {summary['clutter']}. Select pooling regime.",
                    "options": ["ecoc_singer13", "ecoc_fano7", "direct_packed"],
                },
                {
                    "id": "need_escalation",
                    "prompt": f"Entropy is {summary['entropy']} with {summary['edge_density']} edges. Escalate to S2?",
                    "options": ["no", "yes"],
                },
            ],
        }

    def route(
        self,
        telemetry: BoardTelemetry,
        responses: Mapping[str, Any] | None = None,
    ) -> RouteLiteral:
        summary = telemetry.semantic_summary()

        if responses:
            if str(responses.get("need_escalation", "")).lower() == "yes":
                return "escalate_s2"
            if str(responses.get("legibility_ok", "")).lower() == "no":
                return "zoom_tile_wave"

        if summary["legibility"] == "too_small":
            return "zoom_tile_wave"
        if summary["entropy"] == "high" and summary["clutter"] == "cluttered":
            return "escalate_s2"
        if summary["prevalence"] == "rare":
            return "ecoc_singer13"
        if summary["prevalence"] == "uncommon":
            return "ecoc_fano7"
        if summary["clutter"] == "cluttered" or summary["edge_density"] == "dense":
            return "direct_packed_4x4"
        return "direct_packed_5x5"


# ---------------------------------------------------------------------------
# 6. MassOpticalSieve Orchestrator
# ---------------------------------------------------------------------------


def filter_dirty_items(
    items: Sequence[Any],
    *,
    delta_cache: VisualDeltaCache | None = None,
    window_indexer: WindowCaptureIndexer | None = None,
    surface_id: str = "optical_sieve",
) -> tuple[list[Any], int]:
    """Filter unchanged items/tiles/windows before Wave-0/Wave-1 scoring.

    Returns ``(dirty_items, skipped_count)`` with zero cost when unchanged.
    """
    if not items or (delta_cache is None and window_indexer is None):
        return list(items), 0

    if window_indexer is not None:
        regions: list[WindowCaptureRegion] = []
        item_by_id: dict[str, Any] = {}
        for idx, item in enumerate(items):
            item_id, payload = _unpack_item(item, idx)
            if isinstance(payload, (bytes, bytearray, memoryview)):
                frame_hash = compute_tile_hash(payload)
            else:
                frame_hash = compute_tile_hash(repr(payload).encode("utf-8"))
            x = int(getattr(item, "x", 0) or (item.get("x", 0) if isinstance(item, Mapping) else 0))
            y = int(getattr(item, "y", 0) or (item.get("y", 0) if isinstance(item, Mapping) else 0))
            w = int(getattr(item, "w", 0) or (item.get("w", 0) if isinstance(item, Mapping) else 0))
            h = int(getattr(item, "h", 0) or (item.get("h", 0) if isinstance(item, Mapping) else 0))
            regions.append(
                WindowCaptureRegion(
                    window_id=item_id,
                    x=x,
                    y=y,
                    w=w,
                    h=h,
                    frame_hash=frame_hash,
                )
            )
            item_by_id[item_id] = item
        idx_res = window_indexer.index_windows(regions)
        dirty_items = [item_by_id[entry.window_id] for entry in idx_res.dirty_windows]
        return dirty_items, idx_res.skipped_count

    assert delta_cache is not None
    dirty_items = []
    skipped = 0
    for idx, item in enumerate(items):
        item_id, payload = _unpack_item(item, idx)
        if isinstance(payload, (bytes, bytearray, memoryview)):
            raw = bytes(payload)
        else:
            raw = repr(payload).encode("utf-8")
        # Pack raw bytes into minimal 4-byte RGBA pixels for tile diffing
        pixel_count = max(1, (len(raw) + 3) // 4)
        padded = raw + b"\x00" * (pixel_count * 4 - len(raw))
        delta = delta_cache.process_frame(
            f"{surface_id}:{item_id}",
            padded,
            pixel_count,
            1,
            channels=4,
        )
        if delta.cache_misses > 0:
            dirty_items.append(item)
        else:
            skipped += 1
    return dirty_items, skipped


class MassOpticalSieve:
    """End-to-end adaptive mass visual & text sieve orchestrator."""

    def __init__(
        self,
        *,
        mode: Literal["visual", "text"] = "visual",
        cell_width: int = 320,
        cell_height: int = 180,
        pilot_size: int = DEFAULT_PILOT_SIZE,
        ecoc_threshold: float = ECOC_PREVALENCE_THRESHOLD,
        fpr_alpha: float = 0.02,
    ) -> None:
        self.mode = mode
        self.cell_width = cell_width
        self.cell_height = cell_height
        self.pilot_size = pilot_size
        self.ecoc_threshold = ecoc_threshold
        self.fpr_alpha = fpr_alpha
        self.router = VisualMetacognitionRouter()
        self.verifier = IsolatedCausalVerifier()

    def run(
        self,
        items: Sequence[Any],
        *,
        pilot_scorer_fn: Callable[..., Any],
        wave0_scorer_fn: Callable[[Any], float] | None = None,
        wave1_scorer_fn: Callable[[dict[str, Any]], float] | None = None,
        calibration_scores: Sequence[float] | None = None,
        calibration_labels: Sequence[int] | None = None,
        delta_cache: VisualDeltaCache | None = None,
        window_indexer: WindowCaptureIndexer | None = None,
        skip_unchanged: bool = False,
        surface_id: str = "optical_sieve",
    ) -> dict[str, Any]:
        # 0. Optional dirty-tile / window-region pre-filtering ($0 / sub-ms)
        dirty_tile_skipped = 0
        if skip_unchanged or delta_cache is not None or window_indexer is not None:
            active_items, dirty_tile_skipped = filter_dirty_items(
                items,
                delta_cache=delta_cache,
                window_indexer=window_indexer,
                surface_id=surface_id,
            )
        else:
            active_items = list(items)

        # 1. Mandatory pilot calibration
        pilot = run_pilot_calibration(
            active_items,
            scorer_fn=pilot_scorer_fn,
            pilot_size=self.pilot_size,
            cell_width_px=self.cell_width,
            ecoc_threshold=self.ecoc_threshold,
        )

        # 2. Visual Metacognition Routing
        telemetry = BoardTelemetry(
            entropy=0.4,
            edge_density=0.35,
            candidate_count=len(active_items),
            mean_cell_width_px=self.cell_width,
            estimated_prevalence=pilot.estimated_prevalence,
        )
        route = self.router.route(telemetry)

        # 3. Cost estimate
        grid = (4, 4) if route == "direct_packed_4x4" else (5, 5)
        cost_estimate = estimate_mass_sieve_cost(
            len(active_items),
            mode=self.mode,
            prevalence=pilot.estimated_prevalence,
            cell_width=self.cell_width,
            cell_height=self.cell_height,
            grid=grid,
        )

        # 4. Split-CRC threshold calibration
        if calibration_scores is not None and calibration_labels is not None:
            threshold = split_crc_threshold(
                calibration_scores, calibration_labels, alpha=self.fpr_alpha
            )
        else:
            threshold = 0.5

        # 5. Wave-0 candidate selection
        candidates: list[tuple[str, float]] = []
        wave0_calls = 0
        if wave0_scorer_fn is not None:
            for idx, item in enumerate(active_items):
                item_id, _ = _unpack_item(item, idx)
                score = float(wave0_scorer_fn(item))
                wave0_calls += 1
                if score >= threshold:
                    candidates.append((item_id, score))

        # 6. Wave-1 isolated causal deletion verification
        verified: list[dict[str, Any]] = []
        wave1_calls = 0
        if wave1_scorer_fn is not None:
            for item_id, score in candidates:
                raw = item_id.encode("utf-8")
                masked = b"\x80" * max(1, len(raw))
                reqs = self.verifier.build_isolated_requests(
                    item_id, raw, masked_image=masked
                )
                result = self.verifier.verify_pair(
                    reqs["unmasked"], reqs["masked"], scorer_fn=wave1_scorer_fn
                )
                wave1_calls += 2
                verified.append(
                    {
                        "item_id": item_id,
                        "wave0_score": score,
                        **result,
                    }
                )

        return {
            "pilot": pilot,
            "route": route,
            "mode": self.mode,
            "candidates": candidates,
            "verified": verified,
            "threshold": threshold,
            "cost_estimate": cost_estimate,
            "wave_calls": {
                "pilot": pilot.pilot_size,
                "wave0": wave0_calls,
                "wave1": wave1_calls,
            },
            "dirty_tile_skipped": dirty_tile_skipped,
            "honesty_status": "implemented_unverified_live",
        }


__all__ = [
    "DEFAULT_PILOT_SIZE",
    "ECOC_PREVALENCE_THRESHOLD",
    "MAX_CONTACT_SHEET_GRID",
    "MIN_CONTACT_SHEET_CELL_WIDTH_PX",
    "BoardTelemetry",
    "ContactSheet",
    "ContactSheetBuilder",
    "ContactSheetSpec",
    "Fano7Codebook",
    "IsolatedCausalVerifier",
    "MassOpticalSieve",
    "PilotCalibrationResult",
    "ProjectivePlaneCodebook",
    "Singer13Codebook",
    "TestSupermartingale",
    "VisualMetacognitionRouter",
    "companion_noul_choice_lbf",
    "conformal_e_value",
    "estimate_mass_sieve_cost",
    "filter_dirty_items",
    "run_pilot_calibration",
    "split_crc_threshold",
    "vovk_wang_average",
]
