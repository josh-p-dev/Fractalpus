"""4-Gear Modality-True UX Verifier (S0 -> S1 -> S2 -> S2.5).

Provides:
- Frozen contract dataclasses (:class:`GearSignal`, :class:`FourGearUXReceipt`).
- Deterministic pure-stdlib S0 pixel/tile delta analysis (zero Pillow/PIL/numpy).
- Privacy-walled S1 hosted ``jev-1.16.0`` vision hook enforcing
  :data:`HOSTED_VISION_ALLOWED_PROVENANCES`.
- Injectable S2 semantic critique & S2.5 deep escalation hooks invoked only when
  lower-gear signals are ambiguous, conflicting, or below confidence threshold.
- Honest provenance tracking (``live_verified`` vs ``unit_verified``) with
  independent SHA-256 verification via :func:`verify_four_gear_ux_receipt`.
"""

from __future__ import annotations

import hashlib
import json
import math
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from fractalpus import config_loader
from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0
from fractalpus.multimodal_qa.modality_true_ux_judge import (
    HOSTED_VISION_ALLOWED_PROVENANCES,
    HardwareTraceReceipt,
    ModalityTrueUXVerdict,
    decode_png_rgb,
    validate_canon_law_1_trace,
    verify_verdict_receipt,
)

GearName = Literal["S0", "S1", "S2", "S2.5"]
ProvenanceLevel = Literal["live_verified", "unit_verified"]
FinalVerdictStatus = Literal[
    "verified",
    "mismatch",
    "ambiguous_escalated",
    "blocked_privacy",
    "needs_reobserve",
]

_PIXEL_DIFF_THRESHOLD = 8
_PROXY_METADATA_KEYS: frozenset[str] = frozenset(
    {
        "proxy_pass",
        "claimed_passed",
        "exit_code",
        "log_pass",
        "text_only_ok",
        "mock_verdict",
        "skip_pixels",
    }
)


def _clamp01(value: float) -> float:
    if not math.isfinite(value):
        return 0.0
    return max(0.0, min(1.0, float(value)))


def _resolve_s2_model_slug() -> str:
    """Resolve the S2 semantic critique model slug from ``config_loader``."""
    for attr in ("MODEL_SLUG_DEEPSEEK_V4_1_1214", "MODEL_SLUG_DEEPSEEK", "DEFAULT_S2_MODEL"):
        val = getattr(config_loader, attr, None)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return "deepseek-v4.1-flash-1214:floor"


def _detect_proxy_metadata_keys(metadata: Mapping[str, Any] | None) -> list[str]:
    if not metadata:
        return []
    return sorted(k for k in metadata if str(k).lower() in _PROXY_METADATA_KEYS)


@dataclass(frozen=True)
class GearSignal:
    """Single-gear evaluation signal emitted by S0, S1, S2, or S2.5."""

    gear: GearName
    status: str
    passed: bool
    confidence: float
    reason: str = ""
    model_slug: str | None = None
    live_attested: bool = False
    metrics: tuple[tuple[str, float | int | str | bool], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "gear": self.gear,
            "status": self.status,
            "passed": bool(self.passed),
            "confidence": round(_clamp01(self.confidence), 6),
            "reason": self.reason,
            "model_slug": self.model_slug,
            "live_attested": bool(self.live_attested),
            "metrics": {k: v for k, v in self.metrics},
        }


@dataclass(frozen=True)
class FourGearUXReceipt:
    """Frozen, independently verifiable 4-Gear UX verification receipt."""

    action_id: str
    status: FinalVerdictStatus
    passed: bool
    confidence: float
    provenance_level: ProvenanceLevel
    capture_provenance: str
    gears: tuple[GearSignal, ...]
    canon_law_1_valid: bool
    canon_law_1_reason: str | None
    ignored_proxy_keys: tuple[str, ...]
    stage_b_paused: bool
    latency_ms: float
    receipt_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "action_id": self.action_id,
            "status": self.status,
            "passed": bool(self.passed),
            "confidence": round(_clamp01(self.confidence), 6),
            "provenance_level": self.provenance_level,
            "capture_provenance": self.capture_provenance,
            "gears": [g.to_dict() for g in self.gears],
            "canon_law_1_valid": bool(self.canon_law_1_valid),
            "canon_law_1_reason": self.canon_law_1_reason,
            "ignored_proxy_keys": list(self.ignored_proxy_keys),
            "stage_b_paused": bool(self.stage_b_paused),
            "latency_ms": float(self.latency_ms),
            "receipt_hash": self.receipt_hash,
        }


def _compute_four_gear_hash(
    *,
    action_id: str,
    status: str,
    passed: bool,
    confidence: float,
    provenance_level: str,
    capture_provenance: str,
    gears: Sequence[GearSignal],
    canon_law_1_valid: bool,
    canon_law_1_reason: str | None,
    ignored_proxy_keys: Sequence[str],
    stage_b_paused: bool,
) -> str:
    payload = json.dumps(
        {
            "action_id": action_id,
            "status": status,
            "passed": bool(passed),
            "confidence": round(_clamp01(confidence), 6),
            "provenance_level": provenance_level,
            "capture_provenance": capture_provenance,
            "gears": [g.to_dict() for g in gears],
            "canon_law_1_valid": bool(canon_law_1_valid),
            "canon_law_1_reason": canon_law_1_reason,
            "ignored_proxy_keys": list(ignored_proxy_keys),
            "stage_b_paused": bool(stage_b_paused),
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def verify_four_gear_ux_receipt(receipt: FourGearUXReceipt) -> bool:
    """Independently verify that ``receipt.receipt_hash`` matches its fields."""
    expected = _compute_four_gear_hash(
        action_id=receipt.action_id,
        status=receipt.status,
        passed=receipt.passed,
        confidence=receipt.confidence,
        provenance_level=receipt.provenance_level,
        capture_provenance=receipt.capture_provenance,
        gears=receipt.gears,
        canon_law_1_valid=receipt.canon_law_1_valid,
        canon_law_1_reason=receipt.canon_law_1_reason,
        ignored_proxy_keys=receipt.ignored_proxy_keys,
        stage_b_paused=receipt.stage_b_paused,
    )
    return receipt.receipt_hash == expected


def _compute_s0_pixel_tile_delta(
    before_png: bytes,
    after_png: bytes,
    *,
    tile_grid: int = 4,
    pixel_diff_threshold: int = _PIXEL_DIFF_THRESHOLD,
    min_change_ratio: float = 0.01,
) -> GearSignal:
    """S0 deterministic pixel and tile-grid delta computation (pure stdlib)."""
    grid = max(1, int(tile_grid))
    try:
        bw, bh, brgb = decode_png_rgb(before_png)
        aw, ah, argb = decode_png_rgb(after_png)
    except ValueError as exc:
        return GearSignal(
            gear="S0",
            status="needs_reobserve",
            passed=False,
            confidence=0.0,
            reason=f"invalid_png:{exc}",
        )

    if bw != aw or bh != ah:
        return GearSignal(
            gear="S0",
            status="needs_reobserve",
            passed=False,
            confidence=0.0,
            reason=f"dimension_mismatch:{bw}x{bh}_vs_{aw}x{ah}",
        )

    total_pixels = bw * bh
    changed_pixels = 0
    tile_changed = [False] * (grid * grid)
    stride = bw * 3

    for y in range(bh):
        ty = min(grid - 1, (y * grid) // bh)
        row_off = y * stride
        for x in range(bw):
            off = row_off + x * 3
            dr = abs(argb[off] - brgb[off])
            dg = abs(argb[off + 1] - brgb[off + 1])
            db = abs(argb[off + 2] - brgb[off + 2])
            if max(dr, dg, db) > pixel_diff_threshold:
                changed_pixels += 1
                tx = min(grid - 1, (x * grid) // bw)
                tile_changed[ty * grid + tx] = True

    change_ratio = (changed_pixels / total_pixels) if total_pixels > 0 else 0.0
    changed_tiles = sum(1 for flag in tile_changed if flag)
    total_tiles = grid * grid
    passed = change_ratio >= min_change_ratio
    confidence = _clamp01(min(1.0, change_ratio / max(min_change_ratio, 1e-6)) * 0.5 + 0.5) if passed else _clamp01(1.0 - change_ratio)
    return GearSignal(
        gear="S0",
        status="verified" if passed else "mismatch",
        passed=passed,
        confidence=round(confidence, 6),
        reason="pixel_delta_met" if passed else "insufficient_pixel_delta",
        metrics=(
            ("change_ratio", round(change_ratio, 6)),
            ("changed_pixels", changed_pixels),
            ("total_pixels", total_pixels),
            ("changed_tiles", changed_tiles),
            ("total_tiles", total_tiles),
        ),
    )


def _normalize_hook_signal(
    gear: GearName,
    raw: GearSignal | Mapping[str, Any],
    *,
    default_model_slug: str | None = None,
    default_live_attested: bool = False,
) -> GearSignal:
    if isinstance(raw, GearSignal):
        return raw
    status = str(raw.get("status", "mismatch")).strip().lower()
    passed = bool(raw.get("passed", status == "verified"))
    confidence = _clamp01(float(raw.get("confidence", 0.0)))
    reason = str(raw.get("reason", ""))
    model_slug = raw.get("model_slug", default_model_slug)
    live_attested = bool(raw.get("live_attested", default_live_attested))
    return GearSignal(
        gear=gear,
        status=status,
        passed=passed,
        confidence=round(confidence, 6),
        reason=reason,
        model_slug=str(model_slug) if model_slug is not None else None,
        live_attested=live_attested,
    )


def verify_ux_four_gear(
    before_png: bytes,
    after_png: bytes,
    *,
    action_id: str,
    capture_provenance: str,
    hardware_trace: HardwareTraceReceipt | Mapping[str, Any] | None = None,
    require_hardware_trace: bool = False,
    metadata: Mapping[str, Any] | None = None,
    tile_grid: int = 4,
    min_change_ratio: float = 0.01,
    confidence_threshold: float = 0.75,
    s1_vision_hook: Callable[[bytes, bytes, dict[str, Any]], GearSignal | Mapping[str, Any]] | None = None,
    s2_critique_hook: Callable[[dict[str, Any]], GearSignal | Mapping[str, Any]] | None = None,
    s2_5_escalation_hook: Callable[[dict[str, Any]], GearSignal | Mapping[str, Any]] | None = None,
    live_hosted_attested: bool = False,
    prior_verdict: ModalityTrueUXVerdict | None = None,
    stage_b_paused: bool = True,
) -> FourGearUXReceipt:
    """Execute the 4-Gear (S0 -> S1 -> S2 -> S2.5) modality-true UX verifier.

    Returns an immutable :class:`FourGearUXReceipt` with honest provenance
    (``live_verified`` only when live evaluation is explicitly attested, Canon
    Law 1 trace is valid, and no proxy metadata bypass is present).
    """
    t0 = time.perf_counter()
    ignored_proxy_keys = tuple(_detect_proxy_metadata_keys(metadata))

    cl1_ok, cl1_reason = validate_canon_law_1_trace(
        hardware_trace,
        require_hardware_trace=require_hardware_trace,
    )

    gears: list[GearSignal] = []

    if prior_verdict is not None and not verify_verdict_receipt(prior_verdict):
        return _build_receipt(
            action_id=action_id,
            status="needs_reobserve",
            passed=False,
            confidence=0.0,
            provenance_level="unit_verified",
            capture_provenance=capture_provenance,
            gears=(),
            canon_law_1_valid=cl1_ok,
            canon_law_1_reason=cl1_reason or "invalid_prior_verdict_receipt",
            ignored_proxy_keys=ignored_proxy_keys,
            stage_b_paused=stage_b_paused,
            t0=t0,
        )

    # Gear S0: deterministic pixel/tile delta
    s0 = _compute_s0_pixel_tile_delta(
        before_png,
        after_png,
        tile_grid=tile_grid,
        min_change_ratio=min_change_ratio,
    )
    gears.append(s0)

    # Gear S1: hosted jev-1.16.0 vision (privacy-walled)
    if s1_vision_hook is not None:
        if capture_provenance not in HOSTED_VISION_ALLOWED_PROVENANCES:
            s1 = GearSignal(
                gear="S1",
                status="blocked_privacy",
                passed=False,
                confidence=0.0,
                reason=f"disallowed_provenance:{capture_provenance}",
                model_slug=MODEL_SLUG_JEV_1_16_0,
                live_attested=False,
            )
            gears.append(s1)
            return _build_receipt(
                action_id=action_id,
                status="blocked_privacy",
                passed=False,
                confidence=0.0,
                provenance_level="unit_verified",
                capture_provenance=capture_provenance,
                gears=tuple(gears),
                canon_law_1_valid=cl1_ok,
                canon_law_1_reason=cl1_reason,
                ignored_proxy_keys=ignored_proxy_keys,
                stage_b_paused=stage_b_paused,
                t0=t0,
            )
        ctx = {"action_id": action_id, "s0": s0.to_dict(), "model_slug": MODEL_SLUG_JEV_1_16_0}
        raw_s1 = s1_vision_hook(before_png, after_png, ctx)
        s1 = _normalize_hook_signal(
            "S1",
            raw_s1,
            default_model_slug=MODEL_SLUG_JEV_1_16_0,
            default_live_attested=live_hosted_attested,
        )
        gears.append(s1)

    # Determine whether S0/S1 are ambiguous, conflicting, or below threshold
    def _needs_escalation(signals: Sequence[GearSignal]) -> bool:
        if not signals:
            return True
        if len(signals) >= 2 and signals[0].passed != signals[1].passed:
            return True
        return signals[-1].confidence < confidence_threshold or signals[-1].status == "ambiguous_escalated"

    # Gear S2: semantic critique (only on ambiguity/conflict/low confidence)
    if s2_critique_hook is not None and _needs_escalation(gears):
        s2_slug = _resolve_s2_model_slug()
        s2_ctx = {
            "action_id": action_id,
            "gears": [g.to_dict() for g in gears],
            "model_slug": s2_slug,
        }
        raw_s2 = s2_critique_hook(s2_ctx)
        s2 = _normalize_hook_signal(
            "S2",
            raw_s2,
            default_model_slug=s2_slug,
            default_live_attested=live_hosted_attested,
        )
        gears.append(s2)

    # Gear S2.5: deep ephemeral escalation (only if still unresolved)
    if s2_5_escalation_hook is not None and _needs_escalation(gears):
        s2_5_ctx = {
            "action_id": action_id,
            "gears": [g.to_dict() for g in gears],
        }
        raw_s2_5 = s2_5_escalation_hook(s2_5_ctx)
        s2_5 = _normalize_hook_signal(
            "S2.5",
            raw_s2_5,
            default_live_attested=live_hosted_attested,
        )
        gears.append(s2_5)

    final_signal = gears[-1]
    if not cl1_ok:
        final_status: FinalVerdictStatus = "needs_reobserve"
        final_passed = False
    elif final_signal.status == "verified" and final_signal.passed:
        final_status = "verified"
        final_passed = True
    elif final_signal.status == "ambiguous_escalated":
        final_status = "ambiguous_escalated"
        final_passed = False
    elif final_signal.status == "needs_reobserve":
        final_status = "needs_reobserve"
        final_passed = False
    else:
        final_status = "mismatch"
        final_passed = False

    any_live_attested = any(g.live_attested for g in gears) or live_hosted_attested
    provenance_level: ProvenanceLevel = (
        "live_verified"
        if (any_live_attested and cl1_ok and not ignored_proxy_keys and s1_vision_hook is not None)
        else "unit_verified"
    )

    return _build_receipt(
        action_id=action_id,
        status=final_status,
        passed=final_passed,
        confidence=final_signal.confidence,
        provenance_level=provenance_level,
        capture_provenance=capture_provenance,
        gears=tuple(gears),
        canon_law_1_valid=cl1_ok,
        canon_law_1_reason=cl1_reason,
        ignored_proxy_keys=ignored_proxy_keys,
        stage_b_paused=stage_b_paused,
        t0=t0,
    )


def _build_receipt(
    *,
    action_id: str,
    status: FinalVerdictStatus,
    passed: bool,
    confidence: float,
    provenance_level: ProvenanceLevel,
    capture_provenance: str,
    gears: tuple[GearSignal, ...],
    canon_law_1_valid: bool,
    canon_law_1_reason: str | None,
    ignored_proxy_keys: tuple[str, ...],
    stage_b_paused: bool,
    t0: float,
) -> FourGearUXReceipt:
    conf = round(_clamp01(confidence), 6)
    receipt_hash = _compute_four_gear_hash(
        action_id=action_id,
        status=status,
        passed=passed,
        confidence=conf,
        provenance_level=provenance_level,
        capture_provenance=capture_provenance,
        gears=gears,
        canon_law_1_valid=canon_law_1_valid,
        canon_law_1_reason=canon_law_1_reason,
        ignored_proxy_keys=ignored_proxy_keys,
        stage_b_paused=stage_b_paused,
    )
    latency_ms = round(max(0.0, (time.perf_counter() - t0) * 1000.0), 3)
    return FourGearUXReceipt(
        action_id=action_id,
        status=status,
        passed=passed,
        confidence=conf,
        provenance_level=provenance_level,
        capture_provenance=capture_provenance,
        gears=gears,
        canon_law_1_valid=canon_law_1_valid,
        canon_law_1_reason=canon_law_1_reason,
        ignored_proxy_keys=ignored_proxy_keys,
        stage_b_paused=stage_b_paused,
        latency_ms=latency_ms,
        receipt_hash=receipt_hash,
    )


def verify_receipt_grounding(
    receipt: FourGearUXReceipt,
    *,
    required_gears: Sequence[str] | None = None,
    require_rubric_citations: bool = True,
    require_live_media_grounding: bool = True,
    media_modalities: Sequence[str] | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> Any:
    """Delegate grounding validation of a :class:`FourGearUXReceipt`."""
    from fractalpus.multimodal_qa.four_gear_ux_grounding_verifier import (
        CANONICAL_GEAR_SEQUENCE,
        verify_four_gear_receipt_grounding,
    )

    return verify_four_gear_receipt_grounding(
        receipt,
        required_gears=required_gears if required_gears is not None else CANONICAL_GEAR_SEQUENCE,
        require_rubric_citations=require_rubric_citations,
        require_live_media_grounding=require_live_media_grounding,
        media_modalities=media_modalities,
        metadata=metadata,
    )


__all__ = [
    "FourGearUXReceipt",
    "GearSignal",
    "verify_four_gear_ux_receipt",
    "verify_receipt_grounding",
    "verify_ux_four_gear",
]
