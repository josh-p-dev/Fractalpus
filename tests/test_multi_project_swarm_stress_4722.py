"""Live zero-mock test suite for Issue #4722 multi-project 3-repo stress crucible."""

from __future__ import annotations

import json
import subprocess
import sys

from fractalpus.autopilot.cross_os_proc import is_pid_alive
from fractalpus.crucibles.multi_project_stress import run_multi_project_stress_crucible
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


def _assert_crucible_payload(result: dict) -> None:
    assert result["ok"] is True, result.get("summary")
    assert result["hub_pid"] > 0
    assert result["repos_enrolled"] == 3
    assert result["rss_mb"] > 0.0

    lat = result["tick_latency_ms"]
    assert lat["samples"] >= 3
    assert lat["p50"] >= 0.0
    assert lat["p95"] >= lat["p50"]
    assert lat["max"] >= lat["p95"]

    assert result["leases_admitted"] >= 6
    assert result["leases_reclaimed_dead_pid"] >= 1

    fault_iso = result["per_repo_fault_isolation"]
    assert fault_iso["ok"] is True
    assert len(fault_iso["healthy_repos"]) == 2

    cargo = result["shared_cargo_target_dirs"]
    assert cargo["ok"] is True
    assert cargo["distinct_per_repo"] is True
    for repo_info in cargo["repos"].values():
        assert repo_info["ok"] is True
        target = repo_info["repo_target_dir"]
        assert all(wt_t == target for wt_t in repo_info["worktree_target_dirs"])

    assert result["orphan_worktrees_remaining"] == 0
    assert isinstance(result["summary"], str) and result["summary"]
    assert not is_pid_alive(int(result["hub_pid"]))


def test_multi_project_swarm_stress_crucible_live() -> None:
    result = run_multi_project_stress_crucible()
    _assert_crucible_payload(result)


def test_multi_project_swarm_stress_crucible_cli_json() -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "fractalpus.crucibles.multi_project_stress", "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=90.0,
        **windows_silent_subprocess_kwargs(),
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    payload = json.loads(proc.stdout)
    _assert_crucible_payload(payload)
