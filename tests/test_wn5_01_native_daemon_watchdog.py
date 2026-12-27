"""Behavioral tests for WN5-01: Native OS Breakaway Daemon, 60s Hook Watchdog & Disk-Pressure Reaper."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
from collections import namedtuple
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands.daemon_watchdog_cmd import (
    COMMAND_SPEC,
    cmd_daemon_watchdog,
    register_parser,
)
from fractalpus.supervisor.native_daemon_watchdog import (
    DEFAULT_WATCHDOG_INTERVAL_S,
    GENESIS_HASH,
    WIN32_CREATE_BREAKAWAY_FROM_JOB,
    WIN32_CREATE_NEW_CONSOLE,
    WIN32_CREATE_NO_WINDOW,
    WIN32_DETACHED_PROCESS,
    DiskPressureReaper,
    HookWatchdog,
    PidLockRecord,
    ProcessIdentity,
    SingletonPidLock,
    append_audit_receipt,
    build_breakaway_subprocess_kwargs,
    verify_audit_chain,
)

_DiskUsage = namedtuple("_DiskUsage", ["total", "used", "free"])


class _FakeProcessInspector:
    """In-memory ProcessInspector for deterministic PID-reuse and stale-lock tests."""

    def __init__(self, identities: dict[int, ProcessIdentity] | None = None) -> None:
        self.identities: dict[int, ProcessIdentity] = dict(identities or {})
        self.terminated_pids: list[int] = []

    def inspect(self, pid: int) -> ProcessIdentity:
        return self.identities.get(pid, ProcessIdentity(pid=pid, alive=False))

    def terminate(self, pid: int) -> bool:
        self.terminated_pids.append(pid)
        ident = self.identities.get(pid)
        if ident is not None and ident.alive:
            self.identities[pid] = ProcessIdentity(
                pid=pid,
                alive=False,
                start_time_ns=ident.start_time_ns,
                cmdline=ident.cmdline,
                executable=ident.executable,
            )
            return True
        return False


class _FakeProc:
    """Minimal Popen-compatible handle for DI tests."""

    def __init__(self, pid: int) -> None:
        self.pid = pid


def _run_cli(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any]]:
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command", required=True)
    register_parser(subparsers)
    args = parser.parse_args(argv)
    rc = cmd_daemon_watchdog(args)
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    return rc, payload


# ---------------------------------------------------------------------------
# 1. Cross-OS breakaway kwargs
# ---------------------------------------------------------------------------


def test_breakaway_kwargs_windows_default() -> None:
    kwargs = build_breakaway_subprocess_kwargs(
        breakaway=True,
        platform="win32",
        creationflags=WIN32_CREATE_NEW_CONSOLE | WIN32_DETACHED_PROCESS,
    )
    flags = kwargs["creationflags"]
    assert flags & WIN32_CREATE_NO_WINDOW
    assert flags & WIN32_CREATE_BREAKAWAY_FROM_JOB
    assert not (flags & WIN32_CREATE_NEW_CONSOLE)
    assert not (flags & WIN32_DETACHED_PROCESS)
    if hasattr(subprocess, "STARTUPINFO"):
        si = kwargs["startupinfo"]
        assert si.dwFlags & subprocess.STARTF_USESHOWWINDOW
        assert si.wShowWindow == subprocess.SW_HIDE


def test_breakaway_kwargs_windows_no_breakaway() -> None:
    kwargs = build_breakaway_subprocess_kwargs(breakaway=False, platform="win32")
    flags = kwargs["creationflags"]
    assert flags & WIN32_CREATE_NO_WINDOW
    assert not (flags & WIN32_CREATE_BREAKAWAY_FROM_JOB)


def test_breakaway_kwargs_posix() -> None:
    kwargs = build_breakaway_subprocess_kwargs(breakaway=True, platform="linux")
    assert kwargs.get("start_new_session") is True
    assert "creationflags" not in kwargs
    assert "startupinfo" not in kwargs


@pytest.mark.skipif(sys.platform != "win32", reason="WinError 5 breakaway fallback is Windows-specific")
def test_launch_or_attach_breakaway_fallback_on_permission_error(tmp_path: Path) -> None:
    lock_path = tmp_path / "daemon.lock.json"
    inspector = _FakeProcessInspector(
        {
            424242: ProcessIdentity(
                pid=424242,
                alive=True,
                start_time_ns=123456789,
                cmdline=(sys.executable, "-c", "pass"),
                executable=sys.executable,
            )
        }
    )
    calls: list[dict[str, Any]] = []

    def flaky_popen(argv: list[str], **kwargs: Any) -> _FakeProc:
        calls.append(kwargs)
        if len(calls) == 1:
            raise PermissionError(13, "Access is denied")
        return _FakeProc(pid=424242)

    lock = SingletonPidLock(lock_path, "test-daemon", inspector=inspector)
    receipt = lock.launch_or_attach(
        [sys.executable, "-c", "pass"],
        popen_factory=flaky_popen,
    )
    assert receipt.status == "launched"
    assert receipt.pid == 424242
    assert receipt.breakaway_fallback is True
    assert len(calls) == 2
    assert calls[0]["creationflags"] & WIN32_CREATE_BREAKAWAY_FROM_JOB
    assert not (calls[1]["creationflags"] & WIN32_CREATE_BREAKAWAY_FROM_JOB)


# ---------------------------------------------------------------------------
# 2. Singleton PID-lockfile lifecycle
# ---------------------------------------------------------------------------


def test_singleton_pid_lock_real_subprocess_lifecycle(tmp_path: Path) -> None:
    lock_path = tmp_path / "real_daemon.lock.json"
    lock = SingletonPidLock(lock_path, "real-sleeper")
    argv = [sys.executable, "-c", "import time; time.sleep(30)"]
    receipt = lock.launch_or_attach(argv)
    try:
        assert receipt.status == "launched"
        assert receipt.pid > 0
        assert lock_path.exists()

        record = lock.read_lock()
        assert record is not None
        assert record.pid == receipt.pid
        assert record.daemon_name == "real-sleeper"

        # Second call must attach to the running daemon instead of spawning a duplicate.
        second = lock.launch_or_attach(argv)
        assert second.status == "already_running"
        assert second.pid == receipt.pid

        stop_res = lock.stop_verified()
        assert stop_res["stopped"] is True
        assert stop_res["pid"] == receipt.pid
        assert not lock_path.exists()
    finally:
        # Ensure no orphan subprocess remains even if an assertion failed.
        if lock.read_lock() is not None:
            lock.stop_verified()


def test_singleton_pid_lock_stale_dead_pid_replaced(tmp_path: Path) -> None:
    lock_path = tmp_path / "stale.lock.json"
    inspector = _FakeProcessInspector(
        {
            999991: ProcessIdentity(pid=999991, alive=False),
            999992: ProcessIdentity(
                pid=999992,
                alive=True,
                start_time_ns=2000,
                cmdline=(sys.executable, "-m", "daemon"),
                executable=sys.executable,
            ),
        }
    )
    lock = SingletonPidLock(lock_path, "stale-daemon", inspector=inspector)
    stale_record = PidLockRecord(
        pid=999991,
        start_time_ns=1000,
        cmdline=[sys.executable, "-m", "daemon"],
        executable=sys.executable,
        created_at_utc="2026-01-01T00:00:00Z",
        daemon_name="stale-daemon",
    )
    lock.write_lock(stale_record)

    ok, reason = lock.verify_owner(stale_record)
    assert (ok, reason) == (False, "dead")

    receipt = lock.launch_or_attach(
        [sys.executable, "-m", "daemon"],
        popen_factory=lambda argv, **kw: _FakeProc(pid=999992),
    )
    assert receipt.status == "stale_lock_replaced"
    assert receipt.previous_pid == 999991
    assert receipt.pid == 999992


def test_singleton_pid_lock_pid_mismatch_protects_innocent_process(tmp_path: Path) -> None:
    lock_path = tmp_path / "mismatch.lock.json"
    inspector = _FakeProcessInspector(
        {
            55555: ProcessIdentity(
                pid=55555,
                alive=True,
                start_time_ns=9999999,
                cmdline=("unrelated-app", "--serve"),
                executable="/usr/bin/unrelated-app",
            )
        }
    )
    lock = SingletonPidLock(lock_path, "guarded-daemon", inspector=inspector)
    old_record = PidLockRecord(
        pid=55555,
        start_time_ns=1111111,
        cmdline=[sys.executable, "-m", "fractalpus.daemon"],
        executable=sys.executable,
        created_at_utc="2026-01-01T00:00:00Z",
        daemon_name="guarded-daemon",
    )
    lock.write_lock(old_record)

    ok, reason = lock.verify_owner(old_record)
    assert (ok, reason) == (False, "pid_mismatch")

    stop_res = lock.stop_verified()
    assert stop_res["stopped"] is False
    assert 55555 not in inspector.terminated_pids


def test_singleton_pid_lock_pid_mismatch_replaced_on_launch(tmp_path: Path) -> None:
    lock_path = tmp_path / "mismatch_replace.lock.json"
    inspector = _FakeProcessInspector(
        {
            55555: ProcessIdentity(
                pid=55555,
                alive=True,
                start_time_ns=9999999,
                cmdline=("unrelated-app",),
                executable="/usr/bin/unrelated-app",
            ),
            66666: ProcessIdentity(
                pid=66666,
                alive=True,
                start_time_ns=2222222,
                cmdline=(sys.executable, "-m", "fractalpus.daemon"),
                executable=sys.executable,
            ),
        }
    )
    lock = SingletonPidLock(lock_path, "guarded-daemon", inspector=inspector)
    lock.write_lock(
        PidLockRecord(
            pid=55555,
            start_time_ns=1111111,
            cmdline=[sys.executable, "-m", "fractalpus.daemon"],
            executable=sys.executable,
            created_at_utc="2026-01-01T00:00:00Z",
            daemon_name="guarded-daemon",
        )
    )

    receipt = lock.launch_or_attach(
        [sys.executable, "-m", "fractalpus.daemon"],
        popen_factory=lambda argv, **kw: _FakeProc(pid=66666),
    )
    assert receipt.status == "pid_mismatch_replaced"
    assert receipt.previous_pid == 55555
    assert receipt.pid == 66666
    assert 55555 not in inspector.terminated_pids


def test_singleton_pid_lock_concurrent_launch_barrier(tmp_path: Path) -> None:
    lock_path = tmp_path / "concurrent.lock.json"
    argv = [sys.executable, "-c", "import time; time.sleep(30)"]
    barrier = threading.Barrier(2)
    receipts: list[Any] = []
    errors: list[BaseException] = []
    results_lock = threading.Lock()

    def worker() -> None:
        try:
            lock = SingletonPidLock(lock_path, "concurrent-daemon")
            barrier.wait(timeout=10.0)
            rec = lock.launch_or_attach(argv)
            with results_lock:
                receipts.append(rec)
        except BaseException as exc:
            with results_lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30.0)

        assert not errors, f"Concurrent launch raised: {errors!r}"
        assert len(receipts) == 2
        assert sorted(r.status for r in receipts) == ["already_running", "launched"]
        assert receipts[0].pid == receipts[1].pid
        assert receipts[0].pid > 0
    finally:
        SingletonPidLock(lock_path, "concurrent-daemon").stop_verified()


def test_singleton_pid_lock_incomplete_identity_fails_closed(tmp_path: Path) -> None:
    lock_path = tmp_path / "incomplete.lock.json"
    inspector = _FakeProcessInspector(
        {
            77777: ProcessIdentity(
                pid=77777,
                alive=True,
                start_time_ns=123456789,
                cmdline=(sys.executable, "-c", "pass"),
                executable=sys.executable,
            )
        }
    )
    lock = SingletonPidLock(lock_path, "incomplete-daemon", inspector=inspector)
    incomplete_record = PidLockRecord(
        pid=77777,
        start_time_ns=None,
        cmdline=[],
        executable="",
        created_at_utc="2026-01-01T00:00:00Z",
        daemon_name="incomplete-daemon",
    )
    lock.write_lock(incomplete_record)

    ok, reason = lock.verify_owner(incomplete_record)
    assert (ok, reason) == (False, "unverifiable_identity")

    stop_res = lock.stop_verified()
    assert stop_res["stopped"] is False
    assert stop_res["reason"] == "unverifiable_identity"
    assert inspector.terminated_pids == []


# ---------------------------------------------------------------------------
# 3. 60s Hook Watchdog & Audit Chain
# ---------------------------------------------------------------------------


def test_hook_watchdog_defaults_and_probe_command(tmp_path: Path) -> None:
    assert DEFAULT_WATCHDOG_INTERVAL_S == 60.0
    assert GENESIS_HASH == "GENESIS"

    hooks_dir = tmp_path / "hooks"
    backup_dir = tmp_path / ".prev_known_good"
    audit_log = tmp_path / "audit.jsonl"
    wd = HookWatchdog(hooks_dir, backup_dir, audit_log)
    assert wd.interval_s == 60.0
    cmd = wd.build_probe_command()
    assert cmd[:4] == [sys.executable, "-I", "-S", "-B"]
    assert Path(cmd[4]).name == "hook_isolation_canary.py"
    assert Path(cmd[4]).is_file()
    assert cmd[5] == "--plugin-root"
    assert Path(cmd[6]).resolve() == hooks_dir.parent.resolve()
    assert cmd[7:] == ["--strict", "--json"]


def test_hook_watchdog_real_isolated_canary_probe(tmp_path: Path) -> None:
    plugin_root = tmp_path / "plugin"
    hooks_dir = plugin_root / "hooks"
    hooks_dir.mkdir(parents=True)
    backup_dir = tmp_path / ".prev_known_good"
    audit_log = tmp_path / "audit.jsonl"

    (hooks_dir / "pre_tool_use_dispatcher.py").write_text(
        (
            "import json, sys\n"
            "payload = json.loads(sys.stdin.read() or '{}')\n"
            "args = (payload.get('toolCall') or {}).get('args') or {}\n"
            "cmd = str(args.get('CommandLine', ''))\n"
            "fpath = str(args.get('file_path', ''))\n"
            "decision = 'deny' if ('ghp_' in cmd or '.env' in fpath) else 'allow'\n"
            "print(json.dumps({'decision': decision}))\n"
        ),
        encoding="utf-8",
    )
    (hooks_dir / "session_start.py").write_text("import sys\nsys.exit(0)\n", encoding="utf-8")

    wd = HookWatchdog(hooks_dir, backup_dir, audit_log)
    healthy = wd.run_once(auto_restore=False)
    assert healthy.ok is True
    assert healthy.exit_code == 0

    (hooks_dir / "bricked_hook.py").write_text(
        "import fractalpus.something\n",
        encoding="utf-8",
    )
    unhealthy = wd.run_once(auto_restore=False)
    assert unhealthy.ok is False
    assert unhealthy.exit_code != 0


def test_hook_watchdog_snapshot_prunes_obsolete_files(tmp_path: Path) -> None:
    hooks_dir = tmp_path / "hooks"
    hooks_dir.mkdir()
    backup_dir = tmp_path / ".prev_known_good"
    audit_log = tmp_path / "audit.jsonl"

    hook_a = hooks_dir / "a.py"
    hook_b = hooks_dir / "b.py"
    hook_a.write_text("A = 1\n", encoding="utf-8")
    hook_b.write_text("B = 2\n", encoding="utf-8")

    wd = HookWatchdog(hooks_dir, backup_dir, audit_log)
    wd.snapshot_known_good()

    hook_b.unlink()
    wd.snapshot_known_good()

    hook_a.write_text("CORRUPTED {{{\n", encoding="utf-8")
    res = wd.restore_from_known_good()
    assert res["restored"] is True
    assert hook_a.read_text(encoding="utf-8") == "A = 1\n"
    assert not hook_b.exists()


def test_hook_watchdog_healthy_probe_snapshots_and_audits(tmp_path: Path) -> None:
    hooks_dir = tmp_path / "hooks"
    hooks_dir.mkdir()
    (hooks_dir / "guard.py").write_text("# healthy hook\n", encoding="utf-8")
    backup_dir = tmp_path / ".prev_known_good"
    audit_log = tmp_path / "audit.jsonl"

    def ok_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=cmd, returncode=0, stdout='{"ok": true}', stderr=""
        )

    wd = HookWatchdog(hooks_dir, backup_dir, audit_log, runner=ok_runner)
    res = wd.run_once(auto_restore=True)
    assert res.ok is True
    assert res.exit_code == 0
    assert res.restored is False
    assert (backup_dir / "guard.py").read_text(encoding="utf-8") == "# healthy hook\n"

    chain = verify_audit_chain(audit_log)
    assert chain["valid"] is True
    assert chain["count"] == 1


def test_hook_watchdog_brick_failure_restores_known_good(tmp_path: Path) -> None:
    hooks_dir = tmp_path / "hooks"
    hooks_dir.mkdir()
    hook_file = hooks_dir / "guard.py"
    hook_file.write_text("VALID_HOOK = True\n", encoding="utf-8")
    backup_dir = tmp_path / ".prev_known_good"
    audit_log = tmp_path / "audit.jsonl"

    # First pass: healthy snapshot
    wd_ok = HookWatchdog(
        hooks_dir,
        backup_dir,
        audit_log,
        runner=lambda cmd, **kw: subprocess.CompletedProcess(
            args=cmd, returncode=0, stdout='{"ok": true}', stderr=""
        ),
    )
    assert wd_ok.run_once(auto_restore=True).ok is True

    # Corrupt hook file
    hook_file.write_text("SYNTAX ERROR {{{{\n", encoding="utf-8")

    # Second pass: brick failure triggers atomic restore
    wd_fail = HookWatchdog(
        hooks_dir,
        backup_dir,
        audit_log,
        runner=lambda cmd, **kw: subprocess.CompletedProcess(args=cmd, returncode=1, stdout="", stderr="boom"),
    )
    res = wd_fail.run_once(auto_restore=True)
    assert res.ok is False
    assert res.exit_code == 1
    assert res.restored is True
    assert hook_file.read_text(encoding="utf-8") == "VALID_HOOK = True\n"
    assert verify_audit_chain(audit_log)["valid"] is True


def test_hook_watchdog_timeout_restores_known_good(tmp_path: Path) -> None:
    hooks_dir = tmp_path / "hooks"
    hooks_dir.mkdir()
    hook_file = hooks_dir / "guard.py"
    hook_file.write_text("GOOD = 1\n", encoding="utf-8")
    backup_dir = tmp_path / ".prev_known_good"
    audit_log = tmp_path / "audit.jsonl"

    wd_ok = HookWatchdog(
        hooks_dir,
        backup_dir,
        audit_log,
        runner=lambda cmd, **kw: subprocess.CompletedProcess(
            args=cmd, returncode=0, stdout='{"ok": true}', stderr=""
        ),
    )
    wd_ok.run_once(auto_restore=True)

    hook_file.write_text("while True: pass\n", encoding="utf-8")

    def timeout_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=30.0)

    wd_timeout = HookWatchdog(hooks_dir, backup_dir, audit_log, runner=timeout_runner)
    res = wd_timeout.run_once(auto_restore=True)
    assert res.ok is False
    assert res.timed_out is True
    assert res.restored is True
    assert hook_file.read_text(encoding="utf-8") == "GOOD = 1\n"


def test_hook_watchdog_missing_backup_returns_restore_failed(tmp_path: Path) -> None:
    hooks_dir = tmp_path / "hooks"
    hooks_dir.mkdir()
    (hooks_dir / "guard.py").write_text("BROKEN\n", encoding="utf-8")
    backup_dir = tmp_path / ".prev_known_good"  # intentionally missing
    audit_log = tmp_path / "audit.jsonl"

    wd = HookWatchdog(
        hooks_dir,
        backup_dir,
        audit_log,
        runner=lambda cmd, **kw: subprocess.CompletedProcess(args=cmd, returncode=2, stdout="", stderr="fail"),
    )
    res = wd.run_once(auto_restore=True)
    assert res.ok is False
    assert res.restored is False
    assert res.restore_status == "restore_failed"


def test_audit_chain_valid_multi_entry(tmp_path: Path) -> None:
    log_path = tmp_path / "audit.jsonl"
    for i in range(4):
        append_audit_receipt(log_path, "probe_ok", {"iteration": i})

    result = verify_audit_chain(log_path)
    assert result["valid"] is True
    assert result["count"] == 4
    assert result["error"] is None
    assert result["broken_seq"] is None


def test_audit_chain_detects_payload_tampering(tmp_path: Path) -> None:
    log_path = tmp_path / "audit.jsonl"
    for i in range(3):
        append_audit_receipt(log_path, "probe_ok", {"iteration": i})

    lines = log_path.read_text(encoding="utf-8").splitlines()
    entry = json.loads(lines[1])
    entry["payload"]["iteration"] = 999
    lines[1] = json.dumps(entry)
    log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    result = verify_audit_chain(log_path)
    assert result["valid"] is False
    assert result["broken_seq"] == 1


def test_audit_chain_detects_hash_tampering_and_reordering(tmp_path: Path) -> None:
    log_path = tmp_path / "audit_hash.jsonl"
    for i in range(3):
        append_audit_receipt(log_path, "probe_ok", {"iteration": i})

    # Tamper with hash on seq 0
    lines = log_path.read_text(encoding="utf-8").splitlines()
    entry0 = json.loads(lines[0])
    entry0["hash"] = "0" * 64
    lines[0] = json.dumps(entry0)
    log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    res_hash = verify_audit_chain(log_path)
    assert res_hash["valid"] is False
    assert res_hash["broken_seq"] == 0

    # Reorder lines 1 and 2 on a fresh valid chain
    reorder_log = tmp_path / "audit_reorder.jsonl"
    for i in range(3):
        append_audit_receipt(reorder_log, "probe_ok", {"iteration": i})
    rlines = reorder_log.read_text(encoding="utf-8").splitlines()
    rlines[1], rlines[2] = rlines[2], rlines[1]
    reorder_log.write_text("\n".join(rlines) + "\n", encoding="utf-8")

    res_reorder = verify_audit_chain(reorder_log)
    assert res_reorder["valid"] is False
    assert res_reorder["broken_seq"] is not None


def test_audit_chain_concurrent_multithreaded_append(tmp_path: Path) -> None:
    audit_log = tmp_path / "concurrent_audit.jsonl"
    num_threads = 4
    per_thread = 10
    barrier = threading.Barrier(num_threads)
    errors: list[BaseException] = []
    err_lock = threading.Lock()

    def writer(worker_id: int) -> None:
        try:
            barrier.wait(timeout=10.0)
            for idx in range(per_thread):
                append_audit_receipt(
                    audit_log,
                    "concurrent_probe",
                    {"worker": worker_id, "idx": idx},
                )
        except BaseException as exc:
            with err_lock:
                errors.append(exc)

    threads = [threading.Thread(target=writer, args=(wid,)) for wid in range(num_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30.0)

    assert not errors, f"Concurrent audit append raised: {errors!r}"
    chain = verify_audit_chain(audit_log)
    assert chain["valid"] is True
    assert chain["count"] == num_threads * per_thread

    lines = [ln for ln in audit_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
    seqs = [json.loads(ln)["seq"] for ln in lines]
    assert seqs == list(range(num_threads * per_thread))


# ---------------------------------------------------------------------------
# 4. Disk-Pressure Reaper
# ---------------------------------------------------------------------------


def test_disk_reaper_report_drives_and_deduplication(tmp_path: Path) -> None:
    sub_a = tmp_path / "a"
    sub_b = tmp_path / "b"
    sub_a.mkdir()
    sub_b.mkdir()

    gb = 1024**3
    reaper = DiskPressureReaper(
        drives=[sub_a, sub_b],
        disk_usage_fn=lambda _p: _DiskUsage(total=100 * gb, used=96 * gb, free=4 * gb),
    )
    statuses = reaper.report_drives()
    assert len(statuses) == 1
    st = statuses[0]
    assert st.total_gb == pytest.approx(100.0, rel=1e-2)
    assert st.free_gb == pytest.approx(4.0, rel=1e-2)
    assert st.used_pct == pytest.approx(96.0, rel=1e-2)
    assert st.pressure_level == "critical"


def test_disk_reaper_deletes_stale_and_preserves_fresh(tmp_path: Path) -> None:
    ephemeral = tmp_path / "ephemeral"
    ephemeral.mkdir()
    stale = ephemeral / "stale.tmp"
    fresh = ephemeral / "fresh.tmp"
    stale.write_bytes(b"x" * 2048)
    fresh.write_bytes(b"y" * 1024)

    now = time.time()
    os.utime(stale, (now - 7200, now - 7200))
    os.utime(fresh, (now - 60, now - 60))

    reaper = DiskPressureReaper(ephemeral_roots=[ephemeral])
    report = reaper.reap(ttl_seconds=3600.0, dry_run=False, now=now)
    assert not stale.exists()
    assert fresh.exists()
    assert report.reaped_count >= 1
    assert report.bytes_freed >= 2048
    assert report.dry_run is False


def test_disk_reaper_protects_protected_paths(tmp_path: Path) -> None:
    ephemeral = tmp_path / "ephemeral"
    protected_wt = ephemeral / "active_worktree"
    protected_wt.mkdir(parents=True)
    protected_file = protected_wt / "work.txt"
    protected_file.write_text("do not delete", encoding="utf-8")

    now = time.time()
    os.utime(protected_file, (now - 7200, now - 7200))

    reaper = DiskPressureReaper(
        ephemeral_roots=[ephemeral],
        protected_paths=[protected_wt],
    )
    report = reaper.reap(ttl_seconds=60.0, dry_run=False, now=now)
    assert protected_file.exists()
    assert len(report.skipped_protected) >= 1


def test_disk_reaper_protects_git_directory(tmp_path: Path) -> None:
    ephemeral = tmp_path / "ephemeral"
    git_objects = ephemeral / ".git" / "objects"
    git_objects.mkdir(parents=True)
    obj_file = git_objects / "pack_old.idx"
    obj_file.write_bytes(b"git-object-data")

    now = time.time()
    os.utime(obj_file, (now - 7200, now - 7200))

    reaper = DiskPressureReaper(ephemeral_roots=[ephemeral])
    reaper.reap(ttl_seconds=60.0, dry_run=False, now=now)
    assert obj_file.exists()


def test_disk_reaper_skips_escaping_symlink(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "precious.txt"
    target.write_text("precious", encoding="utf-8")

    ephemeral = tmp_path / "ephemeral"
    ephemeral.mkdir()
    link = ephemeral / "escape_link"
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        pytest.skip("OS does not permit unprivileged symlink creation")

    now = time.time()
    os.utime(target, (now - 7200, now - 7200))

    reaper = DiskPressureReaper(ephemeral_roots=[ephemeral])
    report = reaper.reap(ttl_seconds=60.0, dry_run=False, now=now)
    assert target.exists()
    assert len(report.skipped_protected) >= 1


def test_disk_reaper_dry_run_does_not_delete(tmp_path: Path) -> None:
    ephemeral = tmp_path / "ephemeral"
    ephemeral.mkdir()
    stale = ephemeral / "stale.tmp"
    stale.write_bytes(b"z" * 512)

    now = time.time()
    os.utime(stale, (now - 7200, now - 7200))

    reaper = DiskPressureReaper(ephemeral_roots=[ephemeral])
    report = reaper.reap(ttl_seconds=3600.0, dry_run=True, now=now)
    assert stale.exists()
    assert report.dry_run is True
    assert report.reaped_count >= 1


@pytest.mark.parametrize("bad_ttl", [float("nan"), float("inf"), float("-inf"), -1.0])
def test_disk_reaper_rejects_invalid_ttl_without_deleting(
    tmp_path: Path,
    bad_ttl: float,
) -> None:
    ephemeral = tmp_path / "ephemeral"
    ephemeral.mkdir()
    stale = ephemeral / "stale.tmp"
    stale.write_bytes(b"x" * 256)

    now = time.time()
    os.utime(stale, (now - 7200, now - 7200))

    reaper = DiskPressureReaper(ephemeral_roots=[ephemeral])
    with pytest.raises(ValueError):
        reaper.reap(ttl_seconds=bad_ttl, dry_run=False, now=now)
    assert stale.exists()


# ---------------------------------------------------------------------------
# 5. Drop-in CLI (`fractalpus daemon-watchdog`)
# ---------------------------------------------------------------------------


def test_cli_command_spec_and_status_json(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert COMMAND_SPEC.name == "daemon-watchdog"
    assert COMMAND_SPEC.group == "supervisor"

    rc, payload = _run_cli(
        ["daemon-watchdog", "status", "--json", "--state-dir", str(tmp_path)],
        capsys,
    )
    assert rc == 0
    assert "decision_contract" in payload
    assert "decision_effect" in payload


def test_cli_check_hooks_json(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    hooks_dir = tmp_path / "hooks"
    hooks_dir.mkdir()
    backup_dir = tmp_path / ".prev_known_good"
    audit_log = tmp_path / "audit.jsonl"

    rc, payload = _run_cli(
        [
            "daemon-watchdog",
            "check-hooks",
            "--json",
            "--hooks-dir",
            str(hooks_dir),
            "--backup-dir",
            str(backup_dir),
            "--audit-log",
            str(audit_log),
        ],
        capsys,
    )
    assert rc in (0, 1)
    assert "decision_contract" in payload
    assert "decision_effect" in payload


def test_cli_disk_report_json(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    reap_dir = tmp_path / "reap"
    reap_dir.mkdir()

    rc, payload = _run_cli(
        [
            "daemon-watchdog",
            "disk-report",
            "--json",
            "--drive",
            str(tmp_path),
            "--reap-dir",
            str(reap_dir),
            "--reap",
            "--dry-run",
        ],
        capsys,
    )
    assert rc == 0
    assert "decision_contract" in payload
    assert "decision_effect" in payload


def test_cli_self_test_json(capsys: pytest.CaptureFixture[str]) -> None:
    rc, payload = _run_cli(["daemon-watchdog", "self-test", "--json"], capsys)
    assert rc == 0
    assert payload["ok"] is True
    assert "decision_contract" in payload
    assert "decision_effect" in payload


def test_cli_live_entrypoint_via_commands_and_main(
    capsys: pytest.CaptureFixture[str],
) -> None:
    import fractalpus.cli as cli_mod
    import fractalpus.commands as commands_pkg

    discovered = commands_pkg.discover_commands()
    assert "daemon-watchdog" in discovered

    rc = cli_mod.main(["daemon-watchdog", "self-test", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert "decision_contract" in payload
    assert "decision_effect" in payload
    checks = payload["checks"]
    for key in ("breakaway_kwargs", "singleton_pid_lock", "hook_watchdog", "disk_pressure_reaper"):
        assert checks[key]["ok"] is True

