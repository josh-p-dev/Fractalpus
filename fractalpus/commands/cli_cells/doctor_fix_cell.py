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


def _classify_risk_and_reversibility(item: dict[str, Any]) -> tuple[str, str]:
    """Classify a planned repair item into ``(risk, reversibility)`` labels."""
    action = str(item.get("action") or "").lower()
    category = str(item.get("category") or "").lower()
    code = str(item.get("code") or "").lower()
    quarantined_to = item.get("quarantined_to")

    if quarantined_to or "quarantine" in action:
        return ("low", "reversible")
    if "force" in action or "reset" in action or "delete_branch" in action:
        return ("high", "irreversible")
    if any(tok in action for tok in ("rebuild", "init", "regenerate", "create", "repair")):
        return ("medium", "partially reversible")
    if "worktree" in category or "worktree" in code or "prune" in action:
        return ("low", "reversible")
    if any(tok in code or tok in category for tok in ("pid", "lock", "lease")) and "lockfile" not in code:
        return ("low", "irreversible")
    if any(tok in action for tok in ("unlink", "delete", "remove", "reclaim")):
        return ("low", "irreversible")
    return ("medium", "partially reversible")


def build_planned_actions(receipt_dict: dict[str, Any]) -> list[dict[str, Any]]:
    """Build normalized, structured ``planned_actions`` entries from a repair receipt."""
    planned: list[dict[str, Any]] = []

    for raw in receipt_dict.get("repaired") or []:
        if not isinstance(raw, dict):
            continue
        target = str(raw.get("path") or "")
        targets = [target] if target else []
        quarantined_to = raw.get("quarantined_to")
        if quarantined_to:
            q_str = str(quarantined_to)
            if q_str and q_str not in targets:
                targets.append(q_str)
        action_name = str(raw.get("action") or raw.get("code") or "repair")
        detail = str(raw.get("detail") or f"{action_name} {target}".strip())
        risk, reversibility = _classify_risk_and_reversibility(raw)
        planned.append(
            {
                "index": len(planned) + 1,
                "action": action_name,
                "description": detail,
                "targets": targets,
                "target_path": target,
                "risk": risk,
                "reversibility": reversibility,
                "category": str(raw.get("category") or "self_repair"),
                "code": str(raw.get("code") or ""),
                "source": "self_repair",
            }
        )

    comp = receipt_dict.get("ops_auto_compaction")
    if isinstance(comp, dict):
        for cand in comp.get("candidates") or []:
            if not isinstance(cand, dict):
                continue
            target = str(cand.get("path") or "")
            cat = str(cand.get("category") or "ops_bloat")
            reason = str(cand.get("reason") or "expired operational artifact")
            planned.append(
                {
                    "index": len(planned) + 1,
                    "action": "reclaim_expired_artifact",
                    "description": f"Reclaim expired {cat} artifact ({reason})",
                    "targets": [target] if target else [],
                    "target_path": target,
                    "risk": "low",
                    "reversibility": "irreversible",
                    "category": cat,
                    "code": "ops_auto_compact_candidate",
                    "source": "ops_auto_compaction",
                }
            )

    return planned


def format_planned_repairs_preview(receipt_dict: dict[str, Any]) -> str:
    """Render a plain-English, ASCII-safe Planned Repairs Preview for ``--fix --dry-run``."""
    raw_planned = receipt_dict.get("planned_actions")
    planned: list[dict[str, Any]] = (
        list(raw_planned) if isinstance(raw_planned, list) else build_planned_actions(receipt_dict)
    )
    skipped_safety = list(receipt_dict.get("skipped_safety") or [])

    lines = ["Planned Repairs Preview (dry-run -- no changes made)"]
    if not planned:
        lines.append("No repairs needed -- system looks healthy.")
        if skipped_safety:
            lines.append(
                f"Protected (skipped for safety): {len(skipped_safety)} item(s)."
            )
        return "\n".join(lines)

    for fallback_idx, item in enumerate(planned, start=1):
        idx = int(item.get("index") or fallback_idx)
        desc = str(item.get("description") or item.get("action") or "Planned repair")
        targets = [str(t) for t in (item.get("targets") or []) if t]
        if not targets and item.get("target_path"):
            targets = [str(item["target_path"])]
        target_str = ", ".join(targets) if targets else "(none)"
        risk = str(item.get("risk") or "medium")
        reversibility = str(item.get("reversibility") or "partially reversible")
        lines.append(f"{idx}. {desc}")
        lines.append(f"   Target: {target_str}")
        lines.append(f"   Risk: {risk} | Reversibility: {reversibility}")

    if skipped_safety:
        lines.append(
            f"Protected (skipped for safety): {len(skipped_safety)} item(s)."
        )
    lines.append("Next step: fractalpus doctor --fix")
    return "\n".join(lines)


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
    if dry_run:
        payload["planned_actions"] = build_planned_actions(payload)
    return payload


def format_doctor_fix_human(receipt_dict: dict[str, Any]) -> str:
    """Format a self-repair receipt dict for human-readable terminal output."""
    if bool(receipt_dict.get("dry_run", False)):
        text = format_planned_repairs_preview(receipt_dict)
    else:
        receipt = RepairReceipt(
            repo_root=str(receipt_dict.get("repo_root", "")),
            dry_run=False,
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
