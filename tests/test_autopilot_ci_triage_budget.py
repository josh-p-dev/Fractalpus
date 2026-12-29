"""Behavioral tests for bounded wall-clock deadline & parallel log fetch in ci_triage_v2."""

from __future__ import annotations

import json
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from fractalpus.autopilot.ci_triage_v2 import CITriageSniperV2


def _make_failing_pr(pr_number: int, run_id: int, job_id: int) -> dict[str, Any]:
    return {
        "number": pr_number,
        "headRefName": f"feat/pr-{pr_number}",
        "headRefOid": f"{pr_number:040x}",
        "url": f"https://github.com/org/repo/pull/{pr_number}",
        "title": f"PR #{pr_number}",
        "files": [{"path": f"fractalpus/mod_{pr_number}.py"}],
        "statusCheckRollup": [
            {
                "name": "pytest",
                "conclusion": "FAILURE",
                "detailsUrl": f"https://github.com/org/repo/actions/runs/{run_id}/job/{job_id}",
            }
        ],
    }


def test_ci_triage_bounded_deadline_defers_hanging_prs_without_blocking(tmp_path: Path) -> None:
    """Six failing PRs (2 fast, 4 hanging) under deadline_sec=1.5 must return in <2.5s."""
    prs = [_make_failing_pr(100 + i, 5000 + i, 9000 + i) for i in range(6)]
    release_hung = threading.Event()

    def runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "pr", "list"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(prs), stderr="")
        if cmd[:3] == ["gh", "run", "view"]:
            run_id = int(cmd[3])
            if run_id in (5000, 5001):
                time.sleep(0.05)
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=f"FAILED fractalpus/mod_{100 + (run_id - 5000)}.py::test_x\nAssertionError",
                    stderr="",
                )
            # Simulate hung gh run view for the remaining 4 PRs.
            release_hung.wait(timeout=8.0)
            return subprocess.CompletedProcess(cmd, 0, stdout="too late", stderr="")
        if "worktree" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    sniper = CITriageSniperV2(
        repo_root=tmp_path,
        use_jev=False,
        dry_run=True,
        deadline_sec=1.5,
        subprocess_runner=runner,
    )

    t0 = time.monotonic()
    try:
        result = sniper.run_once()
    finally:
        release_hung.set()
    wall_sec = time.monotonic() - t0

    assert result["ok"] is True
    assert wall_sec < 2.5, f"Expected bounded return <2.5s, got {wall_sec:.2f}s"
    assert result["budget_exhausted"] is True
    assert isinstance(result["elapsed_ms"], (int, float))
    assert result["elapsed_ms"] > 0
    assert sorted(result["processed_prs"]) == [100, 101]
    assert sorted(result["deferred_prs"]) == [102, 103, 104, 105]


def test_ci_triage_parallel_fetches_faster_than_serial(tmp_path: Path) -> None:
    """Four 0.25s failing-PR log fetches must execute in parallel well under 1.0s serial sum."""
    prs = [_make_failing_pr(200 + i, 6000 + i, 8000 + i) for i in range(4)]

    def runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "pr", "list"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(prs), stderr="")
        if cmd[:3] == ["gh", "run", "view"]:
            time.sleep(0.25)
            run_id = int(cmd[3])
            pr_num = 200 + (run_id - 6000)
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=f"FAILED fractalpus/mod_{pr_num}.py::test_fast\nAssertionError",
                stderr="",
            )
        if "worktree" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    sniper = CITriageSniperV2(
        repo_root=tmp_path,
        use_jev=False,
        dry_run=True,
        deadline_sec=10.0,
        subprocess_runner=runner,
    )

    t0 = time.monotonic()
    result = sniper.run_once()
    wall_sec = time.monotonic() - t0

    assert result["ok"] is True
    assert wall_sec < 0.75, f"Expected parallel wall time <0.75s (serial ~1.0s), got {wall_sec:.2f}s"
    assert result["budget_exhausted"] is False
    assert result["deferred_prs"] == []
    assert sorted(result["processed_prs"]) == [200, 201, 202, 203]
    assert len(result["actions"]) == 4


def test_default_run_cmd_clamps_timeout_and_handles_expiry(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """_default_run_cmd clamps per-call timeout to [1.0, 8.0] and converts TimeoutExpired."""
    seen_timeouts: list[float] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen_timeouts.append(float(kwargs["timeout"]))
        if cmd == ["hang"]:
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    sniper = CITriageSniperV2(repo_root=tmp_path, use_jev=False, dry_run=True)

    assert sniper._default_run_cmd(["fast"], timeout=0.2).returncode == 0
    assert sniper._default_run_cmd(["fast"], timeout=25.0).returncode == 0
    assert sniper._default_run_cmd(["fast"], timeout=4.5).returncode == 0
    hung = sniper._default_run_cmd(["hang"], timeout=3.0)
    assert hung.returncode == 124
    assert hung.stderr == "timeout"
    assert seen_timeouts == [1.0, 8.0, 4.5, 3.0]
