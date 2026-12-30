"""Drop-in CLI command cell: ``fractalpus win-multiseat``."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.win_multiseat_research import (
    run_win_multiseat_research,
)


def _add_arguments(parser: argparse.ArgumentParser) -> None:
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--live",
        action="store_true",
        default=True,
        help="Run live read-only Windows multi-seat hardware probes (default).",
    )
    mode_group.add_argument(
        "--dry",
        action="store_true",
        default=False,
        help="Run dry verification without live OS probes.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Directory to write win_multiseat_research_receipt.json.",
    )
    parser.add_argument(
        "--capability-ledger",
        type=Path,
        default=None,
        help="Path to capability_ledger.jsonl (default: .ops/capability_ledger.jsonl).",
    )
    parser.add_argument(
        "--graveyard",
        type=Path,
        default=None,
        help="Path to graveyard.jsonl (default: .ops/graveyard.jsonl).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit the signed Windows multi-seat research receipt as JSON to stdout.",
    )


def register_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "win-multiseat",
        help="Run the Windows native multi-session & virtual-display hardware-input R&D matrix.",
    )
    _add_arguments(p)
    p.set_defaults(func=cmd_win_multiseat)
    return p


def _format_human(receipt: dict[str, object]) -> str:
    lines = [
        f"Windows Multi-Seat Hardware R&D Matrix ({receipt.get('mode', 'unknown')} mode)",
        f"Host OS: {receipt.get('host_os', 'unknown')}",
        f"Desktop-1 Focus Steal Count: {receipt.get('desktop1_focus_steal_count', 0)}",
        f"Receipt SHA256: {receipt.get('receipt_sha256', '')}",
    ]
    avenues = receipt.get("avenues")
    if isinstance(avenues, dict):
        for av_name, av_data in avenues.items():
            if isinstance(av_data, dict):
                lines.append(f"  - {av_name}: status={av_data.get('status')}")
    strategy = receipt.get("recommended_windows_strategy")
    if isinstance(strategy, dict):
        lines.append(
            f"Recommended ({strategy.get('current_host_tier', 'unknown')}): "
            f"{strategy.get('current_host_recommended', 'unknown')}"
        )
    return "\n".join(lines)


def cmd_win_multiseat(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "as_json", False))
    is_live = not bool(getattr(args, "dry", False))
    output_dir = getattr(args, "output_dir", None)
    capability_ledger = getattr(args, "capability_ledger", None)
    graveyard = getattr(args, "graveyard", None)
    try:
        receipt = run_win_multiseat_research(
            live=is_live,
            output_dir=output_dir,
            capability_ledger_path=capability_ledger,
            graveyard_path=graveyard,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        if as_json:
            print(
                json.dumps(
                    {"ok": False, "error": f"{type(exc).__name__}: {exc}"},
                    indent=2,
                )
            )
        else:
            print(
                f"win-multiseat failed: {type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
        return 1

    if as_json:
        print(json.dumps(receipt, indent=2, sort_keys=True, default=str))
    else:
        print(_format_human(receipt))
    return 0


COMMAND_SPEC = CommandSpec(
    name="win-multiseat",
    help="Run the Windows native multi-session & virtual-display hardware-input R&D matrix.",
    register_parser=register_parser,
    handler=cmd_win_multiseat,
    group="diagnostics",
)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="fractalpus win-multiseat",
        description="Run the Windows native multi-session & virtual-display hardware-input R&D matrix.",
    )
    _add_arguments(parser)
    args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
    return cmd_win_multiseat(args)


if __name__ == "__main__":
    raise SystemExit(main())
