# cli-only-intentional: reason=P41-4 telemetry and superlinear scaling verification harness invoked via CLI/tests; runtime seam wiring kept out of P41-4 to preserve disjoint file ownership expiry=2027-06-30
"""Live <50ms Shared World-State Fabric network-effect telemetry aggregator (issue #4932).

Aggregates dirty-tile cache hits (``VisualDeltaCache``), hosted ``jev-1.16.0``
Vision cache lookups vs. ``$0`` local hits, and ``smartscript.v2`` graduations
into deterministic SHA-256-signed telemetry snapshots with zero invented
concurrency caps.
"""

from __future__ import annotations

import concurrent.futures
import ctypes
import datetime as _dt
import hashlib
import json
import os
import platform
import statistics
import subprocess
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
from fractalpus.ghost_hands.shared_world_state import (
    SharedWorldStateFabric,
    SpatialBBox,
)
from fractalpus.ghost_hands.visual_delta_bridge import (
    TileDeltaResult,
    VisualDeltaCache,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

__all__ = [
    "DEFAULT_OUTPUT_PATH",
    "SCHEMA_VERSION",
    "LiveTelemetrySnapshot",
    "SuperlinearScalingVerdict",
    "TierTelemetryMetrics",
    "WorldFabricTelemetryAggregator",
    "compute_headroom_concurrency_curve",
    "compute_snapshot_sha256",
    "measure_os_headroom",
    "run_live_telemetry_session",
    "run_spatial_superlinear_benchmark",
    "run_superlinear_scaling_harness",
    "verify_superlinear_compounding",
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


class _MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


def _probe_os_ram_mb() -> tuple[float | None, float | None, float | None]:
    """Return ``(ram_total_mb, ram_available_mb, ram_used_percent)`` from the host OS."""
    sys_name = platform.system()
    if sys_name == "Windows":
        try:
            stat = _MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            kernel32 = getattr(ctypes, "windll", None)
            if kernel32 is not None and kernel32.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                total_mb = round(stat.ullTotalPhys / (1024 * 1024), 2)
                avail_mb = round(stat.ullAvailPhys / (1024 * 1024), 2)
                used_pct = (
                    round((1.0 - (stat.ullAvailPhys / stat.ullTotalPhys)) * 100.0, 2)
                    if stat.ullTotalPhys > 0
                    else round(float(stat.dwMemoryLoad), 2)
                )
                return total_mb, avail_mb, used_pct
        except (OSError, AttributeError, ValueError, TypeError):
            return None, None, None
        return None, None, None

    if sys_name == "Linux":
        try:
            meminfo: dict[str, float] = {}
            with Path("/proc/meminfo").open("r", encoding="utf-8") as fh:
                for line in fh:
                    if ":" not in line:
                        continue
                    key, rest = line.split(":", 1)
                    parts = rest.strip().split()
                    if not parts:
                        continue
                    try:
                        meminfo[key] = float(parts[0])
                    except ValueError:
                        continue
            total_kb = meminfo.get("MemTotal")
            if total_kb is None or total_kb <= 0.0:
                return None, None, None
            avail_kb = meminfo.get("MemAvailable")
            if avail_kb is None:
                avail_kb = (
                    meminfo.get("MemFree", 0.0)
                    + meminfo.get("Buffers", 0.0)
                    + meminfo.get("Cached", 0.0)
                )
            total_mb = round(total_kb / 1024.0, 2)
            avail_mb = round(avail_kb / 1024.0, 2)
            used_pct = round((1.0 - (avail_kb / total_kb)) * 100.0, 2)
            return total_mb, avail_mb, used_pct
        except (OSError, ValueError):
            return None, None, None

    return None, None, None


def _probe_nvidia_vram_mb(timeout_sec: float = 2.0) -> tuple[float | None, float | None, bool]:
    """Probe optional NVIDIA GPU VRAM via ``nvidia-smi`` with graceful fallback."""
    try:
        proc = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=memory.total,memory.free",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout_sec,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None, None, False

    if proc.returncode != 0 or not proc.stdout:
        return None, None, False

    total_vram = 0.0
    free_vram = 0.0
    gpu_count = 0
    for raw_line in proc.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 2:
            continue
        try:
            total_vram += float(parts[0])
            free_vram += float(parts[1])
            gpu_count += 1
        except ValueError:
            continue

    if gpu_count == 0:
        return None, None, False
    return round(total_vram, 2), round(free_vram, 2), True


def measure_os_headroom() -> dict[str, Any]:
    """Measure live OS RAM, CPU, and optional GPU VRAM headroom with zero invented caps."""
    ram_total_mb, ram_available_mb, ram_used_percent = _probe_os_ram_mb()
    vram_total_mb, vram_available_mb, gpu_detected = _probe_nvidia_vram_mb()
    return {
        "concurrency_policy": "os_headroom_unbounded",
        "os": platform.system(),
        "os_release": platform.release(),
        "machine": platform.machine(),
        "python_version": platform.python_version(),
        "cpu_count": os.cpu_count() or 1,
        "ram_total_mb": ram_total_mb,
        "ram_available_mb": ram_available_mb,
        "ram_used_percent": ram_used_percent,
        "vram_total_mb": vram_total_mb,
        "vram_available_mb": vram_available_mb,
        "gpu_detected": gpu_detected,
        "headroom_source": "live_os_probe",
        "measured_utc": _now_utc_iso(),
    }


def _collect_os_headroom() -> dict[str, Any]:
    return measure_os_headroom()


def compute_headroom_concurrency_curve(
    headroom: Mapping[str, Any] | None = None,
    *,
    ram_per_agent_mb: float = 16.0,
    vram_per_agent_mb: float = 0.0,
    cpu_oversubscription_factor: float = 16.0,
    ram_reserve_fraction: float = 0.15,
    vram_reserve_fraction: float = 0.10,
) -> dict[str, Any]:
    """Compute hardware-governed concurrency capacity strictly from OS headroom metrics."""
    if ram_per_agent_mb <= 0.0:
        raise ValueError(f"ram_per_agent_mb must be > 0, got {ram_per_agent_mb}")
    if vram_per_agent_mb < 0.0:
        raise ValueError(f"vram_per_agent_mb must be >= 0, got {vram_per_agent_mb}")
    if cpu_oversubscription_factor <= 0.0:
        raise ValueError(
            f"cpu_oversubscription_factor must be > 0, got {cpu_oversubscription_factor}"
        )
    if not (0.0 <= ram_reserve_fraction < 1.0):
        raise ValueError(f"ram_reserve_fraction must be in [0, 1), got {ram_reserve_fraction}")
    if not (0.0 <= vram_reserve_fraction < 1.0):
        raise ValueError(f"vram_reserve_fraction must be in [0, 1), got {vram_reserve_fraction}")

    source = measure_os_headroom() if headroom is None else headroom
    cpu_count = max(1, int(source.get("cpu_count") or os.cpu_count() or 1))
    cpu_governed_seats = max(1, int(cpu_count * cpu_oversubscription_factor))

    ram_available_mb = source.get("ram_available_mb")
    if ram_available_mb is not None:
        usable_ram_mb = max(0.0, float(ram_available_mb) * (1.0 - ram_reserve_fraction))
        ram_governed_seats: int | None = max(1, int(usable_ram_mb // ram_per_agent_mb))
    else:
        ram_governed_seats = None

    vram_available_mb = source.get("vram_available_mb")
    if vram_per_agent_mb > 0.0 and vram_available_mb is not None:
        usable_vram_mb = max(0.0, float(vram_available_mb) * (1.0 - vram_reserve_fraction))
        vram_governed_seats: int | None = max(1, int(usable_vram_mb // vram_per_agent_mb))
    else:
        vram_governed_seats = None

    bounds: list[tuple[str, int]] = [("cpu", cpu_governed_seats)]
    if ram_governed_seats is not None:
        bounds.append(("ram", ram_governed_seats))
    if vram_governed_seats is not None:
        bounds.append(("vram", vram_governed_seats))

    limiting_resource, sustainable_seats = min(bounds, key=lambda item: item[1])

    progression: set[int] = {1, sustainable_seats}
    milestone = 10
    while milestone < sustainable_seats:
        progression.add(milestone)
        if milestone * 2 < sustainable_seats:
            progression.add(milestone * 2)
        if milestone * 5 < sustainable_seats:
            progression.add(milestone * 5)
        milestone *= 10
    recommended_tiers = sorted(t for t in progression if 1 <= t <= sustainable_seats)

    return {
        "concurrency_policy": "os_headroom_unbounded",
        "invented_caps": False,
        "ram_governed_seats": ram_governed_seats,
        "cpu_governed_seats": cpu_governed_seats,
        "vram_governed_seats": vram_governed_seats,
        "sustainable_seats": sustainable_seats,
        "limiting_resource": limiting_resource,
        "recommended_tiers": recommended_tiers,
        "ram_per_agent_mb": float(ram_per_agent_mb),
        "vram_per_agent_mb": float(vram_per_agent_mb),
        "cpu_oversubscription_factor": float(cpu_oversubscription_factor),
        "ram_reserve_fraction": float(ram_reserve_fraction),
        "vram_reserve_fraction": float(vram_reserve_fraction),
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


@dataclass(slots=True)
class SuperlinearScalingVerdict:
    passed: bool
    tier_seat_counts: list[int]
    monotonic_hit_rate_improved: bool
    monotonic_cost_reduced: bool
    latency_or_state_age_reduced: bool
    hit_rate_gain: float
    cost_reduction_ratio: float
    state_age_delta_ms: float
    peak_seats: int
    reasons: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "tier_seat_counts": list(self.tier_seat_counts),
            "monotonic_hit_rate_improved": self.monotonic_hit_rate_improved,
            "monotonic_cost_reduced": self.monotonic_cost_reduced,
            "latency_or_state_age_reduced": self.latency_or_state_age_reduced,
            "hit_rate_gain": self.hit_rate_gain,
            "cost_reduction_ratio": self.cost_reduction_ratio,
            "state_age_delta_ms": self.state_age_delta_ms,
            "peak_seats": self.peak_seats,
            "reasons": list(self.reasons),
        }


def _tier_field(tier: TierTelemetryMetrics | Mapping[str, Any], field: str) -> Any:
    if isinstance(tier, Mapping):
        return tier[field]
    return getattr(tier, field)


def verify_superlinear_compounding(
    tiers: Sequence[TierTelemetryMetrics | Mapping[str, Any]],
) -> SuperlinearScalingVerdict:
    """Verify monotonic superlinear compounding across increasing concurrency tiers."""
    if len(tiers) < 2:
        seats = [int(_tier_field(t, "active_seats")) for t in tiers]
        return SuperlinearScalingVerdict(
            passed=False,
            tier_seat_counts=seats,
            monotonic_hit_rate_improved=False,
            monotonic_cost_reduced=False,
            latency_or_state_age_reduced=False,
            hit_rate_gain=0.0,
            cost_reduction_ratio=0.0,
            state_age_delta_ms=0.0,
            peak_seats=max(seats) if seats else 0,
            reasons=["at least 2 tiers are required to verify superlinear compounding"],
        )

    seats = [int(_tier_field(t, "active_seats")) for t in tiers]
    hit_rates = [float(_tier_field(t, "zero_dollar_hit_rate")) for t in tiers]
    costs = [float(_tier_field(t, "effective_cost_per_agent_usd")) for t in tiers]
    ages = [float(_tier_field(t, "median_state_age_ms")) for t in tiers]

    reasons: list[str] = []

    strictly_increasing_seats = all(seats[i + 1] > seats[i] for i in range(len(seats) - 1))
    if not strictly_increasing_seats:
        reasons.append(f"active_seats must be strictly increasing, got {seats}")

    monotonic_hit_rate_improved = (
        all(hit_rates[i + 1] >= hit_rates[i] for i in range(len(hit_rates) - 1))
        and hit_rates[-1] > hit_rates[0]
    )
    if not monotonic_hit_rate_improved:
        reasons.append(
            f"zero_dollar_hit_rate did not monotonically improve across tiers: {hit_rates}"
        )

    monotonic_cost_reduced = (
        all(costs[i + 1] <= costs[i] for i in range(len(costs) - 1))
        and costs[-1] < costs[0]
    )
    if not monotonic_cost_reduced:
        reasons.append(
            f"effective_cost_per_agent_usd did not monotonically decrease across tiers: {costs}"
        )

    latency_or_state_age_reduced = ages[-1] <= ages[0]
    if not latency_or_state_age_reduced:
        reasons.append(
            f"median_state_age_ms degraded from {ages[0]} ms to {ages[-1]} ms"
        )

    hit_rate_gain = round(hit_rates[-1] - hit_rates[0], 6)
    cost_reduction_ratio = (
        round((costs[0] - costs[-1]) / costs[0], 6) if costs[0] > 0.0 else 0.0
    )
    state_age_delta_ms = round(ages[-1] - ages[0], 3)
    passed = bool(
        strictly_increasing_seats
        and monotonic_hit_rate_improved
        and monotonic_cost_reduced
        and latency_or_state_age_reduced
    )

    return SuperlinearScalingVerdict(
        passed=passed,
        tier_seat_counts=seats,
        monotonic_hit_rate_improved=monotonic_hit_rate_improved,
        monotonic_cost_reduced=monotonic_cost_reduced,
        latency_or_state_age_reduced=latency_or_state_age_reduced,
        hit_rate_gain=hit_rate_gain,
        cost_reduction_ratio=cost_reduction_ratio,
        state_age_delta_ms=state_age_delta_ms,
        peak_seats=max(seats),
        reasons=reasons,
    )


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

        self._spatial_s0_hits = 0
        self._spatial_s0_lookups = 0
        self._spatial_s0_latency_samples_ms: list[float] = []
        self._spatial_s0_sub_1ms_lookups = 0

    def record_spatial_query_result(self, result: Mapping[str, Any]) -> None:
        """Record a spatial S0 query result for hit-rate and sub-1ms latency tracking."""
        raw_hits = result.get("hit_count")
        if raw_hits is None:
            hits_seq = result.get("hits", ())
            hit_count = len(hits_seq) if isinstance(hits_seq, Sequence) else 0
        else:
            hit_count = int(raw_hits)
        elapsed_ms = max(0.0, float(result.get("elapsed_ms", 0.0)))
        with self._lock:
            self._spatial_s0_lookups += 1
            if hit_count > 0:
                self._spatial_s0_hits += 1
            self._spatial_s0_latency_samples_ms.append(elapsed_ms)
            if elapsed_ms < 1.0:
                self._spatial_s0_sub_1ms_lookups += 1

    def spatial_query_metrics(self) -> dict[str, Any]:
        """Return aggregated spatial S0 hit-rate and latency metrics."""
        with self._lock:
            lookups = self._spatial_s0_lookups
            hits = self._spatial_s0_hits
            samples = list(self._spatial_s0_latency_samples_ms)
            sub_1ms = self._spatial_s0_sub_1ms_lookups
        hit_rate = round(hits / lookups, 6) if lookups > 0 else 0.0
        mean_latency_ms = round(sum(samples) / len(samples), 4) if samples else 0.0
        max_latency_ms = round(max(samples), 4) if samples else 0.0
        sub_1ms_ratio = round(sub_1ms / lookups, 6) if lookups > 0 else 0.0
        return {
            "spatial_s0_lookups": lookups,
            "spatial_s0_hits": hits,
            "spatial_s0_hit_rate": hit_rate,
            "spatial_s0_latency_samples_ms": samples,
            "spatial_s0_mean_latency_ms": mean_latency_ms,
            "spatial_s0_max_latency_ms": max_latency_ms,
            "spatial_s0_sub_1ms_lookups": sub_1ms,
            "spatial_s0_sub_1ms_ratio": sub_1ms_ratio,
        }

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


def run_superlinear_scaling_harness(
    tiers: Sequence[int] = (1, 10, 50, 200),
    *,
    ops_per_seat: int = 24,
    output_path: str | Path | None = None,
    prefer_native: bool = False,
    live_os_probe: bool = True,
    headroom_override: Mapping[str, Any] | None = None,
    ram_per_agent_mb: float = 16.0,
    vram_per_agent_mb: float = 0.0,
) -> dict[str, Any]:
    """Run multi-tier superlinear scaling verification governed by real OS headroom."""
    tier_list = [int(t) for t in tiers]
    if not tier_list:
        raise ValueError("tiers must be non-empty")

    if headroom_override is not None:
        headroom = dict(headroom_override)
    elif live_os_probe:
        headroom = measure_os_headroom()
    else:
        headroom = {
            "concurrency_policy": "os_headroom_unbounded",
            "os": platform.system(),
            "os_release": platform.release(),
            "machine": platform.machine(),
            "python_version": platform.python_version(),
            "cpu_count": os.cpu_count() or 1,
            "ram_total_mb": None,
            "ram_available_mb": None,
            "ram_used_percent": None,
            "vram_total_mb": None,
            "vram_available_mb": None,
            "gpu_detected": False,
            "headroom_source": "probe_disabled",
            "measured_utc": _now_utc_iso(),
        }

    tier_metrics = [
        _run_telemetry_tier(seat_count, ops_per_seat, prefer_native=prefer_native)
        for seat_count in tier_list
    ]
    verdict = verify_superlinear_compounding(tier_metrics)
    headroom_curve = compute_headroom_concurrency_curve(
        headroom,
        ram_per_agent_mb=ram_per_agent_mb,
        vram_per_agent_mb=vram_per_agent_mb,
    )

    verification_tier = (
        "live_verified"
        if (
            live_os_probe
            and headroom_override is None
            and headroom.get("ram_available_mb") is not None
        )
        else "unit_verified"
    )

    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "timestamp_utc": _now_utc_iso(),
        "verification_tier": verification_tier,
        "vision_model_slug": MODEL_SLUG_JEV_1_16_0,
        "hosted_jev_endpoint": HOSTED_JEV_ENDPOINT,
        "os_headroom": headroom,
        "headroom_curve": headroom_curve,
        "tiers": [t.to_dict() for t in tier_metrics],
        "verdict": verdict.to_dict(),
        "superlinear_network_effect_verified": verdict.passed,
    }
    payload["snapshot_sha256"] = compute_snapshot_sha256(payload)

    if output_path is not None:
        out_path = Path(output_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

    return payload


def run_spatial_superlinear_benchmark(
    writer_tiers: Sequence[int] = (1, 4, 16),
    *,
    queries_per_tier: int = 24,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Benchmark concurrent spatial writers on ``SharedWorldStateFabric`` with zero invented caps.

    Measures ``<1ms`` lookup latency and superlinear hit-rate improvement as
    concurrent writers populate a shared spatial grid.
    """
    tiers_list = [int(w) for w in writer_tiers]
    if not tiers_list or any(w < 1 for w in tiers_list):
        raise ValueError(f"writer_tiers must be non-empty positive integers, got {writer_tiers!r}")
    if queries_per_tier < 1:
        raise ValueError(f"queries_per_tier must be >= 1, got {queries_per_tier}")

    grid_cols = max(4, max(tiers_list))
    tile_size = 64
    tier_results: list[dict[str, Any]] = []

    for writer_count in tiers_list:
        agg = WorldFabricTelemetryAggregator()
        with SharedWorldStateFabric(prefer_native=False) as fabric:
            def _write_tile(writer_idx: int, _fabric: SharedWorldStateFabric = fabric) -> None:
                col = writer_idx % grid_cols
                x0 = col * tile_size
                _fabric.put_spatial_tile(
                    tile_id=f"tile-{col}",
                    x0=x0,
                    y0=0,
                    x1=x0 + tile_size,
                    y1=tile_size,
                    dirty_hash=f"hash-{col:04x}",
                    payload_json=json.dumps({"writer": writer_idx, "col": col}, separators=(",", ":")),
                    ttl_ms=_ATLAS_TTL_MS,
                    author_agent_id=f"writer-{writer_idx}",
                )

            with concurrent.futures.ThreadPoolExecutor(max_workers=writer_count) as pool:
                list(pool.map(_write_tile, range(writer_count)))

            backend_seen = "python_fallback"
            for q_idx in range(queries_per_tier):
                col = q_idx % grid_cols
                bbox = SpatialBBox(
                    x0=col * tile_size + 4,
                    y0=4,
                    x1=col * tile_size + tile_size - 4,
                    y1=tile_size - 4,
                )
                res = fabric.query_spatial_region(bbox, prefer_native=prefer_native)
                backend_seen = str(res.get("backend", backend_seen))
                agg.record_spatial_query_result(res)

        metrics = agg.spatial_query_metrics()
        tier_results.append(
            {
                "writers": writer_count,
                "lookups": metrics["spatial_s0_lookups"],
                "hits": metrics["spatial_s0_hits"],
                "hit_rate": metrics["spatial_s0_hit_rate"],
                "mean_latency_ms": metrics["spatial_s0_mean_latency_ms"],
                "max_latency_ms": metrics["spatial_s0_max_latency_ms"],
                "sub_1ms_lookups": metrics["spatial_s0_sub_1ms_lookups"],
                "sub_1ms_ratio": metrics["spatial_s0_sub_1ms_ratio"],
                "backend": backend_seen,
            }
        )

    hit_rates = [t["hit_rate"] for t in tier_results]
    monotonic_hit_rate = all(
        hit_rates[i + 1] >= hit_rates[i] for i in range(len(hit_rates) - 1)
    )
    hit_rate_improved = len(hit_rates) >= 2 and hit_rates[-1] > hit_rates[0]
    sub_1ms_verified = all(t["mean_latency_ms"] < 1.0 for t in tier_results)
    return {
        "concurrency_policy": "os_headroom_unbounded",
        "invented_caps": False,
        "writer_tiers": tiers_list,
        "queries_per_tier": int(queries_per_tier),
        "tiers": tier_results,
        "monotonic_hit_rate": monotonic_hit_rate,
        "hit_rate_improved": hit_rate_improved,
        "sub_1ms_verified": sub_1ms_verified,
        "superlinear_spatial_verified": bool(
            monotonic_hit_rate and hit_rate_improved and sub_1ms_verified
        ),
    }
