"""Cellular CLI command: ``fractalpus gh-docker-seats``."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.crucibles.docker_creative_seat_provisioner import (
    CREATIVE_SEAT_TYPES,
    build_creative_seat_spec,
    preflight_creative_seats,
)
from fractalpus.ghost_hands.input_purity_gate import (
    INPUT_PURITY_EXIT_CODE,
    InputPurityViolation,
)
from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError


def _build_parser(prog: str = "fractalpus gh-docker-seats") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description="Preflight and build isolated Docker launch specs for creative seats.",
    )
    parser.add_argument(
        "--preflight",
        action="store_true",
        help="Run Docker, template, GPU, and dynamic headroom preflight gate.",
    )
    parser.add_argument(
        "--spec",
        choices=CREATIVE_SEAT_TYPES,
        default=None,
        help="Build an isolated Docker launch spec for the specified creative seat type.",
    )
    parser.add_argument(
        "--output-dir",
        default=None,
        help="Validated output mount path (inside .ops/captures/ or outside any git repo).",
    )
    parser.add_argument(
        "--display",
        type=int,
        default=99,
        help="Virtual X11 display number (must be >= 2, default: 99).",
    )
    parser.add_argument(
        "--live-probe",
        action="store_true",
        help="Run read-only container probe when Docker daemon and base image are ready.",
    )
    gpu_group = parser.add_mutually_exclusive_group()
    gpu_group.add_argument(
        "--prefer-gpu",
        action="store_true",
        dest="prefer_gpu",
        default=True,
        help="Request GPU passthrough when available (default).",
    )
    gpu_group.add_argument(
        "--no-gpu",
        action="store_false",
        dest="prefer_gpu",
        help="Explicitly disable GPU passthrough.",
    )
    parser.add_argument(
        "--extra-arg",
        action="append",
        dest="extra_args",
        default=[],
        help="Optional extra Docker argument (repeatable; scanned by Canon Law 1).",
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

    if not args.preflight and args.spec is None:
        print("Error: specify --preflight or --spec <seat_type>.", file=sys.stderr)
        return 2

    if args.display < 2:
        print(
            f"Error: --display must be >= 2 to preserve Desktop-1 isolation (got {args.display}).",
            file=sys.stderr,
        )
        return 2

    if args.spec is not None:
        if not args.output_dir:
            print("Error: --output-dir is required when using --spec.", file=sys.stderr)
            return 2
        try:
            spec = build_creative_seat_spec(
                args.spec,
                output_dir=args.output_dir,
                display_num=int(args.display),
                prefer_gpu=bool(args.prefer_gpu),
                extra_args=args.extra_args,
            )
        except InputPurityViolation as exc:
            if args.json:
                print(
                    json.dumps(
                        {
                            "ok": False,
                            "error": str(exc),
                            "error_type": "InputPurityViolation",
                            "exit_code": INPUT_PURITY_EXIT_CODE,
                            "violations": list(exc.verdict.violations),
                        },
                        indent=2,
                    )
                )
            else:
                print(f"Error (exit {INPUT_PURITY_EXIT_CODE}): {exc}", file=sys.stderr)
            return INPUT_PURITY_EXIT_CODE
        except (PrivatePathViolationError, ValueError) as exc:
            if args.json:
                print(
                    json.dumps(
                        {
                            "ok": False,
                            "error": str(exc),
                            "error_type": type(exc).__name__,
                            "exit_code": 2,
                        },
                        indent=2,
                    )
                )
            else:
                print(f"Error: {exc}", file=sys.stderr)
            return 2

        if args.json:
            print(json.dumps(spec, indent=2, default=str))
        else:
            print(f"Seat type            : {spec['seat_type']}")
            print(f"Image tag            : {spec['image_tag']}")
            print(f"Display              : {spec['display']}")
            print(f"CUDA status          : {spec['cuda_status']}")
            print(f"Desktop-1 interfere  : {spec['desktop1_interference']}")
            print(f"Command              : {' '.join(spec['docker_cmd'])}")
        return 0

    report = preflight_creative_seats(
        prefer_gpu=bool(args.prefer_gpu),
        live_probe=bool(args.live_probe),
    )
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        print(f"Preflight OK         : {report['ok']}")
        print(f"Verification level   : {report['verification_level']}")
        print(f"Docker available     : {report['docker_available']}")
        print(f"Templates OK         : {report['templates_ok']}")
        print(f"CUDA status          : {report['gpu']['cuda_status']}")
        print(f"Recommended seats    : {report['dynamic_capacity']['recommended_seats']}")
    return 0 if report.get("ok", False) else 1


def _dispatch_gh_docker_seats(forwarded: list[str]) -> int:
    return main(forwarded)


def cmd_gh_docker_seats(args: argparse.Namespace) -> int:
    return _dispatch_gh_docker_seats(list(getattr(args, "gh_docker_seats_args", []) or []))


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "gh-docker-seats",
        add_help=False,
        help="Preflight and build isolated Docker launch specs for creative seats.",
    )
    p.add_argument("gh_docker_seats_args", nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_gh_docker_seats)
    return p


COMMAND_SPEC = CommandSpec(
    name="gh-docker-seats",
    help="Preflight and build isolated Docker launch specs for creative seats.",
    register_parser=register_parser,
    handler=cmd_gh_docker_seats,
    passthrough=True,
    dispatch=_dispatch_gh_docker_seats,
    group="ghost-hands",
)


if __name__ == "__main__":
    raise SystemExit(main())
