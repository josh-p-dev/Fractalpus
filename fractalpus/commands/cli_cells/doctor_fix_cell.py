"""Drop-in CLI cell for ``fractalpus doctor --fix`` autonomous self-repair."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.doctor_repair import RepairReceipt, run_self_repair
from fractalpus.scale_ops.ops_auto_compactor import (
    OpsAutoCompactConfig,
    run_ops_auto_compact,
)


def run_doctor_fix(
    repo_dir: Path,
    *,
    dry_run: bool = False,
    yes: bool = False,
) -> dict[str, Any]:
    """Execute the autonomous self-repair engine and return its JSON-serializable receipt."""
    receipt: RepairReceipt = run_self_repair(repo_dir, dry_run=dry_run, yes=yes)
    payload = receipt.to_dict()
    compact_receipt = run_ops_auto_compact(
        Path(repo_dir) / ".ops",
        config=OpsAutoCompactConfig(dry_run=dry_run, repo_root=Path(repo_dir)),
    )
    payload["ops_auto_compaction"] = compact_receipt.to_dict()
    return payload


def format_doctor_fix_human(receipt_dict: dict[str, Any]) -> str:
    """Format a self-repair receipt dict for human-readable terminal output."""
    receipt = RepairReceipt(
        repo_root=str(receipt_dict.get("repo_root", "")),
        dry_run=bool(receipt_dict.get("dry_run", False)),
        healthy=bool(receipt_dict.get("healthy", False)),
        before_fault_count=int(receipt_dict.get("before_fault_count", 0)),
        after_fault_count=int(receipt_dict.get("after_fault_count", 0)),
        detected=list(receipt_dict.get("detected") or []),
        repaired=list(receipt_dict.get("repaired") or []),
        skipped_safety=list(receipt_dict.get("skipped_safety") or []),
        quarantined_paths=list(receipt_dict.get("quarantined_paths") or []),
        summary=dict(receipt_dict.get("summary") or {}),
        schema_version=str(receipt_dict.get("schema_version", "1.0")),
    )
    text = receipt.format_human()
    comp = receipt_dict.get("ops_auto_compaction")
    if isinstance(comp, dict):
        mode = "DRY-RUN" if comp.get("dry_run") else "APPLY"
        sha = str(comp.get("sha384", ""))[:12]
        text += (
            f"\nops-auto-compact [{mode}] scanned={comp.get('scanned_count', 0)} "
            f"reclaimed={comp.get('reclaimed_count', 0)} "
            f"bytes={comp.get('bytes_reclaimed', 0)} "
            f"skipped={comp.get('skipped_count', 0)} sha384={sha}"
        )
    return text


def cmd_doctor_fix(args: argparse.Namespace) -> int:
    """Standalone CLI handler for ``fractalpus doctor-fix``."""
    repo_dir = Path(args.repo).expanduser().resolve() if getattr(args, "repo", None) else Path.cwd().resolve()
    dry_run = bool(getattr(args, "dry_run", False))
    yes = bool(getattr(args, "yes", False))
    as_json = bool(getattr(args, "json", False))
    receipt = run_doctor_fix(repo_dir, dry_run=dry_run, yes=yes)
    if as_json:
        print(json.dumps(receipt, indent=2), flush=True)
    else:
        print(format_doctor_fix_human(receipt), flush=True)
    return 0 if (dry_run or receipt.get("healthy", False)) else 1


def register_subcommands(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    """Register the ``doctor-fix`` drop-in subcommand."""
    parser = subparsers.add_parser(
        "doctor-fix",
        help="Run the autonomous self-repair engine (same engine as `fractalpus doctor --fix`).",
    )
    parser.add_argument("--repo", help="Repository directory to repair.")
    parser.add_argument("--dry-run", action="store_true", help="Preview planned repairs without mutating disk or git.")
    parser.add_argument("--yes", action="store_true", help="Confirm repairs without interactive prompts.")
    parser.add_argument("--json", action="store_true", help="Output structured JSON receipt.")
    parser.set_defaults(func=cmd_doctor_fix)
    return parser
