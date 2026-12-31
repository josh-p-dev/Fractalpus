"""GTA1 K-Candidate Test-Time Grounding Judge & DPI-Normalized Coordinates.

Pure Python standard library + internal Fractalpus SSOT imports only (zero
Pillow/numpy dependencies).

Provides:
- :class:`RoiNormMilli`: strictly validated ``[0..1000]`` integer bounding box.
- :class:`MonitorDpiGeometry` + bidirectional :func:`px_box_to_roi_norm_milli`
  and :func:`roi_norm_milli_to_px_box` supporting mixed-DPI multi-monitor setups
  (100% / 125% / 150% / 200% / arbitrary positive scale factors) and non-zero
  virtual desktop origins.
- :func:`verify_redacted_regions_black`: pure-stdlib verification that every
  pixel inside ``sensitive_regions`` is strictly ``#000000`` before wire send.
- :func:`build_screenseeker_zoom_plan`: 2-level ScreenSeekeR recursive crop-zoom
  plan builder reusing ``som_zoom_grounder.compute_zoom_crop_bbox``.
- :func:`judge_candidates_gta1` / :class:`Gta1GroundingJudge`: single batched
  ``jev-1.16.0`` ``choice``/``score`` pass over ``K`` candidates with
  3-outcome confidence gating (``act`` / ``escalate`` / ``hold``) and canonical
  ``DecisionContractV1`` / ``DecisionEffectV1`` emission.

Honesty & privacy invariants:
- Imports ``HOSTED_JEV_ENDPOINT``, ``HOSTED_JEV_MODEL_ID``, and
  ``estimate_hosted_jev_cost_usd`` from ``fractalpus.budget.ledger``.
- Never fabricates local-only Jev execution: when no ``transport`` is injected
  and live hosted credentials are unconfigured, fails closed with
  ``outcome="hold"`` and ``execution_kind="fail_closed"``.
"""

from __future__ import annotations

import base64
import hashlib
import math
import os
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    estimate_hosted_jev_cost_usd,
)

ORGAN_ID: str = "fractalpus.ghost_hands.gta1_grounding_judge"

EXECUTION_KIND_HOSTED_API: str = "hosted_api"
EXECUTION_KIND_FAIL_CLOSED: str = "fail_closed"

OUTCOME_ACT: str = "act"
OUTCOME_ESCALATE: str = "escalate"
OUTCOME_HOLD: str = "hold"

DEFAULT_GTA1_TOP_K: int = 3
DEFAULT_ACT_THRESHOLD: float = 0.75
DEFAULT_ESCALATE_THRESHOLD: float = 0.45
DEFAULT_MIN_MARGIN: float = 0.15
DEFAULT_MAX_ZOOM_LEVELS: int = 2

_VALID_SPACES = ("physical", "logical")
_VALID_BOX_FORMATS = ("xywh", "xyxy")

__all__ = [
    "ORGAN_ID",
    "EXECUTION_KIND_HOSTED_API",
    "EXECUTION_KIND_FAIL_CLOSED",
    "OUTCOME_ACT",
    "OUTCOME_ESCALATE",
    "OUTCOME_HOLD",
    "DEFAULT_GTA1_TOP_K",
    "DEFAULT_ACT_THRESHOLD",
    "DEFAULT_ESCALATE_THRESHOLD",
    "DEFAULT_MIN_MARGIN",
    "DEFAULT_MAX_ZOOM_LEVELS",
    "RoiNormMilli",
    "MonitorDpiGeometry",
    "px_box_to_roi_norm_milli",
    "roi_norm_milli_to_px_box",
    "verify_redacted_regions_black",
    "Gta1Candidate",
    "Gta1JudgeConfig",
    "ScreenSeekerZoomPlan",
    "Gta1JudgeResult",
    "build_screenseeker_zoom_plan",
    "judge_candidates_gta1",
    "Gta1GroundingJudge",
]


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------


def _require_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an int (not bool), got {type(value).__name__}: {value!r}")
    return value


def _require_positive_finite_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a positive number, got {type(value).__name__}: {value!r}")
    fval = float(value)
    if not math.isfinite(fval) or fval <= 0.0:
        raise ValueError(f"{name} must be finite and > 0, got {value!r}")
    return fval


def _require_unit_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a float in [0.0, 1.0], got {value!r}")
    fval = float(value)
    if not math.isfinite(fval) or not (0.0 <= fval <= 1.0):
        raise ValueError(f"{name} must be finite and in [0.0, 1.0], got {value!r}")
    return fval


def _parse_score(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        fval = float(value)
        if math.isfinite(fval) and 0.0 <= fval <= 1.0:
            return fval
        return None
    if isinstance(value, Mapping):
        for key in ("score", "confidence", "noul", "probability", "value"):
            if key in value:
                parsed = _parse_score(value[key])
                if parsed is not None:
                    return parsed
    return None


def _make_call_id(seed: str) -> str:
    return f"jev_gta1_{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:16]}"


# ---------------------------------------------------------------------------
# DPI-normalized roi_norm_milli & multi-monitor geometry
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RoiNormMilli:
    """Strictly validated DPI-normalized bounding box in ``[0..1000]`` milli-units."""

    x0: int
    y0: int
    x1: int
    y1: int

    def __post_init__(self) -> None:
        x0 = _require_int(self.x0, "x0")
        y0 = _require_int(self.y0, "y0")
        x1 = _require_int(self.x1, "x1")
        y1 = _require_int(self.y1, "y1")
        if not (0 <= x0 < x1 <= 1000):
            raise ValueError(f"Invalid horizontal bounds for RoiNormMilli: x0={x0}, x1={x1} (require 0 <= x0 < x1 <= 1000)")
        if not (0 <= y0 < y1 <= 1000):
            raise ValueError(f"Invalid vertical bounds for RoiNormMilli: y0={y0}, y1={y1} (require 0 <= y0 < y1 <= 1000)")

    @property
    def width(self) -> int:
        return self.x1 - self.x0

    @property
    def height(self) -> int:
        return self.y1 - self.y0

    @property
    def center(self) -> tuple[int, int]:
        return ((self.x0 + self.x1) // 2, (self.y0 + self.y1) // 2)

    @property
    def area(self) -> int:
        return self.width * self.height

    def to_tuple(self) -> tuple[int, int, int, int]:
        return (self.x0, self.y0, self.x1, self.y1)

    def to_dict(self) -> dict[str, int]:
        return {"x0": self.x0, "y0": self.y0, "x1": self.x1, "y1": self.y1}

    @classmethod
    def from_tuple(cls, raw: Sequence[int]) -> RoiNormMilli:
        if not isinstance(raw, (tuple, list)) or len(raw) != 4:
            raise ValueError(f"roi_norm_milli must be a 4-tuple/list of ints, got {raw!r}")
        return cls(raw[0], raw[1], raw[2], raw[3])


@dataclass(frozen=True)
class MonitorDpiGeometry:
    """Monitor virtual desktop origin, physical pixel dimensions, and DPI scale factor."""

    monitor_id: str = "primary"
    origin_x: int = 0
    origin_y: int = 0
    width_px: int = 1920
    height_px: int = 1080
    dpi_scale: float = 1.0
    logical_origin_x: int | None = None
    logical_origin_y: int | None = None

    def __post_init__(self) -> None:
        _require_int(self.origin_x, "origin_x")
        _require_int(self.origin_y, "origin_y")
        w = _require_int(self.width_px, "width_px")
        h = _require_int(self.height_px, "height_px")
        if w <= 0 or h <= 0:
            raise ValueError(f"width_px and height_px must be > 0, got {w}x{h}")
        _require_positive_finite_float(self.dpi_scale, "dpi_scale")
        if self.logical_origin_x is not None:
            _require_int(self.logical_origin_x, "logical_origin_x")
        if self.logical_origin_y is not None:
            _require_int(self.logical_origin_y, "logical_origin_y")

    @property
    def scale_factor(self) -> float:
        return float(self.dpi_scale)

    @property
    def logical_width(self) -> int:
        return max(1, int(round(self.width_px / self.dpi_scale)))

    @property
    def logical_height(self) -> int:
        return max(1, int(round(self.height_px / self.dpi_scale)))

    @property
    def eff_logical_origin_x(self) -> int:
        if self.logical_origin_x is not None:
            return self.logical_origin_x
        return int(round(self.origin_x / self.dpi_scale))

    @property
    def eff_logical_origin_y(self) -> int:
        if self.logical_origin_y is not None:
            return self.logical_origin_y
        return int(round(self.origin_y / self.dpi_scale))


def _box_to_xyxy(box: Sequence[int | float], box_format: str) -> tuple[float, float, float, float]:
    if not isinstance(box, (tuple, list)) or len(box) != 4:
        raise ValueError(f"box must be a 4-element tuple/list, got {box!r}")
    for idx, val in enumerate(box):
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
            raise ValueError(f"box[{idx}] must be a finite number, got {val!r}")
    a, b, c, d = float(box[0]), float(box[1]), float(box[2]), float(box[3])
    if box_format == "xywh":
        if c <= 0.0 or d <= 0.0:
            raise ValueError(f"xywh box width/height must be > 0, got {box!r}")
        return (a, b, a + c, b + d)
    if box_format == "xyxy":
        if c <= a or d <= b:
            raise ValueError(f"xyxy box requires x1 > x0 and y1 > y0, got {box!r}")
        return (a, b, c, d)
    raise ValueError(f"Unsupported box_format={box_format!r}; expected one of {_VALID_BOX_FORMATS}")


def _clamp_non_empty_milli(a: int, b: int) -> tuple[int, int]:
    lo = max(0, min(1000, a))
    hi = max(0, min(1000, b))
    if hi <= lo:
        if lo < 1000:
            hi = lo + 1
        else:
            lo = 999
            hi = 1000
    return lo, hi


def px_box_to_roi_norm_milli(
    box: Sequence[int | float],
    monitor: MonitorDpiGeometry,
    *,
    space: str = "physical",
    box_format: str = "xywh",
) -> RoiNormMilli:
    """Convert a virtual-desktop pixel box to DPI-normalized :class:`RoiNormMilli`.

    Args:
        box: ``(x, y, w, h)`` when ``box_format="xywh"`` (default) or
            ``(x0, y0, x1, y1)`` when ``box_format="xyxy"``.
        monitor: Target monitor DPI geometry including virtual desktop origin.
        space: ``"physical"`` (default) or ``"logical"`` pixel coordinates.
        box_format: ``"xywh"`` (default) or ``"xyxy"``.
    """
    if space not in _VALID_SPACES:
        raise ValueError(f"Unsupported space={space!r}; expected one of {_VALID_SPACES}")
    x0, y0, x1, y1 = _box_to_xyxy(box, box_format)

    if space == "physical":
        lx0 = x0 - monitor.origin_x
        ly0 = y0 - monitor.origin_y
        lx1 = x1 - monitor.origin_x
        ly1 = y1 - monitor.origin_y
    else:
        scale = monitor.dpi_scale
        lx0 = (x0 - monitor.eff_logical_origin_x) * scale
        ly0 = (y0 - monitor.eff_logical_origin_y) * scale
        lx1 = (x1 - monitor.eff_logical_origin_x) * scale
        ly1 = (y1 - monitor.eff_logical_origin_y) * scale

    nx0 = int(round((lx0 * 1000.0) / monitor.width_px))
    ny0 = int(round((ly0 * 1000.0) / monitor.height_px))
    nx1 = int(round((lx1 * 1000.0) / monitor.width_px))
    ny1 = int(round((ly1 * 1000.0) / monitor.height_px))

    cx0, cx1 = _clamp_non_empty_milli(nx0, nx1)
    cy0, cy1 = _clamp_non_empty_milli(ny0, ny1)
    return RoiNormMilli(cx0, cy0, cx1, cy1)


def roi_norm_milli_to_px_box(
    roi: RoiNormMilli,
    monitor: MonitorDpiGeometry,
    *,
    space: str = "physical",
    box_format: str = "xywh",
) -> tuple[int, int, int, int]:
    """Convert :class:`RoiNormMilli` back to a virtual-desktop pixel box.

    Args:
        roi: Normalized ``[0..1000]`` box.
        monitor: Target monitor DPI geometry including virtual desktop origin.
        space: ``"physical"`` (default) or ``"logical"`` pixel coordinates.
        box_format: ``"xywh"`` (default) or ``"xyxy"``.
    """
    if space not in _VALID_SPACES:
        raise ValueError(f"Unsupported space={space!r}; expected one of {_VALID_SPACES}")
    if box_format not in _VALID_BOX_FORMATS:
        raise ValueError(f"Unsupported box_format={box_format!r}; expected one of {_VALID_BOX_FORMATS}")

    px0 = (roi.x0 * monitor.width_px) / 1000.0
    py0 = (roi.y0 * monitor.height_px) / 1000.0
    px1 = (roi.x1 * monitor.width_px) / 1000.0
    py1 = (roi.y1 * monitor.height_px) / 1000.0

    if space == "physical":
        ix0 = max(0, min(monitor.width_px - 1, int(round(px0))))
        iy0 = max(0, min(monitor.height_px - 1, int(round(py0))))
        ix1 = max(ix0 + 1, min(monitor.width_px, int(round(px1))))
        iy1 = max(iy0 + 1, min(monitor.height_px, int(round(py1))))
        ax0 = monitor.origin_x + ix0
        ay0 = monitor.origin_y + iy0
        ax1 = monitor.origin_x + ix1
        ay1 = monitor.origin_y + iy1
    else:
        lw = monitor.logical_width
        lh = monitor.logical_height
        scale = monitor.dpi_scale
        ix0 = max(0, min(lw - 1, int(round(px0 / scale))))
        iy0 = max(0, min(lh - 1, int(round(py0 / scale))))
        ix1 = max(ix0 + 1, min(lw, int(round(px1 / scale))))
        iy1 = max(iy0 + 1, min(lh, int(round(py1 / scale))))
        ax0 = monitor.eff_logical_origin_x + ix0
        ay0 = monitor.eff_logical_origin_y + iy0
        ax1 = monitor.eff_logical_origin_x + ix1
        ay1 = monitor.eff_logical_origin_y + iy1

    if box_format == "xywh":
        return (ax0, ay0, ax1 - ax0, ay1 - ay0)
    return (ax0, ay0, ax1, ay1)


# ---------------------------------------------------------------------------
# Hard Privacy Rail: pure-stdlib #000000 redaction verification
# ---------------------------------------------------------------------------


def verify_redacted_regions_black(
    png_bytes: bytes,
    sensitive_regions: Sequence[tuple[int, int, int, int]] | None,
) -> bool:
    """Return True iff every pixel inside ``sensitive_regions`` is strictly ``#000000``.

    Uses pure-stdlib PNG decoding (``load_png_rgb(..., force_stdlib=True)``) so
    no optional Pillow dependency is required.
    """
    if not sensitive_regions:
        return True

    from fractalpus.ghost_hands.jev_vision_pyramid import load_png_rgb

    try:
        width, height, rgb = load_png_rgb(png_bytes, force_stdlib=True)
    except Exception:
        return False

    stride = width * 3
    for rect in sensitive_regions:
        if not isinstance(rect, (tuple, list)) or len(rect) != 4:
            return False
        rx, ry, rw, rh = int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3])
        if rw <= 0 or rh <= 0:
            continue
        x0 = max(0, min(width, rx))
        y0 = max(0, min(height, ry))
        x1 = max(0, min(width, rx + rw))
        y1 = max(0, min(height, ry + rh))
        if x1 <= x0 or y1 <= y0:
            continue
        expected_zero = b"\x00" * ((x1 - x0) * 3)
        span_len = len(expected_zero)
        for y in range(y0, y1):
            off = y * stride + x0 * 3
            if rgb[off : off + span_len] != expected_zero:
                return False
    return True


# ---------------------------------------------------------------------------
# GTA1 K-Candidate Judge dataclasses & helpers
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Gta1Candidate:
    """Single candidate UI/DOM/tile region evaluated by the GTA1 judge."""

    candidate_id: str
    bbox_px: tuple[int, int, int, int]
    roi_norm_milli: RoiNormMilli | None = None
    label: str = ""
    source_tier: str = ""
    prior_score: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "bbox_px": list(self.bbox_px),
            "roi_norm_milli": list(self.roi_norm_milli.to_tuple()) if self.roi_norm_milli is not None else None,
            "label": self.label,
            "source_tier": self.source_tier,
            "prior_score": float(self.prior_score),
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class Gta1JudgeConfig:
    """Configuration for the GTA1 K-candidate judge and 3-outcome gating."""

    top_k: int = DEFAULT_GTA1_TOP_K
    act_threshold: float = DEFAULT_ACT_THRESHOLD
    escalate_threshold: float = DEFAULT_ESCALATE_THRESHOLD
    min_margin: float = DEFAULT_MIN_MARGIN
    max_zoom_levels: int = DEFAULT_MAX_ZOOM_LEVELS
    zoom_factor: float = 2.0
    padding_ratio: float = 0.35
    min_crop_px: int = 64
    model_id: str = HOSTED_JEV_MODEL_ID
    endpoint: str = HOSTED_JEV_ENDPOINT
    live: bool | None = None
    require_redaction_check: bool = True
    capture_provenance: str | None = None

    def __post_init__(self) -> None:
        k = _require_int(self.top_k, "top_k")
        if k < 1:
            raise ValueError(f"top_k must be >= 1, got {k}")
        act_t = _require_unit_float(self.act_threshold, "act_threshold")
        esc_t = _require_unit_float(self.escalate_threshold, "escalate_threshold")
        if esc_t > act_t:
            raise ValueError(f"escalate_threshold ({esc_t}) must be <= act_threshold ({act_t})")
        _require_unit_float(self.min_margin, "min_margin")
        mz = _require_int(self.max_zoom_levels, "max_zoom_levels")
        if mz < 1:
            raise ValueError(f"max_zoom_levels must be >= 1, got {mz}")
        _require_positive_finite_float(self.zoom_factor, "zoom_factor")
        if isinstance(self.padding_ratio, bool) or float(self.padding_ratio) < 0.0:
            raise ValueError(f"padding_ratio must be >= 0.0, got {self.padding_ratio!r}")
        mc = _require_int(self.min_crop_px, "min_crop_px")
        if mc < 1:
            raise ValueError(f"min_crop_px must be >= 1, got {mc}")


@dataclass(frozen=True)
class ScreenSeekerZoomPlan:
    """2-level ScreenSeekeR recursive crop-zoom trigger plan."""

    level: int
    max_levels: int
    focus_candidate_id: str
    focus_bbox_px: tuple[int, int, int, int]
    crop_bbox_px: tuple[int, int, int, int]
    frame_size: tuple[int, int]
    zoom_factor: float
    reason: str
    roi_norm_milli: RoiNormMilli | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "level": int(self.level),
            "max_levels": int(self.max_levels),
            "focus_candidate_id": self.focus_candidate_id,
            "focus_bbox_px": list(self.focus_bbox_px),
            "crop_bbox_px": list(self.crop_bbox_px),
            "frame_size": list(self.frame_size),
            "zoom_factor": float(self.zoom_factor),
            "reason": self.reason,
            "roi_norm_milli": list(self.roi_norm_milli.to_tuple()) if self.roi_norm_milli is not None else None,
        }


@dataclass(frozen=True)
class Gta1JudgeResult:
    """Structured outcome and verifiable receipt emitted by the GTA1 judge."""

    outcome: str
    selected_candidate_id: str | None
    selected_candidate: Gta1Candidate | None
    confidence: float
    margin: float
    runner_up_confidence: float
    candidate_scores: dict[str, float]
    zoom_plan: ScreenSeekerZoomPlan | None
    abstained: bool
    reason: str
    execution_kind: str
    model_id: str
    endpoint: str
    jev_call_id: str | None
    tokens_used: int
    cost_usd_est: float
    latency_ms: float
    redaction_verified: bool
    redacted_regions_count: int
    decision_contract: dict[str, Any]
    decision_effect: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "selected_candidate_id": self.selected_candidate_id,
            "selected_candidate": self.selected_candidate.to_dict() if self.selected_candidate else None,
            "confidence": float(self.confidence),
            "margin": float(self.margin),
            "runner_up_confidence": float(self.runner_up_confidence),
            "candidate_scores": dict(self.candidate_scores),
            "zoom_plan": self.zoom_plan.to_dict() if self.zoom_plan is not None else None,
            "abstained": bool(self.abstained),
            "reason": self.reason,
            "execution_kind": self.execution_kind,
            "model_id": self.model_id,
            "endpoint": self.endpoint,
            "jev_call_id": self.jev_call_id,
            "tokens_used": int(self.tokens_used),
            "cost_usd_est": float(self.cost_usd_est),
            "latency_ms": float(self.latency_ms),
            "redaction_verified": bool(self.redaction_verified),
            "redacted_regions_count": int(self.redacted_regions_count),
            "decision_contract": dict(self.decision_contract),
            "decision_effect": dict(self.decision_effect),
        }


def build_screenseeker_zoom_plan(
    candidate: Gta1Candidate,
    frame_size: tuple[int, int],
    *,
    level: int = 1,
    max_levels: int = DEFAULT_MAX_ZOOM_LEVELS,
    zoom_factor: float = 2.0,
    padding_ratio: float = 0.35,
    min_crop_px: int = 64,
    prev_crop_size: tuple[int, int] | None = None,
    reason: str = "borderline_confidence",
    monitor: MonitorDpiGeometry | None = None,
) -> ScreenSeekerZoomPlan | None:
    """Build a ScreenSeekeR recursive crop-zoom plan for ``candidate``.

    Returns ``None`` when ``level > max_levels`` or ``level < 1``.
    Reuses :func:`fractalpus.ghost_hands.som_zoom_grounder.compute_zoom_crop_bbox`
    and :func:`fractalpus.ghost_hands.som_zoom_grounder.bbox_to_roi_norm_milli`.
    """
    if level < 1 or level > max_levels:
        return None
    fw, fh = int(frame_size[0]), int(frame_size[1])
    if fw <= 0 or fh <= 0:
        return None

    from fractalpus.ghost_hands.som_zoom_grounder import (
        bbox_to_roi_norm_milli,
        compute_zoom_crop_bbox,
    )

    ox = monitor.origin_x if monitor is not None else 0
    oy = monitor.origin_y if monitor is not None else 0
    if ox != 0 or oy != 0:
        cx, cy, cw, ch = candidate.bbox_px
        local_bbox = (cx - ox, cy - oy, cw, ch)
        local_crop = compute_zoom_crop_bbox(
            local_bbox,
            (fw, fh),
            zoom_factor=zoom_factor,
            padding_ratio=padding_ratio,
            min_crop_px=min_crop_px,
            prev_crop_size=prev_crop_size,
        )
        crop_bbox = (local_crop[0] + ox, local_crop[1] + oy, local_crop[2], local_crop[3])
    else:
        crop_bbox = compute_zoom_crop_bbox(
            candidate.bbox_px,
            (fw, fh),
            zoom_factor=zoom_factor,
            padding_ratio=padding_ratio,
            min_crop_px=min_crop_px,
            prev_crop_size=prev_crop_size,
        )

    roi_norm: RoiNormMilli | None = None
    if monitor is not None:
        try:
            roi_norm = px_box_to_roi_norm_milli(crop_bbox, monitor, space="physical", box_format="xywh")
        except ValueError:
            roi_norm = None
    else:
        raw_norm = bbox_to_roi_norm_milli(crop_bbox, (fw, fh))
        if raw_norm[2] > raw_norm[0] and raw_norm[3] > raw_norm[1]:
            roi_norm = RoiNormMilli.from_tuple(raw_norm)

    return ScreenSeekerZoomPlan(
        level=int(level),
        max_levels=int(max_levels),
        focus_candidate_id=candidate.candidate_id,
        focus_bbox_px=candidate.bbox_px,
        crop_bbox_px=crop_bbox,
        frame_size=(fw, fh),
        zoom_factor=float(zoom_factor),
        reason=reason,
        roi_norm_milli=roi_norm,
    )


def _emit_gta1_decision_effect(
    *,
    action: str,
    consumer_id: str,
    before: str,
    after: str,
    receipt_id: str,
    effective: bool,
    latency_ms: float,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": ORGAN_ID,
        "identified_consumer": consumer_id,
        "activation_mechanism": f"fractalpus/ghost_hands/gta1_grounding_judge.py:{action}",
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": ORGAN_ID,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
        record_organ_activation(
            ORGAN_ID,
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
        pass
    return contract, effect


def _has_live_jev_api_key() -> bool:
    return bool(
        (os.environ.get("TYPESAFE_API_KEY") or "").strip()
        or (os.environ.get("JEV_API_KEY") or "").strip()
    )


def _default_hosted_jev_transport(
    state: dict[str, Any],
    questions: list[dict[str, Any]],
    assets: dict[str, dict[str, str]] | None = None,
    *,
    model_id: str = HOSTED_JEV_MODEL_ID,
    endpoint: str = HOSTED_JEV_ENDPOINT,
    capture_provenance: str | None = None,
) -> dict[str, Any]:
    from fractalpus.jev_adapter import ask_pack

    decision = ask_pack(
        state,
        questions,
        model=model_id,
        base_url=endpoint,
        assets=assets or {},
        enable_images=bool(assets),
        caller_scope="ghost_hands.gta1_grounding_judge",
        capture_provenance=capture_provenance,
    )
    ans = getattr(decision, "answer", None)
    if isinstance(ans, Mapping):
        inner = ans.get("answers")
        answers_dict = dict(inner) if isinstance(inner, Mapping) else dict(ans)
    else:
        answers_dict = {}
    return {
        "answers": answers_dict,
        "call_id": getattr(decision, "call_id", None),
        "input_tokens": getattr(decision, "input_tokens", None),
        "output_tokens": getattr(decision, "output_tokens", None),
        "cost_usd_est": getattr(decision, "cost_usd_est", None),
        "model_id": getattr(decision, "answered_model", None) or model_id,
        "endpoint": endpoint,
        "status": getattr(decision, "status", None),
    }


def _extract_candidate_scores(
    raw_resp: Any,
    candidates: Sequence[Gta1Candidate],
) -> tuple[dict[str, float], bool]:
    """Parse candidate scores and explicit abstention from a Jev transport response."""
    if not isinstance(raw_resp, Mapping):
        return {}, False
    if raw_resp.get("abstained") is True:
        return {}, True

    valid_ids = {c.candidate_id for c in candidates}
    answers = raw_resp.get("answers")
    if isinstance(answers, Mapping) and isinstance(answers.get("answers"), Mapping):
        answers = answers["answers"]
    ans_map: Mapping[str, Any] = answers if isinstance(answers, Mapping) else raw_resp

    if ans_map.get("abstained") is True:
        return {}, True

    scores: dict[str, float] = {}

    # 1. Direct `scores` or `candidate_scores` mapping.
    for container in (raw_resp, ans_map):
        for map_key in ("scores", "candidate_scores"):
            raw_map = container.get(map_key)
            if isinstance(raw_map, Mapping):
                for cid, val in raw_map.items():
                    scid = str(cid)
                    if scid in valid_ids and scid not in scores:
                        parsed = _parse_score(val)
                        if parsed is not None:
                            scores[scid] = parsed

    # 2. Per-candidate batched `score` question IDs (`gta1_score_<candidate_id>`).
    for c in candidates:
        q_key = f"gta1_score_{c.candidate_id}"
        if c.candidate_id not in scores and q_key in ans_map:
            parsed = _parse_score(ans_map[q_key])
            if parsed is not None:
                scores[c.candidate_id] = parsed

    # 3. `gta1_choice` / `choice` single-pick fallback.
    choice_val = ans_map.get("gta1_choice")
    if choice_val is None:
        choice_val = raw_resp.get("choice")
    if isinstance(choice_val, str) and choice_val in valid_ids and choice_val not in scores:
        conf = _parse_score(raw_resp.get("confidence", ans_map.get("confidence")))
        if conf is not None:
            scores[choice_val] = conf
    elif isinstance(choice_val, Mapping):
        picked = choice_val.get("choice") or choice_val.get("candidate_id") or choice_val.get("value")
        if picked is not None and str(picked) in valid_ids and str(picked) not in scores:
            conf = _parse_score(choice_val)
            if conf is None:
                conf = _parse_score(raw_resp.get("confidence", ans_map.get("confidence")))
            if conf is not None:
                scores[str(picked)] = conf

    return scores, False


def _hold_result(
    *,
    reason: str,
    cfg: Gta1JudgeConfig,
    latency_ms: float,
    execution_kind: str = EXECUTION_KIND_FAIL_CLOSED,
    jev_call_id: str | None = None,
    tokens_used: int = 0,
    cost_usd_est: float = 0.0,
    candidate_scores: dict[str, float] | None = None,
    confidence: float = 0.0,
    runner_up_confidence: float = 0.0,
    margin: float = 0.0,
    redaction_verified: bool = True,
    redacted_regions_count: int = 0,
    ops_dir: Path | str | None = None,
) -> Gta1JudgeResult:
    contract, effect = _emit_gta1_decision_effect(
        action="judge_candidates_gta1",
        consumer_id="ghost_hands.grounding_cascade.gta1_consumer",
        before="candidates_unjudged",
        after=f"hold:{reason}",
        receipt_id=jev_call_id or f"gta1:hold:{reason}",
        effective=False,
        latency_ms=latency_ms,
        ops_dir=ops_dir,
        detail={"outcome": OUTCOME_HOLD, "reason": reason, "execution_kind": execution_kind},
    )
    return Gta1JudgeResult(
        outcome=OUTCOME_HOLD,
        selected_candidate_id=None,
        selected_candidate=None,
        confidence=float(confidence),
        margin=float(margin),
        runner_up_confidence=float(runner_up_confidence),
        candidate_scores=dict(candidate_scores or {}),
        zoom_plan=None,
        abstained=True,
        reason=reason,
        execution_kind=execution_kind,
        model_id=cfg.model_id,
        endpoint=cfg.endpoint,
        jev_call_id=jev_call_id,
        tokens_used=int(tokens_used),
        cost_usd_est=float(cost_usd_est),
        latency_ms=float(latency_ms),
        redaction_verified=bool(redaction_verified),
        redacted_regions_count=int(redacted_regions_count),
        decision_contract=contract,
        decision_effect=effect,
    )


def judge_candidates_gta1(
    query: str,
    candidates: Sequence[Gta1Candidate],
    *,
    image_bytes: bytes | None = None,
    frame_size: tuple[int, int] | None = None,
    sensitive_regions: Sequence[tuple[int, int, int, int]] | None = None,
    monitor: MonitorDpiGeometry | None = None,
    config: Gta1JudgeConfig | None = None,
    transport: Callable[..., Any] | None = None,
    current_zoom_level: int = 0,
    prev_crop_size: tuple[int, int] | None = None,
    ops_dir: Path | str | None = None,
    capture_provenance: str | None = None,
) -> Gta1JudgeResult:
    """Evaluate up to ``K`` candidates in one batched ``jev-1.16.0`` ``choice``/``score`` pass.

    3-outcome confidence gating:
    - ``act``: ``top_conf >= act_threshold`` AND (``K == 1`` OR ``margin >= min_margin``).
    - ``escalate``: ``top_conf >= escalate_threshold`` with borderline confidence or
      narrow margin -> emits a 2-level :class:`ScreenSeekerZoomPlan`.
    - ``hold``: low confidence, abstention, redaction failure, missing/unconfigured
      transport, malformed response, or empty candidates (fail-closed).
    """
    t0 = time.perf_counter()
    cfg = config or Gta1JudgeConfig()

    if not candidates:
        return _hold_result(
            reason="no_candidates",
            cfg=cfg,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            ops_dir=ops_dir,
        )

    # Reject duplicate candidate IDs (fail closed).
    seen_ids: set[str] = set()
    for c in candidates:
        if not c.candidate_id or c.candidate_id in seen_ids:
            return _hold_result(
                reason="duplicate_candidate_ids",
                cfg=cfg,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                ops_dir=ops_dir,
            )
        seen_ids.add(c.candidate_id)

    # Stable ranking by prior_score descending before slicing top-K.
    indexed = list(enumerate(candidates))
    indexed.sort(key=lambda pair: (-float(pair[1].prior_score), pair[0]))
    top_k_candidates = [pair[1] for pair in indexed[: cfg.top_k]]

    # Hard Privacy Rail: verify #000000 redaction before any wire send.
    redacted_count = len(sensitive_regions) if sensitive_regions else 0
    redaction_verified = False
    if image_bytes is not None and sensitive_regions and cfg.require_redaction_check:
        if not verify_redacted_regions_black(image_bytes, sensitive_regions):
            return _hold_result(
                reason="redaction_verification_failed",
                cfg=cfg,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                redaction_verified=False,
                redacted_regions_count=0,
                ops_dir=ops_dir,
            )
        redaction_verified = True

    # Honesty rail: fail closed when no transport injected and live disabled or credentials absent.
    active_transport = transport
    if active_transport is None:
        if cfg.live is False:
            return _hold_result(
                reason="hosted_jev_disabled",
                cfg=cfg,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                execution_kind=EXECUTION_KIND_FAIL_CLOSED,
                redaction_verified=redaction_verified,
                redacted_regions_count=redacted_count,
                ops_dir=ops_dir,
            )
        if not _has_live_jev_api_key():
            return _hold_result(
                reason="hosted_jev_unconfigured",
                cfg=cfg,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                execution_kind=EXECUTION_KIND_FAIL_CLOSED,
                redaction_verified=redaction_verified,
                redacted_regions_count=redacted_count,
                ops_dir=ops_dir,
            )
        active_transport = _default_hosted_jev_transport

    # Infer frame_size if omitted.
    eff_frame_size = frame_size
    if eff_frame_size is None and monitor is not None:
        eff_frame_size = (monitor.width_px, monitor.height_px)
    if eff_frame_size is None and image_bytes is not None:
        try:
            from fractalpus.ghost_hands.jev_vision_pyramid import load_png_rgb

            w, h, _ = load_png_rgb(image_bytes, force_stdlib=True)
            eff_frame_size = (w, h)
        except Exception:
            eff_frame_size = None

    # Build ONE batched Jev 1.16.0 choice + score request.
    candidate_ids = [c.candidate_id for c in top_k_candidates]
    state: dict[str, Any] = {
        "task": "gta1_grounding_judge",
        "query": query,
        "candidates": [c.to_dict() for c in top_k_candidates],
        "zoom_level": int(current_zoom_level),
    }
    questions: list[dict[str, Any]] = [
        {
            "id": "gta1_choice",
            "type": "choice",
            "choices": candidate_ids,
            "instructions": (
                f"Select the single candidate ID that best matches target: {query}"
            ),
        }
    ]
    for c in top_k_candidates:
        questions.append(
            {
                "id": f"gta1_score_{c.candidate_id}",
                "type": "score",
                "instructions": (
                    f"Rate in [0.0, 1.0] how accurately candidate '{c.candidate_id}' "
                    f"({c.label or c.bbox_px}) matches target: {query}"
                ),
            }
        )

    assets: dict[str, dict[str, str]] = {}
    if image_bytes is not None:
        assets["gta1_frame"] = {
            "type": "image",
            "format": "png",
            "data_base64": base64.b64encode(image_bytes).decode("ascii"),
        }

    eff_provenance = capture_provenance if capture_provenance is not None else cfg.capture_provenance
    transport_kwargs: dict[str, Any] = {
        "model_id": cfg.model_id,
        "endpoint": cfg.endpoint,
    }
    if active_transport is _default_hosted_jev_transport or eff_provenance is not None:
        transport_kwargs["capture_provenance"] = eff_provenance

    try:
        raw_resp = active_transport(
            state,
            questions,
            assets,
            **transport_kwargs,
        )
    except Exception as exc:
        return _hold_result(
            reason=f"transport_error:{type(exc).__name__}",
            cfg=cfg,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            execution_kind=EXECUTION_KIND_HOSTED_API,
            redaction_verified=redaction_verified,
            redacted_regions_count=redacted_count,
            ops_dir=ops_dir,
        )

    latency_ms = (time.perf_counter() - t0) * 1000.0
    scores, explicitly_abstained = _extract_candidate_scores(raw_resp, top_k_candidates)

    resp_map = raw_resp if isinstance(raw_resp, Mapping) else {}
    raw_call_id = resp_map.get("call_id") or resp_map.get("jev_call_id")
    call_id = str(raw_call_id) if raw_call_id else _make_call_id(f"{cfg.endpoint}:{query}:{','.join(candidate_ids)}")
    in_tok = resp_map.get("input_tokens")
    out_tok = resp_map.get("output_tokens", 0)
    in_tok_i = int(in_tok) if isinstance(in_tok, int) and not isinstance(in_tok, bool) and in_tok >= 0 else 0
    out_tok_i = int(out_tok) if isinstance(out_tok, int) and not isinstance(out_tok, bool) and out_tok >= 0 else 0
    raw_cost = resp_map.get("cost_usd_est")
    if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool) and math.isfinite(float(raw_cost)):
        cost_usd = float(raw_cost)
    elif in_tok_i > 0 or out_tok_i > 0:
        cost_usd = float(estimate_hosted_jev_cost_usd(in_tok_i, out_tok_i) or 0.0)
    else:
        cost_usd = 0.0
    model_used = str(resp_map.get("model_id") or cfg.model_id)

    if explicitly_abstained:
        return _hold_result(
            reason="model_abstained",
            cfg=cfg,
            latency_ms=latency_ms,
            execution_kind=EXECUTION_KIND_HOSTED_API,
            jev_call_id=call_id,
            tokens_used=in_tok_i + out_tok_i,
            cost_usd_est=cost_usd,
            redaction_verified=redaction_verified,
            redacted_regions_count=redacted_count,
            ops_dir=ops_dir,
        )

    if not scores:
        return _hold_result(
            reason="transport_malformed",
            cfg=cfg,
            latency_ms=latency_ms,
            execution_kind=EXECUTION_KIND_HOSTED_API,
            jev_call_id=call_id,
            tokens_used=in_tok_i + out_tok_i,
            cost_usd_est=cost_usd,
            redaction_verified=redaction_verified,
            redacted_regions_count=redacted_count,
            ops_dir=ops_dir,
        )

    if any(cid not in scores for cid in candidate_ids):
        return _hold_result(
            reason="incomplete_candidate_scores",
            cfg=cfg,
            latency_ms=latency_ms,
            execution_kind=EXECUTION_KIND_HOSTED_API,
            jev_call_id=call_id,
            tokens_used=in_tok_i + out_tok_i,
            cost_usd_est=cost_usd,
            candidate_scores=scores,
            redaction_verified=redaction_verified,
            redacted_regions_count=redacted_count,
            ops_dir=ops_dir,
        )

    cand_by_id = {c.candidate_id: c for c in top_k_candidates}
    ranked = sorted(
        scores.items(),
        key=lambda item: (-item[1], candidate_ids.index(item[0])),
    )
    top_id, top_conf = ranked[0]
    top_cand = cand_by_id[top_id]
    if len(ranked) >= 2:
        runner_conf = ranked[1][1]
        margin = round(max(0.0, top_conf - runner_conf), 6)
    else:
        runner_conf = 0.0
        margin = round(top_conf, 6)

    is_multi = len(ranked) >= 2
    exact_tie = is_multi and margin == 0.0

    # 3-outcome confidence gating: act / escalate / hold
    if top_conf < cfg.escalate_threshold:
        return _hold_result(
            reason="low_confidence",
            cfg=cfg,
            latency_ms=latency_ms,
            execution_kind=EXECUTION_KIND_HOSTED_API,
            jev_call_id=call_id,
            tokens_used=in_tok_i + out_tok_i,
            cost_usd_est=cost_usd,
            candidate_scores=scores,
            confidence=top_conf,
            runner_up_confidence=runner_conf,
            margin=margin,
            redaction_verified=redaction_verified,
            redacted_regions_count=redacted_count,
            ops_dir=ops_dir,
        )

    if top_conf >= cfg.act_threshold and (not is_multi or margin >= cfg.min_margin):
        outcome = OUTCOME_ACT
        reason = "confidence_and_margin_met"
        abstained = False
        zoom_plan = None
        selected_id: str | None = top_id
        selected_cand: Gta1Candidate | None = top_cand
    else:
        esc_reason = (
            "ambiguous_tie"
            if exact_tie
            else ("narrow_margin" if is_multi and margin < cfg.min_margin else "borderline_confidence")
        )
        zoom_plan = (
            build_screenseeker_zoom_plan(
                top_cand,
                eff_frame_size,
                level=current_zoom_level + 1,
                max_levels=cfg.max_zoom_levels,
                zoom_factor=cfg.zoom_factor,
                padding_ratio=cfg.padding_ratio,
                min_crop_px=cfg.min_crop_px,
                prev_crop_size=prev_crop_size,
                reason=esc_reason,
                monitor=monitor,
            )
            if eff_frame_size is not None
            else None
        )
        if zoom_plan is not None:
            outcome = OUTCOME_ESCALATE
            reason = esc_reason
            abstained = True
            selected_id = top_id
            selected_cand = top_cand
        else:
            outcome = OUTCOME_HOLD
            reason = "zoom_exhausted" if eff_frame_size is not None else esc_reason
            abstained = True
            selected_id = None
            selected_cand = None

    effective = outcome == OUTCOME_ACT
    contract, effect = _emit_gta1_decision_effect(
        action="judge_candidates_gta1",
        consumer_id="ghost_hands.grounding_cascade.gta1_consumer",
        before=f"candidates:{len(top_k_candidates)}",
        after=f"{outcome}:{selected_id or 'none'}",
        receipt_id=call_id,
        effective=effective,
        latency_ms=latency_ms,
        ops_dir=ops_dir,
        detail={
            "outcome": outcome,
            "reason": reason,
            "confidence": round(top_conf, 4),
            "margin": round(margin, 4),
            "execution_kind": EXECUTION_KIND_HOSTED_API,
        },
    )

    return Gta1JudgeResult(
        outcome=outcome,
        selected_candidate_id=selected_id,
        selected_candidate=selected_cand,
        confidence=round(top_conf, 6),
        margin=round(margin, 6),
        runner_up_confidence=round(runner_conf, 6),
        candidate_scores=dict(scores),
        zoom_plan=zoom_plan,
        abstained=abstained,
        reason=reason,
        execution_kind=EXECUTION_KIND_HOSTED_API,
        model_id=model_used,
        endpoint=cfg.endpoint,
        jev_call_id=call_id,
        tokens_used=in_tok_i + out_tok_i,
        cost_usd_est=cost_usd,
        latency_ms=latency_ms,
        redaction_verified=redaction_verified,
        redacted_regions_count=redacted_count,
        decision_contract=contract,
        decision_effect=effect,
    )


class Gta1GroundingJudge:
    """Reusable GTA1 K-candidate grounding judge with default config & transport."""

    def __init__(
        self,
        *,
        config: Gta1JudgeConfig | None = None,
        transport: Callable[..., Any] | None = None,
    ) -> None:
        self.config = config or Gta1JudgeConfig()
        self.transport = transport

    def judge(
        self,
        query: str,
        candidates: Sequence[Gta1Candidate],
        *,
        image_bytes: bytes | None = None,
        frame_size: tuple[int, int] | None = None,
        sensitive_regions: Sequence[tuple[int, int, int, int]] | None = None,
        monitor: MonitorDpiGeometry | None = None,
        current_zoom_level: int = 0,
        prev_crop_size: tuple[int, int] | None = None,
        ops_dir: Path | str | None = None,
        capture_provenance: str | None = None,
    ) -> Gta1JudgeResult:
        return judge_candidates_gta1(
            query,
            candidates,
            image_bytes=image_bytes,
            frame_size=frame_size,
            sensitive_regions=sensitive_regions,
            monitor=monitor,
            config=self.config,
            transport=self.transport,
            current_zoom_level=current_zoom_level,
            prev_crop_size=prev_crop_size,
            ops_dir=ops_dir,
            capture_provenance=capture_provenance,
        )
