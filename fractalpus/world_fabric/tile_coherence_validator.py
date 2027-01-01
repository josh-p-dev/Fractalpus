"""Fail-closed tile coherence validator for world-fabric surfaces.

Tracks per-tile ``(epoch, gen)`` monotonicity, cross-seat content hash
agreement, TTL expiration, and explicit/forced invalidation receipts using
pure Python standard library primitives.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from fractalpus.world_fabric.visual_anomaly_detector import (
    VisualAnomalyDetector,
    VisualAnomalyReport,
)

Number = int | float


def _is_non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_valid_hash(value: Any) -> bool:
    return isinstance(value, str) and bool(value) and not any(ch.isspace() for ch in value)


def _is_non_neg_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _is_non_neg_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(value) and value >= 0


@dataclass(frozen=True)
class TileFrameStamp:
    """Immutable frame coherence stamp emitted by a seat for a surface tile."""

    surface_id: str
    tile_id: str
    epoch: int
    gen: int
    content_hash: str
    seat_id: str
    updated_ms: Number = 0
    ttl_ms: Number = 0
    age_ms: Number | None = None
    force_invalidate: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "surface_id": self.surface_id,
            "tile_id": self.tile_id,
            "epoch": self.epoch,
            "gen": self.gen,
            "content_hash": self.content_hash,
            "seat_id": self.seat_id,
            "updated_ms": self.updated_ms,
            "ttl_ms": self.ttl_ms,
            "age_ms": self.age_ms,
            "force_invalidate": self.force_invalidate,
        }


@dataclass(frozen=True)
class EvictionReceipt:
    """Immutable receipt recorded when a tile entry is evicted or invalidated."""

    surface_id: str
    tile_id: str
    epoch: int
    gen: int
    reason: str
    age_ms: Number | None
    ttl_ms: Number
    evicted_at_ms: Number | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "surface_id": self.surface_id,
            "tile_id": self.tile_id,
            "epoch": self.epoch,
            "gen": self.gen,
            "reason": self.reason,
            "age_ms": self.age_ms,
            "ttl_ms": self.ttl_ms,
            "evicted_at_ms": self.evicted_at_ms,
        }


@dataclass(frozen=True)
class CoherenceValidationResult:
    """Outcome of validating a single ``TileFrameStamp``."""

    ok: bool
    coherent: bool
    action: str
    reason_codes: tuple[str, ...]
    surface_id: str
    tile_id: str
    seat_id: str
    epoch: int | None
    gen: int | None
    content_hash: str
    prior_epoch: int | None
    prior_gen: int | None
    conflicting_seats: tuple[str, ...]
    evicted: bool
    anomaly_status: str = "healthy"
    anomaly_findings: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "coherent": self.coherent,
            "action": self.action,
            "reason_codes": list(self.reason_codes),
            "surface_id": self.surface_id,
            "tile_id": self.tile_id,
            "seat_id": self.seat_id,
            "epoch": self.epoch,
            "gen": self.gen,
            "content_hash": self.content_hash,
            "prior_epoch": self.prior_epoch,
            "prior_gen": self.prior_gen,
            "conflicting_seats": list(self.conflicting_seats),
            "evicted": self.evicted,
            "anomaly_status": self.anomaly_status,
            "anomaly_findings": [dict(f) for f in self.anomaly_findings],
        }


@dataclass
class _TileState:
    surface_id: str
    tile_id: str
    epoch: int
    gen: int
    updated_ms: Number
    ttl_ms: Number
    seat_hashes: dict[str, str] = field(default_factory=dict)
    invalidated: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "surface_id": self.surface_id,
            "tile_id": self.tile_id,
            "epoch": self.epoch,
            "gen": self.gen,
            "updated_ms": self.updated_ms,
            "ttl_ms": self.ttl_ms,
            "seat_hashes": dict(self.seat_hashes),
            "invalidated": self.invalidated,
        }


def _safe_str(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _safe_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _fail_result(
    reason_codes: tuple[str, ...],
    *,
    surface_id: str = "",
    tile_id: str = "",
    seat_id: str = "",
    epoch: int | None = None,
    gen: int | None = None,
    content_hash: str = "",
    prior_epoch: int | None = None,
    prior_gen: int | None = None,
    conflicting_seats: tuple[str, ...] = (),
    evicted: bool = False,
) -> CoherenceValidationResult:
    return CoherenceValidationResult(
        ok=False,
        coherent=False,
        action="invalidate",
        reason_codes=reason_codes,
        surface_id=surface_id,
        tile_id=tile_id,
        seat_id=seat_id,
        epoch=epoch,
        gen=gen,
        content_hash=content_hash,
        prior_epoch=prior_epoch,
        prior_gen=prior_gen,
        conflicting_seats=conflicting_seats,
        evicted=evicted,
    )


class TileCoherenceValidator:
    """Stateful, fail-closed validator for tile frame coherence across seats."""

    def __init__(
        self,
        *,
        anomaly_detector: VisualAnomalyDetector | None = None,
    ) -> None:
        self._tiles: dict[tuple[str, str], _TileState] = {}
        self._evictions: list[EvictionReceipt] = []
        self._anomaly_detector = (
            anomaly_detector if anomaly_detector is not None else VisualAnomalyDetector()
        )

    def _record_anomaly(
        self,
        *,
        surface_id: str,
        tile_id: str,
        seat_id: str,
        epoch: int,
        gen: int,
        content_hash: str,
        timestamp_ms: Number,
        visual_metrics: dict[str, Any] | None = None,
    ) -> VisualAnomalyReport:
        metrics = visual_metrics if isinstance(visual_metrics, dict) else {}
        return self._anomaly_detector.observe(
            {
                "surface_id": surface_id,
                "tile_id": tile_id,
                "seat_id": seat_id,
                "epoch": epoch,
                "gen": gen,
                "content_hash": content_hash,
                "timestamp_ms": timestamp_ms,
                "mean_luminance": metrics.get("mean_luminance"),
                "luminance_std": metrics.get("luminance_std"),
                "entropy": metrics.get("entropy"),
                "variance": metrics.get("variance"),
            }
        )

    def _evict_entry(
        self,
        key: tuple[str, str],
        *,
        reason: str,
        age_ms: Number | None,
        evicted_at_ms: Number | None,
    ) -> EvictionReceipt | None:
        state = self._tiles.pop(key, None)
        if state is None:
            return None
        receipt = EvictionReceipt(
            surface_id=state.surface_id,
            tile_id=state.tile_id,
            epoch=state.epoch,
            gen=state.gen,
            reason=reason,
            age_ms=age_ms,
            ttl_ms=state.ttl_ms,
            evicted_at_ms=evicted_at_ms,
        )
        self._evictions.append(receipt)
        return receipt

    def validate(
        self,
        stamp: TileFrameStamp | dict[str, Any],
        *,
        now_ms: Number | None = None,
        visual_metrics: dict[str, Any] | None = None,
    ) -> CoherenceValidationResult:
        """Validate a tile frame stamp fail-closed without raising."""
        stamp_metrics: dict[str, Any] | None = visual_metrics
        if isinstance(stamp, TileFrameStamp):
            raw_surface_id: Any = stamp.surface_id
            raw_tile_id: Any = stamp.tile_id
            raw_seat_id: Any = stamp.seat_id
            raw_epoch: Any = stamp.epoch
            raw_gen: Any = stamp.gen
            raw_hash: Any = stamp.content_hash
            raw_updated_ms: Any = stamp.updated_ms
            raw_ttl_ms: Any = stamp.ttl_ms
            raw_age_ms: Any = stamp.age_ms
            raw_force_invalidate: Any = stamp.force_invalidate
        elif isinstance(stamp, dict):
            raw_surface_id = stamp.get("surface_id")
            raw_tile_id = stamp.get("tile_id")
            raw_seat_id = stamp.get("seat_id")
            raw_epoch = stamp.get("epoch")
            raw_gen = stamp.get("gen")
            raw_hash = stamp.get("content_hash")
            raw_updated_ms = stamp.get("updated_ms", 0)
            raw_ttl_ms = stamp.get("ttl_ms", 0)
            raw_age_ms = stamp.get("age_ms")
            raw_force_invalidate = stamp.get("force_invalidate", False)
            if stamp_metrics is None:
                stamp_metrics = {
                    k: stamp[k]
                    for k in ("mean_luminance", "luminance_std", "entropy", "variance")
                    if k in stamp
                }
        else:
            return _fail_result(("MALFORMED_INPUT",))

        surface_id = _safe_str(raw_surface_id)
        tile_id = _safe_str(raw_tile_id)
        seat_id = _safe_str(raw_seat_id)
        epoch = _safe_int(raw_epoch)
        gen = _safe_int(raw_gen)
        content_hash = _safe_str(raw_hash)

        key = (surface_id, tile_id)
        prior = self._tiles.get(key) if (surface_id and tile_id) else None
        prior_epoch = prior.epoch if prior is not None else None
        prior_gen = prior.gen if prior is not None else None

        reasons: list[str] = []
        if not (
            _is_non_empty_str(raw_surface_id)
            and _is_non_empty_str(raw_tile_id)
            and _is_non_empty_str(raw_seat_id)
        ):
            reasons.append("EMPTY_ID")
        if not _is_valid_hash(raw_hash):
            reasons.append("INVALID_HASH")
        if not (_is_non_neg_int(raw_epoch) and _is_non_neg_int(raw_gen)):
            reasons.append("INVALID_STAMP")
        if not _is_non_neg_number(raw_updated_ms):
            reasons.append("INVALID_TIMESTAMP")
        if not _is_non_neg_number(raw_ttl_ms):
            reasons.append("INVALID_TTL")
        if raw_age_ms is not None and not _is_non_neg_number(raw_age_ms):
            reasons.append("INVALID_AGE")
        if now_ms is not None and not _is_non_neg_number(now_ms):
            reasons.append("INVALID_TIMESTAMP")
        if not isinstance(raw_force_invalidate, bool):
            reasons.append("MALFORMED_INPUT")

        if reasons:
            return _fail_result(
                tuple(dict.fromkeys(reasons)),
                surface_id=surface_id,
                tile_id=tile_id,
                seat_id=seat_id,
                epoch=epoch,
                gen=gen,
                content_hash=content_hash,
                prior_epoch=prior_epoch,
                prior_gen=prior_gen,
            )

        assert isinstance(raw_epoch, int) and isinstance(raw_gen, int)
        assert isinstance(raw_updated_ms, (int, float))
        assert isinstance(raw_ttl_ms, (int, float))
        assert isinstance(raw_force_invalidate, bool)

        effective_age_ms: Number | None
        if raw_age_ms is not None:
            effective_age_ms = raw_age_ms
        elif now_ms is not None:
            effective_age_ms = now_ms - raw_updated_ms
        else:
            effective_age_ms = None

        if raw_force_invalidate:
            receipt = self._evict_entry(
                key,
                reason="FORCE_INVALIDATE",
                age_ms=effective_age_ms if effective_age_ms is None or effective_age_ms >= 0 else None,
                evicted_at_ms=now_ms,
            )
            return _fail_result(
                ("FORCE_INVALIDATE",),
                surface_id=surface_id,
                tile_id=tile_id,
                seat_id=seat_id,
                epoch=raw_epoch,
                gen=raw_gen,
                content_hash=content_hash,
                prior_epoch=prior_epoch,
                prior_gen=prior_gen,
                evicted=receipt is not None,
            )

        if effective_age_ms is not None and (not math.isfinite(effective_age_ms) or effective_age_ms < 0):
            return _fail_result(
                ("INVALID_AGE",),
                surface_id=surface_id,
                tile_id=tile_id,
                seat_id=seat_id,
                epoch=raw_epoch,
                gen=raw_gen,
                content_hash=content_hash,
                prior_epoch=prior_epoch,
                prior_gen=prior_gen,
            )

        if raw_ttl_ms > 0 and effective_age_ms is not None and effective_age_ms > raw_ttl_ms:
            receipt = self._evict_entry(
                key,
                reason="TTL_EXPIRED",
                age_ms=effective_age_ms,
                evicted_at_ms=now_ms,
            )
            return _fail_result(
                ("TTL_EXPIRED",),
                surface_id=surface_id,
                tile_id=tile_id,
                seat_id=seat_id,
                epoch=raw_epoch,
                gen=raw_gen,
                content_hash=content_hash,
                prior_epoch=prior_epoch,
                prior_gen=prior_gen,
                evicted=receipt is not None,
            )

        if prior is not None:
            if raw_epoch < prior.epoch:
                return _fail_result(
                    ("OUT_OF_ORDER_EPOCH", "EPOCH_MISMATCH"),
                    surface_id=surface_id,
                    tile_id=tile_id,
                    seat_id=seat_id,
                    epoch=raw_epoch,
                    gen=raw_gen,
                    content_hash=content_hash,
                    prior_epoch=prior.epoch,
                    prior_gen=prior.gen,
                )
            if raw_epoch == prior.epoch and raw_gen < prior.gen:
                return _fail_result(
                    ("OUT_OF_ORDER_GEN", "STALE_GENERATION"),
                    surface_id=surface_id,
                    tile_id=tile_id,
                    seat_id=seat_id,
                    epoch=raw_epoch,
                    gen=raw_gen,
                    content_hash=content_hash,
                    prior_epoch=prior.epoch,
                    prior_gen=prior.gen,
                )

            if raw_epoch == prior.epoch and raw_gen == prior.gen:
                existing_mismatches = [
                    seat for seat, digest in prior.seat_hashes.items() if digest != content_hash
                ]
                prior.seat_hashes[seat_id] = content_hash
                prior.updated_ms = raw_updated_ms
                prior.ttl_ms = raw_ttl_ms
                anomaly_report = self._record_anomaly(
                    surface_id=surface_id,
                    tile_id=tile_id,
                    seat_id=seat_id,
                    epoch=raw_epoch,
                    gen=raw_gen,
                    content_hash=content_hash,
                    timestamp_ms=raw_updated_ms,
                    visual_metrics=stamp_metrics,
                )
                anomaly_findings = tuple(f.to_dict() for f in anomaly_report.findings)
                if existing_mismatches or prior.invalidated:
                    prior.invalidated = True
                    conflicting_seats = tuple(sorted(prior.seat_hashes.keys()))
                    return CoherenceValidationResult(
                        ok=True,
                        coherent=False,
                        action="invalidate",
                        reason_codes=("CROSS_SEAT_DIGEST_CONFLICT",),
                        surface_id=surface_id,
                        tile_id=tile_id,
                        seat_id=seat_id,
                        epoch=raw_epoch,
                        gen=raw_gen,
                        content_hash=content_hash,
                        prior_epoch=prior.epoch,
                        prior_gen=prior.gen,
                        conflicting_seats=conflicting_seats,
                        evicted=False,
                        anomaly_status=anomaly_report.status,
                        anomaly_findings=anomaly_findings,
                    )
                return CoherenceValidationResult(
                    ok=True,
                    coherent=True,
                    action="hit",
                    reason_codes=("COHERENT",),
                    surface_id=surface_id,
                    tile_id=tile_id,
                    seat_id=seat_id,
                    epoch=raw_epoch,
                    gen=raw_gen,
                    content_hash=content_hash,
                    prior_epoch=prior.epoch,
                    prior_gen=prior.gen,
                    conflicting_seats=(),
                    evicted=False,
                    anomaly_status=anomaly_report.status,
                    anomaly_findings=anomaly_findings,
                )

        # First observation or strictly newer (epoch, gen)
        self._tiles[key] = _TileState(
            surface_id=surface_id,
            tile_id=tile_id,
            epoch=raw_epoch,
            gen=raw_gen,
            updated_ms=raw_updated_ms,
            ttl_ms=raw_ttl_ms,
            seat_hashes={seat_id: content_hash},
            invalidated=False,
        )
        anomaly_report = self._record_anomaly(
            surface_id=surface_id,
            tile_id=tile_id,
            seat_id=seat_id,
            epoch=raw_epoch,
            gen=raw_gen,
            content_hash=content_hash,
            timestamp_ms=raw_updated_ms,
            visual_metrics=stamp_metrics,
        )
        return CoherenceValidationResult(
            ok=True,
            coherent=True,
            action="hit",
            reason_codes=("COHERENT",),
            surface_id=surface_id,
            tile_id=tile_id,
            seat_id=seat_id,
            epoch=raw_epoch,
            gen=raw_gen,
            content_hash=content_hash,
            prior_epoch=prior_epoch,
            prior_gen=prior_gen,
            conflicting_seats=(),
            evicted=False,
            anomaly_status=anomaly_report.status,
            anomaly_findings=tuple(f.to_dict() for f in anomaly_report.findings),
        )

    def invalidate(
        self,
        surface_id: str,
        tile_id: str,
        *,
        reason: str = "EXPLICIT_INVALIDATE",
        now_ms: Number | None = None,
    ) -> EvictionReceipt | None:
        """Explicitly evict a tile entry, returning its receipt if present."""
        if not _is_non_empty_str(surface_id):
            raise ValueError("surface_id must be a non-empty string")
        if not _is_non_empty_str(tile_id):
            raise ValueError("tile_id must be a non-empty string")
        if now_ms is not None and not _is_non_neg_number(now_ms):
            raise ValueError("now_ms must be a finite non-negative number")

        key = (surface_id, tile_id)
        state = self._tiles.get(key)
        if state is None:
            return None
        age_ms = now_ms - state.updated_ms if now_ms is not None else None
        return self._evict_entry(
            key,
            reason=reason,
            age_ms=age_ms,
            evicted_at_ms=now_ms,
        )

    def evict_stale(self, *, now_ms: Number) -> list[EvictionReceipt]:
        """Evict all tracked tiles whose TTL has elapsed as of ``now_ms``."""
        if not _is_non_neg_number(now_ms):
            raise ValueError("now_ms must be a finite non-negative number")

        stale_keys = sorted(
            key
            for key, state in self._tiles.items()
            if state.ttl_ms > 0 and (now_ms - state.updated_ms) > state.ttl_ms
        )
        receipts: list[EvictionReceipt] = []
        for key in stale_keys:
            state = self._tiles[key]
            receipt = self._evict_entry(
                key,
                reason="TTL_EXPIRED",
                age_ms=now_ms - state.updated_ms,
                evicted_at_ms=now_ms,
            )
            if receipt is not None:
                receipts.append(receipt)
        return receipts

    def get_tile_state(self, surface_id: str, tile_id: str) -> dict[str, Any] | None:
        """Return a defensive copy of the tracked state for a tile, or ``None``."""
        state = self._tiles.get((surface_id, tile_id))
        return state.to_dict() if state is not None else None

    def snapshot(self) -> dict[str, Any]:
        """Return a defensive snapshot of tracked tiles and eviction count."""
        return {
            "tile_count": len(self._tiles),
            "eviction_count": len(self._evictions),
            "tiles": {
                f"{surface_id}:{tile_id}": state.to_dict()
                for (surface_id, tile_id), state in self._tiles.items()
            },
            "anomaly_summary": self._anomaly_detector.snapshot(),
        }
