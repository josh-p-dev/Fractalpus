"""Cellular CLI command cell for ``fractalpus bench-holdout-24``."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fractalpus.benchmarks.confirmatory_holdout_24 import (
    DEFAULT_BET_LAMBDA,
    DEFAULT_E_THRESHOLD,
    DEFAULT_SCALE,
)
from fractalpus.benchmarks.confirmatory_holdout_24 import main as run_holdout_main
from fractalpus.commands import CommandSpec

_HELP = "Run a 24-cluster paired confirmatory holdout and emit SHA-256 receipts."


def register_parser(subparsers: Any) -> Any:
    """Register the ``bench-holdout-24`` CLI subcommand parser."""
    parser = subparsers.add_parser(
        "bench-holdout-24",
        help=_HELP,
        description=_HELP,
    )
    parser.add_argument("--input", required=True, type=Path, help="Path to cluster specs JSON.")
    parser.add_argument("--output-dir", required=True, type=Path, help="Directory for receipts.")
    parser.add_argument("--seed", type=int, default=0, help="Deterministic pairing seed.")
    parser.add_argument(
        "--threshold",
        type=float,
        default=DEFAULT_E_THRESHOLD,
        help="Cumulative e-value threshold (>= 20.0).",
    )
    parser.add_argument(
        "--bet-lambda",
        type=float,
        default=DEFAULT_BET_LAMBDA,
        help="Bounded betting fraction in (0, 1).",
    )
    parser.add_argument("--scale", type=float, default=DEFAULT_SCALE, help="Delta normalization scale.")
    parser.add_argument("--commit-sha", type=str, default=None, help="Explicit commit SHA override.")
    parser.set_defaults(func=cmd_bench_holdout_24)
    return parser


def cmd_bench_holdout_24(args: Any) -> int:
    """Execute the 24-cluster confirmatory holdout CLI command."""
    argv = [
        "--input",
        str(args.input),
        "--output-dir",
        str(args.output_dir),
        "--seed",
        str(args.seed),
        "--threshold",
        str(args.threshold),
        "--bet-lambda",
        str(args.bet_lambda),
        "--scale",
        str(args.scale),
    ]
    commit_sha = getattr(args, "commit_sha", None)
    if commit_sha is not None:
        argv.extend(["--commit-sha", str(commit_sha)])
    return run_holdout_main(argv)


COMMAND_SPEC = CommandSpec(
    name="bench-holdout-24",
    help=_HELP,
    register_parser=register_parser,
    handler=cmd_bench_holdout_24,
    group="benchmarks",
)
