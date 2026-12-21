"""Unit tests for format_table_summary and --format table in fractalpus.ci_local."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.ci_local import RECEIPT_SCHEMA_VERSION, format_table_summary, main


REPO_ROOT = Path(__file__).resolve().parent.parent


def test_format_table_summary_passing_steps() -> None:
    data = {
        "passed": True,
        "total_duration_seconds": 1.23456,
        "steps": [
            {"name": "lint", "passed": True, "exit_code": 0, "duration_seconds": 0.12349},
            {"name": "pytest", "passed": True, "returncode": 0, "duration_seconds": 1.11107},
        ],
    }
    output = format_table_summary(data)
    lines = output.splitlines()
    assert len(lines) >= 4
    header = lines[0]
    for col in ("STAGE", "STATUS", "DURATION", "DETAIL"):
        assert col in header
    assert "lint" in output
    assert "pytest" in output
    assert "PASS" in output
    assert "0.123s" in output
    assert "1.111s" in output
    assert "exit=0" in output
    assert "rc=0" in output
    assert "Total: PASS | 1.235s" in output


def test_format_table_summary_failing_and_rc_fallback() -> None:
    data = {
        "passed": False,
        "total_duration_seconds": 2.5,
        "steps": [
            {"name": "unit", "passed": False, "exit_code": 1, "duration_seconds": 0.5},
            {"name": "smoke", "passed": False, "returncode": 2, "duration_seconds": 2.0},
            {"name": "missing_code", "passed": True, "duration_seconds": 0.0},
        ],
    }
    output = format_table_summary(data)
    assert "FAIL" in output
    assert "exit=1" in output
    assert "rc=2" in output
    assert "0.500s" in output
    assert "2.000s" in output
    assert "-" in output
    assert "Total: FAIL | 2.500s" in output


def test_format_table_summary_dry_run_steps() -> None:
    data = {
        "dry_run": True,
        "passed": True,
        "total_duration_seconds": 0.0,
        "steps": [
            {"name": "lint", "dry_run": True, "duration_seconds": 0.0},
            {"name": "pytest", "dry_run": True, "duration_seconds": 0.0},
        ],
    }
    output = format_table_summary(data)
    for col in ("STAGE", "STATUS", "DURATION", "DETAIL"):
        assert col in output
    assert "DRY-RUN" in output
    assert "0.000s" in output
    assert "Total: DRY-RUN | 0.000s" in output


def test_format_table_summary_empty_steps() -> None:
    pass_output = format_table_summary({"status": "pass", "steps": [], "total_duration_seconds": 0.25})
    assert "(no stages)" in pass_output
    assert "Total: PASS | 0.250s" in pass_output

    fail_output = format_table_summary({"status": "fail", "total_duration_seconds": 0.0})
    assert "(no stages)" in fail_output
    assert "Total: FAIL | 0.000s" in fail_output

    dry_output = format_table_summary({"dry_run": True, "steps": []})
    assert "(no stages)" in dry_output
    assert "Total: DRY-RUN | 0.000s" in dry_output


def test_cli_dry_run_format_table(capsys) -> None:
    rc = main(["--dry-run", "--format", "table", "--repo", str(REPO_ROOT)])
    out = capsys.readouterr().out
    assert rc == 0
    for col in ("STAGE", "STATUS", "DURATION", "DETAIL"):
        assert col in out
    assert "DRY-RUN" in out
    assert "Total: DRY-RUN" in out


def test_cli_backward_compatibility(capsys) -> None:
    rc_default = main(["--dry-run", "--repo", str(REPO_ROOT)])
    out_default = capsys.readouterr().out
    assert rc_default == 0
    assert "Fast Gate Local (DRY-RUN)" in out_default

    rc_summary = main(["--dry-run", "--json-summary", "--repo", str(REPO_ROOT)])
    out_summary = capsys.readouterr().out
    assert rc_summary == 0
    lines = out_summary.strip().splitlines()
    assert len(lines) == 1
    data = json.loads(lines[0])
    assert set(data.keys()) == {
        "schema_version",
        "passed",
        "status",
        "total_duration_seconds",
        "stages",
    }
    assert data["schema_version"] == RECEIPT_SCHEMA_VERSION
    assert data["passed"] is True
    assert data["status"] == "pass"
    assert isinstance(data["stages"], list)
