"""Drop-in CLI command cell: ``fractalpus hw-experiments``."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.hardware_experiments.matrix_runner import (
    run_experiment_matrix,
)


def _add_arguments(parser: argparse.ArgumentParser) -> None:
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--live",
        action="store_true",
        default=True,
        help="Run live hardware probes (default).",
    )
    mode_group.add_argument(
        "--dry",
        action="store_true",
        default=False,
        help="Run unit/dry verification without live OS injection.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Directory to write hw_experiment_matrix_receipt.json.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit the signed experiment matrix receipt as JSON to stdout.",
    )


def register_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "hw-experiments",
        help="Run the Ghost Hands hardware input experiment matrix (Exp A/B/C).",
    )
    _add_arguments(p)
    p.set_defaults(func=cmd_hw_experiments)
    return p


def _format_human(receipt: dict[str, object]) -> str:
    lines = [
        f"Hardware Experiment Matrix ({receipt.get('mode', 'unknown')} mode)",
        f"Host OS: {receipt.get('host_os', 'unknown')}",
        f"Receipt SHA256: {receipt.get('receipt_sha256', '')}",
    ]
    experiments = receipt.get("experiments")
    if isinstance(experiments, dict):
        for exp_id, exp_data in experiments.items():
            if isinstance(exp_data, dict):
                lines.append(
                    f"  - {exp_id}: status={exp_data.get('status')} "
                    f"interference={exp_data.get('desktop1_interference_count')} "
                    f"hz={exp_data.get('measured_hz')}"
                )
    return "\n".join(lines)


def cmd_hw_experiments(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "as_json", False))
    is_live = not bool(getattr(args, "dry", False))
    output_dir = getattr(args, "output_dir", None)
    try:
        receipt = run_experiment_matrix(
            output_dir=output_dir,
            live=is_live,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        if as_json:
            print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, indent=2))
        else:
            print(f"hw-experiments failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    if as_json:
        print(json.dumps(receipt, indent=2, sort_keys=True, default=str))
    else:
        print(_format_human(receipt))
    return 0


COMMAND_SPEC = CommandSpec(
    name="hw-experiments",
    help="Run the Ghost Hands hardware input experiment matrix (Exp A/B/C).",
    register_parser=register_parser,
    handler=cmd_hw_experiments,
    group="diagnostics",
)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="fractalpus hw-experiments",
        description="Run the Ghost Hands hardware input experiment matrix (Exp A/B/C).",
    )
    _add_arguments(parser)
    args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
    return cmd_hw_experiments(args)


if __name__ == "__main__":
    raise SystemExit(main())
