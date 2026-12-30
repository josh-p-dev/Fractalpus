"""Self-registering CLI command cell for ``fractalpus autopilot-watchdog``.

Inspects autopilot daemon health, reclaims expired leases, and keeps the
autopilot daemon alive using ``fractalpus.autopilot.immortality``.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from fractalpus.commands import CommandSpec


def _resolve_repo_root(raw: str | None) -> Path:
    return Path(raw).resolve() if raw else Path.cwd().resolve()


def _cmd_check(args: argparse.Namespace) -> int:
    from fractalpus.autopilot.immortality import inspect_autopilot_health

    repo_root = _resolve_repo_root(args.repo_root)
    health = inspect_autopilot_health(repo_root, stale_threshold_sec=args.stale_sec)
    payload = health.to_dict() if hasattr(health, "to_dict") else dict(health)

    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        status_label = "HEALTHY" if health.healthy else "UNHEALTHY"
        print(f"autopilot-watchdog check: {status_label}")
        print(f"  repo_root: {repo_root}")
        print(f"  stale_threshold_sec: {args.stale_sec}")
        reason = payload.get("reason") or payload.get("status")
        if reason:
            print(f"  reason: {reason}")
        pid = payload.get("pid")
        if pid is not None:
            print(f"  pid: {pid}")
        expired = payload.get("expired_leases")
        if expired:
            print(f"  expired_leases: {len(expired)}")

    return 0 if health.healthy else 1


def _cmd_ensure(args: argparse.Namespace) -> int:
    from fractalpus.autopilot.immortality import ensure_autopilot_alive

    repo_root = _resolve_repo_root(args.repo_root)
    result = ensure_autopilot_alive(
        repo_root,
        evict_expired_leases=bool(args.evict_expired_leases),
        force_respawn=bool(args.force_respawn),
        dry_run=bool(args.dry_run),
    )

    if args.json:
        print(json.dumps(result, indent=2))
    else:
        ok = bool(result.get("ok"))
        action = result.get("action", "unknown")
        print(f"autopilot-watchdog ensure: {'OK' if ok else 'FAILED'} (action={action})")
        print(f"  repo_root: {repo_root}")
        evicted = result.get("evicted_leases")
        if evicted is not None:
            count = len(evicted) if isinstance(evicted, list) else evicted
            print(f"  evicted_leases: {count}")
        if result.get("reason"):
            print(f"  reason: {result['reason']}")
        if result.get("dry_run"):
            print("  dry_run: true")

    return 0 if result.get("ok") else 1


def _cmd_status(args: argparse.Namespace) -> int:
    from fractalpus.autopilot.fast_boot_watchdog import scan_boot_stalls
    from fractalpus.autopilot.immortality import AutopilotWatchdog

    repo_root = _resolve_repo_root(args.repo_root)
    watchdog = AutopilotWatchdog(repo_root)
    report = watchdog.status(limit=args.limit)
    boot_report = scan_boot_stalls(repo_root)
    report["fast_boot_watchdog"] = boot_report.to_dict() if hasattr(boot_report, "to_dict") else dict(boot_report)

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print("autopilot-watchdog status:")
        print(f"  repo_root: {repo_root}")
        health = report.get("health", {})
        if isinstance(health, dict):
            print(f"  healthy: {health.get('healthy')}")
            if health.get("pid") is not None:
                print(f"  pid: {health.get('pid')}")
            if health.get("reason"):
                print(f"  reason: {health.get('reason')}")
        state = report.get("watchdog_state", {})
        if isinstance(state, dict):
            print(f"  consecutive_failures: {state.get('consecutive_failures', 0)}")
        postmortems = report.get("recent_postmortems", report.get("postmortems", []))
        if isinstance(postmortems, list):
            print(f"  recent_postmortems: {len(postmortems)}")

    return 0


def cmd_autopilot_watchdog(args: argparse.Namespace) -> int:
    handler = getattr(args, "watchdog_func", None)
    if handler is not None:
        return int(handler(args))
    parser = getattr(args, "_watchdog_parser", None)
    if parser is not None:
        parser.print_usage()
    else:
        print("usage: fractalpus autopilot-watchdog {check,ensure,status} ...")
    return 2


def register_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "autopilot-watchdog",
        help="Inspect, reclaim expired leases, and keep the autopilot daemon alive.",
    )
    parser.set_defaults(func=cmd_autopilot_watchdog, _watchdog_parser=parser)
    sub = parser.add_subparsers(dest="watchdog_command")

    p_check = sub.add_parser("check", help="Inspect autopilot daemon health and lease status.")
    p_check.add_argument("--repo-root", default=None, help="Repository root path (defaults to cwd).")
    p_check.add_argument(
        "--stale-sec",
        type=float,
        default=180.0,
        help="Heartbeat staleness threshold in seconds (default: 180.0).",
    )
    p_check.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_check.set_defaults(watchdog_func=_cmd_check)

    p_ensure = sub.add_parser("ensure", help="Reclaim expired leases and keep the autopilot daemon alive.")
    p_ensure.add_argument("--repo-root", default=None, help="Repository root path (defaults to cwd).")
    p_ensure.add_argument(
        "--evict-expired-leases",
        action="store_true",
        default=True,
        help="Evict expired subsystem leases before health evaluation (default: enabled).",
    )
    p_ensure.add_argument(
        "--force-respawn",
        action="store_true",
        default=False,
        help="Force a daemon respawn even if currently healthy.",
    )
    p_ensure.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Report planned respawn actions without launching a process.",
    )
    p_ensure.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_ensure.set_defaults(watchdog_func=_cmd_ensure)

    p_status = sub.add_parser("status", help="Show watchdog state, health, and recent crash postmortems.")
    p_status.add_argument("--repo-root", default=None, help="Repository root path (defaults to cwd).")
    p_status.add_argument(
        "--limit",
        type=int,
        default=20,
        help="Maximum number of recent postmortem entries to return (default: 20).",
    )
    p_status.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_status.set_defaults(watchdog_func=_cmd_status)

    return parser


COMMAND_SPEC = CommandSpec(
    name="autopilot-watchdog",
    help="Inspect, reclaim expired leases, and keep the autopilot daemon alive.",
    register_parser=register_parser,
    handler=cmd_autopilot_watchdog,
    group="autopilot",
)
