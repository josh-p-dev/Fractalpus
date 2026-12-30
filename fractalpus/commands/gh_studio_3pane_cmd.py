"""Cellular CLI command: ``fractalpus gh-studio-3pane``."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.crucibles.hardware_heavy_app_crucible import (
    InputPurityViolationError,
)
from fractalpus.ghost_hands.crucibles.studio_3pane_hardware_proof import (
    DEFAULT_CAPTURE_DIR,
    DEFAULT_RECEIPT_PATH,
    probe_studio_3pane_host,
    run_studio_3pane_hardware_proof,
)
from fractalpus.ghost_hands.input_purity_gate import INPUT_PURITY_EXIT_CODE
from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError


def _build_parser(prog: str = "fractalpus gh-studio-3pane") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description="Unified 3-pane Ghost Hands studio hardware proof & HUD capture.",
    )
    parser.add_argument(
        "--probe-only",
        action="store_true",
        help="Probe host headroom telemetry & planned displays without running the 3-pane composition.",
    )
    parser.add_argument(
        "--base-display",
        type=int,
        default=2,
        help="Starting X11 display index (must be >= 2, default: 2).",
    )
    parser.add_argument(
        "--output",
        default=None,
        help=(
            "Output path for JSON receipt (must pass privacy rail inside "
            f".ops/receipts/ or .ops/captures/; default: {DEFAULT_RECEIPT_PATH})."
        ),
    )
    parser.add_argument(
        "--capture-dir",
        default=None,
        help=(
            "Capture directory for the unified 3-pane HUD PNG (must pass privacy rail "
            f"inside .ops/captures/; default: {DEFAULT_CAPTURE_DIR})."
        ),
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

    if args.base_display < 2:
        print(
            f"Error: --base-display must be >= 2 to preserve Desktop-1 isolation (got {args.base_display}).",
            file=sys.stderr,
        )
        return 2

    if args.probe_only:
        try:
            result = probe_studio_3pane_host(base_display=int(args.base_display))
        except (ValueError, PrivatePathViolationError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(result, indent=2, default=str))
        else:
            print(f"Base display     : {result.get('base_display', args.base_display)}")
            print(f"Planned displays : {result.get('planned_displays')}")
            print(f"Headroom OK      : {result.get('headroom_ok', result.get('ok', False))}")
        return 0

    try:
        receipt = run_studio_3pane_hardware_proof(
            base_display=int(args.base_display),
            output_path=args.output,
            capture_dir=args.capture_dir,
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
                        "passed": False,
                        "purity_chain_verified": False,
                    },
                    indent=2,
                )
            )
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return INPUT_PURITY_EXIT_CODE

    purity_ok = bool(receipt.get("purity_chain_verified", False))
    passed = bool(receipt.get("passed", False)) and purity_ok

    if args.json:
        print(json.dumps(receipt, indent=2, default=str))
    else:
        print(f"Purity chain verified : {purity_ok}")
        print(f"Passed                : {passed}")
        print(f"Receipt path          : {receipt.get('receipt_path', args.output or DEFAULT_RECEIPT_PATH)}")
        print(f"Capture dir           : {receipt.get('capture_dir', args.capture_dir or DEFAULT_CAPTURE_DIR)}")
        print(f"Result                : {'PASS' if passed else 'FAIL'}")

    if not purity_ok:
        return INPUT_PURITY_EXIT_CODE
    return 0 if passed else 1


def _dispatch_gh_studio_3pane(forwarded: list[str]) -> int:
    return main(forwarded)


def cmd_gh_studio_3pane(args: argparse.Namespace) -> int:
    return _dispatch_gh_studio_3pane(list(getattr(args, "gh_studio_3pane_args", []) or []))


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "gh-studio-3pane",
        add_help=False,
        help="Unified 3-pane Ghost Hands studio hardware proof & HUD capture.",
    )
    p.add_argument("gh_studio_3pane_args", nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_gh_studio_3pane)
    return p


COMMAND_SPEC = CommandSpec(
    name="gh-studio-3pane",
    help="Unified 3-pane Ghost Hands studio hardware proof & HUD capture.",
    register_parser=register_parser,
    handler=cmd_gh_studio_3pane,
    passthrough=True,
    dispatch=_dispatch_gh_studio_3pane,
    group="ghost_hands",
)


if __name__ == "__main__":
    raise SystemExit(main())
