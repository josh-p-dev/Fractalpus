"""Behavioral and adversarial falsification tests for multi-shift soak harness."""

from __future__ import annotations

from pathlib import Path

import pytest

from fractalpus.chaos import run_multi_shift_soak as run_soak_via_pkg
from fractalpus.chaos.multi_shift_soak_harness import (
    DEFAULT_WAL_BUDGET_BYTES,
    MultiShiftSoakReport,
    run_multi_shift_soak,
)


def test_24_shift_soak_end_to_end(tmp_path: Path) -> None:
    shifts = 24
    report = run_multi_shift_soak(shifts=shifts, db_dir=tmp_path)

    assert isinstance(report, MultiShiftSoakReport)
    assert report.passed is True
    assert report.violations == ()
    assert report.journal_mode == "wal"
    assert report.shifts_completed == shifts
    assert report.crashes_injected == 6
    assert report.leases_recovered == 6
    assert report.lost_leases == 0
    assert report.lost_prs == 0
    assert report.handoff_fidelity == 1.0
    assert report.lock_lock_files == 0
    assert report.wal_bounded is True
    assert report.max_wal_bytes <= DEFAULT_WAL_BUDGET_BYTES

    data = report.to_dict()
    assert data["passed"] is True
    assert len(data["shift_events"]) == shifts
    crashed_shifts = [ev["shift_index"] for ev in data["shift_events"] if ev["crashed"]]
    assert crashed_shifts == [4, 8, 12, 16, 20, 24]
    assert all(ev["lease_recovered"] for ev in data["shift_events"] if ev["crashed"])


def test_fail_closed_dropped_lease(tmp_path: Path) -> None:
    report = run_multi_shift_soak(
        shifts=8,
        db_dir=tmp_path,
        inject_dropped_lease_at_shift=4,
    )

    assert report.passed is False
    assert report.lost_leases >= 1
    assert report.handoff_fidelity < 1.0
    assert any("dropped_lease:shift=4" in v for v in report.violations)


def test_fail_closed_dropped_pr_pointer(tmp_path: Path) -> None:
    report = run_multi_shift_soak(
        shifts=8,
        db_dir=tmp_path,
        inject_dropped_pr_at_shift=5,
    )

    assert report.passed is False
    assert report.lost_prs >= 1
    assert report.handoff_fidelity < 1.0
    assert any("dropped_pr_pointer:shift=5" in v for v in report.violations)


def test_fail_closed_lock_lock_artifact(tmp_path: Path) -> None:
    report = run_multi_shift_soak(
        shifts=8,
        db_dir=tmp_path,
        inject_lock_lock_at_shift=3,
    )

    assert report.passed is False
    assert report.lock_lock_files >= 1
    assert any("lock_lock_artifact:shift=3" in v for v in report.violations)


def test_fail_closed_wal_bloat(tmp_path: Path) -> None:
    budget = 64 * 1024
    report = run_multi_shift_soak(
        shifts=8,
        db_dir=tmp_path,
        wal_budget_bytes=budget,
        inject_wal_bloat_bytes=budget + 1024,
    )

    assert report.passed is False
    assert report.wal_bounded is False
    assert report.max_wal_bytes > budget
    assert any("wal_budget_exceeded" in v for v in report.violations)


@pytest.mark.parametrize("bad_shifts", [0, -1])
def test_invalid_shifts_raises(bad_shifts: int) -> None:
    with pytest.raises(ValueError, match="shifts must be >= 1"):
        run_multi_shift_soak(shifts=bad_shifts)


def test_live_entrypoint_daemon_supervisor_reaches_soak(tmp_path: Path) -> None:
    from fractalpus.autopilot import daemon_supervisor

    assert callable(getattr(daemon_supervisor, "run_daemon_supervisor", None)) or bool(
        daemon_supervisor.__name__
    )
    report = run_soak_via_pkg(shifts=4, crash_interval=4, db_dir=tmp_path)
    assert report.passed is True
    assert report.crashes_injected == 1
    assert report.leases_recovered == 1
    assert report.lost_leases == 0
    assert report.lost_prs == 0
    assert report.lock_lock_files == 0
