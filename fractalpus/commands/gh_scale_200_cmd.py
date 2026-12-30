"""Cellular CLI command: ``fractalpus gh-scale-200``."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.crucibles.scale_200_seat_crucible import (
    DEFAULT_RECEIPT_PATH,
    Scale200CrucibleConfig,
    probe_headroom_snapshot,
    run_scale_200_seat_crucible,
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
        raise argparse.ArgumentTypeError("At least one positive integer tier must be provided")
    return tuple(tiers)


def _build_parser(prog: str = "fractalpus gh-scale-200") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description=(
            "200-seat headroom-governed multi-seat scaling crucible & "
            "sub-millisecond dirty-tile fabric proof."
        ),
    )
    parser.add_argument(
        "--tiers",
        default="100,200",
        help="Comma-separated positive integer seat ramp tiers (default: 100,200).",
    )
    parser.add_argument(
        "--shared-tiles",
        type=int,
        default=16,
        help="Number of shared 64x64 dirty tiles seeded in the fabric (default: 16).",
    )
    parser.add_argument(
        "--lookups-per-seat",
        type=int,
        default=8,
        help="Number of dirty-tile lookups per concurrent seat (default: 8).",
    )
    parser.add_argument(
        "--output",
        default=str(DEFAULT_RECEIPT_PATH),
        help=f"Local output path for JSON telemetry receipt (default: {DEFAULT_RECEIPT_PATH}).",
    )
    parser.add_argument(
        "--no-write",
        action="store_true",
        help="Do not write a receipt file to disk.",
    )
    parser.add_argument(
        "--probe-only",
        action="store_true",
        help="Probe live OS RAM/CPU/GPU headroom telemetry without running tiers.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args_list: Sequence[str] = list(sys.argv[1:] if argv is None else argv)
    try:
        args = parser.parse_args(args_list)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 0

    if args.probe_only:
        snapshot = probe_headroom_snapshot()
        if args.json:
            print(json.dumps(snapshot.to_dict(), indent=2))
        else:
            print(f"Telemetry source : {snapshot.source}")
            print(f"Free RAM (MB)    : {snapshot.free_ram_mb:.1f} / {snapshot.total_ram_mb:.1f}")
            print(f"CPU percent      : {snapshot.cpu_percent:.1f}%")
            print(f"GPU utilization  : {snapshot.gpu_utilization_percent:.1f}%")
        return 0

    try:
        tiers = _parse_tiers(args.tiers)
    except (ValueError, argparse.ArgumentTypeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    cfg = Scale200CrucibleConfig(
        tiers=tiers,
        shared_tile_count=int(args.shared_tiles),
        lookups_per_seat=int(args.lookups_per_seat),
        output_path=None if args.no_write else args.output,
    )
    receipt = run_scale_200_seat_crucible(cfg)

    if args.json:
        print(json.dumps(receipt.to_dict(), indent=2))
    else:
        print(f"Honesty ladder   : {receipt.honesty_ladder}")
        print(f"Tiers requested  : {list(receipt.tiers_requested)}")
        print(f"Tiers admitted   : {list(receipt.tiers_completed)}")
        for tier_res in receipt.tier_results:
            bench = tier_res.dirty_tile_benchmark
            print(
                f"  Tier {tier_res.requested_seats} -> admitted={tier_res.admitted_seats} "
                f"hit_rate={bench.hit_rate:.3f} p50={bench.p50_ms:.4f}ms "
                f"p95={bench.p95_ms:.4f}ms p99={bench.p99_ms:.4f}ms "
                f"collisions={tier_res.isolation.lease_collisions}"
            )
        print(f"Receipt SHA-256  : {receipt.receipt_sha256}")
        print(f"Result           : {'PASS' if receipt.passed else 'FAIL'}")

    return 0 if receipt.passed else 1


def _dispatch_gh_scale_200(forwarded: list[str]) -> int:
    return main(forwarded)


def cmd_gh_scale_200(args: argparse.Namespace) -> int:
    return _dispatch_gh_scale_200(list(getattr(args, "gh_scale_200_args", []) or []))


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "gh-scale-200",
        add_help=False,
        help="200-seat headroom-governed scaling crucible & sub-ms dirty-tile fabric proof.",
    )
    p.add_argument("gh_scale_200_args", nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_gh_scale_200)
    return p


COMMAND_SPEC = CommandSpec(
    name="gh-scale-200",
    help="200-seat headroom-governed scaling crucible & sub-ms dirty-tile fabric proof.",
    register_parser=register_parser,
    handler=cmd_gh_scale_200,
    passthrough=True,
    dispatch=_dispatch_gh_scale_200,
    group="ghost_hands",
)


if __name__ == "__main__":
    raise SystemExit(main())
