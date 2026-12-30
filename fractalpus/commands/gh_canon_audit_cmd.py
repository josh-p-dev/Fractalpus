"""Drop-in CLI command cell: ``fractalpus gh-canon-audit``.

Self-registers via ``COMMAND_SPEC`` without touching ``scripts/fractalpus_cli.py``.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.canon_law_runtime_auditor import (
    INPUT_PURITY_EXIT_CODE,
    audit_action_envelope,
    audit_command_line,
    audit_process_tree,
    audit_trace_bundle,
)


def register_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "gh-canon-audit",
        help="Runtime Canon Law 1 auditor for action envelopes, command lines, process trees, and trace bundles (exit 3 on failure).",
    )
    parser.add_argument(
        "--envelope",
        default=None,
        help="Path to a pre-dispatch action envelope JSON file.",
    )
    parser.add_argument(
        "--command",
        default=None,
        help="Pre-dispatch command-line string to audit.",
    )
    parser.add_argument(
        "--pid",
        type=int,
        default=None,
        help="Root PID for live process-tree Canon Law 1 audit.",
    )
    parser.add_argument(
        "--self-tree",
        action="store_true",
        help="Run a live process-tree Canon Law 1 audit rooted at the current PID.",
    )
    parser.add_argument(
        "--trace",
        default=None,
        help="Path to a trace/receipt bundle JSON or JSONL file for chain verification.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable CanonLawAuditReceipt JSON output.",
    )
    parser.set_defaults(func=cmd_gh_canon_audit)
    return parser


def _emit_error(message: str, *, as_json: bool) -> int:
    if as_json:
        payload: dict[str, Any] = {
            "ok": False,
            "exit_code": INPUT_PURITY_EXIT_CODE,
            "error": message,
            "violations": ["invalid_mode_selection"],
        }
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"FAIL (exit {INPUT_PURITY_EXIT_CODE}) {message}", file=sys.stderr)
    return INPUT_PURITY_EXIT_CODE


def cmd_gh_canon_audit(args: argparse.Namespace) -> int:
    as_json = bool(args.json)
    selected_modes = [
        name
        for name, active in (
            ("--envelope", args.envelope is not None),
            ("--command", args.command is not None),
            ("--pid", args.pid is not None),
            ("--self-tree", bool(args.self_tree)),
            ("--trace", args.trace is not None),
        )
        if active
    ]

    if len(selected_modes) == 0:
        return _emit_error(
            "Exactly one mode is required: --envelope, --command, --pid, --self-tree, or --trace.",
            as_json=as_json,
        )
    if len(selected_modes) > 1:
        return _emit_error(
            f"Multiple modes provided ({', '.join(selected_modes)}); specify exactly one.",
            as_json=as_json,
        )

    mode = selected_modes[0]
    try:
        if mode == "--envelope":
            receipt = audit_action_envelope(Path(args.envelope))
        elif mode == "--command":
            receipt = audit_command_line(args.command)
        elif mode == "--pid":
            receipt = audit_process_tree(args.pid)
        elif mode == "--self-tree":
            receipt = audit_process_tree(os.getpid())
        else:
            receipt = audit_trace_bundle(Path(args.trace))
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        return _emit_error(f"Canon Law 1 audit failed for {mode}: {exc}", as_json=as_json)

    payload = receipt.to_dict()
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    elif receipt.ok:
        print(f"OK mode={mode} receipt={payload.get('receipt_id', '')}".strip())
    else:
        violations = payload.get("violations") or []
        reasons = payload.get("reasons") or []
        detail = "; ".join(str(r) for r in reasons) if reasons else "Canon Law 1 violation"
        print(
            f"FAIL (exit {INPUT_PURITY_EXIT_CODE}) mode={mode} "
            f"violations={','.join(str(v) for v in violations)}: {detail}",
            file=sys.stderr,
        )

    return 0 if receipt.ok else INPUT_PURITY_EXIT_CODE


COMMAND_SPEC = CommandSpec(
    name="gh-canon-audit",
    help="Runtime Canon Law 1 auditor for action envelopes, command lines, process trees, and trace bundles.",
    register_parser=register_parser,
    handler=cmd_gh_canon_audit,
    group="ghost-hands",
)
