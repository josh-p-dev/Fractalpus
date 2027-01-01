"""Behavioral tests for ZB-2 (#7729): live multi-seat lease reaper."""

from __future__ import annotations

import os
from pathlib import Path

from fractalpus.desktop_pool.multi_seat_lease_reaper import (
    MULTI_SEAT_LEASE_REAP_SCHEMA,
    SeatLeaseRecord,
    is_pid_alive,
    reap_multi_seat_leases,
)
from fractalpus.desktop_pool.native_lease_reap_bridge import (
    reap_multi_seat_leases as bridge_reap_multi_seat_leases,
)


def _sample_leases(lock_file: Path) -> list[SeatLeaseRecord]:
    return [
        SeatLeaseRecord(
            lease_id="desktop-active",
            holder_cid="cid-1",
            pid=101,
            expires_at_ms=50_000,
            status="active",
            resource_kind="desktop",
            seat_id="seat-d1",
            pid_alive=True,
        ),
        SeatLeaseRecord(
            lease_id="audio-dead",
            holder_cid="cid-2",
            pid=202,
            expires_at_ms=50_000,
            status="active",
            resource_kind="audio",
            seat_id="seat-a1",
            pid_alive=False,
        ),
        SeatLeaseRecord(
            lease_id="chrome-expired",
            holder_cid="cid-3",
            pid=303,
            expires_at_ms=10_000,
            status="active",
            resource_kind="chrome",
            seat_id="seat-c1",
            pid_alive=True,
        ),
        SeatLeaseRecord(
            lease_id="lock-released",
            holder_cid="cid-4",
            pid=404,
            expires_at_ms=50_000,
            status="released",
            resource_kind="lock",
            lock_path=str(lock_file),
            pid_alive=True,
        ),
    ]


def test_reap_multi_seat_leases_execute_mode_and_active_preservation(tmp_path: Path) -> None:
    lock_file = tmp_path / "seat.lock"
    lock_file.write_text("stale", encoding="utf-8")

    reaped_audio: list[tuple[str, str]] = []
    reaped_chrome: list[tuple[str, str]] = []

    report = reap_multi_seat_leases(
        _sample_leases(lock_file),
        now_ms=20_000,
        dry_run=False,
        lock_root=tmp_path,
        audio_reaper=lambda rec, reason: reaped_audio.append((rec.lease_id, reason)),
        chrome_reaper=lambda rec, reason: reaped_chrome.append((rec.lease_id, reason)),
        force_python=True,
    )

    assert report.schema == MULTI_SEAT_LEASE_REAP_SCHEMA
    assert report.ok is True
    assert report.zero_leaks_verified is True
    assert report.backend == "python_fallback"
    assert report.leaked_before == 3
    assert report.reaped == 3
    assert report.failed == 0
    assert report.remaining_active == 1
    assert report.active_lease_ids == ["desktop-active"]
    assert reaped_audio == [("audio-dead", "dead_pid")]
    assert reaped_chrome == [("chrome-expired", "ttl_expired")]
    assert not lock_file.exists()
    assert report.by_resource_kind["desktop"]["remaining_active"] == 1
    assert report.by_resource_kind["audio"]["reaped"] == 1
    assert report.by_resource_kind["chrome"]["reaped"] == 1
    assert report.by_resource_kind["lock"]["reaped"] == 1


def test_reap_multi_seat_leases_dry_run_leaves_locks_and_skips_callbacks(tmp_path: Path) -> None:
    lock_file = tmp_path / "keep.lock"
    lock_file.write_text("keep", encoding="utf-8")
    called = False

    def _cb(_rec: SeatLeaseRecord, _reason: str) -> None:
        nonlocal called
        called = True

    report = reap_multi_seat_leases(
        _sample_leases(lock_file),
        now_ms=20_000,
        dry_run=True,
        lock_root=tmp_path,
        audio_reaper=_cb,
        chrome_reaper=_cb,
        force_python=True,
    )

    assert report.dry_run is True
    assert report.zero_leaks_verified is True
    assert report.reaped == 3
    assert report.failed == 0
    assert called is False
    assert lock_file.exists()


def test_failing_callback_records_error_without_aborting_sweep(tmp_path: Path) -> None:
    lock_file = tmp_path / "other.lock"
    lock_file.write_text("stale", encoding="utf-8")

    def _boom(_rec: SeatLeaseRecord, _reason: str) -> None:
        raise RuntimeError("audio device busy")

    report = reap_multi_seat_leases(
        _sample_leases(lock_file),
        now_ms=20_000,
        dry_run=False,
        lock_root=tmp_path,
        audio_reaper=_boom,
        chrome_reaper=lambda _rec, _reason: None,
        force_python=True,
    )

    assert report.ok is False
    assert report.zero_leaks_verified is False
    assert report.failed == 1
    assert report.reaped == 2
    assert not lock_file.exists()
    failed_actions = [a for a in report.actions if not a.ok]
    assert len(failed_actions) == 1
    assert failed_actions[0].lease_id == "audio-dead"
    assert "audio device busy" in failed_actions[0].error


def test_path_traversal_guard_blocks_outside_root_unlink(tmp_path: Path) -> None:
    lock_root = tmp_path / "locks"
    lock_root.mkdir()
    outside_file = tmp_path / "outside.lock"
    outside_file.write_text("do-not-delete", encoding="utf-8")

    lease = SeatLeaseRecord(
        lease_id="escape-lock",
        holder_cid="cid-x",
        pid=999,
        expires_at_ms=100,
        status="stale",
        resource_kind="lock",
        lock_path=str(outside_file),
        pid_alive=False,
    )

    report = reap_multi_seat_leases(
        [lease],
        now_ms=1_000,
        dry_run=False,
        lock_root=lock_root,
        force_python=True,
    )

    assert report.ok is False
    assert report.zero_leaks_verified is False
    assert report.failed == 1
    assert outside_file.exists()
    assert report.actions[0].action == "unlink_lock_blocked"


def test_is_pid_alive_checks_current_process_and_invalid_pids() -> None:
    assert is_pid_alive(os.getpid()) is True
    assert is_pid_alive(0) is False
    assert is_pid_alive(-42) is False


def test_bridge_wiring_roundtrip(tmp_path: Path) -> None:
    lock_file = tmp_path / "bridge.lock"
    lock_file.write_text("stale", encoding="utf-8")
    payload = bridge_reap_multi_seat_leases(
        _sample_leases(lock_file),
        now_ms=20_000,
        dry_run=True,
        lock_root=tmp_path,
        force_python=True,
    )
    assert payload["schema"] == MULTI_SEAT_LEASE_REAP_SCHEMA
    assert payload["ok"] is True
    assert payload["reaped"] == 3
    assert payload["remaining_active"] == 1
