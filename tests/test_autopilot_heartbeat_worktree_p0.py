"""Regression tests for TR-2 (#6680, P0): O(active) worktree scanning & heartbeat wakeup."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

from fractalpus.autopilot.disk_worktree_watchdog import DiskWorktreeWatchdog
from fractalpus.autopilot.heartbeat_supervisor import HeartbeatSupervisorDaemon


def _make_porcelain_output(entries: list[tuple[Path, str, str, bool]]) -> str:
    blocks: list[str] = []
    for wt_path, head, branch, locked in entries:
        lines = [f"worktree {wt_path}", f"HEAD {head}", f"branch refs/heads/{branch}"]
        if locked:
            lines.append("locked")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) + "\n"


def test_list_worktrees_220_recent_and_fresh_short_circuit_under_2s(tmp_path: Path) -> None:
    """220+ worktrees with recent/fresh/active/locked entries scan in O(active) & <2s."""
    repo = tmp_path / "repo"
    repo.mkdir()
    wt_root = repo / "worktrees"
    wt_root.mkdir()
    shifts_dir = repo / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True)

    main_wt = repo
    base_sha = "a" * 40
    old_sha = "b" * 40
    entries: list[tuple[Path, str, str, bool]] = [(main_wt, base_sha, "main", False)]

    active_wt = wt_root / "wt-active"
    active_wt.mkdir()
    entries.append((active_wt, old_sha, "feat/active", False))

    locked_wt = wt_root / "wt-locked"
    locked_wt.mkdir()
    entries.append((locked_wt, old_sha, "feat/locked", True))

    # 110 recent worktrees (younger than min_age_seconds) and 110 fresh-branch worktrees
    for i in range(110):
        wt_recent = wt_root / f"wt-recent-{i}"
        wt_recent.mkdir()
        entries.append((wt_recent, old_sha, f"feat/recent-{i}", False))

        wt_fresh = wt_root / f"wt-fresh-{i}"
        wt_fresh.mkdir()
        # Age mtime so only the fresh_branch_no_commits short-circuit triggers
        old_ts = time.time() - 7200.0
        os.utime(wt_fresh, (old_ts, old_ts))
        entries.append((wt_fresh, base_sha, f"feat/fresh-{i}", False))

    porcelain = _make_porcelain_output(entries)
    git_calls: list[list[str]] = []

    def fake_run_git(
        args: list[str],
        *,
        cwd: Path | None = None,
        timeout: float = 30.0,
    ) -> subprocess.CompletedProcess[str]:
        git_calls.append(list(args))
        if args == ["worktree", "list", "--porcelain"]:
            return subprocess.CompletedProcess(args, 0, porcelain, "")
        if args == ["rev-parse", "--verify", "HEAD"]:
            return subprocess.CompletedProcess(args, 0, base_sha + "\n", "")
        raise AssertionError(f"Unexpected per-worktree git subprocess: {args} (cwd={cwd})")

    watchdog = DiskWorktreeWatchdog(
        repo,
        active_worktree_paths=[active_wt],
        min_age_seconds=1800.0,
        shifts_dir=shifts_dir,
    )
    watchdog._run_git = fake_run_git  # type: ignore[method-assign]

    start = time.monotonic()
    records = watchdog.list_worktrees(base_ref="HEAD")
    elapsed = time.monotonic() - start

    assert len(records) == 223
    assert elapsed < 2.0
    # Only the two global queries ran — zero per-worktree git status / merge-base calls
    assert len(git_calls) == 2

    by_path = {r.path: r for r in records}
    assert by_path[str(active_wt)].protected_reason == "active_worktree"
    assert by_path[str(locked_wt)].protected_reason == "locked_worktree"
    assert by_path[str(wt_root / "wt-recent-0")].protected_reason == "recent_worktree"
    assert by_path[str(wt_root / "wt-fresh-0")].protected_reason == "fresh_branch_no_commits"


def test_list_worktrees_memoizes_merge_base_and_preserves_dirty(tmp_path: Path) -> None:
    """Identical HEAD SHAs memoize merge-base; dirty/active worktrees are never removed."""
    repo = tmp_path / "repo"
    repo.mkdir()
    wt_root = repo / "worktrees"
    wt_root.mkdir()
    shifts_dir = repo / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True)

    base_sha = "a" * 40
    shared_old_sha = "c" * 40
    old_ts = time.time() - 7200.0

    entries: list[tuple[Path, str, str, bool]] = [(repo, base_sha, "main", False)]
    dirty_wt = wt_root / "wt-dirty"
    dirty_wt.mkdir()
    os.utime(dirty_wt, (old_ts, old_ts))
    entries.append((dirty_wt, shared_old_sha, "feat/dirty", False))

    for i in range(5):
        wt = wt_root / f"wt-stale-{i}"
        wt.mkdir()
        os.utime(wt, (old_ts, old_ts))
        entries.append((wt, shared_old_sha, f"feat/stale-{i}", False))

    porcelain = _make_porcelain_output(entries)
    merge_base_calls = 0

    def fake_run_git(
        args: list[str],
        *,
        cwd: Path | None = None,
        timeout: float = 30.0,
    ) -> subprocess.CompletedProcess[str]:
        nonlocal merge_base_calls
        if args == ["worktree", "list", "--porcelain"]:
            return subprocess.CompletedProcess(args, 0, porcelain, "")
        if args == ["rev-parse", "--verify", "HEAD"]:
            return subprocess.CompletedProcess(args, 0, base_sha + "\n", "")
        if args == ["status", "--porcelain"]:
            if cwd == dirty_wt:
                return subprocess.CompletedProcess(args, 0, " M src/app.py\n", "")
            return subprocess.CompletedProcess(args, 0, "", "")
        if args[:2] == ["merge-base", "--is-ancestor"]:
            merge_base_calls += 1
            return subprocess.CompletedProcess(args, 0, "", "")
        return subprocess.CompletedProcess(args, 0, "", "")

    watchdog = DiskWorktreeWatchdog(repo, min_age_seconds=1800.0, shifts_dir=shifts_dir)
    watchdog._run_git = fake_run_git  # type: ignore[method-assign]

    receipt = watchdog.sweep(dry_run=True, base_ref="HEAD")
    assert merge_base_calls == 1
    assert receipt.skipped_protected[str(dirty_wt)] == "dirty_worktree"
    assert str(dirty_wt) not in receipt.stale_merged_candidates
    assert len(receipt.stale_merged_candidates) == 5


def test_list_worktrees_scan_deadline_fails_closed(tmp_path: Path) -> None:
    """When scan_deadline_seconds expires, uninspected worktrees are deferred (never removed)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    wt_root = repo / "worktrees"
    wt_root.mkdir()
    shifts_dir = repo / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True)

    base_sha = "a" * 40
    old_sha = "d" * 40
    old_ts = time.time() - 7200.0

    entries: list[tuple[Path, str, str, bool]] = [(repo, base_sha, "main", False)]
    for i in range(10):
        wt = wt_root / f"wt-old-{i}"
        wt.mkdir()
        os.utime(wt, (old_ts, old_ts))
        entries.append((wt, old_sha, f"feat/old-{i}", False))

    porcelain = _make_porcelain_output(entries)

    def fake_run_git(
        args: list[str],
        *,
        cwd: Path | None = None,
        timeout: float = 30.0,
    ) -> subprocess.CompletedProcess[str]:
        if args == ["worktree", "list", "--porcelain"]:
            return subprocess.CompletedProcess(args, 0, porcelain, "")
        if args == ["rev-parse", "--verify", "HEAD"]:
            return subprocess.CompletedProcess(args, 0, base_sha + "\n", "")
        raise AssertionError(f"Should not inspect worktree past deadline: {args}")

    watchdog = DiskWorktreeWatchdog(repo, min_age_seconds=1800.0, shifts_dir=shifts_dir)
    watchdog._run_git = fake_run_git  # type: ignore[method-assign]

    receipt = watchdog.sweep(dry_run=True, base_ref="HEAD", scan_deadline_seconds=0.0)
    assert receipt.stale_merged_candidates == []
    assert receipt.removed_worktrees == []
    for i in range(10):
        assert receipt.skipped_protected[str(wt_root / f"wt-old-{i}")] == "scan_budget_deferred"


def test_heartbeat_nudges_idle_l1_lane_over_3m(tmp_path: Path) -> None:
    """Heartbeat supervisor detects and nudges an active L1 lane idle > 180s."""
    repo = tmp_path / "repo"
    shifts_dir = repo / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True)
    now = 1_700_000_000.0

    cid = "11111111-2222-3333-4444-555555555555"
    card: dict[str, Any] = {
        "cid": cid,
        "level": "L1",
        "role": "builder",
        "status": "active",
        "last_activity_epoch": now - 200.0,
    }
    card_path = shifts_dir / f"{cid}.json"
    card_path.write_text(json.dumps(card), encoding="utf-8")

    dispatched: list[list[str]] = []

    def fake_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        dispatched.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    daemon = HeartbeatSupervisorDaemon(
        repo_root=repo,
        shifts_dir=shifts_dir,
        brain_dir=tmp_path / "brain",
        state_path=repo / ".ops" / "autopilot" / "heartbeat_state.json",
        events_path=repo / ".ops" / "autopilot" / "heartbeat_events.jsonl",
        use_jev=False,
        dry_run=False,
        nudge_sec=120,
        rescue_sec=240,
        clock=lambda: now,
        subprocess_runner=fake_runner,
        active_process_checker=lambda _wt: False,
        live_state_checker=lambda _cid: "IDLE",
    )

    result = daemon.run_once()
    assert result["ok"] is True
    nudge_actions = [a for a in result["actions"] if a.get("action") == "nudge"]
    assert len(nudge_actions) == 1
    assert nudge_actions[0]["cid"] == cid
    assert any("HEARTBEAT_ALERT" in cmd for cmd in dispatched)
