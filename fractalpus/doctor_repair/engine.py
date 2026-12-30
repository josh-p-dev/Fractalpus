"""Orchestrator for the Fractalpus ``doctor --fix`` autonomous self-repair engine."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from fractalpus.doctor_repair.cards_leases import scan_and_repair_cards_and_leases
from fractalpus.doctor_repair.models import (
    FaultFinding,
    RepairAction,
    RepairReceipt,
    SafetySkip,
)
from fractalpus.doctor_repair.ops_state import scan_and_repair_ops_state
from fractalpus.doctor_repair.pid_locks import scan_and_repair_pid_locks
from fractalpus.doctor_repair.quarantine import (
    make_quarantine_timestamp,
    quarantine_file,
)
from fractalpus.doctor_repair.worktrees import scan_and_repair_worktrees

_EXCLUDED_OPS_JSON_NAMES = frozenset(
    {
        "fractalpus.lock.json",
        "doctor_repair_receipt.json",
    }
)


def _is_excluded_ops_json(path: Path) -> bool:
    name = path.name
    if name in _EXCLUDED_OPS_JSON_NAMES:
        return True
    if name.startswith(".reclaiming.") and name.endswith(".tmp"):
        return True
    lower = name.lower()
    if lower.endswith((".lock.json", "_lock.json")):
        return True
    return any(tok in lower for tok in ("shift", "card", "lease"))


def _atomic_remove(path: Path) -> None:
    tmp_path = path.with_name(f".reclaiming.{os.getpid()}.{path.name}.tmp")
    os.replace(path, tmp_path)
    tmp_path.unlink(missing_ok=True)


def _atomic_write_json(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, path)


def _scan_and_repair_torn_ops_json(
    repo_root: Path,
    *,
    quarantine_ts: str,
    dry_run: bool,
) -> tuple[
    list[FaultFinding],
    list[RepairAction],
    list[SafetySkip],
    list[dict[str, str]],
]:
    """Scan ``.ops/*.json`` and ``.ops/state/*.json`` for torn/non-UTF8 JSON and quarantine them."""
    findings: list[FaultFinding] = []
    repairs: list[RepairAction] = []
    skips: list[SafetySkip] = []
    quarantined: list[dict[str, str]] = []

    ops_dir = repo_root / ".ops"
    if not ops_dir.is_dir():
        return findings, repairs, skips, quarantined

    candidates: list[Path] = []
    for search_dir in (ops_dir, ops_dir / "state"):
        if not search_dir.is_dir():
            continue
        for entry in sorted(search_dir.iterdir()):
            if not entry.is_file() or entry.suffix != ".json":
                continue
            if "quarantine" in entry.parts:
                continue
            if _is_excluded_ops_json(entry):
                continue
            candidates.append(entry)

    for path in candidates:
        try:
            raw = path.read_text(encoding="utf-8")
            json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            rel_str = str(path.relative_to(repo_root))
            dest = quarantine_file(
                ops_dir, path, timestamp=quarantine_ts, dry_run=dry_run
            )
            detail = f"Torn or invalid JSON state file ({type(exc).__name__})"
            findings.append(
                FaultFinding(
                    category="ops_state",
                    code="torn_ops_json",
                    path=rel_str,
                    detail=detail,
                    metadata={"was_torn_json": True},
                )
            )
            if not dry_run:
                _atomic_remove(path)
            repairs.append(
                RepairAction(
                    category="ops_state",
                    code="torn_ops_json",
                    path=rel_str,
                    action="quarantine_and_remove",
                    detail=f"Quarantined and atomically removed {rel_str}",
                    applied=(not dry_run),
                    quarantined_to=str(dest),
                    metadata={"reclaimed_atomically": True, "was_torn_json": True},
                )
            )
            quarantined.append({"source": str(path), "destination": str(dest)})

    return findings, repairs, skips, quarantined


def _run_pass(
    repo_root: Path,
    *,
    quarantine_ts: str,
    dry_run: bool,
) -> tuple[
    list[FaultFinding],
    list[RepairAction],
    list[SafetySkip],
    list[dict[str, str]],
]:
    findings: list[FaultFinding] = []
    repairs: list[RepairAction] = []
    skips: list[SafetySkip] = []
    quarantined: list[dict[str, str]] = []

    f1, r1, s1 = scan_and_repair_pid_locks(repo_root, dry_run=dry_run)
    findings.extend(f1)
    repairs.extend(r1)
    skips.extend(s1)

    f2, r2, s2, q2 = scan_and_repair_cards_and_leases(
        repo_root, quarantine_ts=quarantine_ts, dry_run=dry_run
    )
    findings.extend(f2)
    repairs.extend(r2)
    skips.extend(s2)
    quarantined.extend(q2)

    f3, r3, s3 = scan_and_repair_worktrees(repo_root, dry_run=dry_run)
    findings.extend(f3)
    repairs.extend(r3)
    skips.extend(s3)

    f4, r4, s4, q4 = scan_and_repair_ops_state(
        repo_root, quarantine_ts=quarantine_ts, dry_run=dry_run
    )
    findings.extend(f4)
    repairs.extend(r4)
    skips.extend(s4)
    quarantined.extend(q4)

    f5, r5, s5, q5 = _scan_and_repair_torn_ops_json(
        repo_root, quarantine_ts=quarantine_ts, dry_run=dry_run
    )
    findings.extend(f5)
    repairs.extend(r5)
    skips.extend(s5)
    quarantined.extend(q5)

    return findings, repairs, skips, quarantined


def run_self_repair(
    repo_root: Path,
    *,
    dry_run: bool = False,
    yes: bool = False,
    write_receipt: bool = False,
) -> RepairReceipt:
    """Run all autonomous self-repair handlers and emit an auditable ``RepairReceipt``.

    - ``dry_run=True`` previews every planned repair without mutating disk or git.
    - ``dry_run=False`` applies safe repairs, then runs a read-only verification
      pass to compute ``after_fault_count`` and ``healthy``.
    - ``write_receipt=True`` (when ``dry_run=False``) persists the receipt atomically
      to ``<repo_root>/.ops/doctor_repair_receipt.json``.
    """
    _ = yes  # Reserved for future interactive confirmation gates
    t0 = time.perf_counter()
    resolved_root = Path(repo_root).expanduser().resolve()
    quarantine_ts = make_quarantine_timestamp()

    findings, repairs, skips, quarantined = _run_pass(
        resolved_root, quarantine_ts=quarantine_ts, dry_run=dry_run
    )
    before_count = len(findings)

    if dry_run:
        after_count = before_count
    else:
        post_findings, _, _, _ = _run_pass(
            resolved_root, quarantine_ts=quarantine_ts, dry_run=True
        )
        after_count = len(post_findings)

    duration_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    categories: dict[str, int] = {}
    for f in findings:
        categories[f.category] = categories.get(f.category, 0) + 1

    mode = "dry_run" if dry_run else "apply"
    idempotent = (after_count == 0) if not dry_run else (
        not any(r.applied for r in repairs)
    )

    receipt = RepairReceipt(
        repo_root=str(resolved_root),
        dry_run=dry_run,
        healthy=(after_count == 0),
        before_fault_count=before_count,
        after_fault_count=after_count,
        detected=[f.to_dict() for f in findings],
        repaired=[r.to_dict() for r in repairs],
        skipped_safety=[s.to_dict() for s in skips],
        quarantined_paths=quarantined,
        summary={
            "before_fault_count": before_count,
            "after_fault_count": after_count,
            "repaired_count": len(repairs),
            "skipped_safety_count": len(skips),
            "quarantined_count": len(quarantined),
            "faults_by_category": categories,
            "duration_ms": duration_ms,
            "idempotent": idempotent,
            "mode": mode,
            "receipt_version": "p48.atomic.v1",
        },
    )

    if write_receipt and not dry_run:
        receipt_path = resolved_root / ".ops" / "doctor_repair_receipt.json"
        _atomic_write_json(receipt_path, receipt.to_dict())

    return receipt
