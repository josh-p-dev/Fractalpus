"""Cellular CLI command: ``fractalpus gh-blender-gui``."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.crucibles.blender_gui_hardware_crucible import (
    DEFAULT_CAPTURE_DIR,
    DEFAULT_DISPLAY,
    DEFAULT_RECEIPT_PATH,
    INPUT_PURITY_EXIT_CODE,
    InputPurityViolationError,
    PrivatePathViolationError,
    probe_blender_gui_host,
    run_blender_gui_hardware_crucible,
    validate_isolated_display,
)

__all__ = [
    "COMMAND_SPEC",
    "cmd_gh_blender_gui",
    "main",
    "register_parser",
]

_COMMAND_HELP = (
    "Live isolated-X11 Blender GUI hardware crucible & signed verification receipt."
)


def _build_parser(prog: str = "fractalpus gh-blender-gui") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description=_COMMAND_HELP,
    )
    parser.add_argument(
        "--probe-only",
        action="store_true",
        help="Probe host OS/Docker/Blender headroom telemetry without launching containers.",
    )
    parser.add_argument(
        "--display",
        type=int,
        default=DEFAULT_DISPLAY,
        help=(
            f"X11 display index inside container (must be >= 2, default: {DEFAULT_DISPLAY})."
        ),
    )
    parser.add_argument(
        "--output",
        default=str(DEFAULT_RECEIPT_PATH),
        help=(
            f"Output path for signed JSON receipt (must stay in .ops/receipts/, "
            f"default: {DEFAULT_RECEIPT_PATH})."
        ),
    )
    parser.add_argument(
        "--capture-dir",
        default=str(DEFAULT_CAPTURE_DIR),
        help=(
            f"Capture directory (must stay in .ops/captures/, "
            f"default: {DEFAULT_CAPTURE_DIR})."
        ),
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON output.",
    )
    return parser


def _resolve_receipt_outcome(receipt: dict[str, object]) -> tuple[bool, int]:
    """Fail-closed determination of (passed, exit_code) from a crucible receipt."""
    raw_exit_code = receipt.get("exit_code")
    if isinstance(raw_exit_code, int):
        if raw_exit_code == INPUT_PURITY_EXIT_CODE:
            return False, int(INPUT_PURITY_EXIT_CODE)
        if raw_exit_code != 0:
            return False, raw_exit_code
        passed = bool(receipt.get("passed", True))
        return passed, (0 if passed else 1)

    passed = bool(receipt.get("passed", False))
    return passed, (0 if passed else 1)


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args_list: Sequence[str] = list(sys.argv[1:] if argv is None else argv)
    try:
        args = parser.parse_args(args_list)
    except SystemExit as exc:
        if isinstance(exc.code, int):
            return exc.code
        return 0 if exc.code is None else 2

    try:
        display = int(args.display)
        if display < 2:
            raise ValueError(
                f"--display must be >= 2 to preserve Desktop-1 isolation (got {display})."
            )
        validate_isolated_display(display)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if args.probe_only:
        result = probe_blender_gui_host()
        if args.json:
            print(json.dumps(result, indent=2, default=str))
        else:
            print(f"Host OS          : {result.get('host_os', result.get('os', 'unknown'))}")
            print(f"Docker available : {result.get('docker_available', False)}")
            print(f"Docker version   : {result.get('docker_version')}")
            print(f"Blender available: {result.get('blender_available', False)}")
            print(f"Blender version  : {result.get('blender_version')}")
        return 0

    try:
        receipt = run_blender_gui_hardware_crucible(
            display=display,
            output_path=args.output,
            capture_dir=args.capture_dir,
        )
    except InputPurityViolationError as exc:
        if args.json:
            print(
                json.dumps(
                    {
                        "error": str(exc),
                        "error_type": type(exc).__name__,
                        "exit_code": int(INPUT_PURITY_EXIT_CODE),
                        "passed": False,
                    },
                    indent=2,
                )
            )
        else:
            print(f"Error (input purity violation): {exc}", file=sys.stderr)
        return int(INPUT_PURITY_EXIT_CODE)
    except PrivatePathViolationError as exc:
        if args.json:
            print(
                json.dumps(
                    {
                        "error": str(exc),
                        "error_type": type(exc).__name__,
                        "exit_code": 1,
                        "passed": False,
                    },
                    indent=2,
                )
            )
        else:
            print(f"Error (private path violation): {exc}", file=sys.stderr)
        return 1
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        if args.json:
            print(
                json.dumps(
                    {
                        "error": str(exc),
                        "error_type": type(exc).__name__,
                        "exit_code": 1,
                        "passed": False,
                    },
                    indent=2,
                )
            )
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1

    passed, exit_code = _resolve_receipt_outcome(receipt)

    if args.json:
        print(json.dumps(receipt, indent=2, default=str))
    else:
        print(f"Display              : {receipt.get('display', display)}")
        print(f"Pixel delta verified : {receipt.get('pixel_delta_verified')}")
        print(f"Input purity verified: {receipt.get('hardware_input_purity_verified')}")
        print(f"Receipt path         : {receipt.get('receipt_path', args.output)}")
        print(f"Receipt SHA-256      : {receipt.get('receipt_sha256')}")
        print(f"Result               : {'PASS' if passed else 'FAIL'}")

    return exit_code


def _dispatch_gh_blender_gui(forwarded: list[str]) -> int:
    return main(forwarded)


def cmd_gh_blender_gui(args: argparse.Namespace) -> int:
    return _dispatch_gh_blender_gui(
        list(getattr(args, "gh_blender_gui_args", []) or [])
    )


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "gh-blender-gui",
        add_help=False,
        help=_COMMAND_HELP,
    )
    p.add_argument("gh_blender_gui_args", nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_gh_blender_gui)
    return p


COMMAND_SPEC = CommandSpec(
    name="gh-blender-gui",
    help=_COMMAND_HELP,
    register_parser=register_parser,
    handler=cmd_gh_blender_gui,
    passthrough=True,
    dispatch=_dispatch_gh_blender_gui,
    group="ghost_hands",
)


if __name__ == "__main__":
    raise SystemExit(main())
