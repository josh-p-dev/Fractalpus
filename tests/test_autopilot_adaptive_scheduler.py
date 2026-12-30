"""Tests for AdaptiveScheduler (Issue #4780)."""

from __future__ import annotations

import random
import threading
import time
from pathlib import Path

from fractalpus.autopilot.adaptive_scheduler import (
    AdaptiveScheduler,
    AdaptiveSchedulerConfig,
    get_process_rss_mb,
)


def test_backoff_progression_and_reset() -> None:
    sched = AdaptiveScheduler()
    assert sched.current_interval == 2.0
    assert sched.idle_streak == 0

    assert sched.record_idle() == 5.0
    assert sched.idle_streak == 1
    assert sched.record_idle() == 15.0
    assert sched.idle_streak == 2
    assert sched.record_idle() == 15.0  # clamped at max step
    assert sched.idle_streak == 3

    assert sched.record_activity() == 2.0
    assert sched.idle_streak == 0

    assert sched.record_tick(had_work=False) == 5.0
    assert sched.step(had_work=False) == 15.0
    assert sched.step(had_work=True) == 2.0


def test_jitter_is_bounded_symmetrically() -> None:
    cfg = AdaptiveSchedulerConfig(backoff_schedule=(2.0, 5.0, 15.0), jitter_ratio=0.9)
    # Clamped to 0.5 max.
    assert cfg.jitter_ratio == 0.5

    sched = AdaptiveScheduler(
        config=cfg,
        rng=random.Random(42),
        cpu_clock=lambda: 0.0,
        wall_clock=lambda: 10.0,
        rss_sampler=lambda: 10.0,
    )
    samples = [sched._effective_interval_seconds() for _ in range(100)]
    assert all(1.0 <= s <= 3.0 for s in samples)


def test_sub_50ms_event_driven_wake() -> None:
    sched = AdaptiveScheduler()
    # Drive to 15s idle interval.
    sched.record_idle()
    sched.record_idle()
    assert sched.current_interval == 15.0

    result_holder: list[object] = []
    started = threading.Event()

    def sleeper() -> None:
        started.set()
        result_holder.append(sched.wait())

    t = threading.Thread(target=sleeper, daemon=True)
    t.start()
    assert started.wait(timeout=1.0)
    time.sleep(0.05)

    t0 = time.monotonic()
    sched.notify("ipc_work")
    t.join(timeout=1.0)
    wake_latency = time.monotonic() - t0

    assert not t.is_alive()
    assert wake_latency < 0.05, f"Expected <50ms wake latency, got {wake_latency:.4f}s"
    wake_event = result_holder[0]
    assert wake_event.woken is True  # type: ignore[attr-defined]
    assert wake_event.stopped is False  # type: ignore[attr-defined]
    assert wake_event.reason == "ipc_work"  # type: ignore[attr-defined]
    assert sched.wake_count == 1
    assert sched.last_wake_reason == "ipc_work"


def test_watch_path_fs_change_wakes_promptly(tmp_path: Path) -> None:
    target = tmp_path / "trigger.flag"
    sched = AdaptiveScheduler(watch_paths=[target], watch_poll_interval=0.02)
    sched.record_idle()
    sched.record_idle()
    assert sched.current_interval == 15.0

    result_holder: list[object] = []
    started = threading.Event()

    def sleeper() -> None:
        started.set()
        result_holder.append(sched.wait())

    t = threading.Thread(target=sleeper, daemon=True)
    t.start()
    assert started.wait(timeout=1.0)
    time.sleep(0.05)

    t0 = time.monotonic()
    target.write_text("wake", encoding="utf-8")
    t.join(timeout=2.0)
    latency = time.monotonic() - t0

    assert not t.is_alive()
    assert latency < 0.5, f"Expected prompt fs-change wake, got {latency:.4f}s"
    wake_event = result_holder[0]
    assert wake_event.woken is True  # type: ignore[attr-defined]
    assert wake_event.reason == "fs_change"  # type: ignore[attr-defined]
    assert str(target) in wake_event.changed_paths  # type: ignore[attr-defined]


def test_idle_sleep_cpu_budget_under_2_pct() -> None:
    sched = AdaptiveScheduler()
    cpu_start = time.process_time()
    wall_start = time.monotonic()
    wake_event = sched.wait(timeout=0.35)
    wall_elapsed = time.monotonic() - wall_start
    cpu_elapsed = time.process_time() - cpu_start
    cpu_pct = (cpu_elapsed / wall_elapsed) * 100.0 if wall_elapsed > 0 else 0.0

    assert wake_event.woken is False
    assert wake_event.reason == "timeout"
    assert cpu_pct < 2.0, f"Expected <2% idle CPU, got {cpu_pct:.3f}%"


def test_self_throttle_guard_cpu_and_rss_and_recovery() -> None:
    wall = [0.0]
    cpu = [0.0]
    rss = [100.0]

    sched = AdaptiveScheduler(
        cpu_budget_pct=2.0,
        rss_soft_limit_mb=200.0,
        max_throttle_factor=4.0,
        wall_clock=lambda: wall[0],
        cpu_clock=lambda: cpu[0],
        rss_sampler=lambda: rss[0],
    )

    # Normal baseline.
    snap = sched.sample_resources()
    assert snap["throttled"] is False
    assert snap["throttle_factor"] == 1.0
    assert snap["effective_interval"] == 2.0

    # CPU spike: 6% CPU over 1.0s wall -> 3.0x throttle factor.
    wall[0] += 1.0
    cpu[0] += 0.06
    snap_cpu = sched.sample_resources()
    assert snap_cpu["throttled"] is True
    assert snap_cpu["throttle_factor"] == 3.0
    assert snap_cpu["effective_interval"] == 6.0

    # RSS spike beyond soft limit (800 MB vs 200 MB -> clamped to 4.0x).
    wall[0] += 1.0
    cpu[0] += 0.005  # 0.5% CPU (healthy)
    rss[0] = 800.0
    snap_rss = sched.sample_resources()
    assert snap_rss["throttled"] is True
    assert snap_rss["throttle_factor"] == 4.0
    assert snap_rss["effective_interval"] == 8.0

    # Recovery when pressure drops.
    wall[0] += 1.0
    cpu[0] += 0.005
    rss[0] = 100.0
    snap_ok = sched.sample_resources()
    assert snap_ok["throttled"] is False
    assert snap_ok["throttle_factor"] == 1.0
    assert snap_ok["effective_interval"] == 2.0

    full_snap = sched.snapshot()
    assert full_snap["throttled"] is False
    assert full_snap["throttle_factor"] == 1.0
    assert full_snap["rss_mb"] == 100.0


def test_cooperative_shutdown_and_context_manager() -> None:
    with AdaptiveScheduler() as sched:
        sched.record_idle()
        sched.record_idle()

        result_holder: list[object] = []
        started = threading.Event()

        def sleeper() -> None:
            started.set()
            result_holder.append(sched.wait())

        t = threading.Thread(target=sleeper, daemon=True)
        t.start()
        assert started.wait(timeout=1.0)
        time.sleep(0.05)

        t0 = time.monotonic()
        sched.stop("shutdown")
        t.join(timeout=1.0)
        latency = time.monotonic() - t0

        assert not t.is_alive()
        assert latency < 0.05, f"Expected <50ms stop latency, got {latency:.4f}s"
        ev = result_holder[0]
        assert ev.stopped is True  # type: ignore[attr-defined]
        assert ev.woken is True  # type: ignore[attr-defined]
        assert ev.reason == "shutdown"  # type: ignore[attr-defined]
        assert sched.is_stopped is True

    assert sched.is_stopped is True


def test_get_process_rss_mb_live() -> None:
    rss = get_process_rss_mb()
    assert rss is not None
    assert rss > 0.0
