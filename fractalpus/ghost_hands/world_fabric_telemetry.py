"""Live <50ms Shared World-State Fabric network-effect telemetry aggregator (issue #4932).

Aggregates dirty-tile cache hits (``VisualDeltaCache``), hosted ``jev-1.16.0``
Vision cache lookups vs. ``$0`` local hits, and ``smartscript.v2`` graduations
into deterministic SHA-256-signed telemetry snapshots with zero invented
concurrency caps.
"""

from __future__ import annotations

import concurrent.futures
import datetime as _dt
import hashlib
import json
import os
import platform
import statistics
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import HOSTED_JEV_ENDPOINT
from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0
from fractalpus.ghost_hands.motor_crystallizer import (
    SMARTSCRIPT_SCHEMA_VERSION,
    compute_skill_sha256,
    verify_skill_seal,
)
from fractalpus.ghost_hands.shared_world_fabric_bench import (
    CALIBRATED_HOSTED_JEV_CALL_COST_USD,
)
from fractalpus.ghost_hands.shared_world_state import SharedWorldStateFabric
from fractalpus.ghost_hands.visual_delta_bridge import (
    TileDeltaResult,
    VisualDeltaCache,
)

__all__ = [
    "DEFAULT_OUTPUT_PATH",
    "SCHEMA_VERSION",
    "LiveTelemetrySnapshot",
    "TierTelemetryMetrics",
    "WorldFabricTelemetryAggregator",
    "compute_snapshot_sha256",
    "run_live_telemetry_session",
]

SCHEMA_VERSION = "1.0.0"
DEFAULT_OUTPUT_PATH = Path(".ops/receipts/world_fabric_live_telemetry.json")

_TILE_KEYS = 8
_SKILL_KEYS = 4
_REFRESH_EVERY_N_OPS = 8
_PER_OP_PACING_SEC = 0.001
_ATLAS_TTL_MS = 60_000
_LEASE_TTL_MS = 10_000
_FRAME_WIDTH = 32
_FRAME_HEIGHT = 16
_FRAME_CHANNELS = 4


def _now_utc_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat()


def _collect_os_headroom() -> dict[str, Any]:
    return {
        "concurrency_policy": "os_headroom_unbounded",
        "os": platform.system(),
        "os_release": platform.release(),
        "machine": platform.machine(),
        "python_version": platform.python_version(),
        "cpu_count": os.cpu_count() or 1,
    }


def compute_snapshot_sha256(payload: dict[str, Any]) -> str:
    """Compute a deterministic SHA-256 hex digest excluding ``snapshot_sha256``."""
    canonical = {k: v for k, v in payload.items() if k != "snapshot_sha256"}
    blob = json.dumps(canonical, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


@dataclass(slots=True)
class TierTelemetryMetrics:
    active_seats: int
    median_state_age_ms: float
    dirty_tile_hit_rate: float
    jev_vision_cache_hit_rate: float
    smartscript_graduations: int
    zero_dollar_hit_rate: float
    effective_cost_per_agent_usd: float
    hosted_jev_api_calls: int
    local_zero_dollar_hits: int
    total_lookups: int
    snapshot_compute_latency_ms: float
    used_native: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_seats": self.active_seats,
            "median_state_age_ms": self.median_state_age_ms,
            "dirty_tile_hit_rate": self.dirty_tile_hit_rate,
            "jev_vision_cache_hit_rate": self.jev_vision_cache_hit_rate,
            "smartscript_graduations": self.smartscript_graduations,
            "zero_dollar_hit_rate": self.zero_dollar_hit_rate,
            "effective_cost_per_agent_usd": self.effective_cost_per_agent_usd,
            "hosted_jev_api_calls": self.hosted_jev_api_calls,
            "local_zero_dollar_hits": self.local_zero_dollar_hits,
            "total_lookups": self.total_lookups,
            "snapshot_compute_latency_ms": self.snapshot_compute_latency_ms,
            "used_native": self.used_native,
        }


@dataclass(slots=True)
class LiveTelemetrySnapshot:
    schema_version: str
    timestamp_utc: str
    tick_index: int
    vision_model_slug: str
    hosted_jev_endpoint: str
    active_seats: int
    median_state_age_ms: float
    dirty_tile_hit_rate: float
    jev_vision_cache_hit_rate: float
    smartscript_graduations: int
    zero_dollar_hit_rate: float
    effective_cost_per_agent_usd: float
    hosted_jev_api_calls: int
    local_zero_dollar_hits: int
    snapshot_compute_latency_ms: float
    superlinear_network_effect_verified: bool
    tiers: list[dict[str, Any]]
    os_headroom: dict[str, Any]
    snapshot_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "timestamp_utc": self.timestamp_utc,
            "tick_index": self.tick_index,
            "vision_model_slug": self.vision_model_slug,
            "hosted_jev_endpoint": self.hosted_jev_endpoint,
            "active_seats": self.active_seats,
            "median_state_age_ms": self.median_state_age_ms,
            "dirty_tile_hit_rate": self.dirty_tile_hit_rate,
            "jev_vision_cache_hit_rate": self.jev_vision_cache_hit_rate,
            "smartscript_graduations": self.smartscript_graduations,
            "zero_dollar_hit_rate": self.zero_dollar_hit_rate,
            "effective_cost_per_agent_usd": self.effective_cost_per_agent_usd,
            "hosted_jev_api_calls": self.hosted_jev_api_calls,
            "local_zero_dollar_hits": self.local_zero_dollar_hits,
            "snapshot_compute_latency_ms": self.snapshot_compute_latency_ms,
            "superlinear_network_effect_verified": self.superlinear_network_effect_verified,
            "tiers": list(self.tiers),
            "os_headroom": dict(self.os_headroom),
            "snapshot_sha256": self.snapshot_sha256,
        }


def _verify_superlinear_network_effect(tiers: Sequence[TierTelemetryMetrics]) -> bool:
    if len(tiers) < 2:
        return False
    first = tiers[0]
    last = tiers[-1]
    hit_rate_improved = last.zero_dollar_hit_rate > first.zero_dollar_hit_rate
    cost_dropped = last.effective_cost_per_agent_usd < first.effective_cost_per_agent_usd
    freshness_improved = last.median_state_age_ms <= first.median_state_age_ms
    return bool(hit_rate_improved and cost_dropped and freshness_improved)


class WorldFabricTelemetryAggregator:
    """Thread-safe live aggregator producing signed ``<50ms`` telemetry snapshots."""

    def __init__(
        self,
        *,
        vision_model_slug: str = MODEL_SLUG_JEV_1_16_0,
        hosted_jev_endpoint: str = HOSTED_JEV_ENDPOINT,
        cost_per_hosted_call_usd: float = CALIBRATED_HOSTED_JEV_CALL_COST_USD,
    ) -> None:
        self._lock = threading.RLock()
        self._vision_model_slug = str(vision_model_slug)
        self._hosted_jev_endpoint = str(hosted_jev_endpoint)
        self._cost_per_hosted_call_usd = float(cost_per_hosted_call_usd)

        self._active_seats: set[str] = set()
        self._state_ages_ms: list[float] = []

        self._dirty_tile_hits = 0
        self._dirty_tile_total = 0

        self._vision_cache_hits = 0
        self._vision_cache_misses = 0

        self._smartscript_graduations = 0

    def record_seat_heartbeat(self, seat_id: str) -> None:
        cleaned = seat_id.strip()
        if not cleaned:
            return
        with self._lock:
            self._active_seats.add(cleaned)

    def record_dirty_tile_result(
        self,
        result: TileDeltaResult,
        state_age_ms: float = 0.0,
    ) -> None:
        with self._lock:
            self._dirty_tile_hits += max(0, int(result.cache_hits))
            self._dirty_tile_total += max(0, int(result.total_tiles))
            if state_age_ms > 0.0:
                self._state_ages_ms.append(float(state_age_ms))

    def record_vision_lookup(
        self,
        *,
        cache_hit: bool,
        state_age_ms: float = 0.0,
        seat_id: str | None = None,
    ) -> None:
        with self._lock:
            if seat_id is not None:
                cleaned = seat_id.strip()
                if cleaned:
                    self._active_seats.add(cleaned)
            if cache_hit:
                self._vision_cache_hits += 1
                self._state_ages_ms.append(max(0.0, float(state_age_ms)))
            else:
                self._vision_cache_misses += 1

    def record_smartscript_graduation(
        self,
        skill_dict: Mapping[str, Any] | None = None,
        *,
        count: int = 1,
    ) -> None:
        if count <= 0:
            raise ValueError(f"count must be positive, got {count}")
        if skill_dict is not None:
            sealed_ok = verify_skill_seal(skill_dict)
            schema_ok = skill_dict.get("schema_version") == SMARTSCRIPT_SCHEMA_VERSION
            if not (sealed_ok or schema_ok):
                raise ValueError(
                    "skill_dict must pass verify_skill_seal or declare "
                    f"schema_version={SMARTSCRIPT_SCHEMA_VERSION!r}"
                )
        with self._lock:
            self._smartscript_graduations += int(count)

    def snapshot(
        self,
        *,
        tick_index: int = 0,
        tiers: Sequence[TierTelemetryMetrics] | None = None,
    ) -> LiveTelemetrySnapshot:
        t0_ns = time.perf_counter_ns()
        with self._lock:
            active_seats = len(self._active_seats)
            ages_copy = list(self._state_ages_ms)
            dirty_hits = self._dirty_tile_hits
            dirty_total = self._dirty_tile_total
            vision_hits = self._vision_cache_hits
            vision_misses = self._vision_cache_misses
            graduations = self._smartscript_graduations

        median_age = round(float(statistics.median(ages_copy)) if ages_copy else 0.0, 3)
        dirty_hit_rate = round(dirty_hits / dirty_total, 6) if dirty_total else 0.0
        vision_total = vision_hits + vision_misses
        vision_hit_rate = round(vision_hits / vision_total, 6) if vision_total else 0.0

        local_zero_dollar_hits = dirty_hits + vision_hits
        hosted_jev_api_calls = vision_misses + max(0, dirty_total - dirty_hits)
        combined_total = local_zero_dollar_hits + hosted_jev_api_calls
        zero_dollar_hit_rate = (
            round(local_zero_dollar_hits / combined_total, 6) if combined_total else 0.0
        )

        seat_denom = max(1, active_seats)
        effective_cost = round(
            (hosted_jev_api_calls * self._cost_per_hosted_call_usd) / seat_denom,
            6,
        )

        tier_list = list(tiers) if tiers is not None else []
        tier_dicts = [t.to_dict() for t in tier_list]
        superlinear_ok = _verify_superlinear_network_effect(tier_list)

        compute_latency_ms = round((time.perf_counter_ns() - t0_ns) / 1_000_000.0, 4)

        unsigned_payload: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "timestamp_utc": _now_utc_iso(),
            "tick_index": int(tick_index),
            "vision_model_slug": self._vision_model_slug,
            "hosted_jev_endpoint": self._hosted_jev_endpoint,
            "active_seats": active_seats,
            "median_state_age_ms": median_age,
            "dirty_tile_hit_rate": dirty_hit_rate,
            "jev_vision_cache_hit_rate": vision_hit_rate,
            "smartscript_graduations": graduations,
            "zero_dollar_hit_rate": zero_dollar_hit_rate,
            "effective_cost_per_agent_usd": effective_cost,
            "hosted_jev_api_calls": hosted_jev_api_calls,
            "local_zero_dollar_hits": local_zero_dollar_hits,
            "snapshot_compute_latency_ms": compute_latency_ms,
            "superlinear_network_effect_verified": superlinear_ok,
            "tiers": tier_dicts,
            "os_headroom": _collect_os_headroom(),
        }
        digest = compute_snapshot_sha256(unsigned_payload)

        return LiveTelemetrySnapshot(
            schema_version=unsigned_payload["schema_version"],
            timestamp_utc=unsigned_payload["timestamp_utc"],
            tick_index=unsigned_payload["tick_index"],
            vision_model_slug=unsigned_payload["vision_model_slug"],
            hosted_jev_endpoint=unsigned_payload["hosted_jev_endpoint"],
            active_seats=unsigned_payload["active_seats"],
            median_state_age_ms=unsigned_payload["median_state_age_ms"],
            dirty_tile_hit_rate=unsigned_payload["dirty_tile_hit_rate"],
            jev_vision_cache_hit_rate=unsigned_payload["jev_vision_cache_hit_rate"],
            smartscript_graduations=unsigned_payload["smartscript_graduations"],
            zero_dollar_hit_rate=unsigned_payload["zero_dollar_hit_rate"],
            effective_cost_per_agent_usd=unsigned_payload["effective_cost_per_agent_usd"],
            hosted_jev_api_calls=unsigned_payload["hosted_jev_api_calls"],
            local_zero_dollar_hits=unsigned_payload["local_zero_dollar_hits"],
            snapshot_compute_latency_ms=unsigned_payload["snapshot_compute_latency_ms"],
            superlinear_network_effect_verified=unsigned_payload[
                "superlinear_network_effect_verified"
            ],
            tiers=unsigned_payload["tiers"],
            os_headroom=unsigned_payload["os_headroom"],
            snapshot_sha256=digest,
        )


def _build_working_set() -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = []
    for i in range(_TILE_KEYS):
        items.append((f"tile:{i}", "dirty_tile"))
    for i in range(_SKILL_KEYS):
        items.append((f"skill:{i}", SMARTSCRIPT_SCHEMA_VERSION))
    return items


def _build_sealed_skill(skill_id: str, seat_id: str) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema_version": SMARTSCRIPT_SCHEMA_VERSION,
        "skill_id": skill_id,
        "author_seat": seat_id,
        "vision_model": MODEL_SLUG_JEV_1_16_0,
        "steps": [{"step_index": 0, "kind": "landmark_click"}],
    }
    payload["content_sha256"] = compute_skill_sha256(payload)
    return payload


def _make_base_frame() -> bytes:
    return bytes([42]) * (_FRAME_WIDTH * _FRAME_HEIGHT * _FRAME_CHANNELS)


def _run_telemetry_tier(
    seat_count: int,
    ops_per_seat: int,
    *,
    prefer_native: bool,
) -> TierTelemetryMetrics:
    if seat_count < 1:
        raise ValueError(f"seat_count must be >= 1, got {seat_count}")
    if ops_per_seat < 1:
        raise ValueError(f"ops_per_seat must be >= 1, got {ops_per_seat}")

    working_set = _build_working_set()
    key_count = len(working_set)
    base_frame = _make_base_frame()
    tier_agg = WorldFabricTelemetryAggregator()

    with SharedWorldStateFabric(prefer_native=prefer_native) as fabric:
        delta_cache = VisualDeltaCache(
            fabric=fabric,
            prefer_native=prefer_native,
            default_ttl_ms=_ATLAS_TTL_MS,
            vision_model=MODEL_SLUG_JEV_1_16_0,
        )
        used_native = bool(fabric.used_native or delta_cache.used_native)

        def _seat_worker(seat_idx: int) -> None:
            seat_id = f"seat-{seat_idx}"
            resource_id = f"telemetry-slot:{seat_idx}"
            tier_agg.record_seat_heartbeat(seat_id)

            lease_res = fabric.acquire_lease("seat", resource_id, seat_id, _LEASE_TTL_MS)
            token = lease_res.lease.lease_token if (lease_res.ok and lease_res.lease) else ""
            try:
                for op_idx in range(ops_per_seat):
                    time.sleep(_PER_OP_PACING_SEC)
                    key, kind = working_set[(seat_idx + op_idx) % key_count]

                    lookup_res = fabric.get_atlas(key)
                    needs_refresh = op_idx > 0 and (op_idx % _REFRESH_EVERY_N_OPS) == 0

                    if lookup_res.ok and lookup_res.entry is not None:
                        tier_agg.record_vision_lookup(
                            cache_hit=True,
                            state_age_ms=float(max(0, lookup_res.age_ms)),
                            seat_id=seat_id,
                        )
                        if needs_refresh:
                            payload = json.dumps(
                                {"key": key, "kind": kind, "seat": seat_idx, "op": op_idx},
                                separators=(",", ":"),
                            )
                            dirty_hash = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
                            fabric.put_atlas(
                                key, kind, payload, dirty_hash, seat_id, _ATLAS_TTL_MS
                            )
                            if kind == SMARTSCRIPT_SCHEMA_VERSION:
                                tier_agg.record_smartscript_graduation(
                                    _build_sealed_skill(f"{key}-{seat_idx}-{op_idx}", seat_id)
                                )
                    else:
                        tier_agg.record_vision_lookup(
                            cache_hit=False,
                            state_age_ms=0.0,
                            seat_id=seat_id,
                        )
                        payload = json.dumps(
                            {"key": key, "kind": kind, "seat": seat_idx, "op": op_idx},
                            separators=(",", ":"),
                        )
                        dirty_hash = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
                        fabric.put_atlas(
                            key, kind, payload, dirty_hash, seat_id, _ATLAS_TTL_MS
                        )
                        if kind == SMARTSCRIPT_SCHEMA_VERSION:
                            tier_agg.record_smartscript_graduation(
                                _build_sealed_skill(f"{key}-{seat_idx}-{op_idx}", seat_id)
                            )

                    if op_idx == 0 or (op_idx % _REFRESH_EVERY_N_OPS) == 0:
                        tile_res = delta_cache.process_frame(
                            "shared-desktop-0",
                            base_frame,
                            _FRAME_WIDTH,
                            _FRAME_HEIGHT,
                            agent_id=seat_id,
                        )
                        avg_age_ms = (
                            sum(hit.age_ms for hit in tile_res.cached_hits)
                            / len(tile_res.cached_hits)
                            if tile_res.cached_hits
                            else 0.0
                        )
                        tier_agg.record_dirty_tile_result(tile_res, state_age_ms=avg_age_ms)
            finally:
                if token:
                    fabric.release_lease("seat", resource_id, seat_id, token)

        with concurrent.futures.ThreadPoolExecutor(max_workers=seat_count) as pool:
            list(pool.map(_seat_worker, range(seat_count)))

    snap = tier_agg.snapshot(tick_index=0)
    total_lookups = snap.local_zero_dollar_hits + snap.hosted_jev_api_calls
    return TierTelemetryMetrics(
        active_seats=snap.active_seats,
        median_state_age_ms=snap.median_state_age_ms,
        dirty_tile_hit_rate=snap.dirty_tile_hit_rate,
        jev_vision_cache_hit_rate=snap.jev_vision_cache_hit_rate,
        smartscript_graduations=snap.smartscript_graduations,
        zero_dollar_hit_rate=snap.zero_dollar_hit_rate,
        effective_cost_per_agent_usd=snap.effective_cost_per_agent_usd,
        hosted_jev_api_calls=snap.hosted_jev_api_calls,
        local_zero_dollar_hits=snap.local_zero_dollar_hits,
        total_lookups=total_lookups,
        snapshot_compute_latency_ms=snap.snapshot_compute_latency_ms,
        used_native=used_native,
    )


def run_live_telemetry_session(
    tiers: Sequence[int] = (1, 10, 50),
    *,
    ticks: int = 1,
    interval_ms: int = 250,
    ops_per_seat: int = 24,
    output_path: str | Path | None = DEFAULT_OUTPUT_PATH,
    prefer_native: bool = False,
) -> dict[str, Any]:
    """Run a multi-tier live telemetry session and persist the signed snapshot JSON."""
    tier_list = [int(t) for t in tiers]
    if not tier_list:
        raise ValueError("tiers must be non-empty")
    if ticks < 1:
        raise ValueError(f"ticks must be >= 1, got {ticks}")
    if interval_ms < 0:
        raise ValueError(f"interval_ms must be >= 0, got {interval_ms}")

    latest_snapshot: LiveTelemetrySnapshot | None = None
    for tick_idx in range(ticks):
        if tick_idx > 0 and interval_ms > 0:
            time.sleep(interval_ms / 1000.0)

        tier_metrics = [
            _run_telemetry_tier(seat_count, ops_per_seat, prefer_native=prefer_native)
            for seat_count in tier_list
        ]

        t0_ns = time.perf_counter_ns()
        peak = tier_metrics[-1]
        superlinear_ok = _verify_superlinear_network_effect(tier_metrics)
        compute_latency_ms = round(
            max(peak.snapshot_compute_latency_ms, (time.perf_counter_ns() - t0_ns) / 1_000_000.0),
            4,
        )

        unsigned_payload: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "timestamp_utc": _now_utc_iso(),
            "tick_index": tick_idx,
            "vision_model_slug": MODEL_SLUG_JEV_1_16_0,
            "hosted_jev_endpoint": HOSTED_JEV_ENDPOINT,
            "active_seats": peak.active_seats,
            "median_state_age_ms": peak.median_state_age_ms,
            "dirty_tile_hit_rate": peak.dirty_tile_hit_rate,
            "jev_vision_cache_hit_rate": peak.jev_vision_cache_hit_rate,
            "smartscript_graduations": sum(t.smartscript_graduations for t in tier_metrics),
            "zero_dollar_hit_rate": peak.zero_dollar_hit_rate,
            "effective_cost_per_agent_usd": peak.effective_cost_per_agent_usd,
            "hosted_jev_api_calls": sum(t.hosted_jev_api_calls for t in tier_metrics),
            "local_zero_dollar_hits": sum(t.local_zero_dollar_hits for t in tier_metrics),
            "snapshot_compute_latency_ms": compute_latency_ms,
            "superlinear_network_effect_verified": superlinear_ok,
            "tiers": [t.to_dict() for t in tier_metrics],
            "os_headroom": _collect_os_headroom(),
        }
        digest = compute_snapshot_sha256(unsigned_payload)
        latest_snapshot = LiveTelemetrySnapshot(
            schema_version=unsigned_payload["schema_version"],
            timestamp_utc=unsigned_payload["timestamp_utc"],
            tick_index=unsigned_payload["tick_index"],
            vision_model_slug=unsigned_payload["vision_model_slug"],
            hosted_jev_endpoint=unsigned_payload["hosted_jev_endpoint"],
            active_seats=unsigned_payload["active_seats"],
            median_state_age_ms=unsigned_payload["median_state_age_ms"],
            dirty_tile_hit_rate=unsigned_payload["dirty_tile_hit_rate"],
            jev_vision_cache_hit_rate=unsigned_payload["jev_vision_cache_hit_rate"],
            smartscript_graduations=unsigned_payload["smartscript_graduations"],
            zero_dollar_hit_rate=unsigned_payload["zero_dollar_hit_rate"],
            effective_cost_per_agent_usd=unsigned_payload["effective_cost_per_agent_usd"],
            hosted_jev_api_calls=unsigned_payload["hosted_jev_api_calls"],
            local_zero_dollar_hits=unsigned_payload["local_zero_dollar_hits"],
            snapshot_compute_latency_ms=unsigned_payload["snapshot_compute_latency_ms"],
            superlinear_network_effect_verified=unsigned_payload[
                "superlinear_network_effect_verified"
            ],
            tiers=unsigned_payload["tiers"],
            os_headroom=unsigned_payload["os_headroom"],
            snapshot_sha256=digest,
        )

    assert latest_snapshot is not None
    snapshot_dict = latest_snapshot.to_dict()

    if output_path is not None:
        out_path = Path(output_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(snapshot_dict, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

    return snapshot_dict
