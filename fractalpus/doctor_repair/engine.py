"""Orchestrator for the Fractalpus ``doctor --fix`` autonomous self-repair engine."""

from __future__ import annotations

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
from fractalpus.doctor_repair.quarantine import make_quarantine_timestamp
from fractalpus.doctor_repair.worktrees import scan_and_repair_worktrees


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

    return findings, repairs, skips, quarantined


def run_self_repair(
    repo_root: Path,
    *,
    dry_run: bool = False,
    yes: bool = False,
) -> RepairReceipt:
    """Run all autonomous self-repair handlers and emit an auditable ``RepairReceipt``.

    - ``dry_run=True`` previews every planned repair without mutating disk or git.
    - ``dry_run=False`` applies safe repairs, then runs a read-only verification
      pass to compute ``after_fault_count`` and ``healthy``.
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

    return RepairReceipt(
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
        },
    )
