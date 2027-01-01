"""Thread-safe ROI auditor for multi-seat perceptual tile-diff caching.

Audits observed cache lookups, cross-seat reuse, redundant capture elimination,
latency speedup, and hosted ``jev-1.16.0`` call avoidance without synthetic
fallbacks. Pure Python stdlib + ``fractalpus.fs_atomic.atomic_write_json``.
"""

from __future__ import annotations

import math
import threading
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json

ALLOWED_VERIFICATION_LEVELS: frozenset[str] = frozenset({"unit_verified", "live_verified"})
DEFAULT_EVIDENCE_SOURCE = "dirty_region_hash_cache"


def _require_non_empty_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value.strip()


def _require_non_negative_finite_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a non-negative finite float")
    out = float(value)
    if not math.isfinite(out) or out < 0.0:
        raise ValueError(f"{name} must be a non-negative finite float, got {value}")
    return out


def _validate_verification_level(level: str) -> str:
    if not isinstance(level, str) or level not in ALLOWED_VERIFICATION_LEVELS:
        allowed = ", ".join(sorted(ALLOWED_VERIFICATION_LEVELS))
        raise ValueError(f"verification_level must be one of ({allowed}), got {level!r}")
    return level


class TileDiffRoiAuditor:
    """Thread-safe auditor for multi-seat tile-diff cache ROI and honesty receipts."""

    def __init__(self, *, evidence_source: str = DEFAULT_EVIDENCE_SOURCE) -> None:
        self._default_evidence_source = _require_non_empty_str(
            evidence_source, "evidence_source"
        )
        self._lock = threading.RLock()
        self.reset()

    def reset(self) -> None:
        """Clear all recorded counters and observed seat/latency state."""
        with self._lock:
            self._total_lookups = 0
            self._cache_hits = 0
            self._cache_misses = 0
            self._cross_seat_hits = 0
            self._stale_epoch_rejections = 0
            self._invalidations = 0
            self._redundant_captures_avoided = 0
            self._hosted_jev_calls_avoided = 0
            self._seats_observed: set[str] = set()
            self._observed_latency_sum_ms = 0.0
            self._observed_latency_count = 0
            self._baseline_latency_sum_ms = 0.0
            self._baseline_latency_count = 0

    def record_lookup(
        self,
        seat_id: str,
        *,
        hit: bool,
        cross_seat_hit: bool = False,
        latency_ms: float | None = None,
        baseline_latency_ms: float | None = None,
        avoided_jev_call: bool = False,
    ) -> None:
        """Record a single observed cache lookup event."""
        cleaned_seat = _require_non_empty_str(seat_id, "seat_id")
        if not isinstance(hit, bool):
            raise TypeError("hit must be a bool")
        if not isinstance(cross_seat_hit, bool):
            raise TypeError("cross_seat_hit must be a bool")
        if not isinstance(avoided_jev_call, bool):
            raise TypeError("avoided_jev_call must be a bool")

        obs_lat: float | None = None
        if latency_ms is not None:
            obs_lat = _require_non_negative_finite_float(latency_ms, "latency_ms")

        base_lat: float | None = None
        if baseline_latency_ms is not None:
            base_lat = _require_non_negative_finite_float(
                baseline_latency_ms, "baseline_latency_ms"
            )

        with self._lock:
            self._total_lookups += 1
            self._seats_observed.add(cleaned_seat)
            if hit:
                self._cache_hits += 1
                self._redundant_captures_avoided += 1
                if cross_seat_hit:
                    self._cross_seat_hits += 1
            else:
                self._cache_misses += 1

            if avoided_jev_call:
                self._hosted_jev_calls_avoided += 1

            if obs_lat is not None:
                self._observed_latency_sum_ms += obs_lat
                self._observed_latency_count += 1
            if base_lat is not None:
                self._baseline_latency_sum_ms += base_lat
                self._baseline_latency_count += 1

    def record_stale_epoch_rejection(self, seat_id: str | None = None) -> None:
        """Record a stale-epoch rejection event."""
        cleaned_seat: str | None = None
        if seat_id is not None:
            cleaned_seat = _require_non_empty_str(seat_id, "seat_id")
        with self._lock:
            self._stale_epoch_rejections += 1
            if cleaned_seat is not None:
                self._seats_observed.add(cleaned_seat)

    def record_invalidation(self, count: int = 1) -> None:
        """Record one or more tile invalidations."""
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise ValueError(f"count must be a non-negative integer, got {count!r}")
        with self._lock:
            self._invalidations += count

    def audit(
        self,
        *,
        baseline_latency_ms: float | None = None,
        verification_level: str = "unit_verified",
        evidence_source: str | None = None,
    ) -> dict[str, Any]:
        """Compute an honest, JSON-serializable ROI audit summary."""
        validated_level = _validate_verification_level(verification_level)
        source = (
            self._default_evidence_source
            if evidence_source is None
            else _require_non_empty_str(evidence_source, "evidence_source")
        )
        explicit_baseline: float | None = None
        if baseline_latency_ms is not None:
            explicit_baseline = _require_non_negative_finite_float(
                baseline_latency_ms, "baseline_latency_ms"
            )

        with self._lock:
            total = self._total_lookups
            hits = self._cache_hits
            misses = self._cache_misses
            cross_hits = self._cross_seat_hits
            stale_rejections = self._stale_epoch_rejections
            invalidations = self._invalidations
            redundant_captures_avoided = self._redundant_captures_avoided
            hosted_jev_calls_avoided = self._hosted_jev_calls_avoided
            seats = sorted(self._seats_observed)

            hit_rate = 0.0 if total == 0 else hits / total
            cross_seat_reuse_ratio = 0.0 if total == 0 else cross_hits / total

            if total == 0 or self._observed_latency_count == 0:
                observed_ms = 0.0
            else:
                observed_ms = self._observed_latency_sum_ms / self._observed_latency_count

            has_baseline = False
            if total == 0:
                resolved_baseline_ms = 0.0
            elif explicit_baseline is not None:
                resolved_baseline_ms = explicit_baseline
                has_baseline = True
            elif self._baseline_latency_count > 0:
                resolved_baseline_ms = (
                    self._baseline_latency_sum_ms / self._baseline_latency_count
                )
                has_baseline = True
            else:
                resolved_baseline_ms = 0.0

            if has_baseline and self._observed_latency_count > 0:
                latency_saved_ms = max(0.0, resolved_baseline_ms - observed_ms)
            else:
                latency_saved_ms = 0.0

            if has_baseline and resolved_baseline_ms > 0.0 and observed_ms > 0.0:
                speedup_factor = resolved_baseline_ms / observed_ms
            else:
                speedup_factor = 0.0

            warnings: list[str] = []
            if total == 0:
                warnings.append("no_lookups_observed: all ROI metrics are zero")
            elif not has_baseline:
                warnings.append(
                    "baseline_latency_missing: speedup_factor and latency_saved_ms reported as 0.0"
                )

            return {
                "total_lookups": total,
                "cache_hits": hits,
                "cache_misses": misses,
                "cross_seat_hits": cross_hits,
                "stale_epoch_rejections": stale_rejections,
                "invalidations": invalidations,
                "hit_rate": hit_rate,
                "cross_seat_reuse_ratio": cross_seat_reuse_ratio,
                "redundant_captures_avoided": redundant_captures_avoided,
                "hosted_jev_calls_avoided": hosted_jev_calls_avoided,
                "seats_observed": seats,
                "baseline_latency_ms": resolved_baseline_ms,
                "observed_latency_ms": observed_ms,
                "latency_saved_ms": latency_saved_ms,
                "speedup_factor": speedup_factor,
                "verification_level": validated_level,
                "evidence_source": source,
                "observed_only": True,
                "warnings": warnings,
            }

    def write_receipt(
        self,
        path: Path | str,
        *,
        baseline_latency_ms: float | None = None,
        verification_level: str = "unit_verified",
        evidence_source: str | None = None,
    ) -> dict[str, Any]:
        """Atomically persist the audit JSON receipt and return its payload."""
        payload = self.audit(
            baseline_latency_ms=baseline_latency_ms,
            verification_level=verification_level,
            evidence_source=evidence_source,
        )
        atomic_write_json(Path(path), payload)
        return payload
