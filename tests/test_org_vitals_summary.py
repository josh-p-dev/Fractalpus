"""Standalone tests for `scripts/org_vitals.py --summary`."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import org_vitals  # noqa: E402


def _fake_report(overall_status: str = "healthy") -> dict:
    return {
        "schema_version": "1.0",
        "overall_status": overall_status,
        "alarm_count": 0,
        "warning_count": 0,
        "checks": {},
        "recommendations": [],
    }


def test_help_includes_summary_flag() -> None:
    parser = org_vitals._build_parser()
    assert "--summary" in parser.format_help()


def test_summary_text_single_line(capsys: pytest.CaptureFixture[str]) -> None:
    report = _fake_report()
    expected = org_vitals.format_vitals_oneline(report)
    with patch.object(org_vitals, "run_vitals", return_value=report):
        rc = org_vitals.main(["--summary"])
    out = capsys.readouterr().out
    assert rc == 0
    lines = [line for line in out.splitlines() if line.strip()]
    assert len(lines) == 1
    assert lines[0] == expected


def test_summary_json_compact_single_line(capsys: pytest.CaptureFixture[str]) -> None:
    report = _fake_report()
    expected = org_vitals.format_vitals_json_summary(report)
    with patch.object(org_vitals, "run_vitals", return_value=report):
        rc = org_vitals.main(["--summary", "--json"])
    out = capsys.readouterr().out
    assert rc == 0
    lines = [line for line in out.splitlines() if line.strip()]
    assert len(lines) == 1
    assert lines[0] == json.dumps(expected, separators=(",", ":"), sort_keys=True)
    assert json.loads(lines[0]) == expected


def test_default_output_unchanged_without_summary(
    capsys: pytest.CaptureFixture[str],
) -> None:
    report = _fake_report()
    with patch.object(org_vitals, "run_vitals", return_value=report):
        rc_default = org_vitals.main([])
    out_default = capsys.readouterr().out
    assert rc_default == 0
    expected_default = org_vitals.format_vitals_banner(report) or "META-RSI VITALS: OK (no alarms)"
    assert out_default.strip() == expected_default.strip()

    with patch.object(org_vitals, "run_vitals", return_value=report):
        rc_json = org_vitals.main(["--json"])
    out_json = capsys.readouterr().out
    assert rc_json == 0
    assert json.loads(out_json) == report


def test_summary_json_routes_through_emit_summary() -> None:
    report = _fake_report()
    expected = org_vitals.format_vitals_json_summary(report)
    with (
        patch.object(org_vitals, "run_vitals", return_value=report),
        patch.object(org_vitals, "emit_summary") as mock_emit,
    ):
        rc = org_vitals.main(["--summary", "--json"])
    assert rc == 0
    mock_emit.assert_called_once_with(expected)


def test_summary_json_truncates_oversized_payload(
    capsys: pytest.CaptureFixture[str],
) -> None:
    report = _fake_report()
    oversized_summary = {
        "schema_version": "1.0",
        "overall_status": "healthy",
        "detail": "x" * 3000,
    }
    with (
        patch.object(org_vitals, "run_vitals", return_value=report),
        patch.object(
            org_vitals, "format_vitals_json_summary", return_value=oversized_summary
        ),
    ):
        rc = org_vitals.main(["--summary", "--json"])
    out = capsys.readouterr().out
    assert rc == 0
    lines = [line for line in out.splitlines() if line.strip()]
    assert len(lines) == 1
    line = lines[0]
    assert len(line.encode("utf-8")) <= 2047
    parsed = json.loads(line)
    assert parsed.get("truncated") is True


def test_isolated_mode_help_exits_zero() -> None:
    proc = subprocess.run(
        [sys.executable, "-I", str(SCRIPTS_DIR / "org_vitals.py"), "--help"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert "--summary" in proc.stdout
