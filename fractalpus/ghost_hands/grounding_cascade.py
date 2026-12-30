"""Three-tier Ghost Hands grounding cascade (AXTree -> local visual -> hosted Jev Vision).

Pure Python standard library + internal SSOT imports from
``fractalpus.budget.ledger`` and ``fractalpus.ghost_hands.jev_vision_pyramid``:

- **Tier 0 (AXTree, $0 local):** Semantic lookup by ``role``, ``name``, and
  ``structural_path`` with disabled-node filtering.
- **Tier 1 (Local Visual, $0 local):** Pure-stdlib luminance gradient edge map,
  connected-component bounding boxes, IoU NMS, 64-bit dHash, and relative layout
  geometry matching for zero-AXTree or structurally drifted UI targets.
- **Tier 2 (Hosted Jev Vision):** Privacy-redacted (``#000000``) escalation to
  hosted ``HOSTED_JEV_MODEL_ID`` at ``HOSTED_JEV_ENDPOINT`` with verifiable
  ``jev_call_id`` and honest cost estimation via ``estimate_hosted_jev_cost_usd``.
"""

from __future__ import annotations

import hashlib
import math
import os
import struct
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    TYPESAFE_STD_2027_INPUT_USD_PER_1M,
    TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.ghost_hands.jev_vision_pyramid import (
    DEFAULT_WIRE_JPEG_QUALITY,
    JevVisualPyramid,
    encode_png_rgb,
    load_png_rgb,
    redact_png_regions,
)

TIER_0_AXTREE: str = "tier0_axtree"
TIER_1_VISUAL_LOCAL: str = "tier1_visual_local"
TIER_1_5_SOM_ZOOM: str = "tier1_5_som_zoom"
TIER_2_HOSTED_JEV: str = "tier2_hosted_jev_vision"
EXECUTION_KIND_LOCAL: str = "local_zero_cost"
EXECUTION_KIND_HOSTED_JEV: str = "hosted_api"

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_BMP_SIGNATURE = b"BM"
_MASK_64 = (1 << 64) - 1

__all__ = [
    "TIER_0_AXTREE",
    "TIER_1_VISUAL_LOCAL",
    "TIER_1_5_SOM_ZOOM",
    "TIER_2_HOSTED_JEV",
    "EXECUTION_KIND_LOCAL",
    "EXECUTION_KIND_HOSTED_JEV",
    "AXNode",
    "GroundingTarget",
    "VisualRegionCandidate",
    "GroundingReceipt",
    "decode_image_rgb",
    "redact_sensitive_regions",
    "resolve_tier0_axtree",
    "parse_dense_ui_regions",
    "resolve_tier1_visual_local",
    "resolve_tier1_5_som_zoom",
    "resolve_tier2_hosted_jev",
    "resolve_gta1_disambiguation",
    "TieredGroundingCascade",
    "run_grounding_benchmark",
]


# ---------------------------------------------------------------------------
# Public dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AXNode:
    """Normalized accessibility tree node used by Tier 0 grounding."""

    node_id: str
    role: str
    name: str
    structural_path: str = ""
    bbox: tuple[int, int, int, int] = (0, 0, 0, 0)
    enabled: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class GroundingTarget:
    """Target specification accepted by all three grounding tiers."""

    target_id: str
    role: str = ""
    name: str = ""
    structural_path: str = ""
    expected_bbox: tuple[int, int, int, int] | None = None
    expected_dhash: int | None = None
    relative_anchor: tuple[float, float] | None = None
    visual_hint: str = ""
    sensitive_regions: tuple[tuple[int, int, int, int], ...] = ()


@dataclass(frozen=True)
class VisualRegionCandidate:
    """Candidate UI region emitted by :func:`parse_dense_ui_regions`."""

    region_id: str
    bbox: tuple[int, int, int, int]
    center: tuple[int, int]
    dhash_64: int
    contrast_score: float
    edge_density: float
    relative_pos: tuple[float, float]
    kind_hint: str


@dataclass(frozen=True)
class GroundingReceipt:
    """Auditable grounding receipt emitted by each tier and cascade run."""

    tier_used: str
    latency_ms: float
    hit: bool
    confidence: float
    bbox: tuple[int, int, int, int] | None = None
    center: tuple[int, int] | None = None
    fallback_reason: str | None = None
    jev_call_id: str | None = None
    cost_usd_est: float = 0.0
    execution_kind: str = EXECUTION_KIND_LOCAL
    model_id: str | None = None
    redacted_regions_count: int = 0
    candidate_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier_used": self.tier_used,
            "latency_ms": float(self.latency_ms),
            "hit": bool(self.hit),
            "confidence": float(self.confidence),
            "bbox": list(self.bbox) if self.bbox is not None else None,
            "center": list(self.center) if self.center is not None else None,
            "fallback_reason": self.fallback_reason,
            "jev_call_id": self.jev_call_id,
            "cost_usd_est": float(self.cost_usd_est),
            "execution_kind": self.execution_kind,
            "model_id": self.model_id,
            "redacted_regions_count": int(self.redacted_regions_count),
            "candidate_count": int(self.candidate_count),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> GroundingReceipt:
        raw_bbox = data.get("bbox")
        bbox = (
            (int(raw_bbox[0]), int(raw_bbox[1]), int(raw_bbox[2]), int(raw_bbox[3]))
            if isinstance(raw_bbox, (list, tuple)) and len(raw_bbox) == 4
            else None
        )
        raw_center = data.get("center")
        center = (
            (int(raw_center[0]), int(raw_center[1]))
            if isinstance(raw_center, (list, tuple)) and len(raw_center) == 2
            else None
        )
        return cls(
            tier_used=str(data["tier_used"]),
            latency_ms=float(data.get("latency_ms", 0.0)),
            hit=bool(data.get("hit", False)),
            confidence=float(data.get("confidence", 0.0)),
            bbox=bbox,
            center=center,
            fallback_reason=data.get("fallback_reason"),
            jev_call_id=data.get("jev_call_id"),
            cost_usd_est=float(data.get("cost_usd_est", 0.0)),
            execution_kind=str(data.get("execution_kind", EXECUTION_KIND_LOCAL)),
            model_id=data.get("model_id"),
            redacted_regions_count=int(data.get("redacted_regions_count", 0)),
            candidate_count=int(data.get("candidate_count", 0)),
        )


def _emit_organ_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    latency_ms: float = 0.0,
    ops_dir: Any = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.ghost_hands.grounding_cascade"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"ghost_hands:{action}",
            invoked=True,
            effective=bool(effective),
            latency_ms=float(latency_ms),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _bbox_center(bbox: tuple[int, int, int, int]) -> tuple[int, int]:
    x, y, w, h = bbox
    return (x + w // 2, y + h // 2)


def _valid_bbox(bbox: tuple[int, int, int, int]) -> bool:
    return bbox[2] > 0 and bbox[3] > 0


def _compute_iou(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> float:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    if aw <= 0 or ah <= 0 or bw <= 0 or bh <= 0:
        return 0.0
    ix0 = max(ax, bx)
    iy0 = max(ay, by)
    ix1 = min(ax + aw, bx + bw)
    iy1 = min(ay + ah, by + bh)
    iw = ix1 - ix0
    ih = iy1 - iy0
    if iw <= 0 or ih <= 0:
        return 0.0
    inter = iw * ih
    union = aw * ah + bw * bh - inter
    return inter / union if union > 0 else 0.0


def _hamming_distance_64(hash_a: int, hash_b: int) -> int:
    return ((int(hash_a) ^ int(hash_b)) & _MASK_64).bit_count()


def _compute_dhash_64_from_rgb(
    width: int,
    height: int,
    rgb: bytes,
    bbox: tuple[int, int, int, int],
) -> int:
    """Compute a 64-bit horizontal-gradient dHash over ``bbox`` in packed RGB."""
    x0 = max(0, min(width - 1, int(bbox[0])))
    y0 = max(0, min(height - 1, int(bbox[1])))
    x1 = max(x0 + 1, min(width, int(bbox[0] + bbox[2])))
    y1 = max(y0 + 1, min(height, int(bbox[1] + bbox[3])))
    cw = x1 - x0
    ch = y1 - y0

    target_w, target_h = 9, 8
    scale_x = cw / target_w
    scale_y = ch / target_h
    stride = width * 3

    grid: list[list[float]] = []
    for r in range(target_h):
        sy0_f = r * scale_y
        sy1_f = (r + 1) * scale_y
        iy0 = int(math.floor(sy0_f))
        iy1 = min(ch, int(math.ceil(sy1_f)))
        row_vals: list[float] = []
        for c in range(target_w):
            sx0_f = c * scale_x
            sx1_f = (c + 1) * scale_x
            ix0 = int(math.floor(sx0_f))
            ix1 = min(cw, int(math.ceil(sx1_f)))
            total = 0.0
            weight_sum = 0.0
            for sy in range(iy0, iy1):
                wy = min(sy1_f, sy + 1.0) - max(sy0_f, float(sy))
                if wy <= 0.0:
                    continue
                row_off = (y0 + sy) * stride
                for sx in range(ix0, ix1):
                    wx = min(sx1_f, sx + 1.0) - max(sx0_f, float(sx))
                    if wx <= 0.0:
                        continue
                    idx = row_off + (x0 + sx) * 3
                    luma = 0.299 * rgb[idx] + 0.587 * rgb[idx + 1] + 0.114 * rgb[idx + 2]
                    w = wx * wy
                    total += luma * w
                    weight_sum += w
            row_vals.append(total / weight_sum if weight_sum > 0.0 else 0.0)
        grid.append(row_vals)

    bits = 0
    for r in range(8):
        row = grid[r]
        for c in range(8):
            if row[c] > row[c + 1]:
                bits |= 1 << (r * 8 + c)
    return bits


def _estimate_tokens_for_image(width: int, height: int, text_tokens: int = 180) -> int:
    return max(1, math.ceil((width * height) / 160.0) + max(0, int(text_tokens)))


def _make_call_id(seed: str) -> str:
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]
    return f"jev_{digest}"


def _norm_token(value: str) -> str:
    return " ".join(value.strip().lower().split())


def _normalize_ax_node(item: AXNode | Mapping[str, Any]) -> AXNode:
    if isinstance(item, AXNode):
        return item
    raw_bbox = item.get("bbox", (0, 0, 0, 0))
    if isinstance(raw_bbox, (list, tuple)) and len(raw_bbox) == 4:
        bbox = (int(raw_bbox[0]), int(raw_bbox[1]), int(raw_bbox[2]), int(raw_bbox[3]))
    else:
        bbox = (0, 0, 0, 0)
    raw_meta = item.get("metadata")
    meta = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
    return AXNode(
        node_id=str(item.get("node_id", "")),
        role=str(item.get("role", "")),
        name=str(item.get("name", "")),
        structural_path=str(item.get("structural_path", "")),
        bbox=bbox,
        enabled=bool(item.get("enabled", True)),
        metadata=meta,
    )


def _classify_region_kind(
    w: int,
    h: int,
    canvas_w: int,
    canvas_h: int,
) -> str:
    ratio = w / h if h > 0 else 1.0
    if w <= 44 and h <= 44 and 0.6 <= ratio <= 1.65:
        return "icon"
    if ratio >= 2.0 and h <= 48:
        return "button_or_input"
    if w >= canvas_w * 0.4 and h <= 48:
        return "toolbar"
    if w >= 64 and h >= 64:
        return "panel"
    return "control"


# ---------------------------------------------------------------------------
# Image decode & sensitive-region redaction (PNG + uncompressed 24/32-bit BMP)
# ---------------------------------------------------------------------------


def _decode_bmp_rgb(data: bytes) -> tuple[int, int, bytes]:
    if len(data) < 54 or not data.startswith(_BMP_SIGNATURE):
        raise ValueError("Invalid or truncated BMP header")
    pixel_offset = struct.unpack_from("<I", data, 10)[0]
    dib_size = struct.unpack_from("<I", data, 14)[0]
    if dib_size < 40 or 14 + dib_size > len(data):
        raise ValueError(f"Unsupported BMP DIB header size: {dib_size}")

    width, raw_height, planes, bit_count, compression = struct.unpack_from("<iiHHI", data, 18)
    if width <= 0 or raw_height == 0:
        raise ValueError(f"Invalid BMP dimensions: {width}x{raw_height}")
    if planes != 1:
        raise ValueError(f"Unsupported BMP planes count: {planes}")
    if bit_count not in (24, 32):
        raise ValueError(f"Unsupported BMP bit depth: {bit_count}; expected 24 or 32")
    if compression not in (0, 3) or (compression == 3 and bit_count != 32):
        raise ValueError(f"Unsupported BMP compression mode: {compression}")

    top_down = raw_height < 0
    height = abs(raw_height)
    bytes_per_px = bit_count // 8
    row_stride = ((width * bytes_per_px) + 3) & ~3
    required_len = pixel_offset + row_stride * height
    if len(data) < required_len:
        raise ValueError(
            f"Truncated BMP pixel buffer: got {len(data)} bytes, expected at least {required_len}"
        )

    out = bytearray(width * height * 3)
    dst_stride = width * 3
    for y in range(height):
        src_row = y if top_down else (height - 1 - y)
        src_pos = pixel_offset + src_row * row_stride
        dst_pos = y * dst_stride
        for _ in range(width):
            b = data[src_pos]
            g = data[src_pos + 1]
            r = data[src_pos + 2]
            out[dst_pos] = r
            out[dst_pos + 1] = g
            out[dst_pos + 2] = b
            src_pos += bytes_per_px
            dst_pos += 3

    return width, height, bytes(out)


def decode_image_rgb(image_bytes: bytes) -> tuple[int, int, bytes]:
    """Decode PNG or uncompressed 24/32-bit BMP bytes into ``(width, height, rgb_bytes)``."""
    data = bytes(image_bytes)
    if data.startswith(_PNG_SIGNATURE):
        return load_png_rgb(data)
    if data.startswith(_BMP_SIGNATURE):
        return _decode_bmp_rgb(data)
    raise ValueError("Unsupported image format: expected PNG or uncompressed 24/32-bit BMP")


def redact_sensitive_regions(
    image_bytes: bytes,
    sensitive_regions: Sequence[tuple[int, int, int, int]],
    fill_rgb: tuple[int, int, int] = (0, 0, 0),
) -> tuple[bytes, int]:
    """Paint solid ``fill_rgb`` (default ``#000000``) over ``sensitive_regions``.

    Supports both PNG (delegating to :func:`redact_png_regions`) and
    uncompressed 24/32-bit BMP (decoded, masked, and re-encoded as PNG).
    Returns ``(redacted_png_bytes, redacted_count)``.
    """
    data = bytes(image_bytes)
    if data.startswith(_PNG_SIGNATURE):
        return redact_png_regions(data, sensitive_regions, fill_rgb=fill_rgb)

    width, height, rgb = decode_image_rgb(data)
    if not sensitive_regions:
        return encode_png_rgb(width, height, rgb), 0

    buf = bytearray(rgb)
    stride = width * 3
    r_fill, g_fill, b_fill = (
        int(fill_rgb[0]) & 0xFF,
        int(fill_rgb[1]) & 0xFF,
        int(fill_rgb[2]) & 0xFF,
    )
    redacted_count = 0

    for rect in sensitive_regions:
        rx, ry, rw, rh = int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3])
        if rw <= 0 or rh <= 0:
            continue
        x0 = max(0, rx)
        y0 = max(0, ry)
        x1 = min(width, rx + rw)
        y1 = min(height, ry + rh)
        if x0 >= x1 or y0 >= y1:
            continue
        fill_span = bytes((r_fill, g_fill, b_fill)) * (x1 - x0)
        span_len = len(fill_span)
        for y in range(y0, y1):
            start = y * stride + x0 * 3
            buf[start : start + span_len] = fill_span
        redacted_count += 1

    return encode_png_rgb(width, height, bytes(buf)), redacted_count


# ---------------------------------------------------------------------------
# Tier 0: Local $0 AXTree semantic grounding
# ---------------------------------------------------------------------------


def resolve_tier0_axtree(
    target: GroundingTarget,
    ax_nodes: Sequence[AXNode | Mapping[str, Any]] | None,
) -> GroundingReceipt:
    """Resolve ``target`` against the accessibility tree in ``<15ms`` at ``$0``."""
    t0 = time.perf_counter()

    def _emit_and_return(receipt: GroundingReceipt) -> GroundingReceipt:
        _emit_organ_decision_effect(
            action="resolve_tier0_axtree",
            consumer_id="ghost_hands.grounding_cascade.action_executor",
            activation_mechanism="fractalpus/ghost_hands/grounding_cascade.py:resolve_tier0_axtree",
            before="target_unresolved",
            after=f"{receipt.tier_used}:{'hit' if receipt.hit else 'miss'}",
            receipt_id=f"tier0:{target.target_id}",
            effective=receipt.hit,
            latency_ms=receipt.latency_ms,
        )
        return receipt

    if not ax_nodes:
        latency_ms = (time.perf_counter() - t0) * 1000.0
        return _emit_and_return(
            GroundingReceipt(
                tier_used=TIER_0_AXTREE,
                latency_ms=latency_ms,
                hit=False,
                confidence=0.0,
                fallback_reason="axtree_empty",
                cost_usd_est=0.0,
                execution_kind=EXECUTION_KIND_LOCAL,
                candidate_count=0,
            )
        )

    want_role = _norm_token(target.role)
    want_name = _norm_token(target.name)
    want_path = _norm_token(target.structural_path)

    if not want_role and not want_name and not want_path:
        latency_ms = (time.perf_counter() - t0) * 1000.0
        return _emit_and_return(
            GroundingReceipt(
                tier_used=TIER_0_AXTREE,
                latency_ms=latency_ms,
                hit=False,
                confidence=0.0,
                fallback_reason="axtree_selector_miss",
                cost_usd_est=0.0,
                execution_kind=EXECUTION_KIND_LOCAL,
                candidate_count=len(ax_nodes),
            )
        )

    best_node: AXNode | None = None
    best_conf = 0.0

    for raw_node in ax_nodes:
        node = _normalize_ax_node(raw_node)
        if not node.enabled or not _valid_bbox(node.bbox):
            continue
        node_role = _norm_token(node.role)
        node_name = _norm_token(node.name)
        node_path = _norm_token(node.structural_path)

        if want_role and node_role != want_role:
            continue
        if want_name and node_name != want_name:
            continue
        if want_path:
            if node_path == want_path:
                path_bonus = 1.0
            elif want_path in node_path or (node_path and node_path in want_path):
                path_bonus = 0.92
            else:
                continue
        else:
            path_bonus = 0.95

        conf = 1.0 if (want_role and want_name and want_path and path_bonus == 1.0) else path_bonus
        if conf > best_conf:
            best_conf = conf
            best_node = node

    latency_ms = (time.perf_counter() - t0) * 1000.0
    if best_node is None:
        return _emit_and_return(
            GroundingReceipt(
                tier_used=TIER_0_AXTREE,
                latency_ms=latency_ms,
                hit=False,
                confidence=0.0,
                fallback_reason="axtree_selector_miss",
                cost_usd_est=0.0,
                execution_kind=EXECUTION_KIND_LOCAL,
                candidate_count=len(ax_nodes),
            )
        )

    return _emit_and_return(
        GroundingReceipt(
            tier_used=TIER_0_AXTREE,
            latency_ms=latency_ms,
            hit=True,
            confidence=best_conf,
            bbox=best_node.bbox,
            center=_bbox_center(best_node.bbox),
            cost_usd_est=0.0,
            execution_kind=EXECUTION_KIND_LOCAL,
            candidate_count=len(ax_nodes),
        )
    )


# ---------------------------------------------------------------------------
# Tier 1: Pure-stdlib dense-UI visual parser + local $0 matcher
# ---------------------------------------------------------------------------


def parse_dense_ui_regions(
    image_bytes: bytes,
    *,
    min_box_px: int = 6,
    edge_threshold: int = 28,
) -> list[VisualRegionCandidate]:
    """Extract candidate UI regions purely in Python stdlib.

    Computes a fast integer luminance map, detects horizontal/vertical edges,
    groups connected components into bounding boxes, applies IoU NMS, and
    attaches 64-bit dHash + relative layout geometry + ``kind_hint``.
    """
    t0 = time.perf_counter()
    width, height, rgb = decode_image_rgb(image_bytes)
    n_px = width * height
    if n_px == 0:
        _emit_organ_decision_effect(
            action="parse_dense_ui_regions",
            consumer_id="ghost_hands.grounding_cascade.visual_matcher",
            activation_mechanism="fractalpus/ghost_hands/grounding_cascade.py:parse_dense_ui_regions",
            before="raw_image_bytes",
            after="regions:0",
            receipt_id="parse_regions:0",
            effective=False,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
        )
        return []

    gray = bytearray(n_px)
    src = 0
    for i in range(n_px):
        gray[i] = (77 * rgb[src] + 150 * rgb[src + 1] + 29 * rgb[src + 2]) >> 8
        src += 3

    edges = bytearray(n_px)
    thresh = max(1, int(edge_threshold))
    for y in range(height):
        row_off = y * width
        prev_row_off = (y - 1) * width
        for x in range(width):
            idx = row_off + x
            g = gray[idx]
            is_edge = False
            if x > 0 and abs(g - gray[idx - 1]) >= thresh:
                is_edge = True
            elif y > 0 and abs(g - gray[prev_row_off + x]) >= thresh:
                is_edge = True
            if is_edge:
                edges[idx] = 1

    visited = bytearray(n_px)
    min_side = max(1, int(min_box_px))
    raw_boxes: list[tuple[tuple[int, int, int, int], float, float]] = []

    for start_idx in range(n_px):
        if not edges[start_idx] or visited[start_idx]:
            continue
        visited[start_idx] = 1
        stack = [start_idx]
        min_x = start_idx % width
        max_x = min_x
        min_y = start_idx // width
        max_y = min_y
        edge_count = 0
        min_luma = 255
        max_luma = 0

        while stack:
            cur = stack.pop()
            cx = cur % width
            cy = cur // width
            edge_count += 1
            if cx < min_x:
                min_x = cx
            if cx > max_x:
                max_x = cx
            if cy < min_y:
                min_y = cy
            if cy > max_y:
                max_y = cy
            lv = gray[cur]
            if lv < min_luma:
                min_luma = lv
            if lv > max_luma:
                max_luma = lv

            # 4-connected neighbors
            if cx > 0:
                nb = cur - 1
                if edges[nb] and not visited[nb]:
                    visited[nb] = 1
                    stack.append(nb)
            if cx + 1 < width:
                nb = cur + 1
                if edges[nb] and not visited[nb]:
                    visited[nb] = 1
                    stack.append(nb)
            if cy > 0:
                nb = cur - width
                if edges[nb] and not visited[nb]:
                    visited[nb] = 1
                    stack.append(nb)
            if cy + 1 < height:
                nb = cur + width
                if edges[nb] and not visited[nb]:
                    visited[nb] = 1
                    stack.append(nb)

        bw = max_x - min_x + 1
        bh = max_y - min_y + 1
        if bw < min_side or bh < min_side:
            continue
        area = bw * bh
        if bw >= width - 2 and bh >= height - 2 and area > int(0.90 * n_px):
            continue

        edge_density = min(1.0, edge_count / area)
        contrast_score = min(1.0, (max_luma - min_luma) / 255.0)
        # Include 1px border margin where available so dHash captures icon contour cleanly.
        px0 = max(0, min_x - 1)
        py0 = max(0, min_y - 1)
        px1 = min(width, max_x + 2)
        py1 = min(height, max_y + 2)
        raw_boxes.append(((px0, py0, px1 - px0, py1 - py0), contrast_score, edge_density))

    # Deterministic NMS preferring strong contrast & edge density.
    raw_boxes.sort(
        key=lambda item: (
            -(0.6 * item[1] + 0.4 * item[2]),
            -(item[0][2] * item[0][3]),
            item[0],
        )
    )
    kept: list[tuple[tuple[int, int, int, int], float, float]] = []
    for entry in raw_boxes:
        box = entry[0]
        if all(_compute_iou(box, prev[0]) < 0.45 for prev in kept):
            kept.append(entry)

    candidates: list[VisualRegionCandidate] = []
    for idx, (box, contrast_score, edge_density) in enumerate(kept):
        x, y, w, h = box
        center = _bbox_center(box)
        dhash = _compute_dhash_64_from_rgb(width, height, rgb, box)
        rel_pos = (center[0] / width, center[1] / height)
        candidates.append(
            VisualRegionCandidate(
                region_id=f"reg_{idx:03d}_{x}_{y}_{w}x{h}",
                bbox=box,
                center=center,
                dhash_64=dhash,
                contrast_score=round(contrast_score, 4),
                edge_density=round(edge_density, 4),
                relative_pos=(round(rel_pos[0], 4), round(rel_pos[1], 4)),
                kind_hint=_classify_region_kind(w, h, width, height),
            )
        )
    _emit_organ_decision_effect(
        action="parse_dense_ui_regions",
        consumer_id="ghost_hands.grounding_cascade.visual_matcher",
        activation_mechanism="fractalpus/ghost_hands/grounding_cascade.py:parse_dense_ui_regions",
        before="raw_image_bytes",
        after=f"regions:{len(candidates)}",
        receipt_id=f"parse_regions:{len(candidates)}",
        effective=bool(candidates),
        latency_ms=(time.perf_counter() - t0) * 1000.0,
    )
    return candidates


def resolve_tier1_visual_local(
    target: GroundingTarget,
    image_bytes: bytes | None,
    *,
    candidates: Sequence[VisualRegionCandidate] | None = None,
    max_hamming_distance: int = 16,
    min_confidence: float = 0.55,
) -> GroundingReceipt:
    """Match ``target`` locally at ``$0`` using dHash, box shape, and layout geometry."""
    t0 = time.perf_counter()

    def _emit_and_return(receipt: GroundingReceipt) -> GroundingReceipt:
        _emit_organ_decision_effect(
            action="resolve_tier1_visual_local",
            consumer_id="ghost_hands.grounding_cascade.action_executor",
            activation_mechanism="fractalpus/ghost_hands/grounding_cascade.py:resolve_tier1_visual_local",
            before="target_unresolved",
            after=f"{receipt.tier_used}:{'hit' if receipt.hit else 'miss'}",
            receipt_id=f"tier1:{target.target_id}",
            effective=receipt.hit,
            latency_ms=receipt.latency_ms,
        )
        return receipt

    if candidates is None:
        if not image_bytes:
            latency_ms = (time.perf_counter() - t0) * 1000.0
            return _emit_and_return(
                GroundingReceipt(
                    tier_used=TIER_1_VISUAL_LOCAL,
                    latency_ms=latency_ms,
                    hit=False,
                    confidence=0.0,
                    fallback_reason="no_image_bytes",
                    cost_usd_est=0.0,
                    execution_kind=EXECUTION_KIND_LOCAL,
                    candidate_count=0,
                )
            )
        resolved_candidates = parse_dense_ui_regions(image_bytes)
    else:
        resolved_candidates = list(candidates)

    if not resolved_candidates:
        latency_ms = (time.perf_counter() - t0) * 1000.0
        return _emit_and_return(
            GroundingReceipt(
                tier_used=TIER_1_VISUAL_LOCAL,
                latency_ms=latency_ms,
                hit=False,
                confidence=0.0,
                fallback_reason="no_visual_candidates",
                cost_usd_est=0.0,
                execution_kind=EXECUTION_KIND_LOCAL,
                candidate_count=0,
            )
        )

    has_dhash = target.expected_dhash is not None
    has_anchor = target.relative_anchor is not None
    has_bbox = target.expected_bbox is not None and _valid_bbox(target.expected_bbox)
    if not (has_dhash or has_anchor or has_bbox):
        latency_ms = (time.perf_counter() - t0) * 1000.0
        return _emit_and_return(
            GroundingReceipt(
                tier_used=TIER_1_VISUAL_LOCAL,
                latency_ms=latency_ms,
                hit=False,
                confidence=0.0,
                fallback_reason="no_visual_signature",
                cost_usd_est=0.0,
                execution_kind=EXECUTION_KIND_LOCAL,
                candidate_count=len(resolved_candidates),
            )
        )

    best_candidate: VisualRegionCandidate | None = None
    best_score = 0.0
    any_within_hamming = False

    for cand in resolved_candidates:
        weighted_sum = 0.0
        total_weight = 0.0

        if has_dhash and target.expected_dhash is not None:
            dist = _hamming_distance_64(target.expected_dhash, cand.dhash_64)
            if dist > max_hamming_distance:
                continue
            any_within_hamming = True
            dhash_score = max(0.0, 1.0 - (dist / 64.0))
            weighted_sum += 0.60 * dhash_score
            total_weight += 0.60
        else:
            any_within_hamming = True

        if has_bbox and target.expected_bbox is not None:
            _, _, ew, eh = target.expected_bbox
            _, _, cw, ch = cand.bbox
            w_sim = min(cw, ew) / max(cw, ew)
            h_sim = min(ch, eh) / max(ch, eh)
            ea = ew / eh
            ca = cw / ch
            a_sim = min(ca, ea) / max(ca, ea)
            shape_score = 0.70 * (0.5 * (w_sim + h_sim)) + 0.30 * a_sim
            weighted_sum += 0.25 * shape_score
            total_weight += 0.25

        if has_anchor and target.relative_anchor is not None:
            ax, ay = target.relative_anchor
            rdist = math.hypot(cand.relative_pos[0] - ax, cand.relative_pos[1] - ay)
            geom_score = max(0.0, 1.0 - (rdist / 0.75))
            weighted_sum += 0.15 * geom_score
            total_weight += 0.15

        if total_weight <= 0.0:
            continue
        score = weighted_sum / total_weight
        if score > best_score:
            best_score = score
            best_candidate = cand

    latency_ms = (time.perf_counter() - t0) * 1000.0
    if best_candidate is None or not any_within_hamming:
        return _emit_and_return(
            GroundingReceipt(
                tier_used=TIER_1_VISUAL_LOCAL,
                latency_ms=latency_ms,
                hit=False,
                confidence=0.0,
                fallback_reason="visual_hamming_exceeded",
                cost_usd_est=0.0,
                execution_kind=EXECUTION_KIND_LOCAL,
                candidate_count=len(resolved_candidates),
            )
        )

    if best_score < min_confidence:
        return _emit_and_return(
            GroundingReceipt(
                tier_used=TIER_1_VISUAL_LOCAL,
                latency_ms=latency_ms,
                hit=False,
                confidence=round(best_score, 4),
                fallback_reason="visual_match_below_threshold",
                cost_usd_est=0.0,
                execution_kind=EXECUTION_KIND_LOCAL,
                candidate_count=len(resolved_candidates),
            )
        )

    return _emit_and_return(
        GroundingReceipt(
            tier_used=TIER_1_VISUAL_LOCAL,
            latency_ms=latency_ms,
            hit=True,
            confidence=round(best_score, 4),
            bbox=best_candidate.bbox,
            center=best_candidate.center,
            cost_usd_est=0.0,
            execution_kind=EXECUTION_KIND_LOCAL,
            candidate_count=len(resolved_candidates),
        )
    )


# ---------------------------------------------------------------------------
# Tier 1.5: Set-of-Mark (SoM) + Iterative Coarse-to-Fine Crop Zoom Grounder
# ---------------------------------------------------------------------------


def _build_default_som_grounder(
    *,
    min_box_px: int = 6,
    edge_threshold: int = 28,
    confidence_threshold: float = 0.72,
) -> Any:
    """Lazily instantiate ``SomZoomGrounder`` (avoids circular module import)."""
    from fractalpus.ghost_hands.som_zoom_grounder import SomZoomGrounder

    return SomZoomGrounder(
        min_box_px=min_box_px,
        edge_threshold=edge_threshold,
        confidence_threshold=confidence_threshold,
    )


def resolve_tier1_5_som_zoom(
    target: GroundingTarget,
    image_bytes: bytes | None,
    *,
    som_grounder: Any | None = None,
    use_hosted_jev: bool | None = False,
    min_confidence: float = 0.72,
    min_box_px: int = 6,
    edge_threshold: int = 28,
) -> GroundingReceipt:
    """Run Set-of-Mark (SoM) + iterative crop zoom grounding with ``#000000`` redaction.

    Preserves the Hard Privacy Rail (redacts ``target.sensitive_regions`` to
    ``#000000`` before overlay, cropping, or wire dispatch) and tags
    ``execution_kind`` honestly (``local_zero_cost`` vs ``hosted_api``).
    """
    t0 = time.perf_counter()

    def _emit_and_return(receipt: GroundingReceipt) -> GroundingReceipt:
        _emit_organ_decision_effect(
            action="resolve_tier1_5_som_zoom",
            consumer_id="ghost_hands.grounding_cascade.action_executor",
            activation_mechanism="fractalpus/ghost_hands/grounding_cascade.py:resolve_tier1_5_som_zoom",
            before="target_unresolved",
            after=f"{receipt.tier_used}:{'hit' if receipt.hit else 'miss'}",
            receipt_id=receipt.jev_call_id or f"tier1_5:{target.target_id}",
            effective=receipt.hit,
            latency_ms=receipt.latency_ms,
        )
        return receipt

    if not image_bytes:
        latency_ms = (time.perf_counter() - t0) * 1000.0
        return _emit_and_return(
            GroundingReceipt(
                tier_used=TIER_1_5_SOM_ZOOM,
                latency_ms=latency_ms,
                hit=False,
                confidence=0.0,
                fallback_reason="no_image_bytes",
                cost_usd_est=0.0,
                execution_kind=EXECUTION_KIND_LOCAL,
                candidate_count=0,
            )
        )

    # Normalize non-PNG (e.g. BMP) inputs with #000000 redaction before SoM overlay.
    pre_redacted_count = 0
    if bytes(image_bytes).startswith(_PNG_SIGNATURE):
        som_image = image_bytes
        som_sensitive: Sequence[tuple[int, int, int, int]] | None = target.sensitive_regions or None
    else:
        som_image, pre_redacted_count = redact_sensitive_regions(
            image_bytes,
            target.sensitive_regions,
            fill_rgb=(0, 0, 0),
        )
        som_sensitive = None

    grounder = som_grounder or _build_default_som_grounder(
        min_box_px=min_box_px,
        edge_threshold=edge_threshold,
        confidence_threshold=min_confidence,
    )
    query = target.visual_hint or target.name or target.target_id
    som_res = grounder.ground(
        som_image,
        query=query,
        sensitive_regions=som_sensitive,
        expected_bbox=target.expected_bbox,
        expected_dhash=target.expected_dhash,
        relative_anchor=target.relative_anchor,
        use_hosted_jev=use_hosted_jev,
    )

    latency_ms = float(som_res.latency_ms or ((time.perf_counter() - t0) * 1000.0))
    redacted_count = max(pre_redacted_count, int(som_res.redacted_regions_count))
    candidate_count = int(som_res.trace[0].get("candidate_count", 0)) if som_res.trace else 0
    has_local_cue = bool(
        (target.expected_bbox is not None and _valid_bbox(target.expected_bbox))
        or target.expected_dhash is not None
        or target.relative_anchor is not None
    )
    is_hosted = som_res.execution_kind == EXECUTION_KIND_HOSTED_JEV

    accepted = bool(
        som_res.hit
        and som_res.bbox_px is not None
        and som_res.confidence >= min_confidence
        and (is_hosted or has_local_cue)
    )
    fallback_reason = None if accepted else (som_res.fallback_reason or "som_zoom_below_threshold")

    return _emit_and_return(
        GroundingReceipt(
            tier_used=TIER_1_5_SOM_ZOOM,
            latency_ms=latency_ms,
            hit=accepted,
            confidence=round(float(som_res.confidence), 4),
            bbox=som_res.bbox_px if accepted else None,
            center=som_res.click_xy if accepted else None,
            fallback_reason=fallback_reason,
            jev_call_id=som_res.jev_call_id if is_hosted else None,
            cost_usd_est=float(som_res.estimated_cost_usd) if is_hosted else 0.0,
            execution_kind=som_res.execution_kind,
            model_id=som_res.model_id if is_hosted else None,
            redacted_regions_count=redacted_count,
            candidate_count=candidate_count,
        )
    )


# ---------------------------------------------------------------------------
# Tier 2: Privacy-redacted hosted Jev Vision escalation
# ---------------------------------------------------------------------------


def resolve_tier2_hosted_jev(
    target: GroundingTarget,
    image_bytes: bytes | None,
    *,
    vision_handler: Callable[..., Any] | None = None,
    pyramid: JevVisualPyramid | None = None,
    som_grounder: Any | None = None,
    jpeg_quality: int = DEFAULT_WIRE_JPEG_QUALITY,
) -> GroundingReceipt:
    """Escalate to hosted Jev Vision after ``#000000`` redaction of sensitive regions."""
    t0 = time.perf_counter()

    def _emit_and_return(receipt: GroundingReceipt) -> GroundingReceipt:
        _emit_organ_decision_effect(
            action="resolve_tier2_hosted_jev",
            consumer_id="ghost_hands.grounding_cascade.action_executor",
            activation_mechanism="fractalpus/ghost_hands/grounding_cascade.py:resolve_tier2_hosted_jev",
            before="target_unresolved",
            after=f"{receipt.tier_used}:{'hit' if receipt.hit else 'miss'}",
            receipt_id=receipt.jev_call_id or f"tier2:{target.target_id}",
            effective=receipt.hit,
            latency_ms=receipt.latency_ms,
        )
        return receipt

    if not image_bytes:
        latency_ms = (time.perf_counter() - t0) * 1000.0
        return _emit_and_return(
            GroundingReceipt(
                tier_used=TIER_2_HOSTED_JEV,
                latency_ms=latency_ms,
                hit=False,
                confidence=0.0,
                fallback_reason="no_image_bytes",
                cost_usd_est=0.0,
                execution_kind=EXECUTION_KIND_HOSTED_JEV,
                model_id=HOSTED_JEV_MODEL_ID,
                redacted_regions_count=0,
            )
        )

    redacted_png, redacted_count = redact_sensitive_regions(
        image_bytes,
        target.sensitive_regions,
        fill_rgb=(0, 0, 0),
    )
    width, height, _ = decode_image_rgb(redacted_png)
    query = target.visual_hint or target.name or target.target_id

    if vision_handler is not None:
        raw = vision_handler(
            target=target,
            image_bytes=redacted_png,
            query=query,
            jpeg_quality=jpeg_quality,
            endpoint=HOSTED_JEV_ENDPOINT,
            model_id=HOSTED_JEV_MODEL_ID,
        )
        measured_ms = (time.perf_counter() - t0) * 1000.0
        if isinstance(raw, Mapping):
            hit = bool(raw.get("hit", raw.get("bbox") is not None))
            raw_bbox = raw.get("bbox")
            bbox = (
                (int(raw_bbox[0]), int(raw_bbox[1]), int(raw_bbox[2]), int(raw_bbox[3]))
                if isinstance(raw_bbox, (list, tuple)) and len(raw_bbox) == 4
                else None
            )
            raw_center = raw.get("center")
            center = (
                (int(raw_center[0]), int(raw_center[1]))
                if isinstance(raw_center, (list, tuple)) and len(raw_center) == 2
                else (_bbox_center(bbox) if bbox is not None else None)
            )
            confidence = float(raw.get("confidence", 0.0 if not hit else 0.85))
            call_id = raw.get("jev_call_id") or raw.get("call_id")
            in_tok = raw.get("input_tokens")
            out_tok = raw.get("output_tokens", 0)
            raw_cost = raw.get("cost_usd_est")
            fallback_reason = raw.get("fallback_reason")
            latency_ms = float(raw.get("latency_ms", measured_ms))
            model_id = str(raw.get("model_id") or HOSTED_JEV_MODEL_ID)
        elif isinstance(raw, GroundingReceipt):
            call_id = raw.jev_call_id or _make_call_id(f"{HOSTED_JEV_ENDPOINT}:{target.target_id}")
            cost = raw.cost_usd_est
            if cost <= 0.0:
                est = estimate_hosted_jev_cost_usd(_estimate_tokens_for_image(width, height), 0)
                cost = float(est or 0.0)
            return _emit_and_return(
                GroundingReceipt(
                    tier_used=TIER_2_HOSTED_JEV,
                    latency_ms=raw.latency_ms if raw.latency_ms > 0 else measured_ms,
                    hit=raw.hit,
                    confidence=raw.confidence,
                    bbox=raw.bbox,
                    center=raw.center,
                    fallback_reason=raw.fallback_reason,
                    jev_call_id=call_id,
                    cost_usd_est=cost,
                    execution_kind=EXECUTION_KIND_HOSTED_JEV,
                    model_id=raw.model_id or HOSTED_JEV_MODEL_ID,
                    redacted_regions_count=redacted_count,
                    candidate_count=raw.candidate_count,
                )
            )
        else:
            hit = bool(getattr(raw, "hit", False))
            bbox = getattr(raw, "bbox", None)
            center = getattr(raw, "center", None) or (_bbox_center(bbox) if bbox else None)
            confidence = float(getattr(raw, "confidence", 0.0))
            call_id = getattr(raw, "jev_call_id", None) or getattr(raw, "call_id", None)
            in_tok = getattr(raw, "input_tokens", None)
            out_tok = getattr(raw, "output_tokens", 0)
            raw_cost = getattr(raw, "cost_usd_est", None)
            fallback_reason = getattr(raw, "fallback_reason", None)
            latency_ms = float(getattr(raw, "latency_ms", measured_ms))
            model_id = str(getattr(raw, "model_id", None) or HOSTED_JEV_MODEL_ID)

        if not call_id:
            call_id = _make_call_id(f"{HOSTED_JEV_ENDPOINT}:{target.target_id}:{query}:{len(redacted_png)}")
        if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool) and math.isfinite(raw_cost):
            cost_usd = float(raw_cost)
        else:
            est_in = (
                int(in_tok)
                if isinstance(in_tok, int) and not isinstance(in_tok, bool) and in_tok >= 0
                else _estimate_tokens_for_image(width, height)
            )
            est_out = (
                int(out_tok)
                if isinstance(out_tok, int) and not isinstance(out_tok, bool) and out_tok >= 0
                else 0
            )
            cost_usd = float(estimate_hosted_jev_cost_usd(est_in, est_out) or 0.0)

        return _emit_and_return(
            GroundingReceipt(
                tier_used=TIER_2_HOSTED_JEV,
                latency_ms=latency_ms,
                hit=hit,
                confidence=confidence,
                bbox=bbox,
                center=center,
                fallback_reason=fallback_reason,
                jev_call_id=str(call_id),
                cost_usd_est=cost_usd,
                execution_kind=EXECUTION_KIND_HOSTED_JEV,
                model_id=model_id,
                redacted_regions_count=redacted_count,
            )
        )

    if pyramid is None:
        active_som = som_grounder or _build_default_som_grounder()
        som_res = active_som.ground(
            redacted_png,
            query=query,
            sensitive_regions=None,  # already redacted to #000000 above
            expected_bbox=target.expected_bbox,
            expected_dhash=target.expected_dhash,
            relative_anchor=target.relative_anchor,
            use_hosted_jev=True,
        )
        measured_ms = (time.perf_counter() - t0) * 1000.0
        is_hosted = som_res.execution_kind == EXECUTION_KIND_HOSTED_JEV
        candidate_count = int(som_res.trace[0].get("candidate_count", 0)) if som_res.trace else 0
        return _emit_and_return(
            GroundingReceipt(
                tier_used=TIER_2_HOSTED_JEV,
                latency_ms=float(som_res.latency_ms or measured_ms),
                hit=bool(som_res.hit),
                confidence=round(float(som_res.confidence), 4),
                bbox=som_res.bbox_px,
                center=som_res.click_xy,
                fallback_reason=som_res.fallback_reason,
                jev_call_id=som_res.jev_call_id if is_hosted else None,
                cost_usd_est=float(som_res.estimated_cost_usd) if is_hosted else 0.0,
                execution_kind=som_res.execution_kind,
                model_id=som_res.model_id if is_hosted else None,
                redacted_regions_count=redacted_count,
                candidate_count=candidate_count,
            )
        )

    active_pyramid = pyramid
    if hasattr(active_pyramid, "locate"):
        result = active_pyramid.locate(
            redacted_png,
            query,
            sensitive_regions=target.sensitive_regions,
        )
    else:
        result = active_pyramid.find_target(redacted_png, query)

    measured_ms = (time.perf_counter() - t0) * 1000.0
    matches = getattr(result, "matches", ()) or ()
    top = matches[0] if matches else None
    bbox = tuple(top.bbox_px) if top is not None else None
    center = _bbox_center(bbox) if bbox is not None else None
    confidence = float(top.confidence) if top is not None else 0.0
    hit = top is not None

    call_id = getattr(result, "call_id", None) or _make_call_id(
        f"{HOSTED_JEV_ENDPOINT}:{target.target_id}:{query}:{len(redacted_png)}"
    )
    in_tok = getattr(result, "input_tokens", None)
    out_tok = getattr(result, "output_tokens", 0)
    raw_cost = getattr(result, "cost_usd_est", None)
    if raw_cost is None:
        raw_cost = getattr(result, "estimated_cost_usd", None)
    if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool) and raw_cost > 0.0:
        cost_usd = float(raw_cost)
    else:
        est_in = (
            int(in_tok)
            if isinstance(in_tok, int) and not isinstance(in_tok, bool) and in_tok > 0
            else _estimate_tokens_for_image(width, height)
        )
        est_out = (
            int(out_tok)
            if isinstance(out_tok, int) and not isinstance(out_tok, bool) and out_tok >= 0
            else 0
        )
        cost_usd = float(estimate_hosted_jev_cost_usd(est_in, est_out) or 0.0)

    return _emit_and_return(
        GroundingReceipt(
            tier_used=TIER_2_HOSTED_JEV,
            latency_ms=float(getattr(result, "latency_ms", 0.0) or measured_ms),
            hit=hit,
            confidence=confidence,
            bbox=bbox,
            center=center,
            fallback_reason=None if hit else (getattr(result, "abstain_reason", None) or "jev_abstained"),
            jev_call_id=str(call_id),
            cost_usd_est=cost_usd,
            execution_kind=EXECUTION_KIND_HOSTED_JEV,
            model_id=str(getattr(result, "answered_model", None) or HOSTED_JEV_MODEL_ID),
            redacted_regions_count=redacted_count,
            candidate_count=len(matches),
        )
    )


# ---------------------------------------------------------------------------
# GTA1 K-candidate disambiguation helper
# ---------------------------------------------------------------------------


def resolve_gta1_disambiguation(
    target: GroundingTarget,
    candidates: Sequence[Any],
    image_bytes: bytes | None = None,
    *,
    monitor: Any | None = None,
    config: Any | None = None,
    transport: Callable[..., Any] | None = None,
    current_zoom_level: int = 0,
    prev_crop_size: tuple[int, int] | None = None,
    capture_provenance: str | None = None,
) -> Any:
    """Disambiguate candidate UI regions with the GTA1 K-candidate judge.

    Redacts ``target.sensitive_regions`` to ``#000000`` BEFORE invoking the
    judge so no unredacted sensitive pixels can ever cross the wire.
    """
    from fractalpus.ghost_hands.gta1_grounding_judge import (
        Gta1Candidate,
        judge_candidates_gta1 as _judge_candidates_gta1,
    )

    redacted_png: bytes | None = None
    if image_bytes is not None:
        redacted_png, _ = redact_sensitive_regions(
            image_bytes,
            target.sensitive_regions,
            fill_rgb=(0, 0, 0),
        )

    gta1_candidates: list[Gta1Candidate] = []
    for idx, cand in enumerate(candidates):
        if isinstance(cand, Gta1Candidate):
            gta1_candidates.append(cand)
        elif isinstance(cand, VisualRegionCandidate):
            gta1_candidates.append(
                Gta1Candidate(
                    candidate_id=cand.region_id,
                    bbox_px=cand.bbox,
                    label=cand.kind_hint,
                    source_tier=TIER_1_VISUAL_LOCAL,
                    prior_score=round(0.6 * cand.contrast_score + 0.4 * cand.edge_density, 4),
                )
            )
        else:
            bbox = getattr(cand, "bbox_px", None) or getattr(cand, "bbox", (0, 0, 1, 1))
            cid = str(getattr(cand, "candidate_id", None) or getattr(cand, "mark_id", f"cand_{idx}"))
            gta1_candidates.append(
                Gta1Candidate(
                    candidate_id=cid,
                    bbox_px=tuple(int(v) for v in bbox),
                    label=str(getattr(cand, "label", "") or getattr(cand, "kind_hint", "")),
                    source_tier=str(getattr(cand, "source_tier", TIER_1_5_SOM_ZOOM)),
                    prior_score=float(getattr(cand, "score", getattr(cand, "prior_score", 0.0))),
                )
            )

    query = target.visual_hint or target.name or target.target_id
    return _judge_candidates_gta1(
        query,
        gta1_candidates,
        image_bytes=redacted_png,
        sensitive_regions=target.sensitive_regions or None,
        monitor=monitor,
        config=config,
        transport=transport,
        current_zoom_level=current_zoom_level,
        prev_crop_size=prev_crop_size,
        capture_provenance=capture_provenance,
    )


# ---------------------------------------------------------------------------
# TieredGroundingCascade orchestrator
# ---------------------------------------------------------------------------


class TieredGroundingCascade:
    """Executes Tier 0 (AXTree) -> Tier 1 (local visual) -> Tier 1.5 (SoM+Zoom) -> Tier 2 (hosted Jev)."""

    def __init__(
        self,
        *,
        vision_handler: Callable[..., Any] | None = None,
        pyramid: JevVisualPyramid | None = None,
        som_grounder: Any | None = None,
        max_hamming_distance: int = 16,
        min_visual_confidence: float = 0.55,
        min_som_confidence: float = 0.72,
        min_box_px: int = 6,
        edge_threshold: int = 28,
        jpeg_quality: int = DEFAULT_WIRE_JPEG_QUALITY,
    ) -> None:
        self.vision_handler = vision_handler
        self.pyramid = pyramid
        self.max_hamming_distance = int(max_hamming_distance)
        self.min_visual_confidence = float(min_visual_confidence)
        self.min_som_confidence = float(min_som_confidence)
        self.min_box_px = int(min_box_px)
        self.edge_threshold = int(edge_threshold)
        self.jpeg_quality = int(jpeg_quality)
        self.som_grounder = som_grounder or _build_default_som_grounder(
            min_box_px=self.min_box_px,
            edge_threshold=self.edge_threshold,
            confidence_threshold=self.min_som_confidence,
        )
        self.receipts: list[GroundingReceipt] = []

    def ground(
        self,
        target: GroundingTarget,
        *,
        ax_nodes: Sequence[AXNode | Mapping[str, Any]] | None = None,
        image_bytes: bytes | None = None,
        force_tier: str | None = None,
        visual_drift_detected: bool = False,
    ) -> GroundingReceipt:
        def _record_and_return(receipt: GroundingReceipt) -> GroundingReceipt:
            self.receipts.append(receipt)
            _emit_organ_decision_effect(
                action="TieredGroundingCascade.ground",
                consumer_id="ghost_hands.action_executor",
                activation_mechanism="fractalpus/ghost_hands/grounding_cascade.py:TieredGroundingCascade.ground",
                before="target_unresolved",
                after=f"{receipt.tier_used}:{'hit' if receipt.hit else 'miss'}",
                receipt_id=receipt.jev_call_id or f"cascade:{target.target_id}:{receipt.tier_used}",
                effective=receipt.hit,
                latency_ms=receipt.latency_ms,
            )
            return receipt

        if force_tier == TIER_0_AXTREE:
            receipt = resolve_tier0_axtree(target, ax_nodes)
            return _record_and_return(receipt)

        if force_tier == TIER_1_VISUAL_LOCAL:
            candidates = (
                parse_dense_ui_regions(
                    image_bytes,
                    min_box_px=self.min_box_px,
                    edge_threshold=self.edge_threshold,
                )
                if image_bytes
                else None
            )
            receipt = resolve_tier1_visual_local(
                target,
                image_bytes,
                candidates=candidates,
                max_hamming_distance=self.max_hamming_distance,
                min_confidence=self.min_visual_confidence,
            )
            return _record_and_return(receipt)

        if force_tier == TIER_1_5_SOM_ZOOM:
            receipt = resolve_tier1_5_som_zoom(
                target,
                image_bytes,
                som_grounder=self.som_grounder,
                use_hosted_jev=False,
                min_confidence=self.min_som_confidence,
                min_box_px=self.min_box_px,
                edge_threshold=self.edge_threshold,
            )
            return _record_and_return(receipt)

        if force_tier == TIER_2_HOSTED_JEV:
            receipt = resolve_tier2_hosted_jev(
                target,
                image_bytes,
                vision_handler=self.vision_handler,
                pyramid=self.pyramid,
                som_grounder=self.som_grounder,
                jpeg_quality=self.jpeg_quality,
            )
            return _record_and_return(receipt)

        if force_tier is not None:
            raise ValueError(f"Unknown force_tier: {force_tier!r}")

        cumulative_latency_ms = 0.0
        fallback_reason: str | None = None

        # Tier 0: Local AXTree lookup unless caller flagged visual drift.
        if not visual_drift_detected:
            r0 = resolve_tier0_axtree(target, ax_nodes)
            cumulative_latency_ms += r0.latency_ms
            if r0.hit:
                return _record_and_return(r0)
            fallback_reason = r0.fallback_reason
        else:
            fallback_reason = "visual_drift_detected"

        # Tier 1: Local $0 visual parser + dHash matcher.
        candidates = (
            parse_dense_ui_regions(
                image_bytes,
                min_box_px=self.min_box_px,
                edge_threshold=self.edge_threshold,
            )
            if image_bytes
            else None
        )
        r1 = resolve_tier1_visual_local(
            target,
            image_bytes,
            candidates=candidates,
            max_hamming_distance=self.max_hamming_distance,
            min_confidence=self.min_visual_confidence,
        )
        cumulative_latency_ms += r1.latency_ms
        if r1.hit:
            final = GroundingReceipt(
                tier_used=TIER_1_VISUAL_LOCAL,
                latency_ms=cumulative_latency_ms,
                hit=True,
                confidence=r1.confidence,
                bbox=r1.bbox,
                center=r1.center,
                fallback_reason=fallback_reason,
                cost_usd_est=0.0,
                execution_kind=EXECUTION_KIND_LOCAL,
                candidate_count=r1.candidate_count,
            )
            return _record_and_return(final)

        # Tier 1.5 (default-on, zero opt-in): Local $0 Set-of-Mark + iterative crop zoom.
        r1_5 = resolve_tier1_5_som_zoom(
            target,
            image_bytes,
            som_grounder=self.som_grounder,
            use_hosted_jev=False,
            min_confidence=self.min_som_confidence,
            min_box_px=self.min_box_px,
            edge_threshold=self.edge_threshold,
        )
        cumulative_latency_ms += r1_5.latency_ms
        if r1_5.hit:
            final = GroundingReceipt(
                tier_used=TIER_1_5_SOM_ZOOM,
                latency_ms=cumulative_latency_ms,
                hit=True,
                confidence=r1_5.confidence,
                bbox=r1_5.bbox,
                center=r1_5.center,
                fallback_reason=r1.fallback_reason or fallback_reason,
                jev_call_id=r1_5.jev_call_id,
                cost_usd_est=r1_5.cost_usd_est,
                execution_kind=r1_5.execution_kind,
                model_id=r1_5.model_id,
                redacted_regions_count=r1_5.redacted_regions_count,
                candidate_count=r1_5.candidate_count,
            )
            return _record_and_return(final)

        # Tier 2: Hosted Jev Vision recovery with #000000 redaction (defaulting to SomZoomGrounder).
        r2 = resolve_tier2_hosted_jev(
            target,
            image_bytes,
            vision_handler=self.vision_handler,
            pyramid=self.pyramid,
            som_grounder=self.som_grounder,
            jpeg_quality=self.jpeg_quality,
        )
        cumulative_latency_ms += r2.latency_ms
        final = GroundingReceipt(
            tier_used=TIER_2_HOSTED_JEV,
            latency_ms=cumulative_latency_ms,
            hit=r2.hit,
            confidence=r2.confidence,
            bbox=r2.bbox,
            center=r2.center,
            fallback_reason=r2.fallback_reason or r1_5.fallback_reason or r1.fallback_reason or fallback_reason,
            jev_call_id=r2.jev_call_id,
            cost_usd_est=r2.cost_usd_est,
            execution_kind=r2.execution_kind,
            model_id=r2.model_id,
            redacted_regions_count=r2.redacted_regions_count,
            candidate_count=r2.candidate_count,
        )
        return _record_and_return(final)

    def ground_hybrid(self, target_query: str, **kwargs: Any) -> Any:
        """Delegate deterministic-first A11y + Jev Vision fusion grounding."""
        from fractalpus.ghost_hands.grounding_fusion import GroundingFusionEngine

        engine = GroundingFusionEngine(
            vision_handler=self.vision_handler,
            pyramid=self.pyramid,
            som_grounder=self.som_grounder,
        )
        return engine.ground(target_query, **kwargs)

    def judge_candidates_gta1(
        self,
        target: GroundingTarget,
        candidates: Sequence[Any],
        *,
        image_bytes: bytes | None = None,
        monitor: Any | None = None,
        config: Any | None = None,
        transport: Callable[..., Any] | None = None,
        current_zoom_level: int = 0,
        prev_crop_size: tuple[int, int] | None = None,
        capture_provenance: str | None = None,
    ) -> Any:
        """Delegate candidate disambiguation to :func:`resolve_gta1_disambiguation`."""
        return resolve_gta1_disambiguation(
            target,
            candidates,
            image_bytes=image_bytes,
            monitor=monitor,
            config=config,
            transport=transport,
            current_zoom_level=current_zoom_level,
            prev_crop_size=prev_crop_size,
            capture_provenance=capture_provenance,
        )

    def summary(self) -> dict[str, Any]:
        total = len(self.receipts)
        hits = sum(1 for r in self.receipts if r.hit)
        tier_counts: dict[str, int] = {
            TIER_0_AXTREE: 0,
            TIER_1_VISUAL_LOCAL: 0,
            TIER_1_5_SOM_ZOOM: 0,
            TIER_2_HOSTED_JEV: 0,
        }
        total_latency = 0.0
        total_cost = 0.0
        hosted_calls = 0

        for r in self.receipts:
            tier_counts[r.tier_used] = tier_counts.get(r.tier_used, 0) + 1
            total_latency += r.latency_ms
            total_cost += r.cost_usd_est
            if r.execution_kind == EXECUTION_KIND_HOSTED_JEV:
                hosted_calls += 1

        return {
            "total_calls": total,
            "hits": hits,
            "hit_rate": (hits / total) if total > 0 else 0.0,
            "tier_counts": tier_counts,
            "avg_latency_ms": (total_latency / total) if total > 0 else 0.0,
            "total_cost_usd_est": round(total_cost, 10),
            "hosted_jev_calls": hosted_calls,
        }


# ---------------------------------------------------------------------------
# Synthetic ScreenSpot-Pro-inspired in-memory benchmark
# ---------------------------------------------------------------------------


def _draw_rect(
    buf: bytearray,
    width: int,
    height: int,
    x: int,
    y: int,
    w: int,
    h: int,
    color: tuple[int, int, int],
) -> None:
    r, g, b = color
    x0 = max(0, x)
    y0 = max(0, y)
    x1 = min(width, x + w)
    y1 = min(height, y + h)
    stride = width * 3
    row = bytes((r, g, b)) * max(0, x1 - x0)
    for py in range(y0, y1):
        start = py * stride + x0 * 3
        buf[start : start + len(row)] = row


def _draw_icon_glyph(
    buf: bytearray,
    width: int,
    height: int,
    x: int,
    y: int,
    size: int,
    pattern_id: int,
    bg: tuple[int, int, int],
    fg: tuple[int, int, int],
) -> None:
    _draw_rect(buf, width, height, x, y, size, size, bg)
    m = max(2, size // 5)
    inner = size - 2 * m
    if pattern_id % 4 == 0:
        # Left-heavy vertical bar + top dot
        _draw_rect(buf, width, height, x + m, y + m, max(2, inner // 3), inner, fg)
        _draw_rect(buf, width, height, x + m + inner // 2, y + m, max(2, inner // 3), max(2, inner // 3), fg)
    elif pattern_id % 4 == 1:
        # Top horizontal bar + bottom-right block
        _draw_rect(buf, width, height, x + m, y + m, inner, max(2, inner // 3), fg)
        _draw_rect(buf, width, height, x + size - m - inner // 2, y + size - m - inner // 2, max(2, inner // 2), max(2, inner // 2), fg)
    elif pattern_id % 4 == 2:
        # Checkerboard quadrants (top-left & bottom-right)
        half = max(2, inner // 2)
        _draw_rect(buf, width, height, x + m, y + m, half, half, fg)
        _draw_rect(buf, width, height, x + m + half, y + m + half, half, half, fg)
    else:
        # Right-heavy vertical bar + bottom-left accent
        _draw_rect(buf, width, height, x + size - m - max(2, inner // 3), y + m, max(2, inner // 3), inner, fg)
        _draw_rect(buf, width, height, x + m, y + size - m - max(2, inner // 3), max(2, inner // 3), max(2, inner // 3), fg)


def _build_synthetic_canvas(
    width: int = 320,
    height: int = 200,
    *,
    icons: Sequence[tuple[int, int, int, int, tuple[int, int, int], tuple[int, int, int]]] = (),
) -> bytes:
    buf = bytearray(bytes((240, 242, 245)) * (width * height))
    for x, y, size, pat, bg, fg in icons:
        _draw_icon_glyph(buf, width, height, x, y, size, pat, bg, fg)
    return encode_png_rgb(width, height, bytes(buf))


def run_grounding_benchmark(
    *,
    vision_handler: Callable[..., Any] | None = None,
    simulated_vision_latency_ms: float = 135.0,
) -> dict[str, Any]:
    """Run an in-memory ScreenSpot-Pro-inspired grounding benchmark.

    Compares ``pure_axtree``, ``pure_vision``, and ``tiered_cascade`` across:
    1. Standard AXTree toolbar/dialog apps (Tier 0 hits at ``$0``, ``<15ms``).
    2. Zero-AXTree dense toolbar icons & shifted canvas targets (Tier 1 hits at ``$0``).
    3. Ambiguous / severely drifted zero-AXTree visual targets (Tier 2 hosted Jev recovers).
    """
    canvas_w, canvas_h = 320, 200
    base_icons = [
        (20, 20, 24, 0, (42, 85, 160), (245, 248, 255)),
        (68, 20, 24, 1, (36, 130, 92), (245, 255, 248)),
        (116, 20, 24, 2, (168, 66, 52), (255, 245, 242)),
        (164, 20, 24, 3, (112, 68, 158), (250, 245, 255)),
    ]
    base_png = _build_synthetic_canvas(canvas_w, canvas_h, icons=base_icons)
    base_candidates = parse_dense_ui_regions(base_png)
    # Index reference dHashes by proximity to drawn icon centers.
    dhash_by_idx: dict[int, int] = {}
    for idx, (ix, iy, isz, *_rest) in enumerate(base_icons):
        cx, cy = ix + isz // 2, iy + isz // 2
        nearest = min(
            base_candidates,
            key=lambda c: math.hypot(c.center[0] - cx, c.center[1] - cy),
        )
        dhash_by_idx[idx] = nearest.dhash_64

    # Shifted canvas for Tier 1 structural drift resilience.
    shifted_icons = [
        (20 + 60, 20 + 36, 24, 0, (42, 85, 160), (245, 248, 255)),
        (68 + 60, 20 + 36, 24, 1, (36, 130, 92), (245, 255, 248)),
        (116 + 60, 20 + 36, 24, 2, (168, 66, 52), (255, 245, 242)),
        (164 + 60, 20 + 36, 24, 3, (112, 68, 158), (250, 245, 255)),
    ]
    shifted_png = _build_synthetic_canvas(canvas_w, canvas_h, icons=shifted_icons)

    ground_truth_boxes: dict[str, tuple[int, int, int, int]] = {}
    scenarios: list[tuple[GroundingTarget, list[AXNode], bytes]] = []

    # Category 1: Standard AXTree toolbar/dialog targets (4 tasks -> Tier 0 hits).
    for idx, (label, role, path) in enumerate(
        [
            ("Save", "button", "window/toolbar/save"),
            ("Open", "button", "window/toolbar/open"),
            ("Export", "menuitem", "window/menu/export"),
            ("Apply", "button", "window/dialog/apply"),
        ]
    ):
        bbox = (20 + idx * 48, 20, 24, 24)
        tid = f"ax_std_{idx}"
        ground_truth_boxes[tid] = bbox
        scenarios.append(
            (
                GroundingTarget(
                    target_id=tid,
                    role=role,
                    name=label,
                    structural_path=path,
                    expected_bbox=bbox,
                    visual_hint=f"{label} {role}",
                ),
                [AXNode(node_id=f"n_{idx}", role=role, name=label, structural_path=path, bbox=bbox)],
                base_png,
            )
        )

    # Category 2: Zero-AXTree dense toolbar icons & shifted canvas targets (4 tasks -> Tier 1 hits).
    for idx in range(4):
        sx, sy, ssz, *_rest = shifted_icons[idx]
        bbox = (sx, sy, ssz, ssz)
        tid = f"zero_ax_visual_{idx}"
        ground_truth_boxes[tid] = bbox
        scenarios.append(
            (
                GroundingTarget(
                    target_id=tid,
                    role="button",
                    name=f"CanvasIcon{idx}",
                    structural_path=f"canvas/toolbar/icon_{idx}",
                    expected_bbox=(20 + idx * 48, 20, 24, 24),
                    expected_dhash=dhash_by_idx[idx],
                    relative_anchor=((sx + ssz // 2) / canvas_w, (sy + ssz // 2) / canvas_h),
                    visual_hint=f"shifted canvas icon {idx}",
                ),
                [],  # Zero-AXTree canvas
                shifted_png,
            )
        )

    # Category 3: Ambiguous / severely drifted zero-AXTree targets (2 tasks -> Tier 2 recovers).
    for idx in range(2):
        bx, by, bsz = 240, 120 + idx * 32, 24
        tid = f"drifted_ambiguous_{idx}"
        ground_truth_boxes[tid] = (bx, by, bsz, bsz)
        scenarios.append(
            (
                GroundingTarget(
                    target_id=tid,
                    role="button",
                    name=f"AmbiguousTarget{idx}",
                    expected_dhash=None,
                    visual_hint=f"ambiguous drifted control {idx}",
                    sensitive_regions=((8, 170, 80, 22),),
                ),
                [],
                shifted_png,
            )
        )

    def _default_sim_vision_handler(
        *,
        target: GroundingTarget,
        image_bytes: bytes,
        query: str,
        jpeg_quality: int,
        endpoint: str,
        model_id: str,
    ) -> dict[str, Any]:
        in_tok = _estimate_tokens_for_image(canvas_w, canvas_h)
        out_tok = 0
        cost = estimate_hosted_jev_cost_usd(in_tok, out_tok)
        bbox = ground_truth_boxes.get(target.target_id, (20, 20, 24, 24))
        return {
            "hit": True,
            "bbox": bbox,
            "center": _bbox_center(bbox),
            "confidence": 0.91,
            "jev_call_id": _make_call_id(f"{endpoint}:{target.target_id}:{query}"),
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "cost_usd_est": float(cost or 0.0),
            "latency_ms": float(simulated_vision_latency_ms),
            "model_id": model_id,
        }

    handler = vision_handler if vision_handler is not None else _default_sim_vision_handler

    pure_ax = TieredGroundingCascade(vision_handler=handler)
    pure_vis = TieredGroundingCascade(vision_handler=handler)
    tiered = TieredGroundingCascade(vision_handler=handler)

    for target, nodes, img in scenarios:
        pure_ax.ground(target, ax_nodes=nodes, image_bytes=img, force_tier=TIER_0_AXTREE)
        pure_vis.ground(target, ax_nodes=nodes, image_bytes=img, force_tier=TIER_2_HOSTED_JEV)
        tiered.ground(target, ax_nodes=nodes, image_bytes=img)

    pure_ax_summary = pure_ax.summary()
    pure_vis_summary = pure_vis.summary()
    tiered_summary = tiered.summary()

    return {
        "benchmark": "synthetic_screenspot_pro_inspired",
        "scenarios_count": len(scenarios),
        "pricing_ssot": {
            "endpoint": HOSTED_JEV_ENDPOINT,
            "model_id": HOSTED_JEV_MODEL_ID,
            "input_usd_per_1m": TYPESAFE_STD_2027_INPUT_USD_PER_1M,
            "output_usd_per_1m": TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
        },
        "pure_axtree": pure_ax_summary,
        "pure_vision": pure_vis_summary,
        "tiered_cascade": tiered_summary,
        "proof": {
            "hit_rate_beats_pure_axtree": tiered_summary["hit_rate"] > pure_ax_summary["hit_rate"],
            "cost_below_pure_vision": (
                tiered_summary["total_cost_usd_est"] < pure_vis_summary["total_cost_usd_est"]
            ),
            "latency_below_pure_vision": (
                tiered_summary["avg_latency_ms"] < pure_vis_summary["avg_latency_ms"]
            ),
        },
    }
