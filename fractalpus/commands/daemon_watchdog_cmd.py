"""Cellular CLI command: ``fractalpus daemon-watchdog`` (native daemon watchdog)."""

from __future__ import annotations

import argparse
import json
import math
import os
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.supervisor.native_daemon_watchdog import (
    DEFAULT_WATCHDOG_INTERVAL_S,
    DiskPressureReaper,
    HookWatchdog,
    PidLockRecord,
    ProcessIdentity,
    SingletonPidLock,
    build_breakaway_subprocess_kwargs,
    verify_audit_chain,
)

ORGAN_ID = "fractalpus.commands.daemon_watchdog_cmd"
CONSUMER_ID = "fractalpus.cli"

DEFAULT_STATE_DIR = Path(".ops") / "daemon_watchdog"
DEFAULT_HOOKS_DIR = Path(".ops") / "hooks"


def _emit_cli_activation(
    *,
    phase: str,
    before: str,
    after: str,
    receipt_id: str,
    changed: bool = True,
    provenance: str = "live_execution",
    tokens_saved_est: int = 0,
    cost_usd_saved: float = 0.0,
    detail: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Best-effort fail-open organ activation emission for CLI invocations."""
    decision_contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": ORGAN_ID,
        "identified_consumer": CONSUMER_ID,
        "activation_mechanism": f"cli:fractalpus daemon-watchdog {phase}",
        "default_on": True,
    }
    decision_effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": ORGAN_ID,
        "claimed_state": "EFFECTIVE" if changed else "INVOKED",
        "provenance": provenance,
        "crash_count": 0,
        "behavioral_delta": {
            "changed": bool(changed),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        record_organ_activation(
            ORGAN_ID,
            phase=phase,
            invoked=True,
            effective=changed,
            tokens_saved_est=tokens_saved_est,
            cost_usd_saved=cost_usd_saved,
            provenance=provenance,
            decision_contract=decision_contract,
            decision_effect=decision_effect,
            detail=detail,
        )
    except Exception:
        pass
    return decision_contract, decision_effect


def _emit(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(json.dumps(payload, sort_keys=True))


def _handle_status(args: argparse.Namespace) -> dict[str, Any]:
    state_dir = Path(getattr(args, "state_dir", None) or DEFAULT_STATE_DIR)
    lock_path = state_dir / "daemon_watchdog.lock.json"
    audit_log = state_dir / "audit_chain.jsonl"

    lock = SingletonPidLock(lock_path=lock_path, daemon_name="daemon-watchdog")
    record = lock.read_lock()
    if record is not None:
        is_owner, lock_reason = lock.verify_owner(record)
        lock_status: dict[str, Any] = {
            "present": True,
            "active": is_owner,
            "reason": lock_reason,
            "lock_path": str(lock_path),
            "record": record.to_dict(),
        }
    else:
        lock_status = {
            "present": False,
            "active": False,
            "reason": "no_lock",
            "lock_path": str(lock_path),
            "record": None,
        }

    audit_status = verify_audit_chain(audit_log)
    reaper = DiskPressureReaper()
    drives = [drive.to_dict() for drive in reaper.report_drives()]

    decision_contract, decision_effect = _emit_cli_activation(
        phase="status",
        before=f"state_dir={state_dir}",
        after=f"lock={lock_status['reason']},audit_valid={audit_status.get('valid')},drives={len(drives)}",
        receipt_id=f"daemon-watchdog-status:{lock_status['reason']}:{len(drives)}",
        changed=False,
        provenance="live_execution",
        detail={
            "lock_active": lock_status["active"],
            "audit_valid": bool(audit_status.get("valid", False)),
            "drive_count": len(drives),
        },
    )

    return {
        "command": "status",
        "state_dir": str(state_dir),
        "interval_s": DEFAULT_WATCHDOG_INTERVAL_S,
        "lock": lock_status,
        "audit_chain": audit_status,
        "drives": drives,
        "decision_contract": decision_contract,
        "decision_effect": decision_effect,
    }


def _handle_check_hooks(args: argparse.Namespace) -> dict[str, Any]:
    hooks_dir = Path(getattr(args, "hooks_dir", None) or DEFAULT_HOOKS_DIR)
    backup_dir_arg = getattr(args, "backup_dir", None)
    backup_dir = Path(backup_dir_arg) if backup_dir_arg else hooks_dir / ".prev_known_good"
    audit_log_arg = getattr(args, "audit_log", None)
    audit_log = Path(audit_log_arg) if audit_log_arg else DEFAULT_STATE_DIR / "audit_chain.jsonl"
    auto_restore = bool(getattr(args, "auto_restore", False))

    watchdog = HookWatchdog(
        hooks_dir=hooks_dir,
        backup_dir=backup_dir,
        audit_log=audit_log,
    )
    probe_result = watchdog.run_once(auto_restore=auto_restore)
    audit_status = verify_audit_chain(audit_log)

    decision_contract, decision_effect = _emit_cli_activation(
        phase="check-hooks",
        before=f"hooks_dir={hooks_dir},auto_restore={auto_restore}",
        after=f"ok={probe_result.ok},restored={probe_result.restored},restore_status={probe_result.restore_status}",
        receipt_id=f"daemon-watchdog-check-hooks:{probe_result.exit_code}:{probe_result.restore_status}",
        changed=bool(probe_result.restored),
        provenance="live_execution",
        detail={
            "ok": bool(probe_result.ok),
            "exit_code": int(probe_result.exit_code),
            "timed_out": bool(probe_result.timed_out),
            "restored": bool(probe_result.restored),
            "audit_valid": bool(audit_status.get("valid", False)),
        },
    )

    return {
        "command": "check-hooks",
        "hooks_dir": str(hooks_dir),
        "backup_dir": str(backup_dir),
        "audit_log": str(audit_log),
        "probe": probe_result.to_dict(),
        "audit_chain": audit_status,
        "decision_contract": decision_contract,
        "decision_effect": decision_effect,
    }


def _handle_disk_report(args: argparse.Namespace) -> dict[str, Any]:
    raw_drives = getattr(args, "drive", None) or []
    raw_reap_dirs = getattr(args, "reap_dir", None) or []
    raw_ttl = getattr(args, "ttl_seconds", 3600.0)
    try:
        ttl_seconds = float(raw_ttl)
    except (TypeError, ValueError):
        ttl_seconds = float("nan")
    if not math.isfinite(ttl_seconds) or ttl_seconds < 0:
        return {
            "command": "disk-report",
            "ok": False,
            "error": f"Invalid --ttl-seconds: {raw_ttl!r} (must be a finite number >= 0)",
        }

    do_reap = bool(getattr(args, "reap", False))
    dry_run = bool(getattr(args, "dry_run", False))

    drives_arg = [Path(d) for d in raw_drives] if raw_drives else None
    ephemeral_roots = [Path(p) for p in raw_reap_dirs]

    reaper = DiskPressureReaper(
        drives=drives_arg,
        ephemeral_roots=ephemeral_roots,
    )
    drive_statuses = [drive.to_dict() for drive in reaper.report_drives()]

    reap_payload: dict[str, Any] | None = None
    reaped_count = 0
    if do_reap:
        try:
            reap_report = reaper.reap(ttl_seconds=ttl_seconds, dry_run=dry_run)
        except ValueError as exc:
            return {
                "command": "disk-report",
                "ok": False,
                "error": str(exc),
            }
        reap_payload = reap_report.to_dict()
        reaped_count = int(reap_report.reaped_count)

    decision_contract, decision_effect = _emit_cli_activation(
        phase="disk-report",
        before=f"drives={len(drive_statuses)},reap={do_reap},dry_run={dry_run}",
        after=f"reaped_count={reaped_count}",
        receipt_id=f"daemon-watchdog-disk:{len(drive_statuses)}:{reaped_count}",
        changed=bool(do_reap and not dry_run and reaped_count > 0),
        provenance="live_execution",
        detail={
            "drive_count": len(drive_statuses),
            "reap_requested": do_reap,
            "dry_run": dry_run,
            "reaped_count": reaped_count,
        },
    )

    return {
        "command": "disk-report",
        "drives": drive_statuses,
        "reap": reap_payload,
        "decision_contract": decision_contract,
        "decision_effect": decision_effect,
    }


class _SelfTestProcessInspector:
    """Isolated deterministic ProcessInspector used exclusively by self-test."""

    def __init__(self) -> None:
        self._procs: dict[int, ProcessIdentity] = {}

    def register(self, identity: ProcessIdentity) -> None:
        self._procs[identity.pid] = identity

    def mark_dead(self, pid: int) -> None:
        if pid in self._procs:
            prev = self._procs[pid]
            self._procs[pid] = ProcessIdentity(
                pid=prev.pid,
                alive=False,
                start_time_ns=prev.start_time_ns,
                cmdline=prev.cmdline,
                executable=prev.executable,
            )

    def inspect(self, pid: int) -> ProcessIdentity:
        if pid in self._procs:
            return self._procs[pid]
        return ProcessIdentity(pid=pid, alive=False)

    def terminate(self, pid: int) -> bool:
        if pid in self._procs and self._procs[pid].alive:
            self.mark_dead(pid)
            return True
        return False


class _SelfTestProc:
    def __init__(self, pid: int) -> None:
        self.pid = pid


def _handle_self_test(args: argparse.Namespace) -> dict[str, Any]:
    del args
    checks: dict[str, dict[str, Any]] = {}

    with tempfile.TemporaryDirectory(prefix="fractalpus_watchdog_selftest_") as tmp_dir:
        tmp_root = Path(tmp_dir)

        # 1. Verify build_breakaway_subprocess_kwargs()
        win_breakaway = build_breakaway_subprocess_kwargs(breakaway=True, platform="win32")
        win_no_breakaway = build_breakaway_subprocess_kwargs(breakaway=False, platform="win32")
        posix_kwargs = build_breakaway_subprocess_kwargs(breakaway=True, platform="linux")
        breakaway_ok = (
            "creationflags" in win_breakaway
            and "creationflags" in win_no_breakaway
            and win_breakaway["creationflags"] != win_no_breakaway["creationflags"]
            and posix_kwargs.get("start_new_session") is True
            and "creationflags" not in posix_kwargs
        )
        checks["breakaway_kwargs"] = {
            "ok": breakaway_ok,
            "win32_breakaway_flags": win_breakaway.get("creationflags"),
            "win32_fallback_flags": win_no_breakaway.get("creationflags"),
            "posix_start_new_session": posix_kwargs.get("start_new_session"),
        }

        # 2. Verify SingletonPidLock acquire / already-running / stale-lock replacement
        lock_path = tmp_root / "selftest.lock.json"
        inspector = _SelfTestProcessInspector()
        next_pid = [41000]

        def _fake_popen(argv: list[str], **_kwargs: Any) -> _SelfTestProc:
            pid = next_pid[0]
            next_pid[0] += 1
            inspector.register(
                ProcessIdentity(
                    pid=pid,
                    alive=True,
                    start_time_ns=1_700_000_000_000 + pid,
                    cmdline=tuple(argv),
                    executable=argv[0] if argv else "",
                )
            )
            return _SelfTestProc(pid)

        pid_lock = SingletonPidLock(
            lock_path=lock_path,
            daemon_name="selftest-daemon",
            inspector=inspector,
        )
        r1 = pid_lock.launch_or_attach(["python", "-c", "pass"], popen_factory=_fake_popen)
        r2 = pid_lock.launch_or_attach(["python", "-c", "pass"], popen_factory=_fake_popen)
        inspector.mark_dead(r1.pid)
        r3 = pid_lock.launch_or_attach(["python", "-c", "pass"], popen_factory=_fake_popen)
        record_roundtrip = PidLockRecord.from_dict(pid_lock.read_lock().to_dict()) if pid_lock.read_lock() else None
        lock_ok = (
            r1.status == "launched"
            and r2.status == "already_running"
            and r2.pid == r1.pid
            and r3.status == "stale_lock_replaced"
            and r3.pid != r1.pid
            and record_roundtrip is not None
            and record_roundtrip.pid == r3.pid
        )
        checks["singleton_pid_lock"] = {
            "ok": lock_ok,
            "first_status": r1.status,
            "second_status": r2.status,
            "third_status": r3.status,
        }

        # 3. Verify HookWatchdog healthy snapshot + brick-failure auto-restore + verify_audit_chain
        hooks_dir = tmp_root / "hooks"
        backup_dir = tmp_root / "hooks_backup"
        audit_log = tmp_root / "audit.jsonl"
        hooks_dir.mkdir(parents=True, exist_ok=True)
        sample_hook = hooks_dir / "pre_commit.py"
        original_content = "print('known good hook')\n"
        sample_hook.write_text(original_content, encoding="utf-8")

        probe_rc = [0]

        def _fake_runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(args=cmd, returncode=probe_rc[0], stdout="", stderr="")

        watchdog = HookWatchdog(
            hooks_dir=hooks_dir,
            backup_dir=backup_dir,
            audit_log=audit_log,
            runner=_fake_runner,
        )
        healthy_res = watchdog.run_once(auto_restore=True)
        sample_hook.write_text("raise RuntimeError('bricked')\n", encoding="utf-8")
        probe_rc[0] = 1
        brick_res = watchdog.run_once(auto_restore=True)
        restored_content = sample_hook.read_text(encoding="utf-8")
        chain = verify_audit_chain(audit_log)
        watchdog_ok = (
            healthy_res.ok is True
            and brick_res.ok is False
            and brick_res.restored is True
            and restored_content == original_content
            and chain.get("valid") is True
            and int(chain.get("count", 0)) >= 2
        )
        checks["hook_watchdog"] = {
            "ok": watchdog_ok,
            "healthy_ok": healthy_res.ok,
            "brick_restored": brick_res.restored,
            "audit_valid": chain.get("valid"),
            "audit_count": chain.get("count"),
        }

        # 4. Verify DiskPressureReaper drive report + stale reaping + .git protection
        ephemeral_root = tmp_root / "ephemeral"
        ephemeral_root.mkdir(parents=True, exist_ok=True)
        stale_file = ephemeral_root / "stale.tmp"
        fresh_file = ephemeral_root / "fresh.tmp"
        git_dir = ephemeral_root / ".git"
        git_dir.mkdir(parents=True, exist_ok=True)
        git_head = git_dir / "HEAD"

        stale_file.write_text("old", encoding="utf-8")
        fresh_file.write_text("new", encoding="utf-8")
        git_head.write_text("ref: refs/heads/main\n", encoding="utf-8")

        now = time.time()
        old_ts = now - 7200.0
        os.utime(stale_file, (old_ts, old_ts))
        os.utime(git_head, (old_ts, old_ts))

        reaper = DiskPressureReaper(
            drives=[tmp_root],
            ephemeral_roots=[ephemeral_root],
        )
        drive_reports = reaper.report_drives()
        reap_res = reaper.reap(ttl_seconds=3600.0, dry_run=False, now=now)
        reaper_ok = (
            len(drive_reports) >= 1
            and not stale_file.exists()
            and fresh_file.exists()
            and git_head.exists()
            and reap_res.reaped_count >= 1
        )
        checks["disk_pressure_reaper"] = {
            "ok": reaper_ok,
            "drive_count": len(drive_reports),
            "reaped_count": reap_res.reaped_count,
            "git_protected": git_head.exists(),
        }

    overall_ok = all(bool(item.get("ok")) for item in checks.values())
    decision_contract, decision_effect = _emit_cli_activation(
        phase="self-test",
        before="isolated_selftest",
        after=f"ok={overall_ok},checks={len(checks)}",
        receipt_id=f"daemon-watchdog-selftest:{'ok' if overall_ok else 'fail'}",
        changed=False,
        provenance="synthetic_test",
        detail={
            "ok": overall_ok,
            "checks": {k: bool(v.get("ok")) for k, v in checks.items()},
        },
    )

    return {
        "command": "self-test",
        "ok": overall_ok,
        "checks": checks,
        "decision_contract": decision_contract,
        "decision_effect": decision_effect,
    }


def cmd_daemon_watchdog(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "daemon_watchdog_cmd", None) or "status"
    as_json = bool(getattr(args, "json", False))

    if subcmd == "status":
        _emit(_handle_status(args), as_json=as_json)
        return 0
    if subcmd == "check-hooks":
        payload = _handle_check_hooks(args)
        _emit(payload, as_json=as_json)
        probe = payload.get("probe")
        ok = bool(probe.get("ok")) if isinstance(probe, dict) else False
        return 0 if ok else 1
    if subcmd == "disk-report":
        payload = _handle_disk_report(args)
        _emit(payload, as_json=as_json)
        return 2 if payload.get("error") else 0
    if subcmd == "self-test":
        payload = _handle_self_test(args)
        _emit(payload, as_json=as_json)
        return 0 if payload.get("ok") else 1

    raise ValueError(f"Unknown daemon-watchdog subcommand: {subcmd!r}")


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_root = subparsers.add_parser(
        "daemon-watchdog",
        help="Native daemon watchdog: singleton PID lock, 60s hook watchdog, and disk-pressure reaper.",
    )
    p_root.set_defaults(func=cmd_daemon_watchdog, daemon_watchdog_cmd="status")
    sub = p_root.add_subparsers(dest="daemon_watchdog_cmd")

    p_status = sub.add_parser(
        "status",
        help="Report lockfile status, audit chain status, and current drive pressure.",
    )
    p_status.add_argument(
        "--state-dir",
        default=str(DEFAULT_STATE_DIR),
        help=f"Directory holding watchdog lockfile and audit log (default: {DEFAULT_STATE_DIR}).",
    )
    p_status.add_argument(
        "--json",
        action="store_true",
        help="Pretty-print deterministic JSON output.",
    )
    p_status.set_defaults(func=cmd_daemon_watchdog, daemon_watchdog_cmd="status")

    p_hooks = sub.add_parser(
        "check-hooks",
        help="Run a single HookWatchdog probe and report result + audit chain summary.",
    )
    p_hooks.add_argument(
        "--hooks-dir",
        default=str(DEFAULT_HOOKS_DIR),
        help=f"Directory containing hooks to probe (default: {DEFAULT_HOOKS_DIR}).",
    )
    p_hooks.add_argument(
        "--backup-dir",
        default=None,
        help="Backup directory for known-good hook snapshots (default: <hooks-dir>/.prev_known_good).",
    )
    p_hooks.add_argument(
        "--audit-log",
        default=None,
        help="Path to tamper-evident JSONL audit log.",
    )
    p_hooks.add_argument(
        "--auto-restore",
        action="store_true",
        help="Automatically restore hooks from known-good backup on probe failure.",
    )
    p_hooks.add_argument(
        "--json",
        action="store_true",
        help="Pretty-print deterministic JSON output.",
    )
    p_hooks.set_defaults(func=cmd_daemon_watchdog, daemon_watchdog_cmd="check-hooks")

    p_disk = sub.add_parser(
        "disk-report",
        help="Report drive pressure and optionally reap stale ephemeral artifacts.",
    )
    p_disk.add_argument(
        "--drive",
        action="append",
        default=None,
        help="Drive or path to inspect (repeatable).",
    )
    p_disk.add_argument(
        "--reap-dir",
        action="append",
        default=None,
        help="Ephemeral root directory eligible for stale artifact reaping (repeatable).",
    )
    p_disk.add_argument(
        "--ttl-seconds",
        type=float,
        default=3600.0,
        help="Age threshold in seconds for reaping stale files (default: 3600.0).",
    )
    p_disk.add_argument(
        "--reap",
        action="store_true",
        help="Execute stale artifact reaping on --reap-dir roots.",
    )
    p_disk.add_argument(
        "--dry-run",
        action="store_true",
        help="Report reap candidates without deleting files.",
    )
    p_disk.add_argument(
        "--json",
        action="store_true",
        help="Pretty-print deterministic JSON output.",
    )
    p_disk.set_defaults(func=cmd_daemon_watchdog, daemon_watchdog_cmd="disk-report")

    p_selftest = sub.add_parser(
        "self-test",
        help="Run isolated end-to-end verification of all daemon-watchdog subsystems.",
    )
    p_selftest.add_argument(
        "--json",
        action="store_true",
        help="Pretty-print deterministic JSON output.",
    )
    p_selftest.set_defaults(func=cmd_daemon_watchdog, daemon_watchdog_cmd="self-test")

    return p_root


COMMAND_SPEC = CommandSpec(
    name="daemon-watchdog",
    help="Native daemon watchdog: singleton PID lock, 60s hook watchdog, and disk-pressure reaper.",
    register_parser=register_parser,
    handler=cmd_daemon_watchdog,
    group="supervisor",
)
