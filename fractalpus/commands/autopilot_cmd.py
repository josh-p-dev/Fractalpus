"""Cellular CLI command: ``fractalpus autopilot`` (merge-train v2 & never-freeze release-cut)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from fractalpus.autopilot.daemon_supervisor import AutopilotDaemonSupervisor
from fractalpus.autopilot.merge_train_v2 import (
    MergeTrainDaemonV2,
    NeverFreezeBranchCutRelease,
)
from fractalpus.commands import CommandSpec


def _resolve_repo(repo_arg: str | None) -> Path:
    return Path(repo_arg).expanduser().resolve() if repo_arg else Path.cwd().resolve()


def _parse_subsystems_arg(raw: str | None) -> list[str] | None:
    if raw is None:
        return None
    parts = [item.strip() for item in str(raw).split(",") if item.strip()]
    return parts


def cmd_autopilot_start(args: argparse.Namespace) -> int:
    repo_dir = _resolve_repo(args.repo)
    subsystems = _parse_subsystems_arg(getattr(args, "subsystems", None))
    shifts_dir = getattr(args, "shifts_dir", None)
    try:
        supervisor = AutopilotDaemonSupervisor(
            repo_dir=repo_dir,
            interval_seconds=float(args.interval),
            shifts_dir=shifts_dir,
            subsystems=subsystems,
        )
    except ValueError as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"[autopilot start] error: {exc}")
        return 2
    result = supervisor.start(
        background=bool(args.background),
        dry_run=bool(args.dry_run),
        max_ticks=args.max_ticks,
    )
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(
            f"[autopilot start] status={result.get('status')} pid={result.get('pid')} "
            f"already_running={result.get('already_running', False)}"
        )
    return 0 if result.get("ok", True) else 1


def cmd_autopilot_stop(args: argparse.Namespace) -> int:
    repo_dir = _resolve_repo(args.repo)
    supervisor = AutopilotDaemonSupervisor(repo_dir=repo_dir)
    result = supervisor.stop(timeout=float(args.timeout))
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(
            f"[autopilot stop] status={result.get('status')} "
            f"stopped_pid={result.get('stopped_pid')} was_running={result.get('was_running')}"
        )
    return 0 if result.get("ok", True) else 1


def cmd_autopilot_status(args: argparse.Namespace) -> int:
    repo_dir = _resolve_repo(args.repo)
    shifts_dir = getattr(args, "shifts_dir", None)
    supervisor = AutopilotDaemonSupervisor(repo_dir=repo_dir, shifts_dir=shifts_dir)
    result = supervisor.status()
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(
            f"[autopilot status] status={result.get('status')} pid={result.get('pid')} "
            f"alive={result.get('alive')} ticks={result.get('tick_count')}"
        )
    return 0


def cmd_autopilot_tick(args: argparse.Namespace) -> int:
    repo_dir = _resolve_repo(args.repo)
    subsystems = _parse_subsystems_arg(getattr(args, "subsystems", None))
    shifts_dir = getattr(args, "shifts_dir", None)
    try:
        supervisor = AutopilotDaemonSupervisor(
            repo_dir=repo_dir,
            interval_seconds=float(args.interval),
            shifts_dir=shifts_dir,
            subsystems=subsystems,
        )
    except ValueError as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"[autopilot tick] error: {exc}")
        return 2
    result = supervisor.tick(dry_run=bool(args.dry_run), force_all=True)
    if args.json:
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
    repo_dir = Path(args.repo).expanduser().resolve() if args.repo else Path.cwd().resolve()
    daemon = MergeTrainDaemonV2(
        repo_dir=repo_dir,
        dry_run=bool(args.dry_run),
        interval_seconds=float(args.interval),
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
        help="Start the unified AutopilotDaemonSupervisor (--foreground or --background).",
    )
    run_mode = p_start.add_mutually_exclusive_group()
    run_mode.add_argument(
        "--foreground",
        action="store_true",
        default=True,
        help="Run supervisor in the foreground (default).",
    )
    run_mode.add_argument(
        "--background",
        action="store_true",
        default=False,
        help="Spawn supervisor as a detached background daemon.",
    )
    p_start.add_argument("--repo", default=None, help="Target repository directory.")
    p_start.add_argument("--dry-run", action="store_true", default=False, help="Run without mutating external state.")
    p_start.add_argument("--json", action="store_true", default=False, help="Emit JSON output.")
    p_start.add_argument("--interval", type=float, default=5.0, help="Base tick interval in seconds (default: 5).")
    p_start.add_argument("--max-ticks", type=int, default=None, help="Optional maximum number of ticks.")
    p_start.add_argument(
        "--subsystems",
        default=None,
        help="Comma-separated subset of subsystems to run (e.g. heartbeat).",
    )
    p_start.add_argument(
        "--shifts-dir",
        default=None,
        help="Override shifts directory path for heartbeat/orphan subsystems.",
    )
    p_start.set_defaults(autopilot_func=cmd_autopilot_start)

    p_stop = auto_sub.add_parser(
        "stop",
        help="Gracefully stop a running AutopilotDaemonSupervisor.",
    )
    p_stop.add_argument("--repo", default=None, help="Target repository directory.")
    p_stop.add_argument("--json", action="store_true", default=False, help="Emit JSON output.")
    p_stop.add_argument("--timeout", type=float, default=5.0, help="Graceful stop wait timeout in seconds.")
    p_stop.set_defaults(autopilot_func=cmd_autopilot_stop)

    p_status = auto_sub.add_parser(
        "status",
        help="Inspect AutopilotDaemonSupervisor PID lock and atomic heartbeat status.",
    )
    p_status.add_argument("--repo", default=None, help="Target repository directory.")
    p_status.add_argument("--json", action="store_true", default=False, help="Emit JSON output.")
    p_status.add_argument(
        "--shifts-dir",
        default=None,
        help="Override shifts directory path for heartbeat/orphan subsystems.",
    )
    p_status.set_defaults(autopilot_func=cmd_autopilot_status)

    p_tick = auto_sub.add_parser(
        "tick",
        help="Execute one coordinated pass across all 6 autopilot subsystems.",
    )
    p_tick.add_argument("--repo", default=None, help="Target repository directory.")
    p_tick.add_argument("--dry-run", action="store_true", default=False, help="Run without mutating external state.")
    p_tick.add_argument("--json", action="store_true", default=False, help="Emit JSON output.")
    p_tick.add_argument("--interval", type=float, default=5.0, help="Base interval used for backoff computation.")
    p_tick.add_argument(
        "--subsystems",
        default=None,
        help="Comma-separated subset of subsystems to run (e.g. heartbeat).",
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
