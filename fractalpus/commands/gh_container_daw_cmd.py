"""Cellular CLI command: ``fractalpus gh-container-daw``."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.crucibles.container_daw_audio_runner import (
    AUDIO_QUALITY_GATE_EXIT_CODE,
    DEFAULT_DISPLAY,
    DEFAULT_DOCKER_IMAGE,
    DEFAULT_DURATION_S,
    DEFAULT_OUTPUT_DIR,
    INPUT_PURITY_EXIT_CODE,
    InputPurityViolationError,
    PrivatePathViolationError,
    build_daw_action_plan,
    run_container_daw_audio_harness,
)


def _build_parser(prog: str = "fractalpus gh-container-daw") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description="Canon Law 1 containerized DAW GUI audio crucible harness.",
    )
    parser.add_argument(
        "--plan",
        action="store_true",
        help="Build and print the Canon Law 1 action plan (does not execute).",
    )
    parser.add_argument(
        "--run",
        action="store_true",
        help="Execute the harness (default if neither --plan nor --run is specified).",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Run real Docker + Xvfb + XTest DAW GUI container.",
    )
    parser.add_argument(
        "--output-dir",
        default=str(DEFAULT_OUTPUT_DIR),
        help=f"Validated output directory (default: {DEFAULT_OUTPUT_DIR}).",
    )
    parser.add_argument(
        "--image",
        default=DEFAULT_DOCKER_IMAGE,
        help=f"Docker image tag (default: {DEFAULT_DOCKER_IMAGE}).",
    )
    parser.add_argument(
        "--duration-s",
        type=float,
        default=DEFAULT_DURATION_S,
        help=f"Score duration in seconds (default: {DEFAULT_DURATION_S}).",
    )
    parser.add_argument(
        "--display",
        type=int,
        default=DEFAULT_DISPLAY,
        help=f"Isolated X11 display index (must be >= 2, default: {DEFAULT_DISPLAY}).",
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
        code = int(exc.code) if isinstance(exc.code, int) else 2
        return code

    if args.display < 2:
        print(
            f"Error: --display must be >= 2 to preserve Desktop-1 isolation (got {args.display}).",
            file=sys.stderr,
        )
        return 2

    if args.duration_s <= 0:
        print(
            f"Error: --duration-s must be > 0 (got {args.duration_s}).",
            file=sys.stderr,
        )
        return 2

    if args.plan and not args.run:
        try:
            plan = build_daw_action_plan(duration_s=args.duration_s)
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(plan, indent=2, default=str))
        else:
            if isinstance(plan, dict):
                print(f"Plan duration (s)    : {args.duration_s}")
                for key, val in plan.items():
                    if isinstance(val, (list, dict)):
                        print(f"{key:<21}: {len(val)} item(s)")
                    else:
                        print(f"{key:<21}: {val}")
            else:
                print(plan)
        return 0

    try:
        receipt = run_container_daw_audio_harness(
            output_dir=args.output_dir,
            image=args.image,
            duration_s=args.duration_s,
            display=int(args.display),
            live=bool(args.live),
        )
    except InputPurityViolationError as exc:
        print(f"Input purity violation: {exc}", file=sys.stderr)
        return INPUT_PURITY_EXIT_CODE
    except PrivatePathViolationError as exc:
        print(f"Privacy rail violation: {exc}", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    passed = bool(receipt.get("passed", False))
    receipt_exit_code = receipt.get("exit_code")
    if args.json:
        print(json.dumps(receipt, indent=2, default=str))
    else:
        print(f"Image                : {receipt.get('image', args.image)}")
        print(f"Display              : {receipt.get('display', args.display)}")
        print(f"Duration (s)         : {receipt.get('duration_s', args.duration_s)}")
        print(f"Passed               : {passed}")
        if receipt.get("failure_reason"):
            print(f"Failure reason       : {receipt.get('failure_reason')}")

    if receipt_exit_code == AUDIO_QUALITY_GATE_EXIT_CODE or receipt_exit_code == 3:
        return AUDIO_QUALITY_GATE_EXIT_CODE
    return 0 if passed else 1


def _dispatch_gh_container_daw(forwarded: list[str]) -> int:
    return main(forwarded)


def cmd_gh_container_daw(args: argparse.Namespace) -> int:
    return _dispatch_gh_container_daw(list(getattr(args, "gh_container_daw_args", []) or []))


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "gh-container-daw",
        add_help=False,
        help="Canon Law 1 containerized DAW GUI audio crucible harness.",
    )
    p.add_argument("gh_container_daw_args", nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_gh_container_daw)
    return p


COMMAND_SPEC = CommandSpec(
    name="gh-container-daw",
    help="Canon Law 1 containerized DAW GUI audio crucible harness.",
    register_parser=register_parser,
    handler=cmd_gh_container_daw,
    passthrough=True,
    dispatch=_dispatch_gh_container_daw,
    group="ghost_hands",
)


if __name__ == "__main__":
    raise SystemExit(main())
