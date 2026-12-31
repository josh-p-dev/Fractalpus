"""Self-registering CLI cell: ``fractalpus supervisor-daemon`` and ``fractalpus ci-triage``."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from fractalpus.commands import CommandSpec, register_command


def _resolve_repo_root(repo_root: Path | None = None) -> Path:
    origin = (repo_root or Path.cwd()).resolve()
    for candidate in (origin, *origin.parents):
        if (candidate / ".ops").exists() or (candidate / ".git").exists():
            return candidate
    return origin


def _default_shifts_dir(repo_root: Path | None = None) -> Path:
    env_root = os.environ.get("FRACTALPUS_OPS_ROOT", "").strip()
    if env_root:
        return Path(env_root).expanduser() / "shifts"
    return _resolve_repo_root(repo_root) / ".ops" / "shifts"


def register_supervisor_daemon_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "supervisor-daemon",
        help="Run the 120s/240s Heartbeat Supervisor Daemon & Dynamic RAM/429 Governor.",
    )
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="Run a single supervisor sweep and exit.")
    mode.add_argument("--daemon", action="store_true", help="Run continuously in daemon mode.")
    p.add_argument("--interval", type=int, default=15, help="Polling interval in seconds (default: 15).")
    p.add_argument("--nudge-sec", type=int, default=120, help="Silence seconds before auto-nudge (default: 120).")
    p.add_argument("--rescue-sec", type=int, default=240, help="Silence seconds before rescue+retire (default: 240).")
    p.add_argument(
        "--shifts-dir",
        type=str,
        default=None,
        help="Directory containing active shift cards (defaults to $FRACTALPUS_OPS_ROOT/shifts or <repo_root>/.ops/shifts).",
    )
    p.add_argument("--dry-run", action="store_true", help="Evaluate without mutating state or invoking bus commands.")
    p.add_argument("--json", action="store_true", help="Emit JSON output.")
    p.set_defaults(func=cmd_supervisor_daemon)
    return p


def cmd_supervisor_daemon(args: argparse.Namespace) -> int:
    from fractalpus.autopilot.heartbeat_supervisor import HeartbeatSupervisorDaemon

    repo_root = _resolve_repo_root()
    shifts_dir = Path(args.shifts_dir) if args.shifts_dir else _default_shifts_dir(repo_root)
    daemon = HeartbeatSupervisorDaemon(
        repo_root=repo_root,
        shifts_dir=shifts_dir,
        interval=args.interval,
        nudge_sec=args.nudge_sec,
        rescue_sec=args.rescue_sec,
        dry_run=bool(args.dry_run),
    )
    if args.daemon:
        daemon.run_daemon()
        return 0
    result = daemon.run_once()
    if getattr(args, "json", False):
        print(json.dumps(result, indent=2))
    else:
        print(
            f"[supervisor-daemon] scanned={result['scanned_cards']} "
            f"actions={len(result['actions'])} "
            f"free_ram_gb={result['governor']['free_ram_gb']} "
            f"can_spawn={result['governor']['can_spawn']}"
        )
    return 0


def register_ci_triage_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "ci-triage",
        help="Run Auto-CI-Triage Sniper v2 to classify failing PR checks and dispatch 1-hop snipers.",
    )
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="Run a single triage sweep and exit.")
    mode.add_argument("--daemon", action="store_true", help="Run continuously in daemon mode.")
    p.add_argument("--interval", type=int, default=30, help="Polling interval in seconds (default: 30).")
    p.add_argument("--dry-run", action="store_true", help="Evaluate without dispatching snipers or writing state.")
    p.add_argument("--json", action="store_true", help="Emit JSON output.")
    p.set_defaults(func=cmd_ci_triage)
    return p


def cmd_ci_triage(args: argparse.Namespace) -> int:
    from fractalpus.autopilot.ci_triage_v2 import CITriageSniperV2

    sniper = CITriageSniperV2(
        interval=args.interval,
        dry_run=bool(args.dry_run),
    )
    if args.daemon:
        sniper.run_daemon()
        return 0
    result = sniper.run_once()
    if getattr(args, "json", False):
        print(json.dumps(result, indent=2))
    else:
        print(
            f"[ci-triage] scanned_prs={result['scanned_prs']} "
            f"dispatched={len(result['actions'])} dry_run={result['dry_run']}"
        )
    return 0


register_command(
    CommandSpec(
        name="ci-triage",
        help="Run Auto-CI-Triage Sniper v2 for failing PR checks.",
        register_parser=register_ci_triage_parser,
        handler=cmd_ci_triage,
        group="autopilot",
    )
)

COMMAND_SPEC = CommandSpec(
    name="supervisor-daemon",
    help="Run the 120s/240s Heartbeat Supervisor Daemon & Dynamic RAM/429 Governor.",
    register_parser=register_supervisor_daemon_parser,
    handler=cmd_supervisor_daemon,
    group="autopilot",
)
