"""Unit and CLI tests for fractalpus.ci_local and scripts/run_fast_gate_local.py."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fractalpus import ci_local

CLI_SCRIPT = REPO_ROOT / "scripts" / "run_fast_gate_local.py"


def test_python_isolated_self_test() -> None:
    """python -I scripts/run_fast_gate_local.py --self-test must succeed."""
    proc = subprocess.run(
        [sys.executable, "-I", str(CLI_SCRIPT), "--self-test"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "ci_local self-test: OK" in proc.stdout


def test_python_isolated_dry_run_json() -> None:
    """python -I scripts/run_fast_gate_local.py --dry-run --json must emit valid receipt."""
    proc = subprocess.run(
        [sys.executable, "-I", str(CLI_SCRIPT), "--repo", str(REPO_ROOT), "--dry-run", "--json"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    receipt = json.loads(proc.stdout)
    assert receipt["dry_run"] is True
    assert receipt["passed"] is True
    assert isinstance(receipt["steps"], list)
    assert len(receipt["steps"]) == 6
    assert isinstance(receipt["pytest_targets"], list)
    assert isinstance(receipt["changed_files"], list)
    assert isinstance(receipt["total_duration_seconds"], (int, float))


def test_parse_ci_workflow_real_and_missing(tmp_path: Path) -> None:
    """parse_ci_workflow parses .github/workflows/ci.yml and handles missing files."""
    real_ci = REPO_ROOT / ".github" / "workflows" / "ci.yml"
    parsed = ci_local.parse_ci_workflow(real_ci)
    assert parsed["exists"] is True
    assert isinstance(parsed["jobs"], list)
    assert len(parsed["jobs"]) >= 1
    assert parsed["default_pytest_targets"] == ["tests"]

    missing = ci_local.parse_ci_workflow(tmp_path / "nonexistent.yml")
    assert missing == {"exists": False, "jobs": [], "default_pytest_targets": ["tests"]}


def test_build_fast_gate_steps_list() -> None:
    """build_fast_gate_steps returns the 6-step Fast gate sequence."""
    steps = ci_local.build_fast_gate_steps(REPO_ROOT, ["tests"])
    assert [s["name"] for s in steps] == [
        "public_hygiene",
        "org_bus_self_test",
        "gh_board_self_test",
        "guard_universal_safety_self_test",
        "borax_stub_audit",
        "pytest",
    ]
    for step in steps[:-1]:
        assert step["command"][:2] == [sys.executable, "-I"]


def test_select_tests_pcp_levels_and_all() -> None:
    """pcp/levels/*.md adds PCP regression tests; --all forces ['tests']."""
    sel_pcp = ci_local.select_tests_with_pcp_rule(
        REPO_ROOT,
        ["pcp/levels/L0.md"],
        force_all=False,
    )
    for pcp_test in ci_local.PCP_REGRESSION_TESTS:
        assert pcp_test in sel_pcp["pytest_targets"]

    sel_all = ci_local.select_tests_with_pcp_rule(
        REPO_ROOT,
        ["pcp/levels/L0.md"],
        force_all=True,
    )
    assert sel_all["full_matrix_required"] is True
    assert sel_all["pytest_targets"] == ["tests"]


def test_resolve_base_ref_fallback_when_origin_main_absent() -> None:
    """resolve_base_ref falls back cleanly when origin/main does not exist."""
    def fake_ref_exists(_repo_root: Path, ref: str) -> bool:
        return ref == "HEAD"

    with mock.patch.object(ci_local, "_git_ref_exists", side_effect=fake_ref_exists):
        resolved = ci_local.resolve_base_ref(REPO_ROOT, "origin/main")
    assert resolved == "HEAD"


def test_xdist_detection_and_fallback() -> None:
    """build_fast_gate_steps uses -n auto when xdist is available for multi-file targets."""
    with mock.patch.object(ci_local, "has_xdist", return_value=True):
        steps_multi = ci_local.build_fast_gate_steps(REPO_ROOT, ["tests"])
        pytest_cmd = steps_multi[-1]["command"]
        assert "-n" in pytest_cmd
        assert "auto" in pytest_cmd

        # Single existing file target skips -n auto
        steps_single = ci_local.build_fast_gate_steps(
            REPO_ROOT, ["tests/test_research_and_planning.py"]
        )
        assert "-n" not in steps_single[-1]["command"]

    with mock.patch.object(ci_local, "has_xdist", return_value=False):
        steps_no_xdist = ci_local.build_fast_gate_steps(REPO_ROOT, ["tests"])
        assert "-n" not in steps_no_xdist[-1]["command"]


def test_run_fast_gate_json_receipt_schema_and_failure_propagation(tmp_path: Path) -> None:
    """run_fast_gate records per-step exit codes, durations, targets, and changed files."""
    call_count = 0

    def fake_run(cmd: list[str], cwd: str, check: bool = False) -> subprocess.CompletedProcess[str]:
        nonlocal call_count
        call_count += 1
        rc = 1 if call_count == 2 else 0
        return subprocess.CompletedProcess(args=cmd, returncode=rc)

    with (
        mock.patch.object(ci_local, "resolve_base_ref", return_value="main"),
        mock.patch.object(ci_local, "collect_changed_files", return_value=["pcp/levels/L1.md"]),
        mock.patch.object(
            ci_local,
            "select_tests_with_pcp_rule",
            return_value={
                "pytest_targets": list(ci_local.PCP_REGRESSION_TESTS),
                "reason": "pcp rule",
            },
        ),
        mock.patch.object(ci_local.subprocess, "run", side_effect=fake_run),
    ):
        receipt = ci_local.run_fast_gate(repo_root=tmp_path, base_ref="origin/main", dry_run=False)

    assert receipt["passed"] is False
    assert receipt["base_ref"] == "main"
    assert receipt["changed_files"] == ["pcp/levels/L1.md"]
    assert receipt["pytest_targets"] == list(ci_local.PCP_REGRESSION_TESTS)
    assert isinstance(receipt["total_duration_seconds"], float)
    assert len(receipt["steps"]) == 6
    assert [s["exit_code"] for s in receipt["steps"]] == [0, 1, 0, 0, 0, 0]
    for step in receipt["steps"]:
        assert isinstance(step["duration_seconds"], float)
        assert step["dry_run"] is False
