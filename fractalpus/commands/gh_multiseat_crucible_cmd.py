"""Cellular CLI command: ``fractalpus gh-multiseat-crucible``."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.live_multiseat_crucible import (
    DEFAULT_RECEIPT_PATH,
    probe_crucible_host,
    run_live_multiseat_crucible,
)


def _parse_tiers(raw: str) -> list[int]:
    tiers: list[int] = []
    for part in raw.split(","):
        token = part.strip()
        if not token:
            continue
        value = int(token)
        if value <= 0:
            raise argparse.ArgumentTypeError(
                f"Tier size must be a positive integer, got {value}"
            )
        tiers.append(value)
    if not tiers:
        raise argparse.ArgumentTypeError("At least one positive integer tier must be provided")
    return tiers


def _build_parser(prog: str = "fractalpus gh-multiseat-crucible") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description="Live Docker/GPU 10->50->100 seat scale crucible & signed host benchmark.",
    )
    parser.add_argument(
        "--tiers",
        default="10,50,100",
        help="Comma-separated positive integer seat counts (default: 10,50,100).",
    )
    parser.add_argument(
        "--rebuild",
        action="store_true",
        help="Force rebuild of the ghost-seat Docker image before running tiers.",
    )
    parser.add_argument(
        "--output",
        default=str(DEFAULT_RECEIPT_PATH),
        help=f"Output path for signed JSON receipt (default: {DEFAULT_RECEIPT_PATH}).",
    )
    parser.add_argument(
        "--base-display",
        type=int,
        default=100,
        help="Starting X11 display index inside container (must be >= 2, default: 100).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON output.",
    )
    parser.add_argument(
        "--probe-only",
        action="store_true",
        help="Probe host Docker/OS headroom telemetry without launching containers.",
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
        result = probe_crucible_host()
        if args.json:
            print(json.dumps(result, indent=2, default=str))
        else:
            print(f"Docker available           : {result.get('docker_available', False)}")
            print(f"Docker version             : {result.get('docker_version')}")
            print(f"Image present              : {result.get('image_exists', False)}")
            print(
                f"Headroom-governed max seats: {result.get('headroom_governed_max_seats', 0)}"
            )
            print(f"Orphan containers          : {len(result.get('orphan_containers') or [])}")
        return 0

    try:
        tiers = _parse_tiers(args.tiers)
    except (ValueError, argparse.ArgumentTypeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    receipt = run_live_multiseat_crucible(
        tiers=tiers,
        rebuild=bool(args.rebuild),
        base_display=int(args.base_display),
        output_path=args.output,
    )

    passed = (
        bool(receipt.get("live_docker_executed", False))
        and bool(receipt.get("pixel_delta_verified", False))
        and bool(receipt.get("hardware_input_purity_verified", False))
        and int(receipt.get("desktop1_interference_count", 1)) == 0
        and len(receipt.get("orphan_containers") or []) == 0
        and len(receipt.get("tiers_completed") or []) == len(receipt.get("tiers_requested") or [])
    )

    if args.json:
        print(json.dumps(receipt, indent=2, default=str))
    else:
        print(f"Live Docker executed : {receipt.get('live_docker_executed')}")
        print(f"Tiers completed      : {receipt.get('tiers_completed')}")
        print(f"Boot latency (ms)    : {receipt.get('boot_latency_ms')}")
        print(f"Pixel delta verified : {receipt.get('pixel_delta_verified')}")
        print(f"Input purity verified: {receipt.get('hardware_input_purity_verified')}")
        print(f"Desktop-1 interfere  : {receipt.get('desktop1_interference_count')}")
        print(f"Orphan containers    : {len(receipt.get('orphan_containers') or [])}")
        print(f"Receipt SHA-256      : {receipt.get('receipt_sha256')}")
        print(f"Result               : {'PASS' if passed else 'FAIL'}")

    return 0 if passed else 1


def _dispatch_gh_multiseat_crucible(forwarded: list[str]) -> int:
    return main(forwarded)


def cmd_gh_multiseat_crucible(args: argparse.Namespace) -> int:
    return _dispatch_gh_multiseat_crucible(
        list(getattr(args, "gh_multiseat_crucible_args", []) or [])
    )


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "gh-multiseat-crucible",
        add_help=False,
        help="Live Docker/GPU 10->50->100 seat scale crucible & signed host benchmark.",
    )
    p.add_argument("gh_multiseat_crucible_args", nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_gh_multiseat_crucible)
    return p


COMMAND_SPEC = CommandSpec(
    name="gh-multiseat-crucible",
    help="Live Docker/GPU 10->50->100 seat scale crucible & signed host benchmark.",
    register_parser=register_parser,
    handler=cmd_gh_multiseat_crucible,
    passthrough=True,
    dispatch=_dispatch_gh_multiseat_crucible,
    group="ghost_hands",
)


if __name__ == "__main__":
    raise SystemExit(main())
