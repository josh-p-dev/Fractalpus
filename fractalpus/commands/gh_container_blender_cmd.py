"""Cellular CLI command: ``fractalpus gh-container-blender``."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.crucibles.container_browser_blender_runner import (
    DEFAULT_DISPLAY,
    DEFAULT_FRAMES,
    DEFAULT_IMAGE,
    plan_container_browser_blender_run,
    run_container_browser_blender_harness,
)
from fractalpus.ghost_hands.crucibles.hardware_heavy_app_crucible import (
    InputPurityViolationError,
)
from fractalpus.ghost_hands.input_purity_gate import INPUT_PURITY_EXIT_CODE
from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError


def _build_parser(prog: str = "fractalpus gh-container-blender") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description="Containerized Browser-to-Blender X11 XTest hardware-input runner.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--plan",
        action="store_true",
        help="Emit the validated hardware-only XTest container plan without executing.",
    )
    mode.add_argument(
        "--run",
        action="store_true",
        help="Run the Browser-to-Blender harness (unit mode unless --live is also passed).",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Execute inside live Docker + Xvfb + xdotool XTest container.",
    )
    parser.add_argument(
        "--output-dir",
        required=True,
        help="Output directory (must pass Hard Privacy Rail: .ops/captures/... or outside git).",
    )
    parser.add_argument(
        "--image",
        default=DEFAULT_IMAGE,
        help=f"Docker image tag (default: {DEFAULT_IMAGE}).",
    )
    parser.add_argument(
        "--frames",
        type=int,
        default=DEFAULT_FRAMES,
        help=f"Number of frames to capture (default: {DEFAULT_FRAMES}).",
    )
    parser.add_argument(
        "--display",
        type=int,
        default=DEFAULT_DISPLAY,
        help=f"Isolated X11 display number (>= 2, default: {DEFAULT_DISPLAY}).",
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

    if args.display < 2:
        print(
            f"Error: --display must be >= 2 to preserve Desktop-1 isolation (got {args.display}).",
            file=sys.stderr,
        )
        return 2
    if args.frames < 1:
        print(f"Error: --frames must be >= 1 (got {args.frames}).", file=sys.stderr)
        return 2

    try:
        if args.run or args.live:
            result = run_container_browser_blender_harness(
                output_dir=args.output_dir,
                image=args.image,
                display=int(args.display),
                frames=int(args.frames),
                live=bool(args.live),
            )
        else:
            result = plan_container_browser_blender_run(
                output_dir=args.output_dir,
                image=args.image,
                display=int(args.display),
                frames=int(args.frames),
            )
    except (ValueError, PrivatePathViolationError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except InputPurityViolationError as exc:
        if args.json:
            print(
                json.dumps(
                    {
                        "error": str(exc),
                        "error_type": "InputPurityViolationError",
                        "exit_code": INPUT_PURITY_EXIT_CODE,
                        "ok": False,
                    },
                    indent=2,
                )
            )
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return INPUT_PURITY_EXIT_CODE
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(result, indent=2, default=str))
    else:
        print(f"Display            : :{result.get('display', args.display)}")
        print(f"Backend            : {result.get('backend', 'x11_xtest')}")
        if "verification_level" in result:
            print(f"Verification level : {result['verification_level']}")
            print(f"Receipt path       : {result.get('receipt_path')}")
    return 0


def _dispatch_gh_container_blender(forwarded: list[str]) -> int:
    return main(forwarded)


def cmd_gh_container_blender(args: argparse.Namespace) -> int:
    return _dispatch_gh_container_blender(list(getattr(args, "gh_container_blender_args", []) or []))


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "gh-container-blender",
        add_help=False,
        help="Containerized Browser-to-Blender X11 XTest hardware-input runner.",
    )
    p.add_argument("gh_container_blender_args", nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_gh_container_blender)
    return p


COMMAND_SPEC = CommandSpec(
    name="gh-container-blender",
    help="Containerized Browser-to-Blender X11 XTest hardware-input runner.",
    register_parser=register_parser,
    handler=cmd_gh_container_blender,
    passthrough=True,
    dispatch=_dispatch_gh_container_blender,
    group="ghost-hands",
)


if __name__ == "__main__":
    raise SystemExit(main())
