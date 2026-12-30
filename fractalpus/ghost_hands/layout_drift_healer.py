"""Self-Healing Spatial UI Memory & DPI/Layout-Drift Auto-Regrounding.

Detects layout, DPI scale, window-geometry, or coordinate drift automatically
when either:
1. A cached click produces zero expected visual/accessibility delta in
   :mod:`fractalpus.ghost_hands.delta_verifier`, OR
2. Pre-click DPI scale factor, window bounds, or visual fingerprint mismatch
   is detected against the stored anchor in
   :mod:`fractalpus.ghost_hands.spatial_ui_memory`.

Healing pipeline (strictly ordered, fail-closed):
- **Safety Gate:** Checks kill switch and all 5 Standing Human Authority
  immutable hard walls before any healing or vision egress.
- **Step 1 (``$0`` S0):** Deterministic normalized relative-anchor transform
  (DPI scaling + window origin/size delta) with zero network calls.
- **Step 2 (Hosted ``jev-1.16.0`` Vision ``box``):** When S0 cannot resolve
  semantic/DOM/theme restructures or an S0 retry still yields zero delta,
  escalates to hosted ``jev-1.16.0`` Vision ``box`` with privacy redaction
  and verifiable hosted API receipts (``hosted_jev_reground=True``,
  ``jev_receipt_id``, ``cost_usd``, ``execution_kind="hosted_api"``).
- **Atomic Memory Update:** Atomically updates ``SpatialUIMemoryGraph`` with
  versioned drift receipts so subsequent replays hit cache directly.
"""

from __future__ import annotations

import hashlib
import json
import math
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.ghost_hands.errors import KillSwitchError
from fractalpus.ghost_hands.jev_vision_pyramid import (
    load_png_rgb,
    redact_png_regions,
)
from fractalpus.ghost_hands.standing_authority import (
    BUCKET_A_IMMUTABLE_HARD_WALLS,
    StandingAuthorityEnvelope,
)

HealSource = Literal[
    "cache_hit",
    "s0_relative_transform",
    "hosted_jev_vision",
    "fail_closed",
]

HealStatus = Literal[
    "cache_hit",
    "healed_s0",
    "healed_jev_vision",
    "escalated_fail_closed",
]

__all__ = [
    "DriftHealResult",
    "DriftHealerMetrics",
    "DriftReceipt",
    "LayoutDriftHealer",
    "NormalizedSpatialAnchor",
    "WindowGeometry",
    "box_px_to_roi_norm_milli",
    "compute_drift_px",
    "compute_rel_box",
    "compute_s0_relative_transform",
    "project_rel_box",
]


def _now_ms(now_ms: int | None) -> int:
    if now_ms is not None:
        return int(now_ms)
    return int(time.monotonic() * 1000)


def _to_png_bytes(image: bytes | bytearray | str | Path) -> bytes:
    if isinstance(image, (bytes, bytearray)):
        return bytes(image)
    return Path(image).read_bytes()


def _default_ask_pack(*args: Any, **kwargs: Any) -> Any:
    from fractalpus.jev_adapter import ask_pack

    return ask_pack(*args, **kwargs)


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


@dataclass(frozen=True)
class WindowGeometry:
    """Physical/logical window bounds and DPI scale factor."""

    x: int
    y: int
    width: int
    height: int
    dpi_scale: float = 1.0

    def __post_init__(self) -> None:
        if int(self.width) <= 0 or int(self.height) <= 0:
            raise ValueError(
                f"WindowGeometry width/height must be > 0, got {self.width}x{self.height}"
            )
        dpi = float(self.dpi_scale)
        if not math.isfinite(dpi) or dpi <= 0.0:
            raise ValueError(f"dpi_scale must be finite and > 0, got {self.dpi_scale!r}")
        object.__setattr__(self, "x", int(self.x))
        object.__setattr__(self, "y", int(self.y))
        object.__setattr__(self, "width", int(self.width))
        object.__setattr__(self, "height", int(self.height))
        object.__setattr__(self, "dpi_scale", dpi)

    def to_dict(self) -> dict[str, Any]:
        return {
            "x": self.x,
            "y": self.y,
            "width": self.width,
            "height": self.height,
            "dpi_scale": self.dpi_scale,
        }

    @classmethod
    def from_any(cls, raw: WindowGeometry | Mapping[str, Any]) -> WindowGeometry:
        if isinstance(raw, cls):
            return raw
        if not isinstance(raw, Mapping):
            raise TypeError(
                f"Expected WindowGeometry or mapping, got {type(raw).__name__}"
            )
        return cls(
            x=int(raw.get("x", 0)),
            y=int(raw.get("y", 0)),
            width=int(raw["width"]),
            height=int(raw["height"]),
            dpi_scale=float(raw.get("dpi_scale", 1.0)),
        )


def compute_rel_box(
    box_px: tuple[int, int, int, int],
    geometry: WindowGeometry,
) -> tuple[float, float, float, float]:
    """Compute normalized ``(rx1, ry1, rx2, ry2)`` in ``[0.0, 1.0]`` within window bounds."""
    x1, y1, x2, y2 = (int(box_px[0]), int(box_px[1]), int(box_px[2]), int(box_px[3]))
    rx1 = _clamp((x1 - geometry.x) / geometry.width, 0.0, 1.0)
    ry1 = _clamp((y1 - geometry.y) / geometry.height, 0.0, 1.0)
    rx2 = _clamp((x2 - geometry.x) / geometry.width, 0.0, 1.0)
    ry2 = _clamp((y2 - geometry.y) / geometry.height, 0.0, 1.0)
    return (round(rx1, 6), round(ry1, 6), round(rx2, 6), round(ry2, 6))


def project_rel_box(
    rel_box: tuple[float, float, float, float],
    geometry: WindowGeometry,
) -> tuple[int, int, int, int]:
    """Project normalized ``(rx1, ry1, rx2, ry2)`` into pixel bounds for ``geometry``."""
    rx1, ry1, rx2, ry2 = (float(v) for v in rel_box)
    x1 = round(geometry.x + rx1 * geometry.width)
    y1 = round(geometry.y + ry1 * geometry.height)
    x2 = round(geometry.x + rx2 * geometry.width)
    y2 = round(geometry.y + ry2 * geometry.height)
    if x2 <= x1:
        x2 = x1 + 1
    if y2 <= y1:
        y2 = y1 + 1
    return (int(x1), int(y1), int(x2), int(y2))


def compute_s0_relative_transform(
    old_box_px: tuple[int, int, int, int],
    old_geometry: WindowGeometry,
    new_geometry: WindowGeometry,
    *,
    rel_box: tuple[float, float, float, float] | None = None,
) -> tuple[int, int, int, int]:
    """Deterministic ``$0`` S0 relative-anchor transform for DPI/window geometry drift.

    Handles:
    - Window origin translation (move)
    - Window resize (proportional remapping via normalized relative coordinates)
    - DPI scale factor changes (both when window physical dimensions scale with DPI
      and when logical window dimensions stay constant while ``dpi_scale`` changes)
    """
    effective_rel = (
        rel_box if rel_box is not None else compute_rel_box(old_box_px, old_geometry)
    )
    same_size = (
        new_geometry.width == old_geometry.width
        and new_geometry.height == old_geometry.height
    )
    dpi_changed = not math.isclose(
        old_geometry.dpi_scale, new_geometry.dpi_scale, rel_tol=0.0, abs_tol=1e-6
    )

    if same_size and dpi_changed:
        ratio = new_geometry.dpi_scale / old_geometry.dpi_scale
        ox1, oy1, ox2, oy2 = (int(v) for v in old_box_px)
        dx1 = round((ox1 - old_geometry.x) * ratio)
        dy1 = round((oy1 - old_geometry.y) * ratio)
        dx2 = round((ox2 - old_geometry.x) * ratio)
        dy2 = round((oy2 - old_geometry.y) * ratio)
        nx1 = new_geometry.x + dx1
        ny1 = new_geometry.y + dy1
        nx2 = max(nx1 + 1, new_geometry.x + dx2)
        ny2 = max(ny1 + 1, new_geometry.y + dy2)
        return (int(nx1), int(ny1), int(nx2), int(ny2))

    return project_rel_box(effective_rel, new_geometry)


def box_px_to_roi_norm_milli(
    box_px: tuple[int, int, int, int],
    geometry: WindowGeometry,
) -> tuple[int, int, int, int]:
    """Convert pixel ``(x1, y1, x2, y2)`` to ``RoiNormMilli`` ints in ``[0, 1000]``."""
    rx1, ry1, rx2, ry2 = compute_rel_box(box_px, geometry)
    mx1 = max(0, min(999, round(rx1 * 1000)))
    my1 = max(0, min(999, round(ry1 * 1000)))
    mx2 = max(mx1 + 1, min(1000, round(rx2 * 1000)))
    my2 = max(my1 + 1, min(1000, round(ry2 * 1000)))
    return (mx1, my1, mx2, my2)


def compute_drift_px(
    old_box: tuple[int, int, int, int],
    new_box: tuple[int, int, int, int],
) -> float:
    """Compute Euclidean pixel drift between old and new box centers."""
    old_cx = (old_box[0] + old_box[2]) / 2.0
    old_cy = (old_box[1] + old_box[3]) / 2.0
    new_cx = (new_box[0] + new_box[2]) / 2.0
    new_cy = (new_box[1] + new_box[3]) / 2.0
    return round(math.hypot(new_cx - old_cx, new_cy - old_cy), 3)


@dataclass(frozen=True)
class NormalizedSpatialAnchor:
    """Normalized relative-anchor metadata stored alongside a spatial UI anchor."""

    semantic_object_id: str
    window_id: str
    semantic_label: str
    rel_box: tuple[float, float, float, float]
    box_px: tuple[int, int, int, int]
    window_geometry: WindowGeometry
    visual_fingerprint: str
    version: int = 1
    updated_at_ms: int = 0

    def to_metadata(self) -> dict[str, Any]:
        return {
            "semantic_label": self.semantic_label,
            "rel_box": list(self.rel_box),
            "box_px": list(self.box_px),
            "window_geometry": self.window_geometry.to_dict(),
            "visual_fingerprint": self.visual_fingerprint,
            "drift_version": self.version,
            "updated_at_ms": self.updated_at_ms,
        }


@dataclass(frozen=True)
class DriftReceipt:
    """Versioned drift-healing receipt persisted in spatial UI memory."""

    version: int
    timestamp_ms: int
    semantic_object_id: str
    window_id: str
    old_box: tuple[int, int, int, int]
    new_box: tuple[int, int, int, int]
    drift_px: float
    dpi_scale: float
    heal_source: HealSource
    jev_receipt_id: str | None
    hosted_jev_reground: bool
    confidence: float
    reason: str
    cost_usd: float = 0.0
    execution_kind: str = "local_zero_cost"
    local_correlation_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "timestamp_ms": self.timestamp_ms,
            "semantic_object_id": self.semantic_object_id,
            "window_id": self.window_id,
            "old_box": list(self.old_box),
            "new_box": list(self.new_box),
            "drift_px": float(self.drift_px),
            "dpi_scale": float(self.dpi_scale),
            "heal_source": self.heal_source,
            "jev_receipt_id": self.jev_receipt_id,
            "hosted_jev_reground": bool(self.hosted_jev_reground),
            "confidence": float(self.confidence),
            "reason": self.reason,
            "cost_usd": float(self.cost_usd),
            "execution_kind": self.execution_kind,
            "local_correlation_id": self.local_correlation_id,
        }


@dataclass(frozen=True)
class DriftHealResult:
    """Structured outcome from :meth:`LayoutDriftHealer.heal`."""

    healed: bool
    status: HealStatus
    resolved_box: tuple[int, int, int, int] | None
    resolved_roi_norm_milli: tuple[int, int, int, int] | None
    receipt: DriftReceipt
    hard_wall_triggered: str | None = None
    escalation_reason: str | None = None
    memory_updated: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "healed": bool(self.healed),
            "status": self.status,
            "resolved_box": list(self.resolved_box) if self.resolved_box is not None else None,
            "resolved_roi_norm_milli": (
                list(self.resolved_roi_norm_milli)
                if self.resolved_roi_norm_milli is not None
                else None
            ),
            "receipt": self.receipt.to_dict(),
            "hard_wall_triggered": self.hard_wall_triggered,
            "escalation_reason": self.escalation_reason,
            "memory_updated": bool(self.memory_updated),
        }


@dataclass
class DriftHealerMetrics:
    """Structured metrics for cache hits, S0 transforms, hosted Jev, and fail-closed."""

    cache_hits: int = 0
    s0_transform_recoveries: int = 0
    hosted_jev_recoveries: int = 0
    fail_closed_escalations: int = 0

    def to_dict(self) -> dict[str, int]:
        return {
            "cache_hits": self.cache_hits,
            "s0_transform_recoveries": self.s0_transform_recoveries,
            "hosted_jev_recoveries": self.hosted_jev_recoveries,
            "fail_closed_escalations": self.fail_closed_escalations,
        }


def _extract_box_and_confidence(
    raw_answer: Any,
    *,
    frame_width: int,
    frame_height: int,
    geometry: WindowGeometry,
) -> tuple[tuple[int, int, int, int] | None, float]:
    """Parse a hosted ``jev-1.16.0`` ``box`` response into pixel ``(x1, y1, x2, y2)``."""
    candidate = raw_answer
    if isinstance(candidate, Mapping) and "reground_box" in candidate:
        candidate = candidate["reground_box"]

    confidence = 0.0
    box_vals: Any = None

    if isinstance(candidate, Mapping):
        confidence = float(candidate.get("confidence", candidate.get("score", 0.0)) or 0.0)
        for key in ("box_px", "bbox_px", "box", "bbox", "coords"):
            if key in candidate and candidate[key] is not None:
                box_vals = candidate[key]
                break
        if box_vals is None and all(k in candidate for k in ("x1", "y1", "x2", "y2")):
            box_vals = (
                candidate["x1"],
                candidate["y1"],
                candidate["x2"],
                candidate["y2"],
            )
    elif isinstance(candidate, (list, tuple)) and len(candidate) == 4:
        box_vals = candidate
        confidence = 1.0

    if not isinstance(box_vals, (list, tuple)) or len(box_vals) != 4:
        return (None, confidence)

    try:
        vals = [float(v) for v in box_vals]
    except (TypeError, ValueError):
        return (None, confidence)

    if not all(math.isfinite(v) for v in vals):
        return (None, confidence)

    # Normalized [0.0, 1.0] coordinates -> project into window pixel coordinates
    if all(0.0 <= v <= 1.0 for v in vals):
        x1 = round(geometry.x + vals[0] * frame_width)
        y1 = round(geometry.y + vals[1] * frame_height)
        x2 = round(geometry.x + vals[2] * frame_width)
        y2 = round(geometry.y + vals[3] * frame_height)
    else:
        x1, y1, x2, y2 = (round(v) for v in vals)

    if x2 <= x1 or y2 <= y1:
        return (None, confidence)
    return ((int(x1), int(y1), int(x2), int(y2)), float(confidence))


class LayoutDriftHealer:
    """Self-healing spatial UI drift detector and auto-regrounder.

    Composes ``$0`` S0 relative-anchor transforms with hosted ``jev-1.16.0``
    Vision ``box`` escalation, atomic ``SpatialUIMemoryGraph`` updates, and
    fail-closed Standing Human Authority enforcement.
    """

    def __init__(
        self,
        memory_graph: Any | None = None,
        *,
        standing_authority: StandingAuthorityEnvelope | None = None,
        min_confidence: float = 0.70,
        ask_pack_fn: Callable[..., Any] | None = None,
        endpoint: str = HOSTED_JEV_ENDPOINT,
        model_id: str = HOSTED_JEV_MODEL_ID,
        kill_switch_check: Callable[[], bool] | None = None,
    ) -> None:
        self.memory_graph = memory_graph
        self.standing_authority = (
            standing_authority
            if standing_authority is not None
            else StandingAuthorityEnvelope(enabled=False)
        )
        self.min_confidence = float(min_confidence)
        self._ask_pack_fn = ask_pack_fn
        self.endpoint = endpoint
        self.model_id = model_id
        self._kill_switch_check = kill_switch_check
        self._metrics = DriftHealerMetrics()
        self._receipts: list[DriftReceipt] = []

    @property
    def metrics(self) -> DriftHealerMetrics:
        return self._metrics

    @property
    def receipts(self) -> tuple[DriftReceipt, ...]:
        return tuple(self._receipts)

    def _check_safety_walls(
        self,
        *,
        action_kind: str,
        target_label: str,
        ui_text: str = "",
        context: Mapping[str, Any] | None = None,
    ) -> tuple[bool, str | None, str]:
        """Fail-closed check for kill switch and all 5 Standing Human Authority hard walls."""
        if self._kill_switch_check is not None:
            try:
                if self._kill_switch_check():
                    return (True, "kill_switch", "Kill switch is active; drift healing halted fail-closed.")
            except KillSwitchError as exc:
                return (True, "kill_switch", f"Kill switch triggered: {exc}")

        eval_ctx: dict[str, Any] = dict(context) if isinstance(context, Mapping) else {}
        if eval_ctx.get("kill_switch") is True:
            return (True, "kill_switch", "Kill switch flag set in context; drift healing halted fail-closed.")

        raw_ui_text = "" if ui_text is None else str(ui_text)
        existing_payload = eval_ctx.get("payload")
        if existing_payload is None:
            eval_ctx["payload"] = raw_ui_text
        else:
            eval_ctx["payload"] = f"{existing_payload} {raw_ui_text}".strip()

        wall = self.standing_authority.check_immutable_hard_walls(
            action_kind, target_label, eval_ctx
        )
        if wall.blocked:
            bucket_class = BUCKET_A_IMMUTABLE_HARD_WALLS.get(wall.wall_id or "", "")
            reason = (
                f"Standing Human Authority hard wall triggered ({wall.wall_id}"
                f"{f'/{bucket_class}' if bucket_class else ''}): {wall.reason}"
            )
            return (True, wall.wall_id, reason)
        return (False, None, "")

    def _extract_anchor_state(
        self,
        *,
        semantic_object_id: str,
        window_id: str,
        current_geometry: WindowGeometry,
        now_ms: int | None = None,
    ) -> tuple[
        Any | None,
        tuple[int, int, int, int],
        WindowGeometry | None,
        tuple[float, float, float, float] | None,
        str | None,
        int,
        bool,
        str | None,
    ]:
        """Extract stored anchor geometry, box_px, rel_box, fingerprint, version, and freshness."""
        anchor = None
        anchor_fresh = False
        stale_reason: str | None = None
        if self.memory_graph is not None:
            query = self.memory_graph.query_anchor(
                semantic_object_id,
                window_id=window_id,
                now_ms=now_ms,
            )
            anchor = query.anchor
            if anchor is not None:
                query_fresh = bool(getattr(query, "fresh", False))
                query_status = str(getattr(query, "status", "needs_reobserve"))
                query_reason = str(getattr(query, "reason", "") or "")
                anchor_occluded = bool(getattr(anchor, "occluded", False))
                if (
                    query_fresh
                    and query_status != "needs_reobserve"
                    and not anchor_occluded
                ):
                    anchor_fresh = True
                elif anchor_occluded and (
                    not query_reason or query_reason == "verified"
                ):
                    stale_reason = "anchor_occluded"
                elif query_reason and query_reason != "verified":
                    stale_reason = query_reason
                else:
                    stale_reason = "needs_reobserve"

        if anchor is None:
            return (None, (0, 0, 1, 1), None, None, None, 0, False, "anchor_not_found")

        meta = anchor.metadata if isinstance(anchor.metadata, Mapping) else {}
        raw_geom = meta.get("window_geometry")
        old_geom = (
            WindowGeometry.from_any(raw_geom)
            if isinstance(raw_geom, Mapping)
            else WindowGeometry(
                x=0,
                y=0,
                width=current_geometry.width,
                height=current_geometry.height,
                dpi_scale=anchor.dpi_scale,
            )
        )

        raw_rel = meta.get("rel_box")
        rel_box: tuple[float, float, float, float] | None = None
        if isinstance(raw_rel, (list, tuple)) and len(raw_rel) == 4:
            rel_box = (
                float(raw_rel[0]),
                float(raw_rel[1]),
                float(raw_rel[2]),
                float(raw_rel[3]),
            )
        else:
            r = anchor.roi_norm_milli
            rel_box = (r[0] / 1000.0, r[1] / 1000.0, r[2] / 1000.0, r[3] / 1000.0)

        raw_box = meta.get("box_px")
        if isinstance(raw_box, (list, tuple)) and len(raw_box) == 4:
            old_box = (int(raw_box[0]), int(raw_box[1]), int(raw_box[2]), int(raw_box[3]))
        else:
            old_box = project_rel_box(rel_box, old_geom)

        stored_fp = meta.get("visual_fingerprint")
        if not isinstance(stored_fp, str) or not stored_fp.strip():
            stored_fp = anchor.element_fingerprint

        drift_version = int(meta.get("drift_version", anchor.layout_version) or 0)
        return (
            anchor,
            old_box,
            old_geom,
            rel_box,
            stored_fp,
            drift_version,
            anchor_fresh,
            stale_reason,
        )

    def detect_pre_click_drift(
        self,
        *,
        old_geometry: WindowGeometry | None,
        current_geometry: WindowGeometry,
        stored_fingerprint: str | None = None,
        current_visual_fingerprint: str | None = None,
    ) -> tuple[bool, list[str]]:
        """Detect pre-click DPI scale, window bounds, or visual fingerprint drift."""
        reasons: list[str] = []
        if old_geometry is None:
            reasons.append("missing_stored_anchor")
            return (True, reasons)

        if not math.isclose(
            old_geometry.dpi_scale,
            current_geometry.dpi_scale,
            rel_tol=0.0,
            abs_tol=1e-6,
        ):
            reasons.append(
                f"dpi_scale_drift:{old_geometry.dpi_scale}->{current_geometry.dpi_scale}"
            )
        if (old_geometry.x, old_geometry.y) != (current_geometry.x, current_geometry.y):
            reasons.append(
                f"window_origin_drift:({old_geometry.x},{old_geometry.y})->"
                f"({current_geometry.x},{current_geometry.y})"
            )
        if (old_geometry.width, old_geometry.height) != (
            current_geometry.width,
            current_geometry.height,
        ):
            reasons.append(
                f"window_size_drift:{old_geometry.width}x{old_geometry.height}->"
                f"{current_geometry.width}x{current_geometry.height}"
            )
        if (
            current_visual_fingerprint is not None
            and stored_fingerprint is not None
            and current_visual_fingerprint != stored_fingerprint
        ):
            reasons.append("visual_fingerprint_mismatch")

        return (len(reasons) > 0, reasons)

    def _call_hosted_jev_box(
        self,
        *,
        screenshot_png: bytes | bytearray | str | Path,
        semantic_label: str,
        semantic_object_id: str,
        current_geometry: WindowGeometry,
        sensitive_regions: Sequence[tuple[int, int, int, int]] | None = None,
        ask_pack_fn: Callable[..., Any] | None = None,
        capture_provenance: str = "isolated_hdesk_hwnd",
    ) -> tuple[
        tuple[int, int, int, int] | None,
        float,
        str | None,
        float,
        str,
        str,
    ]:
        """Escalate to hosted ``jev-1.16.0`` Vision ``box`` endpoint with redaction."""
        raw_png = _to_png_bytes(screenshot_png)
        redacted_png, redacted_count = redact_png_regions(
            raw_png,
            sensitive_regions,
            fill_rgb=(0, 0, 0),
        )
        frame_w, frame_h, _ = load_png_rgb(redacted_png)
        frame_sha256 = hashlib.sha256(redacted_png).hexdigest()

        caller = ask_pack_fn or self._ask_pack_fn or _default_ask_pack
        target_desc = semantic_label.strip() or semantic_object_id
        state = {
            "task": "ghost_hands_layout_drift_reground",
            "semantic_object_id": semantic_object_id,
            "semantic_label": target_desc,
            "endpoint": self.endpoint,
            "window_geometry": current_geometry.to_dict(),
            "redacted_regions": redacted_count,
            "frame_sha256": frame_sha256,
        }
        questions = [
            {
                "id": "reground_box",
                "type": "box",
                "instructions": f"Locate UI target '{target_desc}' and return its bounding box.",
            }
        ]

        decision = caller(
            state,
            questions,
            model=self.model_id,
            assets={"frame.png": redacted_png},
            enable_images=True,
            capture_provenance=capture_provenance,
            caller_scope="fractalpus.ghost_hands.layout_drift_healer",
        )

        def _clean_receipt(val: Any) -> str | None:
            if val is None or isinstance(val, bool):
                return None
            cleaned = str(val).strip()
            return cleaned if cleaned else None

        receipt_keys = (
            "provider_receipt_id",
            "jev_receipt_id",
            "receipt_id",
            "call_id",
            "request_id",
        )
        if isinstance(decision, Mapping):
            status = str(decision.get("status", "ok"))
            raw_answer = decision.get("answer")
            input_tokens = decision.get("input_tokens")
            output_tokens = decision.get("output_tokens")
            reported_cost = decision.get("cost_usd")
            receipt_id = next(
                (
                    cleaned
                    for key in receipt_keys
                    if (cleaned := _clean_receipt(decision.get(key))) is not None
                ),
                None,
            )
            error_msg = decision.get("error") or decision.get("http_error_summary")
        else:
            status = str(getattr(decision, "status", "ok"))
            raw_answer = getattr(decision, "answer", None)
            input_tokens = getattr(decision, "input_tokens", None)
            output_tokens = getattr(decision, "output_tokens", None)
            reported_cost = getattr(decision, "cost_usd", None)
            receipt_id = next(
                (
                    cleaned
                    for key in receipt_keys
                    if (cleaned := _clean_receipt(getattr(decision, key, None))) is not None
                ),
                None,
            )
            error_msg = (
                getattr(decision, "http_error_summary", None)
                or getattr(decision, "fallback_reason", None)
                or getattr(decision, "error_code", None)
            )

        if reported_cost is not None:
            cost_usd = float(reported_cost)
        else:
            estimated = estimate_hosted_jev_cost_usd(
                int(input_tokens or 0),
                int(output_tokens or 0),
            )
            cost_usd = float(estimated) if estimated is not None else 0.0

        # Separate local tracing hash ONLY — never used as a provider receipt ID.
        corr_digest = hashlib.sha256(
            json.dumps(
                {
                    "endpoint": self.endpoint,
                    "model": self.model_id,
                    "frame_sha256": frame_sha256,
                    "answer": raw_answer,
                },
                sort_keys=True,
                default=str,
            ).encode("utf-8")
        ).hexdigest()[:20]
        local_correlation_id = f"corr_{corr_digest}"

        if status != "ok":
            return (
                None,
                0.0,
                receipt_id,
                cost_usd,
                f"hosted_jev_box_failed:status={status},error={error_msg}",
                local_correlation_id,
            )

        if not receipt_id:
            return (
                None,
                0.0,
                None,
                cost_usd,
                "provider_receipt_missing",
                local_correlation_id,
            )

        box_px, confidence = _extract_box_and_confidence(
            raw_answer,
            frame_width=frame_w,
            frame_height=frame_h,
            geometry=current_geometry,
        )
        if box_px is None:
            return (
                None,
                confidence,
                receipt_id,
                cost_usd,
                "hosted_jev_box_invalid_or_missing_coords",
                local_correlation_id,
            )
        return (
            box_px,
            confidence,
            receipt_id,
            cost_usd,
            "hosted_jev_box_regrounded",
            local_correlation_id,
        )

    def heal(
        self,
        *,
        semantic_object_id: str,
        window_id: str,
        current_geometry: WindowGeometry | Mapping[str, Any],
        semantic_label: str = "",
        current_visual_fingerprint: str | None = None,
        zero_delta_triggered: bool = False,
        s0_retry_zero_delta: bool = False,
        screenshot_png: bytes | bytearray | str | Path | None = None,
        sensitive_regions: Sequence[tuple[int, int, int, int]] | None = None,
        action_kind: str = "click",
        ui_text: str = "",
        context: Mapping[str, Any] | None = None,
        ask_pack_fn: Callable[..., Any] | None = None,
        capture_provenance: str = "isolated_hdesk_hwnd",
        now_ms: int | None = None,
    ) -> DriftHealResult:
        """Detect drift and heal via S0 relative transform or hosted ``jev-1.16.0`` Vision."""
        geom = WindowGeometry.from_any(current_geometry)
        ts = _now_ms(now_ms)
        target_label = f"{window_id}:{semantic_object_id}"
        if semantic_label:
            target_label = f"{target_label} ({semantic_label})"

        (
            anchor,
            old_box,
            old_geom,
            rel_box,
            stored_fp,
            prev_version,
            anchor_fresh,
            stale_reason,
        ) = self._extract_anchor_state(
            semantic_object_id=semantic_object_id,
            window_id=window_id,
            current_geometry=geom,
            now_ms=ts,
        )
        next_version = prev_version + 1

        # 0. Fail-Closed Safety & Standing Human Authority Gate
        blocked, wall_id, wall_reason = self._check_safety_walls(
            action_kind=action_kind,
            target_label=target_label,
            ui_text=ui_text,
            context=context,
        )
        if blocked:
            receipt = DriftReceipt(
                version=next_version,
                timestamp_ms=ts,
                semantic_object_id=semantic_object_id,
                window_id=window_id,
                old_box=old_box,
                new_box=old_box,
                drift_px=0.0,
                dpi_scale=geom.dpi_scale,
                heal_source="fail_closed",
                jev_receipt_id=None,
                hosted_jev_reground=False,
                confidence=0.0,
                reason=wall_reason,
                cost_usd=0.0,
                execution_kind="local_zero_cost",
            )
            self._metrics.fail_closed_escalations += 1
            self._receipts.append(receipt)
            return DriftHealResult(
                healed=False,
                status="escalated_fail_closed",
                resolved_box=None,
                resolved_roi_norm_milli=None,
                receipt=receipt,
                hard_wall_triggered=wall_id,
                escalation_reason=wall_reason,
                memory_updated=False,
            )

        drifted, drift_reasons = self.detect_pre_click_drift(
            old_geometry=old_geom,
            current_geometry=geom,
            stored_fingerprint=stored_fp,
            current_visual_fingerprint=current_visual_fingerprint,
        )
        if anchor is not None and not anchor_fresh:
            stale_tag = stale_reason or "needs_reobserve"
            if stale_tag not in drift_reasons:
                drift_reasons.append(stale_tag)
            drifted = True

        # 1. Clean Cache Hit (requires fresh, unoccluded anchor, no zero-delta, no drift)
        if (
            anchor is not None
            and anchor_fresh
            and not zero_delta_triggered
            and not drifted
        ):
            roi_milli = box_px_to_roi_norm_milli(old_box, geom)
            receipt = DriftReceipt(
                version=prev_version or 1,
                timestamp_ms=ts,
                semantic_object_id=semantic_object_id,
                window_id=window_id,
                old_box=old_box,
                new_box=old_box,
                drift_px=0.0,
                dpi_scale=geom.dpi_scale,
                heal_source="cache_hit",
                jev_receipt_id=None,
                hosted_jev_reground=False,
                confidence=1.0,
                reason="spatial_anchor_cache_hit",
                cost_usd=0.0,
                execution_kind="local_zero_cost",
            )
            self._metrics.cache_hits += 1
            self._receipts.append(receipt)
            return DriftHealResult(
                healed=True,
                status="cache_hit",
                resolved_box=old_box,
                resolved_roi_norm_milli=roi_milli,
                receipt=receipt,
                memory_updated=False,
            )

        # 2. Step 1 — $0 S0 Deterministic Normalized Relative-Anchor Transform
        fingerprint_mismatch = "visual_fingerprint_mismatch" in drift_reasons
        geometry_changed = any(
            r.startswith(("dpi_scale_drift:", "window_origin_drift:", "window_size_drift:"))
            for r in drift_reasons
        )
        can_use_s0 = (
            anchor is not None
            and anchor_fresh
            and old_geom is not None
            and geometry_changed
            and not fingerprint_mismatch
            and not s0_retry_zero_delta
        )

        if can_use_s0 and old_geom is not None:
            new_box = compute_s0_relative_transform(
                old_box, old_geom, geom, rel_box=rel_box
            )
            drift_px = compute_drift_px(old_box, new_box)
            new_rel = compute_rel_box(new_box, geom)
            new_roi = box_px_to_roi_norm_milli(new_box, geom)
            receipt = DriftReceipt(
                version=next_version,
                timestamp_ms=ts,
                semantic_object_id=semantic_object_id,
                window_id=window_id,
                old_box=old_box,
                new_box=new_box,
                drift_px=drift_px,
                dpi_scale=geom.dpi_scale,
                heal_source="s0_relative_transform",
                jev_receipt_id=None,
                hosted_jev_reground=False,
                confidence=1.0,
                reason=f"s0_relative_transform:{','.join(drift_reasons)}",
                cost_usd=0.0,
                execution_kind="local_zero_cost",
            )
            memory_updated = False
            if self.memory_graph is not None and hasattr(
                self.memory_graph, "apply_drift_heal"
            ):
                self.memory_graph.apply_drift_heal(
                    semantic_object_id=semantic_object_id,
                    window_id=window_id,
                    new_roi_norm_milli=new_roi,
                    dpi_scale=geom.dpi_scale,
                    drift_receipt=receipt.to_dict(),
                    anchor_metadata={
                        "semantic_label": semantic_label or semantic_object_id,
                        "rel_box": list(new_rel),
                        "box_px": list(new_box),
                        "window_geometry": geom.to_dict(),
                        "visual_fingerprint": (
                            current_visual_fingerprint or stored_fp or ""
                        ),
                        "drift_version": next_version,
                        "updated_at_ms": ts,
                    },
                    now_ms=ts,
                )
                memory_updated = True

            self._metrics.s0_transform_recoveries += 1
            self._receipts.append(receipt)
            return DriftHealResult(
                healed=True,
                status="healed_s0",
                resolved_box=new_box,
                resolved_roi_norm_milli=new_roi,
                receipt=receipt,
                memory_updated=memory_updated,
            )

        # 3. Step 2 — Hosted jev-1.16.0 Vision (box endpoint) Auto-Regrounding
        if screenshot_png is None:
            reason = (
                f"needs_reobserve:{stale_reason};hosted_jev_reground_required_but_no_screenshot_supplied"
                if anchor is not None and not anchor_fresh and stale_reason
                else "hosted_jev_reground_required_but_no_screenshot_supplied"
            )
            receipt = DriftReceipt(
                version=next_version,
                timestamp_ms=ts,
                semantic_object_id=semantic_object_id,
                window_id=window_id,
                old_box=old_box,
                new_box=old_box,
                drift_px=0.0,
                dpi_scale=geom.dpi_scale,
                heal_source="fail_closed",
                jev_receipt_id=None,
                hosted_jev_reground=False,
                confidence=0.0,
                reason=reason,
                cost_usd=0.0,
                execution_kind="local_zero_cost",
            )
            self._metrics.fail_closed_escalations += 1
            self._receipts.append(receipt)
            return DriftHealResult(
                healed=False,
                status="escalated_fail_closed",
                resolved_box=None,
                resolved_roi_norm_milli=None,
                receipt=receipt,
                escalation_reason=reason,
                memory_updated=False,
            )

        (
            new_box,
            confidence,
            jev_receipt_id,
            cost_usd,
            jev_reason,
            local_correlation_id,
        ) = self._call_hosted_jev_box(
            screenshot_png=screenshot_png,
            semantic_label=semantic_label,
            semantic_object_id=semantic_object_id,
            current_geometry=geom,
            sensitive_regions=sensitive_regions,
            ask_pack_fn=ask_pack_fn,
            capture_provenance=capture_provenance,
        )

        if new_box is None or confidence < self.min_confidence or not jev_receipt_id:
            if not jev_receipt_id:
                fail_reason = f"fail_closed_jev_reground:{jev_reason}"
                receipt_exec_kind = "unverified_hosted_response"
                receipt_hosted_flag = False
                receipt_confidence = 0.0
            elif new_box is not None and confidence < self.min_confidence:
                fail_reason = (
                    f"fail_closed_low_confidence:{confidence:.4f}<{self.min_confidence:.4f}"
                )
                receipt_exec_kind = "hosted_api"
                receipt_hosted_flag = True
                receipt_confidence = confidence
            else:
                fail_reason = f"fail_closed_jev_reground:{jev_reason}"
                receipt_exec_kind = "hosted_api"
                receipt_hosted_flag = True
                receipt_confidence = confidence
            receipt = DriftReceipt(
                version=next_version,
                timestamp_ms=ts,
                semantic_object_id=semantic_object_id,
                window_id=window_id,
                old_box=old_box,
                new_box=old_box,
                drift_px=0.0,
                dpi_scale=geom.dpi_scale,
                heal_source="fail_closed",
                jev_receipt_id=jev_receipt_id,
                hosted_jev_reground=receipt_hosted_flag,
                confidence=receipt_confidence,
                reason=fail_reason,
                cost_usd=cost_usd,
                execution_kind=receipt_exec_kind,
                local_correlation_id=local_correlation_id,
            )
            self._metrics.fail_closed_escalations += 1
            self._receipts.append(receipt)
            return DriftHealResult(
                healed=False,
                status="escalated_fail_closed",
                resolved_box=None,
                resolved_roi_norm_milli=None,
                receipt=receipt,
                escalation_reason=fail_reason,
                memory_updated=False,
            )

        drift_px = compute_drift_px(old_box, new_box)
        new_rel = compute_rel_box(new_box, geom)
        new_roi = box_px_to_roi_norm_milli(new_box, geom)
        receipt = DriftReceipt(
            version=next_version,
            timestamp_ms=ts,
            semantic_object_id=semantic_object_id,
            window_id=window_id,
            old_box=old_box,
            new_box=new_box,
            drift_px=drift_px,
            dpi_scale=geom.dpi_scale,
            heal_source="hosted_jev_vision",
            jev_receipt_id=jev_receipt_id,
            hosted_jev_reground=True,
            confidence=confidence,
            reason=jev_reason,
            cost_usd=cost_usd,
            execution_kind="hosted_api",
            local_correlation_id=local_correlation_id,
        )

        memory_updated = False
        if self.memory_graph is not None and hasattr(
            self.memory_graph, "apply_drift_heal"
        ):
            self.memory_graph.apply_drift_heal(
                semantic_object_id=semantic_object_id,
                window_id=window_id,
                new_roi_norm_milli=new_roi,
                dpi_scale=geom.dpi_scale,
                drift_receipt=receipt.to_dict(),
                anchor_metadata={
                    "semantic_label": semantic_label or semantic_object_id,
                    "rel_box": list(new_rel),
                    "box_px": list(new_box),
                    "window_geometry": geom.to_dict(),
                    "visual_fingerprint": (
                        current_visual_fingerprint or stored_fp or ""
                    ),
                    "drift_version": next_version,
                    "updated_at_ms": ts,
                },
                now_ms=ts,
            )
            memory_updated = True

        self._metrics.hosted_jev_recoveries += 1
        self._receipts.append(receipt)
        return DriftHealResult(
            healed=True,
            status="healed_jev_vision",
            resolved_box=new_box,
            resolved_roi_norm_milli=new_roi,
            receipt=receipt,
            memory_updated=memory_updated,
        )
