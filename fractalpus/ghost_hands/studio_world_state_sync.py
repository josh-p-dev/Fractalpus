"""Pure-stdlib, app-agnostic Canon Law 1 studio world-state synchronizer.

Maintains read-only perception observations and exclusive hardware input leases
with strict fail-closed validation, monotonic epoch guards, and TTL expiration.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

READONLY_PERCEPTION_SOURCES: frozenset[str] = frozenset(
    {"visual", "accessibility", "hybrid_readonly"}
)
HARDWARE_INPUT_CHANNELS: frozenset[str] = frozenset(
    {"hardware_pointer", "hardware_keyboard", "hardware_composite"}
)

__all__ = [
    "HARDWARE_INPUT_CHANNELS",
    "READONLY_PERCEPTION_SOURCES",
    "HardwareInputLease",
    "PerceptionObservation",
    "StudioWorldStateSync",
    "SyncReceipt",
]


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _validate_non_empty_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"invalid_{name}: must be a non-empty string")
    return value


def _validate_non_bool_int(value: Any, name: str, *, min_value: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"invalid_{name}: must be a non-bool int")
    if value < min_value:
        raise ValueError(f"invalid_{name}: must be >= {min_value}")
    return value


def _validate_timestamp_ms(value: int | None, name: str = "now_ms") -> int:
    if value is None:
        return _now_ms()
    return _validate_non_bool_int(value, name, min_value=0)


def _validate_confidence(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError("invalid_confidence: must be a finite number in [0.0, 1.0]")
    fval = float(value)
    if not math.isfinite(fval) or fval < 0.0 or fval > 1.0:
        raise ValueError("invalid_confidence: must be a finite number in [0.0, 1.0]")
    return fval


def _validate_bbox(value: Any) -> tuple[int, int, int, int]:
    if not isinstance(value, tuple) or len(value) != 4:
        raise ValueError("invalid_bbox: must be a 4-tuple of non-bool ints")
    coords: list[int] = []
    for idx, item in enumerate(value):
        if isinstance(item, bool) or not isinstance(item, int):
            raise TypeError(f"invalid_bbox: element {idx} must be a non-bool int")
        coords.append(item)
    x1, y1, x2, y2 = coords
    if x2 < x1 or y2 < y1:
        raise ValueError("invalid_bbox: expected x2 >= x1 and y2 >= y1")
    return (x1, y1, x2, y2)


def _validate_readonly_source(source: Any) -> str:
    if not isinstance(source, str) or source not in READONLY_PERCEPTION_SOURCES:
        raise ValueError(f"non_readonly_source: {source!r}")
    return source


def _validate_hardware_input_channel(channel: Any) -> str:
    if not isinstance(channel, str) or channel not in HARDWARE_INPUT_CHANNELS:
        raise ValueError(f"non_hardware_input_channel: {channel!r}")
    return channel


@dataclass(frozen=True)
class PerceptionObservation:
    """Immutable read-only perception observation bound to a surface target."""

    surface_id: str
    target_key: str
    epoch: int
    captured_at_ms: int
    ttl_ms: int
    bbox: tuple[int, int, int, int]
    source: str
    confidence: float
    digest: str
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _validate_non_empty_str(self.surface_id, "surface_id")
        _validate_non_empty_str(self.target_key, "target_key")
        _validate_non_empty_str(self.digest, "digest")
        _validate_non_bool_int(self.epoch, "epoch", min_value=0)
        _validate_non_bool_int(self.captured_at_ms, "captured_at_ms", min_value=0)
        _validate_non_bool_int(self.ttl_ms, "ttl_ms", min_value=0)
        bbox = _validate_bbox(self.bbox)
        _validate_readonly_source(self.source)
        confidence = _validate_confidence(self.confidence)
        if not isinstance(self.metadata, Mapping):
            raise TypeError("invalid_metadata: must be a Mapping")
        object.__setattr__(self, "bbox", bbox)
        object.__setattr__(self, "confidence", confidence)
        object.__setattr__(self, "metadata", MappingProxyType(dict(self.metadata)))

    def is_stale(self, now_ms: int) -> bool:
        """Return True when the observation has exceeded its TTL at now_ms."""
        ts = _validate_non_bool_int(now_ms, "now_ms", min_value=0)
        return (ts - self.captured_at_ms) > self.ttl_ms


@dataclass(frozen=True)
class HardwareInputLease:
    """Immutable exclusive lease for hardware input on a single surface."""

    lease_id: str
    seat_id: str
    surface_id: str
    input_channel: str
    acquired_at_ms: int
    expires_at_ms: int
    epoch: int

    def __post_init__(self) -> None:
        _validate_non_empty_str(self.lease_id, "lease_id")
        _validate_non_empty_str(self.seat_id, "seat_id")
        _validate_non_empty_str(self.surface_id, "surface_id")
        _validate_hardware_input_channel(self.input_channel)
        _validate_non_bool_int(self.acquired_at_ms, "acquired_at_ms", min_value=0)
        _validate_non_bool_int(self.expires_at_ms, "expires_at_ms", min_value=0)
        _validate_non_bool_int(self.epoch, "epoch", min_value=0)
        if self.expires_at_ms <= self.acquired_at_ms:
            raise ValueError("invalid_lease_window: expires_at_ms must be > acquired_at_ms")

    def is_expired(self, now_ms: int) -> bool:
        """Return True when the lease has expired at now_ms."""
        ts = _validate_non_bool_int(now_ms, "now_ms", min_value=0)
        return ts >= self.expires_at_ms


@dataclass(frozen=True)
class SyncReceipt:
    """Immutable summary returned by StudioWorldStateSync.sync_to_world_state."""

    synced_count: int
    rejected_count: int
    surface_ids: tuple[str, ...]
    synced_keys: tuple[str, ...]
    rejected_reasons: Mapping[str, str]
    synced_at_ms: int

    def __post_init__(self) -> None:
        if not isinstance(self.rejected_reasons, Mapping):
            raise TypeError("invalid_rejected_reasons: must be a Mapping")
        object.__setattr__(
            self,
            "rejected_reasons",
            MappingProxyType(dict(self.rejected_reasons)),
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize this receipt into a plain JSON-friendly dictionary."""
        return {
            "synced_count": self.synced_count,
            "rejected_count": self.rejected_count,
            "surface_ids": list(self.surface_ids),
            "synced_keys": list(self.synced_keys),
            "rejected_reasons": dict(self.rejected_reasons),
            "synced_at_ms": self.synced_at_ms,
        }


class StudioWorldStateSync:
    """Thread-safe Canon Law 1 synchronizer for read-only observations and input leases."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._observations: dict[tuple[str, str], PerceptionObservation] = {}
        self._leases: dict[str, HardwareInputLease] = {}
        self._lease_epoch_counter = 0

    def ingest_observation(
        self,
        obs: PerceptionObservation,
        *,
        now_ms: int | None = None,
    ) -> bool:
        """Validate and store the latest observation for (surface_id, target_key)."""
        if not isinstance(obs, PerceptionObservation):
            raise TypeError("obs must be a PerceptionObservation")
        _validate_readonly_source(obs.source)
        ts = _validate_timestamp_ms(now_ms)
        if obs.is_stale(ts):
            raise ValueError(f"stale_observation: {obs.surface_id}:{obs.target_key}")

        key = (obs.surface_id, obs.target_key)
        with self._lock:
            existing = self._observations.get(key)
            if existing is not None and obs.epoch < existing.epoch:
                raise ValueError(f"epoch_regression: {obs.epoch} < {existing.epoch}")
            self._observations[key] = obs
            return True

    def get_fresh_observations(
        self,
        surface_id: str | None = None,
        *,
        now_ms: int | None = None,
    ) -> list[PerceptionObservation]:
        """Return all non-stale, read-only observations, optionally filtered by surface_id."""
        ts = _validate_timestamp_ms(now_ms)
        with self._lock:
            result: list[PerceptionObservation] = []
            for obs in self._observations.values():
                if surface_id is not None and obs.surface_id != surface_id:
                    continue
                if obs.source not in READONLY_PERCEPTION_SOURCES:
                    continue
                if obs.is_stale(ts):
                    continue
                result.append(obs)
            return result

    def _expire_leases_locked(self, ts: int) -> int:
        expired_surfaces = [
            surface_id
            for surface_id, lease in self._leases.items()
            if lease.is_expired(ts)
        ]
        for surface_id in expired_surfaces:
            del self._leases[surface_id]
        return len(expired_surfaces)

    def acquire_input_lease(
        self,
        *,
        lease_id: str,
        seat_id: str,
        surface_id: str,
        input_channel: str,
        ttl_ms: int,
        now_ms: int | None = None,
        epoch: int | None = None,
    ) -> HardwareInputLease:
        """Acquire an exclusive hardware input lease on surface_id."""
        _validate_hardware_input_channel(input_channel)
        ttl = _validate_non_bool_int(ttl_ms, "ttl_ms", min_value=1)
        ts = _validate_timestamp_ms(now_ms)

        with self._lock:
            self._expire_leases_locked(ts)
            existing = self._leases.get(surface_id)
            if existing is not None and existing.seat_id != seat_id:
                raise ValueError(
                    f"lease_conflict: surface {surface_id!r} held by {existing.seat_id!r}"
                )
            if epoch is None:
                self._lease_epoch_counter += 1
                lease_epoch = self._lease_epoch_counter
            else:
                lease_epoch = _validate_non_bool_int(epoch, "epoch", min_value=0)
                self._lease_epoch_counter = max(self._lease_epoch_counter, lease_epoch)

            lease = HardwareInputLease(
                lease_id=lease_id,
                seat_id=seat_id,
                surface_id=surface_id,
                input_channel=input_channel,
                acquired_at_ms=ts,
                expires_at_ms=ts + ttl,
                epoch=lease_epoch,
            )
            self._leases[surface_id] = lease
            return lease

    def renew_input_lease(
        self,
        lease_id: str,
        seat_id: str,
        *,
        ttl_ms: int,
        now_ms: int | None = None,
    ) -> HardwareInputLease:
        """Renew an active lease owned by seat_id with a bumped epoch."""
        ttl = _validate_non_bool_int(ttl_ms, "ttl_ms", min_value=1)
        ts = _validate_timestamp_ms(now_ms)

        with self._lock:
            self._expire_leases_locked(ts)
            existing = next(
                (lease for lease in self._leases.values() if lease.lease_id == lease_id),
                None,
            )
            if existing is None:
                raise ValueError(f"lease_not_found: {lease_id!r}")
            if existing.seat_id != seat_id:
                raise ValueError(f"lease_owner_mismatch: {seat_id!r} != {existing.seat_id!r}")

            self._lease_epoch_counter = max(self._lease_epoch_counter, existing.epoch) + 1
            renewed = HardwareInputLease(
                lease_id=existing.lease_id,
                seat_id=existing.seat_id,
                surface_id=existing.surface_id,
                input_channel=existing.input_channel,
                acquired_at_ms=ts,
                expires_at_ms=ts + ttl,
                epoch=self._lease_epoch_counter,
            )
            self._leases[existing.surface_id] = renewed
            return renewed

    def release_input_lease(self, lease_id: str, seat_id: str) -> bool:
        """Release an input lease if held by seat_id."""
        with self._lock:
            existing = next(
                (lease for lease in self._leases.values() if lease.lease_id == lease_id),
                None,
            )
            if existing is None:
                return False
            if existing.seat_id != seat_id:
                raise ValueError(f"lease_owner_mismatch: {seat_id!r} != {existing.seat_id!r}")
            del self._leases[existing.surface_id]
            return True

    def expire_leases(self, *, now_ms: int | None = None) -> int:
        """Remove all leases expired at now_ms and return the count removed."""
        ts = _validate_timestamp_ms(now_ms)
        with self._lock:
            return self._expire_leases_locked(ts)

    def active_lease(
        self,
        surface_id: str,
        *,
        now_ms: int | None = None,
    ) -> HardwareInputLease | None:
        """Return the active lease for surface_id, expiring it if stale at now_ms."""
        ts = _validate_timestamp_ms(now_ms)
        with self._lock:
            lease = self._leases.get(surface_id)
            if lease is None:
                return None
            if lease.is_expired(ts):
                del self._leases[surface_id]
                return None
            return lease

    def sync_to_world_state(
        self,
        world_state: Any,
        *,
        surface_id: str | None = None,
        now_ms: int | None = None,
        agent_id: str = "studio_sync",
    ) -> SyncReceipt:
        """Push fresh read-only observations into world_state via record_discovery."""
        ts = _validate_timestamp_ms(now_ms)
        synced_keys: list[str] = []
        synced_surfaces: set[str] = set()
        rejected_reasons: dict[str, str] = {}

        with self._lock:
            observations = list(self._observations.values())

        for obs in observations:
            if surface_id is not None and obs.surface_id != surface_id:
                continue
            obs_key = f"{obs.surface_id}:{obs.target_key}"
            if obs.source not in READONLY_PERCEPTION_SOURCES:
                rejected_reasons[obs_key] = f"non_readonly_source: {obs.source!r}"
                continue
            if obs.is_stale(ts):
                rejected_reasons[obs_key] = f"stale_observation: {obs_key}"
                continue

            remaining_ttl_s = max(
                0.001, (obs.ttl_ms - max(0, ts - obs.captured_at_ms)) / 1000.0
            )
            world_state.record_discovery(
                obs.surface_id,
                obs.target_key,
                obs.bbox,
                {
                    "read_only": True,
                    "perception_source": obs.source,
                    "digest": obs.digest,
                },
                agent_id=agent_id,
                source_gear=f"readonly:{obs.source}",
                confidence=obs.confidence,
                frame_hash=obs.digest,
                metadata={
                    **dict(obs.metadata),
                    "read_only": True,
                    "perception_source": obs.source,
                    "captured_at_ms": obs.captured_at_ms,
                    "ttl_ms": obs.ttl_ms,
                },
                ttl_s=remaining_ttl_s,
                epoch=obs.epoch,
            )
            synced_keys.append(obs_key)
            synced_surfaces.add(obs.surface_id)

        return SyncReceipt(
            synced_count=len(synced_keys),
            rejected_count=len(rejected_reasons),
            surface_ids=tuple(sorted(synced_surfaces)),
            synced_keys=tuple(sorted(synced_keys)),
            rejected_reasons=rejected_reasons,
            synced_at_ms=ts,
        )
