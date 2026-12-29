"""Regression gate: zero unprotected subprocess calls in fractalpus/commands & doctor_cells."""

from __future__ import annotations

from pathlib import Path

from fractalpus.infra.subprocess_util import (
    scan_paths_for_unprotected_subprocesses,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_commands_and_doctor_cells_zero_unprotected_subprocesses() -> None:
    targets = [
        REPO_ROOT / "fractalpus" / "commands",
        REPO_ROOT / "fractalpus" / "doctor_cells",
    ]
    report = scan_paths_for_unprotected_subprocesses(targets, repo_root=REPO_ROOT)

    assert report.scanned_files > 0
    assert report.passed, (
        f"Found {len(report.violations)} unprotected subprocess call(s): "
        + "; ".join(f"{v.path}:{v.line} ({v.call_name})" for v in report.violations)
    )
    assert report.violations == []
    assert report.new_violations == []
