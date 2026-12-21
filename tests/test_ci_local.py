"""Unit tests for fractalpus.ci_local elegance gate integration."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

from fractalpus import ci_local


def _fake_ok_run(*args, **kwargs):
    return subprocess.CompletedProcess(args=args[0] if args else [], returncode=0)


def test_run_fast_gate_backwards_compatible_dry_run(tmp_path: Path) -> None:
    """run_fast_gate without elegance kwargs keeps the 6-step dry-run contract."""
    with (
        patch.object(ci_local, "resolve_base_ref", return_value="main"),
        patch.object(ci_local, "collect_changed_files", return_value=[]),
        patch.object(
            ci_local,
            "select_tests_with_pcp_rule",
            return_value={"pytest_targets": ["tests/test_ci_local.py"], "reason": "test"},
        ),
    ):
        receipt = ci_local.run_fast_gate(tmp_path, base_ref="main", dry_run=True, force_all=False)

    assert receipt["passed"] is True
    assert receipt["dry_run"] is True
    assert len(receipt["steps"]) == 6
    assert "elegance" not in receipt
    assert all(s["name"] != "elegance_gate" for s in receipt["steps"])


def test_run_fast_gate_elegance_dry_run_appends_step(tmp_path: Path) -> None:
    """In dry-run mode, elegance=True appends a dry-run elegance_gate step without failing."""
    with (
        patch.object(ci_local, "resolve_base_ref", return_value="main"),
        patch.object(ci_local, "collect_changed_files", return_value=[]),
        patch.object(
            ci_local,
            "select_tests_with_pcp_rule",
            return_value={"pytest_targets": ["tests/test_ci_local.py"], "reason": "test"},
        ),
    ):
        receipt = ci_local.run_fast_gate(tmp_path, dry_run=True, elegance=True)

    assert receipt["passed"] is True
    names = [s["name"] for s in receipt["steps"]]
    assert names[-1] == "elegance_gate"
    assert receipt["steps"][-1]["dry_run"] is True
    assert receipt["steps"][-1]["exit_code"] == 0


def test_run_fast_gate_elegance_warning_only_on_p1(tmp_path: Path) -> None:
    """elegance=True reports P1 findings in receipt['elegance'] without failing the gate."""
    p1_audit = {
        "elegance_score": 85,
        "p1_count": 1,
        "p2_count": 2,
        "files": [{"path": "a.py"}],
        "strict": False,
        "ok": True,
    }
    with (
        patch.object(ci_local, "resolve_base_ref", return_value="main"),
        patch.object(ci_local, "collect_changed_files", return_value=["a.py"]),
        patch.object(
            ci_local,
            "select_tests_with_pcp_rule",
            return_value={"pytest_targets": ["tests/test_ci_local.py"], "reason": "test"},
        ),
        patch.object(ci_local.subprocess, "run", side_effect=_fake_ok_run),
        patch("fractalpus.elegance_gate.audit_changed_elegance", return_value=p1_audit),
    ):
        receipt = ci_local.run_fast_gate(tmp_path, dry_run=False, elegance=True)

    assert receipt["passed"] is True
    assert receipt["elegance"] == {
        "elegance_score": 85,
        "p1_count": 1,
        "p2_count": 2,
        "files_checked": 1,
        "strict": False,
        "ok": True,
    }
    el_step = next(s for s in receipt["steps"] if s["name"] == "elegance_gate")
    assert el_step["exit_code"] == 0

    summary = ci_local._format_human_summary(receipt)
    assert "Elegance (warn): OK | score=85 | files=1 | p1=1 | p2=2" in summary


def test_run_fast_gate_elegance_strict_fails_on_p1(tmp_path: Path) -> None:
    """elegance_strict=True fails the gate when P1 findings are reported."""
    p1_audit = {
        "elegance_score": 70,
        "p1_count": 2,
        "p2_count": 0,
        "files": [{"path": "a.py"}, {"path": "b.py"}],
        "strict": True,
        "ok": False,
    }
    with (
        patch.object(ci_local, "resolve_base_ref", return_value="main"),
        patch.object(ci_local, "collect_changed_files", return_value=["a.py", "b.py"]),
        patch.object(
            ci_local,
            "select_tests_with_pcp_rule",
            return_value={"pytest_targets": ["tests/test_ci_local.py"], "reason": "test"},
        ),
        patch.object(ci_local.subprocess, "run", side_effect=_fake_ok_run),
        patch("fractalpus.elegance_gate.audit_changed_elegance", return_value=p1_audit),
    ):
        receipt = ci_local.run_fast_gate(tmp_path, dry_run=False, elegance_strict=True)

    assert receipt["passed"] is False
    assert receipt["elegance"] == {
        "elegance_score": 70,
        "p1_count": 2,
        "p2_count": 0,
        "files_checked": 2,
        "strict": True,
        "ok": False,
    }
    el_step = next(s for s in receipt["steps"] if s["name"] == "elegance_gate")
    assert el_step["exit_code"] == 1

    summary = ci_local._format_human_summary(receipt)
    assert "Elegance (strict): FAIL | score=70 | files=2 | p1=2 | p2=0" in summary


def test_cli_main_elegance_and_strict_flags(tmp_path: Path, capsys) -> None:
    """ci_local.main wires --elegance and --elegance-strict into run_fast_gate and JSON output."""
    fake_receipt = {
        "repo_root": str(tmp_path),
        "base_ref": "main",
        "workflow": {"exists": True, "jobs": [], "default_pytest_targets": ["tests"]},
        "changed_files": ["a.py"],
        "pytest_targets": ["tests/test_ci_local.py"],
        "selection_reason": "test",
        "xdist_available": False,
        "dry_run": False,
        "passed": False,
        "total_duration_seconds": 0.1,
        "steps": [
            {
                "name": "elegance_gate",
                "command": ["python", "-m", "fractalpus.elegance_gate", "--strict"],
                "exit_code": 1,
                "duration_seconds": 0.05,
                "dry_run": False,
            }
        ],
        "elegance": {
            "elegance_score": 85,
            "p1_count": 1,
            "p2_count": 0,
            "files_checked": 1,
            "strict": True,
            "ok": False,
        },
    }
    with patch.object(ci_local, "run_fast_gate", return_value=fake_receipt) as mock_run:
        rc = ci_local.main(["--repo", str(tmp_path), "--elegance", "--elegance-strict", "--json"])

    assert rc == 1
    assert mock_run.call_args.kwargs["elegance"] is True
    assert mock_run.call_args.kwargs["elegance_strict"] is True
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert payload["elegance"]["p1_count"] == 1
    assert payload["elegance"]["strict"] is True
