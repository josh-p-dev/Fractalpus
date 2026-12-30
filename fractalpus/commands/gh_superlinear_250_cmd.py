"""Cellular CLI command: ``fractalpus gh-superlinear-250``."""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys
from collections.abc import Sequence

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.crucibles.superlinear_250_fabric_crucible import (
    DEFAULT_RECEIPT_PATH,
    DEFAULT_SWEEP_TIERS,
    Superlinear250Config,
    run_superlinear_250_crucible,
)


def _parse_tiers(raw: str) -> tuple[int, ...]:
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
        raise argparse.ArgumentTypeError(
            "At least one positive integer tier must be provided"
        )
    return tuple(tiers)


def _build_parser(
    prog: str = "fractalpus gh-superlinear-250",
) -> argparse.ArgumentParser:
    default_tiers = ",".join(str(tier) for tier in DEFAULT_SWEEP_TIERS)
    parser = argparse.ArgumentParser(
        prog=prog,
        description=(
            "Superlinear 250-seat Shared World-State Fabric network-effect crucible "
            "& signed local receipt generator."
        ),
    )
    parser.add_argument(
        "--tiers",
        default=default_tiers,
        help=f"Comma-separated positive integer seat counts (default: {default_tiers}).",
    )
    parser.add_argument(
        "--shared-tiles",
        type=int,
        default=16,
        help="Number of overlapping 64x64 surface tiles shared across seats (default: 16).",
    )
    parser.add_argument(
        "--lookups-per-seat",
        type=int,
        default=8,
        help="Number of fabric tile lookups performed per seat (default: 8).",
    )
    parser.add_argument(
        "--output",
        default=str(DEFAULT_RECEIPT_PATH),
        help=(
            f"Output path for signed JSON receipt (default: {DEFAULT_RECEIPT_PATH}). "
            "Pass an empty string to skip writing."
        ),
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON receipt to stdout.",
    )
    parser.add_argument(
        "--live-verified",
        action="store_true",
        help="Mark receipt honesty_ladder as live_verified when run on live OS hardware.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args_list: Sequence[str] = list(sys.argv[1:] if argv is None else argv)
    try:
        args = parser.parse_args(args_list)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 0

    try:
        tiers = _parse_tiers(args.tiers)
        output_path = args.output if args.output != "" else None
        config = Superlinear250Config(
            tiers=tiers,
            shared_tile_count=int(args.shared_tiles),
            lookups_per_seat=int(args.lookups_per_seat),
            output_path=output_path,
            live_verified=bool(args.live_verified),
        )
    except (ValueError, argparse.ArgumentTypeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    receipt = run_superlinear_250_crucible(config)
    payload = (
        receipt.to_dict()
        if hasattr(receipt, "to_dict")
        else dataclasses.asdict(receipt)
    )

    if args.json:
        print(json.dumps(payload, indent=2, default=str))
    else:
        verdict = payload.get("verdict") or {}
        print(f"Honesty ladder       : {payload.get('honesty_ladder')}")
        print(f"Tiers requested      : {list(payload.get('tiers_requested') or [])}")
        print(f"Tiers admitted       : {list(payload.get('tiers_admitted') or [])}")
        print(
            "Superlinear proven   : "
            f"{verdict.get('superlinear_network_effect_proven')}"
        )
        print(f"Receipt SHA-256      : {payload.get('receipt_sha256')}")
        print(f"Result               : {'PASS' if receipt.passed else 'FAIL'}")

    return 0 if receipt.passed else 1


def _dispatch_gh_superlinear_250(forwarded: list[str]) -> int:
    return main(forwarded)


def cmd_gh_superlinear_250(args: argparse.Namespace) -> int:
    return _dispatch_gh_superlinear_250(
        list(getattr(args, "gh_superlinear_250_args", []) or [])
    )


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "gh-superlinear-250",
        add_help=False,
        help=(
            "Superlinear 250-seat Shared World-State Fabric network-effect crucible "
            "& signed local receipt generator."
        ),
    )
    p.add_argument("gh_superlinear_250_args", nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_gh_superlinear_250)
    return p


COMMAND_SPEC = CommandSpec(
    name="gh-superlinear-250",
    help=(
        "Superlinear 250-seat Shared World-State Fabric network-effect crucible "
        "& signed local receipt generator."
    ),
    register_parser=register_parser,
    handler=cmd_gh_superlinear_250,
    passthrough=True,
    dispatch=_dispatch_gh_superlinear_250,
    group="ghost_hands",
)


if __name__ == "__main__":
    raise SystemExit(main())
