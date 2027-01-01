"""Adaptive multi-seat freshness decay and stale-snapshot reaper.

Tuned for high-FPS live Blender, REAPER, and Chrome multi-seat worlds.
Reuses ``FreshnessPolicy`` and ``MODEL_SLUG_JEV_1_16_0`` from
``fractalpus.world_fabric.freshness_decay``.
"""

from __future__ import annotations

import math
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.world_fabric.freshness_decay import (
    DECISION_EVICT_STALE,
    DECISION_HIT_FRESH,
    DECISION_VERIFY_GEAR1,
    MODEL_SLUG_JEV_1_16_0,
    CachedGroundingEntry,
    FreshnessPolicy,
    FreshnessSignals,
)
from fractalpus.world_fabric.stale_seat_eviction_auditor import (
    EvictionAuditReceipt,
    audit_eviction_snapshot,
    persist_audit_receipt,
)

EXECUTION_MODE_HOSTED_API = "hosted_api"


def _validate_seat_id(seat_id: str) -> str:
    """Validate that ``seat_id`` is a non-empty string (fail-closed)."""
    if not isinstance(seat_id, str) or not seat_id.strip():
        raise ValueError(f"seat_id must be a non-empty string, got {seat_id!r}")
    return seat_id.strip()


def _validate_optional_fps(fps: float | None) -> float | None:
    """Validate that ``fps`` is ``None`` or a finite float > 0.0 (fail-closed)."""
    if fps is None:
        return None
    if isinstance(fps, bool):
        raise TypeError(f"fps must be a finite positive float or None, got {fps!r}")
    numeric = float(fps)
    if not math.isfinite(numeric) or numeric <= 0.0:
        raise ValueError(f"fps must be finite and > 0.0, got {fps!r}")
    return numeric


def _validate_churn_rate(churn_rate: float) -> float:
    """Validate that ``churn_rate`` is a finite float >= 0.0 (fail-closed)."""
    if isinstance(churn_rate, bool):
        raise TypeError(
            f"churn_rate must be a finite non-negative float, got {churn_rate!r}"
        )
    numeric = float(churn_rate)
    if not math.isfinite(numeric) or numeric < 0.0:
        raise ValueError(
            f"churn_rate must be finite and >= 0.0, got {churn_rate!r}"
        )
    return numeric


def _validate_optional_now_ts(now_ts: float | None) -> float | None:
    """Validate that ``now_ts`` is ``None`` or a finite float >= 0.0 (fail-closed)."""
    if now_ts is None:
        return None
    if isinstance(now_ts, bool):
        raise TypeError(
            f"now_ts must be a finite non-negative float or None, got {now_ts!r}"
        )
    numeric = float(now_ts)
    if not math.isfinite(numeric) or numeric < 0.0:
        raise ValueError(f"now_ts must be finite and >= 0.0, got {now_ts!r}")
    return numeric


@dataclass(frozen=True)
class AppFreshnessProfile:
    """Base freshness decay parameters for a specific application class."""

    app_kind: str
    half_life_seconds: float
    pixel_decay_rate: float
    focus_decay_rate: float
    input_decay_rate: float
    fresh_threshold: float
    verify_threshold: float
    pixel_evict_threshold: float
    pixel_verify_threshold: float
    focus_evict_threshold: int
    input_evict_threshold: int
    reference_fps: float
    churn_sensitivity: float = 0.5


APP_FRESHNESS_PROFILES: dict[str, AppFreshnessProfile] = {
    "blender": AppFreshnessProfile(
        app_kind="blender",
        half_life_seconds=10.0,
        pixel_decay_rate=3.2,
        focus_decay_rate=0.45,
        input_decay_rate=0.75,
        fresh_threshold=0.82,
        verify_threshold=0.48,
        pixel_evict_threshold=0.35,
        pixel_verify_threshold=0.015,
        focus_evict_threshold=2,
        input_evict_threshold=2,
        reference_fps=60.0,
        churn_sensitivity=0.8,
    ),
    "reaper": AppFreshnessProfile(
        app_kind="reaper",
        half_life_seconds=14.0,
        pixel_decay_rate=2.6,
        focus_decay_rate=0.40,
        input_decay_rate=0.70,
        fresh_threshold=0.80,
        verify_threshold=0.46,
        pixel_evict_threshold=0.40,
        pixel_verify_threshold=0.02,
        focus_evict_threshold=2,
        input_evict_threshold=2,
        reference_fps=30.0,
        churn_sensitivity=0.65,
    ),
    "chrome": AppFreshnessProfile(
        app_kind="chrome",
        half_life_seconds=22.0,
        pixel_decay_rate=2.2,
        focus_decay_rate=0.38,
        input_decay_rate=0.60,
        fresh_threshold=0.78,
        verify_threshold=0.44,
        pixel_evict_threshold=0.42,
        pixel_verify_threshold=0.02,
        focus_evict_threshold=3,
        input_evict_threshold=2,
        reference_fps=60.0,
        churn_sensitivity=0.55,
    ),
    "default": AppFreshnessProfile(
        app_kind="default",
        half_life_seconds=30.0,
        pixel_decay_rate=2.0,
        focus_decay_rate=0.35,
        input_decay_rate=0.55,
        fresh_threshold=0.78,
        verify_threshold=0.42,
        pixel_evict_threshold=0.45,
        pixel_verify_threshold=0.02,
        focus_evict_threshold=3,
        input_evict_threshold=2,
        reference_fps=30.0,
        churn_sensitivity=0.50,
    ),
}


def resolve_app_profile(app_kind: str) -> AppFreshnessProfile:
    """Resolve an ``AppFreshnessProfile`` by name, falling back to ``default``."""
    key = str(app_kind or "default").strip().lower()
    return APP_FRESHNESS_PROFILES.get(key, APP_FRESHNESS_PROFILES["default"])


def build_adaptive_policy(
    app_kind: str = "default",
    *,
    fps: float | None = None,
    churn_rate: float = 0.0,
) -> FreshnessPolicy:
    """Build a ``FreshnessPolicy`` adapted to live FPS and surface churn rate."""
    profile = resolve_app_profile(app_kind)
    validated_fps = _validate_optional_fps(fps)
    validated_churn = _validate_churn_rate(churn_rate)

    fps_scale = (
        max(validated_fps / profile.reference_fps, 0.25)
        if validated_fps is not None
        else 1.0
    )
    churn_scale = 1.0 + (profile.churn_sensitivity * validated_churn)
    effective_scale = fps_scale * churn_scale

    effective_half_life = max(profile.half_life_seconds / effective_scale, 0.25)
    pixel_decay_rate = profile.pixel_decay_rate * effective_scale
    focus_decay_rate = profile.focus_decay_rate * math.sqrt(churn_scale)
    input_decay_rate = profile.input_decay_rate * math.sqrt(churn_scale)

    return FreshnessPolicy(
        half_life_seconds=effective_half_life,
        pixel_decay_rate=pixel_decay_rate,
        focus_decay_rate=focus_decay_rate,
        input_decay_rate=input_decay_rate,
        fresh_threshold=profile.fresh_threshold,
        verify_threshold=profile.verify_threshold,
        pixel_evict_threshold=profile.pixel_evict_threshold,
        pixel_verify_threshold=profile.pixel_verify_threshold,
        focus_evict_threshold=profile.focus_evict_threshold,
        input_evict_threshold=profile.input_evict_threshold,
        model_slug=MODEL_SLUG_JEV_1_16_0,
    )


@dataclass(frozen=True)
class PerSeatReapSummary:
    """Per-seat breakdown from a ``SeatFreshnessReaper.reap_stale`` pass."""

    seat_id: str
    app_kind: str
    evaluated_count: int
    evicted_count: int
    verified_count: int
    fresh_count: int
    evicted_entry_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Serialize this per-seat summary to a JSON-safe dictionary."""
        return {
            "seat_id": self.seat_id,
            "app_kind": self.app_kind,
            "evaluated_count": self.evaluated_count,
            "evicted_count": self.evicted_count,
            "verified_count": self.verified_count,
            "fresh_count": self.fresh_count,
            "evicted_entry_ids": list(self.evicted_entry_ids),
        }


@dataclass(frozen=True)
class SeatReapReceipt:
    """Structured receipt returned by ``SeatFreshnessReaper.reap_stale``."""

    evicted_count: int
    verified_count: int
    fresh_count: int
    total_evaluated: int
    per_seat: dict[str, PerSeatReapSummary] = field(default_factory=dict)
    model_slug: str = MODEL_SLUG_JEV_1_16_0
    execution_mode: str = EXECUTION_MODE_HOSTED_API
    is_local: bool = False
    audit_receipt: EvictionAuditReceipt | None = None

    def __post_init__(self) -> None:
        if self.is_local:
            raise ValueError(
                "Hosted Jev honesty violation: jev-1.16.0 runs via hosted API only "
                "(is_local=True is forbidden)"
            )
        if self.execution_mode != EXECUTION_MODE_HOSTED_API:
            raise ValueError(
                f"execution_mode must be {EXECUTION_MODE_HOSTED_API!r}, "
                f"got {self.execution_mode!r}"
            )

    def to_dict(self) -> dict[str, Any]:
        """Serialize this reap receipt to a JSON-safe dictionary."""
        data: dict[str, Any] = {
            "evicted_count": self.evicted_count,
            "verified_count": self.verified_count,
            "fresh_count": self.fresh_count,
            "total_evaluated": self.total_evaluated,
            "per_seat": {k: v.to_dict() for k, v in self.per_seat.items()},
            "model_slug": self.model_slug,
            "execution_mode": self.execution_mode,
            "is_local": self.is_local,
        }
        if self.audit_receipt is not None:
            data["audit_receipt"] = self.audit_receipt.to_dict()
        return data


@dataclass
class _SeatState:
    """Internal mutable state for a tracked seat."""

    app_kind: str = "default"
    fps: float | None = None
    churn_rate: float = 0.0
    entries: dict[str, tuple[CachedGroundingEntry, FreshnessSignals | None]] = field(
        default_factory=dict
    )


class SeatFreshnessReaper:
    """Thread-safe multi-seat snapshot tracker and adaptive stale-entry reaper."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._seats: dict[str, _SeatState] = {}

    def register(
        self,
        seat_id: str,
        entry: CachedGroundingEntry,
        *,
        app_kind: str = "default",
        signals: FreshnessSignals | None = None,
        fps: float | None = None,
        churn_rate: float = 0.0,
    ) -> None:
        """Register or update a cached grounding snapshot for ``seat_id``."""
        validated_seat = _validate_seat_id(seat_id)
        validated_fps = _validate_optional_fps(fps)
        validated_churn = _validate_churn_rate(churn_rate)
        normalized_app = resolve_app_profile(app_kind).app_kind

        with self._lock:
            state = self._seats.get(validated_seat)
            if state is None:
                state = _SeatState(
                    app_kind=normalized_app,
                    fps=validated_fps,
                    churn_rate=validated_churn,
                )
                self._seats[validated_seat] = state
            else:
                state.app_kind = normalized_app
                if validated_fps is not None:
                    state.fps = validated_fps
                state.churn_rate = validated_churn
            state.entries[entry.entry_id] = (entry, signals)

    def update_seat_telemetry(
        self,
        seat_id: str,
        *,
        fps: float | None = None,
        churn_rate: float | None = None,
        app_kind: str | None = None,
    ) -> None:
        """Update live FPS, churn rate, or app profile for an existing seat."""
        validated_seat = _validate_seat_id(seat_id)
        validated_fps = _validate_optional_fps(fps)
        validated_churn = (
            _validate_churn_rate(churn_rate) if churn_rate is not None else None
        )
        normalized_app = (
            resolve_app_profile(app_kind).app_kind if app_kind is not None else None
        )

        with self._lock:
            state = self._seats.get(validated_seat)
            if state is None:
                raise KeyError(f"seat_id not registered: {validated_seat!r}")
            if validated_fps is not None:
                state.fps = validated_fps
            if validated_churn is not None:
                state.churn_rate = validated_churn
            if normalized_app is not None:
                state.app_kind = normalized_app

    def remove_seat(self, seat_id: str) -> bool:
        """Remove a seat and all of its tracked snapshots."""
        validated_seat = _validate_seat_id(seat_id)
        with self._lock:
            return self._seats.pop(validated_seat, None) is not None

    def clear(self) -> None:
        """Clear all tracked seats and snapshots."""
        with self._lock:
            self._seats.clear()

    def seat_ids(self) -> list[str]:
        """Return a sorted snapshot of currently tracked seat IDs."""
        with self._lock:
            return sorted(self._seats.keys())

    def entry_count(self, seat_id: str | None = None) -> int:
        """Return the number of tracked entries globally or for a specific seat."""
        with self._lock:
            if seat_id is not None:
                validated_seat = _validate_seat_id(seat_id)
                state = self._seats.get(validated_seat)
                return len(state.entries) if state is not None else 0
            return sum(len(s.entries) for s in self._seats.values())

    def reap_stale(
        self,
        *,
        now_ts: float | None = None,
        signals_by_seat: Mapping[str, FreshnessSignals] | None = None,
        audit_log_path: Path | str | None = None,
    ) -> SeatReapReceipt:
        """Evaluate all tracked seats and evict entries decided as stale."""
        validated_now = _validate_optional_now_ts(now_ts)
        seat_signals = signals_by_seat if signals_by_seat is not None else {}

        total_evicted = 0
        total_verified = 0
        total_fresh = 0
        total_evaluated = 0
        per_seat: dict[str, PerSeatReapSummary] = {}
        evicted_by_seat: dict[str, tuple[str, ...]] = {}
        live_entries_by_seat: dict[str, dict[str, CachedGroundingEntry]] = {}

        with self._lock:
            for seat_id in sorted(self._seats.keys()):
                state = self._seats[seat_id]
                policy = build_adaptive_policy(
                    state.app_kind,
                    fps=state.fps,
                    churn_rate=state.churn_rate,
                )
                override_sig = seat_signals.get(seat_id)

                seat_evicted: list[str] = []
                seat_verified = 0
                seat_fresh = 0
                seat_evaluated = 0

                for entry_id, (entry, stored_sig) in list(state.entries.items()):
                    sig = (
                        override_sig
                        if override_sig is not None
                        else (stored_sig if stored_sig is not None else FreshnessSignals())
                    )
                    decision = policy.evaluate(entry, sig, now_ts=validated_now)
                    seat_evaluated += 1
                    if decision.decision == DECISION_EVICT_STALE:
                        state.entries.pop(entry_id, None)
                        seat_evicted.append(entry_id)
                    elif decision.decision == DECISION_VERIFY_GEAR1:
                        seat_verified += 1
                    elif decision.decision == DECISION_HIT_FRESH:
                        seat_fresh += 1

                evicted_tuple = tuple(sorted(seat_evicted))
                evicted_by_seat[seat_id] = evicted_tuple
                live_entries_by_seat[seat_id] = {
                    eid: e for eid, (e, _sig) in state.entries.items()
                }
                per_seat[seat_id] = PerSeatReapSummary(
                    seat_id=seat_id,
                    app_kind=state.app_kind,
                    evaluated_count=seat_evaluated,
                    evicted_count=len(evicted_tuple),
                    verified_count=seat_verified,
                    fresh_count=seat_fresh,
                    evicted_entry_ids=evicted_tuple,
                )
                total_evicted += len(evicted_tuple)
                total_verified += seat_verified
                total_fresh += seat_fresh
                total_evaluated += seat_evaluated

        audit_receipt = audit_eviction_snapshot(
            evicted_by_seat=evicted_by_seat,
            live_entries_by_seat=live_entries_by_seat,
            total_evaluated=total_evaluated,
            reap_timestamp=validated_now,
            model_slug=MODEL_SLUG_JEV_1_16_0,
            execution_mode=EXECUTION_MODE_HOSTED_API,
            is_local=False,
        )
        if audit_log_path is not None:
            persist_audit_receipt(audit_receipt, audit_log_path)

        return SeatReapReceipt(
            evicted_count=total_evicted,
            verified_count=total_verified,
            fresh_count=total_fresh,
            total_evaluated=total_evaluated,
            per_seat=per_seat,
            model_slug=MODEL_SLUG_JEV_1_16_0,
            execution_mode=EXECUTION_MODE_HOSTED_API,
            is_local=False,
            audit_receipt=audit_receipt,
        )


__all__ = [
    "APP_FRESHNESS_PROFILES",
    "EXECUTION_MODE_HOSTED_API",
    "AppFreshnessProfile",
    "PerSeatReapSummary",
    "SeatFreshnessReaper",
    "SeatReapReceipt",
    "build_adaptive_policy",
    "resolve_app_profile",
]
