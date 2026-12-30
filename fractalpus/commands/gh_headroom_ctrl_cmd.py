"""Drop-in CLI command cell: ``fractalpus gh-headroom-ctrl``.

Self-registers via ``COMMAND_SPEC`` without touching ``scripts/fractalpus_cli.py``.
"""

from __future__ import annotations

import argparse
import json
import sys

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.live_headroom_controller import LiveHeadroomController


def register_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "gh-headroom-ctrl",
        help="Sample live host telemetry and run the AIMD seat headroom controller.",
    )
    parser.add_argument(
        "--current-window",
        type=int,
        default=1,
        help="Current active seat window (default: 1).",
    )
    parser.add_argument(
        "--retry-after",
        type=float,
        default=None,
        help="Optional HTTP 429 Retry-After duration in seconds.",
    )
    parser.add_argument(
        "--http-429-count",
        type=int,
        default=0,
        help="Recent HTTP 429 rate-limit count (default: 0).",
    )
    parser.add_argument(
        "--prefer-gpu",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Preserve explicit GPU preference (default: True).",
    )
    parser.add_argument(
        "--gpu-device",
        type=int,
        default=None,
        help="Optional GPU device index.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON decision receipt.",
    )
    parser.set_defaults(func=cmd_gh_headroom_ctrl)
    return parser


def cmd_gh_headroom_ctrl(args: argparse.Namespace) -> int:
    try:
        ctrl = LiveHeadroomController(
            initial_window=int(args.current_window),
            prefer_gpu=bool(args.prefer_gpu),
            gpu_device_index=args.gpu_device,
        )
        decision = ctrl.evaluate(
            current_window=int(args.current_window),
            http_429_count=int(args.http_429_count),
            retry_after_seconds=args.retry_after,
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
    name="gh-headroom-ctrl",
    help="Sample live host telemetry and run the AIMD seat headroom controller.",
    register_parser=register_parser,
    handler=cmd_gh_headroom_ctrl,
    group="ghost-hands",
)
