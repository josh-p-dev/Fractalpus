"""Self-registering CLI command cell for ``fractalpus watchdog``.

Runs a single-pass, zero-polling stalled-worker classification scan over
``<ops_dir>/shifts/active/`` using
``fractalpus.autopilot.stalled_worker_watchdog``.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from fractalpus.autopilot.stalled_worker_watchdog import (
    DEFAULT_ORPHAN_SECONDS,
    DEFAULT_STALE_SECONDS,
    scan_stalled_workers,
)
from fractalpus.commands import CommandSpec


def _resolve_ops_dir(raw: str | None) -> Path:
    return Path(raw).resolve() if raw else (Path.cwd().resolve() / ".ops")


def cmd_watchdog(args: argparse.Namespace) -> int:
    ops_dir = _resolve_ops_dir(args.ops_dir)
    report = scan_stalled_workers(
        ops_dir,
        stale_seconds=float(args.stale_seconds),
        orphan_seconds=float(args.orphan_seconds),
        nudge=bool(args.nudge),
        dry_run=bool(args.dry_run),
    )

    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0

    counts = report["counts"]
    print(
        f"watchdog: {report['total_lanes']} lane(s) scanned in {report['elapsed_ms']}ms "
        f"(healthy={counts['healthy']}, ready_to_retire={counts['ready_to_retire']}, "
        f"nudge_required={counts['nudge_required']}, stale_orphan={counts['stale_orphan']})"
    )
    for lane in report["lanes"]:
        cid = lane["conversation_id"] or lane["card_file"] or "unknown"
        print(f"  - [{lane['classification']}] {cid} ({lane['reason']})")
    if report["nudges"]:
        print(f"  planned_nudges: {len(report['nudges'])} (dry_run={report['dry_run']})")
    elif report["nudges_skipped_dedup"]:
        print(f"  nudges_skipped_dedup: {report['nudges_skipped_dedup']}")
    return 0


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "watchdog",
        help="Single-pass stalled-worker lane classifier and idempotent nudge planner.",
    )
    parser.add_argument(
        "--ops-dir",
        default=None,
        help="Path to the .ops directory (defaults to <cwd>/.ops).",
    )
    parser.add_argument(
        "--stale-seconds",
        type=float,
        default=DEFAULT_STALE_SECONDS,
        help=f"Idle threshold for nudge_required in seconds (default: {DEFAULT_STALE_SECONDS}).",
    )
    parser.add_argument(
        "--orphan-seconds",
        type=float,
        default=DEFAULT_ORPHAN_SECONDS,
        help=f"Idle threshold for stale_orphan in seconds (default: {DEFAULT_ORPHAN_SECONDS}).",
    )
    parser.add_argument(
        "--nudge",
        action="store_true",
        default=False,
        help="Plan bounded, idempotent nudge actions for nudge_required lanes.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Emit structured JSON output.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Do not persist nudge deduplication state to disk.",
    )
    parser.set_defaults(func=cmd_watchdog)
    return parser


COMMAND_SPEC = CommandSpec(
    name="watchdog",
    help="Single-pass stalled-worker lane classifier and idempotent nudge planner.",
    register_parser=register_parser,
    handler=cmd_watchdog,
    group="autopilot",
)
