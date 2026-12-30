"""Behavioral regression tests for #4502, #4503, and #4510 (Autopilot worktree protection & health)."""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from fractalpus.autopilot.daemon_supervisor import (
    AutopilotDaemonSupervisor,
    _terminate_pid,
    current_cancel_event,
)
from fractalpus.autopilot.disk_worktree_watchdog import (
    DiskWorktreeWatchdog,
    collect_active_shift_worktree_info,
)
from fractalpus.autopilot.heartbeat_cells.watchdog_v2 import HeartbeatWatchdogV2
from fractalpus.autopilot.heartbeat_supervisor import DynamicResourceGovernor
from fractalpus.autopilot.merge_train_v2 import (
    MergeTrainDaemonV2,
    match_worktree_for_branch,
)
from fractalpus.commands import autopilot_cmd
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    assert proc.returncode == 0, f"git {' '.join(args)} failed: {proc.stderr or proc.stdout}"
    return proc


def _init_temp_git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "README.md").write_text("initial\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")
    return repo


def _skipped_reason(skipped: dict[str, str], target: Path) -> str | None:
    norm_target = os.path.normcase(os.path.realpath(str(target)))
    for k, v in skipped.items():
        if os.path.normcase(os.path.realpath(k)) == norm_target:
            return v
    return None


def _healthy_governor(repo_dir: Path) -> DynamicResourceGovernor:
    return DynamicResourceGovernor(
        repo_root=repo_dir,
        ram_probe=lambda: 32.0,
        cpu_probe=lambda: 10.0,
        worktree_probe=lambda: 2,
        clock=lambda: 1000.0,
    )


# ---------------------------------------------------------------------------
# #4502: DiskWorktreeWatchdog protection of fresh, locked, and active worktrees
# ---------------------------------------------------------------------------
def test_4502_fresh_clean_worktree_never_pruned(tmp_path: Path) -> None:
    repo = _init_temp_git_repo(tmp_path)
    wt_fresh = tmp_path / "wt-fresh"
    _git(repo, "worktree", "add", "-b", "feat/fresh-agent", str(wt_fresh), "main")

    # Default min_age_seconds protects recent worktree
    wd_default = DiskWorktreeWatchdog(repo)
    receipt = wd_default.sweep(dry_run=False, base_ref="main")
    assert receipt.stale_merged_candidates == []
    assert receipt.removed_worktrees == []
    assert wt_fresh.exists()
    assert _skipped_reason(receipt.skipped_protected, wt_fresh) == "recent_worktree"

    # Even with min_age_seconds=0, a 0-commit freshly branched worktree (head == main) is protected
    wd_zero_age = DiskWorktreeWatchdog(repo, min_age_seconds=0.0)
    receipt2 = wd_zero_age.sweep(dry_run=False, base_ref="main")
    assert receipt2.stale_merged_candidates == []
    assert receipt2.removed_worktrees == []
    assert wt_fresh.exists()
    assert _skipped_reason(receipt2.skipped_protected, wt_fresh) == "fresh_branch_no_commits"


def test_4502_locked_worktree_never_pruned(tmp_path: Path) -> None:
    repo = _init_temp_git_repo(tmp_path)
    wt_locked = tmp_path / "wt-locked"
    _git(repo, "worktree", "add", "-b", "feat/locked-agent", str(wt_locked), "main")
    _git(repo, "worktree", "lock", str(wt_locked), "--reason", "active sniper")

    # Advance main so wt_locked is strictly behind main
    (repo / "README.md").write_text("v2\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "advance main")

    wd = DiskWorktreeWatchdog(repo, min_age_seconds=0.0)
    receipt = wd.sweep(dry_run=False, base_ref="main")
    assert receipt.stale_merged_candidates == []
    assert receipt.removed_worktrees == []
    assert wt_locked.exists()
    assert _skipped_reason(receipt.skipped_protected, wt_locked) == "locked_worktree"


def test_4502_old_genuinely_merged_worktree_is_reclaimed(tmp_path: Path) -> None:
    repo = _init_temp_git_repo(tmp_path)
    wt_old = tmp_path / "wt-old-merged"
    _git(repo, "worktree", "add", "-b", "feat/old-merged", str(wt_old), "main")
    # Advance main so wt_old HEAD is strictly an ancestor of main (merged)
    (repo / "README.md").write_text("v2\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "advance main")

    # Backdate mtime past min_age_seconds
    old_ts = time.time() - 7200.0
    os.utime(wt_old, (old_ts, old_ts))
    os.utime(wt_old / ".git", (old_ts, old_ts))

    wd = DiskWorktreeWatchdog(repo, min_age_seconds=1800.0)
    receipt = wd.sweep(dry_run=False, base_ref="main")
    assert receipt.reclaimed_count == 1
    assert not wt_old.exists()


def test_4502_daemon_supervisor_protects_active_shift_worktrees(tmp_path: Path) -> None:
    repo = _init_temp_git_repo(tmp_path)
    shifts_dir = repo / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True)

    wt_active = tmp_path / "wt-active-shift"
    _git(repo, "worktree", "add", "-b", "feat/active-shift", str(wt_active), "main")
    # Advance main & backdate mtime so ONLY active shift protection saves it
    (repo / "README.md").write_text("v2\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "advance main")
    old_ts = time.time() - 7200.0
    os.utime(wt_active, (old_ts, old_ts))
    os.utime(wt_active / ".git", (old_ts, old_ts))

    (shifts_dir / "shift_1.json").write_text(
        json.dumps({"cid": "cid-1", "status": "active", "worktree": str(wt_active)}),
        encoding="utf-8",
    )

    active_paths, _ = collect_active_shift_worktree_info(repo, shifts_dir=shifts_dir)
    assert os.path.normcase(os.path.realpath(str(wt_active))) in active_paths

    sup = AutopilotDaemonSupervisor(
        repo_dir=repo,
        shifts_dir=shifts_dir,
        subsystems=("disk_worktree_watchdog",),
        governor=_healthy_governor(repo),
    )
    res = sup._run_disk_worktree_watchdog(dry_run=False)
    assert res["status"] == "ok"
    assert res["reclaimed_count"] == 0
    assert wt_active.exists()
    assert _skipped_reason(res["receipt"]["skipped_protected"], wt_active) == "active_worktree"


# ---------------------------------------------------------------------------
# #4503: Cooperative cancellation eviction & unified active_worktrees
# ---------------------------------------------------------------------------
def test_4503_cooperative_in_process_thread_evicts_cleanly_on_expiry(tmp_path: Path) -> None:
    sup = AutopilotDaemonSupervisor(
        repo_dir=tmp_path,
        subsystems=("stigmergic_reaper",),
        governor=_healthy_governor(tmp_path),
        clock=lambda: 1000.0,
    )
    started_evt = threading.Event()
    cancel_evt = threading.Event()

    def _cooperative_worker() -> None:
        started_evt.set()
        cancel_evt.wait(timeout=5.0)

    t = threading.Thread(target=_cooperative_worker, daemon=True)
    t.start()
    assert started_evt.wait(timeout=2.0)

    sup._in_flight["stigmergic_reaper"] = {
        "name": "stigmergic_reaper",
        "thread": t,
        "t0_mono": time.monotonic() - 120.0,
        "lease_ttl_s": 60.0,
        "lease_expires_mono": time.monotonic() - 60.0,
        "cancel_event": cancel_evt,
        "evicted": False,
    }

    evicted = sup.evict_expired_in_flight("stigmergic_reaper")
    assert evicted == ["stigmergic_reaper"]
    assert cancel_evt.is_set() is True
    assert "stigmergic_reaper" not in sup._in_flight
    assert not t.is_alive()

    # Subsequent tick must not report previous_execution_still_running
    tick = sup.tick(dry_run=True, force_all=True)
    assert tick["status"] == "running"
    assert tick["last_errors"] == []


def test_4503_unified_active_worktrees_probe_in_real_git_repo(tmp_path: Path) -> None:
    repo = _init_temp_git_repo(tmp_path)
    wt_extra = repo / ".worktrees" / "wt-extra"
    _git(repo, "worktree", "add", "-b", "feat/extra", str(wt_extra), "main")

    sup = AutopilotDaemonSupervisor(repo_dir=repo, subsystems=("heartbeat",))
    bp = sup.evaluate_backpressure()
    assert bp["active_worktrees"] == 2
    assert sup.governor.evaluate()["active_worktrees"] == 2


# ---------------------------------------------------------------------------
# #4510: Sibling bugs (merge_train_v2, autopilot_cmd, WatchdogV2, degraded, PID guard)
# ---------------------------------------------------------------------------
def test_4510_merge_train_skips_locked_and_dirty_worktrees(tmp_path: Path) -> None:
    porcelain = (
        f"worktree {tmp_path / 'repo'}\nHEAD aaa\nbranch refs/heads/main\n\n"
        f"worktree {tmp_path / 'wt-locked'}\nHEAD bbb\nbranch refs/heads/feat/x\nlocked active\n\n"
        f"worktree {tmp_path / 'wt-unlocked'}\nHEAD bbb\nbranch refs/heads/feat/x\n\n"
    )
    matches = match_worktree_for_branch(porcelain, "feat/x", repo_root=tmp_path / "repo")
    assert matches == [tmp_path / "wt-unlocked"]

    repo = _init_temp_git_repo(tmp_path)
    wt_dirty = tmp_path / "wt-dirty"
    _git(repo, "worktree", "add", "-b", "feat/dirty-branch", str(wt_dirty), "main")
    (wt_dirty / "wip.txt").write_text("uncommitted\n", encoding="utf-8")

    daemon = MergeTrainDaemonV2(repo_dir=repo, dry_run=False)
    removed = daemon._cleanup_worktrees_for_branch("feat/dirty-branch")
    assert removed == []
    assert wt_dirty.exists()


def test_4510_autopilot_cmd_reports_failure_on_nonzero_exit_and_empty_subsystems(
    tmp_path: Path, monkeypatch: Any
) -> None:
    # Empty explicit --subsystems "" must be rejected, not fall back to all subsystems
    res_empty = autopilot_cmd._start_detached_background(
        repo_dir=tmp_path,
        interval=5.0,
        dry_run=True,
        max_ticks=1,
        subsystems=[],
        shifts_dir=None,
    )
    assert res_empty["ok"] is False
    assert res_empty["status"] == "error"

    # Non-zero exit code from child must report ok=False and status="failed"
    class _DeadProc:
        pid = 99999

        def poll(self) -> int:
            return 2

    monkeypatch.setattr(
        autopilot_cmd,
        "spawn_detached_autopilot",
        lambda cmd, cwd: (_DeadProc(), {"detached": True}),
    )
    res_fail = autopilot_cmd._start_detached_background(
        repo_dir=tmp_path,
        interval=5.0,
        dry_run=True,
        max_ticks=1,
        subsystems=["heartbeat"],
        shifts_dir=None,
    )
    assert res_fail["ok"] is False
    assert res_fail["status"] == "failed"
    assert res_fail["exit_code"] == 2


def test_4510_heartbeat_watchdog_v2_enforces_heartbeat_freshness(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir(parents=True)
    (ops / "autopilot_daemon.pid").write_text(json.dumps({"pid": 12345}), encoding="utf-8")
    # Write a stale heartbeat timestamp (600s old)
    (ops / "autopilot_daemon.json").write_text(
        json.dumps({"last_tick_utc": "2026-01-01T00:00:00Z"}),
        encoding="utf-8",
    )
    stale_now = 1767225600.0 + 600.0  # 2026-01-01T00:10:00Z
    wd = HeartbeatWatchdogV2(
        tmp_path,
        max_heartbeat_stale_sec=180.0,
        pid_alive_fn=lambda pid: True,
        clock=lambda: stale_now,
    )
    restarted_calls: list[int] = []
    res = wd.check_and_heal(spawn_fn=lambda: (restarted_calls.append(1) or {"ok": True, "pid": 54321}))
    assert res["action"] == "restarted"
    assert res["reason"] == "stale_heartbeat"
    assert res["stale_heartbeat"] is True
    assert len(restarted_calls) == 1


def test_4510_degraded_subsystem_status_not_coerced_to_ok(tmp_path: Path) -> None:
    sup = AutopilotDaemonSupervisor(
        repo_dir=tmp_path,
        subsystems=("disk_worktree_watchdog",),
        governor=_healthy_governor(tmp_path),
    )
    sup._run_disk_worktree_watchdog = lambda *, dry_run: {  # type: ignore[method-assign]
        "status": "degraded",
        "error": "simulated_watchdog_degraded",
    }
    tick = sup.tick(dry_run=True, force_all=True)
    assert tick["status"] == "degraded"
    assert tick["subsystems"]["disk_worktree_watchdog"]["ok"] is False
    assert tick["subsystems"]["disk_worktree_watchdog"]["status"] == "degraded"


def test_4510_terminate_pid_refuses_unrelated_process(monkeypatch: Any) -> None:
    import fractalpus.autopilot.daemon_supervisor as ds

    monkeypatch.setattr(ds, "_is_autopilot_process", lambda pid: False)
    assert _terminate_pid(999999) is False
    assert current_cancel_event() is None
