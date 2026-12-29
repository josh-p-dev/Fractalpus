"""Behavioral tests for Wave 4 #4162: daemon_supervisor lease-TTL self-healing,
stale/corrupt PID-lock recovery, and non-blocking upgrade-lock yield.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

from fractalpus.autopilot.daemon_supervisor import AutopilotDaemonSupervisor
from fractalpus.plugin_recovery import plugin_lock


def test_check_and_heal_plugin_hooks_yields_non_blocking_on_upgrade_lock(tmp_path: Path) -> None:
    """When plugin_lock is held by an upgrade, check_and_heal_plugin_hooks yields immediately
    (<1.0s), returns status='yielded_to_upgrade_lock', does NOT log an error incident,
    and leaves the live plugin directory intact.
    """
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    plugins_dir = tmp_path / "plugins"
    live_dir = plugins_dir / "fractalpus"
    live_dir.mkdir(parents=True)
    sentinel = live_dir / "marker.txt"
    sentinel.write_text("intact", encoding="utf-8")

    sup = AutopilotDaemonSupervisor(repo_dir=repo_dir, subsystems=("merge_train",))

    lock_acquired = threading.Event()
    release_lock = threading.Event()

    def _hold_upgrade_lock() -> None:
        with plugin_lock(live_dir, timeout_s=5.0, holder_caller="test:upgrade_holder"):
            lock_acquired.set()
            release_lock.wait(timeout=10.0)

    holder_thread = threading.Thread(target=_hold_upgrade_lock, daemon=True)
    holder_thread.start()
    assert lock_acquired.wait(timeout=5.0), "upgrade lock holder failed to acquire lock"

    try:
        t0 = time.monotonic()
        result = sup.check_and_heal_plugin_hooks(live_dir)
        elapsed = time.monotonic() - t0
    finally:
        release_lock.set()
        holder_thread.join(timeout=5.0)

    assert elapsed < 1.0, f"check_and_heal_plugin_hooks blocked for {elapsed:.2f}s"
    assert result["status"] == "yielded_to_upgrade_lock"
    assert result["reason"] == "plugin_activation_lock_held"
    assert "plugin activation lock unavailable" in result["lock_holder_detail"].lower()
    assert result["plugin"] == str(live_dir)
    assert "ts_utc" in result
    assert result["pid"] == os.getpid()

    # Must NOT have logged a noisy error incident.
    events_log = repo_dir / ".ops" / "hook_watchdog_events.jsonl"
    if events_log.is_file():
        lines = [json.loads(line) for line in events_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert all(row.get("status") != "error" for row in lines)

    # Live directory must remain untouched.
    assert sentinel.read_text(encoding="utf-8") == "intact"

    # status() surfaces the yielded event cleanly.
    st = sup.status()
    assert st["last_hook_watchdog_event"]["status"] == "yielded_to_upgrade_lock"


def test_corrupt_and_stale_pid_lock_auto_recovery(tmp_path: Path) -> None:
    """Corrupt/truncated JSON, non-dict JSON, and dead PID locks are recovered cleanly
    with accurate recovery_reason; live PID lock remains idempotent.
    """
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    pid_path = repo_dir / ".ops" / "autopilot_daemon.pid"
    pid_path.parent.mkdir(parents=True, exist_ok=True)

    # 1. Corrupt/truncated JSON -> recovered with recovery_reason == "corrupt_pid_lock"
    pid_path.write_text('{"pid": 12345, "started_utc":', encoding="utf-8")
    sup = AutopilotDaemonSupervisor(repo_dir=repo_dir, pid_path=pid_path, subsystems=("merge_train",))
    info_corrupt = sup.acquire_pid_lock()
    assert info_corrupt.stale_recovered is True
    assert info_corrupt.already_running is False
    assert info_corrupt.recovery_reason == "corrupt_pid_lock"
    assert info_corrupt.pid == os.getpid()
    written = json.loads(pid_path.read_text(encoding="utf-8"))
    assert written["pid"] == os.getpid()

    # 2. Live PID idempotency -> already_running is True
    info_live = sup.acquire_pid_lock()
    assert info_live.already_running is True
    assert info_live.stale_recovered is False
    assert info_live.recovery_reason == "none"
    assert info_live.pid == os.getpid()

    # 3. Invalid PID (<= 0) -> recovered as corrupt_pid_lock
    pid_path.write_text(json.dumps({"pid": 0, "started_utc": "2026-01-01T00:00:00Z"}), encoding="utf-8")
    info_zero = sup.acquire_pid_lock()
    assert info_zero.stale_recovered is True
    assert info_zero.recovery_reason == "corrupt_pid_lock"

    # 4. Dead PID -> recovered with recovery_reason == "dead_pid"
    pid_path.write_text(json.dumps({"pid": 99999999, "started_utc": "2026-01-01T00:00:00Z"}), encoding="utf-8")
    sup_dead = AutopilotDaemonSupervisor(
        repo_dir=repo_dir,
        pid_path=pid_path,
        subsystems=("merge_train",),
        pid_alive_checker=lambda pid: pid == os.getpid(),
    )
    info_dead = sup_dead.acquire_pid_lock()
    assert info_dead.stale_recovered is True
    assert info_dead.already_running is False
    assert info_dead.recovery_reason == "dead_pid"
    assert info_dead.pid == os.getpid()

    # 5. release_pid_lock cleans up corrupt PID lock file
    pid_path.write_text("{not valid json", encoding="utf-8")
    sup_dead.release_pid_lock()
    assert not pid_path.exists()


def test_proactive_expired_lease_ttl_self_healing(tmp_path: Path) -> None:
    """A hung killable child subprocess under a short lease TTL is proactively terminated
    and evicted by tick() / evict_expired_in_flight(), updating lease_health() and allowing
    the next execution to succeed.
    """
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    sup = AutopilotDaemonSupervisor(
        repo_dir=repo_dir,
        subsystems=("merge_train",),
        subsystem_timeout_seconds=0.1,
        subsystem_lease_ttl_seconds=0.15,
        cadences={"merge_train": 60.0},
    )

    call_count = 0

    def _flaky_merge_train(*, dry_run: bool) -> dict[str, object]:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return sup._run_killable_subprocess(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                cwd=repo_dir,
            )
        return {"status": "ok", "recovered_call": call_count, "dry_run": dry_run}

    sup._run_merge_train = _flaky_merge_train  # type: ignore[method-assign]

    # First tick times out at 0.1s while child subprocess is still sleeping.
    t1 = sup.tick(dry_run=False, force_all=True)
    assert t1["subsystems"]["merge_train"]["status"] == "timeout"

    # Wait for lease TTL (0.15s) to expire.
    time.sleep(0.25)

    # Second tick with force_all=False: cadence (60s) has NOT elapsed, yet tick()
    # proactively runs evict_expired_in_flight() and kills/evicts the hung subprocess!
    sup.tick(dry_run=False, force_all=False)

    health = sup.lease_health()
    assert health["total_evicted"] >= 1
    assert health["evicted_counts"].get("merge_train", 0) >= 1
    assert "merge_train" in health["last_evictions"]
    assert "merge_train" not in health["active_leases"]

    # status() includes lease_health.
    st = sup.status()
    assert st["lease_health"]["total_evicted"] >= 1

    # Third tick forced: subsystem is now free and succeeds cleanly.
    t3 = sup.tick(dry_run=False, force_all=True)
    assert t3["subsystems"]["merge_train"]["ok"] is True
    assert t3["subsystems"]["merge_train"]["summary"]["recovered_call"] == 2
