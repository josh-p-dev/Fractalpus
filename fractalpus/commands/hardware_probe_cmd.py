"""Drop-in CLI command cell: ``fractalpus hardware-probe``."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Sequence

from fractalpus.commands import CommandSpec
from fractalpus.hardware.accelerator_probe import ERROR_SCHEMA_VERSION
from fractalpus.hardware_discovery import discover_hardware, format_human


def _emit_json_error(message: str, *, code: str = "probe_error") -> None:
    print(
        json.dumps(
            {
                "ok": False,
                "schema_version": ERROR_SCHEMA_VERSION,
                "error_code": code,
                "error": message,
            },
            indent=2,
        )
    )


def _positive_float(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid float value: {raw!r}") from exc
    if value <= 0:
        raise argparse.ArgumentTypeError(f"timeout must be > 0, got {value}")
    return value


class _JsonAwareArgumentParser(argparse.ArgumentParser):
    def __init__(self, *args, json_mode: bool = False, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._json_mode = json_mode

    def error(self, message: str):
        if self._json_mode:
            _emit_json_error(message, code="invalid_arguments")
            raise SystemExit(2)
        super().error(message)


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
        type=_positive_float,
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
    as_json = bool(getattr(args, "as_json", False))
    try:
        timeout_s = float(getattr(args, "timeout", 10.0))
        if timeout_s <= 0:
            raise ValueError(f"timeout must be > 0, got {timeout_s}")
        report = discover_hardware(
            prefer_gpu=bool(getattr(args, "prefer_gpu", True)),
            device_preference=getattr(args, "device_preference", None),
            candidates=getattr(args, "pythons", None),
            required_packages=tuple(getattr(args, "required_packages", None) or ()),
            deep_import=not bool(getattr(args, "fast", False)),
            timeout_s=timeout_s,
        )
    except Exception as exc:
        if as_json:
            _emit_json_error(f"{type(exc).__name__}: {exc}", code="probe_failure")
        else:
            print(f"hardware-probe failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    if as_json:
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
    argv_list = list(sys.argv[1:] if argv is None else argv)
    json_mode = "--json" in argv_list
    parser = _JsonAwareArgumentParser(
        prog="fractalpus hardware-probe",
        description="Probe cross-OS hardware & multi-Python GPU/accelerator capabilities.",
        json_mode=json_mode,
    )
    _add_arguments(parser)
    args = parser.parse_args(argv_list)
    return cmd_hardware_probe(args)


if __name__ == "__main__":
    raise SystemExit(main())
