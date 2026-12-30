"""Drop-in CLI command cell: ``fractalpus gh-purity-audit``.

Self-registers via ``COMMAND_SPEC`` without touching ``scripts/fractalpus_cli.py``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.input_purity_gate import INPUT_PURITY_EXIT_CODE
from fractalpus.ghost_hands.purity_auditor import audit_capture_bundle

DEFAULT_CAPTURE_PATH = Path(".ops") / "captures"


def register_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "gh-purity-audit",
        help="Audit local Ghost Hands capture/receipt bundles for Canon Law 1 hardware-input purity (exit 3 on failure).",
    )
    parser.add_argument(
        "--path",
        default=str(DEFAULT_CAPTURE_PATH),
        help=f"Path to capture/receipt bundle directory or JSON/JSONL file (default: {DEFAULT_CAPTURE_PATH}).",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Enforce strict trajectory continuity requirements on all pointer actions.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON audit report.",
    )
    parser.set_defaults(func=cmd_gh_purity_audit)
    return parser


def cmd_gh_purity_audit(args: argparse.Namespace) -> int:
    target = Path(args.path).expanduser()
    report = audit_capture_bundle(target, strict=bool(args.strict))
    payload = report.to_dict()

    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    elif report.ok:
        print(
            f"OK entries={report.entries_audited} "
            f"events={report.hardware_event_count} "
            f"trajectory_points={report.trajectory_points_checked} "
            f"chain_verified={report.chain_verified}"
        )
    else:
        print(
            f"FAIL (exit {INPUT_PURITY_EXIT_CODE}) violations={','.join(report.violations)}: "
            f"{'; '.join(report.reasons)}",
            file=sys.stderr,
        )

    return 0 if report.ok else INPUT_PURITY_EXIT_CODE


COMMAND_SPEC = CommandSpec(
    name="gh-purity-audit",
    help="Audit Ghost Hands capture/receipt bundles for Canon Law 1 hardware-input purity.",
    register_parser=register_parser,
    handler=cmd_gh_purity_audit,
    group="ghost-hands",
)
