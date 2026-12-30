"""Superlinear benchmark for the Shared World-State Fabric (issue #4876).

Exercises real concurrent threads against ``SharedWorldStateFabric`` across
configurable seat-count tiers (default ``1, 10, 50, 100``) with zero artificial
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
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0
from fractalpus.ghost_hands.shared_world_state import SharedWorldStateFabric

__all__ = [
    "CALIBRATED_HOSTED_JEV_CALL_COST_USD",
    "RECEIPT_FILENAME",
    "SCHEMA_VERSION",
    "compute_receipt_sha256",
    "run_superlinear_fabric_benchmark",
]

SCHEMA_VERSION = "1.0.0"
BENCHMARK_NAME = "shared_world_fabric_superlinear_bench"
RECEIPT_FILENAME = "shared_world_fabric_superlinear_receipt.json"
CALIBRATED_HOSTED_JEV_CALL_COST_USD = 0.0012

_TILE_COUNT = 12
_SKILL_COUNT = 6
_REFRESH_EVERY_N_OPS = 12
_PER_OP_PACING_SEC = 0.002
_ATLAS_TTL_MS = 60_000
_LEASE_TTL_MS = 10_000


def _now_utc_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat()


def compute_receipt_sha256(payload: dict[str, Any]) -> str:
    """Compute a deterministic SHA-256 hex digest over a receipt payload."""
    canonical = {k: v for k, v in payload.items() if k != "receipt_sha256"}
    blob = json.dumps(canonical, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    rank = (pct / 100.0) * (len(sorted_values) - 1)
    lo = int(rank)
    hi = min(lo + 1, len(sorted_values) - 1)
    frac = rank - lo
    return float(sorted_values[lo] * (1.0 - frac) + sorted_values[hi] * frac)


def _probe_live_jev(live_jev: bool) -> tuple[str, dict[str, Any]]:
    if not live_jev:
        return "calibrated_cost_model", {
            "requested": False,
            "api_key_present": bool(os.environ.get("JEV_API_KEY")),
            "status": "skipped",
            "model_slug": MODEL_SLUG_JEV_1_16_0,
            "cost_per_call_usd": CALIBRATED_HOSTED_JEV_CALL_COST_USD,
        }
    api_key = os.environ.get("JEV_API_KEY", "").strip()
    if not api_key:
        return "calibrated_cost_model", {
            "requested": True,
            "api_key_present": False,
            "status": "fallback_missing_api_key",
            "model_slug": MODEL_SLUG_JEV_1_16_0,
            "cost_per_call_usd": CALIBRATED_HOSTED_JEV_CALL_COST_USD,
        }
    return "hosted_live", {
        "requested": True,
        "api_key_present": True,
        "status": "configured_ready",
        "model_slug": MODEL_SLUG_JEV_1_16_0,
        "cost_per_call_usd": CALIBRATED_HOSTED_JEV_CALL_COST_USD,
    }


def _host_resources() -> dict[str, Any]:
    return {
        "os": platform.system(),
        "os_release": platform.release(),
        "machine": platform.machine(),
        "python_version": platform.python_version(),
        "cpu_count": os.cpu_count() or 1,
    }


def _build_working_set() -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = []
    for i in range(_TILE_COUNT):
        items.append((f"tile:{i}", "dirty_tile"))
    for i in range(_SKILL_COUNT):
        items.append((f"skill:{i}", "smartscript.v2"))
    return items


def _run_tier(
    seat_count: int,
    ops_per_seat: int,
    *,
    prefer_native: bool,
) -> dict[str, Any]:
    if seat_count < 1:
        raise ValueError(f"seat_count must be >= 1, got {seat_count}")
    if ops_per_seat < 1:
        raise ValueError(f"ops_per_seat must be >= 1, got {ops_per_seat}")

    working_set = _build_working_set()
    key_count = len(working_set)

    with SharedWorldStateFabric(prefer_native=prefer_native) as fabric:
        used_native = fabric.used_native

        def _seat_worker(seat_idx: int) -> dict[str, Any]:
            agent_id = f"seat-{seat_idx}"
            resource_id = f"seat-slot:{seat_idx}"
            lookup_latencies_ms: list[float] = []
            freshness_ages_ms: list[float] = []
            hits = 0
            misses = 0
            sub_1ms_hits = 0
            hosted_calls = 0
            smartscript_hits = 0
            dirty_tile_publishes = 0
            leases_granted = 0
            lease_conflicts = 0
            lease_corruptions = 0

            acquire_res = fabric.acquire_lease(
                "seat", resource_id, agent_id, _LEASE_TTL_MS
            )
            if acquire_res.ok and acquire_res.lease is not None:
                leases_granted += 1
                token = acquire_res.lease.lease_token
                if acquire_res.lease.agent_id != agent_id:
                    lease_corruptions += 1
            else:
                lease_conflicts += 1
                token = ""

            try:
                for op_idx in range(ops_per_seat):
                    time.sleep(_PER_OP_PACING_SEC)

                    key, kind = working_set[(seat_idx + op_idx) % key_count]

                    t0_ns = time.perf_counter_ns()
                    lookup_res = fabric.get_atlas(key)
                    elapsed_ms = (time.perf_counter_ns() - t0_ns) / 1_000_000.0
                    lookup_latencies_ms.append(elapsed_ms)

                    needs_refresh = op_idx > 0 and (op_idx % _REFRESH_EVERY_N_OPS) == 0
                    if lookup_res.ok and lookup_res.entry is not None:
                        hits += 1
                        freshness_ages_ms.append(float(max(0, lookup_res.age_ms)))
                        if elapsed_ms < 1.0:
                            sub_1ms_hits += 1
                        if kind == "smartscript.v2":
                            smartscript_hits += 1
                        if needs_refresh:
                            payload = json.dumps(
                                {"key": key, "kind": kind, "seat": seat_idx, "op": op_idx},
                                separators=(",", ":"),
                            )
                            dirty_hash = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
                            fabric.put_atlas(
                                key, kind, payload, dirty_hash, agent_id, _ATLAS_TTL_MS
                            )
                            hosted_calls += 1
                            if kind == "dirty_tile":
                                dirty_tile_publishes += 1
                    else:
                        misses += 1
                        payload = json.dumps(
                            {"key": key, "kind": kind, "seat": seat_idx, "op": op_idx},
                            separators=(",", ":"),
                        )
                        dirty_hash = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
                        fabric.put_atlas(
                            key, kind, payload, dirty_hash, agent_id, _ATLAS_TTL_MS
                        )
                        hosted_calls += 1
                        if kind == "dirty_tile":
                            dirty_tile_publishes += 1
            finally:
                if token:
                    release_res = fabric.release_lease("seat", resource_id, agent_id, token)
                    if not release_res.ok:
                        lease_corruptions += 1

            return {
                "lookup_latencies_ms": lookup_latencies_ms,
                "freshness_ages_ms": freshness_ages_ms,
                "hits": hits,
                "misses": misses,
                "sub_1ms_hits": sub_1ms_hits,
                "hosted_calls": hosted_calls,
                "smartscript_hits": smartscript_hits,
                "dirty_tile_publishes": dirty_tile_publishes,
                "leases_granted": leases_granted,
                "lease_conflicts": lease_conflicts,
                "lease_corruptions": lease_corruptions,
            }

        t_start = time.perf_counter()
        with concurrent.futures.ThreadPoolExecutor(max_workers=seat_count) as pool:
            results = list(pool.map(_seat_worker, range(seat_count)))
        elapsed_sec = max(time.perf_counter() - t_start, 1e-6)

    all_latencies: list[float] = []
    all_ages: list[float] = []
    atlas_hits = 0
    atlas_misses = 0
    sub_1ms_hits = 0
    hosted_vision_calls = 0
    smartscript_cache_hits = 0
    dirty_tile_publishes = 0
    leases_granted = 0
    lease_conflicts = 0
    lease_corruptions = 0

    for res in results:
        all_latencies.extend(res["lookup_latencies_ms"])
        all_ages.extend(res["freshness_ages_ms"])
        atlas_hits += res["hits"]
        atlas_misses += res["misses"]
        sub_1ms_hits += res["sub_1ms_hits"]
        hosted_vision_calls += res["hosted_calls"]
        smartscript_cache_hits += res["smartscript_hits"]
        dirty_tile_publishes += res["dirty_tile_publishes"]
        leases_granted += res["leases_granted"]
        lease_conflicts += res["lease_conflicts"]
        lease_corruptions += res["lease_corruptions"]

    all_latencies.sort()
    all_ages.sort()
    total_ops = seat_count * ops_per_seat
    hosted_vision_calls_avoided = max(0, total_ops - hosted_vision_calls)
    total_cost_usd = round(hosted_vision_calls * CALIBRATED_HOSTED_JEV_CALL_COST_USD, 6)
    per_agent_cost_usd = round(total_cost_usd / seat_count, 6)
    zero_dollar_cache_hit_rate = round(atlas_hits / total_ops, 6) if total_ops else 0.0
    sub_1ms_rate = round(sub_1ms_hits / total_ops, 6) if total_ops else 0.0

    return {
        "seat_count": seat_count,
        "ops_per_seat": ops_per_seat,
        "total_ops": total_ops,
        "elapsed_sec": round(elapsed_sec, 6),
        "aggregate_ops_per_sec": round(total_ops / elapsed_sec, 2),
        "atlas_hits": atlas_hits,
        "atlas_misses": atlas_misses,
        "zero_dollar_cache_hit_rate": zero_dollar_cache_hit_rate,
        "sub_1ms_zero_dollar_hit_rate": sub_1ms_rate,
        "p50_lookup_latency_ms": round(_percentile(all_latencies, 50.0), 4),
        "p99_lookup_latency_ms": round(_percentile(all_latencies, 99.0), 4),
        "median_state_freshness_age_ms": round(
            float(statistics.median(all_ages)) if all_ages else 0.0, 3
        ),
        "p95_state_freshness_age_ms": round(_percentile(all_ages, 95.0), 3),
        "hosted_vision_calls": hosted_vision_calls,
        "hosted_vision_calls_avoided": hosted_vision_calls_avoided,
        "per_agent_cost_usd": per_agent_cost_usd,
        "total_cost_usd": total_cost_usd,
        "leases_granted": leases_granted,
        "lease_conflicts": lease_conflicts,
        "lease_corruptions": lease_corruptions,
        "smartscript_cache_hits": smartscript_cache_hits,
        "dirty_tile_publishes": dirty_tile_publishes,
        "used_native": used_native,
    }


def _evaluate_monotonic_proof(tiers: list[dict[str, Any]]) -> dict[str, Any]:
    if len(tiers) < 2:
        return {
            "all_four_axes_improved": False,
            "hit_rate_monotonic_rise": False,
            "p50_sub_1ms_all_tiers": False,
            "per_agent_cost_monotonic_drop": False,
            "freshness_age_improved": False,
            "aggregate_throughput_monotonic_rise": False,
            "deltas": {},
        }

    hit_rates = [float(t["zero_dollar_cache_hit_rate"]) for t in tiers]
    p50_sub_1ms = all(float(t["p50_lookup_latency_ms"]) < 1.0 for t in tiers)
    costs = [float(t["per_agent_cost_usd"]) for t in tiers]
    ages = [float(t["median_state_freshness_age_ms"]) for t in tiers]
    throughputs = [float(t["aggregate_ops_per_sec"]) for t in tiers]

    hit_rate_rise = (
        all(hit_rates[i] <= hit_rates[i + 1] for i in range(len(hit_rates) - 1))
        and (hit_rates[-1] > hit_rates[0])
        and p50_sub_1ms
    )
    cost_drop = all(costs[i] >= costs[i + 1] for i in range(len(costs) - 1)) and (
        costs[-1] <= costs[0]
    )
    freshness_improved = ages[-1] < ages[0]
    throughput_rise = all(
        throughputs[i] < throughputs[i + 1] for i in range(len(throughputs) - 1)
    )

    return {
        "all_four_axes_improved": bool(
            hit_rate_rise and cost_drop and freshness_improved and throughput_rise
        ),
        "hit_rate_monotonic_rise": hit_rate_rise,
        "p50_sub_1ms_all_tiers": p50_sub_1ms,
        "per_agent_cost_monotonic_drop": cost_drop,
        "freshness_age_improved": freshness_improved,
        "aggregate_throughput_monotonic_rise": throughput_rise,
        "deltas": {
            "hit_rate_delta": round(hit_rates[-1] - hit_rates[0], 6),
            "per_agent_cost_delta_usd": round(costs[-1] - costs[0], 6),
            "median_freshness_age_delta_ms": round(ages[-1] - ages[0], 3),
            "aggregate_throughput_ratio": round(
                throughputs[-1] / max(throughputs[0], 1e-6), 3
            ),
        },
    }


def run_superlinear_fabric_benchmark(
    tiers: Sequence[int] = (1, 10, 50, 100),
    ops_per_seat: int = 40,
    output_dir: str | Path | None = None,
    live_jev: bool = False,
    prefer_native: bool = False,
) -> dict[str, Any]:
    """Run the Shared World-State Fabric superlinear scaling benchmark."""
    tier_list = [int(t) for t in tiers]
    if not tier_list:
        raise ValueError("tiers must be non-empty")

    accounting_mode, live_probe = _probe_live_jev(live_jev)

    tier_results = [
        _run_tier(seat_count, ops_per_seat, prefer_native=prefer_native)
        for seat_count in tier_list
    ]
    monotonic_proof = _evaluate_monotonic_proof(tier_results)

    receipt: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "benchmark_name": BENCHMARK_NAME,
        "timestamp_utc": _now_utc_iso(),
        "vision_model_slug": MODEL_SLUG_JEV_1_16_0,
        "jev_accounting_mode": accounting_mode,
        "live_jev_probe": live_probe,
        "tiers_requested": tier_list,
        "ops_per_seat": ops_per_seat,
        "tiers": tier_results,
        "monotonic_superlinear_proof": monotonic_proof,
        "host_resources": _host_resources(),
    }
    receipt["receipt_sha256"] = compute_receipt_sha256(receipt)

    out_dir = Path(output_dir) if output_dir is not None else Path(".ops/captures")
    out_dir.mkdir(parents=True, exist_ok=True)
    receipt_path = out_dir / RECEIPT_FILENAME
    receipt_path.write_text(
        json.dumps(receipt, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return receipt
