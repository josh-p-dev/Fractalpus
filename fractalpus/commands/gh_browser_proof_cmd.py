"""Cellular CLI command: ``fractalpus gh-browser-proof`` (CC0 hardware-input proof)."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.browser_hardware_proof import (
    PurityChainTamperError,
    run_browser_hardware_proof,
    verify_proof_receipt,
)
from fractalpus.ghost_hands.input_purity_gate import (
    INPUT_PURITY_EXIT_CODE,
    InputPurityViolation,
)
from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError

_DEFAULT_URL = "http://127.0.0.1/cc0-fixture"
_DEFAULT_CAPTURES_DIR = ".ops/captures/browser_hardware_proof"
_DEFAULT_RECEIPT_PATH = ".ops/receipts/browser_hardware_proof_live.json"
_SEAT_MODES = ("docker_xtest", "desktop2_sendinput")
_COMMAND_HELP = "Run or verify a private-browser CC0 hardware-input download proof receipt."


def _build_parser(prog: str = "fractalpus gh-browser-proof") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description=_COMMAND_HELP,
    )
    parser.add_argument(
        "--url",
        default=_DEFAULT_URL,
        help=f"Target CC0 fixture URL (default: {_DEFAULT_URL}).",
    )
    parser.add_argument(
        "--seat-mode",
        choices=_SEAT_MODES,
        default="desktop2_sendinput",
        help="Isolated hardware-input seat mode (default: desktop2_sendinput).",
    )
    parser.add_argument(
        "--output-dir",
        default=None,
        help="Optional output directory for the downloaded CC0 asset.",
    )
    parser.add_argument(
        "--captures-dir",
        default=_DEFAULT_CAPTURES_DIR,
        help=f"Directory for HUD PNG capture frames (default: {_DEFAULT_CAPTURES_DIR}).",
    )
    parser.add_argument(
        "--receipt-path",
        default=_DEFAULT_RECEIPT_PATH,
        help=f"Path for the signed proof receipt JSON (default: {_DEFAULT_RECEIPT_PATH}).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON output.",
    )
    parser.add_argument(
        "--verify-receipt",
        default=None,
        help="Path to an existing proof receipt JSON to verify instead of running a new proof.",
    )
    return parser


def _print_result(result: dict[str, Any], *, mode: str, as_json: bool) -> None:
    if as_json:
        print(json.dumps(result, indent=2, default=str))
        return

    ok = bool(result.get("ok", True))
    print(f"Mode             : {mode}")
    print(f"Result           : {'PASS' if ok else 'FAIL'}")
    if "seat_mode" in result:
        print(f"Seat mode        : {result['seat_mode']}")
    if "receipt_path" in result:
        print(f"Receipt path     : {result['receipt_path']}")
    asset = result.get("downloaded_asset") if isinstance(result.get("downloaded_asset"), dict) else None
    if asset is None and isinstance(result.get("asset"), dict):
        asset = result["asset"]
    if asset:
        if "path" in asset:
            print(f"Asset path       : {asset['path']}")
        if "sha256" in asset:
            print(f"Asset SHA-256    : {asset['sha256']}")
    elif "asset_sha256" in result:
        print(f"Asset SHA-256    : {result['asset_sha256']}")
    if "jev_execution_mode" in result:
        print(f"Jev mode         : {result['jev_execution_mode']}")


def _print_error(exc: Exception, *, error_type: str, as_json: bool) -> None:
    if as_json:
        print(
            json.dumps(
                {"ok": False, "error_type": error_type, "error": str(exc)},
                indent=2,
            ),
            file=sys.stderr,
        )
    else:
        print(f"Error ({error_type}): {exc}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args_list: Sequence[str] = list(sys.argv[1:] if argv is None else argv)
    try:
        args = parser.parse_args(args_list)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 0

    as_json = bool(args.json)
    try:
        if args.verify_receipt:
            mode = "verify"
            result = verify_proof_receipt(args.verify_receipt)
        else:
            mode = "run"
            result = run_browser_hardware_proof(
                url=args.url,
                seat_mode=args.seat_mode,
                output_dir=args.output_dir,
                captures_dir=args.captures_dir,
                receipt_path=args.receipt_path,
            )
    except InputPurityViolation as exc:
        _print_error(exc, error_type="InputPurityViolation", as_json=as_json)
        return INPUT_PURITY_EXIT_CODE
    except PurityChainTamperError as exc:
        _print_error(exc, error_type="PurityChainTamperError", as_json=as_json)
        return 2
    except PrivatePathViolationError as exc:
        _print_error(exc, error_type="PrivatePathViolationError", as_json=as_json)
        return 2

    _print_result(result, mode=mode, as_json=as_json)
    return 0 if bool(result.get("ok", True)) else 1


def _dispatch_gh_browser_proof(forwarded: list[str]) -> int:
    return main(forwarded)


def cmd_gh_browser_proof(args: argparse.Namespace) -> int:
    return _dispatch_gh_browser_proof(list(getattr(args, "gh_browser_proof_args", []) or []))


def register_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "gh-browser-proof",
        add_help=False,
        help=_COMMAND_HELP,
    )
    p.add_argument("gh_browser_proof_args", nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_gh_browser_proof)
    return p


COMMAND_SPEC = CommandSpec(
    name="gh-browser-proof",
    help=_COMMAND_HELP,
    register_parser=register_parser,
    handler=cmd_gh_browser_proof,
    passthrough=True,
    dispatch=_dispatch_gh_browser_proof,
    group="ghost_hands",
)


if __name__ == "__main__":
    raise SystemExit(main())
