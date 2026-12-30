"""Cellular CLI command: ``fractalpus gh-real-images``."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.real_seat_image_builder import (
    SEAT_IMAGE_SPECS,
    audit_dockerfiles,
    build_seat_images,
    health_gate_all,
)


def _build_parser(prog: str = "fractalpus gh-real-images") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description="Audit, build, and health-gate real isolated Docker creative studio images.",
    )
    parser.add_argument(
        "--audit",
        action="store_true",
        help="Run static anti-Tkinter and binary audit on creative studio Dockerfiles.",
    )
    parser.add_argument(
        "--build",
        action="store_true",
        help="Audit and build real creative studio Docker images.",
    )
    parser.add_argument(
        "--health-gate",
        action="store_true",
        help="Run health gate (static audit, GPU probe, and optional live container probe).",
    )
    parser.add_argument(
        "--seat",
        choices=(*SEAT_IMAGE_SPECS.keys(), "all"),
        default="all",
        help="Target creative studio seat (default: all).",
    )
    parser.add_argument(
        "--seats-dir",
        default=None,
        help="Optional override path to docker/ghost_seats directory.",
    )
    parser.add_argument(
        "--live-docker",
        action="store_true",
        help="Execute live container probe during --health-gate.",
    )
    gpu_group = parser.add_mutually_exclusive_group()
    gpu_group.add_argument(
        "--prefer-gpu",
        action="store_true",
        dest="prefer_gpu",
        default=True,
        help="Request GPU passthrough probe when available (default).",
    )
    gpu_group.add_argument(
        "--no-gpu",
        action="store_false",
        dest="prefer_gpu",
        help="Explicitly disable GPU passthrough probe.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON output.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args_list: Sequence[str] = list(sys.argv[1:] if argv is None else argv)
    try:
        args = parser.parse_args(args_list)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 0

    if not args.audit and not args.build and not args.health_gate:
        print("Error: specify at least one of --audit, --build, or --health-gate.", file=sys.stderr)
        return 2

    seats_dir = Path(args.seats_dir) if args.seats_dir else None

    if args.build:
        report = build_seat_images(seat=args.seat, seats_dir=seats_dir)
    elif args.health_gate:
        report = health_gate_all(
            seat=args.seat,
            seats_dir=seats_dir,
            prefer_gpu=bool(args.prefer_gpu),
            live_docker=bool(args.live_docker),
        )
    else:
        report = audit_dockerfiles(seats_dir=seats_dir, seat=args.seat)

    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        print(f"OK                   : {report['ok']}")
        print(f"Verification level   : {report['verification_level']}")
        violations = report.get("violations", [])
        if violations:
            print(f"Violations           : {len(violations)}")
            for item in violations:
                print(f"  - {item}")
    return 0 if report.get("ok", False) else 1


def _dispatch_gh_real_images(forwarded: list[str]) -> int:
    return main(forwarded)


def cmd_gh_real_images(args: argparse.Namespace) -> int:
    return _dispatch_gh_real_images(list(getattr(args, "gh_real_images_args", []) or []))


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "gh-real-images",
        add_help=False,
        help="Audit, build, and health-gate real isolated Docker creative studio images.",
    )
    p.add_argument("gh_real_images_args", nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_gh_real_images)
    return p


COMMAND_SPEC = CommandSpec(
    name="gh-real-images",
    help="Audit, build, and health-gate real isolated Docker creative studio images.",
    register_parser=register_parser,
    handler=cmd_gh_real_images,
    passthrough=True,
    dispatch=_dispatch_gh_real_images,
    group="ghost-hands",
)


if __name__ == "__main__":
    raise SystemExit(main())
