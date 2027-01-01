"""Multi-agent World-Fabric read-share telemetry ledger and coherency witness.

Pure Python 3.10+ stdlib implementation with ``threading.RLock`` synchronization.
Tracks cache hits/misses, cross-agent reuse, empirical single-agent baseline
lift, concurrency-level scaling curves, stale-read coherency faults, and
SHA-256-sealed witness receipts.
"""

from __future__ import annotations

import dataclasses
import hashlib
import hmac
import json
import math
import threading
from typing import Any

from fractalpus.world_fabric.native_read_share_metrics_bridge import (
    score_ledger_summary as _score_read_share_metrics,
)
from fractalpus.world_fabric.native_share_hit_bridge import score_ledger_summary
from fractalpus.world_fabric.perceptual_dedup_broker import (
    BrokerSavingsSnapshot,
    PerceptualDedupBroker,
)

_WITNESS_SCHEMA_VERSION = "1.0"


def _validate_non_negative_float(name: str, value: Any) -> float:
    """Validate that ``value`` is a finite, non-negative, non-boolean number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(
            f"{name} must be a finite non-negative number, got {type(value).__name__}"
        )
    result = float(value)
    if not math.isfinite(result) or result < 0.0:
        raise ValueError(f"{name} must be a finite non-negative number, got {value!r}")
    return result


def _validate_non_negative_int(name: str, value: Any) -> int:
    """Validate that ``value`` is a non-negative, non-boolean integer."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be a non-negative int, got {type(value).__name__}")
    if value < 0:
        raise ValueError(f"{name} must be a non-negative int, got {value!r}")
    return value


def _validate_positive_int(name: str, value: Any) -> int:
    """Validate that ``value`` is a strictly positive, non-boolean integer."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be a positive int, got {type(value).__name__}")
    if value <= 0:
        raise ValueError(f"{name} must be a positive int, got {value!r}")
    return value


def _safe_add_finite(name: str, current: float, delta: float) -> float:
    """Add ``delta`` to ``current`` and raise ``ValueError`` on non-finite overflow."""
    total = current + delta
    if not math.isfinite(total):
        raise ValueError(f"{name} overflowed to non-finite value: {total!r}")
    return total


def _clamp_ratio(value: float, low: float = 0.0, high: float = 1.0) -> float:
    """Clamp a ratio to ``[low, high]``, returning ``0.0`` if non-finite."""
    if not math.isfinite(value):
        return 0.0
    if value < low:
        return low
    if value > high:
        return high
    return value


def _compute_witness_sha256(payload: dict[str, Any]) -> str:
    """Compute canonical SHA-256 hex digest over a JSON-serializable payload."""
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def verify_witness_receipt(receipt: dict[str, Any]) -> bool:
    """Verify the SHA-256 integrity seal of a witness receipt."""
    if not isinstance(receipt, dict):
        return False
    recorded_sha = receipt.get("witness_sha256")
    if not isinstance(recorded_sha, str) or not recorded_sha:
        return False
    payload_without_sha = {k: v for k, v in receipt.items() if k != "witness_sha256"}
    try:
        expected_sha = _compute_witness_sha256(payload_without_sha)
    except (TypeError, ValueError):
        return False
    return hmac.compare_digest(recorded_sha, expected_sha)


@dataclasses.dataclass(frozen=True)
class LookupReceipt:
    """Immutable telemetry receipt emitted for each recorded cache lookup."""

    sequence: int
    agent_id: str
    cache_key: str
    hit: bool
    write_back: bool
    stale_read_fault: bool
    cross_agent_reuse: bool
    populator_agent_id: str | None
    latency_ms: float
    cost_usd: float
    cold_baseline_latency_ms: float
    cold_baseline_cost_usd: float
    entry_version: int | None
    current_version: int | None
    bytes_served: int = 0
    cold_baseline_bytes: int = 0

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return dataclasses.asdict(self)


@dataclasses.dataclass(frozen=True)
class ScalingSummary:
    """Aggregated read-share scaling and coherency summary across agents."""

    total_lookups: int
    hits: int
    misses: int
    write_backs: int
    stale_read_faults: int
    cross_agent_reuse_hits: int
    active_agents: int
    unique_keys: int
    per_agent_counts: dict[str, dict[str, int]]
    hit_rate_n: float
    hit_rate_1: float
    read_share_lift: float
    cross_agent_reuse_ratio: float
    latency_reduction_pct: float
    cost_reduction_pct: float
    coherency_fault_rate: float
    coherency_verified: bool
    hit_rate_by_agent_count: dict[int, float]
    plain_english_summary: str
    verification_level: str = "unit_verified"
    bytes_served_from_cache: int = 0
    cold_baseline_bytes: int = 0
    bytes_saved: int = 0

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return dataclasses.asdict(self)

    def to_witness_receipt(self) -> dict[str, Any]:
        """Build a deterministic SHA-256-sealed witness receipt dictionary."""
        payload: dict[str, Any] = {
            "schema_version": _WITNESS_SCHEMA_VERSION,
            "verification_level": self.verification_level,
            "coherency_verified": self.coherency_verified,
            "raw_counters": {
                "total_lookups": self.total_lookups,
                "hits": self.hits,
                "misses": self.misses,
                "write_backs": self.write_backs,
                "stale_read_faults": self.stale_read_faults,
                "cross_agent_reuse_hits": self.cross_agent_reuse_hits,
                "active_agents": self.active_agents,
                "unique_keys": self.unique_keys,
                "per_agent_counts": self.per_agent_counts,
                "bytes_served_from_cache": self.bytes_served_from_cache,
                "cold_baseline_bytes": self.cold_baseline_bytes,
                "bytes_saved": self.bytes_saved,
            },
            "metrics": {
                "hit_rate_n": self.hit_rate_n,
                "hit_rate_1": self.hit_rate_1,
                "read_share_lift": self.read_share_lift,
                "cross_agent_reuse_ratio": self.cross_agent_reuse_ratio,
                "latency_reduction_pct": self.latency_reduction_pct,
                "cost_reduction_pct": self.cost_reduction_pct,
                "coherency_fault_rate": self.coherency_fault_rate,
                "hit_rate_by_agent_count": {
                    str(k): v for k, v in sorted(self.hit_rate_by_agent_count.items())
                },
            },
            "plain_english_summary": self.plain_english_summary,
        }
        payload["witness_sha256"] = _compute_witness_sha256(payload)
        return payload


class ReadShareLedger:
    """Thread-safe ledger tracking multi-agent cache read-share telemetry."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._sequence = 0
        self._total_lookups = 0
        self._hits = 0
        self._misses = 0
        self._write_backs = 0
        self._stale_read_faults = 0
        self._cross_agent_reuse_hits = 0
        self._solo_hits = 0
        self._total_latency_ms = 0.0
        self._total_cost_usd = 0.0
        self._total_cold_latency_ms = 0.0
        self._total_cold_cost_usd = 0.0
        self._total_bytes_served = 0
        self._total_bytes_served_from_cache = 0
        self._total_cold_baseline_bytes = 0
        self._key_populators: dict[str, str] = {}
        self._active_agents_order: list[str] = []
        self._active_agents_set: set[str] = set()
        self._seen_keys_by_agent: dict[str, set[str]] = {}
        self._per_agent_counts: dict[str, dict[str, int]] = {}
        self._hit_rate_by_agent_count: dict[int, float] = {}
        self._invalidation_reasons: dict[str, int] = {}

    def record_invalidation(self, cache_key: str, *, reason: str = "dirty_tile") -> None:
        """Record an explicit cache invalidation event and clear key populator attribution."""
        if not isinstance(cache_key, str) or not cache_key.strip():
            raise ValueError("cache_key must be a non-empty string")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("reason must be a non-empty string")
        normalized_reason = reason.strip()
        with self._lock:
            self._key_populators.pop(cache_key, None)
            self._invalidation_reasons[normalized_reason] = (
                self._invalidation_reasons.get(normalized_reason, 0) + 1
            )

    def snapshot_invalidation_counts(self) -> dict[str, int]:
        """Return a thread-safe copy of recorded invalidation reason counts."""
        with self._lock:
            return dict(self._invalidation_reasons)

    def record_lookup(
        self,
        agent_id: str,
        cache_key: str,
        *,
        hit: bool,
        latency_ms: float,
        cost_usd: float = 0.0,
        cold_baseline_latency_ms: float = 0.0,
        cold_baseline_cost_usd: float = 0.0,
        entry_version: int | None = None,
        current_version: int | None = None,
        write_back: bool = False,
        bytes_served: int = 0,
        cold_baseline_bytes: int = 0,
        invalidation_reason: str | None = None,
    ) -> LookupReceipt:
        """Record a single cache lookup and return its immutable receipt."""
        if not isinstance(agent_id, str) or not agent_id.strip():
            raise ValueError("agent_id must be a non-empty string")
        if not isinstance(cache_key, str) or not cache_key.strip():
            raise ValueError("cache_key must be a non-empty string")

        lat = _validate_non_negative_float("latency_ms", latency_ms)
        cost = _validate_non_negative_float("cost_usd", cost_usd)
        cold_lat = _validate_non_negative_float(
            "cold_baseline_latency_ms", cold_baseline_latency_ms
        )
        cold_cost = _validate_non_negative_float(
            "cold_baseline_cost_usd", cold_baseline_cost_usd
        )
        b_served = _validate_non_negative_int("bytes_served", bytes_served)
        b_cold = _validate_non_negative_int("cold_baseline_bytes", cold_baseline_bytes)
        if entry_version is not None:
            entry_version = _validate_non_negative_int("entry_version", entry_version)
        if current_version is not None:
            current_version = _validate_non_negative_int("current_version", current_version)
        if (
            entry_version is not None
            and current_version is not None
            and entry_version > current_version
        ):
            raise ValueError(
                f"epoch version drift detected: entry_version ({entry_version}) "
                f"> current_version ({current_version})"
            )

        with self._lock:
            new_total_latency_ms = _safe_add_finite(
                "total_latency_ms", self._total_latency_ms, lat
            )
            new_total_cost_usd = _safe_add_finite(
                "total_cost_usd", self._total_cost_usd, cost
            )
            new_total_cold_latency_ms = _safe_add_finite(
                "total_cold_latency_ms", self._total_cold_latency_ms, cold_lat
            )
            new_total_cold_cost_usd = _safe_add_finite(
                "total_cold_cost_usd", self._total_cold_cost_usd, cold_cost
            )

            self._sequence += 1
            seq = self._sequence
            self._total_lookups += 1

            is_hit = bool(hit)
            is_write_back = bool(write_back)

            self._total_latency_ms = new_total_latency_ms
            self._total_cost_usd = new_total_cost_usd
            self._total_cold_latency_ms = new_total_cold_latency_ms
            self._total_cold_cost_usd = new_total_cold_cost_usd
            self._total_bytes_served += b_served
            self._total_cold_baseline_bytes += b_cold

            if agent_id not in self._active_agents_set:
                self._active_agents_set.add(agent_id)
                self._active_agents_order.append(agent_id)
                self._seen_keys_by_agent[agent_id] = set()
                self._per_agent_counts[agent_id] = {
                    "lookups": 0,
                    "hits": 0,
                    "misses": 0,
                    "write_backs": 0,
                    "stale_read_faults": 0,
                    "cross_agent_reuse_hits": 0,
                }

            agent_counts = self._per_agent_counts[agent_id]
            agent_counts["lookups"] += 1

            stale_read_fault = (
                is_hit
                and entry_version is not None
                and current_version is not None
                and entry_version < current_version
            )

            populator_before = self._key_populators.get(cache_key)
            cross_agent_reuse = False

            if is_hit:
                self._hits += 1
                agent_counts["hits"] += 1
                if stale_read_fault:
                    self._stale_read_faults += 1
                    agent_counts["stale_read_faults"] += 1
                else:
                    self._total_bytes_served_from_cache += b_served
                    if populator_before is not None and populator_before != agent_id:
                        cross_agent_reuse = True
                        self._cross_agent_reuse_hits += 1
                        agent_counts["cross_agent_reuse_hits"] += 1
            else:
                self._misses += 1
                agent_counts["misses"] += 1

            if invalidation_reason is not None and invalidation_reason.strip():
                normalized_reason = invalidation_reason.strip()
                self._invalidation_reasons[normalized_reason] = (
                    self._invalidation_reasons.get(normalized_reason, 0) + 1
                )

            if is_write_back:
                self._write_backs += 1
                agent_counts["write_backs"] += 1
                self._key_populators[cache_key] = agent_id
            elif not is_hit and cache_key not in self._key_populators:
                self._key_populators[cache_key] = agent_id

            seen_keys = self._seen_keys_by_agent[agent_id]
            if cache_key in seen_keys and is_hit and not stale_read_fault:
                self._solo_hits += 1
            seen_keys.add(cache_key)

            valid_hits = self._hits - self._stale_read_faults
            cumulative_hit_rate = valid_hits / self._total_lookups
            agent_count = len(self._active_agents_order)
            self._hit_rate_by_agent_count[agent_count] = cumulative_hit_rate

            return LookupReceipt(
                sequence=seq,
                agent_id=agent_id,
                cache_key=cache_key,
                hit=is_hit,
                write_back=is_write_back,
                stale_read_fault=stale_read_fault,
                cross_agent_reuse=cross_agent_reuse,
                populator_agent_id=self._key_populators.get(cache_key),
                latency_ms=lat,
                cost_usd=cost,
                cold_baseline_latency_ms=cold_lat,
                cold_baseline_cost_usd=cold_cost,
                entry_version=entry_version,
                current_version=current_version,
                bytes_served=b_served,
                cold_baseline_bytes=b_cold,
            )

    def summarize_scaling(
        self,
        *,
        verification_level: str = "unit_verified",
    ) -> ScalingSummary:
        """Compute the current read-share scaling and coherency summary."""
        with self._lock:
            total = self._total_lookups
            hits = self._hits
            stale = self._stale_read_faults

            summary_payload = {
                "total_lookups": total,
                "hits": hits,
                "stale_read_faults": stale,
                "cross_agent_reuse_hits": self._cross_agent_reuse_hits,
                "solo_hits": self._solo_hits,
                "active_agents": len(self._active_agents_order),
                "unique_keys": len(self._key_populators),
                "total_latency_ms": self._total_latency_ms,
                "total_cold_latency_ms": self._total_cold_latency_ms,
                "total_cost_usd": self._total_cost_usd,
                "total_cold_cost_usd": self._total_cold_cost_usd,
                "bytes_served": self._total_bytes_served,
                "cold_baseline_bytes": self._total_cold_baseline_bytes,
            }
            scored = _score_read_share_metrics(summary_payload)
            if not isinstance(scored, dict) or scored.get("ok") is not True:
                scored = score_ledger_summary(summary_payload)
            hit_rate_n = _clamp_ratio(float(scored["hit_rate_n"]))
            hit_rate_1 = _clamp_ratio(float(scored["hit_rate_1"]))
            read_share_lift = _clamp_ratio(float(scored["read_share_lift"]), low=-1.0, high=1.0)
            cross_agent_reuse_ratio = _clamp_ratio(float(scored["cross_agent_reuse_ratio"]))
            latency_reduction_pct = float(scored["latency_reduction_pct"])
            cost_reduction_pct = float(scored["cost_reduction_pct"])
            coherency_fault_rate = _clamp_ratio(float(scored["coherency_fault_rate"]))
            coherency_verified = bool(scored["coherency_verified"])

            active_agents = len(self._active_agents_order)
            unique_keys = len(self._key_populators)
            per_agent_snapshot = {
                aid: dict(counts) for aid, counts in self._per_agent_counts.items()
            }
            curve_snapshot = dict(sorted(self._hit_rate_by_agent_count.items()))

            coherency_text = (
                "coherency verified (0 stale reads)"
                if coherency_verified
                else f"coherency faulted ({stale} stale read(s), rate={coherency_fault_rate:.4f})"
            )
            plain_english = (
                f"Across {active_agents} active agent(s) and {total} lookup(s) on "
                f"{unique_keys} key(s): valid hit rate={hit_rate_n:.4f} vs solo "
                f"baseline={hit_rate_1:.4f} (lift={read_share_lift:+.4f}), "
                f"cross-agent reuse ratio={cross_agent_reuse_ratio:.4f}, "
                f"latency reduction={latency_reduction_pct:.2f}%, "
                f"cost reduction={cost_reduction_pct:.2f}%; {coherency_text}."
            )

            return ScalingSummary(
                total_lookups=total,
                hits=hits,
                misses=self._misses,
                write_backs=self._write_backs,
                stale_read_faults=stale,
                cross_agent_reuse_hits=self._cross_agent_reuse_hits,
                active_agents=active_agents,
                unique_keys=unique_keys,
                per_agent_counts=per_agent_snapshot,
                hit_rate_n=hit_rate_n,
                hit_rate_1=hit_rate_1,
                read_share_lift=read_share_lift,
                cross_agent_reuse_ratio=cross_agent_reuse_ratio,
                latency_reduction_pct=latency_reduction_pct,
                cost_reduction_pct=cost_reduction_pct,
                coherency_fault_rate=coherency_fault_rate,
                coherency_verified=coherency_verified,
                hit_rate_by_agent_count=curve_snapshot,
                plain_english_summary=plain_english,
                verification_level=verification_level,
                bytes_served_from_cache=self._total_bytes_served_from_cache,
                cold_baseline_bytes=self._total_cold_baseline_bytes,
                bytes_saved=max(
                    0, self._total_cold_baseline_bytes - self._total_bytes_served
                ),
            )

    def to_witness_receipt(
        self,
        *,
        verification_level: str = "unit_verified",
    ) -> dict[str, Any]:
        """Return a SHA-256-sealed witness receipt for the current ledger state."""
        return self.summarize_scaling(verification_level=verification_level).to_witness_receipt()


def emit_scaling_tier_receipts(
    tiers: dict[int, ReadShareLedger],
    *,
    verification_level: str = "unit_verified",
) -> dict[str, Any]:
    """Emit a SHA-256-sealed bundle of witness receipts across scaling seat tiers."""
    if not isinstance(tiers, dict):
        raise TypeError(f"tiers must be a dict, got {type(tiers).__name__}")
    if not tiers:
        raise ValueError("tiers must be a non-empty dict mapping seat counts to ReadShareLedger")
    if not isinstance(verification_level, str) or not verification_level.strip():
        raise ValueError("verification_level must be a non-empty string")

    validated_tiers: list[tuple[int, ReadShareLedger]] = []
    for seat_count, ledger in tiers.items():
        seats = _validate_positive_int("seat_count", seat_count)
        if not isinstance(ledger, ReadShareLedger):
            raise TypeError(
                f"tiers[{seats}] must be a ReadShareLedger, got {type(ledger).__name__}"
            )
        validated_tiers.append((seats, ledger))

    validated_tiers.sort(key=lambda item: item[0])

    seat_counts: list[int] = []
    tier_receipts: dict[str, dict[str, Any]] = {}
    reuse_ratios: list[float] = []
    lifts: list[float] = []
    all_tiers_coherent = True

    for seats, ledger in validated_tiers:
        summary = ledger.summarize_scaling(verification_level=verification_level)
        seat_counts.append(seats)
        tier_receipts[str(seats)] = summary.to_witness_receipt()
        reuse_ratios.append(summary.cross_agent_reuse_ratio)
        lifts.append(summary.read_share_lift)
        if not summary.coherency_verified:
            all_tiers_coherent = False

    monotonic_reuse = all(
        reuse_ratios[i] <= reuse_ratios[i + 1] for i in range(len(reuse_ratios) - 1)
    )
    superlinear_lift = lifts[-1] > lifts[0]

    payload: dict[str, Any] = {
        "schema_version": _WITNESS_SCHEMA_VERSION,
        "verification_level": verification_level,
        "seat_counts": seat_counts,
        "tiers": tier_receipts,
        "monotonic_reuse": monotonic_reuse,
        "superlinear_lift": superlinear_lift,
        "all_tiers_coherent": all_tiers_coherent,
    }
    payload["witness_sha256"] = _compute_witness_sha256(payload)
    return payload


def summarize_dedup_savings(
    broker: PerceptualDedupBroker,
    *,
    ledger: ReadShareLedger | None = None,
    verification_level: str = "unit_verified",
) -> dict[str, Any]:
    """Combine perceptual dedup savings with optional read-share ledger telemetry."""
    if not isinstance(broker, PerceptualDedupBroker):
        raise TypeError(
            f"broker must be a PerceptualDedupBroker, got {type(broker).__name__}"
        )
    if ledger is not None and not isinstance(ledger, ReadShareLedger):
        raise TypeError(
            f"ledger must be a ReadShareLedger or None, got {type(ledger).__name__}"
        )
    snapshot: BrokerSavingsSnapshot = broker.snapshot()
    payload: dict[str, Any] = {
        "schema_version": _WITNESS_SCHEMA_VERSION,
        "verification_level": verification_level,
        "jev_model": snapshot.jev_model,
        "avoided_hosted_jev_calls": snapshot.avoided_hosted_jev_calls,
        "dedup": snapshot.to_dict(),
    }
    if ledger is not None:
        payload["read_share"] = ledger.summarize_scaling(
            verification_level=verification_level
        ).to_dict()
    return payload


def build_scaling_telemetry_report(
    tiers: dict[int, Any],
    *,
    prefer_native: bool = True,
    verification_level: str = "unit_verified",
) -> dict[str, Any]:
    """Build a witness-verifiable multi-seat scaling telemetry report.

    Lazily delegates to ``fractalpus.world_fabric.scaling_telemetry_bridge``
    to avoid circular imports while keeping a single entrypoint on
    ``read_share_metrics``.
    """
    from fractalpus.world_fabric.scaling_telemetry_bridge import (
        ScalingTelemetryBridge,
    )

    bridge = ScalingTelemetryBridge(
        prefer_native=prefer_native,
        verification_level=verification_level,
    )
    return bridge.compare_tiers(tiers).to_dict()
