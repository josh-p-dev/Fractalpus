"""Self-registering CLI command cell: ``fractalpus doctor-repair-nul``."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "doctor-repair-nul",
        help="Scan and repair NUL-byte corrupted state files under .ops/ and shift state",
    )
    parser.add_argument(
        "--repair-nul",
        action="store_true",
        default=False,
        help="Repair NUL-byte corrupted files (default behavior)",
    )
    parser.add_argument(
        "--root",
        default=".",
        help="Repository or workspace root directory to scan/repair",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Preview planned repairs without modifying files",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Emit structured JSON receipt",
    )
    parser.set_defaults(func=cmd_doctor_repair_nul)
    return parser


def _metric_count(receipt: dict[str, Any], *keys: str) -> int:
    for key in keys:
        if key in receipt:
            val = receipt[key]
            if isinstance(val, (list, tuple, set, dict)):
                return len(val)
            try:
                return int(val)
            except (TypeError, ValueError):
                return 0
    return 0


def cmd_doctor_repair_nul(args: argparse.Namespace) -> int:
    from fractalpus.doctor_repair.atomic_durability import repair_nul_corruptions

    receipt = repair_nul_corruptions(Path(args.root), dry_run=bool(args.dry_run))
    if args.json:
        print(json.dumps(receipt, indent=2))
    else:
        scanned = _metric_count(receipt, "scanned", "scanned_count", "files_scanned")
        corrupted = _metric_count(receipt, "corrupted", "corrupted_count", "corrupted_files")
        restored_from_shadow = _metric_count(receipt, "restored_from_shadow")
        restored_from_git = _metric_count(receipt, "restored_from_git")
        quarantined = _metric_count(receipt, "quarantined")
        dry_run = bool(receipt.get("dry_run", args.dry_run))
        print(
            f"doctor-repair-nul: scanned={scanned} corrupted={corrupted} "
            f"restored_from_shadow={restored_from_shadow} "
            f"restored_from_git={restored_from_git} "
            f"quarantined={quarantined} dry_run={dry_run}"
        )
    return 0


COMMAND_SPEC = CommandSpec(
    name="doctor-repair-nul",
    help="Scan and repair NUL-byte corrupted state files under .ops/ and shift state",
    register_parser=register_parser,
    handler=cmd_doctor_repair_nul,
    group="diagnostics",
)
