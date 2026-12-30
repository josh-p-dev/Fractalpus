"""Cellular CLI command: ``fractalpus gh-real-blender``."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.input_purity_gate import (
    INPUT_PURITY_EXIT_CODE,
    InputPurityViolation,
)
from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError
from fractalpus.ghost_hands.real_blender_chromium_driver import (
    DEFAULT_BLENDER_IMAGE,
    DEFAULT_BROWSER_IMAGE,
    DEFAULT_DISPLAY,
    DEFAULT_FRAMES,
    DEFAULT_OUTPUT_DIR,
    DEFAULT_RENDER_ENGINE,
    AntiTkinterViolationError,
    WindowClassViolationError,
    plan_real_blender_chromium_run,
    run_real_blender_chromium_driver,
)


def _build_parser(prog: str = "fractalpus gh-real-blender") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description="Real-Blender + Real-Chromium Canon Law 1 XTest/uinput hardware-input runner.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--plan",
        action="store_true",
        help="Emit the validated hardware-only plan without executing (default).",
    )
    mode.add_argument(
        "--run",
        action="store_true",
        help="Run the driver harness (unit mode unless --live is also passed).",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Execute inside live Docker seats with real Chromium and Blender.",
    )
    parser.add_argument(
        "--output-dir",
        default=str(DEFAULT_OUTPUT_DIR),
        help=(
            f"Output directory (must pass Hard Privacy Rail: .ops/captures/... or outside git; "
            f"default: {DEFAULT_OUTPUT_DIR})."
        ),
    )
    parser.add_argument(
        "--browser-image",
        default=DEFAULT_BROWSER_IMAGE,
        help=f"Browser Docker image tag (default: {DEFAULT_BROWSER_IMAGE}).",
    )
    parser.add_argument(
        "--blender-image",
        default=DEFAULT_BLENDER_IMAGE,
        help=f"Blender Docker image tag (default: {DEFAULT_BLENDER_IMAGE}).",
    )
    parser.add_argument(
        "--display",
        type=int,
        default=DEFAULT_DISPLAY,
        help=f"Isolated X11 display number (>= 2, default: {DEFAULT_DISPLAY}).",
    )
    parser.add_argument(
        "--render-engine",
        choices=["CYCLES", "EEVEE"],
        default=DEFAULT_RENDER_ENGINE,
        help=f"Blender render engine (default: {DEFAULT_RENDER_ENGINE}).",
    )
    parser.add_argument(
        "--frames",
        type=int,
        default=DEFAULT_FRAMES,
        help=f"Number of frames to render/capture (default: {DEFAULT_FRAMES}).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON receipt output.",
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
            result = run_real_blender_chromium_driver(
                output_dir=args.output_dir,
                browser_image=args.browser_image,
                blender_image=args.blender_image,
                display=int(args.display),
                render_engine=args.render_engine,
                frames=int(args.frames),
                live=bool(args.live),
            )
        else:
            result = plan_real_blender_chromium_run(
                output_dir=args.output_dir,
                browser_image=args.browser_image,
                blender_image=args.blender_image,
                display=int(args.display),
                render_engine=args.render_engine,
                frames=int(args.frames),
            )
    except (ValueError, PrivatePathViolationError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except (InputPurityViolation, WindowClassViolationError, AntiTkinterViolationError) as exc:
        if args.json:
            print(
                json.dumps(
                    {
                        "error": str(exc),
                        "error_type": type(exc).__name__,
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
        print(f"Render engine      : {result.get('render_engine', args.render_engine)}")
        print(f"Frames             : {result.get('frames', args.frames)}")
        if "verification_level" in result:
            print(f"Verification level : {result['verification_level']}")
        if "receipt_path" in result:
            print(f"Receipt path       : {result.get('receipt_path')}")
    return 0


def _dispatch_gh_real_blender(forwarded: list[str]) -> int:
    return main(forwarded)


def cmd_gh_real_blender(args: argparse.Namespace) -> int:
    return _dispatch_gh_real_blender(list(getattr(args, "gh_real_blender_args", []) or []))


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "gh-real-blender",
        add_help=False,
        help="Real-Blender + Real-Chromium Canon Law 1 XTest/uinput hardware-input runner.",
    )
    p.add_argument("gh_real_blender_args", nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_gh_real_blender)
    return p


COMMAND_SPEC = CommandSpec(
    name="gh-real-blender",
    help="Real-Blender + Real-Chromium Canon Law 1 XTest/uinput hardware-input runner.",
    register_parser=register_parser,
    handler=cmd_gh_real_blender,
    passthrough=True,
    dispatch=_dispatch_gh_real_blender,
    group="ghost-hands",
)


if __name__ == "__main__":
    raise SystemExit(main())
