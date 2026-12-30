"""Structured data models for the Fractalpus autonomous self-repair engine."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class FaultFinding:
    """A single detected fault in a Fractalpus repository or runtime state."""

    category: str
    code: str
    path: str
    detail: str
    severity: str = "error"
    safe_to_repair: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "code": self.code,
            "path": self.path,
            "detail": self.detail,
            "severity": self.severity,
            "safe_to_repair": self.safe_to_repair,
            "metadata": dict(self.metadata),
        }


@dataclass
class RepairAction:
    """A planned or applied self-repair action."""

    category: str
    code: str
    path: str
    action: str
    detail: str
    applied: bool = False
    quarantined_to: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "category": self.category,
            "code": self.code,
            "path": self.path,
            "action": self.action,
            "detail": self.detail,
            "applied": self.applied,
            "metadata": dict(self.metadata),
        }
        if self.quarantined_to is not None:
            out["quarantined_to"] = self.quarantined_to
        return out


@dataclass
class SafetySkip:
    """A live, locked, active, or dirty resource intentionally preserved for safety."""

    category: str
    code: str
    path: str
    reason: str
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "code": self.code,
            "path": self.path,
            "reason": self.reason,
            "metadata": dict(self.metadata),
        }


@dataclass
class RepairReceipt:
    """Auditable before/after receipt emitted by ``run_self_repair``."""

    repo_root: str
    dry_run: bool
    healthy: bool
    before_fault_count: int
    after_fault_count: int
    detected: list[dict[str, Any]] = field(default_factory=list)
    repaired: list[dict[str, Any]] = field(default_factory=list)
    skipped_safety: list[dict[str, Any]] = field(default_factory=list)
    quarantined_paths: list[dict[str, str]] = field(default_factory=list)
    summary: dict[str, Any] = field(default_factory=dict)
    schema_version: str = "1.0"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "repo_root": self.repo_root,
            "dry_run": self.dry_run,
            "healthy": self.healthy,
            "before_fault_count": self.before_fault_count,
            "after_fault_count": self.after_fault_count,
            "detected": list(self.detected),
            "repaired": list(self.repaired),
            "skipped_safety": list(self.skipped_safety),
            "quarantined_paths": list(self.quarantined_paths),
            "summary": dict(self.summary),
        }

    def format_human(self) -> str:
        mode = "DRY-RUN" if self.dry_run else "FIX"
        lines = [
            f"Fractalpus Self-Repair ({mode}) — {self.repo_root}",
            (
                f"  Before faults: {self.before_fault_count} | "
                f"Repaired: {len(self.repaired)} | "
                f"Skipped (safety): {len(self.skipped_safety)} | "
                f"Quarantined: {len(self.quarantined_paths)} | "
                f"After faults: {self.after_fault_count}"
            ),
        ]
        for item in self.repaired:
            verb = "WOULD REPAIR" if not item.get("applied") else "REPAIRED"
            lines.append(
                f"  [{verb}] {item.get('category')}/{item.get('code')}: "
                f"{item.get('path')} — {item.get('detail')}"
            )
        for item in self.skipped_safety:
            lines.append(
                f"  [SKIPPED_SAFETY] {item.get('category')}/{item.get('code')}: "
                f"{item.get('path')} — {item.get('reason')}"
            )
        status = "HEALTHY" if self.healthy else "NEEDS_ATTENTION"
        lines.append(f"  Self-Repair Result: {status}")
        return "\n".join(lines)
