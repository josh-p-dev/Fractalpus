"""Drop-in CLI command cell: ``fractalpus gh-autoscale``.

Self-registers via ``COMMAND_SPEC`` without touching ``scripts/fractalpus_cli.py``.
"""

from __future__ import annotations

import argparse
import json
import sys

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.seat_autoscaler import SEAT_PROFILES, SeatAutoScaler


def register_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "gh-autoscale",
        help="Evaluate live host headroom and recommend Ghost Hands seat concurrency.",
    )
    parser.add_argument(
        "--seat-profile",
        choices=tuple(SEAT_PROFILES.keys()),
        default="browser",
        help="Workload seat profile (default: browser).",
    )
    parser.add_argument(
        "--current-seats",
        type=int,
        default=1,
        help="Current active seat count (default: 1).",
    )
    parser.add_argument(
        "--retry-after",
        type=float,
        default=None,
        help="Optional HTTP 429 Retry-After duration in seconds.",
    )
    parser.add_argument(
        "--api-429-count",
        type=int,
        default=0,
        help="Recent API 429 rate-limit count (default: 0).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    parser.set_defaults(func=cmd_gh_autoscale)
    return parser


def cmd_gh_autoscale(args: argparse.Namespace) -> int:
    scaler = SeatAutoScaler()
    try:
        decision = scaler.evaluate(
            seat_profile=args.seat_profile,
            current_seats=int(args.current_seats),
            retry_after_seconds=args.retry_after,
            api_429_count=int(args.api_429_count),
        )
    except ValueError as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(decision.to_dict(), indent=2))
    else:
        print(decision.format_summary())
    return 0


COMMAND_SPEC = CommandSpec(
    name="gh-autoscale",
    help="Evaluate live host headroom and recommend Ghost Hands seat concurrency.",
    register_parser=register_parser,
    handler=cmd_gh_autoscale,
    group="ghost-hands",
)
