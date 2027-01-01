"""XL-3 (#7440): 10->100+ reader shared world-state read-share benchmark.

Pure-Python 3.10+ stdlib harness comparing:
1. Naive per-reader snapshot/probe baseline.
2. Shared world-state read-share (single-flight coalesced snapshot + versioned
   monotonic cache/fan-out).

Measures real concurrent reader execution using ``threading.Barrier`` and
``ThreadPoolExecutor`` with zero pre-computed numbers and zero invented
concurrency caps.
"""

from __future__ import annotations

import argparse
import itertools
import json
import math
import sys
import threading
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0"
BENCHMARK_NAME = "xl3_world_state_bench"
VALID_PROVENANCES: tuple[str, ...] = ("synthetic_test", "dry_run", "live_execution")
DEFAULT_READER_COUNTS: tuple[int, ...] = (10, 25, 50, 100)


@dataclass(frozen=True)
class WorldSnapshot:
    """Immutable versioned world-state snapshot."""

    version: int
    captured_ns: int
    payload: dict[str, Any]


@dataclass(frozen=True)
class ReaderSample:
    """Measured outcome for a single concurrent reader."""

    reader_id: int
    version: int
    latency_ms: float
    staleness_ms: float


@dataclass(frozen=True)
class ModeMetrics:
    """Aggregate benchmark metrics for one execution mode at one scale tier."""

    mode: str
    reader_count: int
    source_fetches: int
    fetches_per_100_reads: float
    dedup_ratio: float
    wall_ms: float
    throughput_rps: float
    latency_p50_ms: float
    latency_p95_ms: float
    staleness_p50_ms: float
    staleness_p95_ms: float
    staleness_max_ms: float
    version_skew: int
    versions_monotonic: bool


@dataclass(frozen=True)
class ScaleTierComparison:
    """Side-by-side comparison of baseline vs shared mode at a reader count."""

    reader_count: int
    baseline: ModeMetrics
    shared: ModeMetrics
    speedup_factor: float
    cost_reduction_factor: float
    freshness_delta_p95_ms: float


@dataclass(frozen=True)
class BenchmarkReport:
    """Structured JSON-serializable report for XL-3 world-state bench."""

    schema_version: str
    benchmark: str
    provenance: str
    source_latency_ms: float
    cache_ttl_ms: float
    tiers: tuple[ScaleTierComparison, ...]
    summary: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        """Convert report to a plain JSON-serializable dictionary."""
        return asdict(self)


class SimulatedWorldSource:
    """Thread-safe world-state source with monotonic versioning."""

    def __init__(self, source_latency_ms: float = 5.0) -> None:
        if source_latency_ms < 0.0:
            raise ValueError("source_latency_ms must be >= 0")
        self._source_latency_s = source_latency_ms / 1000.0
        self._lock = threading.Lock()
        self._version = 0
        self._fetch_count = 0

    @property
    def fetch_count(self) -> int:
        with self._lock:
            return self._fetch_count

    @property
    def current_version(self) -> int:
        with self._lock:
            return self._version

    def fetch(self) -> WorldSnapshot:
        """Perform an underlying source probe/snapshot."""
        if self._source_latency_s > 0.0:
            time.sleep(self._source_latency_s)
        with self._lock:
            self._version += 1
            self._fetch_count += 1
            version = self._version
        return WorldSnapshot(
            version=version,
            captured_ns=time.perf_counter_ns(),
            payload={"epoch": version, "healthy": True},
        )


class SharedWorldStateCache:
    """Single-flight coalesced snapshot cache with monotonic version guarantee."""

    def __init__(self, source: SimulatedWorldSource, ttl_ms: float = 200.0) -> None:
        if ttl_ms < 0.0:
            raise ValueError("ttl_ms must be >= 0")
        self._source = source
        self._ttl_ns = int(ttl_ms * 1_000_000)
        self._cond = threading.Condition()
        self._cached: WorldSnapshot | None = None
        self._in_flight = False

    def _is_fresh(self, snap: WorldSnapshot, now_ns: int) -> bool:
        return (now_ns - snap.captured_ns) <= self._ttl_ns

    def read(self) -> WorldSnapshot:
        """Return a fresh shared snapshot, coalescing concurrent misses."""
        while True:
            with self._cond:
                now_ns = time.perf_counter_ns()
                if self._cached is not None and self._is_fresh(self._cached, now_ns):
                    return self._cached
                if self._in_flight:
                    self._cond.wait()
                    continue
                self._in_flight = True
                break

        try:
            snap = self._source.fetch()
        except BaseException:
            with self._cond:
                self._in_flight = False
                self._cond.notify_all()
            raise

        with self._cond:
            if self._cached is None or snap.version >= self._cached.version:
                self._cached = snap
            result = self._cached
            self._in_flight = False
            self._cond.notify_all()
            return result


def _percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (pct / 100.0) * (len(ordered) - 1)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return ordered[low]
    weight = rank - low
    return ordered[low] + (ordered[high] - ordered[low]) * weight


def _summarize_samples(
    mode: str,
    reader_count: int,
    source_fetches: int,
    wall_ms: float,
    samples: Sequence[ReaderSample],
) -> ModeMetrics:
    latencies = [s.latency_ms for s in samples]
    stalenesses = [s.staleness_ms for s in samples]
    versions = [s.version for s in samples]
    version_skew = (max(versions) - min(versions)) if versions else 0
    versions_monotonic = all(
        curr >= prev for prev, curr in itertools.pairwise(versions)
    )
    fetches_per_100 = (source_fetches / reader_count) * 100.0 if reader_count else 0.0
    dedup_ratio = (
        1.0 - (source_fetches / reader_count) if reader_count else 0.0
    )
    throughput = (reader_count / (wall_ms / 1000.0)) if wall_ms > 0.0 else 0.0
    return ModeMetrics(
        mode=mode,
        reader_count=reader_count,
        source_fetches=source_fetches,
        fetches_per_100_reads=round(fetches_per_100, 4),
        dedup_ratio=round(dedup_ratio, 6),
        wall_ms=round(wall_ms, 4),
        throughput_rps=round(throughput, 2),
        latency_p50_ms=round(_percentile(latencies, 50.0), 4),
        latency_p95_ms=round(_percentile(latencies, 95.0), 4),
        staleness_p50_ms=round(_percentile(stalenesses, 50.0), 4),
        staleness_p95_ms=round(_percentile(stalenesses, 95.0), 4),
        staleness_max_ms=round(max(stalenesses, default=0.0), 4),
        version_skew=version_skew,
        versions_monotonic=versions_monotonic,
    )


def _run_concurrent_mode(
    mode: str,
    reader_count: int,
    read_fn: Any,
    source: SimulatedWorldSource,
) -> ModeMetrics:
    if reader_count < 1:
        raise ValueError("reader_count must be >= 1")
    barrier = threading.Barrier(reader_count)
    samples: list[ReaderSample] = []
    samples_lock = threading.Lock()

    def _worker(reader_id: int) -> None:
        barrier.wait()
        start_ns = time.perf_counter_ns()
        snap: WorldSnapshot = read_fn()
        end_ns = time.perf_counter_ns()
        latency_ms = max(0.0, (end_ns - start_ns) / 1_000_000.0)
        staleness_ms = max(0.0, (end_ns - snap.captured_ns) / 1_000_000.0)
        with samples_lock:
            samples.append(
                ReaderSample(
                    reader_id=reader_id,
                    version=snap.version,
                    latency_ms=latency_ms,
                    staleness_ms=staleness_ms,
                )
            )

    wall_start = time.perf_counter_ns()
    with ThreadPoolExecutor(max_workers=reader_count) as pool:
        futures = [pool.submit(_worker, i) for i in range(reader_count)]
        for fut in futures:
            fut.result()
    wall_ms = max(0.0, (time.perf_counter_ns() - wall_start) / 1_000_000.0)
    samples.sort(key=lambda s: s.version)
    return _summarize_samples(
        mode=mode,
        reader_count=reader_count,
        source_fetches=source.fetch_count,
        wall_ms=wall_ms,
        samples=samples,
    )


def run_tier(
    reader_count: int,
    *,
    source_latency_ms: float = 5.0,
    cache_ttl_ms: float = 200.0,
) -> ScaleTierComparison:
    """Run naive baseline vs shared read-share at a single reader count."""
    baseline_source = SimulatedWorldSource(source_latency_ms=source_latency_ms)
    baseline = _run_concurrent_mode(
        mode="baseline_per_reader",
        reader_count=reader_count,
        read_fn=baseline_source.fetch,
        source=baseline_source,
    )

    shared_source = SimulatedWorldSource(source_latency_ms=source_latency_ms)
    shared_cache = SharedWorldStateCache(source=shared_source, ttl_ms=cache_ttl_ms)
    shared = _run_concurrent_mode(
        mode="shared_single_flight",
        reader_count=reader_count,
        read_fn=shared_cache.read,
        source=shared_source,
    )

    speedup = (baseline.wall_ms / shared.wall_ms) if shared.wall_ms > 0.0 else 0.0
    cost_reduction = (
        (baseline.source_fetches / shared.source_fetches)
        if shared.source_fetches > 0
        else 0.0
    )
    freshness_delta = shared.staleness_p95_ms - baseline.staleness_p95_ms
    return ScaleTierComparison(
        reader_count=reader_count,
        baseline=baseline,
        shared=shared,
        speedup_factor=round(speedup, 4),
        cost_reduction_factor=round(cost_reduction, 4),
        freshness_delta_p95_ms=round(freshness_delta, 4),
    )


def run_benchmark(
    reader_counts: Sequence[int] = DEFAULT_READER_COUNTS,
    *,
    source_latency_ms: float = 5.0,
    cache_ttl_ms: float = 200.0,
    provenance: str = "synthetic_test",
) -> BenchmarkReport:
    """Run the full 10->100+ reader shared world-state benchmark."""
    if provenance not in VALID_PROVENANCES:
        raise ValueError(
            f"invalid provenance {provenance!r}; expected one of {VALID_PROVENANCES}"
        )
    if not reader_counts:
        raise ValueError("reader_counts must be non-empty")

    tiers = tuple(
        run_tier(
            count,
            source_latency_ms=source_latency_ms,
            cache_ttl_ms=cache_ttl_ms,
        )
        for count in reader_counts
    )
    total_baseline_fetches = sum(t.baseline.source_fetches for t in tiers)
    total_shared_fetches = sum(t.shared.source_fetches for t in tiers)
    overall_cost_reduction = (
        total_baseline_fetches / total_shared_fetches
        if total_shared_fetches > 0
        else 0.0
    )
    summary = {
        "tier_count": len(tiers),
        "max_readers_tested": max(t.reader_count for t in tiers),
        "total_baseline_fetches": total_baseline_fetches,
        "total_shared_fetches": total_shared_fetches,
        "overall_cost_reduction_factor": round(overall_cost_reduction, 4),
        "all_versions_monotonic": all(
            t.baseline.versions_monotonic and t.shared.versions_monotonic
            for t in tiers
        ),
    }
    return BenchmarkReport(
        schema_version=SCHEMA_VERSION,
        benchmark=BENCHMARK_NAME,
        provenance=provenance,
        source_latency_ms=source_latency_ms,
        cache_ttl_ms=cache_ttl_ms,
        tiers=tiers,
        summary=summary,
    )


def _parse_reader_counts(raw: str) -> list[int]:
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if not parts:
        raise argparse.ArgumentTypeError("reader counts must be non-empty")
    counts = [int(p) for p in parts]
    if any(c < 1 for c in counts):
        raise argparse.ArgumentTypeError("all reader counts must be >= 1")
    return counts


def build_parser() -> argparse.ArgumentParser:
    """Build CLI argument parser for world_state_bench."""
    parser = argparse.ArgumentParser(
        prog="world_state_bench",
        description="XL-3 10->100+ reader shared world-state read-share benchmark.",
    )
    parser.add_argument(
        "--readers",
        type=_parse_reader_counts,
        default=list(DEFAULT_READER_COUNTS),
        help="Comma-separated reader counts (default: 10,25,50,100).",
    )
    parser.add_argument(
        "--source-latency-ms",
        type=float,
        default=5.0,
        help="Simulated per-fetch source latency in ms (default: 5.0).",
    )
    parser.add_argument(
        "--cache-ttl-ms",
        type=float,
        default=200.0,
        help="Shared cache freshness TTL in ms (default: 200.0).",
    )
    parser.add_argument(
        "--provenance",
        choices=VALID_PROVENANCES,
        default="synthetic_test",
        help="Canonical provenance tag for report honesty.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional path to write JSON report.",
    )
    parser.add_argument(
        "--pretty",
        action="store_true",
        help="Pretty-print JSON output.",
    )
    parser.add_argument(
        "--superlinear",
        action="store_true",
        help="Delegate to YO-1 multi-seat superlinear scaling benchmark.",
    )
    return parser


def run_superlinear_seat_bench(
    seat_tiers: Sequence[int] = DEFAULT_READER_COUNTS,
    *,
    frame_count: int = 3,
    tile_count: int = 64,
    dirty_tile_ratio: float = 0.25,
    source_latency_ms: float = 2.0,
    cache_ttl_ms: float = 250.0,
    provenance: str = "synthetic_test",
    is_live_measurement: bool = False,
) -> Any:
    """Delegate to the YO-1 multi-seat superlinear scaling benchmark harness."""
    from fractalpus.crucible_gen4.multi_seat_superlinear_bench import (
        run_multi_seat_superlinear_bench,
    )

    return run_multi_seat_superlinear_bench(
        seat_tiers=seat_tiers,
        frame_count=frame_count,
        tile_count=tile_count,
        dirty_tile_ratio=dirty_tile_ratio,
        source_latency_ms=source_latency_ms,
        cache_ttl_ms=cache_ttl_ms,
        provenance=provenance,
        is_live_measurement=is_live_measurement,
    )


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint returning exit code 0 on success."""
    args = build_parser().parse_args(argv)
    if args.superlinear:
        report: Any = run_superlinear_seat_bench(
            seat_tiers=args.readers,
            source_latency_ms=args.source_latency_ms,
            cache_ttl_ms=args.cache_ttl_ms,
            provenance=args.provenance,
        )
    else:
        report = run_benchmark(
            reader_counts=args.readers,
            source_latency_ms=args.source_latency_ms,
            cache_ttl_ms=args.cache_ttl_ms,
            provenance=args.provenance,
        )
    indent = 2 if args.pretty else None
    payload = json.dumps(report.to_dict(), indent=indent, sort_keys=True)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(payload + "\n", encoding="utf-8")
    sys.stdout.write(payload + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
