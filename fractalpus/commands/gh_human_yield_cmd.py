"""Cellular CLI command: ``fractalpus gh-human-yield``."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.crucibles.human_yield_focus_crucible import (
    DEFAULT_CONCURRENT_SEATS,
    DEFAULT_RECEIPT_PATH,
    DEFAULT_TARGET_MEDIAN_YIELD_US,
    DEFAULT_TARGET_P99_YIELD_US,
    DEFAULT_TRIALS,
    HumanYieldFocusConfig,
    run_human_yield_focus_crucible,
)


def _build_parser(prog: str = "fractalpus gh-human-yield") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description=(
            "Human-input preemption yield latency & Desktop-1 foreground focus "
            "invariance crucible."
        ),
    )
    parser.add_argument(
        "--trials",
        type=int,
        default=DEFAULT_TRIALS,
        help=f"Number of human-input preemption trials to run (default: {DEFAULT_TRIALS}).",
    )
    parser.add_argument(
        "--seats",
        type=int,
        default=DEFAULT_CONCURRENT_SEATS,
        help=(
            "Number of concurrent background seats requested "
            f"(default: {DEFAULT_CONCURRENT_SEATS})."
        ),
    )
    parser.add_argument(
        "--target-median-us",
        type=float,
        default=DEFAULT_TARGET_MEDIAN_YIELD_US,
        help=(
            "Target median yield latency threshold in microseconds "
            f"(default: {DEFAULT_TARGET_MEDIAN_YIELD_US})."
        ),
    )
    parser.add_argument(
        "--target-p99-us",
        type=float,
        default=DEFAULT_TARGET_P99_YIELD_US,
        help=(
            "Target p99 yield latency threshold in microseconds "
            f"(default: {DEFAULT_TARGET_P99_YIELD_US})."
        ),
    )
    parser.add_argument(
        "--live-probe",
        action="store_true",
        help="Use live OS foreground focus probe and Desktop-1 window snapshot when available.",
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

    try:
        cfg = HumanYieldFocusConfig(
            trials=int(args.trials),
            concurrent_seats=int(args.seats),
            target_median_us=float(args.target_median_us),
            target_p99_us=float(args.target_p99_us),
            live_probe=bool(args.live_probe),
            output_path=None if args.no_write else args.output,
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    receipt = run_human_yield_focus_crucible(cfg)

    if args.json:
        print(json.dumps(receipt.to_dict(), indent=2))
    else:
        ym = receipt.yield_metrics
        fi = receipt.focus_invariance
        print(f"Honesty ladder   : {receipt.honesty_ladder}")
        print(f"Trials           : {ym.trials}")
        print(f"Median yield (us): {ym.median_us:.3f} (target <= {ym.target_median_us:.3f})")
        print(f"P99 yield (us)   : {ym.p99_us:.3f} (target <= {ym.target_p99_us:.3f})")
        print(f"Seats admitted   : {fi.concurrent_seats_admitted} / {fi.concurrent_seats_requested}")
        print(f"Focus steals     : {fi.focus_steal_count}")
        print(f"Receipt SHA-256  : {receipt.receipt_sha256}")
        print(f"Result           : {'PASS' if receipt.passed else 'FAIL'}")

    return 0 if receipt.passed else 1


def _dispatch_gh_human_yield(forwarded: list[str]) -> int:
    return main(forwarded)


def cmd_gh_human_yield(args: argparse.Namespace) -> int:
    return _dispatch_gh_human_yield(list(getattr(args, "gh_human_yield_args", []) or []))


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "gh-human-yield",
        add_help=False,
        help="Human-input yield latency & Desktop-1 focus invariance crucible.",
    )
    p.add_argument("gh_human_yield_args", nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_gh_human_yield)
    return p


COMMAND_SPEC = CommandSpec(
    name="gh-human-yield",
    help="Human-input yield latency & Desktop-1 focus invariance crucible.",
    register_parser=register_parser,
    handler=cmd_gh_human_yield,
    passthrough=True,
    dispatch=_dispatch_gh_human_yield,
    group="ghost_hands",
)


if __name__ == "__main__":
    raise SystemExit(main())
