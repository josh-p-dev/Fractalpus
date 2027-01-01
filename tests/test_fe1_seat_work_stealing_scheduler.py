"""Adversarial pytest suite for FE1 cross-OS seat work-stealing scheduler."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from fractalpus.desktop_pool.seat_leak_detector import (
    SeatHealthSnapshot,
    apply_leak_report_to_scheduler,
    detect_seat_leaks,
    normalize_os_family,
)
from fractalpus.desktop_pool.seat_work_stealing_scheduler import (
    SeatQueueState,
    SeatUnavailableError,
    SeatWorkItem,
    SeatWorkStealingScheduler,
    StealEvent,
    WorkStealingReport,
)


def _assert_utc_z_iso(ts: str) -> None:
    """Assert ``ts`` is a valid UTC ISO-8601 timestamp ending with 'Z'."""
    assert isinstance(ts, str) and ts.endswith("Z"), f"Expected UTC 'Z' suffix, got {ts!r}"
    parsed = datetime.fromisoformat(ts[:-1] + "+00:00")
    assert parsed.tzinfo is not None
    assert parsed.utcoffset() == timezone.utc.utcoffset(parsed)


def _all_queued_ids(scheduler: SeatWorkStealingScheduler, seat_ids: list[str]) -> list[str]:
    ids: list[str] = []
    for seat_id in seat_ids:
        ids.extend(item.task_id for item in scheduler.get_seat_queue(seat_id))
    return ids


def test_twenty_tasks_on_seat_a_auto_steal_across_b_c_d() -> None:
    scheduler = SeatWorkStealingScheduler()
    seats = ["A", "B", "C", "D"]
    for seat_id in seats:
        scheduler.register_seat(seat_id, os_family="linux")

    expected_ids = [f"task-{i:02d}" for i in range(20)]
    for task_id in expected_ids:
        decision = scheduler.enqueue(task_id, seat_id="A", auto_rebalance=True)
        assert decision.accepted is True
        assert decision.seat_id == "A"
        assert decision.task_id == task_id

    assert scheduler.stolen_count > 0
    for thief in ("B", "C", "D"):
        thief_state = scheduler.get_seat_state(thief)
        assert thief_state.stolen_in_count > 0
        assert thief_state.queue_depth > 0

    depths = [scheduler.get_seat_state(s).queue_depth for s in seats]
    assert max(depths) - min(depths) <= 1

    queued_ids = _all_queued_ids(scheduler, seats)
    assert len(queued_ids) == len(expected_ids)
    assert len(set(queued_ids)) == len(expected_ids)
    assert set(queued_ids) == set(expected_ids)

    history = scheduler.steal_history
    assert len(history) == scheduler.stolen_count
    assert all(isinstance(ev, StealEvent) for ev in history)
    stolen_task_ids = {ev.task_id for ev in history}
    for thief in ("B", "C", "D"):
        thief_queue_ids = {item.task_id for item in scheduler.get_seat_queue(thief)}
        assert thief_queue_ids.issubset(stolen_task_ids)


def test_explicit_tail_steal_and_fifo_pop_order() -> None:
    scheduler = SeatWorkStealingScheduler()
    scheduler.register_seat("A", os_family="windows")
    scheduler.register_seat("B", os_family="linux")

    for i in range(5):
        scheduler.enqueue(f"t{i}", seat_id="A", auto_rebalance=False)

    assert [item.task_id for item in scheduler.get_seat_queue("A")] == [
        "t0",
        "t1",
        "t2",
        "t3",
        "t4",
    ]
    assert scheduler.get_seat_queue("B") == []

    # Steal must take the tail ('t4'), not the head ('t0').
    event = scheduler.steal_for("B")
    assert event is not None
    assert event.task_id == "t4"
    assert event.donor_seat_id == "A"
    assert event.thief_seat_id == "B"
    assert event.donor_remaining_depth == 4
    assert event.thief_new_depth == 1
    assert [item.task_id for item in scheduler.get_seat_queue("A")] == [
        "t0",
        "t1",
        "t2",
        "t3",
    ]

    # pop_next pops FIFO from the head of A.
    first_a = scheduler.pop_next("A", auto_steal=False)
    assert first_a is not None and first_a.task_id == "t0"

    # Drain B so it is idle again, verify auto_steal=False returns None.
    b_item = scheduler.pop_next("B", auto_steal=False)
    assert b_item is not None and b_item.task_id == "t4"
    assert scheduler.pop_next("B", auto_steal=False) is None

    # Now pop_next("B", auto_steal=True) steals tail ('t3') from A and returns it.
    stolen_b = scheduler.pop_next("B", auto_steal=True)
    assert stolen_b is not None and stolen_b.task_id == "t3"
    assert [item.task_id for item in scheduler.get_seat_queue("A")] == ["t1", "t2"]


def test_leak_detector_monotonic_leak_drains_and_refuses_seat_c() -> None:
    scheduler = SeatWorkStealingScheduler()
    seats = ["A", "B", "C", "D"]
    for seat_id in seats:
        scheduler.register_seat(seat_id, os_family="macos")

    # Queue tasks directly onto C and healthy seats without rebalancing first.
    c_tasks = [f"c-task-{i}" for i in range(6)]
    for tid in c_tasks:
        scheduler.enqueue(tid, seat_id="C", auto_rebalance=False)
    scheduler.enqueue("a-task-0", seat_id="A", auto_rebalance=False)
    scheduler.enqueue("b-task-0", seat_id="B", auto_rebalance=False)

    expected_all = set(c_tasks) | {"a-task-0", "b-task-0"}

    snapshots = [
        SeatHealthSnapshot(
            seat_id="A",
            os_family="macos",
            pid=101,
            handle_count=50,
            memory_mb=120.0,
            opened_utc="2027-01-01T00:00:00Z",
            pid_alive=True,
            observed_utc="2027-01-01T00:01:00Z",
        ),
        SeatHealthSnapshot(
            seat_id="B",
            os_family="macos",
            pid=102,
            handle_count=55,
            memory_mb=130.0,
            opened_utc="2027-01-01T00:00:00Z",
            pid_alive=True,
            observed_utc="2027-01-01T00:01:00Z",
        ),
        SeatHealthSnapshot(
            seat_id="C",
            os_family="macos",
            pid=103,
            handle_count=100,
            memory_mb=200.0,
            opened_utc="2027-01-01T00:00:00Z",
            pid_alive=True,
            observed_utc="2027-01-01T00:01:00Z",
        ),
        SeatHealthSnapshot(
            seat_id="C",
            os_family="macos",
            pid=103,
            handle_count=125,
            memory_mb=260.0,
            opened_utc="2027-01-01T00:00:00Z",
            pid_alive=True,
            observed_utc="2027-01-01T00:02:00Z",
        ),
        SeatHealthSnapshot(
            seat_id="C",
            os_family="macos",
            pid=103,
            handle_count=150,
            memory_mb=330.0,
            opened_utc="2027-01-01T00:00:00Z",
            pid_alive=True,
            observed_utc="2027-01-01T00:03:00Z",
        ),
        SeatHealthSnapshot(
            seat_id="D",
            os_family="macos",
            pid=104,
            handle_count=48,
            memory_mb=110.0,
            opened_utc="2027-01-01T00:00:00Z",
            pid_alive=True,
            observed_utc="2027-01-01T00:01:00Z",
        ),
    ]

    leak_report = detect_seat_leaks(snapshots)
    assert leak_report.leaks_detected is True
    assert "C" in leak_report.leaking_seat_ids

    ws_report = apply_leak_report_to_scheduler(leak_report, scheduler, drain_queued=True)
    assert isinstance(ws_report, WorkStealingReport)
    assert "C" in ws_report.leaked_seat_ids
    assert scheduler.get_seat_state("C").healthy is False
    assert scheduler.get_seat_state("C").leaked is True
    assert scheduler.get_seat_queue("C") == []
    assert scheduler.drained_count == len(c_tasks)

    # All tasks conserved with zero duplicates across healthy seats.
    remaining = _all_queued_ids(scheduler, seats)
    assert len(remaining) == len(expected_all)
    assert len(set(remaining)) == len(expected_all)
    assert set(remaining) == expected_all

    # Explicit operations on leaked Seat C must raise SeatUnavailableError.
    with pytest.raises(SeatUnavailableError):
        scheduler.enqueue("blocked-enq", seat_id="C")
    with pytest.raises(SeatUnavailableError):
        scheduler.steal_for("C")
    with pytest.raises(SeatUnavailableError):
        scheduler.pop_next("C")
    assert scheduler.refused_count == 3

    # Auto-routed enqueue and rebalance must never place work onto Seat C.
    for i in range(12):
        decision = scheduler.enqueue(f"post-leak-{i}", auto_rebalance=True)
        assert decision.seat_id != "C"
    scheduler.rebalance()
    assert scheduler.get_seat_queue("C") == []


def test_leak_detector_orphaned_dead_pid_drained_and_refused() -> None:
    scheduler = SeatWorkStealingScheduler()
    scheduler.register_seat("A", os_family="win32")
    scheduler.register_seat("ORPHAN", os_family="win32")

    scheduler.enqueue("orph-0", seat_id="ORPHAN", auto_rebalance=False)
    scheduler.enqueue("orph-1", seat_id="ORPHAN", auto_rebalance=False)

    leak_report = detect_seat_leaks(
        [
            SeatHealthSnapshot(
                seat_id="A",
                os_family="win32",
                pid=200,
                handle_count=40,
                memory_mb=100.0,
                opened_utc="2027-01-01T00:00:00Z",
                pid_alive=True,
                observed_utc="2027-01-01T00:01:00Z",
            ),
            SeatHealthSnapshot(
                seat_id="ORPHAN",
                os_family="win32",
                pid=999,
                handle_count=40,
                memory_mb=100.0,
                opened_utc="2027-01-01T00:00:00Z",
                pid_alive=False,
                observed_utc="2027-01-01T00:01:00Z",
            ),
        ]
    )
    assert "ORPHAN" in leak_report.orphaned_seat_ids

    ws_report = apply_leak_report_to_scheduler(leak_report, scheduler, drain_queued=True)
    assert "ORPHAN" in ws_report.orphaned_seat_ids
    orphan_state = scheduler.get_seat_state("ORPHAN")
    assert orphan_state.orphaned is True
    assert orphan_state.leaked is True
    assert orphan_state.healthy is False
    assert scheduler.get_seat_queue("ORPHAN") == []

    a_ids = [item.task_id for item in scheduler.get_seat_queue("A")]
    assert set(a_ids) == {"orph-0", "orph-1"}

    with pytest.raises(SeatUnavailableError):
        scheduler.enqueue("nope", seat_id="ORPHAN")
    with pytest.raises(SeatUnavailableError):
        scheduler.steal_for("ORPHAN")
    with pytest.raises(SeatUnavailableError):
        scheduler.pop_next("ORPHAN")


def test_apply_leak_report_rejects_invalid_scheduler() -> None:
    leak_report = detect_seat_leaks([])
    for invalid in (None, {}, object(), "not-a-scheduler"):
        with pytest.raises(TypeError):
            apply_leak_report_to_scheduler(leak_report, invalid)


def test_drain_raises_when_no_healthy_targets_and_preserves_tasks() -> None:
    scheduler = SeatWorkStealingScheduler()
    scheduler.register_seat("ONLY", os_family="linux")
    scheduler.enqueue("keep-0", seat_id="ONLY", auto_rebalance=False)
    scheduler.enqueue("keep-1", seat_id="ONLY", auto_rebalance=False)

    with pytest.raises(SeatUnavailableError):
        scheduler.mark_seat_leaked("ONLY", reason="sole_seat_leak", drain_queued=True)

    # Zero tasks lost: queue remains intact.
    assert [item.task_id for item in scheduler.get_seat_queue("ONLY")] == [
        "keep-0",
        "keep-1",
    ]
    assert scheduler.get_seat_state("ONLY").healthy is False
    assert scheduler.refused_count >= 1


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("win32", "windows"),
        ("nt", "windows"),
        ("windows", "windows"),
        ("darwin", "macos"),
        ("osx", "macos"),
        ("macos", "macos"),
        ("posix", "linux"),
        ("unix", "linux"),
        ("linux", "linux"),
    ],
)
def test_cross_os_normalization(raw: str, expected: str) -> None:
    assert normalize_os_family(raw) == expected
    scheduler = SeatWorkStealingScheduler()
    state = scheduler.register_seat("S1", os_family=raw)
    assert isinstance(state, SeatQueueState)
    assert state.os_family == expected
    item = SeatWorkItem(task_id="os-item", os_family=raw)
    assert item.os_family == expected


def test_os_affinity_routing_with_fallback() -> None:
    scheduler = SeatWorkStealingScheduler()
    scheduler.register_seat("win-1", os_family="win32")
    scheduler.register_seat("mac-1", os_family="darwin")
    scheduler.register_seat("lin-1", os_family="posix")

    d_win = scheduler.enqueue(
        SeatWorkItem(task_id="w1", os_family="nt"),
        auto_rebalance=False,
    )
    assert d_win.seat_id == "win-1"

    d_mac = scheduler.enqueue(
        SeatWorkItem(task_id="m1", os_family="osx"),
        auto_rebalance=False,
    )
    assert d_mac.seat_id == "mac-1"

    d_lin = scheduler.enqueue(
        SeatWorkItem(task_id="l1", os_family="unix"),
        auto_rebalance=False,
    )
    assert d_lin.seat_id == "lin-1"

    # Mark the only macOS seat leaked; macOS-preferred task must fall back to healthy seat.
    scheduler.mark_seat_leaked("mac-1", reason="simulated_leak", drain_queued=True)
    d_fallback = scheduler.enqueue(
        SeatWorkItem(task_id="m-fallback", os_family="darwin"),
        auto_rebalance=False,
    )
    assert d_fallback.seat_id in {"win-1", "lin-1"}


def test_scaling_sixteen_seats_across_os_families_no_cap() -> None:
    scheduler = SeatWorkStealingScheduler()
    os_cycle = ["win32", "darwin", "linux"]
    seat_ids = [f"seat-{i:02d}" for i in range(16)]
    for idx, seat_id in enumerate(seat_ids):
        scheduler.register_seat(seat_id, os_family=os_cycle[idx % len(os_cycle)])

    assert scheduler.report().total_seats == 16

    expected_ids = [f"bulk-{i:03d}" for i in range(64)]
    for task_id in expected_ids:
        scheduler.enqueue(task_id, seat_id="seat-00", auto_rebalance=True)

    depths = [scheduler.get_seat_state(sid).queue_depth for sid in seat_ids]
    assert all(depth > 0 for depth in depths)
    assert max(depths) - min(depths) <= 1

    queued_ids = _all_queued_ids(scheduler, seat_ids)
    assert len(queued_ids) == len(expected_ids)
    assert len(set(queued_ids)) == len(expected_ids)
    assert set(queued_ids) == set(expected_ids)


def test_timestamps_are_valid_utc_iso_ending_with_z() -> None:
    scheduler = SeatWorkStealingScheduler()
    s_a = scheduler.register_seat("A", os_family="windows")
    s_b = scheduler.register_seat("B", os_family="macos")
    _assert_utc_z_iso(s_a.updated_utc)
    _assert_utc_z_iso(s_b.updated_utc)

    item = SeatWorkItem(task_id="ts-0")
    _assert_utc_z_iso(item.enqueued_utc)

    decision = scheduler.enqueue(item, seat_id="A", auto_rebalance=False)
    _assert_utc_z_iso(decision.timestamp_utc)
    scheduler.enqueue("ts-1", seat_id="A", auto_rebalance=False)

    steal_event = scheduler.steal_for("B")
    assert steal_event is not None
    _assert_utc_z_iso(steal_event.timestamp_utc)

    report = scheduler.report()
    _assert_utc_z_iso(report.generated_utc)
    for state in report.seat_states.values():
        _assert_utc_z_iso(state.updated_utc)


def test_work_stealing_report_dict_and_json_round_trip() -> None:
    scheduler = SeatWorkStealingScheduler()
    scheduler.register_seat("A", os_family="win32")
    scheduler.register_seat("B", os_family="darwin")
    scheduler.register_seat("C", os_family="posix")

    for i in range(6):
        scheduler.enqueue(f"rt-{i}", seat_id="A", auto_rebalance=True)
    scheduler.mark_seat_leaked("C", reason="memory_growth", drain_queued=True)

    with pytest.raises(SeatUnavailableError):
        scheduler.enqueue("rt-refused", seat_id="C")

    report = scheduler.report()
    as_dict = report.to_dict()
    as_json = report.to_json(indent=2)
    decoded = json.loads(as_json)

    assert decoded == as_dict
    assert decoded["total_seats"] == 3
    assert decoded["total_queued"] == 6
    assert decoded["refused_count"] == 1
    assert decoded["stolen_count"] == report.stolen_count
    assert decoded["drained_count"] == report.drained_count
    assert set(decoded["healthy_seat_ids"]) == {"A", "B"}
    assert decoded["leaked_seat_ids"] == ["C"]
    assert decoded["orphaned_seat_ids"] == []
    assert len(decoded["steal_history"]) == report.stolen_count
    assert {"A", "B", "C"}.issubset(decoded["seat_states"])
    assert len(decoded["seat_states"]) == 3
