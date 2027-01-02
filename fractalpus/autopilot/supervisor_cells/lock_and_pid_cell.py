"""PID liveness, lock acquisition/release, stale lock recovery, and daemon start/stop cell.

Extracted from ``fractalpus.autopilot.daemon_supervisor`` (SING-37A, #9931).
All patchable collaborators are resolved dynamically via ``get_facade()``.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from fractalpus.autopilot.supervisor_cells import get_facade


def install_daemon_silent_subprocess_guard(*, platform: str | None = None) -> bool:
    """Install a process-wide Win32 ``subprocess.Popen`` guard inside the daemon."""
    ds = get_facade()
    if (platform or ds.sys.platform) != "win32":
        return False
    if ds.os.environ.get(
        "FRACTALPUS_DISABLE_DAEMON_SILENT_SUBPROCESS", ""
    ).strip().lower() in {"1", "true", "yes", "on"}:
        return False
    if getattr(ds.subprocess.Popen, "_fractalpus_silent_guard", False):
        return True

    current_popen = ds.subprocess.Popen
    ds._ORIGINAL_SUBPROCESS_POPEN = current_popen

    if isinstance(current_popen, type):

        class _SilentDaemonPopen(current_popen):  # type: ignore[valid-type, misc]
            _fractalpus_silent_guard = True

            def __init__(self, *args: Any, **kwargs: Any) -> None:
                ds._apply_silent_popen_kwargs(kwargs)
                super().__init__(*args, **kwargs)

        ds.subprocess.Popen = _SilentDaemonPopen
    else:

        def _silent_popen_wrapper(*args: Any, **kwargs: Any) -> Any:
            ds._apply_silent_popen_kwargs(kwargs)
            return current_popen(*args, **kwargs)

        _silent_popen_wrapper._fractalpus_silent_guard = True  # type: ignore[attr-defined]
        ds.subprocess.Popen = _silent_popen_wrapper

    return True


def uninstall_daemon_silent_subprocess_guard() -> bool:
    """Restore the original ``subprocess.Popen`` if the silent guard is installed."""
    ds = get_facade()
    if ds._ORIGINAL_SUBPROCESS_POPEN is not None and getattr(
        ds.subprocess.Popen, "_fractalpus_silent_guard", False
    ):
        ds.subprocess.Popen = ds._ORIGINAL_SUBPROCESS_POPEN
        ds._ORIGINAL_SUBPROCESS_POPEN = None
        return True
    return False


def make_fast_worktree_probe(sup: Any) -> Callable[[], int]:
    """Build a lightweight cached worktree counter using ``os.scandir`` (0 subprocesses)."""
    worktree_cache: dict[str, Any] = {"ts": None, "count": 0}

    def _fast_worktree_probe() -> int:
        now_ts = float(sup._clock())
        cached_ts = worktree_cache["ts"]
        if cached_ts is not None and (now_ts - float(cached_ts)) < 15.0:
            return int(worktree_cache["count"])
        count = 0
        git_entry = sup.repo_dir / ".git"
        if git_entry.exists():
            count = 1
            git_dir: Path | None = None
            if git_entry.is_dir():
                git_dir = git_entry
            elif git_entry.is_file():
                try:
                    first_line = (
                        git_entry.read_text(encoding="utf-8", errors="replace")
                        .splitlines()[0]
                        .strip()
                    )
                    if first_line.lower().startswith("gitdir:"):
                        raw_gitdir = first_line.split(":", 1)[1].strip()
                        cand = Path(raw_gitdir)
                        if not cand.is_absolute():
                            cand = (sup.repo_dir / cand).resolve()
                        if cand.is_dir():
                            git_dir = cand
                except (OSError, IndexError):
                    git_dir = None
            if git_dir is not None:
                common_dir = git_dir
                commondir_file = git_dir / "commondir"
                if commondir_file.is_file():
                    try:
                        rel = commondir_file.read_text(
                            encoding="utf-8", errors="replace"
                        ).strip()
                        if rel:
                            cand_common = (git_dir / rel).resolve()
                            if cand_common.is_dir():
                                common_dir = cand_common
                    except OSError:
                        pass
                wt_meta_dir = common_dir / "worktrees"
                if wt_meta_dir.is_dir():
                    try:
                        extra = sum(
                            1
                            for entry in os.scandir(wt_meta_dir)
                            if entry.is_dir(follow_symlinks=False)
                        )
                        count = 1 + extra
                    except OSError:
                        pass
            if count == 1:
                worktrees_dir = sup.repo_dir / ".worktrees"
                if worktrees_dir.is_dir():
                    try:
                        extra = sum(
                            1
                            for entry in os.scandir(worktrees_dir)
                            if entry.is_dir(follow_symlinks=False)
                        )
                        count = 1 + extra
                    except OSError:
                        pass
        worktree_cache["ts"] = now_ts
        worktree_cache["count"] = count
        return count

    return _fast_worktree_probe


def read_pid_lock(sup: Any) -> dict[str, Any] | None:
    ds = get_facade()
    data = ds._read_json(sup.pid_path, None)
    if isinstance(data, dict) and ds._parse_valid_pid(data.get("pid")) is not None:
        return data
    return None


def acquire_pid_lock(sup: Any) -> Any:
    """Acquire crash-safe PID lock; idempotent if live, recovers stale/corrupt/reused PID locks."""
    ds = get_facade()
    now_iso = ds._utc_iso(sup._clock())
    identity_fn = sup._get_identity_fn()
    with ds.interprocess_file_lock(sup.pid_path.with_name(f"{sup.pid_path.name}.mutex")):
        reclaim = ds.reclaim_stale_lockfile(
            sup.pid_path,
            pid_alive_fn=sup._pid_alive,
            identity_fn=identity_fn,
            expected_repo_dir=sup.repo_dir,
        )
        if reclaim["status"] == "active":
            inspection_data = (reclaim.get("inspection") or {}).get("data") or {}
            active_pid = int(reclaim["active_pid"])
            return ds.PIDLockInfo(
                pid=active_pid,
                started_utc=str(inspection_data.get("started_utc") or now_iso),
                path=str(sup.pid_path),
                alive=True,
                stale_recovered=False,
                already_running=True,
                recovery_reason="none",
            )

        stale_recovered = bool(reclaim["reclaimed"])
        recovery_reason = str(reclaim["reason"]) if stale_recovered else "none"
        my_pid = ds.os.getpid()
        sup._started_utc = now_iso
        ds._atomic_write_json(
            sup.pid_path,
            ds.build_pid_lock_payload(
                my_pid,
                repo_dir=sup.repo_dir,
                started_utc=sup._started_utc,
                identity=identity_fn(my_pid),
            ),
        )
    return ds.PIDLockInfo(
        pid=my_pid,
        started_utc=sup._started_utc,
        path=str(sup.pid_path),
        alive=True,
        stale_recovered=stale_recovered,
        already_running=False,
        recovery_reason=recovery_reason,
    )


def release_pid_lock(sup: Any) -> None:
    """Remove PID lock file if owned by this process, stale, corrupt, or PID-reused."""
    ds = get_facade()
    with ds.interprocess_file_lock(sup.pid_path.with_name(f"{sup.pid_path.name}.mutex")):
        inspection = ds.inspect_pid_lock(
            sup.pid_path,
            pid_alive_fn=sup._pid_alive,
            identity_fn=sup._get_identity_fn(),
            expected_repo_dir=sup.repo_dir,
        )
        if inspection.is_stale or (inspection.is_active and inspection.pid == ds.os.getpid()):
            try:
                sup.pid_path.unlink(missing_ok=True)
            except OSError:
                pass


def self_heal_daemon(
    sup: Any,
    *,
    spawn_fn: Callable[[], Any] | None = None,
    expected_markers: Sequence[str] | None = None,
    policy: Any | None = None,
) -> dict[str, Any]:
    """Run bounded exponential-backoff crash-restart self-healing for the daemon lock."""
    if policy is not None and policy != sup._self_healer.policy:
        sup._self_healer.policy = policy
    launcher = spawn_fn if spawn_fn is not None else (lambda: sup.start(background=True))
    return sup._self_healer.check_and_heal(
        sup.pid_path,
        launcher,
        expected_markers=expected_markers,
    )


def reconcile_desired_state(
    sup: Any,
    *,
    spawn_fn: Callable[[], Any] | None = None,
    expected_markers: Sequence[str] | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Delegate desired-vs-actual PID reconciliation and stale-lock healing to ``SupervisorReconciler``."""
    ds = get_facade()
    launcher = spawn_fn if spawn_fn is not None else (lambda: sup.start(background=True))
    spec = ds.DesiredDaemonSpec(
        name="autopilot",
        pid_path=sup.pid_path,
        expected_repo_dir=sup.repo_dir,
        expected_markers=expected_markers,
    )
    action = sup._reconciler.reconcile_one(spec, spawn_fn=launcher, now_ts=now_ts)
    return action.to_dict()


def ensure_job_guard(sup: Any) -> Any:
    """Lazily create a Windows Job Object with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE."""
    guard = getattr(sup, "_job_guard", None)
    if guard is not None and not getattr(guard, "closed", False):
        return guard
    try:
        from fractalpus.runtime.host_smoothness_governor import JobObjectGuard

        guard = JobObjectGuard()
        sup._job_guard = guard
        return guard
    except Exception as exc:  # noqa: BLE001 - graceful fallback on unsupported platforms
        logging.getLogger(__name__).debug("JobObjectGuard unavailable: %s", exc)
        return None


def close_job_guard(sup: Any) -> None:
    """Close the supervisor Job Object so all assigned child/grandchild processes exit."""
    guard = getattr(sup, "_job_guard", None)
    sup._job_guard = None
    if guard is not None:
        try:
            guard.close()
        except Exception as exc:  # noqa: BLE001
            logging.getLogger(__name__).debug("JobObjectGuard close error: %s", exc)


def run_killable_subprocess(
    sup: Any,
    cmd: Sequence[str],
    *,
    cwd: Path | None = None,
) -> dict[str, Any]:
    """Run a lock-acquiring subsystem command in a killable child subprocess."""
    ds = get_facade()
    posix_kwargs: dict[str, Any] = {"start_new_session": True} if ds.os.name != "nt" else {}
    win_kwargs = ds.windows_silent_subprocess_kwargs()
    if ds.os.name == "nt":
        try:
            from fractalpus.runtime.host_smoothness_governor import (
                BELOW_NORMAL_PRIORITY_CLASS,
            )

            win_kwargs["creationflags"] = (
                int(win_kwargs.get("creationflags", 0)) | BELOW_NORMAL_PRIORITY_CLASS
            )
        except Exception as exc:  # noqa: BLE001
            logging.getLogger(__name__).debug("BELOW_NORMAL_PRIORITY_CLASS unavailable: %s", exc)
    resolved_cmd = list(cmd)
    if resolved_cmd:
        resolved_cmd[0] = ds._resolve_windowless_executable(resolved_cmd[0])
    proc = ds.subprocess.Popen(
        resolved_cmd,
        cwd=str(cwd or sup.repo_dir),
        stdout=ds.subprocess.PIPE,
        stderr=ds.subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        **win_kwargs,
        **posix_kwargs,
    )
    if ds.os.name == "nt":
        job_guard = sup._ensure_job_guard()
        if job_guard is not None:
            try:
                proc_handle = getattr(proc, "_handle", None)
                if proc_handle is not None:
                    job_guard.assign_process_handle(int(proc_handle))
                else:
                    job_guard.assign_pid(proc.pid)
            except Exception as exc:  # noqa: BLE001 - best-effort if process already exited
                logging.getLogger(__name__).debug(
                    "JobObject assignment skipped for PID %s: %s", proc.pid, exc
                )
    state = getattr(ds._CURRENT_IN_FLIGHT_STATE, "state", None)
    if isinstance(state, dict):
        with sup._in_flight_lock:
            state["process"] = proc
            already_evicted = bool(state.get("evicted"))
        if already_evicted:
            ds._terminate_process_tree(proc)
            return {
                "ok": False,
                "status": "evicted",
                "error": "lease_evicted_before_subprocess_wait",
                "pid": proc.pid,
            }
    try:
        stdout, stderr = proc.communicate()
    finally:
        if proc.poll() is None:
            ds._terminate_process_tree(proc)
    if isinstance(state, dict) and state.get("evicted"):
        return {
            "ok": False,
            "status": "evicted",
            "error": "lease_evicted_subprocess_terminated",
            "pid": proc.pid,
            "returncode": proc.returncode,
        }
    raw = (stdout or "").strip()
    if raw:
        for line in reversed(raw.splitlines()):
            line_s = line.strip()
            if line_s.startswith("{") and line_s.endswith("}"):
                try:
                    parsed = json.loads(line_s)
                    if isinstance(parsed, dict):
                        return parsed
                except json.JSONDecodeError:
                    pass
    if proc.returncode != 0:
        return {
            "ok": False,
            "status": "error",
            "returncode": proc.returncode,
            "error": (stderr or raw or f"subprocess_exit_{proc.returncode}")[:500],
        }
    return {"status": "ok", "returncode": 0}


def start_daemon(
    sup: Any,
    *,
    background: bool = False,
    dry_run: bool = False,
    max_ticks: int | None = None,
) -> dict[str, Any]:
    """Start the autopilot daemon (idempotent if a live PID already holds the lock)."""
    ds = get_facade()
    if background:
        inspection = ds.inspect_pid_lock(
            sup.pid_path,
            pid_alive_fn=sup._pid_alive,
            identity_fn=sup._get_identity_fn(),
            expected_repo_dir=sup.repo_dir,
        )
        if inspection.is_active and inspection.pid is not None:
            existing = inspection.data or {}
            return {
                "ok": True,
                "already_running": True,
                "pid": int(inspection.pid),
                "started_utc": str(existing.get("started_utc") or ""),
                "status": "running",
                "pid_path": str(sup.pid_path),
                "status_path": str(sup.status_path),
                "active_subsystems": list(sup.active_subsystems),
                "shifts_dir": str(sup.shifts_dir),
            }

        try:
            sup.stop_path.unlink(missing_ok=True)
        except OSError:
            pass

        cmd = [
            ds.windows_pythonw_executable(ds.sys.executable),
            "-m",
            "fractalpus",
            "autopilot",
            "start",
            "--foreground",
            "--repo",
            str(sup.repo_dir),
            "--interval",
            str(sup.interval_seconds),
            "--shifts-dir",
            str(sup.shifts_dir),
        ]
        if sup.active_subsystems != sup._all_subsystem_names:
            cmd.extend(["--subsystems", ",".join(sup.active_subsystems)])
        if sup.force_merge_train:
            cmd.append("--force-merge-train")
        if dry_run:
            cmd.append("--dry-run")
        if max_ticks is not None:
            cmd.extend(["--max-ticks", str(max_ticks)])

        log_path = sup.repo_dir / ".ops" / "autopilot_daemon.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        stderr_fh = log_path.open("a", encoding="utf-8")
        try:
            proc, spawn_telemetry = ds._spawn_background_daemon(
                cmd,
                cwd=sup.repo_dir,
                stderr_fh=stderr_fh,
            )
        finally:
            stderr_fh.close()
        deadline = ds.time.monotonic() + 2.0
        while ds.time.monotonic() < deadline:
            lock_data = sup._read_pid_lock()
            if lock_data is not None and int(lock_data["pid"]) == proc.pid:
                break
            if proc.poll() is not None:
                break
            ds.time.sleep(0.05)
        return {
            "ok": True,
            "already_running": False,
            "background": True,
            "pid": proc.pid,
            "status": "running",
            "pid_path": str(sup.pid_path),
            "status_path": str(sup.status_path),
            "log_path": str(log_path),
            "active_subsystems": list(sup.active_subsystems),
            "shifts_dir": str(sup.shifts_dir),
            **spawn_telemetry,
        }

    lock = sup.acquire_pid_lock()
    if lock.already_running:
        return {
            "ok": True,
            "already_running": True,
            "pid": lock.pid,
            "started_utc": lock.started_utc,
            "status": "running",
            "pid_path": str(sup.pid_path),
            "status_path": str(sup.status_path),
            "active_subsystems": list(sup.active_subsystems),
            "shifts_dir": str(sup.shifts_dir),
        }

    try:
        sup.stop_path.unlink(missing_ok=True)
    except OSError:
        pass

    ticks = sup.run_forever(dry_run=dry_run, max_ticks=max_ticks)
    return {
        "ok": True,
        "already_running": False,
        "stale_recovered": lock.stale_recovered,
        "pid": lock.pid,
        "started_utc": lock.started_utc,
        "status": "stopped" if sup._stop_requested else "running",
        "ticks_completed": len(ticks),
        "last_tick": ticks[-1] if ticks else None,
        "pid_path": str(sup.pid_path),
        "status_path": str(sup.status_path),
        "active_subsystems": list(sup.active_subsystems),
        "shifts_dir": str(sup.shifts_dir),
    }


def stop_daemon(sup: Any, *, timeout: float = 5.0) -> dict[str, Any]:
    """Gracefully stop a running daemon, clear PID lock, and update status to stopped."""
    ds = get_facade()
    now_iso = ds._utc_iso(sup._clock())
    identity_fn = sup._get_identity_fn()
    inspection = ds.inspect_pid_lock(
        sup.pid_path,
        pid_alive_fn=sup._pid_alive,
        identity_fn=identity_fn,
        expected_repo_dir=sup.repo_dir,
    )
    stopped_pid: int | None = None
    was_running = False
    wrote_stop = False
    stale_pid_cleaned = False
    refused_reason: str | None = None

    if inspection.is_active and inspection.pid is not None:
        pid = int(inspection.pid)
        ok, reason = ds.verify_process_ownership(
            pid,
            inspection.data or {},
            expected_repo_dir=sup.repo_dir,
            identity_fn=identity_fn,
        )
        if ok:
            ds._atomic_write_json(
                sup.stop_path, {"requested_utc": now_iso, "requested_by": ds.os.getpid()}
            )
            wrote_stop = True
            stopped_pid = pid
            was_running = True
            if pid != ds.os.getpid():
                ds._terminate_pid(
                    pid,
                    lock_data=inspection.data,
                    expected_repo_dir=sup.repo_dir,
                    identity_fn=identity_fn,
                )
                deadline = ds.time.monotonic() + max(0.0, float(timeout))
                while ds.time.monotonic() < deadline and sup._pid_alive(pid):
                    ds.time.sleep(0.05)
            with ds.interprocess_file_lock(sup.pid_path.with_name(f"{sup.pid_path.name}.mutex")):
                try:
                    sup.pid_path.unlink(missing_ok=True)
                except OSError:
                    pass
        else:
            refused_reason = reason
            logging.getLogger(__name__).warning(
                "Refusing to stop PID %d: %s (PID ownership guard)",
                pid,
                reason,
            )
    elif inspection.is_stale:
        with ds.interprocess_file_lock(sup.pid_path.with_name(f"{sup.pid_path.name}.mutex")):
            try:
                sup.pid_path.unlink(missing_ok=True)
                stale_pid_cleaned = True
            except OSError:
                pass

    if refused_reason is None:
        prev_status = ds._read_json(sup.status_path, {})
        if not isinstance(prev_status, dict):
            prev_status = {}
        updated_status = {
            "pid": stopped_pid or ds.os.getpid(),
            "status": "stopped",
            "started_utc": prev_status.get("started_utc") or sup._started_utc,
            "last_tick_utc": prev_status.get("last_tick_utc") or now_iso,
            "tick_count": int(prev_status.get("tick_count") or sup._tick_count),
            "backpressure": prev_status.get("backpressure") or sup.evaluate_backpressure(),
            "subsystems": prev_status.get("subsystems")
            or {name: {} for name in sup.active_subsystems},
            "last_errors": list(prev_status.get("last_errors") or []),
            "active_subsystems": list(
                prev_status.get("active_subsystems") or sup.active_subsystems
            ),
            "shifts_dir": str(prev_status.get("shifts_dir") or sup.shifts_dir),
        }
        sup._write_status(updated_status)

    if wrote_stop and (
        not was_running or (stopped_pid is not None and not sup._pid_alive(stopped_pid))
    ):
        try:
            sup.stop_path.unlink(missing_ok=True)
        except OSError:
            pass

    result: dict[str, Any] = {
        "ok": True,
        "status": "stopped",
        "stopped_pid": stopped_pid,
        "was_running": was_running,
        "pid_path": str(sup.pid_path),
        "status_path": str(sup.status_path),
    }
    if stale_pid_cleaned:
        result["stale_pid_cleaned"] = True
    if refused_reason is not None:
        result["refused_reason"] = refused_reason
    return result
