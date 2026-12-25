"""Behavioral regression tests for AutopilotDaemonSupervisor status truth & background logs."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

from fractalpus.autopilot.daemon_supervisor import AutopilotDaemonSupervisor
from fractalpus.autopilot.heartbeat_supervisor import DynamicResourceGovernor


def _healthy_governor(repo_dir: Path) -> DynamicResourceGovernor:
    return DynamicResourceGovernor(
        repo_root=repo_dir,
        ram_probe=lambda: 32.0,
        cpu_probe=lambda: 10.0,
        worktree_probe=lambda: 1,
        clock=lambda: 1000.0,
    )


def test_tick_persists_active_subsystems_and_shifts_dir(tmp_path: Path) -> None:
    custom_shifts = tmp_path / "custom_shifts"
    custom_shifts.mkdir()
    sup = AutopilotDaemonSupervisor(
        repo_dir=tmp_path,
        subsystems=("heartbeat", "orphan_reaper"),
        shifts_dir=custom_shifts,
        governor=_healthy_governor(tmp_path),
        clock=lambda: 1000.0,
    )

    tick = sup.tick(dry_run=True, force_all=True)
    assert tick["active_subsystems"] == ["heartbeat", "orphan_reaper"]
    assert tick["shifts_dir"] == str(custom_shifts)

    persisted = json.loads(sup.status_path.read_text(encoding="utf-8"))
    assert persisted["active_subsystems"] == ["heartbeat", "orphan_reaper"]
    assert persisted["shifts_dir"] == str(custom_shifts)


def test_status_prefers_persisted_live_metadata_over_default_args(tmp_path: Path) -> None:
    custom_shifts = tmp_path / "live_shifts"
    custom_shifts.mkdir()
    live_sup = AutopilotDaemonSupervisor(
        repo_dir=tmp_path,
        subsystems=("heartbeat", "merge_train"),
        shifts_dir=custom_shifts,
        governor=_healthy_governor(tmp_path),
        pid_alive_checker=lambda pid: pid == os.getpid(),
        clock=lambda: 1000.0,
    )
    live_sup.acquire_pid_lock()
    try:
        live_sup.tick(dry_run=True, force_all=True)

        # A fresh supervisor with default constructor args must report the live persisted values.
        inspector = AutopilotDaemonSupervisor(
            repo_dir=tmp_path,
            governor=_healthy_governor(tmp_path),
            pid_alive_checker=lambda pid: pid == os.getpid(),
        )
        st = inspector.status()
        assert st["alive"] is True
        assert st["status"] == "running"
        assert st["active_subsystems"] == ["heartbeat", "merge_train"]
        assert st["shifts_dir"] == str(custom_shifts)
    finally:
        live_sup.release_pid_lock()


def test_status_falls_back_to_instance_defaults_when_stopped(tmp_path: Path) -> None:
    custom_shifts = tmp_path / "old_shifts"
    custom_shifts.mkdir()
    sup = AutopilotDaemonSupervisor(
        repo_dir=tmp_path,
        subsystems=("heartbeat",),
        shifts_dir=custom_shifts,
        governor=_healthy_governor(tmp_path),
        pid_alive_checker=lambda _pid: False,
        clock=lambda: 1000.0,
    )
    sup.status_path.parent.mkdir(parents=True, exist_ok=True)
    sup.status_path.write_text(
        json.dumps(
            {
                "pid": 999999,
                "status": "stopped",
                "active_subsystems": ["merge_train"],
                "shifts_dir": str(custom_shifts),
            }
        ),
        encoding="utf-8",
    )

    fallback_shifts = tmp_path / "default_shifts"
    fallback_shifts.mkdir()
    inspector = AutopilotDaemonSupervisor(
        repo_dir=tmp_path,
        subsystems=("ci_triage",),
        shifts_dir=fallback_shifts,
        governor=_healthy_governor(tmp_path),
        pid_alive_checker=lambda _pid: False,
    )
    st = inspector.status()
    assert st["alive"] is False
    assert st["status"] == "stopped"
    assert st["active_subsystems"] == ["ci_triage"]
    assert st["shifts_dir"] == str(fallback_shifts)


def test_background_start_redirects_stderr_and_waits_for_matching_pid(
    tmp_path: Path, monkeypatch: Any
) -> None:
    sup = AutopilotDaemonSupervisor(
        repo_dir=tmp_path,
        governor=_healthy_governor(tmp_path),
        pid_alive_checker=lambda _pid: False,
    )
    # Seed a stale status file and stale pid file to verify start() does NOT exit wait early on stale data.
    sup.status_path.parent.mkdir(parents=True, exist_ok=True)
    sup.status_path.write_text(json.dumps({"status": "running", "pid": 11111}), encoding="utf-8")
    sup.pid_path.write_text(json.dumps({"pid": 11111, "started_utc": "2026-01-01T00:00:00Z"}), encoding="utf-8")

    captured: dict[str, Any] = {}

    class _FakeProc:
        def __init__(self, pid: int) -> None:
            self.pid = pid
            self._polls = 0

        def poll(self) -> int | None:
            self._polls += 1
            if self._polls == 2:
                # Write matching pid lock on the second poll iteration (stale pid must not match).
                sup.pid_path.write_text(
                    json.dumps({"pid": self.pid, "started_utc": "2026-12-25T00:00:00Z"}),
                    encoding="utf-8",
                )
            return None

    def _fake_popen(cmd: list[str], **kwargs: Any) -> _FakeProc:
        captured["cmd"] = cmd
        stderr_fh = kwargs.get("stderr")
        captured["stderr"] = stderr_fh
        assert stderr_fh is not subprocess.DEVNULL
        assert hasattr(stderr_fh, "write")
        stderr_fh.write("child stderr diagnostic\n")
        stderr_fh.flush()
        return _FakeProc(pid=54321)

    monkeypatch.setattr(subprocess, "Popen", _fake_popen)
    res = sup.start(background=True, dry_run=True, max_ticks=1)

    assert res["ok"] is True
    assert res["background"] is True
    assert res["pid"] == 54321
    log_path = tmp_path / ".ops" / "autopilot_daemon.log"
    assert res["log_path"] == str(log_path)
    assert log_path.is_file()
    assert "child stderr diagnostic" in log_path.read_text(encoding="utf-8")
    # Ensure parent closed the stderr file handle after spawning.
    assert captured["stderr"].closed is True


def test_background_start_real_subprocess_captures_stderr_and_exits_cleanly(tmp_path: Path) -> None:
    sup = AutopilotDaemonSupervisor(
        repo_dir=tmp_path,
        governor=_healthy_governor(tmp_path),
        pid_alive_checker=lambda _pid: False,
    )
    # Run a tiny real python failure through monkeypatched Popen command replacement? Better:
    # verify real subprocess stderr goes into autopilot_daemon.log and wait exits fast when child dies.
    real_popen = subprocess.Popen

    def _failing_child_popen(_cmd: list[str], **kwargs: Any) -> subprocess.Popen[Any]:
        return real_popen(
            [sys.executable, "-c", "import sys; sys.stderr.write('boom-log\\n'); sys.exit(3)"],
            **kwargs,
        )

    orig = subprocess.Popen
    subprocess.Popen = _failing_child_popen  # type: ignore[assignment]
    try:
        t0 = time.monotonic()
        res = sup.start(background=True, dry_run=True, max_ticks=1)
        elapsed = time.monotonic() - t0
    finally:
        subprocess.Popen = orig  # type: ignore[assignment]

    assert res["ok"] is True
    assert elapsed < 1.8
    log_path = tmp_path / ".ops" / "autopilot_daemon.log"
    assert log_path.is_file()
    assert "boom-log" in log_path.read_text(encoding="utf-8")
