"""Self-registering CLI command cell for sanitized swarm replay cards."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.replay_cards import PrivacyLeakError, generate_replay_card


def _emit_error(error_code: str, message: str, *, as_json: bool) -> int:
    if as_json:
        print(
            json.dumps({"ok": False, "error": error_code, "message": message}),
            file=sys.stderr,
        )
    else:
        print(f"ERROR: {message}", file=sys.stderr)
    return 2


def cmd_replay_card_generate(args: argparse.Namespace) -> int:
    """Handle ``fractalpus replay-card generate``."""
    as_json = bool(getattr(args, "json", False))
    try:
        receipt = generate_replay_card(
            out_path=args.out,
            fmt=args.format,
            input_path=args.input,
        )
    except PrivacyLeakError as exc:
        return _emit_error("privacy_leak", str(exc), as_json=as_json)
    except ValueError as exc:
        return _emit_error("invalid_argument", str(exc), as_json=as_json)

    if as_json:
        print(json.dumps(receipt, indent=2))
    else:
        summary = receipt.get("summary") or {}
        wave_topology = summary.get("wave_topology") or {}
        topology_label = wave_topology.get("topology_label", "unknown")
        prs_merged = summary.get("prs_merged", 0)
        print(
            f"Replay card generated: {receipt.get('out_path')} "
            f"(format={receipt.get('format')}, bytes={receipt.get('bytes')}, "
            f"prs_merged={prs_merged}, topology={topology_label})"
        )
    return 0


def cmd_replay_card(args: argparse.Namespace) -> int:
    """Dispatch ``fractalpus replay-card`` subcommands."""
    subcmd = getattr(args, "replay_card_command", None)
    if subcmd == "generate":
        return cmd_replay_card_generate(args)
    parser = getattr(args, "_replay_card_parser", None)
    if parser is not None:
        parser.print_help()
    return 1


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    """Register the ``replay-card`` command and its subcommands."""
    parser = subparsers.add_parser(
        "replay-card",
        help="Generate sanitized shareable swarm replay cards",
    )
    parser.set_defaults(func=cmd_replay_card, _replay_card_parser=parser)

    card_sub = parser.add_subparsers(dest="replay_card_command")

    gen_parser = card_sub.add_parser(
        "generate",
        help="Generate a sanitized replay card (svg, html, or md)",
    )
    gen_parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="Output file path for the replay card",
    )
    gen_parser.add_argument(
        "--format",
        choices=("svg", "html", "md"),
        default=None,
        help="Output format (defaults to inferring from --out suffix)",
    )
    gen_parser.add_argument(
        "--input",
        type=Path,
        default=None,
        help="Optional input JSON file or directory of swarm metrics",
    )
    gen_parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON receipt to stdout",
    )
    gen_parser.set_defaults(func=cmd_replay_card_generate, _replay_card_parser=parser)

    return parser


COMMAND_SPEC = CommandSpec(
    name="replay-card",
    help="Generate sanitized shareable swarm replay cards",
    register_parser=register_parser,
    handler=cmd_replay_card,
    group="reporting",
)
