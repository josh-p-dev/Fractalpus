"""Drop-in CLI command cell: ``fractalpus hardware-probe``."""

from __future__ import annotations

import argparse
import json
from typing import Sequence

from fractalpus.commands import CommandSpec
from fractalpus.hardware_discovery import discover_hardware, format_human


def _add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit a single JSON HardwareDiscoveryReportV1 object to stdout.",
    )
    parser.add_argument(
        "--prefer-gpu",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Prefer verified GPU-capable interpreters over CPU-only ones (default: True).",
    )
    parser.add_argument(
        "--device-preference",
        "--device",
        dest="device_preference",
        default=None,
        help="Target device preference: auto, gpu, cuda, mps, mlx, rocm, or cpu.",
    )
    parser.add_argument(
        "--python",
        action="append",
        dest="pythons",
        default=None,
        help="Explicit Python interpreter candidate path (repeatable).",
    )
    parser.add_argument(
        "--require-package",
        action="append",
        dest="required_packages",
        default=None,
        help="Require interpreter to have this importable package (repeatable).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=10.0,
        help="Per-probe subprocess timeout in seconds (default: 10.0).",
    )
    parser.add_argument(
        "--fast",
        action="store_true",
        default=False,
        help="Fast spec-only prefilter mode without deep torch/mlx import.",
    )


def register_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "hardware-probe",
        help="Probe cross-OS hardware & multi-Python GPU/accelerator capabilities.",
    )
    _add_arguments(p)
    p.set_defaults(func=cmd_hardware_probe)
    return p


def cmd_hardware_probe(args: argparse.Namespace) -> int:
    report = discover_hardware(
        prefer_gpu=bool(getattr(args, "prefer_gpu", True)),
        device_preference=getattr(args, "device_preference", None),
        candidates=getattr(args, "pythons", None),
        required_packages=tuple(getattr(args, "required_packages", None) or ()),
        deep_import=not bool(getattr(args, "fast", False)),
        timeout_s=float(getattr(args, "timeout", 10.0)),
    )
    if getattr(args, "as_json", False):
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(format_human(report))
    return 0


COMMAND_SPEC = CommandSpec(
    name="hardware-probe",
    help="Probe cross-OS hardware & multi-Python GPU/accelerator capabilities.",
    register_parser=register_parser,
    handler=cmd_hardware_probe,
    group="diagnostics",
)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="fractalpus hardware-probe",
        description="Probe cross-OS hardware & multi-Python GPU/accelerator capabilities.",
    )
    _add_arguments(parser)
    args = parser.parse_args(list(argv) if argv is not None else None)
    return cmd_hardware_probe(args)


if __name__ == "__main__":
    raise SystemExit(main())
