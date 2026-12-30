"""Drop-in CLI cell for ``fractalpus bus-resume`` (Issue #4895)."""

from __future__ import annotations

import argparse
import json
from typing import Any

from fractalpus.bus.restart_recovery import DEFAULT_STALE_SECONDS, run_bus_resume
from fractalpus.commands import CommandSpec


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "bus-resume",
        help="Fast (<5s) Antigravity restart auto-resume & orphaned shift recovery",
    )
    p.add_argument(
        "--parent",
        dest="parent_cid",
        default=None,
        help="Filter shifts belonging to parent L0 conversation ID",
    )
    p.add_argument(
        "--ops-dir",
        dest="ops_dir",
        default=None,
        help="Path to .ops directory (default: ./.ops)",
    )
    p.add_argument(
        "--brain-dir",
        dest="brain_dir",
        default=None,
        help="Path to Antigravity brain directory",
    )
    p.add_argument(
        "--stale-seconds",
        dest="stale_seconds",
        type=float,
        default=DEFAULT_STALE_SECONDS,
        help="Staleness threshold in seconds (default: 300)",
    )
    p.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="Plan recovery commands without executing them",
    )
    p.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit structured JSON report",
    )
    p.add_argument(
        "--auto-replace-zombies",
        dest="auto_replace_zombies",
        action="store_true",
        help="Retire zombie /swarm L3 shifts (--no-worktree-cleanup) and relaunch on same worktree",
    )
    p.set_defaults(func=cmd_bus_resume)
    return p


def cmd_bus_resume(args: Any) -> int:
    report = run_bus_resume(
        parent_cid=getattr(args, "parent_cid", None),
        ops_dir=getattr(args, "ops_dir", None),
        brain_dir=getattr(args, "brain_dir", None),
        stale_seconds=float(getattr(args, "stale_seconds", DEFAULT_STALE_SECONDS)),
        dry_run=bool(getattr(args, "dry_run", False)),
        auto_replace_zombies=bool(getattr(args, "auto_replace_zombies", False)),
    )
    if getattr(args, "as_json", False):
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(report.format_plain_english())
    return 0


COMMAND_SPEC = CommandSpec(
    name="bus-resume",
    help="Fast (<5s) Antigravity restart auto-resume & orphaned shift recovery",
    register_parser=register_parser,
    handler=cmd_bus_resume,
    group="bus",
)
