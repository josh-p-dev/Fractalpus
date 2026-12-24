"""Unit tests for --json-summary in fractalpus.ci_local."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.ci_local import (
    RECEIPT_SCHEMA_VERSION,
    build_json_summary,
    main,
    run_fast_gate,
)


REPO_ROOT = Path(__file__).resolve().parent.parent


def test_build_json_summary_passing_receipt() -> None:
    receipt = {
        "schema_version": "1.0",
        "passed": True,
        "total_duration_seconds": 1.23456,
        "steps": [
            {"name": "lint", "passed": True, "returncode": 0, "duration_seconds": 0.12349},
            {"name": "pytest", "passed": True, "returncode": 0, "duration_seconds": 1.11107},
        ],
    }
    summary = build_json_summary(receipt)
    assert summary == {
        "schema_version": "1.0",
        "passed": True,
        "status": "pass",
        "total_duration_seconds": 1.235,
        "stages": [
            {"name": "lint", "passed": True, "exit_code": 0, "duration_seconds": 0.123},
            {"name": "pytest", "passed": True, "exit_code": 0, "duration_seconds": 1.111},
        ],
    }


def test_build_json_summary_failing_receipt() -> None:
    receipt = {
        "passed": False,
        "total_duration_seconds": 2.5,
        "steps": [
            {"name": "lint", "passed": True, "returncode": 0, "duration_seconds": 0.5},
            {"name": "pytest", "passed": False, "returncode": 1, "duration_seconds": 2.0},
            "ignored-non-dict",
        ],
    }
    summary = build_json_summary(receipt)
    assert summary["schema_version"] == RECEIPT_SCHEMA_VERSION
    assert summary["passed"] is False
    assert summary["status"] == "fail"
    assert summary["total_duration_seconds"] == 2.5
    assert len(summary["stages"]) == 2
    assert summary["stages"][1] == {
        "name": "pytest",
        "passed": False,
        "exit_code": 1,
        "duration_seconds": 2.0,
    }


def test_build_json_summary_from_real_dry_run_receipt() -> None:
    receipt = run_fast_gate(repo_root=REPO_ROOT, base_ref="HEAD", dry_run=True)
    summary = build_json_summary(receipt)
    assert summary["passed"] is True
    assert summary["status"] == "pass"
    assert len(summary["stages"]) > 0
    for stage in summary["stages"]:
        assert stage["passed"] is True
        assert stage["exit_code"] == 0


def test_build_json_summary_changed_payload_without_steps() -> None:
    payload = {
        "schema_version": RECEIPT_SCHEMA_VERSION,
        "status": "pass",
    }
    summary = build_json_summary(payload)
    assert summary == {
        "schema_version": RECEIPT_SCHEMA_VERSION,
        "passed": True,
        "status": "pass",
        "total_duration_seconds": 0.0,
        "stages": [],
    }

    fail_payload = {"status": "fail"}
    fail_summary = build_json_summary(fail_payload)
    assert fail_summary["passed"] is False
    assert fail_summary["status"] == "fail"
    assert fail_summary["stages"] == []


def test_cli_dry_run_json_summary(capsys) -> None:
    rc = main(["--repo", str(REPO_ROOT), "--dry-run", "--json-summary"])
    captured = capsys.readouterr()
    assert rc == 0
    lines = captured.out.strip().splitlines()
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


def test_cli_default_and_json_unchanged(capsys) -> None:
    rc_default = main(["--repo", str(REPO_ROOT), "--dry-run"])
    out_default = capsys.readouterr().out
    assert rc_default == 0
    assert out_default.strip()
    assert not out_default.lstrip().startswith("{")

    rc_json = main(["--repo", str(REPO_ROOT), "--dry-run", "--json"])
    out_json = capsys.readouterr().out
    assert rc_json == 0
    parsed = json.loads(out_json)
    assert "steps" in parsed
    assert "stages" not in parsed
    assert len(out_json.strip().splitlines()) > 1
