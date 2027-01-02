"""Cellular CLI command: ``fractalpus autopilot`` (merge-train v2 & never-freeze release-cut)."""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
import time
from pathlib import Path
from types import ModuleType
from typing import Any

from fractalpus.commands import CommandSpec

spawn_detached_autopilot: Any = None
inspect_pid_lock: Any = None
reclaim_stale_lockfile: Any = None
windows_pythonw_executable: Any = None

_NATIVE_DISPATCH_CELL: ModuleType | None = None


def _load_native_dispatch_cell() -> ModuleType:
    """Load ``native_dispatch_cell.py`` directly without triggering ``autopilot/__init__.py``."""
    global _NATIVE_DISPATCH_CELL
    if _NATIVE_DISPATCH_CELL is not None:
        return _NATIVE_DISPATCH_CELL
    existing = sys.modules.get("fractalpus.autopilot.native_dispatch_cell")
    if existing is not None:
        _NATIVE_DISPATCH_CELL = existing
        return existing
    cell_path = Path(__file__).resolve().parents[1] / "autopilot" / "native_dispatch_cell.py"
    spec = importlib.util.spec_from_file_location(
        "fractalpus.autopilot.native_dispatch_cell",
        cell_path,
    )
    if spec is None or spec.loader is None:
        from fractalpus.autopilot import native_dispatch_cell as _mod

        _NATIVE_DISPATCH_CELL = _mod
        return _mod
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(spec.name, None)
        raise
    _NATIVE_DISPATCH_CELL = module
    return module


def _resolve_repo(repo_arg: str | None) -> Path:
    return Path(repo_arg).expanduser().resolve() if repo_arg else Path.cwd().resolve()


def _parse_subsystems_arg(raw: str | None) -> list[str] | None:
    if raw is None:
        return None
    parts = [item.strip() for item in str(raw).split(",") if item.strip()]
    return parts


def _start_detached_background(
    *,
    repo_dir: Path,
    interval: float,
    dry_run: bool,
    max_ticks: int | None,
    subsystems: list[str] | None,
    shifts_dir: str | None,
    force_merge_train: bool = False,
    preset: str | None = None,
) -> dict[str, object]:
    reclaim_fn = reclaim_stale_lockfile
    inspect_fn = inspect_pid_lock
    if reclaim_fn is None or inspect_fn is None:
        from fractalpus.autopilot.cross_os_proc import (
            inspect_pid_lock as _inspect_pid_lock,
        )
        from fractalpus.autopilot.cross_os_proc import (
            reclaim_stale_lockfile as _reclaim_stale_lockfile,
        )
        if reclaim_fn is None:
            reclaim_fn = _reclaim_stale_lockfile
        if inspect_fn is None:
            inspect_fn = _inspect_pid_lock
    pythonw_fn = windows_pythonw_executable
    if pythonw_fn is None:
        from fractalpus.subprocess_utils import (
            windows_pythonw_executable as pythonw_fn,
        )

    ops_dir = repo_dir / ".ops"
    pid_path = ops_dir / "autopilot_daemon.pid"
    status_path = ops_dir / "autopilot_daemon.json"
    stop_path = ops_dir / "autopilot_daemon.stop"
    log_path = ops_dir / "autopilot.log"

    pid_check = reclaim_fn(pid_path, expected_repo_dir=repo_dir)
    if pid_check.get("active_pid") is not None:
        existing_data = (pid_check.get("inspection") or {}).get("data") or {}
        return {
            "ok": True,
            "already_running": True,
            "background": True,
            "detached": True,
            "pid": int(pid_check["active_pid"]),
            "started_utc": str(existing_data.get("started_utc") or ""),
            "status": "running",
            "pid_path": str(pid_path),
            "status_path": str(status_path),
            "log_path": str(log_path),
            "stale_pid_cleaned": False,
        }

    try:
        stop_path.unlink(missing_ok=True)
    except OSError:
        pass

    if subsystems is not None and len(subsystems) == 0:
        return {
            "ok": False,
            "already_running": False,
            "background": True,
            "status": "error",
            "error": "At least one autopilot subsystem is required.",
            "pid_path": str(pid_path),
            "status_path": str(status_path),
            "log_path": str(log_path),
        }

    cmd = [
        pythonw_fn(sys.executable),
        "-B",
        "-m",
        "fractalpus.cli",
        "autopilot",
        "start",
        "--foreground",
        "--detached-log",
        "--repo",
        str(repo_dir),
        "--interval",
        str(interval),
    ]
    if shifts_dir:
        cmd.extend(["--shifts-dir", str(shifts_dir)])
    if subsystems is not None:
        cmd.extend(["--subsystems", ",".join(subsystems)])
    if force_merge_train:
        cmd.append("--force-merge-train")
    if dry_run:
        cmd.append("--dry-run")
    if max_ticks is not None:
        cmd.extend(["--max-ticks", str(max_ticks)])

    log_path.parent.mkdir(parents=True, exist_ok=True)
    spawn_fn = spawn_detached_autopilot
    if spawn_fn is None:
        from fractalpus.autopilot.heartbeat_cells.watchdog_v2 import (
            spawn_detached_autopilot as spawn_fn,
        )
    proc, spawn_telemetry = spawn_fn(cmd, cwd=repo_dir)

    deadline = time.monotonic() + 0.15
    while time.monotonic() < deadline:
        lock_check = inspect_fn(pid_path, expected_repo_dir=repo_dir)
        if lock_check.is_active and lock_check.pid == proc.pid:
            break
        if proc.poll() is not None:
            break
        time.sleep(0.025)

    exit_code = proc.poll()
    if exit_code is not None and exit_code != 0:
        return {
            "ok": False,
            "already_running": False,
            "background": True,
            "pid": int(proc.pid),
            "status": "failed",
            "exit_code": int(exit_code),
            "error": f"autopilot_exited_with_code_{exit_code}",
            "pid_path": str(pid_path),
            "status_path": str(status_path),
            "log_path": str(log_path),
            "stale_pid_cleaned": bool(pid_check.get("reclaimed")),
            **spawn_telemetry,
        }

    return {
        "ok": True,
        "already_running": False,
        "background": True,
        "pid": int(proc.pid),
        "status": "exited" if exit_code == 0 else "running",
        **({"exit_code": 0} if exit_code == 0 else {}),
        **({"preset": preset} if preset else {}),
        **({"active_subsystems": list(subsystems)} if subsystems is not None else {}),
        "pid_path": str(pid_path),
        "status_path": str(status_path),
        "log_path": str(log_path),
        "stale_pid_cleaned": bool(pid_check.get("reclaimed")),
        **spawn_telemetry,
    }


def cmd_autopilot_start(args: argparse.Namespace) -> int:
    from fractalpus.autopilot.daemon_supervisor import (
        AutopilotDaemonSupervisor,
        resolve_preset_subsystems,
    )
    from fractalpus.autopilot.multi_repo_hub import enroll_repo
    from fractalpus.autopilot.native_hub_bridge import start_preferred_hub_daemon

    repo_dir = _resolve_repo(args.repo)
    raw_subsystems = _parse_subsystems_arg(getattr(args, "subsystems", None))
    preset = getattr(args, "preset", None)
    try:
        subsystems = resolve_preset_subsystems(preset, raw_subsystems)
    except ValueError as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"[autopilot start] error: {exc}")
        return 2
    shifts_dir = getattr(args, "shifts_dir", None)
    force_merge_train = bool(getattr(args, "force_merge_train", False))
    run_foreground = bool(getattr(args, "foreground", False))
    run_background = bool(getattr(args, "background", False)) or not run_foreground
    isolated = bool(getattr(args, "isolated", False))

    if run_background and not isolated:
        # Gracefully stop any legacy standalone per-repo daemon so ZERO duplicate PIDs remain.
        legacy_stop = AutopilotDaemonSupervisor(repo_dir=repo_dir).stop(timeout=3.0)
        entry = enroll_repo(
            repo_dir=repo_dir,
            interval=float(args.interval),
            dry_run=bool(args.dry_run),
            subsystems=subsystems,
            preset=preset,
            shifts_dir=shifts_dir,
            force_merge_train=force_merge_train,
        )
        hub_result = start_preferred_hub_daemon(
            poll_interval=max(0.05, float(args.interval)),
            python_hub=bool(getattr(args, "python_hub", True)),
        )
        result = {
            **hub_result,
            "repo_dir": str(repo_dir),
            "enrolled": True,
            "isolated": False,
            "legacy_stopped": bool(legacy_stop.get("was_running")),
            "legacy_stopped_pid": legacy_stop.get("stopped_pid"),
            "enrollment": entry,
            **({"preset": preset} if preset else {}),
            **({"active_subsystems": list(subsystems)} if subsystems is not None else {}),
        }
    elif run_background:
        result = _start_detached_background(
            repo_dir=repo_dir,
            interval=float(args.interval),
            dry_run=bool(args.dry_run),
            max_ticks=args.max_ticks,
            subsystems=subsystems,
            shifts_dir=shifts_dir,
            force_merge_train=force_merge_train,
            preset=preset,
        )
        result["isolated"] = True
        result["hub_mode"] = False
    else:
        try:
            supervisor = AutopilotDaemonSupervisor(
                repo_dir=repo_dir,
                interval_seconds=float(args.interval),
                shifts_dir=shifts_dir,
                subsystems=subsystems,
                force_merge_train=force_merge_train,
            )
        except ValueError as exc:
            if args.json:
                print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
            else:
                print(f"[autopilot start] error: {exc}")
            return 2

        if bool(getattr(args, "detached_log", False)):
            from fractalpus.autopilot.heartbeat_cells.watchdog_v2 import (
                redirect_daemon_stdio_to_log,
            )

            redirect_daemon_stdio_to_log(repo_dir / ".ops" / "autopilot.log")
        reclaim_fn = reclaim_stale_lockfile
        if reclaim_fn is None:
            from fractalpus.autopilot.cross_os_proc import (
                reclaim_stale_lockfile as reclaim_fn,
            )

        reclaim_fn(supervisor.pid_path, expected_repo_dir=repo_dir)
        result = supervisor.start(
            background=False,
            dry_run=bool(args.dry_run),
            max_ticks=args.max_ticks,
        )
        if preset and isinstance(result, dict):
            result["preset"] = preset

    if args.json:
        print(json.dumps(result, indent=2))
    else:
        engine_info = f" engine={result.get('engine')}" if result.get("engine") else ""
        fallback_info = (
            f" fallback_reason={result.get('fallback_reason')}"
            if result.get("fallback_reason")
            else ""
        )
        print(
            f"[autopilot start] status={result.get('status')} pid={result.get('pid')} "
            f"hub_mode={result.get('hub_mode', False)}{engine_info}{fallback_info} "
            f"already_running={result.get('already_running', False)}"
        )
    return 0 if result.get("ok", True) else 1


def cmd_autopilot_stop(args: argparse.Namespace) -> int:
    from fractalpus.autopilot.daemon_supervisor import AutopilotDaemonSupervisor
    from fractalpus.autopilot.multi_repo_hub import stop_hub, unenroll_repo

    repo_dir = _resolve_repo(args.repo)
    timeout = float(args.timeout)
    force_stop_hub = bool(getattr(args, "stop_hub", False) or getattr(args, "all", False))

    unenroll_res = unenroll_repo(repo_dir)
    hub_stop_res: dict[str, object] | None = None
    if force_stop_hub or int(unenroll_res.get("remaining_count") or 0) == 0:
        hub_stop_res = stop_hub(timeout=timeout)

    supervisor = AutopilotDaemonSupervisor(repo_dir=repo_dir)
    legacy_result = supervisor.stop(timeout=timeout)
    was_running = bool(legacy_result.get("was_running")) or bool(
        hub_stop_res and hub_stop_res.get("was_running")
    )
    stopped_pid = legacy_result.get("stopped_pid") or (
        hub_stop_res.get("stopped_pid") if hub_stop_res else None
    )
    result: dict[str, object] = {
        **legacy_result,
        "was_running": was_running,
        "stopped_pid": stopped_pid,
        "unenrolled": bool(unenroll_res.get("removed")),
        "remaining_enrolled_repos": int(unenroll_res.get("remaining_count") or 0),
        "hub_stopped": bool(hub_stop_res and hub_stop_res.get("was_running")),
        "hub_stop": hub_stop_res,
    }
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(
            f"[autopilot stop] status={result.get('status')} "
            f"stopped_pid={result.get('stopped_pid')} was_running={result.get('was_running')} "
            f"remaining_repos={result.get('remaining_enrolled_repos')}"
        )
    return 0 if result.get("ok", True) else 1


def cmd_autopilot_status(args: argparse.Namespace) -> int:
    repo_dir = _resolve_repo(args.repo)
    shifts_dir = getattr(args, "shifts_dir", None)
    all_repos = bool(getattr(args, "all_repos", False))
    as_json = bool(getattr(args, "json", False))

    native_cell = _load_native_dispatch_cell()
    native_res = native_cell.dispatch_autopilot_status_native(
        repo_dir,
        shifts_dir=shifts_dir,
        all_repos=all_repos,
    )
    if native_res.get("used_native") is True:
        if as_json:
            print(json.dumps(native_res, indent=2))
        else:
            print(
                f"[autopilot status] status={native_res.get('status')} pid={native_res.get('pid')} "
                f"alive={native_res.get('alive')} hub_mode={native_res.get('hub_mode')} "
                f"engine={native_res.get('hub_engine') or native_res.get('backend')} "
                f"used_native=True latency_ms={native_res.get('latency_ms')}"
            )
        return 0

    from fractalpus.autopilot.daemon_supervisor import AutopilotDaemonSupervisor
    from fractalpus.autopilot.heartbeat_cells.watchdog_v2 import (
        inspect_honest_autopilot_status,
    )
    from fractalpus.autopilot.multi_repo_hub import inspect_hub_status

    supervisor = AutopilotDaemonSupervisor(repo_dir=repo_dir, shifts_dir=shifts_dir)
    raw_result = supervisor.status()
    result = inspect_honest_autopilot_status(
        repo_dir,
        supervisor_status=raw_result,
        pid_path=supervisor.pid_path,
        status_path=supervisor.status_path,
    )
    hub_info = inspect_hub_status(repo_dir)
    if not hub_info.get("hub_alive") and hub_info.get("pid_path"):
        try:
            from fractalpus.autopilot.multi_repo_hub import get_process_rss_mb
            from fractalpus.autopilot.native_hub_bridge import inspect_hub_pid_lock

            native_lock = inspect_hub_pid_lock(hub_info["pid_path"])
            if native_lock.get("active") and native_lock.get("pid"):
                hub_pid = int(native_lock["pid"])
                hub_info = dict(hub_info)
                hub_info["hub_alive"] = True
                hub_info["hub_pid"] = hub_pid
                hub_info["engine"] = native_lock.get("engine") or "native_blood"
                hub_info["hub_rss_mb"] = get_process_rss_mb(hub_pid)
        except (ImportError, OSError, ValueError, RuntimeError):
            pass
    result["hub_mode"] = bool(hub_info.get("hub_alive") and hub_info.get("repo_enrolled"))
    result["hub_pid"] = hub_info.get("hub_pid")
    result["hub_alive"] = bool(hub_info.get("hub_alive"))
    result["hub_rss_mb"] = hub_info.get("hub_rss_mb")
    result["hub_engine"] = hub_info.get("engine") or (
        "python_fallback" if hub_info.get("hub_alive") else None
    )
    if hub_info.get("hub_cpu_pct") is not None:
        result["hub_cpu_pct"] = hub_info.get("hub_cpu_pct")
    result["enrolled_repos_count"] = int(hub_info.get("enrolled_repos_count") or 0)
    if all_repos:
        result["enrolled_repos"] = hub_info.get("enrolled_repos") or []
    if result["hub_mode"] and not result.get("alive"):
        result["alive"] = True
        result["pid"] = hub_info.get("hub_pid")
        if str(result.get("status") or "") in {"stopped", "dead", ""}:
            result["status"] = "running"
    result["used_native"] = False
    result["latency_ms"] = float(native_res.get("latency_ms") or 0.0)
    result["fallback_reason"] = native_res.get("fallback_reason")

    if as_json:
        print(json.dumps(result, indent=2))
    else:
        print(
            f"[autopilot status] status={result.get('status')} pid={result.get('pid')} "
            f"alive={result.get('alive')} hub_mode={result.get('hub_mode')} "
            f"engine={result.get('hub_engine')} rss_mb={result.get('hub_rss_mb')} "
            f"enrolled_repos={result.get('enrolled_repos_count')} "
            f"ticks={result.get('tick_count')} tick_latency_ms={result.get('tick_latency_ms')}"
        )
    return 0


def cmd_autopilot_hub_run(args: argparse.Namespace) -> int:
    from fractalpus.autopilot.multi_repo_hub import (
        MultiRepoAutopilotHub,
        _append_hub_log,
    )

    hub = MultiRepoAutopilotHub(
        state_path=getattr(args, "hub_state", None),
        poll_interval=float(getattr(args, "interval", 5.0)),
    )
    _append_hub_log(hub.paths["log"], f"hub-run invoked (state={hub.paths['state']})")
    result = hub.run_forever(max_cycles=getattr(args, "max_cycles", None))
    if getattr(args, "json", False):
        print(json.dumps(result, indent=2))
    return 0 if result.get("ok", True) else 1


def cmd_autopilot_tick(args: argparse.Namespace) -> int:
    repo_dir = _resolve_repo(args.repo)
    raw_subsystems = _parse_subsystems_arg(getattr(args, "subsystems", None))
    preset = getattr(args, "preset", None)
    shifts_dir = getattr(args, "shifts_dir", None)
    force_merge_train = bool(getattr(args, "force_merge_train", False))
    dry_run = bool(getattr(args, "dry_run", False))
    as_json = bool(getattr(args, "json", False))

    native_res: dict[str, Any] | None = None
    if preset is None and raw_subsystems is None and not force_merge_train:
        native_cell = _load_native_dispatch_cell()
        native_res = native_cell.dispatch_autopilot_tick_native(
            repo_dir,
            dry_run=dry_run,
            shifts_dir=shifts_dir,
        )
        if native_res.get("used_native") is True:
            if as_json:
                print(json.dumps(native_res, indent=2))
            else:
                mode = "DRY-RUN" if native_res.get("dry_run") else "LIVE"
                print(
                    f"[autopilot tick {mode}] status={native_res.get('status')} "
                    f"used_native=True latency_ms={native_res.get('latency_ms')} "
                    f"errors={len(native_res.get('last_errors') or [])}"
                )
            return 0 if not (native_res.get("last_errors") or []) else 1

    from fractalpus.autopilot.daemon_supervisor import (
        AutopilotDaemonSupervisor,
        resolve_preset_subsystems,
    )

    try:
        subsystems = resolve_preset_subsystems(preset, raw_subsystems)
        supervisor = AutopilotDaemonSupervisor(
            repo_dir=repo_dir,
            interval_seconds=float(args.interval),
            shifts_dir=shifts_dir,
            subsystems=subsystems,
            force_merge_train=force_merge_train,
        )
    except ValueError as exc:
        if as_json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"[autopilot tick] error: {exc}")
        return 2
    result = supervisor.tick(dry_run=dry_run, force_all=True)
    if isinstance(result, dict):
        result["used_native"] = False
        result["latency_ms"] = float(native_res.get("latency_ms") or 0.0) if native_res else 0.0
        result["fallback_reason"] = (
            native_res.get("fallback_reason") if native_res else "python_only_options"
        )
    if as_json:
        print(json.dumps(result, indent=2))
    else:
        mode = "DRY-RUN" if result.get("dry_run") else "LIVE"
        print(
            f"[autopilot tick {mode}] status={result.get('status')} "
            f"ticks={result.get('tick_count')} duration_ms={result.get('duration_ms')} "
            f"errors={len(result.get('last_errors') or [])}"
        )
    return 0 if not (result.get("last_errors") or []) else 1


def cmd_autopilot_merge_train(args: argparse.Namespace) -> int:
    from fractalpus.autopilot.merge_train_v2 import MergeTrainDaemonV2

    repo_dir = Path(args.repo).expanduser().resolve() if args.repo else Path.cwd().resolve()
    daemon = MergeTrainDaemonV2(
        repo_dir=repo_dir,
        dry_run=bool(args.dry_run),
        interval_seconds=float(args.interval),
        force_merge_train=bool(getattr(args, "force_merge_train", False)),
    )
    if args.daemon:
        cycles = daemon.run_daemon(max_cycles=args.max_cycles)
        payload = [c.to_dict() for c in cycles]
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            print(f"Completed {len(cycles)} merge-train cycle(s).")
        return 0 if all(not c.errors for c in cycles) else 1

    cycle = daemon.run_once()
    if args.json:
        print(json.dumps(cycle.to_dict(), indent=2))
    else:
        mode = "DRY-RUN" if cycle.dry_run else "LIVE"
        print(
            f"[merge-train {mode}] scanned={cycle.scanned_count} "
            f"merged={cycle.merged_prs} planned={cycle.planned_prs} "
            f"escalations={len(cycle.escalations)} duration_ms={cycle.duration_ms}"
        )
    return 0 if not cycle.errors else 1


def cmd_autopilot_release_cut(args: argparse.Namespace) -> int:
    from fractalpus.autopilot.merge_train_v2 import NeverFreezeBranchCutRelease

    repo_dir = Path(args.repo).expanduser().resolve() if args.repo else Path.cwd().resolve()
    engine = NeverFreezeBranchCutRelease(repo_dir=repo_dir)
    res = engine.execute(
        args.version,
        dry_run=bool(args.dry_run),
        push=not bool(args.no_push),
        open_backport_pr=bool(args.backport_pr),
        worktree_base=args.worktree_base,
    )
    if args.json:
        print(json.dumps(res.to_dict(), indent=2))
    else:
        mode = "DRY-RUN" if res.dry_run else "LIVE"
        print(
            f"[release-cut {mode}] branch={res.branch_name} tag={res.version_tag} "
            f"worktree={res.worktree_path} errors={len(res.errors)}"
        )
    return 0 if not res.errors else 1


def cmd_autopilot_chaos(args: argparse.Namespace) -> int:
    from fractalpus.autopilot.daemon_supervisor import AutopilotDaemonSupervisor

    repo_dir = _resolve_repo(args.repo)
    supervisor = AutopilotDaemonSupervisor(repo_dir=repo_dir)
    result = supervisor.run_chaos_suite(dry_run=bool(args.dry_run))
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        mode = "DRY-RUN" if result.get("dry_run") else "LIVE"
        print(
            f"[autopilot chaos {mode}] ok={result.get('ok')} "
            f"total_scenarios={result.get('total_scenarios')}"
        )
    return 0 if result.get("ok", False) else 1


def cmd_autopilot(args: argparse.Namespace) -> int:
    sub_handler = getattr(args, "autopilot_func", None)
    if callable(sub_handler):
        return int(sub_handler(args))
    print("Usage: fractalpus autopilot {start,stop,status,tick,chaos,merge-train,release-cut} [options]")
    return 2


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_auto = subparsers.add_parser(
        "autopilot",
        help="Unified autopilot daemon supervisor, merge-train v2, and release-cut.",
    )
    auto_sub = p_auto.add_subparsers(dest="autopilot_command")

    p_start = auto_sub.add_parser(
        "start",
        help="Start the unified AutopilotDaemonSupervisor (detached --background by default, or --foreground).",
    )
    run_mode = p_start.add_mutually_exclusive_group()
    run_mode.add_argument(
        "--foreground",
        action="store_true",
        default=False,
        help="Run supervisor in the foreground.",
    )
    run_mode.add_argument(
        "--background",
        action="store_true",
        default=False,
        help="Spawn supervisor as a detached background daemon (default).",
    )
    p_start.add_argument(
        "--detached-log",
        action="store_true",
        default=False,
        help=argparse.SUPPRESS,
    )
    p_start.add_argument("--repo", "--repo-root", dest="repo", default=None, help="Target repository directory.")
    p_start.add_argument("--dry-run", action="store_true", default=False, help="Run without mutating external state.")
    p_start.add_argument("--json", action="store_true", default=False, help="Emit JSON output.")
    p_start.add_argument("--interval", type=float, default=5.0, help="Base tick interval in seconds (default: 5).")
    p_start.add_argument("--max-ticks", type=int, default=None, help="Optional maximum number of ticks.")
    p_start.add_argument(
        "--preset",
        choices=("watchdog", "safe", "full"),
        default=None,
        help="Subsystem preset: watchdog (heartbeat,cerebellum), safe (heartbeat,cerebellum,merge_train), full (all).",
    )
    p_start.add_argument(
        "--subsystems",
        default=None,
        help="Comma-separated subset of subsystems to run (e.g. heartbeat).",
    )
    p_start.add_argument(
        "--force-merge-train",
        action="store_true",
        default=False,
        help="Override automatic @cos yielding in merge_train_v2.",
    )
    p_start.add_argument(
        "--shifts-dir",
        default=None,
        help="Override shifts directory path for heartbeat/orphan subsystems.",
    )
    p_start.add_argument(
        "--isolated",
        action="store_true",
        default=False,
        help="Run a standalone single-repo daemon instead of enrolling in the shared multi-repo hub.",
    )
    hub_engine_grp = p_start.add_mutually_exclusive_group()
    hub_engine_grp.add_argument(
        "--python-hub",
        dest="python_hub",
        action="store_true",
        default=True,
        help="Run the Python multi-repo hub daemon (default).",
    )
    hub_engine_grp.add_argument(
        "--native-hub",
        dest="python_hub",
        action="store_false",
        help="Opt in to the native Blood hub daemon instead of the default Python hub.",
    )
    p_start.set_defaults(autopilot_func=cmd_autopilot_start)

    p_stop = auto_sub.add_parser(
        "stop",
        help="Gracefully stop a running AutopilotDaemonSupervisor (or unenroll from shared hub).",
    )
    p_stop.add_argument("--repo", "--repo-root", dest="repo", default=None, help="Target repository directory.")
    p_stop.add_argument("--json", action="store_true", default=False, help="Emit JSON output.")
    p_stop.add_argument("--timeout", type=float, default=5.0, help="Graceful stop wait timeout in seconds.")
    p_stop.add_argument(
        "--stop-hub",
        "--all",
        dest="stop_hub",
        action="store_true",
        default=False,
        help="Shut down the shared multi-repo hub immediately even if other repos remain enrolled.",
    )
    p_stop.set_defaults(autopilot_func=cmd_autopilot_stop)

    p_status = auto_sub.add_parser(
        "status",
        help="Inspect AutopilotDaemonSupervisor PID lock and atomic heartbeat status.",
    )
    p_status.add_argument("--repo", "--repo-root", dest="repo", default=None, help="Target repository directory.")
    p_status.add_argument("--json", action="store_true", default=False, help="Emit JSON output.")
    p_status.add_argument(
        "--all-repos",
        action="store_true",
        default=False,
        help="Include full list of repositories enrolled in the shared multi-repo hub.",
    )
    p_status.add_argument(
        "--shifts-dir",
        default=None,
        help="Override shifts directory path for heartbeat/orphan subsystems.",
    )
    p_status.set_defaults(autopilot_func=cmd_autopilot_status)

    p_hub = auto_sub.add_parser(
        "hub-run",
        help=argparse.SUPPRESS,
    )
    p_hub.add_argument("--hub-state", default=None, help="Override hub state JSON path.")
    p_hub.add_argument("--interval", type=float, default=5.0, help="Hub poll interval in seconds.")
    p_hub.add_argument("--max-cycles", type=int, default=None, help="Optional maximum hub loop cycles.")
    p_hub.add_argument("--json", action="store_true", default=False, help="Emit JSON output.")
    p_hub.set_defaults(autopilot_func=cmd_autopilot_hub_run)

    p_tick = auto_sub.add_parser(
        "tick",
        help="Execute one coordinated pass across all 6 autopilot subsystems.",
    )
    p_tick.add_argument("--repo", default=None, help="Target repository directory.")
    p_tick.add_argument("--dry-run", action="store_true", default=False, help="Run without mutating external state.")
    p_tick.add_argument("--json", action="store_true", default=False, help="Emit JSON output.")
    p_tick.add_argument("--interval", type=float, default=5.0, help="Base interval used for backoff computation.")
    p_tick.add_argument(
        "--preset",
        choices=("watchdog", "safe", "full"),
        default=None,
        help="Subsystem preset: watchdog, safe, or full.",
    )
    p_tick.add_argument(
        "--subsystems",
        default=None,
        help="Comma-separated subset of subsystems to run (e.g. heartbeat).",
    )
    p_tick.add_argument(
        "--force-merge-train",
        action="store_true",
        default=False,
        help="Override automatic @cos yielding in merge_train_v2.",
    )
    p_tick.add_argument(
        "--shifts-dir",
        default=None,
        help="Override shifts directory path for heartbeat/orphan subsystems.",
    )
    p_tick.set_defaults(autopilot_func=cmd_autopilot_tick)

    p_mt = auto_sub.add_parser(
        "merge-train",
        help="Run deterministic <5s Merge-Train v2 daemon (--once or --daemon).",
    )
    mode_grp = p_mt.add_mutually_exclusive_group()
    mode_grp.add_argument("--once", action="store_true", default=True, help="Run a single cycle (default).")
    mode_grp.add_argument("--daemon", action="store_true", default=False, help="Run continuously.")
    p_mt.add_argument("--interval", type=float, default=5.0, help="Polling interval in seconds (default: 5).")
    p_mt.add_argument("--max-cycles", type=int, default=None, help="Optional max cycles in --daemon mode.")
    p_mt.add_argument("--dry-run", action="store_true", default=False, help="Inspect without mutating GitHub/git.")
    p_mt.add_argument(
        "--force-merge-train",
        action="store_true",
        default=False,
        help="Override automatic @cos yielding when an active Chief-of-Staff is present.",
    )
    p_mt.add_argument("--repo", default=None, help="Target repository directory.")
    p_mt.add_argument("--json", action="store_true", default=False, help="Emit JSON output.")
    p_mt.set_defaults(autopilot_func=cmd_autopilot_merge_train)

    p_rel = auto_sub.add_parser(
        "release-cut",
        help="Cut an isolated release/vX.Y.Z worktree & branch without freezing main.",
    )
    p_rel.add_argument("--version", required=True, help="Semantic release version (e.g. v3.9.0).")
    p_rel.add_argument("--dry-run", action="store_true", default=False, help="Print planned release steps only.")
    p_rel.add_argument("--no-push", action="store_true", default=False, help="Skip pushing branch/tag to origin.")
    p_rel.add_argument("--backport-pr", action="store_true", default=False, help="Open backport PR to main.")
    p_rel.add_argument("--worktree-base", default=None, help="Directory for isolated release worktrees.")
    p_rel.add_argument("--repo", default=None, help="Target repository directory.")
    p_rel.add_argument("--json", action="store_true", default=False, help="Emit JSON output.")
    p_rel.set_defaults(autopilot_func=cmd_autopilot_release_cut)

    p_chaos = auto_sub.add_parser(
        "chaos",
        help="Run or dry-run the Axis D live bus chaos fault-injection suite.",
    )
    p_chaos.add_argument("--dry-run", action="store_true", default=False, help="Preview chaos scenarios without running.")
    p_chaos.add_argument("--json", action="store_true", default=False, help="Emit JSON output.")
    p_chaos.add_argument("--repo", default=None, help="Target repository directory.")
    p_chaos.set_defaults(autopilot_func=cmd_autopilot_chaos)

    p_auto.set_defaults(func=cmd_autopilot)
    return p_auto


COMMAND_SPEC = CommandSpec(
    name="autopilot",
    help="Deterministic merge-train daemon and never-freeze branch-cut releases.",
    register_parser=register_parser,
    handler=cmd_autopilot,
    group="autopilot",
)
