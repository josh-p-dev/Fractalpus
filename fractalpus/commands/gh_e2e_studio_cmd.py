"""Cellular CLI command: ``fractalpus gh-e2e-studio``."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.crucibles.e2e_studio_orchestrator import (
    INPUT_PURITY_EXIT_CODE,
    InputPurityViolationError,
    PrivatePathViolationError,
    plan_studio_composition,
    probe_studio_host,
    run_e2e_studio_orchestrator,
    verify_studio_orchestration_receipt,
)
from fractalpus.ghost_hands.input_purity_gate import InputPurityViolation


def _build_parser(prog: str = "fractalpus gh-e2e-studio") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description=(
            "End-to-end Ghost Hands studio orchestrator: probe host, plan composition, "
            "run crucible, or verify signed orchestration receipt chains."
        ),
    )
    parser.add_argument(
        "--probe-only",
        action="store_true",
        help="Probe host readiness and display isolation without running the studio.",
    )
    parser.add_argument(
        "--plan",
        action="store_true",
        help="Generate and display the studio composition plan without executing.",
    )
    parser.add_argument(
        "--run",
        action="store_true",
        help="Execute the end-to-end Ghost Hands studio orchestrator.",
    )
    parser.add_argument(
        "--output-dir",
        default=None,
        help="Private output directory outside git for studio artifacts and receipts.",
    )
    parser.add_argument(
        "--base-display",
        type=int,
        default=100,
        help="Starting X11 display index (must be >= 2, default: 100).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON output.",
    )
    parser.add_argument(
        "--verify-chain",
        default=None,
        help="Path to a studio orchestration receipt JSON file to verify.",
    )
    return parser


def _emit_error(exc: Exception, *, as_json: bool) -> None:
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
        print(f"Error: {exc}", file=sys.stderr)


def _print_probe_summary(result: dict[str, Any]) -> None:
    print(f"Base display       : {result.get('base_display')}")
    print(f"Host ready         : {result.get('ready', result.get('host_ready', False))}")
    if "docker_available" in result:
        print(f"Docker available   : {result.get('docker_available')}")
    if "ffmpeg_available" in result:
        print(f"FFmpeg available   : {result.get('ffmpeg_available')}")
    if "platform" in result:
        print(f"Platform           : {result.get('platform')}")


def _print_plan_summary(plan_dict: dict[str, Any]) -> None:
    print(f"Output dir         : {plan_dict.get('output_dir')}")
    print(f"Base display       : {plan_dict.get('base_display')}")
    stages = plan_dict.get("stages") or plan_dict.get("steps") or []
    print(f"Stages             : {len(stages)}")
    if "composition_id" in plan_dict:
        print(f"Composition ID     : {plan_dict.get('composition_id')}")


def _print_run_summary(receipt: dict[str, Any], *, passed: bool) -> None:
    print(f"Purity chain ok    : {receipt.get('purity_chain_verified', False)}")
    if "output_dir" in receipt:
        print(f"Output dir         : {receipt.get('output_dir')}")
    if "receipt_path" in receipt:
        print(f"Receipt path       : {receipt.get('receipt_path')}")
    if "receipt_sha256" in receipt:
        print(f"Receipt SHA-256    : {receipt.get('receipt_sha256')}")
    print(f"Result             : {'PASS' if passed else 'FAIL'}")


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

    try:
        if args.verify_chain is not None:
            ok, reason = verify_studio_orchestration_receipt(args.verify_chain)
            if args.json:
                print(json.dumps({"ok": ok, "reason": reason}, indent=2, default=str))
            else:
                print(f"Chain verified     : {ok}")
                print(f"Reason             : {reason}")
            return 0 if ok else 1

        if args.plan:
            plan = plan_studio_composition(
                output_dir=args.output_dir,
                base_display=int(args.base_display),
            )
            plan_dict = plan.to_dict() if hasattr(plan, "to_dict") else plan
            if args.json:
                print(json.dumps(plan_dict, indent=2, default=str))
            else:
                _print_plan_summary(plan_dict)
            return 0

        if args.run:
            receipt = run_e2e_studio_orchestrator(
                output_dir=args.output_dir,
                base_display=int(args.base_display),
            )
            passed = bool(receipt.get("purity_chain_verified"))
            if args.json:
                print(json.dumps(receipt, indent=2, default=str))
            else:
                _print_run_summary(receipt, passed=passed)
            return 0 if passed else 1

        # Default to --probe-only when none of --probe-only, --plan, --run, --verify-chain is given.
        result = probe_studio_host(base_display=int(args.base_display))
        if args.json:
            print(json.dumps(result, indent=2, default=str))
        else:
            _print_probe_summary(result)
        return 0
    except (InputPurityViolationError, InputPurityViolation) as exc:
        _emit_error(exc, as_json=bool(args.json))
        return int(INPUT_PURITY_EXIT_CODE)
    except PrivatePathViolationError as exc:
        _emit_error(exc, as_json=bool(args.json))
        return 2


def _dispatch_gh_e2e_studio(forwarded: list[str]) -> int:
    return main(forwarded)


def cmd_gh_e2e_studio(args: argparse.Namespace) -> int:
    return _dispatch_gh_e2e_studio(
        list(getattr(args, "gh_e2e_studio_args", []) or [])
    )


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "gh-e2e-studio",
        add_help=False,
        help="End-to-end Ghost Hands studio orchestrator, planner, and receipt verifier.",
    )
    p.add_argument("gh_e2e_studio_args", nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_gh_e2e_studio)
    return p


COMMAND_SPEC = CommandSpec(
    name="gh-e2e-studio",
    help="End-to-end Ghost Hands studio orchestrator, planner, and receipt verifier.",
    register_parser=register_parser,
    handler=cmd_gh_e2e_studio,
    passthrough=True,
    dispatch=_dispatch_gh_e2e_studio,
    group="ghost_hands",
)


if __name__ == "__main__":
    raise SystemExit(main())
