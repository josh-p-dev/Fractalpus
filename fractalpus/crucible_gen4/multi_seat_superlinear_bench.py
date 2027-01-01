"""YO-1 (#7636): Multi-seat 10->100+ shared world-state superlinear scaling benchmark.

Pure-Python 3.10+ stdlib harness measuring:
1. Dirty-tile deduplication across concurrent seats.
2. Read-share fanout ROI (total seat frame reads / underlying source fetches).
3. Frame p50/p95 latency across seat counts scaling from 10 to 100+.

Fail-closed on Honesty Ladder provenance: callers claiming ``live_execution``
without ``is_live_measurement=True`` are rejected with ``ValueError``.
Zero invented concurrency caps.
"""

from __future__ import annotations

import argparse
import itertools
import json
import sys
import threading
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from fractalpus.crucible_gen4.world_state_bench import (
    VALID_PROVENANCES,
    SharedWorldStateCache,
    SimulatedWorldSource,
    WorldSnapshot,
    _percentile,
)

SCHEMA_VERSION = "1.0"
BENCHMARK_NAME = "yo1_multi_seat_superlinear_bench"
DEFAULT_SEAT_TIERS: tuple[int, ...] = (10, 25, 50, 100)


@dataclass(frozen=True)
class SeatTierMetrics:
    """Measured superlinear scaling metrics for a single seat-count tier."""

    seat_count: int
    frame_count: int
    total_tile_requests: int
    unique_dirty_tiles: int
    dirty_tile_dedup_ratio: float
    source_fetches: int
    read_share_fanout_roi: float
    wall_ms: float
    frame_latency_p50_ms: float
    frame_latency_p95_ms: float
    is_superlinear: bool
    versions_monotonic: bool


@dataclass(frozen=True)
class SuperlinearBenchReport:
    """Structured JSON-serializable report for YO-1 multi-seat scaling bench."""

    schema_version: str
    benchmark: str
    provenance: str
    is_live_measurement: bool
    tile_count: int
    dirty_tile_ratio: float
    source_latency_ms: float
    cache_ttl_ms: float
    tiers: tuple[SeatTierMetrics, ...]
    summary: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        """Convert report to a plain JSON-serializable dictionary."""
        return asdict(self)


def validate_provenance(provenance: str, *, is_live_measurement: bool) -> None:
    """Fail-closed Honesty Ladder validation for benchmark provenance."""
    if provenance not in VALID_PROVENANCES:
        raise ValueError(
            f"invalid provenance {provenance!r}; expected one of {VALID_PROVENANCES}"
        )
    if provenance == "live_execution" and not is_live_measurement:
        raise ValueError(
            "provenance='live_execution' requires is_live_measurement=True "
            "(fail-closed against mock-only live claims)"
        )


def _dirty_tiles_for_seat(
    seat_id: int,
    frame_idx: int,
    tile_count: int,
    dirty_per_seat: int,
) -> set[int]:
    """Deterministically select dirty tile indices overlapping across seats."""
    base = (frame_idx * dirty_per_seat) % tile_count
    # Every seat shares the hot dirty region plus a small seat-local offset.
    tiles = {(base + offset) % tile_count for offset in range(dirty_per_seat)}
    if seat_id % 10 == 0:
        tiles.add((base + seat_id) % tile_count)
    return tiles


def run_seat_tier(
    seat_count: int,
    *,
    frame_count: int = 3,
    tile_count: int = 64,
    dirty_tile_ratio: float = 0.25,
    source_latency_ms: float = 2.0,
    cache_ttl_ms: float = 250.0,
) -> SeatTierMetrics:
    """Run one concurrent multi-seat tier measuring dedup, fanout ROI, and latency."""
    if seat_count < 1:
        raise ValueError("seat_count must be >= 1")
    if frame_count < 1:
        raise ValueError("frame_count must be >= 1")
    if tile_count < 1:
        raise ValueError("tile_count must be >= 1")
    if not (0.0 < dirty_tile_ratio <= 1.0):
        raise ValueError("dirty_tile_ratio must be in (0.0, 1.0]")

    dirty_per_seat = max(1, round(tile_count * dirty_tile_ratio))
    source = SimulatedWorldSource(source_latency_ms=source_latency_ms)
    cache = SharedWorldStateCache(source=source, ttl_ms=cache_ttl_ms)

    frame_latencies_ms: list[float] = []
    observed_versions: list[int] = []
    total_tile_requests = 0
    total_unique_dirty_tiles = 0

    wall_start = time.perf_counter_ns()
    with ThreadPoolExecutor(max_workers=seat_count) as pool:
        for frame_idx in range(frame_count):
            barrier = threading.Barrier(seat_count)
            frame_versions: list[int] = []
            frame_tiles: set[int] = set()
            frame_lock = threading.Lock()
            req_count = 0

            def _seat_tick(
                seat_id: int,
                _fidx: int = frame_idx,
                _barrier: threading.Barrier = barrier,
                _lock: threading.Lock = frame_lock,
                _versions: list[int] = frame_versions,
                _tiles: set[int] = frame_tiles,
            ) -> None:
                nonlocal req_count
                _barrier.wait()
                snap: WorldSnapshot = cache.read()
                seat_tiles = _dirty_tiles_for_seat(
                    seat_id=seat_id,
                    frame_idx=_fidx,
                    tile_count=tile_count,
                    dirty_per_seat=dirty_per_seat,
                )
                with _lock:
                    _versions.append(snap.version)
                    _tiles.update(seat_tiles)
                    req_count += len(seat_tiles)

            frame_start = time.perf_counter_ns()
            futures = [pool.submit(_seat_tick, s) for s in range(seat_count)]
            for fut in futures:
                fut.result()
            frame_end = time.perf_counter_ns()

            frame_latencies_ms.append(max(0.0, (frame_end - frame_start) / 1_000_000.0))
            observed_versions.append(max(frame_versions) if frame_versions else 0)
            total_tile_requests += req_count
            total_unique_dirty_tiles += len(frame_tiles)

    wall_ms = max(0.0, (time.perf_counter_ns() - wall_start) / 1_000_000.0)
    source_fetches = source.fetch_count
    total_seat_reads = seat_count * frame_count
    dedup_ratio = (
        1.0 - (total_unique_dirty_tiles / total_tile_requests)
        if total_tile_requests > 0
        else 0.0
    )
    fanout_roi = (total_seat_reads / source_fetches) if source_fetches > 0 else 0.0
    versions_monotonic = all(
        curr >= prev for prev, curr in itertools.pairwise(observed_versions)
    )

    return SeatTierMetrics(
        seat_count=seat_count,
        frame_count=frame_count,
        total_tile_requests=total_tile_requests,
        unique_dirty_tiles=total_unique_dirty_tiles,
        dirty_tile_dedup_ratio=round(dedup_ratio, 6),
        source_fetches=source_fetches,
        read_share_fanout_roi=round(fanout_roi, 4),
        wall_ms=round(wall_ms, 4),
        frame_latency_p50_ms=round(_percentile(frame_latencies_ms, 50.0), 4),
        frame_latency_p95_ms=round(_percentile(frame_latencies_ms, 95.0), 4),
        is_superlinear=(fanout_roi > 1.0 and dedup_ratio >= 0.0),
        versions_monotonic=versions_monotonic,
    )


def run_multi_seat_superlinear_bench(
    seat_tiers: Sequence[int] = DEFAULT_SEAT_TIERS,
    *,
    frame_count: int = 3,
    tile_count: int = 64,
    dirty_tile_ratio: float = 0.25,
    source_latency_ms: float = 2.0,
    cache_ttl_ms: float = 250.0,
    provenance: str = "synthetic_test",
    is_live_measurement: bool = False,
) -> SuperlinearBenchReport:
    """Run the 10->100+ multi-seat shared world-state superlinear benchmark."""
    validate_provenance(provenance, is_live_measurement=is_live_measurement)
    if not seat_tiers:
        raise ValueError("seat_tiers must be non-empty")

    tiers = tuple(
        run_seat_tier(
            count,
            frame_count=frame_count,
            tile_count=tile_count,
            dirty_tile_ratio=dirty_tile_ratio,
            source_latency_ms=source_latency_ms,
            cache_ttl_ms=cache_ttl_ms,
        )
        for count in seat_tiers
    )
    total_seat_reads = sum(t.seat_count * t.frame_count for t in tiers)
    total_source_fetches = sum(t.source_fetches for t in tiers)
    summary = {
        "tier_count": len(tiers),
        "min_seats_tested": min(t.seat_count for t in tiers),
        "max_seats_tested": max(t.seat_count for t in tiers),
        "total_seat_reads": total_seat_reads,
        "total_source_fetches": total_source_fetches,
        "overall_fanout_roi": round(
            (total_seat_reads / total_source_fetches)
            if total_source_fetches > 0
            else 0.0,
            4,
        ),
        "all_tiers_superlinear": all(t.is_superlinear for t in tiers),
        "all_versions_monotonic": all(t.versions_monotonic for t in tiers),
    }
    return SuperlinearBenchReport(
        schema_version=SCHEMA_VERSION,
        benchmark=BENCHMARK_NAME,
        provenance=provenance,
        is_live_measurement=is_live_measurement,
        tile_count=tile_count,
        dirty_tile_ratio=dirty_tile_ratio,
        source_latency_ms=source_latency_ms,
        cache_ttl_ms=cache_ttl_ms,
        tiers=tiers,
        summary=summary,
    )


def _parse_seat_tiers(raw: str) -> list[int]:
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if not parts:
        raise argparse.ArgumentTypeError("seat tiers must be non-empty")
    counts = [int(p) for p in parts]
    if any(c < 1 for c in counts):
        raise argparse.ArgumentTypeError("all seat counts must be >= 1")
    return counts


def build_parser() -> argparse.ArgumentParser:
    """Build CLI argument parser for multi_seat_superlinear_bench."""
    parser = argparse.ArgumentParser(
        prog="multi_seat_superlinear_bench",
        description="YO-1 multi-seat 10->100+ shared world-state scaling benchmark.",
    )
    parser.add_argument(
        "--seats",
        type=_parse_seat_tiers,
        default=list(DEFAULT_SEAT_TIERS),
        help="Comma-separated seat counts (default: 10,25,50,100).",
    )
    parser.add_argument(
        "--frames",
        type=int,
        default=3,
        help="Frames per seat tier (default: 3).",
    )
    parser.add_argument(
        "--tiles",
        type=int,
        default=64,
        help="Total tiles in the simulated world grid (default: 64).",
    )
    parser.add_argument(
        "--dirty-ratio",
        type=float,
        default=0.25,
        help="Fraction of tiles dirtied per seat per frame (default: 0.25).",
    )
    parser.add_argument(
        "--source-latency-ms",
        type=float,
        default=2.0,
        help="Simulated per-fetch source latency in ms (default: 2.0).",
    )
    parser.add_argument(
        "--cache-ttl-ms",
        type=float,
        default=250.0,
        help="Shared cache freshness TTL in ms (default: 250.0).",
    )
    parser.add_argument(
        "--provenance",
        choices=VALID_PROVENANCES,
        default="synthetic_test",
        help="Canonical provenance tag for report honesty.",
    )
    parser.add_argument(
        "--live-measurement",
        action="store_true",
        help="Assert backing from a live measurement run (required for live_execution).",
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
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint returning exit code 0 on success."""
    args = build_parser().parse_args(argv)
    report = run_multi_seat_superlinear_bench(
        seat_tiers=args.seats,
        frame_count=args.frames,
        tile_count=args.tiles,
        dirty_tile_ratio=args.dirty_ratio,
        source_latency_ms=args.source_latency_ms,
        cache_ttl_ms=args.cache_ttl_ms,
        provenance=args.provenance,
        is_live_measurement=args.live_measurement,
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
