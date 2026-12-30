"""Drop-in CLI command cell: ``fractalpus gh-fleet-sched``.

Self-registers via ``COMMAND_SPEC`` without touching ``scripts/fractalpus_cli.py``.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.live_fleet_scheduler import (
    SEAT_KINDS,
    CanonLawViolationError,
    HeadroomExhaustedError,
    LeaseCollisionError,
    LiveFleetScheduler,
    MutationContract,
    SeatRequest,
)


def _add_common_flags(parser: argparse.ArgumentParser, *, suppress_defaults: bool = False) -> None:
    if suppress_defaults:
        parser.add_argument(
            "--state-file",
            default=argparse.SUPPRESS,
            help="Path to the fleet scheduler state JSON file.",
        )
        parser.add_argument(
            "--json",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Emit machine-readable JSON output.",
        )
    else:
        parser.add_argument(
            "--state-file",
            default=None,
            help="Path to the fleet scheduler state JSON file.",
        )
        parser.add_argument(
            "--json",
            action="store_true",
            default=False,
            help="Emit machine-readable JSON output.",
        )


def register_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "gh-fleet-sched",
        help="Plan, admit, release, and inspect Ghost Hands live fleet seats.",
    )
    _add_common_flags(parser, suppress_defaults=False)

    actions = parser.add_subparsers(dest="fleet_action", required=True)

    plan_parser = actions.add_parser(
        "plan",
        help="Plan admissible seat capacity for a workload kind.",
    )
    _add_common_flags(plan_parser, suppress_defaults=True)
    plan_parser.add_argument(
        "--seat-kind",
        choices=SEAT_KINDS,
        default="chrome_profile",
        help="Seat kind to plan (default: chrome_profile).",
    )
    plan_parser.add_argument(
        "--requested-seats",
        type=int,
        default=1,
        help="Requested number of seats (default: 1).",
    )
    plan_parser.add_argument(
        "--retry-after",
        type=float,
        default=None,
        help="Optional HTTP 429 Retry-After duration in seconds.",
    )
    plan_parser.add_argument(
        "--api-429-count",
        type=int,
        default=0,
        help="Recent API 429 rate-limit count (default: 0).",
    )
    plan_parser.set_defaults(func=cmd_gh_fleet_sched)

    admit_parser = actions.add_parser(
        "admit",
        help="Admit and lease a new Ghost Hands live fleet seat.",
    )
    _add_common_flags(admit_parser, suppress_defaults=True)
    admit_parser.add_argument(
        "--seat-id",
        required=True,
        help="Unique identifier for the seat.",
    )
    admit_parser.add_argument(
        "--seat-kind",
        choices=SEAT_KINDS,
        required=True,
        help="Seat kind to admit.",
    )
    admit_parser.add_argument(
        "--session-id",
        default="cli-session",
        help="Owning session identifier (default: cli-session).",
    )
    admit_parser.add_argument(
        "--desktop-handle",
        default=None,
        help="Optional desktop handle lease.",
    )
    admit_parser.add_argument(
        "--hdesk-name",
        default=None,
        help="Optional Windows HDESK name lease.",
    )
    admit_parser.add_argument(
        "--container-id",
        default=None,
        help="Optional container identifier lease.",
    )
    admit_parser.add_argument(
        "--profile-dir",
        default=None,
        help="Optional browser profile directory lease.",
    )
    admit_parser.add_argument(
        "--hwnd",
        action="append",
        type=int,
        default=[],
        help="Window handle lease (may be repeated).",
    )
    admit_parser.add_argument(
        "--mutation-mode",
        default="os_hardware_input",
        help="Mutation contract mode (default: os_hardware_input).",
    )
    admit_parser.add_argument(
        "--command-arg",
        action="append",
        default=[],
        help="Command argument for Canon Law 1 validation (may be repeated).",
    )
    admit_parser.add_argument(
        "--driver-flag",
        action="append",
        default=[],
        help="Driver flag for Canon Law 1 validation (may be repeated).",
    )
    admit_parser.set_defaults(func=cmd_gh_fleet_sched)

    release_parser = actions.add_parser(
        "release",
        help="Release an active Ghost Hands fleet seat lease.",
    )
    _add_common_flags(release_parser, suppress_defaults=True)
    release_parser.add_argument(
        "--seat-id",
        required=True,
        help="Seat identifier to release.",
    )
    release_parser.set_defaults(func=cmd_gh_fleet_sched)

    status_parser = actions.add_parser(
        "status",
        help="Inspect Ghost Hands live fleet scheduler status.",
    )
    _add_common_flags(status_parser, suppress_defaults=True)
    status_parser.set_defaults(func=cmd_gh_fleet_sched)

    parser.set_defaults(func=cmd_gh_fleet_sched)
    return parser


def _emit_error(exc: Exception, *, as_json: bool) -> int:
    if as_json:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": str(exc),
                    "error_type": type(exc).__name__,
                },
                indent=2,
            )
        )
    else:
        print(f"error ({type(exc).__name__}): {exc}", file=sys.stderr)
    return 1


def _emit_result(payload: dict[str, Any], *, as_json: bool) -> int:
    if as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(json.dumps(payload, indent=2))
    return 0


def cmd_gh_fleet_sched(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    state_file = getattr(args, "state_file", None)
    action = getattr(args, "fleet_action", None)

    try:
        scheduler = LiveFleetScheduler(state_file=state_file)
        if action == "plan":
            result = scheduler.plan(
                seat_kind=args.seat_kind,
                requested_seats=int(args.requested_seats),
                retry_after_seconds=args.retry_after,
                api_429_count=int(args.api_429_count),
            )
        elif action == "admit":
            contract = MutationContract(
                mutation_mode=args.mutation_mode,
                command_argv=tuple(args.command_arg or ()),
                driver_flags=tuple(args.driver_flag or ()),
            )
            request = SeatRequest(
                seat_id=args.seat_id,
                seat_kind=args.seat_kind,
                session_id=args.session_id,
                desktop_handle=args.desktop_handle,
                hdesk_name=args.hdesk_name,
                container_id=args.container_id,
                profile_dir=args.profile_dir,
                hwnd_leases=tuple(args.hwnd or ()),
                mutation_contract=contract,
            )
            result = scheduler.admit(request)
        elif action == "release":
            result = scheduler.release(args.seat_id)
        elif action == "status":
            result = scheduler.status()
        else:
            raise ValueError(f"Unknown fleet action: {action!r}")
    except (
        LeaseCollisionError,
        CanonLawViolationError,
        HeadroomExhaustedError,
        KeyError,
        ValueError,
    ) as exc:
        return _emit_error(exc, as_json=as_json)

    return _emit_result(result, as_json=as_json)


COMMAND_SPEC = CommandSpec(
    name="gh-fleet-sched",
    help="Plan, admit, release, and inspect Ghost Hands live fleet seats.",
    register_parser=register_parser,
    handler=cmd_gh_fleet_sched,
    group="ghost-hands",
)
