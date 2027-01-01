"""Tests for DD-1 Nightly 3-OS Chaos Gauntlet (#8469)."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

from fractalpus.chaos.live_bus_fault_suite import (
    THREE_OS_CHAOS_SCENARIO_IDS,
    heal_stale_git_index_lock,
    run_3os_chaos_suite,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "nightly-audits.yml"


def test_nightly_workflow_defines_3os_chaos_matrix_and_cli() -> None:
    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert "nightly-3os-chaos-gauntlet:" in text
    assert "fail-fast: false" in text
    for os_label in ("windows-latest", "macos-latest", "ubuntu-latest"):
        assert os_label in text
    assert re.search(
        r"python\s+-B\s+-m\s+fractalpus\.chaos\.gauntlet_runner\s+--suite\s+3os-chaos\s+--json-out",
        text,
    )
    assert "actions/upload-artifact@v4" in text


def test_run_3os_chaos_suite_end_to_end() -> None:
    result = run_3os_chaos_suite()
    assert result["suite"] == "3os-chaos"
    assert result["recovery_rate"] == 1.0
    assert result["orphaned_processes"] == 0
    assert result["leftover_worktrees"] == 0
    assert result["passed"] is True
    assert result["total_scenarios"] == len(THREE_OS_CHAOS_SCENARIO_IDS)
    assert result["recovered_count"] == len(THREE_OS_CHAOS_SCENARIO_IDS)
    scenario_ids = [r["scenario_id"] for r in result["receipts"]]
    assert tuple(scenario_ids) == THREE_OS_CHAOS_SCENARIO_IDS
    assert all(r["recovered"] is True for r in result["receipts"])


def test_gauntlet_runner_cli_3os_chaos_writes_json_receipt(tmp_path: Path) -> None:
    out_file = tmp_path / "chaos-gauntlet-receipt.json"
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.chaos.gauntlet_runner",
            "--suite",
            "3os-chaos",
            "--json-out",
            str(out_file),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    assert out_file.is_file()
    payload = json.loads(out_file.read_text(encoding="utf-8"))
    assert payload["recovery_rate"] == 1.0
    assert payload["orphaned_processes"] == 0
    assert payload["leftover_worktrees"] == 0
    assert payload["passed"] is True


def test_heal_stale_git_index_lock_refuses_live_pid(tmp_path: Path) -> None:
    git_dir = tmp_path / ".git"
    git_dir.mkdir(parents=True, exist_ok=True)
    lock_path = git_dir / "index.lock"

    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        lock_path.write_text(json.dumps({"pid": child.pid}), encoding="utf-8")
        result = heal_stale_git_index_lock(
            lock_path,
            stale_after_s=30.0,
            backoff_s=0.02,
            max_wait_s=0.08,
        )
        assert result["healed"] is False
        assert result["action"] == "refused_active_lock"
        assert result["backoff_attempts"] > 0
        assert lock_path.exists()
    finally:
        child.terminate()
        try:
            child.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=5.0)
