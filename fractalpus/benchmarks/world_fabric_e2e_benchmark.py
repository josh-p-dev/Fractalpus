"""Deterministic multi-seat World-State Fabric E2E benchmark.

Composes real ``fractalpus.world_fabric`` primitives:
- ``SharedGroundingCache`` (spatial tile index + freshness decay + read-share ledger)
- ``FreshnessPolicy`` / ``FreshnessSignals`` (adaptive confidence decay & eviction)
- ``PerceptualDedupBroker`` / ``FrameTileDigest`` (cross-seat tile dedup & savings)
- ``HOSTED_JEV_MODEL`` / ``HostedJevAttribution`` (honest hosted ``jev-1.16.0`` billing)

Hard invariants:
- Arbitrary ``seat_count >= 1`` (zero invented hard caps).
- Honest hosted-Jev attribution: every cold/miss grounding call is attributed to
  hosted ``jev-1.16.0`` with non-zero per-call cost USD and latency ms. Cache hits
  are recorded separately and never claim zero-cost hosted Jev execution.
- Honesty Ladder preserved (``unit_verified`` vs ``live_verified``; never inflates).
- Deterministic JSON-serializable dataclasses with ``to_dict()`` / ``from_dict()``.
"""

from __future__ import annotations

import hashlib
import math
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from fractalpus.world_fabric.freshness_decay import (
    DECISION_EVICT_STALE,
    FreshnessPolicy,
    FreshnessSignals,
)
from fractalpus.world_fabric.perceptual_dedup_broker import (
    FrameTileDigest,
    PerceptualDedupBroker,
)
from fractalpus.world_fabric.shared_grounding_cache import SharedGroundingCache
from fractalpus.world_fabric.shared_grounding_receipts import (
    HOSTED_JEV_MODEL,
    HostedJevAttribution,
    validate_jev_attribution,
)

SCHEMA_VERSION = "1.0"
DEFAULT_SEAT_TIERS: tuple[int, ...] = (1, 10, 25, 50, 100)
DEFAULT_TILES_PER_ROUND = 4
DEFAULT_HOSTED_JEV_LATENCY_MS = 220.0
DEFAULT_HOSTED_JEV_COST_USD = 0.0025
VALID_VERIFICATION_TIERS = frozenset({"unit_verified", "live_verified"})


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validate_positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int, got {type(value).__name__}")
    if value <= 0:
        raise ValueError(f"{name} must be > 0, got {value}")
    return value


def _validate_non_negative_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int, got {type(value).__name__}")
    if value < 0:
        raise ValueError(f"{name} must be >= 0, got {value}")
    return value


def _validate_finite_float(
    value: Any,
    name: str,
    *,
    min_val: float | None = None,
    max_val: float | None = None,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a finite number, got {type(value).__name__}")
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError(f"{name} must be finite, got {value!r}")
    if min_val is not None and parsed < min_val:
        raise ValueError(f"{name} must be >= {min_val}, got {parsed}")
    if max_val is not None and parsed > max_val:
        raise ValueError(f"{name} must be <= {max_val}, got {parsed}")
    return parsed


def _validate_positive_float(value: Any, name: str) -> float:
    parsed = _validate_finite_float(value, name)
    if parsed <= 0.0:
        raise ValueError(f"{name} must be > 0.0, got {parsed}")
    return parsed


def _tile_digest_hex(surface_id: str, tile_key: str, epoch: int) -> str:
    payload = f"{surface_id}|{tile_key}|{epoch}".encode()
    return hashlib.sha256(payload).hexdigest()


@dataclass(frozen=True)
class HostedJevCallSummary:
    """Honest billing and latency attribution for hosted ``jev-1.16.0`` calls."""

    model: str
    execution_mode: str
    is_local_only: bool
    hosted_calls: int
    cache_served_hits: int
    per_call_latency_ms: float
    per_call_cost_usd: float
    total_hosted_latency_ms: float
    total_hosted_cost_usd: float
    avoided_hosted_calls: int
    avoided_hosted_cost_usd: float
    request_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.model != HOSTED_JEV_MODEL:
            raise ValueError(f"model must be {HOSTED_JEV_MODEL!r}, got {self.model!r}")
        if self.execution_mode != "hosted":
            raise ValueError(f"execution_mode must be 'hosted', got {self.execution_mode!r}")
        if self.is_local_only:
            raise ValueError("is_local_only must be False for hosted Jev attribution")
        object.__setattr__(self, "hosted_calls", _validate_non_negative_int(self.hosted_calls, "hosted_calls"))
        object.__setattr__(
            self,
            "cache_served_hits",
            _validate_non_negative_int(self.cache_served_hits, "cache_served_hits"),
        )
        object.__setattr__(
            self,
            "per_call_latency_ms",
            _validate_positive_float(self.per_call_latency_ms, "per_call_latency_ms"),
        )
        object.__setattr__(
            self,
            "per_call_cost_usd",
            _validate_positive_float(self.per_call_cost_usd, "per_call_cost_usd"),
        )
        object.__setattr__(
            self,
            "total_hosted_latency_ms",
            _validate_finite_float(self.total_hosted_latency_ms, "total_hosted_latency_ms", min_val=0.0),
        )
        object.__setattr__(
            self,
            "total_hosted_cost_usd",
            _validate_finite_float(self.total_hosted_cost_usd, "total_hosted_cost_usd", min_val=0.0),
        )
        object.__setattr__(
            self,
            "avoided_hosted_calls",
            _validate_non_negative_int(self.avoided_hosted_calls, "avoided_hosted_calls"),
        )
        object.__setattr__(
            self,
            "avoided_hosted_cost_usd",
            _validate_finite_float(self.avoided_hosted_cost_usd, "avoided_hosted_cost_usd", min_val=0.0),
        )
        object.__setattr__(self, "request_ids", tuple(str(rid) for rid in self.request_ids))

    def to_dict(self) -> dict[str, Any]:
        """Serialize hosted-Jev attribution summary to a JSON-friendly dict."""
        return {
            "model": self.model,
            "execution_mode": self.execution_mode,
            "is_local_only": self.is_local_only,
            "hosted_calls": self.hosted_calls,
            "cache_served_hits": self.cache_served_hits,
            "per_call_latency_ms": self.per_call_latency_ms,
            "per_call_cost_usd": self.per_call_cost_usd,
            "total_hosted_latency_ms": self.total_hosted_latency_ms,
            "total_hosted_cost_usd": self.total_hosted_cost_usd,
            "avoided_hosted_calls": self.avoided_hosted_calls,
            "avoided_hosted_cost_usd": self.avoided_hosted_cost_usd,
            "request_ids": list(self.request_ids),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> HostedJevCallSummary:
        """Deserialize and validate a hosted-Jev attribution summary."""
        if not isinstance(data, Mapping):
            raise TypeError(f"HostedJevCallSummary data must be a mapping, got {type(data).__name__}")
        raw_ids = data.get("request_ids", ())
        if isinstance(raw_ids, (str, bytes)) or not isinstance(raw_ids, Sequence):
            raise TypeError("request_ids must be a sequence of strings")
        return cls(
            model=str(data["model"]),
            execution_mode=str(data["execution_mode"]),
            is_local_only=bool(data["is_local_only"]),
            hosted_calls=data["hosted_calls"],
            cache_served_hits=data["cache_served_hits"],
            per_call_latency_ms=data["per_call_latency_ms"],
            per_call_cost_usd=data["per_call_cost_usd"],
            total_hosted_latency_ms=data["total_hosted_latency_ms"],
            total_hosted_cost_usd=data["total_hosted_cost_usd"],
            avoided_hosted_calls=data["avoided_hosted_calls"],
            avoided_hosted_cost_usd=data["avoided_hosted_cost_usd"],
            request_ids=tuple(str(r) for r in raw_ids),
        )


@dataclass(frozen=True)
class WorldFabricTierResult:
    """Deterministic World-State Fabric E2E result for a single seat-count tier."""

    seat_count: int
    verification_tier: str
    tiles_per_round: int
    total_lookups: int
    cache_hits: int
    cache_misses: int
    cross_agent_reuse_hits: int
    cache_hit_ratio: float
    perception_fusion_accuracy: float
    stale_evictions: int
    dedup_cached_hits: int
    dedup_avoided_calls: int
    wall_clock_ms: float
    latency_samples_ms: tuple[float, ...]
    total_cost_usd: float
    jev_attribution: HostedJevCallSummary
    recorded_utc: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "seat_count", _validate_positive_int(self.seat_count, "seat_count"))
        if self.verification_tier not in VALID_VERIFICATION_TIERS:
            raise ValueError(
                f"verification_tier must be one of {sorted(VALID_VERIFICATION_TIERS)}, "
                f"got {self.verification_tier!r}"
            )
        object.__setattr__(
            self,
            "tiles_per_round",
            _validate_positive_int(self.tiles_per_round, "tiles_per_round"),
        )
        object.__setattr__(self, "total_lookups", _validate_non_negative_int(self.total_lookups, "total_lookups"))
        object.__setattr__(self, "cache_hits", _validate_non_negative_int(self.cache_hits, "cache_hits"))
        object.__setattr__(self, "cache_misses", _validate_non_negative_int(self.cache_misses, "cache_misses"))
        object.__setattr__(
            self,
            "cross_agent_reuse_hits",
            _validate_non_negative_int(self.cross_agent_reuse_hits, "cross_agent_reuse_hits"),
        )
        object.__setattr__(
            self,
            "cache_hit_ratio",
            _validate_finite_float(self.cache_hit_ratio, "cache_hit_ratio", min_val=0.0, max_val=1.0),
        )
        object.__setattr__(
            self,
            "perception_fusion_accuracy",
            _validate_finite_float(
                self.perception_fusion_accuracy,
                "perception_fusion_accuracy",
                min_val=0.0,
                max_val=1.0,
            ),
        )
        object.__setattr__(
            self,
            "stale_evictions",
            _validate_non_negative_int(self.stale_evictions, "stale_evictions"),
        )
        object.__setattr__(
            self,
            "dedup_cached_hits",
            _validate_non_negative_int(self.dedup_cached_hits, "dedup_cached_hits"),
        )
        object.__setattr__(
            self,
            "dedup_avoided_calls",
            _validate_non_negative_int(self.dedup_avoided_calls, "dedup_avoided_calls"),
        )
        object.__setattr__(
            self,
            "wall_clock_ms",
            _validate_finite_float(self.wall_clock_ms, "wall_clock_ms", min_val=0.0),
        )
        object.__setattr__(
            self,
            "latency_samples_ms",
            tuple(
                _validate_finite_float(s, f"latency_samples_ms[{i}]", min_val=0.0)
                for i, s in enumerate(self.latency_samples_ms)
            ),
        )
        object.__setattr__(
            self,
            "total_cost_usd",
            _validate_finite_float(self.total_cost_usd, "total_cost_usd", min_val=0.0),
        )
        if not isinstance(self.jev_attribution, HostedJevCallSummary):
            raise TypeError(
                f"jev_attribution must be HostedJevCallSummary, got {type(self.jev_attribution).__name__}"
            )
        object.__setattr__(self, "recorded_utc", str(self.recorded_utc))
        object.__setattr__(self, "metadata", dict(self.metadata) if self.metadata is not None else {})

    @property
    def cost_per_seat_usd(self) -> float:
        """Total attributed USD cost divided by seat count."""
        return float(self.total_cost_usd / self.seat_count)

    def to_harness_result(self) -> dict[str, Any]:
        """Adapt this tier result into the mapping expected by ``run_multi_seat_scaling_harness``."""
        return {
            "latency_samples_ms": list(self.latency_samples_ms),
            "wall_clock_ms": self.wall_clock_ms,
            "total_cost_usd": self.total_cost_usd,
            "cache_hits": self.cache_hits,
            "cache_misses": self.cache_misses,
            "verification_tier": self.verification_tier,
            "metadata": {
                "perception_fusion_accuracy": self.perception_fusion_accuracy,
                "cross_agent_reuse_hits": self.cross_agent_reuse_hits,
                "cache_hit_ratio": self.cache_hit_ratio,
                "stale_evictions": self.stale_evictions,
                "dedup_cached_hits": self.dedup_cached_hits,
                "dedup_avoided_calls": self.dedup_avoided_calls,
                "jev_attribution": self.jev_attribution.to_dict(),
            },
        }

    def to_dict(self) -> dict[str, Any]:
        """Serialize this tier result to a JSON-friendly dictionary."""
        return {
            "seat_count": self.seat_count,
            "verification_tier": self.verification_tier,
            "tiles_per_round": self.tiles_per_round,
            "total_lookups": self.total_lookups,
            "cache_hits": self.cache_hits,
            "cache_misses": self.cache_misses,
            "cross_agent_reuse_hits": self.cross_agent_reuse_hits,
            "cache_hit_ratio": self.cache_hit_ratio,
            "perception_fusion_accuracy": self.perception_fusion_accuracy,
            "stale_evictions": self.stale_evictions,
            "dedup_cached_hits": self.dedup_cached_hits,
            "dedup_avoided_calls": self.dedup_avoided_calls,
            "wall_clock_ms": self.wall_clock_ms,
            "latency_samples_ms": list(self.latency_samples_ms),
            "total_cost_usd": self.total_cost_usd,
            "cost_per_seat_usd": self.cost_per_seat_usd,
            "jev_attribution": self.jev_attribution.to_dict(),
            "recorded_utc": self.recorded_utc,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> WorldFabricTierResult:
        """Deserialize and validate a tier result from a mapping."""
        if not isinstance(data, Mapping):
            raise TypeError(f"WorldFabricTierResult data must be a mapping, got {type(data).__name__}")
        raw_jev = data["jev_attribution"]
        jev = (
            raw_jev
            if isinstance(raw_jev, HostedJevCallSummary)
            else HostedJevCallSummary.from_dict(raw_jev)
        )
        raw_samples = data.get("latency_samples_ms", ())
        if isinstance(raw_samples, (str, bytes)) or not isinstance(raw_samples, Sequence):
            raise TypeError("latency_samples_ms must be a sequence")
        raw_meta = data.get("metadata", {})
        if not isinstance(raw_meta, Mapping):
            raise TypeError("metadata must be a mapping")
        return cls(
            seat_count=data["seat_count"],
            verification_tier=str(data["verification_tier"]),
            tiles_per_round=data["tiles_per_round"],
            total_lookups=data["total_lookups"],
            cache_hits=data["cache_hits"],
            cache_misses=data["cache_misses"],
            cross_agent_reuse_hits=data["cross_agent_reuse_hits"],
            cache_hit_ratio=data["cache_hit_ratio"],
            perception_fusion_accuracy=data["perception_fusion_accuracy"],
            stale_evictions=data["stale_evictions"],
            dedup_cached_hits=data["dedup_cached_hits"],
            dedup_avoided_calls=data["dedup_avoided_calls"],
            wall_clock_ms=data["wall_clock_ms"],
            latency_samples_ms=tuple(float(s) for s in raw_samples),
            total_cost_usd=data["total_cost_usd"],
            jev_attribution=jev,
            recorded_utc=str(data.get("recorded_utc", "")),
            metadata=dict(raw_meta),
        )


@dataclass(frozen=True)
class WorldFabricE2EBenchmarkReport:
    """Deterministic multi-seat World-State Fabric E2E benchmark report."""

    schema_version: str
    benchmark_id: str
    verification_tier: str
    seat_tiers: tuple[int, ...]
    tiers: tuple[WorldFabricTierResult, ...]
    hit_rate_monotone_non_decreasing: bool
    cost_per_seat_non_increasing: bool
    all_fusion_accurate: bool
    recorded_utc: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize this benchmark report to a JSON-friendly dictionary."""
        return {
            "schema_version": self.schema_version,
            "benchmark_id": self.benchmark_id,
            "verification_tier": self.verification_tier,
            "seat_tiers": list(self.seat_tiers),
            "tiers": [t.to_dict() for t in self.tiers],
            "hit_rate_monotone_non_decreasing": self.hit_rate_monotone_non_decreasing,
            "cost_per_seat_non_increasing": self.cost_per_seat_non_increasing,
            "all_fusion_accurate": self.all_fusion_accurate,
            "recorded_utc": self.recorded_utc,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> WorldFabricE2EBenchmarkReport:
        """Deserialize and validate a benchmark report from a mapping."""
        if not isinstance(data, Mapping):
            raise TypeError(
                f"WorldFabricE2EBenchmarkReport data must be a mapping, got {type(data).__name__}"
            )
        raw_tiers = data.get("tiers", ())
        if isinstance(raw_tiers, (str, bytes)) or not isinstance(raw_tiers, Sequence):
            raise TypeError("tiers must be a sequence")
        raw_seat_tiers = data.get("seat_tiers", ())
        if isinstance(raw_seat_tiers, (str, bytes)) or not isinstance(raw_seat_tiers, Sequence):
            raise TypeError("seat_tiers must be a sequence")
        raw_meta = data.get("metadata", {})
        if not isinstance(raw_meta, Mapping):
            raise TypeError("metadata must be a mapping")
        return cls(
            schema_version=str(data.get("schema_version", SCHEMA_VERSION)),
            benchmark_id=str(data["benchmark_id"]),
            verification_tier=str(data["verification_tier"]),
            seat_tiers=tuple(int(s) for s in raw_seat_tiers),
            tiers=tuple(
                t if isinstance(t, WorldFabricTierResult) else WorldFabricTierResult.from_dict(t)
                for t in raw_tiers
            ),
            hit_rate_monotone_non_decreasing=bool(data["hit_rate_monotone_non_decreasing"]),
            cost_per_seat_non_increasing=bool(data["cost_per_seat_non_increasing"]),
            all_fusion_accurate=bool(data["all_fusion_accurate"]),
            recorded_utc=str(data.get("recorded_utc", "")),
            metadata=dict(raw_meta),
        )


def run_world_fabric_e2e_tier(
    seat_count: int,
    *,
    tiles_per_round: int = DEFAULT_TILES_PER_ROUND,
    verification_tier: str = "unit_verified",
    hosted_jev_latency_ms: float = DEFAULT_HOSTED_JEV_LATENCY_MS,
    hosted_jev_cost_usd: float = DEFAULT_HOSTED_JEV_COST_USD,
    surface_id: str = "world-fabric-surface-0",
    metadata: Mapping[str, Any] | None = None,
) -> WorldFabricTierResult:
    """Run one deterministic multi-seat World-State Fabric E2E tier.

    Uses real ``SharedGroundingCache``, ``FreshnessPolicy``, and
    ``PerceptualDedupBroker`` instances with a deterministic monotonic clock.
    Every cold/miss grounding call is honestly attributed to hosted
    ``jev-1.16.0`` with non-zero cost USD and latency ms.
    """
    seats = _validate_positive_int(seat_count, "seat_count")
    tile_count = _validate_positive_int(tiles_per_round, "tiles_per_round")
    if verification_tier not in VALID_VERIFICATION_TIERS:
        raise ValueError(
            f"verification_tier must be one of {sorted(VALID_VERIFICATION_TIERS)}, "
            f"got {verification_tier!r}"
        )
    jev_lat_ms = _validate_positive_float(hosted_jev_latency_ms, "hosted_jev_latency_ms")
    jev_cost_usd = _validate_positive_float(hosted_jev_cost_usd, "hosted_jev_cost_usd")

    t0 = time.perf_counter()
    clock_now = [100.0]

    def _clock() -> float:
        return clock_now[0]

    policy = FreshnessPolicy()
    cache = SharedGroundingCache(
        tile_size=64,
        policy=policy,
        cold_baseline_latency_ms=jev_lat_ms,
        cold_baseline_cost_usd=jev_cost_usd,
        clock=_clock,
    )
    dedup = PerceptualDedupBroker(
        default_ttl_s=10.0,
        estimated_call_latency_ms=jev_lat_ms,
        estimated_call_cost_usd=jev_cost_usd,
        jev_model=HOSTED_JEV_MODEL,
        clock=_clock,
    )

    correct_fusions = 0
    total_lookups = 0
    cache_hits = 0
    cache_misses = 0
    cross_agent_reuse_hits = 0
    hosted_calls = 0
    hosted_request_ids: list[str] = []
    latency_samples_ms: list[float] = []

    expected_boxes: dict[str, tuple[int, int, int, int]] = {
        f"tile-{idx}": (idx * 64, 0, 64, 64) for idx in range(tile_count)
    }

    for seat_idx in range(seats):
        agent_id = f"seat-{seat_idx}"
        seat_latency_ms = 0.0
        for tile_idx in range(tile_count):
            box_id = f"tile-{tile_idx}"
            expected_bbox = expected_boxes[box_id]
            digest = FrameTileDigest(
                surface_id=surface_id,
                tile_key=box_id,
                content_hash=_tile_digest_hex(surface_id, box_id, epoch=1),
                seat_id=agent_id,
                rect=expected_bbox,
                timestamp=clock_now[0],
            )
            total_lookups += 1

            lookup = cache.get(
                surface_id,
                box_id,
                agent_id=agent_id,
                signals=FreshnessSignals(pixel_delta_magnitude=0.0, elapsed_seconds=0.0),
                now_ts=clock_now[0],
            )
            if lookup.hit and lookup.entry is not None:
                cache_hits += 1
                if lookup.cross_agent_reuse:
                    cross_agent_reuse_hits += 1
                dedup.resolve(digest, lambda b=expected_bbox: b)
                if lookup.entry.bbox == expected_bbox:
                    correct_fusions += 1
                seat_latency_ms += lookup.latency_ms
            else:
                cache_misses += 1
                hosted_calls += 1
                req_id = f"jev-{seats}-{seat_idx}-{tile_idx}"
                hosted_request_ids.append(req_id)

                def _compute_hosted(b: tuple[int, int, int, int] = expected_bbox) -> tuple[int, int, int, int]:
                    return b

                resolved = dedup.resolve(digest, _compute_hosted)
                cache.put(
                    surface_id,
                    box_id,
                    resolved.value,
                    agent_id=agent_id,
                    source="jev",
                    label=box_id,
                    confidence=0.98,
                    metadata={"hosted_request_id": req_id, "model": HOSTED_JEV_MODEL},
                    now_ts=clock_now[0],
                )
                if resolved.value == expected_bbox:
                    correct_fusions += 1
                seat_latency_ms += jev_lat_ms
        latency_samples_ms.append(seat_latency_ms)

    # Probe freshness decay eviction on a dedicated stale box so decay behavior is verified.
    stale_box_id = "stale-probe-tile"
    cache.put(
        surface_id,
        stale_box_id,
        (0, 128, 64, 64),
        agent_id="seat-0",
        source="jev",
        label=stale_box_id,
        confidence=0.9,
        now_ts=clock_now[0],
    )
    stale_probe = cache.get(
        surface_id,
        stale_box_id,
        agent_id="seat-0",
        signals=FreshnessSignals(pixel_delta_magnitude=1.0, focus_transitions=5, elapsed_seconds=3600.0),
        now_ts=clock_now[0] + 3600.0,
    )
    stale_evictions = 1 if stale_probe.decision == DECISION_EVICT_STALE else 0

    dedup_snap = dedup.snapshot()
    total_hosted_cost_usd = float(hosted_calls * jev_cost_usd)
    total_hosted_latency_ms = float(hosted_calls * jev_lat_ms)
    avoided_calls = cache_hits
    avoided_cost_usd = float(avoided_calls * jev_cost_usd)

    jev_attr = HostedJevAttribution(
        model=HOSTED_JEV_MODEL,
        execution_mode="hosted",
        billed_calls=hosted_calls,
        attributed_cost_usd=total_hosted_cost_usd,
        request_ids=tuple(hosted_request_ids),
        is_local_only=False,
    )
    validate_jev_attribution(jev_attr, vision_calls_executed=hosted_calls)

    jev_summary = HostedJevCallSummary(
        model=HOSTED_JEV_MODEL,
        execution_mode="hosted",
        is_local_only=False,
        hosted_calls=hosted_calls,
        cache_served_hits=cache_hits,
        per_call_latency_ms=jev_lat_ms,
        per_call_cost_usd=jev_cost_usd,
        total_hosted_latency_ms=total_hosted_latency_ms,
        total_hosted_cost_usd=total_hosted_cost_usd,
        avoided_hosted_calls=avoided_calls,
        avoided_hosted_cost_usd=avoided_cost_usd,
        request_ids=tuple(hosted_request_ids),
    )

    wall_clock_ms = (time.perf_counter() - t0) * 1000.0
    cache_hit_ratio = float(cache_hits / total_lookups) if total_lookups > 0 else 0.0
    fusion_accuracy = float(correct_fusions / total_lookups) if total_lookups > 0 else 0.0

    return WorldFabricTierResult(
        seat_count=seats,
        verification_tier=verification_tier,
        tiles_per_round=tile_count,
        total_lookups=total_lookups,
        cache_hits=cache_hits,
        cache_misses=cache_misses,
        cross_agent_reuse_hits=cross_agent_reuse_hits,
        cache_hit_ratio=cache_hit_ratio,
        perception_fusion_accuracy=fusion_accuracy,
        stale_evictions=stale_evictions,
        dedup_cached_hits=dedup_snap.cached_hits,
        dedup_avoided_calls=dedup_snap.avoided_hosted_jev_calls,
        wall_clock_ms=wall_clock_ms,
        latency_samples_ms=tuple(latency_samples_ms),
        total_cost_usd=total_hosted_cost_usd,
        jev_attribution=jev_summary,
        recorded_utc=_utc_now_iso(),
        metadata=dict(metadata) if metadata is not None else {},
    )


def run_world_fabric_e2e_benchmark(
    seat_tiers: Sequence[int] = DEFAULT_SEAT_TIERS,
    *,
    tiles_per_round: int = DEFAULT_TILES_PER_ROUND,
    verification_tier: str = "unit_verified",
    hosted_jev_latency_ms: float = DEFAULT_HOSTED_JEV_LATENCY_MS,
    hosted_jev_cost_usd: float = DEFAULT_HOSTED_JEV_COST_USD,
    benchmark_id: str = "world_fabric_e2e_benchmark",
    metadata: Mapping[str, Any] | None = None,
) -> WorldFabricE2EBenchmarkReport:
    """Run the deterministic multi-seat World-State Fabric E2E benchmark across tiers."""
    if not isinstance(benchmark_id, str) or not benchmark_id.strip():
        raise ValueError("benchmark_id must be a non-empty string")
    ordered_seats = tuple(sorted(_validate_positive_int(s, "seat_count") for s in seat_tiers))
    if not ordered_seats:
        raise ValueError("seat_tiers must contain at least one positive seat count")

    tier_results = tuple(
        run_world_fabric_e2e_tier(
            seats,
            tiles_per_round=tiles_per_round,
            verification_tier=verification_tier,
            hosted_jev_latency_ms=hosted_jev_latency_ms,
            hosted_jev_cost_usd=hosted_jev_cost_usd,
            surface_id=f"world-fabric-surface-{seats}",
        )
        for seats in ordered_seats
    )

    hit_rate_monotone = all(
        tier_results[i].cache_hit_ratio <= tier_results[i + 1].cache_hit_ratio
        for i in range(len(tier_results) - 1)
    )
    cost_non_increasing = all(
        tier_results[i].cost_per_seat_usd >= tier_results[i + 1].cost_per_seat_usd
        for i in range(len(tier_results) - 1)
    )
    all_fusion_accurate = all(r.perception_fusion_accuracy == 1.0 for r in tier_results)

    return WorldFabricE2EBenchmarkReport(
        schema_version=SCHEMA_VERSION,
        benchmark_id=benchmark_id,
        verification_tier=verification_tier,
        seat_tiers=ordered_seats,
        tiers=tier_results,
        hit_rate_monotone_non_decreasing=hit_rate_monotone,
        cost_per_seat_non_increasing=cost_non_increasing,
        all_fusion_accurate=all_fusion_accurate,
        recorded_utc=_utc_now_iso(),
        metadata=dict(metadata) if metadata is not None else {},
    )


__all__ = [
    "DEFAULT_HOSTED_JEV_COST_USD",
    "DEFAULT_HOSTED_JEV_LATENCY_MS",
    "DEFAULT_SEAT_TIERS",
    "DEFAULT_TILES_PER_ROUND",
    "HOSTED_JEV_MODEL",
    "SCHEMA_VERSION",
    "HostedJevCallSummary",
    "WorldFabricE2EBenchmarkReport",
    "WorldFabricTierResult",
    "run_world_fabric_e2e_benchmark",
    "run_world_fabric_e2e_tier",
]
