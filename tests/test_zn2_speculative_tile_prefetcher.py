"""Behavioral tests for speculative dirty-tile prefetcher and pipeline integration."""

from __future__ import annotations

import ast
import concurrent.futures
from pathlib import Path

from fractalpus.world_fabric.dxgi_dirty_delta_pipeline import DxgiDirtyDeltaPipeline
from fractalpus.world_fabric.speculative_tile_prefetcher import (
    PrefetchHint,
    PressureLevel,
    PressureSnapshot,
    SpeculativeTilePrefetcher,
    default_host_pressure_probe,
)


def _fixed_probe(
    ram_ratio: float | None,
    cpu_ratio: float | None,
    *,
    source: str = "synthetic",
    degraded: bool = False,
):
    return lambda: PressureSnapshot(
        ram_used_ratio=ram_ratio,
        cpu_used_ratio=cpu_ratio,
        source=source,
        degraded=degraded,
    )


def _make_frame(width: int, height: int, fill: bytes, channels: int = 4) -> bytearray:
    assert len(fill) == channels
    return bytearray(fill * (width * height))


def _paint_rect(
    buf: bytearray,
    width: int,
    height: int,
    rx: int,
    ry: int,
    rw: int,
    rh: int,
    color: bytes,
    channels: int = 4,
) -> None:
    row_bytes = color * rw
    for y in range(ry, min(ry + rh, height)):
        start = (y * width + rx) * channels
        buf[start : start + rw * channels] = row_bytes


def test_adjacent_prediction_center_and_bounds():
    prefetcher = SpeculativeTilePrefetcher(pressure_probe=_fixed_probe(0.25, 0.20))

    # Interior tile (2, 2) on a 5x5 grid yields 4 cardinal + 4 diagonal neighbors.
    center = prefetcher.record_and_schedule(
        "seat-a",
        [(2, 2)],
        grid_cols=5,
        grid_rows=5,
        frame_version=1,
    )
    assert center.pressure_level == PressureLevel.NORMAL.value
    assert center.throttled is False
    assert center.suppressed_count == 0

    by_coord = {(h.tile_col, h.tile_row): h for h in center.scheduled}
    assert (2, 2) not in by_coord
    assert len(by_coord) == 8

    expected_cardinal = {(1, 2), (3, 2), (2, 1), (2, 3)}
    expected_diagonal = {(1, 1), (3, 1), (1, 3), (3, 3)}
    assert {c for c, h in by_coord.items() if h.reason == "adjacent_4"} == expected_cardinal
    assert {c for c, h in by_coord.items() if h.reason == "adjacent_8"} == expected_diagonal

    cardinal_priority = by_coord[(1, 2)].priority
    diagonal_priority = by_coord[(1, 1)].priority
    assert cardinal_priority > diagonal_priority

    # Corner tile (0, 0) excludes out-of-bounds coordinates and dirty self.
    corner = prefetcher.record_and_schedule(
        "seat-corner",
        [(0, 0)],
        grid_cols=4,
        grid_rows=4,
        frame_version=1,
    )
    corner_coords = {(h.tile_col, h.tile_row) for h in corner.scheduled}
    assert corner_coords == {(1, 0), (0, 1), (1, 1)}
    assert all(0 <= c < 4 and 0 <= r < 4 for c, r in corner_coords)

    # Edge tile (3, 1) on a 4x4 grid has 5 in-bounds neighbors.
    edge = prefetcher.record_and_schedule(
        "seat-edge",
        [(3, 1)],
        grid_cols=4,
        grid_rows=4,
        frame_version=1,
    )
    edge_coords = {(h.tile_col, h.tile_row) for h in edge.scheduled}
    assert edge_coords == {(2, 1), (3, 0), (3, 2), (2, 0), (2, 2)}


def test_motion_vector_prediction_priority():
    prefetcher = SpeculativeTilePrefetcher(pressure_probe=_fixed_probe(0.20, 0.15))

    # Frame 1 seeds centroid at (1, 1).
    first = prefetcher.record_and_schedule(
        "seat-motion",
        [(1, 1)],
        grid_cols=8,
        grid_rows=8,
        frame_version=1,
    )
    assert all(h.reason != "motion_vector" for h in first.scheduled)

    # Frame 2 shifts dirty tile by (+2, 0) to (3, 1) -> predicts (5, 1).
    second = prefetcher.record_and_schedule(
        "seat-motion",
        [(3, 1)],
        grid_cols=8,
        grid_rows=8,
        frame_version=2,
    )
    by_coord = {(h.tile_col, h.tile_row): h for h in second.scheduled}
    assert (5, 1) in by_coord
    motion_hint = by_coord[(5, 1)]
    assert motion_hint.reason == "motion_vector"

    adj4_hint = by_coord[(4, 1)]
    adj8_hint = by_coord[(4, 2)]
    assert adj4_hint.reason == "adjacent_4"
    assert adj8_hint.reason == "adjacent_8"
    assert motion_hint.priority > adj4_hint.priority > adj8_hint.priority
    assert second.scheduled[0].tile_col == 5
    assert second.scheduled[0].tile_row == 1


def test_queue_dedup_peek_drain_clear_and_callback():
    seen: list[tuple[str, int, int, int]] = []

    def flaky_callback(hint: PrefetchHint) -> None:
        seen.append((hint.seat_id, hint.tile_col, hint.tile_row, hint.frame_version))
        if hint.tile_col == 1 and hint.tile_row == 0:
            raise RuntimeError("transient prewarm failure")

    prefetcher = SpeculativeTilePrefetcher(
        pressure_probe=_fixed_probe(0.10, 0.10),
        prewarm_callback=flaky_callback,
    )

    # Frame 1 schedules adjacent_8 hint at (2, 1) and adjacent_4 at (1, 0).
    prefetcher.record_and_schedule(
        "seat-q",
        [(1, 1)],
        grid_cols=6,
        grid_rows=6,
        frame_version=1,
    )
    assert any(col == 1 and row == 0 for _, col, row, _ in seen)

    # Frame 2 moves dirty tile to (2, 1), upgrading (3, 1) to motion_vector and
    # refreshing existing (2, 1)-adjacent hints with newer frame_version.
    prefetcher.record_and_schedule(
        "seat-q",
        [(2, 1)],
        grid_cols=6,
        grid_rows=6,
        frame_version=2,
    )
    prefetcher.record_and_schedule(
        "seat-other",
        [(0, 0)],
        grid_cols=6,
        grid_rows=6,
        frame_version=1,
    )

    peeked = prefetcher.peek_hints(seat_id="seat-q")
    coords = [(h.tile_col, h.tile_row) for h in peeked]
    assert len(coords) == len(set(coords))

    # (3, 1) had adjacent_4 in frame 1 and motion_vector in frame 2; higher priority wins.
    hint_3_1 = next(h for h in peeked if (h.tile_col, h.tile_row) == (3, 1))
    assert hint_3_1.reason == "motion_vector"
    assert hint_3_1.frame_version == 2

    # peek_hints does not mutate the queue.
    assert len(prefetcher.peek_hints(seat_id="seat-q")) == len(peeked)

    # drain_hints respects seat_id and limit.
    drained_two = prefetcher.drain_hints(seat_id="seat-q", limit=2)
    assert len(drained_two) == 2
    assert drained_two[0].priority >= drained_two[1].priority
    assert len(prefetcher.peek_hints(seat_id="seat-q")) == len(peeked) - 2
    assert len(prefetcher.peek_hints(seat_id="seat-other")) == 3

    # clear_seat removes only the targeted seat.
    prefetcher.clear_seat("seat-q")
    assert prefetcher.peek_hints(seat_id="seat-q") == []
    assert len(prefetcher.peek_hints(seat_id="seat-other")) == 3

    # Re-scheduling same seat after clear_seat has no stale motion history.
    after_clear = prefetcher.record_and_schedule(
        "seat-q",
        [(4, 4)],
        grid_cols=6,
        grid_rows=6,
        frame_version=3,
    )
    assert all(h.reason != "motion_vector" for h in after_clear.scheduled)


def test_dynamic_backpressure_throttling_and_recovery():
    readings = iter(
        [
            PressureSnapshot(ram_used_ratio=0.30, cpu_used_ratio=0.25, source="sim"),
            PressureSnapshot(ram_used_ratio=0.82, cpu_used_ratio=0.30, source="sim"),
            PressureSnapshot(ram_used_ratio=0.95, cpu_used_ratio=0.40, source="sim"),
            PressureSnapshot(ram_used_ratio=0.35, cpu_used_ratio=0.20, source="sim"),
        ]
    )
    prefetcher = SpeculativeTilePrefetcher(
        pressure_probe=lambda: next(readings),
        elevated_ram_ratio=0.75,
        critical_ram_ratio=0.90,
        elevated_cpu_ratio=0.80,
        critical_cpu_ratio=0.92,
    )

    # Normal: both adjacent_4 and adjacent_8 are scheduled.
    normal = prefetcher.record_and_schedule(
        "seat-bp",
        [(2, 2)],
        grid_cols=5,
        grid_rows=5,
        frame_version=1,
    )
    assert normal.pressure_level == PressureLevel.NORMAL.value
    assert normal.throttled is False
    assert normal.suppressed_count == 0
    assert any(h.reason == "adjacent_8" for h in normal.scheduled)

    # Elevated: adjacent_8 suppressed, adjacent_4 retained.
    elevated = prefetcher.record_and_schedule(
        "seat-bp",
        [(2, 2)],
        grid_cols=5,
        grid_rows=5,
        frame_version=2,
    )
    assert elevated.pressure_level == PressureLevel.ELEVATED.value
    assert elevated.throttled is True
    assert elevated.suppressed_count == 4
    assert all(h.reason != "adjacent_8" for h in elevated.scheduled)
    assert {h.reason for h in elevated.scheduled} == {"adjacent_4"}

    # Critical: all speculative scheduling paused.
    critical = prefetcher.record_and_schedule(
        "seat-bp",
        [(2, 2)],
        grid_cols=5,
        grid_rows=5,
        frame_version=3,
    )
    assert critical.pressure_level == PressureLevel.CRITICAL.value
    assert critical.throttled is True
    assert critical.scheduled == ()
    assert critical.suppressed_count > 0

    # Recovery back to normal resumes scheduling and increments recovery_events.
    recovered = prefetcher.record_and_schedule(
        "seat-bp",
        [(2, 2)],
        grid_cols=5,
        grid_rows=5,
        frame_version=4,
    )
    assert recovered.pressure_level == PressureLevel.NORMAL.value
    assert recovered.throttled is False
    assert recovered.suppressed_count == 0
    assert any(h.reason == "adjacent_8" for h in recovered.scheduled)

    metrics = prefetcher.snapshot_metrics()
    assert metrics["recovery_events"] == 1
    assert metrics["throttle_events"] >= 2
    assert metrics["hints_suppressed"] >= critical.suppressed_count + elevated.suppressed_count


def test_fail_open_default_and_faulty_pressure_probes():
    snapshot = default_host_pressure_probe()
    assert isinstance(snapshot, PressureSnapshot)
    for ratio in (snapshot.ram_used_ratio, snapshot.cpu_used_ratio):
        assert ratio is None or (0.0 <= ratio <= 1.0)
    if snapshot.ram_used_ratio is None and snapshot.cpu_used_ratio is None:
        assert snapshot.degraded is True

    # Raising probe increments probe_errors and fails open.
    def raising_probe() -> PressureSnapshot:
        raise OSError("probe boom")

    raising_pf = SpeculativeTilePrefetcher(pressure_probe=raising_probe)
    res_raise = raising_pf.record_and_schedule(
        "seat-err",
        [(1, 1)],
        grid_cols=4,
        grid_rows=4,
        frame_version=1,
    )
    assert res_raise.pressure.degraded is True
    assert res_raise.pressure_level == PressureLevel.NORMAL.value
    assert len(res_raise.scheduled) == 8
    assert raising_pf.snapshot_metrics()["probe_errors"] == 1

    # Invalid return type increments probe_errors and fails open.
    invalid_pf = SpeculativeTilePrefetcher(pressure_probe=lambda: "not-a-snapshot")  # type: ignore[arg-type, return-value]
    res_invalid = invalid_pf.record_and_schedule(
        "seat-inv",
        [(1, 1)],
        grid_cols=4,
        grid_rows=4,
        frame_version=1,
    )
    assert res_invalid.pressure.degraded is True
    assert len(res_invalid.scheduled) == 8
    assert invalid_pf.snapshot_metrics()["probe_errors"] == 1

    # Valid degraded snapshot with None ratios does not increment probe_errors.
    degraded_pf = SpeculativeTilePrefetcher(
        pressure_probe=_fixed_probe(None, None, source="unavailable", degraded=True)
    )
    res_degraded = degraded_pf.record_and_schedule(
        "seat-deg",
        [(1, 1)],
        grid_cols=4,
        grid_rows=4,
        frame_version=1,
    )
    assert res_degraded.pressure.degraded is True
    assert res_degraded.pressure_level == PressureLevel.NORMAL.value
    assert degraded_pf.snapshot_metrics()["probe_errors"] == 0


def test_thread_safety_across_concurrent_seats():
    prefetcher = SpeculativeTilePrefetcher(pressure_probe=_fixed_probe(0.25, 0.25))
    seat_count = 8
    iterations = 15

    def worker(seat_idx: int) -> int:
        seat_id = f"seat-{seat_idx}"
        drained_total = 0
        for step in range(iterations):
            col = step % 6
            row = (step // 2) % 6
            prefetcher.record_and_schedule(
                seat_id,
                [(col, row)],
                grid_cols=6,
                grid_rows=6,
                frame_version=step + 1,
            )
            prefetcher.peek_hints(seat_id=seat_id)
            drained_total += len(prefetcher.drain_hints(seat_id=seat_id, limit=3))
            prefetcher.snapshot_metrics()
        return drained_total

    with concurrent.futures.ThreadPoolExecutor(max_workers=seat_count) as pool:
        results = list(pool.map(worker, range(seat_count)))

    metrics = prefetcher.snapshot_metrics()
    assert metrics["frames_recorded"] == seat_count * iterations
    assert metrics["hints_drained"] == sum(results)
    assert metrics["hints_scheduled"] >= metrics["hints_drained"] + metrics["pending_hints"]
    assert metrics["active_seats"] == seat_count


def test_pipeline_ingest_frame_integration():
    width, height, tile_size = 16, 16, 4

    # Default prefetcher is wired automatically.
    default_pipeline = DxgiDirtyDeltaPipeline(tile_size=tile_size)
    frame_a = _make_frame(width, height, b"\x10\x20\x30\xff")
    default_pipeline.ingest_frame("seat-1", frame_a, width, height)

    # Identical frame produces zero dirty tiles and does not add new tile hints.
    identical = default_pipeline.ingest_frame("seat-1", frame_a, width, height)
    assert identical.dirty_tiles == ()
    pf_metrics_after_identical = default_pipeline.snapshot_metrics()["prefetcher"]
    assert pf_metrics_after_identical["frames_recorded"] == 2
    assert "hints_scheduled" in pf_metrics_after_identical
    assert "pending_hints" in pf_metrics_after_identical

    # Injected prefetcher under critical pressure suppresses scheduling while ingest succeeds.
    pressured_pf = SpeculativeTilePrefetcher(
        pressure_probe=_fixed_probe(0.96, 0.95)
    )
    pipeline = DxgiDirtyDeltaPipeline(
        tile_size=tile_size,
        tile_prefetcher=pressured_pf,
    )
    base = _make_frame(width, height, b"\x00\x00\x00\xff")
    pipeline.ingest_frame("seat-p", base, width, height)

    changed = bytearray(base)
    _paint_rect(changed, width, height, 4, 4, 4, 4, b"\xff\x00\x00\xff")
    ingest = pipeline.ingest_frame(
        "seat-p",
        changed,
        width,
        height,
        dirty_rects=[(4, 4, 4, 4)],
    )
    assert ingest.dirty_tiles == ((1, 1),)

    metrics = pipeline.snapshot_metrics()
    pf_metrics = metrics["prefetcher"]
    assert pf_metrics["frames_recorded"] == 2
    assert pf_metrics["hints_scheduled"] == 0
    assert pf_metrics["hints_suppressed"] >= 8
    assert pf_metrics["last_pressure_level"] == PressureLevel.CRITICAL.value
    assert pf_metrics["pending_hints"] == 0


def test_no_invented_cap_symbols_in_prefetcher_module():
    source_path = (
        Path(__file__).resolve().parents[1]
        / "fractalpus"
        / "world_fabric"
        / "speculative_tile_prefetcher.py"
    )
    tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))
    forbidden_exact = {"MAX_WORKERS", "MAX_TABS", "MAX_SEATS"}
    forbidden_prefix = "HARD_CAP_"

    offenders: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            name = node.id
        elif isinstance(node, ast.Attribute):
            name = node.attr
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            name = node.name
        else:
            continue
        if name in forbidden_exact or name.startswith(forbidden_prefix):
            offenders.append(name)

    assert offenders == [], f"Unexpected invented cap symbols: {offenders}"
