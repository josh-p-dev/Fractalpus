"""Drop-in CLI command cell for ``fractalpus bench-hook-latency`` (#8346)."""

from __future__ import annotations

import argparse
from typing import Any

from fractalpus.commands import CommandSpec

_HELP = "Measure native hook command latency and write FOOM receipts (#8346)"


def _dispatch_bench_hook_latency(argv: list[str]) -> int:
    from fractalpus.benchmarks.native_hook_latency_report import main as _run_main

    return int(_run_main(argv))


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    parser = subparsers.add_parser("bench-hook-latency", help=_HELP, description=_HELP)
    parser.add_argument(
        "bench_args",
        nargs=argparse.REMAINDER,
        help="Arguments forwarded to native_hook_latency_report.main",
    )
    parser.set_defaults(func=cmd_bench_hook_latency)
    return parser


def cmd_bench_hook_latency(args: argparse.Namespace) -> int:
    raw_args = list(getattr(args, "bench_args", None) or [])
    return _dispatch_bench_hook_latency(raw_args)


COMMAND_SPEC = CommandSpec(
    name="bench-hook-latency",
    help=_HELP,
    register_parser=register_parser,
    handler=cmd_bench_hook_latency,
    group="benchmarks",
    passthrough=True,
    dispatch=_dispatch_bench_hook_latency,
)
