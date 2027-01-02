"""Self-registering CLI cell for ``fractalpus swarm-summary``."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.bus.status import build_swarm_summary
from fractalpus.commands import CommandSpec

_HELP = "Show a plain-English live fleet health summary card for tracked shift lanes"


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    """Register the ``swarm-summary`` subcommand parser."""
    parser = subparsers.add_parser("swarm-summary", help=_HELP, description=_HELP)
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON fleet health summary.",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="Optional repository root override for reading local shift cards.",
    )
    parser.add_argument(
        "--shifts-dir",
        type=Path,
        default=None,
        help="Optional shifts directory override for reading local shift cards.",
    )
    parser.set_defaults(func=cmd_swarm_summary)
    return parser


def _format_plain_summary(summary: dict[str, Any]) -> str:
    """Render a crisp, glanceable plain-English fleet health card."""
    active = int(summary.get("active", 0))
    completed = int(summary.get("completed", 0))
    blocked = int(summary.get("blocked", 0))
    retired = int(summary.get("retired", 0))
    unresolved = int(summary.get("unresolved", 0))
    parse_errors = int(summary.get("parse_errors", 0))
    by_level = summary.get("by_level") or {}
    if by_level:
        breakdown = ", ".join(f"{lvl}: {cnt}" for lvl, cnt in sorted(by_level.items()))
        active_line = f"  Active lanes:    {active} ({breakdown})"
    else:
        active_line = f"  Active lanes:    {active}"

    lines = [
        "Swarm Health Summary",
        active_line,
        f"  Completed:       {completed}",
        f"  Blocked/stalled: {blocked}",
    ]
    if retired > 0:
        lines.append(f"  Retired:         {retired}")
    if unresolved > 0:
        lines.append(f"  Unresolved:      {unresolved}")
    if parse_errors > 0:
        lines.append(f"  Parse errors:    {parse_errors}")
    lines.append(f"  Next action:     {summary.get('next_action', '')}")
    return "\n".join(lines)


def cmd_swarm_summary(args: argparse.Namespace) -> int:
    """Print the plain-English or JSON live fleet health summary card."""
    summary = build_swarm_summary(
        repo_root=getattr(args, "repo_root", None),
        shifts_dir=getattr(args, "shifts_dir", None),
    )
    if getattr(args, "json", False):
        print(json.dumps(summary, indent=2, sort_keys=True))
    else:
        print(_format_plain_summary(summary))
    return 0


COMMAND_SPEC = CommandSpec(
    name="swarm-summary",
    help=_HELP,
    register_parser=register_parser,
    handler=cmd_swarm_summary,
    group="bus",
)
