"""Regression tests for CRUC-F6: gh_board.py --self-test and issue_hollow_spec coverage."""

from __future__ import annotations

import datetime as _dt
import pathlib
import subprocess
import sys

from fractalpus.board_cells.drift_analysis import analyze_board_drift


def test_gh_board_self_test_exits_zero() -> None:
    """python -B scripts/gh_board.py --self-test must exit 0 (restores main CI step #21)."""
    repo_root = pathlib.Path(__file__).resolve().parents[1]
    proc = subprocess.run(
        [sys.executable, "-B", "scripts/gh_board.py", "--self-test"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"


def test_analyze_board_drift_emits_issue_hollow_spec_for_ungrounded_stub() -> None:
    """Ensure issue_hollow_spec remains active for hollow, ungrounded issue specs."""
    ref_now = _dt.datetime(2026, 12, 19, 12, 0, 0, tzinfo=_dt.timezone.utc)
    report = analyze_board_drift(
        [
            {
                "number": 7,
                "title": "Hollow stub",
                "state": "OPEN",
                "labels": [{"name": "level:L2"}],
                "body": "TBD",
            }
        ],
        now=ref_now,
        repo="acme/demo",
    )
    hollow = [f for f in report["findings"] if f["kind"] == "issue_hollow_spec"]
    assert len(hollow) == 1
    assert hollow[0]["severity"] == "P1"
    assert hollow[0]["issue_number"] == 7
    assert "fractalpus board enrich" in hollow[0]["remediation"]
