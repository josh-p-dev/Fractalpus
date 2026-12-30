"""Behavioral tests for P43-4 multi-seat orphan-HWND & stale-HDESK reaper."""

from __future__ import annotations

import pytest

from fractalpus.ghost_hands.hardware_seat_broker import (
    HardwareSeatBroker,
    InputPurityError,
    SeatPlane,
    validate_input_purity,
)
from fractalpus.ghost_hands.hdesk_barrier import (
    DeterministicTeardownRegistry,
    FocusViolationError,
    ForegroundFocusGuard,
    ForegroundSnapshot,
    OrphanHwndHdeskSweeper,
    OrphanWindowRecord,
)


class _StubFocusProbe:
    """Controllable foreground focus probe for deterministic focus-integrity tests."""

    def __init__(self, initial: ForegroundSnapshot) -> None:
        self.current = initial
        self.restored_hwnds: list[int] = []

    def snapshot(self) -> ForegroundSnapshot:
        return self.current

    def restore_foreground(self, hwnd: int) -> bool:
        self.restored_hwnds.append(hwnd)
        return True


def test_orphan_reaper_reaps_dead_pid_and_stale_hdesk_by_exact_numeric_pid() -> None:
    terminated_pids: list[int] = []
    closed_hdesks: list[int] = []
    alive_pids = {4002}

    reaper = OrphanHwndHdeskSweeper(
        pid_liveness_probe=lambda pid: pid in alive_pids,
        pid_terminator=lambda pid: (terminated_pids.append(pid) or True),
        hdesk_closer=lambda handle: (closed_hdesks.append(handle) or True),
        stale_ttl_ms=5_000,
    )

    now_ms = 100_000
    report = reaper.reap_sweep(
        orphan_windows=(
            OrphanWindowRecord(
                hwnd=0x1001,
                pid=4001,
                desktop_name="SwarmDesk_A",
                hdesk_handle=7001,
                seat_id="seat-dead",
                last_heartbeat_ms=now_ms - 1_000,
            ),
            OrphanWindowRecord(
                hwnd=0x1002,
                pid=4002,
                desktop_name="SwarmDesk_B",
                hdesk_handle=7002,
                seat_id="seat-alive",
                last_heartbeat_ms=now_ms - 500,
            ),
        ),
        stale_hdesks=((7099, "SwarmDesk_Stale"),),
        now_ms=now_ms,
        reason="dead_and_stale_test",
    )

    assert terminated_pids == [4001]
    assert type(terminated_pids[0]) is int
    assert closed_hdesks == [7001, 7099]
    assert report.reaped_pids == (4001,)
    assert report.closed_hdesks == (7001, 7099)
    assert report.skipped_alive == 1
    assert report.errors == 0

    statuses = {a.resource_id: a.status for a in report.actions}
    assert statuses["orphan_hwnd:4097:pid:4001"] == "REAPED"
    assert statuses["orphan_hwnd:4098:pid:4002"] == "SKIPPED_ALIVE"
    assert statuses["stale_hdesk:SwarmDesk_A"] == "REAPED"
    assert statuses["stale_hdesk:SwarmDesk_Stale"] == "REAPED"


@pytest.mark.parametrize("bad_pid", [0, -5, True])
def test_orphan_reaper_rejects_invalid_pids(bad_pid: object) -> None:
    reaper = OrphanHwndHdeskSweeper(
        pid_liveness_probe=lambda _pid: False,
        pid_terminator=lambda _pid: True,
        hdesk_closer=lambda _handle: True,
    )

    with pytest.raises(ValueError, match="positive integer"):
        reaper.reap_sweep(
            orphan_windows=(
                OrphanWindowRecord(
                    hwnd=0x2001,
                    pid=bad_pid,  # type: ignore[arg-type]
                    desktop_name="SwarmDesk_Invalid",
                ),
            )
        )


def test_orphan_reaper_reaps_alive_but_stale_heartbeat_pid() -> None:
    terminated_pids: list[int] = []
    closed_hdesks: list[int] = []

    reaper = OrphanHwndHdeskSweeper(
        pid_liveness_probe=lambda _pid: True,
        pid_terminator=lambda pid: (terminated_pids.append(pid) or True),
        hdesk_closer=lambda handle: (closed_hdesks.append(handle) or True),
        stale_ttl_ms=10_000,
    )

    now_ms = 50_000
    report = reaper.reap_sweep(
        orphan_windows=(
            OrphanWindowRecord(
                hwnd=0x3001,
                pid=5101,
                desktop_name="SwarmDesk_Fresh",
                hdesk_handle=8101,
                last_heartbeat_ms=now_ms - 2_000,
            ),
            OrphanWindowRecord(
                hwnd=0x3002,
                pid=5102,
                desktop_name="SwarmDesk_Expired",
                hdesk_handle=8102,
                last_heartbeat_ms=now_ms - 15_000,
            ),
        ),
        now_ms=now_ms,
    )

    assert terminated_pids == [5102]
    assert closed_hdesks == [8102]
    assert report.reaped_pids == (5102,)
    assert report.skipped_alive == 1
    assert any(
        a.pid == 5102 and a.status == "REAPED" and a.reason == "stale_heartbeat_ttl"
        for a in report.actions
    )


def test_protected_desktops_and_foreground_baseline_never_touched() -> None:
    terminated_pids: list[int] = []
    closed_hdesks: list[int] = []

    baseline = ForegroundSnapshot(
        hwnd=0x9000,
        desktop_name="UserInteractiveDesk",
        window_title="User Editor",
        pid=9999,
    )
    probe = _StubFocusProbe(baseline)
    focus_guard = ForegroundFocusGuard(probe=probe, fail_closed=True)
    focus_guard.capture_baseline()

    reaper = OrphanHwndHdeskSweeper(
        pid_liveness_probe=lambda _pid: False,
        pid_terminator=lambda pid: (terminated_pids.append(pid) or True),
        hdesk_closer=lambda handle: (closed_hdesks.append(handle) or True),
        focus_guard=focus_guard,
    )

    report = reaper.reap_sweep(
        orphan_windows=(
            OrphanWindowRecord(hwnd=0x9001, pid=6001, desktop_name="Default", hdesk_handle=9001),
            OrphanWindowRecord(hwnd=0x9002, pid=6002, desktop_name="Winlogon", hdesk_handle=9002),
            OrphanWindowRecord(
                hwnd=0x9003,
                pid=6003,
                desktop_name="UserInteractiveDesk",
                hdesk_handle=9003,
            ),
            OrphanWindowRecord(
                hwnd=0x9000,
                pid=6004,
                desktop_name="SwarmDesk_Isolated",
                hdesk_handle=9004,
            ),
            OrphanWindowRecord(
                hwnd=0x9005,
                pid=9999,
                desktop_name="SwarmDesk_Isolated",
                hdesk_handle=9005,
            ),
            OrphanWindowRecord(
                hwnd=0x9006,
                pid=6006,
                desktop_name="SwarmDesk_Isolated",
                hdesk_handle=9006,
            ),
        ),
        stale_hdesks=(
            (9101, "Default"),
            (9102, "Winlogon"),
            (9103, "UserInteractiveDesk"),
            (9104, "SwarmDesk_Orphan"),
        ),
    )

    assert terminated_pids == [6006]
    assert closed_hdesks == [9006, 9104]
    assert report.skipped_protected == 8
    assert report.focus_receipt is not None
    assert report.focus_receipt.intact is True


def test_focus_drift_during_reap_sweep_raises_focus_violation_fail_closed() -> None:
    baseline = ForegroundSnapshot(
        hwnd=0x7777,
        desktop_name="Default",
        window_title="User Browser",
        pid=7777,
    )
    probe = _StubFocusProbe(baseline)
    focus_guard = ForegroundFocusGuard(probe=probe, fail_closed=True, auto_restore=True)
    focus_guard.capture_baseline()

    def _steal_focus_on_terminate(_pid: int) -> bool:
        probe.current = ForegroundSnapshot(
            hwnd=0x8888,
            desktop_name="Default",
            window_title="Unexpected Popup",
            pid=8888,
        )
        return True

    reaper = OrphanHwndHdeskSweeper(
        pid_liveness_probe=lambda _pid: False,
        pid_terminator=_steal_focus_on_terminate,
        hdesk_closer=lambda _handle: True,
        focus_guard=focus_guard,
    )

    with pytest.raises(FocusViolationError) as exc_info:
        reaper.reap_sweep(
            orphan_windows=(
                OrphanWindowRecord(
                    hwnd=0x8001,
                    pid=8001,
                    desktop_name="SwarmDesk_FocusDrift",
                ),
            )
        )

    assert exc_info.value.receipt.intact is False
    assert exc_info.value.receipt.restored is True
    assert probe.restored_hwnds == [0x7777]


def test_reap_sweep_is_idempotent_across_repeated_sweeps() -> None:
    terminated_pids: list[int] = []
    closed_hdesks: list[int] = []

    reaper = OrphanHwndHdeskSweeper(
        pid_liveness_probe=lambda _pid: False,
        pid_terminator=lambda pid: (terminated_pids.append(pid) or True),
        hdesk_closer=lambda handle: (closed_hdesks.append(handle) or True),
    )

    windows = (
        OrphanWindowRecord(
            hwnd=0x5001,
            pid=7001,
            desktop_name="SwarmDesk_Idem",
            hdesk_handle=7501,
        ),
    )
    hdesks = ((7502, "SwarmDesk_Idem_Extra"),)

    first = reaper.reap_sweep(orphan_windows=windows, stale_hdesks=hdesks)
    second = reaper.reap_sweep(orphan_windows=windows, stale_hdesks=hdesks)

    assert first.reaped_pids == (7001,)
    assert first.closed_hdesks == (7501, 7502)
    assert first.already_reaped == 0

    assert second.reaped_pids == ()
    assert second.closed_hdesks == ()
    assert second.already_reaped == 2
    assert all(a.status == "ALREADY_REAPED" for a in second.actions)
    assert terminated_pids == [7001]
    assert closed_hdesks == [7501, 7502]


def test_deterministic_teardown_registry_reap_orphans_end_to_end() -> None:
    terminated_pids: list[int] = []
    closed_hdesks: list[int] = []

    baseline = ForegroundSnapshot(
        hwnd=0x4444,
        desktop_name="Default",
        window_title="Main IDE",
        pid=4444,
    )
    focus_guard = ForegroundFocusGuard(probe=_StubFocusProbe(baseline), fail_closed=True)
    focus_guard.capture_baseline()

    registry = DeterministicTeardownRegistry(
        pid_terminator=lambda pid: (terminated_pids.append(pid) or True),
        hdesk_closer=lambda handle: (closed_hdesks.append(handle) or True),
    )

    report = registry.reap_orphans(
        orphan_windows=(
            OrphanWindowRecord(
                hwnd=0x4501,
                pid=999_999_991,
                desktop_name="SwarmDesk_Registry",
                hdesk_handle=9501,
            ),
        ),
        stale_hdesks=((9502, "SwarmDesk_Registry_Extra"),),
        focus_guard=focus_guard,
        reason="registry_e2e_reap",
    )

    payload = report.to_dict()
    assert payload["reason"] == "registry_e2e_reap"
    assert payload["reaped_pids"] == [999_999_991]
    assert payload["closed_hdesks"] == [9501, 9502]
    assert payload["errors"] == 0
    assert payload["focus_receipt"]["intact"] is True
    assert terminated_pids == [999_999_991]
    assert closed_hdesks == [9501, 9502]


def test_hardware_seat_broker_reap_leaked_seats_and_heartbeat_lifecycle() -> None:
    broker = HardwareSeatBroker()
    terminated_pids: list[int] = []
    closed_hdesks: list[int] = []
    alive_pids = {10101, 10103}

    reaper = OrphanHwndHdeskSweeper(
        pid_liveness_probe=lambda pid: pid in alive_pids,
        pid_terminator=lambda pid: (terminated_pids.append(pid) or True),
        hdesk_closer=lambda handle: (closed_hdesks.append(handle) or True),
        stale_ttl_ms=5_000,
    )

    healthy = broker.acquire_seat(
        SeatPlane.WINDOWS_ISOLATED,
        seat_id="seat-healthy",
        owner_pid=10101,
        hwnd=0x6101,
        hdesk_handle=6101,
        desktop_name="SwarmDesk_Healthy",
    )
    crashed = broker.acquire_seat(
        SeatPlane.WINDOWS_ISOLATED,
        seat_id="seat-crashed",
        owner_pid=10102,
        hwnd=0x6102,
        hdesk_handle=6102,
        desktop_name="SwarmDesk_Crashed",
    )
    stale = broker.acquire_seat(
        SeatPlane.WINDOWS_ISOLATED,
        seat_id="seat-stale",
        owner_pid=10103,
        hwnd=0x6103,
        hdesk_handle=6103,
        desktop_name="SwarmDesk_Stale",
    )

    now_ms = healthy.acquired_at_ms + 20_000
    refreshed = broker.heartbeat_seat(healthy.seat_id, timestamp_ms=now_ms - 500)
    assert refreshed.last_heartbeat_ms == now_ms - 500

    first_report = broker.reap_leaked_seats(
        reaper=reaper,
        stale_ttl_ms=5_000,
        now_ms=now_ms,
        pid_liveness_probe=lambda pid: pid in alive_pids,
    )

    assert set(first_report.reaped_seat_ids) == {crashed.seat_id, stale.seat_id}
    assert first_report.retained_seat_ids == (healthy.seat_id,)
    assert terminated_pids == [10102]
    assert closed_hdesks == [6102]

    active_ids = {lease.seat_id for lease in broker.active_leases()}
    assert active_ids == {healthy.seat_id}

    # Reclaimed display capacity can be re-acquired by a new seat.
    reclaimed = broker.acquire_seat(
        SeatPlane.WINDOWS_ISOLATED,
        seat_id="seat-reclaimed",
        display_id=crashed.display_id,
        owner_pid=10104,
        desktop_name="SwarmDesk_Reclaimed",
    )
    assert reclaimed.display_id == crashed.display_id

    # Repeating reap_leaked_seats is idempotent with no duplicate reaper calls.
    alive_pids.add(10104)
    broker.heartbeat_seat(reclaimed.seat_id, timestamp_ms=now_ms)
    second_report = broker.reap_leaked_seats(
        reaper=reaper,
        stale_ttl_ms=5_000,
        now_ms=now_ms,
        pid_liveness_probe=lambda pid: pid in alive_pids,
    )
    assert second_report.reaped_seat_ids == ()
    assert set(second_report.retained_seat_ids) == {healthy.seat_id, reclaimed.seat_id}
    assert terminated_pids == [10102]
    assert closed_hdesks == [6102]


def test_broker_input_purity_and_zero_invented_seat_caps() -> None:
    broker = HardwareSeatBroker()
    seat = broker.acquire_seat(
        SeatPlane.WINDOWS_ISOLATED,
        seat_id="seat-purity",
        owner_pid=20201,
        desktop_name="SwarmDesk_Purity",
    )

    validate_input_purity("mouse_click")
    event = broker.dispatch_hardware_input(seat.seat_id, "mouse_click", {"x": 120, "y": 240})
    assert event["method"] == "mouse_click"
    assert event["input_purity_verified"] is True

    for banned in ("bpy", "wm_settext", "cdp"):
        with pytest.raises(InputPurityError):
            validate_input_purity(banned)
        with pytest.raises(InputPurityError):
            broker.dispatch_hardware_input(seat.seat_id, banned)

    # Zero invented seat caps: acquire many disjoint seats freely.
    extra_seats = [
        broker.acquire_seat(
            SeatPlane.WINDOWS_ISOLATED,
            seat_id=f"seat-bulk-{idx}",
            desktop_name=f"SwarmDesk_Bulk_{idx}",
        )
        for idx in range(64)
    ]
    display_ids = {s.display_id for s in extra_seats}
    assert len(display_ids) == 64
    assert 1 not in display_ids
