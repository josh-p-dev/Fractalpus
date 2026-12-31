"""E2E regression tests for ``fractalpus bus retire --no-worktree-cleanup`` parity (#7025)."""

from __future__ import annotations

import json
import subprocess
import sys


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "fractalpus", *args],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def test_bus_retire_help_advertises_no_worktree_cleanup() -> None:
    proc = _run_cli("bus", "retire", "--help")
    assert proc.returncode == 0, f"stderr={proc.stderr}"
    assert "--no-worktree-cleanup" in proc.stdout


def test_bus_retire_single_cid_no_worktree_cleanup_dry_run_exits_0() -> None:
    proc = _run_cli(
        "bus",
        "retire",
        "--no-worktree-cleanup",
        "--cid",
        "dummy-e2e-cid",
        "--dry-run",
    )
    assert proc.returncode == 0, f"stdout={proc.stdout} stderr={proc.stderr}"
    payload = json.loads(proc.stdout)
    assert payload["conversation_id"] == "dummy-e2e-cid"
    assert payload["dry_run"] is True


def test_bus_retire_positional_cid_no_worktree_cleanup_dry_run_exits_0() -> None:
    proc = _run_cli(
        "bus",
        "retire",
        "--no-worktree-cleanup",
        "dummy-pos-cid",
        "--dry-run",
    )
    assert proc.returncode == 0, f"stdout={proc.stdout} stderr={proc.stderr}"
    payload = json.loads(proc.stdout)
    assert payload["conversation_id"] == "dummy-pos-cid"
    assert payload["dry_run"] is True


def test_bus_retire_batch_cids_no_worktree_cleanup_dry_run_exits_0() -> None:
    proc = _run_cli(
        "bus",
        "retire",
        "--cids",
        "dummy-batch-1",
        "dummy-batch-2",
        "--no-worktree-cleanup",
        "--dry-run",
    )
    assert proc.returncode == 0, f"stdout={proc.stdout} stderr={proc.stderr}"
    payload = json.loads(proc.stdout)
    assert payload.get("dry_run") is True
    assert payload.get("batch") is True
    assert payload.get("error_count") == 0


def test_bus_resume_help_exits_0() -> None:
    proc = _run_cli("bus-resume", "--help")
    assert proc.returncode == 0, f"stderr={proc.stderr}"
    assert "--auto-replace-zombies" in proc.stdout
