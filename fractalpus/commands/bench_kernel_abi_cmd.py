"""CLI command cell for the read-only SovereignKernelABI C-ABI benchmark harness."""

from __future__ import annotations

import argparse

from fractalpus.benchmarks import sovereign_kernel_abi_bench
from fractalpus.commands import CommandSpec


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    """Register the ``bench-kernel-abi`` CLI command."""
    parser = subparsers.add_parser(
        "bench-kernel-abi",
        help=(
            "Run the read-only SovereignKernelABI C-ABI marshaling benchmark "
            "(flat_struct, ctypes_struct, json_ipc) with honest python_reference fallback."
        ),
    )
    parser.add_argument(
        "--iterations",
        type=int,
        default=10_000,
        help="Iterations per sample (default: 10000).",
    )
    parser.add_argument(
        "--samples",
        type=int,
        default=5,
        help="Number of measurement samples (default: 5).",
    )
    parser.add_argument(
        "--lib",
        dest="lib_path",
        default=None,
        help="Optional path to a compiled .so/.dll/.dylib shared library to probe.",
    )
    parser.add_argument(
        "--out-json",
        dest="out_json",
        default=None,
        help="Optional path to write the SHA-256 stamped JSON receipt atomically.",
    )
    parser.add_argument(
        "--out-md",
        dest="out_md",
        default=None,
        help="Optional path to write the Markdown receipt atomically.",
    )
    parser.add_argument(
        "--print-json",
        action="store_true",
        dest="print_json",
        help="Print the JSON receipt to stdout.",
    )
    parser.set_defaults(func=cmd_bench_kernel_abi)
    return parser


def cmd_bench_kernel_abi(args: argparse.Namespace) -> int:
    """Invoke the SovereignKernelABI benchmark harness from the CLI."""
    argv: list[str] = [
        "--iterations",
        str(args.iterations),
        "--samples",
        str(args.samples),
    ]
    if args.lib_path:
        argv.extend(["--lib", str(args.lib_path)])
    if args.out_json:
        argv.extend(["--out-json", str(args.out_json)])
    if args.out_md:
        argv.extend(["--out-md", str(args.out_md)])
    if getattr(args, "print_json", False):
        argv.append("--print-json")
    return sovereign_kernel_abi_bench.main(argv)


COMMAND_SPEC = CommandSpec(
    name="bench-kernel-abi",
    help=(
        "Run the read-only SovereignKernelABI C-ABI marshaling benchmark "
        "(flat_struct, ctypes_struct, json_ipc)."
    ),
    register_parser=register_parser,
    handler=cmd_bench_kernel_abi,
    group="benchmarks",
)
