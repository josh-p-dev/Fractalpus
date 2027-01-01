"""Behavioral and adversarial tests for cross-OS seat leak detector (EP-1 #8808)."""

from __future__ import annotations

import json

from fractalpus.desktop_pool.multi_seat_lease_reaper import (
    SeatLeaseRecord,
    audit_seat_lease_health,
)
from fractalpus.desktop_pool.seat_leak_detector import (
    SEAT_LEAK_REPORT_SCHEMA,
    SeatHealthSnapshot,
    detect_seat_leaks,
    normalize_os_family,
)


def test_cross_os_orphans_and_handle_leak_detected() -> None:
    snapshots = [
        SeatHealthSnapshot(
            seat_id="seat-win-orphan",
            os_family="win32",
            pid=4101,
            handle_count=120,
            memory_mb=64.0,
            opened_utc="2027-01-01T10:00:00Z",
        ),
        SeatHealthSnapshot(
            seat_id="seat-mac-orphan",
            os_family="darwin",
            pid=4102,
            handle_count=90,
            memory_mb=50.0,
            opened_utc="2027-01-01T10:01:00Z",
        ),
        SeatHealthSnapshot(
            seat_id="seat-linux-orphan",
            os_family="linux",
            pid=4103,
            handle_count=80,
            memory_mb=42.0,
            opened_utc="2027-01-01T10:02:00Z",
        ),
        SeatHealthSnapshot(
            seat_id="seat-win-handle-leak",
            os_family="windows",
            pid=5200,
            handle_count=100,
            memory_mb=128.0,
            opened_utc="2027-01-01T10:00:00Z",
            observed_utc="2027-01-01T10:00:00Z",
        ),
        SeatHealthSnapshot(
            seat_id="seat-win-handle-leak",
            os_family="windows",
            pid=5200,
            handle_count=110,
            memory_mb=128.0,
            opened_utc="2027-01-01T10:00:00Z",
            observed_utc="2027-01-01T10:05:00Z",
        ),
        SeatHealthSnapshot(
            seat_id="seat-win-handle-leak",
            os_family="windows",
            pid=5200,
            handle_count=125,
            memory_mb=128.0,
            opened_utc="2027-01-01T10:00:00Z",
            observed_utc="2027-01-01T10:10:00Z",
        ),
    ]
    alive = {5200}
    report = detect_seat_leaks(snapshots, pid_liveness_fn=lambda pid: pid in alive)

    assert report.leaks_detected is True
    assert report.seats_inspected == 4
    assert report.orphaned_seat_ids == ["seat-linux-orphan", "seat-mac-orphan", "seat-win-orphan"]
    assert report.leaking_seat_ids == ["seat-win-handle-leak"]
    assert report.healthy_seat_ids == []

    finding_by_seat = {f.seat_id: f for f in report.findings}
    assert finding_by_seat["seat-win-orphan"].os_family == "windows"
    assert finding_by_seat["seat-mac-orphan"].os_family == "macos"
    assert finding_by_seat["seat-linux-orphan"].os_family == "linux"
    assert finding_by_seat["seat-win-orphan"].pid == 4101
    assert finding_by_seat["seat-mac-orphan"].pid == 4102
    assert finding_by_seat["seat-linux-orphan"].pid == 4103
    assert finding_by_seat["seat-win-handle-leak"].finding_kind == "handle_leak_slope"
    assert finding_by_seat["seat-win-handle-leak"].slope_per_sample == 12.5

    actions_by_seat = {a.seat_id: a for a in report.cleanup_plan}
    assert actions_by_seat["seat-win-orphan"].action == "reap_orphaned_seat"
    assert actions_by_seat["seat-win-orphan"].priority == "immediate"
    assert "seat-win-orphan" in actions_by_seat["seat-win-orphan"].command_hint
    assert "4101" in actions_by_seat["seat-win-orphan"].command_hint
    assert actions_by_seat["seat-win-handle-leak"].action == "recycle_leaking_seat"
    assert actions_by_seat["seat-win-handle-leak"].priority == "scheduled"


def test_memory_and_timer_leak_slopes() -> None:
    snapshots = [
        SeatHealthSnapshot(
            seat_id="seat-mem-timer",
            os_family="linux",
            pid=6001,
            handle_count=50,
            memory_mb=100.0,
            timer_count=5,
            opened_utc="2027-01-01T10:00:00Z",
            observed_utc="2027-01-01T10:00:00Z",
            pid_alive=True,
        ),
        SeatHealthSnapshot(
            seat_id="seat-mem-timer",
            os_family="linux",
            pid=6001,
            handle_count=50,
            memory_mb=110.0,
            timer_count=8,
            opened_utc="2027-01-01T10:00:00Z",
            observed_utc="2027-01-01T10:01:00Z",
            pid_alive=True,
        ),
        SeatHealthSnapshot(
            seat_id="seat-mem-timer",
            os_family="linux",
            pid=6001,
            handle_count=50,
            memory_mb=120.0,
            timer_count=11,
            opened_utc="2027-01-01T10:00:00Z",
            observed_utc="2027-01-01T10:02:00Z",
            pid_alive=True,
        ),
    ]
    report = detect_seat_leaks(snapshots)
    assert report.leaks_detected is True
    assert report.leaking_seat_ids == ["seat-mem-timer"]
    by_kind = {f.finding_kind: f for f in report.findings}
    assert set(by_kind) == {"memory_leak_slope", "timer_leak_slope"}
    assert by_kind["memory_leak_slope"].slope_per_sample == 10.0
    assert by_kind["timer_leak_slope"].slope_per_sample == 3.0
    # Deduplicated single recycle action per leaking seat
    assert len(report.cleanup_plan) == 1
    assert report.cleanup_plan[0].action == "recycle_leaking_seat"


def test_healthy_released_and_oscillating_seats_no_findings() -> None:
    snapshots = [
        # Released seat with dead PID and rising handles must be ignored
        SeatHealthSnapshot(
            seat_id="seat-released",
            os_family="windows",
            pid=9999,
            handle_count=10,
            memory_mb=20.0,
            opened_utc="2027-01-01T09:00:00Z",
            released=False,
        ),
        SeatHealthSnapshot(
            seat_id="seat-released",
            os_family="windows",
            pid=9999,
            handle_count=50,
            memory_mb=80.0,
            opened_utc="2027-01-01T09:00:00Z",
            released=True,
        ),
        # Active seat with oscillating handles
        SeatHealthSnapshot(
            seat_id="seat-stable",
            os_family="macos",
            pid=7001,
            handle_count=50,
            memory_mb=100.0,
            opened_utc="2027-01-01T10:00:00Z",
            pid_alive=True,
        ),
        SeatHealthSnapshot(
            seat_id="seat-stable",
            os_family="macos",
            pid=7001,
            handle_count=65,
            memory_mb=105.0,
            opened_utc="2027-01-01T10:00:00Z",
            pid_alive=True,
        ),
        SeatHealthSnapshot(
            seat_id="seat-stable",
            os_family="macos",
            pid=7001,
            handle_count=48,
            memory_mb=98.0,
            opened_utc="2027-01-01T10:00:00Z",
            pid_alive=True,
        ),
    ]
    report = detect_seat_leaks(snapshots, pid_liveness_fn=lambda pid: pid == 7001)
    assert report.leaks_detected is False
    assert report.findings == []
    assert report.cleanup_plan == []
    assert report.healthy_seat_ids == ["seat-released", "seat-stable"]


def test_to_json_round_trip() -> None:
    report = detect_seat_leaks(
        [
            SeatHealthSnapshot(
                seat_id="seat-json",
                os_family="win",
                pid=0,
                handle_count=10,
                memory_mb=12.5,
                opened_utc="2027-01-01T12:00:00Z",
            )
        ]
    )
    payload = json.loads(report.to_json())
    assert payload["schema"] == SEAT_LEAK_REPORT_SCHEMA
    assert payload["leaks_detected"] is True
    assert payload["orphaned_seat_ids"] == ["seat-json"]
    assert payload["findings"][0]["finding_kind"] == "orphaned_dead_pid"


def test_adversarial_edge_cases_and_no_caps() -> None:
    assert normalize_os_family("win32") == "windows"
    assert normalize_os_family("darwin") == "macos"
    assert normalize_os_family("POSIX") == "linux"

    # Out-of-order observed_utc should be sorted chronologically (100 -> 200 -> 300 => leak slope 100)
    reordered = detect_seat_leaks(
        [
            {
                "seat_id": "seat-reordered",
                "os_family": "linux",
                "pid": 8001,
                "handle_count": 300,
                "memory_mb": 100.0,
                "opened_utc": "2027-01-01T10:00:00Z",
                "observed_utc": "2027-01-01T10:02:00Z",
                "pid_alive": True,
                "timer_count": None,
            },
            {
                "seat_id": "seat-reordered",
                "os_family": "linux",
                "pid": 8001,
                "handle_count": 100,
                "memory_mb": 100.0,
                "opened_utc": "2027-01-01T10:00:00Z",
                "observed_utc": "2027-01-01T10:00:00Z",
                "pid_alive": True,
                "timer_count": None,
            },
            {
                "seat_id": "seat-reordered",
                "os_family": "linux",
                "pid": 8001,
                "handle_count": 200,
                "memory_mb": 100.0,
                "opened_utc": "2027-01-01T10:00:00Z",
                "observed_utc": "2027-01-01T10:01:00Z",
                "pid_alive": True,
                "timer_count": None,
            },
        ]
    )
    assert reordered.leaks_detected is True
    assert reordered.findings[0].slope_per_sample == 100.0

    # Single snapshot with alive PID -> healthy; pid <= 0 -> orphaned
    single = detect_seat_leaks(
        [
            SeatHealthSnapshot(
                seat_id="seat-single-alive",
                os_family="linux",
                pid=1234,
                handle_count=10,
                memory_mb=10.0,
                opened_utc="2027-01-01T10:00:00Z",
                pid_alive=True,
            ),
            SeatHealthSnapshot(
                seat_id="seat-zero-pid",
                os_family="linux",
                pid=0,
                handle_count=10,
                memory_mb=10.0,
                opened_utc="2027-01-01T10:00:00Z",
            ),
        ]
    )
    assert single.healthy_seat_ids == ["seat-single-alive"]
    assert single.orphaned_seat_ids == ["seat-zero-pid"]

    # Arbitrary scale (550 seats) with no invented cap
    many = [
        SeatHealthSnapshot(
            seat_id=f"seat-{idx:04d}",
            os_family="linux",
            pid=10000 + idx,
            handle_count=10,
            memory_mb=10.0,
            opened_utc="2027-01-01T10:00:00Z",
            pid_alive=True,
        )
        for idx in range(550)
    ]
    many_report = detect_seat_leaks(many)
    assert many_report.seats_inspected == 550
    assert many_report.leaks_detected is False


def test_audit_seat_lease_health_wiring() -> None:
    leases = [
        SeatLeaseRecord(
            lease_id="lease-1",
            holder_cid="cid-1",
            pid=9100,
            expires_at_ms=9999999999999,
            status="active",
            resource_kind="desktop",
            seat_id="seat-lease-orphan",
            metadata={"os_family": "win32", "handle_count": 42, "memory_mb": 64.0},
        ),
        SeatLeaseRecord(
            lease_id="lease-2",
            holder_cid="cid-2",
            pid=9200,
            expires_at_ms=9999999999999,
            status="released",
            resource_kind="audio",
            seat_id="seat-lease-released",
            metadata={"os_family": "darwin"},
        ),
    ]
    report = audit_seat_lease_health(leases, pid_liveness_fn=lambda pid: False)
    assert report.leaks_detected is True
    assert report.orphaned_seat_ids == ["seat-lease-orphan"]
    assert report.healthy_seat_ids == ["seat-lease-released"]
