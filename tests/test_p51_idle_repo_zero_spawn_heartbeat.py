"""Behavioral tests for P51-4 (#5334): zero-spawn idle heartbeat & daemon supervisor."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.autopilot.daemon_supervisor import (
    ASYNC_BACKGROUND_SUBSYSTEMS,
    AutopilotDaemonSupervisor,
)
from fractalpus.autopilot.daemon_supervisor import (
    _resolve_windowless_executable as _daemon_resolve_windowless,
)
from fractalpus.autopilot.heartbeat_cells.daemon import HeartbeatSupervisorDaemon
from fractalpus.autopilot.heartbeat_cells.governor import (
    _count_active_worktrees,
    compute_repo_activity_fingerprint,
)
from fractalpus.autopilot.heartbeat_cells.governor import (
    _resolve_windowless_executable as _gov_resolve_windowless,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


def _init_fake_git_repo(repo_root: Path, *, extra_worktrees: tuple[str, ...] = ()) -> Path:
    """Create a minimal .git directory structure with optional worktree metadata dirs."""
    git_dir = repo_root / ".git"
    git_dir.mkdir(parents=True, exist_ok=True)
    (git_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (git_dir / "index").write_bytes(b"DIRC\x00\x00\x00\x02\x00\x00\x00\x00")
    for wt in extra_worktrees:
        wt_dir = git_dir / "worktrees" / wt
        wt_dir.mkdir(parents=True, exist_ok=True)
        (wt_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    return git_dir


def _init_worktree_gitdir_file(wt_root: Path, gitdir: Path, *, common_dir: Path | None = None) -> Path:
    """Create a linked worktree `.git` file pointing to `gitdir`."""
    wt_root.mkdir(parents=True, exist_ok=True)
    gitdir.mkdir(parents=True, exist_ok=True)
    (gitdir / "HEAD").write_text("ref: refs/heads/feature\n", encoding="utf-8")
    (gitdir / "index").write_bytes(b"DIRC\x00\x00\x00\x02\x00\x00\x00\x01")
    if common_dir is not None:
        common_dir.mkdir(parents=True, exist_ok=True)
        (gitdir / "commondir").write_text(str(common_dir), encoding="utf-8")
    (wt_root / ".git").write_text(f"gitdir: {gitdir}\n", encoding="utf-8")
    return wt_root


def _make_heartbeat_daemon(
    tmp_path: Path,
    *,
    interval: int = 15,
    idle_backoff_ceiling_sec: float = 300.0,
    now_ref: list[float] | None = None,
    active_process_checker: Any = None,
    subprocess_runner: Any = None,
) -> HeartbeatSupervisorDaemon:
    repo = tmp_path / "repo"
    shifts = repo / ".ops" / "shifts"
    brain = tmp_path / "brain"
    repo.mkdir(parents=True, exist_ok=True)
    shifts.mkdir(parents=True, exist_ok=True)
    brain.mkdir(parents=True, exist_ok=True)
    _init_fake_git_repo(repo)
    if now_ref is None:
        now_ref = [1000.0]
    return HeartbeatSupervisorDaemon(
        repo_root=repo,
        shifts_dir=shifts,
        brain_dir=brain,
        interval=interval,
        idle_backoff_ceiling_sec=idle_backoff_ceiling_sec,
        clock=lambda: now_ref[0],
        active_process_checker=active_process_checker or (lambda _wt: False),
        subprocess_runner=subprocess_runner,
        use_jev=False,
    )


def _spy_subprocesses(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any]]:
    """Fail-loudly spy on subprocess.run and subprocess.Popen without invoking real binaries."""
    calls: list[tuple[str, Any]] = []

    def _fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(("run", (args, kwargs)))
        return subprocess.CompletedProcess(args=args[0] if args else [], returncode=0, stdout="", stderr="")

    class _FakePopen:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            calls.append(("Popen", (args, kwargs)))
            self.pid = 99999
            self.returncode = 0

        def poll(self) -> int:
            return 0

        def wait(self, timeout: float | None = None) -> int:
            return 0

    monkeypatch.setattr(subprocess, "run", _fake_run)
    monkeypatch.setattr(subprocess, "Popen", _FakePopen)
    return calls


# ---------------------------------------------------------------------------
# 1. Zero subprocess spawns across repeated idle heartbeat ticks
# ---------------------------------------------------------------------------


def test_idle_heartbeat_zero_subprocess_spawns_and_governor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _spy_subprocesses(monkeypatch)
    now = [1000.0]
    daemon = _make_heartbeat_daemon(tmp_path, now_ref=now)

    gov_res = daemon.governor.evaluate()  # type: ignore[union-attr]
    assert gov_res["active_worktrees"] == 1
    assert calls == []

    # Repeated run_once() ticks with 0 active sessions spawn 0 subprocesses.
    for _ in range(3):
        res = daemon.run_once()
        assert res["ok"] is True
        assert res["idle"] is True
        assert res["scanned_cards"] == 0
    assert calls == []

    # run_daemon(max_iterations=3) also spawns 0 subprocesses.
    daemon_fresh = _make_heartbeat_daemon(tmp_path / "fresh", now_ref=now)
    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", lambda sec: sleeps.append(float(sec)))
    results = daemon_fresh.run_daemon(max_iterations=3)
    assert len(results) == 3
    assert all(r["idle"] is True for r in results)
    assert calls == []
    assert len(sleeps) == 2


# ---------------------------------------------------------------------------
# 2. Exponential idle backoff progression up to ceiling
# ---------------------------------------------------------------------------


def test_idle_heartbeat_exponential_backoff_and_ceiling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _spy_subprocesses(monkeypatch)
    now = [1000.0]
    daemon = _make_heartbeat_daemon(
        tmp_path,
        interval=15,
        idle_backoff_ceiling_sec=300.0,
        now_ref=now,
    )

    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", lambda sec: sleeps.append(float(sec)))

    results = daemon.run_daemon(max_iterations=7)
    intervals = [r["next_sleep_sec"] for r in results]
    # First idle tick establishes baseline fingerprint (streak 0 -> 15s), then doubles to ceiling.
    assert intervals == [15.0, 30.0, 60.0, 120.0, 240.0, 300.0, 300.0]
    assert sleeps == intervals[:-1]


# ---------------------------------------------------------------------------
# 3. Instantaneous wake-up on session card, bus_inbox, .git/HEAD, .git/index
# ---------------------------------------------------------------------------


def _write_active_card(shifts_dir: Path, cid: str, *, now_ts: float, worktree: str | None = None) -> Path:
    card_path = shifts_dir / f"{cid}.json"
    payload: dict[str, Any] = {
        "cid": cid,
        "status": "active",
        "level": "L1",
        "role": "domain_lead",
        "last_activity_epoch": now_ts,
    }
    if worktree:
        payload["worktree"] = worktree
    card_path.write_text(json.dumps(payload), encoding="utf-8")
    os.utime(card_path, (now_ts, now_ts))
    return card_path


def test_idle_wakeup_on_new_session_card(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _spy_subprocesses(monkeypatch)
    now = [1000.0]
    daemon = _make_heartbeat_daemon(tmp_path, interval=15, now_ref=now)

    assert daemon.run_once()["next_sleep_sec"] == 15.0
    res_idle = daemon.run_once()
    assert res_idle["next_sleep_sec"] == 30.0
    assert res_idle["idle_streak"] == 1

    # New active session card wakes immediately and resets backoff.
    _write_active_card(daemon.shifts_dir, "cid-wake-1", now_ts=now[0])
    res = daemon.run_once()
    assert res["idle"] is False
    assert res["idle_streak"] == 0
    assert res["scanned_cards"] == 1
    assert res["next_sleep_sec"] == 15.0


def test_idle_wakeup_on_bus_inbox_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _spy_subprocesses(monkeypatch)
    now = [1000.0]
    daemon = _make_heartbeat_daemon(tmp_path, interval=15, now_ref=now)

    assert daemon.run_once()["next_sleep_sec"] == 15.0
    assert daemon.run_once()["next_sleep_sec"] == 30.0

    inbox = daemon.repo_root / ".ops" / "bus_inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    msg = inbox / "msg-1.json"
    msg.write_text('{"kind":"PING"}', encoding="utf-8")

    res = daemon.run_once()
    assert res["idle"] is True
    assert res["idle_short_circuited"] is False
    assert res["idle_streak"] == 0
    assert res["next_sleep_sec"] == 15.0


def test_idle_wakeup_on_git_head_and_index_dir_and_gitdir_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _spy_subprocesses(monkeypatch)
    now = [1000.0]

    # Case A: standard .git directory
    daemon = _make_heartbeat_daemon(tmp_path / "dir_repo", interval=15, now_ref=now)
    assert daemon.run_once()["next_sleep_sec"] == 15.0
    assert daemon.run_once()["next_sleep_sec"] == 30.0

    head = daemon.repo_root / ".git" / "HEAD"
    head.write_text("ref: refs/heads/p51-4\n", encoding="utf-8")
    os.utime(head, (now[0] + 10.0, now[0] + 10.0))

    res_head = daemon.run_once()
    assert res_head["idle_short_circuited"] is False
    assert res_head["idle_streak"] == 0
    assert res_head["next_sleep_sec"] == 15.0

    assert daemon.run_once()["next_sleep_sec"] == 30.0
    idx = daemon.repo_root / ".git" / "index"
    idx.write_bytes(b"DIRC\x00\x00\x00\x02\x00\x00\x00\x09")
    os.utime(idx, (now[0] + 20.0, now[0] + 20.0))

    res_idx = daemon.run_once()
    assert res_idx["idle_short_circuited"] is False
    assert res_idx["idle_streak"] == 0
    assert res_idx["next_sleep_sec"] == 15.0

    # Case B: linked worktree `.git` gitdir file
    wt_root = tmp_path / "wt_linked"
    gitdir = tmp_path / "common_git" / "worktrees" / "wt_linked"
    common_dir = tmp_path / "common_git"
    _init_worktree_gitdir_file(wt_root, gitdir, common_dir=common_dir)
    fp_before = compute_repo_activity_fingerprint(wt_root, wt_root / ".ops" / "shifts")
    (gitdir / "HEAD").write_text("ref: refs/heads/updated\n", encoding="utf-8")
    os.utime(gitdir / "HEAD", (now[0] + 30.0, now[0] + 30.0))
    fp_after = compute_repo_activity_fingerprint(wt_root, wt_root / ".ops" / "shifts")
    assert fp_after != fp_before


# ---------------------------------------------------------------------------
# 4. AutopilotDaemonSupervisor tick-1 fast boot, zero git spawns, idle backoff
# ---------------------------------------------------------------------------


def test_daemon_supervisor_async_subsystems_and_zero_git_spawns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("heartbeat", "ci_triage", "smartscript_canary", "restart_reviver"):
        assert name in ASYNC_BACKGROUND_SUBSYSTEMS

    repo = tmp_path / "repo"
    shifts = repo / ".ops" / "shifts"
    repo.mkdir(parents=True, exist_ok=True)
    shifts.mkdir(parents=True, exist_ok=True)
    _init_fake_git_repo(repo, extra_worktrees=("wt1", "wt2"))

    calls = _spy_subprocesses(monkeypatch)
    now = [2000.0]

    # Pure in-process worktree counting spawns 0 git subprocesses.
    assert _count_active_worktrees(repo) == 3
    assert calls == []

    sup = AutopilotDaemonSupervisor(
        repo_dir=repo,
        shifts_dir=shifts,
        interval_seconds=15.0,
        subsystems=("heartbeat", "ci_triage", "smartscript_canary", "restart_reviver"),
        clock=lambda: now[0],
        sleep_fn=lambda _s: None,
    )
    t0 = time.perf_counter()
    res1 = sup.tick(dry_run=False, force_all=False)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    def _is_git_call(entry: tuple[str, Any]) -> bool:
        _kind, (args, _kwargs) = entry
        cmd = args[0] if args else []
        exe = str(cmd[0] if isinstance(cmd, (list, tuple)) and cmd else cmd).lower()
        return Path(exe).stem == "git"

    assert res1["status"] == "running"
    assert not any("subsystem_timeout" in str(e) for e in res1.get("last_errors", []))
    assert elapsed_ms < 5000.0
    assert [c for c in calls if _is_git_call(c)] == []

    # Backpressure idle backoff advances on unchanged idle ticks.
    res2 = sup.tick(dry_run=False, force_all=False)
    assert res2["backpressure"]["idle_streak"] == 1
    assert res2["backpressure"]["idle_backoff_sec"] == 15.0
    res3 = sup.tick(dry_run=False, force_all=False)
    assert res3["backpressure"]["idle_streak"] == 2
    assert res3["backpressure"]["idle_backoff_sec"] == 30.0
    assert [c for c in calls if _is_git_call(c)] == []

    # Changing .git/HEAD resets idle backoff.
    head = repo / ".git" / "HEAD"
    head.write_text("ref: refs/heads/wake\n", encoding="utf-8")
    os.utime(head, (now[0] + 15.0, now[0] + 15.0))
    res4 = sup.tick(dry_run=False, force_all=False)
    assert res4["backpressure"]["idle_streak"] == 0
    assert res4["backpressure"]["idle_backoff_sec"] == 15.0


# ---------------------------------------------------------------------------
# 5. Silent active spawns & preserved [scar-03ad243f92ec] invariant
# ---------------------------------------------------------------------------


def test_windows_silent_subprocess_kwargs_and_windowless_exe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.name == "nt":
        kw = windows_silent_subprocess_kwargs()
        create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        assert kw.get("creationflags", 0) & create_no_window

        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        py_exe = fake_bin / "python.exe"
        pyw_exe = fake_bin / "pythonw.exe"
        py_exe.write_bytes(b"")
        pyw_exe.write_bytes(b"")
        assert Path(_gov_resolve_windowless(str(py_exe))).name.lower() == "pythonw.exe"
        assert Path(_daemon_resolve_windowless(str(py_exe))).name.lower() == "pythonw.exe"

        native_exe = fake_bin / "fractalpus-native.exe"
        nativew_exe = fake_bin / "fractalpus-nativew.exe"
        native_exe.write_bytes(b"")
        nativew_exe.write_bytes(b"")
        assert Path(_gov_resolve_windowless(str(native_exe))).name.lower() == "fractalpus-nativew.exe"
        assert Path(_daemon_resolve_windowless(str(native_exe))).name.lower() == "fractalpus-nativew.exe"

    # Active HeartbeatSupervisorDaemon._default_run_cmd passes silent kwargs to subprocess.run.
    captured: list[dict[str, Any]] = []

    def _capture_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured.append(kwargs)
        return subprocess.CompletedProcess(args=args[0] if args else [], returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _capture_run)
    daemon = _make_heartbeat_daemon(tmp_path / "silent_hb")
    daemon._default_run_cmd([sys.executable, "-c", "print(1)"])
    assert len(captured) == 1
    if os.name == "nt":
        create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        assert captured[0].get("creationflags", 0) & create_no_window


def test_scar_03ad243f92ec_active_worktree_protects_silent_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Active worktree subprocess protects a silent lane from false nudge/reap."""
    _spy_subprocesses(monkeypatch)
    now = [2000.0]
    wt_path = str(tmp_path / "active_wt")
    spawned: list[list[str]] = []

    daemon = _make_heartbeat_daemon(
        tmp_path,
        now_ref=now,
        active_process_checker=lambda wt: wt == wt_path,
        subprocess_runner=lambda cmd: (
            spawned.append(list(cmd))
            or subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")
        ),
    )
    _write_active_card(
        daemon.shifts_dir,
        "cid-protected",
        now_ts=now[0] - 500.0,  # Well past nudge_sec=120 and rescue_sec=240
        worktree=wt_path,
    )

    res = daemon.run_once()
    assert res["false_reaps"] == 0
    assert any(
        a.get("cid") == "cid-protected" and a.get("action") == "skip_active_subprocess"
        for a in res["actions"]
    )
    assert spawned == []
