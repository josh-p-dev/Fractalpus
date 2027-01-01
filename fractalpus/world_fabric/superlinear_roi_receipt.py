"""Superlinear fanout ROI receipt generator backed by ``read_share_metrics_s0``.

Pure-stdlib generator that evaluates concurrent desktop seat-scaling curves
(e.g. ``10 -> 25 -> 50 -> 100+`` seats) through
``native_read_share_metrics_bridge.score_ledger_summary`` and emits a typed,
SHA-256-digested ``SuperlinearRoiReceiptV1`` receipt proving whether
``<1ms / $0`` hit rates climb and latency/cost drop with verified coherency.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_text
from fractalpus.world_fabric.native_read_share_metrics_bridge import (
    score_ledger_summary,
)
from fractalpus.world_fabric.visual_audio_assertion_verifier import (
    VisualAudioAssertionReceipt,
    verify_visual_audio_assertion_receipt,
)

SUPERLINEAR_ROI_RECEIPT_SCHEMA = "SuperlinearRoiReceiptV1"
SUB_MS_THRESHOLD_MS = 1.0


def _require_non_negative_int(value: Any, field_name: str) -> int:
    """Validate a non-negative integer, rejecting booleans, NaN/Inf, and negatives."""
    if isinstance(value, bool):
        raise TypeError(f"{field_name} must be an integer, not bool")
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{field_name} must be finite")
        if not value.is_integer():
            raise ValueError(f"{field_name} must be an integer")
        parsed = int(value)
    elif isinstance(value, int):
        parsed = value
    else:
        raise TypeError(f"{field_name} must be an integer")
    if parsed < 0:
        raise ValueError(f"{field_name} must be non-negative")
    return parsed


def _require_positive_int(value: Any, field_name: str) -> int:
    """Validate a strictly positive integer."""
    parsed = _require_non_negative_int(value, field_name)
    if parsed <= 0:
        raise ValueError(f"{field_name} must be positive")
    return parsed


def _require_non_negative_float(value: Any, field_name: str) -> float:
    """Validate a non-negative finite float, rejecting booleans, NaN, Inf, and negatives."""
    if isinstance(value, bool):
        raise TypeError(f"{field_name} must be a number, not bool")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise TypeError(f"{field_name} must be a finite number") from exc
    if not math.isfinite(parsed):
        raise ValueError(f"{field_name} must be finite")
    if parsed < 0.0:
        raise ValueError(f"{field_name} must be non-negative")
    return parsed


def _safe_div(num: float, den: float) -> float:
    return (num / den) if den > 0.0 else 0.0


def compute_receipt_digest(payload: dict[str, Any]) -> str:
    """Compute a deterministic SHA-256 hex digest for a canonical JSON payload."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


@dataclass(frozen=True)
class SeatScalePoint:
    """Scored metrics snapshot for a single concurrent desktop seat count."""

    seats: int
    total_lookups: int
    valid_hits: int
    sub_ms_zero_cost_hits: int
    sub_ms_zero_cost_hit_rate: float
    hit_rate_n: float
    hit_rate_1: float
    read_share_lift: float
    cross_agent_reuse_ratio: float
    fan_out_multiplier: float
    latency_reduction_pct: float
    cost_reduction_pct: float
    bytes_saved: int
    coherency_fault_rate: float
    coherency_verified: bool
    is_superlinear: bool
    backend: str
    avg_latency_ms: float
    avg_cost_usd: float

    def to_dict(self) -> dict[str, Any]:
        """Serialize this point to a JSON-compatible dictionary."""
        return {
            "seats": self.seats,
            "total_lookups": self.total_lookups,
            "valid_hits": self.valid_hits,
            "sub_ms_zero_cost_hits": self.sub_ms_zero_cost_hits,
            "sub_ms_zero_cost_hit_rate": self.sub_ms_zero_cost_hit_rate,
            "hit_rate_n": self.hit_rate_n,
            "hit_rate_1": self.hit_rate_1,
            "read_share_lift": self.read_share_lift,
            "cross_agent_reuse_ratio": self.cross_agent_reuse_ratio,
            "fan_out_multiplier": self.fan_out_multiplier,
            "latency_reduction_pct": self.latency_reduction_pct,
            "cost_reduction_pct": self.cost_reduction_pct,
            "bytes_saved": self.bytes_saved,
            "coherency_fault_rate": self.coherency_fault_rate,
            "coherency_verified": self.coherency_verified,
            "is_superlinear": self.is_superlinear,
            "backend": self.backend,
            "avg_latency_ms": self.avg_latency_ms,
            "avg_cost_usd": self.avg_cost_usd,
        }


@dataclass(frozen=True)
class SuperlinearRoiReceipt:
    """Deterministic scaling-curve ROI receipt across concurrent desktop seats."""

    schema_version: str
    curve_name: str
    points: tuple[SeatScalePoint, ...]
    seat_counts: tuple[int, ...]
    min_seats: int
    max_seats: int
    start_sub_ms_zero_cost_hit_rate: float
    end_sub_ms_zero_cost_hit_rate: float
    hit_rate_climbing: bool
    latency_dropping: bool
    cost_dropping: bool
    all_coherency_verified: bool
    is_superlinear: bool
    backends_used: tuple[str, ...]
    native_backend_used: bool
    total_bytes_saved: int
    peak_fan_out_multiplier: float
    peak_read_share_lift: float
    receipt_digest: str
    visual_audio_assertion: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize this receipt to a JSON-compatible dictionary."""
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "curve_name": self.curve_name,
            "points": [p.to_dict() for p in self.points],
            "seat_counts": list(self.seat_counts),
            "min_seats": self.min_seats,
            "max_seats": self.max_seats,
            "start_sub_ms_zero_cost_hit_rate": self.start_sub_ms_zero_cost_hit_rate,
            "end_sub_ms_zero_cost_hit_rate": self.end_sub_ms_zero_cost_hit_rate,
            "hit_rate_climbing": self.hit_rate_climbing,
            "latency_dropping": self.latency_dropping,
            "cost_dropping": self.cost_dropping,
            "all_coherency_verified": self.all_coherency_verified,
            "is_superlinear": self.is_superlinear,
            "backends_used": list(self.backends_used),
            "native_backend_used": self.native_backend_used,
            "total_bytes_saved": self.total_bytes_saved,
            "peak_fan_out_multiplier": self.peak_fan_out_multiplier,
            "peak_read_share_lift": self.peak_read_share_lift,
            "receipt_digest": self.receipt_digest,
        }
        if self.visual_audio_assertion is not None:
            payload["visual_audio_assertion"] = self.visual_audio_assertion
        return payload


def _validate_summary(summary: dict[str, Any]) -> dict[str, Any]:
    """Validate summary numeric fields strictly before scoring."""
    if not isinstance(summary, dict):
        raise TypeError("summary must be a dict")
    int_fields = (
        "total_lookups",
        "hits",
        "stale_read_faults",
        "cross_agent_reuse_hits",
        "solo_hits",
        "unique_keys",
        "bytes_served",
        "cold_baseline_bytes",
    )
    float_fields = (
        "total_latency_ms",
        "total_cold_latency_ms",
        "total_cost_usd",
        "total_cold_cost_usd",
    )
    normalized: dict[str, Any] = dict(summary)
    for field in int_fields:
        normalized[field] = _require_non_negative_int(summary.get(field, 0), field)
    for field in float_fields:
        normalized[field] = _require_non_negative_float(summary.get(field, 0.0), field)
    if "active_agents" in summary:
        normalized["active_agents"] = _require_non_negative_int(
            summary["active_agents"], "active_agents"
        )
    if "sub_ms_zero_cost_hits" in summary:
        normalized["sub_ms_zero_cost_hits"] = _require_non_negative_int(
            summary["sub_ms_zero_cost_hits"], "sub_ms_zero_cost_hits"
        )
    return normalized


def score_seat_scale_point(
    seats: int,
    summary: dict[str, Any],
    *,
    prefer_native: bool = True,
) -> SeatScalePoint:
    """Score a single seat-scale ledger summary into a ``SeatScalePoint``."""
    seat_count = _require_positive_int(seats, "seats")
    clean = _validate_summary(summary)

    scored = score_ledger_summary(clean, prefer_native=prefer_native)
    if not scored.get("ok"):
        raise ValueError(f"failed to score ledger summary: {scored.get('error', 'unknown error')}")

    total_lookups = clean["total_lookups"]
    valid_hits = int(scored.get("valid_hits", 0))
    avg_latency_ms = _safe_div(clean["total_latency_ms"], float(total_lookups))
    avg_cost_usd = _safe_div(clean["total_cost_usd"], float(total_lookups))

    if "sub_ms_zero_cost_hits" in clean:
        sub_ms_zero_cost_hits = min(clean["sub_ms_zero_cost_hits"], valid_hits)
    elif avg_latency_ms < SUB_MS_THRESHOLD_MS and avg_cost_usd == 0.0:
        sub_ms_zero_cost_hits = valid_hits
    else:
        sub_ms_zero_cost_hits = 0

    sub_ms_zero_cost_hit_rate = _safe_div(float(sub_ms_zero_cost_hits), float(total_lookups))
    backend = str(scored.get("backend", "python_stdlib_fallback"))

    return SeatScalePoint(
        seats=seat_count,
        total_lookups=total_lookups,
        valid_hits=valid_hits,
        sub_ms_zero_cost_hits=sub_ms_zero_cost_hits,
        sub_ms_zero_cost_hit_rate=sub_ms_zero_cost_hit_rate,
        hit_rate_n=float(scored.get("hit_rate_n", 0.0)),
        hit_rate_1=float(scored.get("hit_rate_1", 0.0)),
        read_share_lift=float(scored.get("read_share_lift", 0.0)),
        cross_agent_reuse_ratio=float(scored.get("cross_agent_reuse_ratio", 0.0)),
        fan_out_multiplier=float(scored.get("fan_out_multiplier", 1.0)),
        latency_reduction_pct=float(scored.get("latency_reduction_pct", 0.0)),
        cost_reduction_pct=float(scored.get("cost_reduction_pct", 0.0)),
        bytes_saved=int(scored.get("bytes_saved", 0)),
        coherency_fault_rate=float(scored.get("coherency_fault_rate", 0.0)),
        coherency_verified=bool(scored.get("coherency_verified", False)),
        is_superlinear=bool(scored.get("is_superlinear", False)),
        backend=backend,
        avg_latency_ms=avg_latency_ms,
        avg_cost_usd=avg_cost_usd,
    )


def evaluate_seat_scaling_curve(
    summaries: list[tuple[int, dict[str, Any]]] | list[dict[str, Any]],
    *,
    prefer_native: bool = True,
) -> list[SeatScalePoint]:
    """Evaluate a sequence of seat-scale ledger summaries ordered by seat count."""
    if not isinstance(summaries, (list, tuple)) or len(summaries) == 0:
        raise ValueError("summaries must be a non-empty sequence")

    points: list[SeatScalePoint] = []
    for entry in summaries:
        if isinstance(entry, tuple) and len(entry) == 2:
            seats, summary = entry
        elif isinstance(entry, dict):
            if "seats" in entry:
                seats = entry["seats"]
            elif "active_agents" in entry:
                seats = entry["active_agents"]
            else:
                raise ValueError("dict entry must include 'seats' or 'active_agents'")
            summary = entry
        else:
            raise TypeError("each entry must be a (seats, summary) tuple or summary dict")
        points.append(score_seat_scale_point(seats, summary, prefer_native=prefer_native))

    points.sort(key=lambda p: p.seats)
    return points


def build_superlinear_roi_receipt(
    summaries: list[tuple[int, dict[str, Any]]] | list[dict[str, Any]],
    *,
    curve_name: str = "desktop_seat_scaling",
    prefer_native: bool = True,
    visual_audio_assertion: VisualAudioAssertionReceipt | Mapping[str, Any] | None = None,
) -> SuperlinearRoiReceipt:
    """Build a deterministic ``SuperlinearRoiReceipt`` from seat-scale summaries."""
    if not isinstance(curve_name, str) or not curve_name.strip():
        raise ValueError("curve_name must be a non-empty string")

    points = evaluate_seat_scaling_curve(summaries, prefer_native=prefer_native)
    point_tuple = tuple(points)
    seat_counts = tuple(p.seats for p in point_tuple)
    first = point_tuple[0]
    last = point_tuple[-1]

    all_coherency_verified = all(p.coherency_verified for p in point_tuple)
    backends_used = tuple(sorted({p.backend for p in point_tuple}))
    native_backend_used = any(b != "python_stdlib_fallback" for b in backends_used)

    if len(point_tuple) >= 2:
        hit_rate_climbing = last.sub_ms_zero_cost_hit_rate > first.sub_ms_zero_cost_hit_rate
        latency_dropping = (
            last.latency_reduction_pct > first.latency_reduction_pct
            or last.avg_latency_ms < first.avg_latency_ms
        )
        cost_dropping = (
            last.cost_reduction_pct > first.cost_reduction_pct
            or last.avg_cost_usd < first.avg_cost_usd
        )
        is_superlinear = bool(
            all_coherency_verified
            and hit_rate_climbing
            and latency_dropping
            and cost_dropping
            and any(p.is_superlinear for p in point_tuple)
        )
    else:
        hit_rate_climbing = first.sub_ms_zero_cost_hit_rate > 0.0
        latency_dropping = first.latency_reduction_pct > 0.0
        cost_dropping = first.cost_reduction_pct > 0.0
        is_superlinear = bool(all_coherency_verified and first.is_superlinear)

    total_bytes_saved = sum(p.bytes_saved for p in point_tuple)
    peak_fan_out_multiplier = max(p.fan_out_multiplier for p in point_tuple)
    peak_read_share_lift = max(p.read_share_lift for p in point_tuple)

    body_for_digest: dict[str, Any] = {
        "schema_version": SUPERLINEAR_ROI_RECEIPT_SCHEMA,
        "curve_name": curve_name.strip(),
        "points": [p.to_dict() for p in point_tuple],
        "seat_counts": list(seat_counts),
        "min_seats": first.seats,
        "max_seats": last.seats,
        "start_sub_ms_zero_cost_hit_rate": first.sub_ms_zero_cost_hit_rate,
        "end_sub_ms_zero_cost_hit_rate": last.sub_ms_zero_cost_hit_rate,
        "hit_rate_climbing": hit_rate_climbing,
        "latency_dropping": latency_dropping,
        "cost_dropping": cost_dropping,
        "all_coherency_verified": all_coherency_verified,
        "is_superlinear": is_superlinear,
        "backends_used": list(backends_used),
        "native_backend_used": native_backend_used,
        "total_bytes_saved": total_bytes_saved,
        "peak_fan_out_multiplier": peak_fan_out_multiplier,
        "peak_read_share_lift": peak_read_share_lift,
    }
    verified_assertion_dict: dict[str, Any] | None = None
    if visual_audio_assertion is not None:
        verified_assertion = verify_visual_audio_assertion_receipt(visual_audio_assertion)
        verified_assertion_dict = verified_assertion.to_dict()
        body_for_digest["visual_audio_assertion"] = verified_assertion_dict
    digest = compute_receipt_digest(body_for_digest)

    return SuperlinearRoiReceipt(
        schema_version=SUPERLINEAR_ROI_RECEIPT_SCHEMA,
        curve_name=curve_name.strip(),
        points=point_tuple,
        seat_counts=seat_counts,
        min_seats=first.seats,
        max_seats=last.seats,
        start_sub_ms_zero_cost_hit_rate=first.sub_ms_zero_cost_hit_rate,
        end_sub_ms_zero_cost_hit_rate=last.sub_ms_zero_cost_hit_rate,
        hit_rate_climbing=hit_rate_climbing,
        latency_dropping=latency_dropping,
        cost_dropping=cost_dropping,
        all_coherency_verified=all_coherency_verified,
        is_superlinear=is_superlinear,
        backends_used=backends_used,
        native_backend_used=native_backend_used,
        total_bytes_saved=total_bytes_saved,
        peak_fan_out_multiplier=peak_fan_out_multiplier,
        peak_read_share_lift=peak_read_share_lift,
        receipt_digest=digest,
        visual_audio_assertion=verified_assertion_dict,
    )


def write_roi_receipt(receipt: SuperlinearRoiReceipt, path: str | Path) -> Path:
    """Serialize a ``SuperlinearRoiReceipt`` as canonical JSON to ``path``."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(
        target,
        json.dumps(receipt.to_dict(), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return target
