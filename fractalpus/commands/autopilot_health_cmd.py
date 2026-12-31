"""Drop-in CLI command cell for ``fractalpus autopilot-health``."""

from __future__ import annotations

import argparse
import json
from typing import Any

from fractalpus.commands import CommandSpec

DEFAULT_BUDGET_MS = 500.0
DEFAULT_STALE_THRESHOLD_MS = 60_000.0


def register_parser(subparsers: Any) -> Any:
    parser = subparsers.add_parser(
        "autopilot-health",
        help="Inspect autopilot tick latency, stale-restart deltas, and circuit breakers",
    )
    parser.add_argument(
        "--repo",
        default=".",
        help="Repository root directory (default: current directory)",
    )
    parser.add_argument(
        "--status-file",
        default=None,
        help="Optional explicit path to autopilot_daemon.json",
    )
    parser.add_argument(
        "--budget-ms",
        type=float,
        default=DEFAULT_BUDGET_MS,
        help=f"Per-tick latency budget in milliseconds (default: {DEFAULT_BUDGET_MS:.0f})",
    )
    parser.add_argument(
        "--stale-threshold-ms",
        type=float,
        default=DEFAULT_STALE_THRESHOLD_MS,
        help=(
            "Threshold above which a tick latency is classified as stale_post_restart "
            f"(default: {DEFAULT_STALE_THRESHOLD_MS:.0f})"
        ),
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit structured JSON telemetry",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit non-zero when status is degraded, tripped, or stale",
    )
    parser.set_defaults(func=cmd_autopilot_health)
    return parser


def cmd_autopilot_health(args: argparse.Namespace) -> int:
    from fractalpus.autopilot.tick_latency_guard import (
        format_health_report_text,
        inspect_autopilot_health,
    )

    report = inspect_autopilot_health(
        repo_dir=args.repo,
        status_path=args.status_file,
        stale_threshold_ms=args.stale_threshold_ms,
        budget_ms=args.budget_ms,
    )
    if args.as_json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(format_health_report_text(report))

    if args.strict and report.get("status") != "healthy":
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="autopilot-health")
    subparsers = parser.add_subparsers(dest="_cmd")
    cmd_parser = register_parser(subparsers)
    args = cmd_parser.parse_args(argv)
    return cmd_autopilot_health(args)


COMMAND_SPEC = CommandSpec(
    name="autopilot-health",
    help="Inspect autopilot tick latency, stale-restart deltas, and circuit breakers",
    register_parser=register_parser,
    handler=cmd_autopilot_health,
    group="autopilot",
)


if __name__ == "__main__":
    raise SystemExit(main())
