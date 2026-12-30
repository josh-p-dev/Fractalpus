"""Behavioral tests for P40-3 (#5233): Autopilot Hub tick-1 zero timeouts.

Verifies:
1. ``ASYNC_BACKGROUND_SUBSYSTEMS`` includes ``disk_worktree_watchdog``,
   ``tick_organ_wiring``, and ``smartscript_crystallizer``.
2. ``AutopilotDaemonSupervisor`` tick-1 completes swiftly with ``status == "running"``
   and 0 ``subsystem_timeout`` errors across ``heartbeat``, ``disk_worktree_watchdog``,
   ``tick_organ_wiring``, and ``smartscript_crystallizer``, even when the three async
   subsystems simulate slow (>0.5s) work on tick 1.
3. ``heartbeat`` tick-1 runs with ``use_jev=False`` (preventing cold-start timeout),
   attaches ``fast_tick`` from ``fast_heartbeat_check``, and completes with 0 timeouts
   (while tick 2 restores ``use_jev=True`` when ``dry_run=False``).
4. ``DiskWorktreeWatchdog.list_worktrees()`` short-circuits ``git status`` and
   ``git merge-base`` for main/active/locked/protected worktrees, and strictly
   preserves active worktrees (``[scar-03ad243f92ec]``, ``protected_reason == "active_worktree"``).
5. ``DiskWorktreeWatchdog.sweep()`` preserves active worktrees (never calls
   ``git worktree remove`` on them) and does not perform O(N^2) ``list_worktrees()``
   re-scans when reclaiming stale merged worktrees.
"""

from __future__ import annotations

import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.autopilot import daemon_supervisor as ds_mod
from fractalpus.autopilot.daemon_supervisor import (
    ASYNC_BACKGROUND_SUBSYSTEMS,
    AutopilotDaemonSupervisor,
)
from fractalpus.autopilot.disk_worktree_watchdog import DiskWorktreeWatchdog


def test_async_background_subsystems_contains_heavy_tick1_subsystems() -> None:
    """Heavy periodic subsystems must be registered for async background execution."""
    for name in (
        "disk_worktree_watchdog",
        "tick_organ_wiring",
        "smartscript_crystallizer",
    ):
        assert name in ASYNC_BACKGROUND_SUBSYSTEMS


def test_autopilot_tick1_zero_timeouts_with_slow_subsystems(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tick 1 completes swiftly with status=='running' and 0 timeouts even if heavy subsystems block >0.5s."""
    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
    shifts_dir = tmp_path / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)

    release_slow = threading.Event()

    def _slow_subsystem(*, dry_run: bool = False) -> dict[str, Any]:
        # Simulate slow (>0.5s) work on tick 1; release_slow lets the test clean up promptly.
        release_slow.wait(timeout=0.75)
        return {"ok": True, "dry_run": dry_run}

    class _FastHeartbeatStub:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

        def run_once(self) -> dict[str, Any]:
            return {"ok": True, "active_lanes": 1, "stalled_lanes": 0}

    monkeypatch.setattr(ds_mod, "HeartbeatSupervisorDaemon", _FastHeartbeatStub)

    sup = AutopilotDaemonSupervisor(
        repo_dir=tmp_path,
        shifts_dir=shifts_dir,
        subsystems=[
            "heartbeat",
            "disk_worktree_watchdog",
            "tick_organ_wiring",
            "smartscript_crystallizer",
        ],
        subsystem_timeout_seconds=1.0,
    )
    # Register/override the three heavy subsystems with simulated slow (>0.5s) handlers.
    orig_handlers_fn = sup._subsystem_handlers

    def _patched_handlers() -> dict[str, Any]:
        handlers = dict(orig_handlers_fn())
        handlers["disk_worktree_watchdog"] = _slow_subsystem
        handlers["tick_organ_wiring"] = _slow_subsystem
        handlers["smartscript_crystallizer"] = _slow_subsystem
        return handlers

    monkeypatch.setattr(sup, "_subsystem_handlers", _patched_handlers)

    try:
        t0 = time.perf_counter()
        result = sup.tick(dry_run=False, force_all=True)
        elapsed = time.perf_counter() - t0
    finally:
        release_slow.set()
        # Allow background daemon threads to settle cleanly.
        for state in list(sup._in_flight.values()):
            thread = state.get("thread")
            if isinstance(thread, threading.Thread):
                thread.join(timeout=1.0)

    assert result["status"] == "running"
    assert elapsed < 0.5, f"tick-1 should not block on slow async subsystems (took {elapsed:.3f}s)"
    errors = result.get("last_errors") or []
    assert not any("subsystem_timeout" in str(err) for err in errors), f"unexpected timeouts: {errors}"

    subsystems = result["subsystems"]
    assert subsystems["heartbeat"]["ok"] is True
    assert subsystems["heartbeat"]["error"] is None

    for name in ("disk_worktree_watchdog", "tick_organ_wiring", "smartscript_crystallizer"):
        rec = subsystems[name]
        assert rec["ok"] is True, f"{name} should succeed asynchronously: {rec}"
        assert rec["status"] == "running_async", f"{name} expected running_async, got {rec['status']}"
        assert rec["error"] is None


def test_heartbeat_tick1_disables_jev_and_attaches_fast_tick(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Heartbeat tick 1 uses use_jev=False and attaches fast_tick telemetry; tick 2 restores use_jev=True."""
    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
    shifts_dir = tmp_path / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)

    observed_use_jev: list[bool] = []

    class _RecordingHeartbeatDaemon:
        def __init__(
            self,
            *,
            repo_root: Any,
            shifts_dir: Any,
            dry_run: bool,
            use_jev: bool,
            governor: Any,
            clock: Any,
        ) -> None:
            self.repo_root = repo_root
            self.shifts_dir = shifts_dir
            self.dry_run = dry_run
            self.use_jev = use_jev
            self.governor = governor
            self.clock = clock

        def run_once(self) -> dict[str, Any]:
            observed_use_jev.append(bool(self.use_jev))
            return {
                "ok": True,
                "active_lanes": 2,
                "stalled_lanes": 0,
                "use_jev": self.use_jev,
            }

    monkeypatch.setattr(ds_mod, "HeartbeatSupervisorDaemon", _RecordingHeartbeatDaemon)

    sup = AutopilotDaemonSupervisor(
        repo_dir=tmp_path,
        shifts_dir=shifts_dir,
        subsystems=["heartbeat"],
    )

    # Tick 1: cold start must disable hosted Jev.
    tick1 = sup.tick(dry_run=False, force_all=True)
    assert tick1["status"] == "running"
    assert not any("subsystem_timeout" in str(e) for e in (tick1.get("last_errors") or []))
    hb1 = tick1["subsystems"]["heartbeat"]
    assert hb1["ok"] is True
    assert hb1["error"] is None
    assert observed_use_jev == [False]

    summary1 = hb1["summary"]
    assert "fast_tick" in summary1
    fast_tick = summary1["fast_tick"]
    assert isinstance(fast_tick, dict)
    assert fast_tick.get("ok") is True
    assert fast_tick.get("tick") == "heartbeat"
    assert fast_tick.get("active_lanes") == 2
    assert fast_tick.get("stalled_lanes") == 0

    # Tick 2: subsequent non-dry-run ticks re-enable use_jev=True.
    tick2 = sup.tick(dry_run=False, force_all=True)
    assert tick2["status"] == "running"
    assert observed_use_jev == [False, True]


def test_list_worktrees_short_circuits_git_calls_for_protected_and_active_worktrees(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """list_worktrees() skips git status & git merge-base for main/active/locked/protected worktrees."""
    main_wt = tmp_path / "repo"
    active_wt = tmp_path / "wt-active"
    locked_wt = tmp_path / "wt-locked"
    protected_wt = tmp_path / "wt-protected"
    stale_wt = tmp_path / "wt-stale"
    for p in (main_wt, active_wt, locked_wt, protected_wt, stale_wt):
        p.mkdir(parents=True, exist_ok=True)

    porcelain = "\n".join(
        [
            f"worktree {main_wt}",
            "HEAD 1111111",
            "branch refs/heads/main",
            "",
            f"worktree {active_wt}",
            "HEAD 2222222",
            "branch refs/heads/feat/active",
            "",
            f"worktree {locked_wt}",
            "HEAD 3333333",
            "branch refs/heads/feat/locked",
            "locked",
            "",
            f"worktree {protected_wt}",
            "HEAD 4444444",
            "branch refs/heads/master",
            "",
            f"worktree {stale_wt}",
            "HEAD 5555555",
            "branch refs/heads/feat/stale-merged",
            "",
        ]
    )

    watchdog = DiskWorktreeWatchdog(
        main_wt,
        active_worktree_paths=[active_wt],
        min_age_seconds=0.0,
        shifts_dir=tmp_path / "shifts",
    )

    git_calls: list[tuple[list[str], Path | None]] = []

    def _fake_run_git(
        args: list[str],
        *,
        cwd: Path | None = None,
        timeout: float = 30.0,
    ) -> subprocess.CompletedProcess[str]:
        git_calls.append((list(args), cwd))
        if args == ["worktree", "list", "--porcelain"]:
            return subprocess.CompletedProcess(args, 0, stdout=porcelain, stderr="")
        if args[:2] == ["rev-parse", "--verify"]:
            return subprocess.CompletedProcess(args, 0, stdout="9999999\n", stderr="")
        if args == ["status", "--porcelain"]:
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        if args[:2] == ["merge-base", "--is-ancestor"]:
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(watchdog, "_run_git", _fake_run_git)

    records = watchdog.list_worktrees(base_ref="HEAD")
    by_path = {Path(r.path): r for r in records}

    assert by_path[main_wt].protected_reason == "main_worktree"
    assert by_path[active_wt].protected_reason == "active_worktree"
    assert by_path[locked_wt].protected_reason == "locked_worktree"
    assert by_path[protected_wt].protected_reason == "protected_branch:master"
    assert by_path[stale_wt].protected_reason is None

    # git status and git merge-base must ONLY be called for the unprotected stale_wt.
    status_cwds = [cwd for args, cwd in git_calls if args == ["status", "--porcelain"]]
    merge_base_heads = [args[2] for args, _cwd in git_calls if args[:2] == ["merge-base", "--is-ancestor"]]

    assert status_cwds == [stale_wt], f"expected status only on stale_wt, got {status_cwds}"
    assert merge_base_heads == ["5555555"], f"expected merge-base only on stale_wt, got {merge_base_heads}"


def test_sweep_preserves_active_worktrees_and_avoids_quadratic_list_worktrees_rescans(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """sweep() never removes active worktrees and calls list_worktrees() only once (no O(N^2) re-scans)."""
    main_wt = tmp_path / "repo"
    active_wt = tmp_path / "wt-active"
    stale_1 = tmp_path / "wt-stale-1"
    stale_2 = tmp_path / "wt-stale-2"
    for p in (main_wt, active_wt, stale_1, stale_2):
        p.mkdir(parents=True, exist_ok=True)

    porcelain = "\n".join(
        [
            f"worktree {main_wt}",
            "HEAD 1111111",
            "branch refs/heads/main",
            "",
            f"worktree {active_wt}",
            "HEAD 2222222",
            "branch refs/heads/feat/active",
            "",
            f"worktree {stale_1}",
            "HEAD 3333333",
            "branch refs/heads/feat/stale-1",
            "",
            f"worktree {stale_2}",
            "HEAD 4444444",
            "branch refs/heads/feat/stale-2",
            "",
        ]
    )

    watchdog = DiskWorktreeWatchdog(
        main_wt,
        active_worktree_paths=[active_wt],
        min_age_seconds=0.0,
        shifts_dir=tmp_path / "shifts",
    )

    removed_calls: list[list[str]] = []
    list_worktrees_call_count = 0
    orig_list_worktrees = watchdog.list_worktrees

    def _counting_list_worktrees(*, base_ref: str = "HEAD") -> Any:
        nonlocal list_worktrees_call_count
        list_worktrees_call_count += 1
        return orig_list_worktrees(base_ref=base_ref)

    def _fake_run_git(
        args: list[str],
        *,
        cwd: Path | None = None,
        timeout: float = 30.0,
    ) -> subprocess.CompletedProcess[str]:
        if args == ["worktree", "list", "--porcelain"]:
            return subprocess.CompletedProcess(args, 0, stdout=porcelain, stderr="")
        if args[:2] == ["rev-parse", "--verify"]:
            return subprocess.CompletedProcess(args, 0, stdout="9999999\n", stderr="")
        if args == ["status", "--porcelain"]:
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        if args[:2] == ["merge-base", "--is-ancestor"]:
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        if args[:2] == ["worktree", "remove"]:
            removed_calls.append(list(args))
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        if args == ["worktree", "prune"]:
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(watchdog, "list_worktrees", _counting_list_worktrees)
    monkeypatch.setattr(watchdog, "_run_git", _fake_run_git)

    receipt = watchdog.sweep(dry_run=False, base_ref="HEAD")

    # Active worktree must be strictly preserved ([scar-03ad243f92ec]).
    assert receipt.skipped_protected.get(str(active_wt)) == "active_worktree"
    assert not any(str(active_wt) in call for call in removed_calls)
    assert str(active_wt) not in receipt.removed_worktrees

    # Both stale merged worktrees should be reclaimed.
    assert set(receipt.removed_worktrees) == {str(stale_1), str(stale_2)}
    assert receipt.reclaimed_count == 2
    assert receipt.errors == []

    # list_worktrees() must only be called once (not once per candidate -> no O(N^2)).
    assert list_worktrees_call_count == 1
