"""Fail-closed PCP fidelity auditor (`ES-2 #8831`, Epic `#8827`).

Verifies that a Post-Compaction Prompt (PCP) preserves:
1. All required immutable hard wall identifiers (case-insensitive word-bounded
   exact match).
2. All required directives (whitespace-normalized exact substring match).
3. All required anchors (boundary-aware match preventing `#883` vs `#8831`
   prefix/suffix collisions).
4. The configured character budget (`max_pcp_chars`).

Pure Python 3.10+ standard library only.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.commute_copilot import IMMUTABLE_HARD_WALLS
from fractalpus.memory_cells.pcp_directive_retention_verifier import (
    CompactionDirectiveSnapshot,
    DirectiveRetentionReceipt,
    verify_pcp_directive_retention,
)
from fractalpus.memory_cells.reason_expiry_enforcer import (
    ExpiryAuditReport,
    RuleExpiryRecord,
    audit_reason_and_expiry,
)

__all__ = [
    "DEFAULT_MAX_PCP_CHARS",
    "SCHEMA_VERSION",
    "CompactionDirectiveSnapshot",
    "DirectiveRetentionReceipt",
    "PcpFidelityAuditError",
    "PcpFidelityAuditReport",
    "audit_pcp_fidelity",
    "verify_pcp_directive_retention",
]

SCHEMA_VERSION = "PcpFidelityAuditReportV1"
DEFAULT_MAX_PCP_CHARS = 32768


@dataclass
class PcpFidelityAuditReport:
    """Structured result of auditing a PCP document for fidelity."""

    schema_version: str = SCHEMA_VERSION
    passed: bool = False
    missing_hard_walls: list[str] = field(default_factory=list)
    missing_directives: list[str] = field(default_factory=list)
    missing_anchors: list[str] = field(default_factory=list)
    within_budget: bool = False
    pcp_chars: int = 0
    max_pcp_chars: int = DEFAULT_MAX_PCP_CHARS
    sha384: str = ""
    checked_utc: str = ""
    failure_reasons: list[str] = field(default_factory=list)
    reason_expiry_report: ExpiryAuditReport | None = None
    directive_retention_receipt: DirectiveRetentionReceipt | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "schema_version": self.schema_version,
            "passed": self.passed,
            "missing_hard_walls": list(self.missing_hard_walls),
            "missing_directives": list(self.missing_directives),
            "missing_anchors": list(self.missing_anchors),
            "within_budget": self.within_budget,
            "pcp_chars": self.pcp_chars,
            "max_pcp_chars": self.max_pcp_chars,
            "sha384": self.sha384,
            "checked_utc": self.checked_utc,
            "failure_reasons": list(self.failure_reasons),
            "reason_expiry_report": (
                self.reason_expiry_report.to_dict()
                if self.reason_expiry_report is not None
                else None
            ),
            "directive_retention_receipt": (
                self.directive_retention_receipt.to_dict()
                if self.directive_retention_receipt is not None
                else None
            ),
        }

    def to_json(self, *, indent: int | None = None) -> str:
        """Serialize the audit report as JSON."""
        return json.dumps(self.to_dict(), indent=indent)


class PcpFidelityAuditError(ValueError):
    """Raised when ``audit_pcp_fidelity(..., strict=True)`` fails closed."""

    def __init__(self, message: str, *, report: PcpFidelityAuditReport) -> None:
        super().__init__(message)
        self.report: PcpFidelityAuditReport = report


def _normalize_ws(value: str) -> str:
    return " ".join(value.split())


def audit_pcp_fidelity(
    pcp_text: str,
    *,
    required_directives: Sequence[str] = (),
    required_anchors: Sequence[str] = (),
    required_hard_walls: Sequence[str] = IMMUTABLE_HARD_WALLS,
    max_pcp_chars: int = DEFAULT_MAX_PCP_CHARS,
    reason_expiry_entries: Sequence[RuleExpiryRecord | Mapping[str, Any] | str] | None = None,
    now: datetime | None = None,
    check_reason_expiry_text: bool = False,
    compaction_snapshots: (
        Sequence[CompactionDirectiveSnapshot | Mapping[str, Any]] | None
    ) = None,
    mandatory_directive_ids: Sequence[str] = (),
    directive_patterns: Mapping[str, str] | None = None,
    directive_retention_receipt_path: str | Path | None = None,
    strict: bool = False,
) -> PcpFidelityAuditReport:
    """Audit ``pcp_text`` for required hard walls, directives, anchors, and budget.

    Fails closed (``passed=False``) when any required item is missing or the
    character budget is exceeded. When ``strict=True``, raises
    :class:`PcpFidelityAuditError` carrying the generated report.
    """
    pcp_chars = len(pcp_text)
    sha384 = hashlib.sha384(pcp_text.encode("utf-8")).hexdigest()
    within_budget = max_pcp_chars >= 0 and pcp_chars <= max_pcp_chars
    checked_utc = datetime.now(timezone.utc).isoformat()

    missing_hard_walls: list[str] = []
    for wall in required_hard_walls:
        pattern = re.compile(rf"\b{re.escape(wall)}\b", re.IGNORECASE)
        if not pattern.search(pcp_text):
            missing_hard_walls.append(wall)

    normalized_pcp = _normalize_ws(pcp_text)
    missing_directives: list[str] = []
    for directive in required_directives:
        if not directive.strip():
            continue
        if _normalize_ws(directive) not in normalized_pcp:
            missing_directives.append(directive)

    missing_anchors: list[str] = []
    for anchor in required_anchors:
        if not anchor.strip():
            continue
        pattern = re.compile(rf"(?<![\w#]){re.escape(anchor)}(?!\w)")
        if not pattern.search(pcp_text):
            missing_anchors.append(anchor)

    failure_reasons: list[str] = []
    if missing_hard_walls:
        failure_reasons.append(f"missing hard wall(s): {', '.join(missing_hard_walls)}")
    if missing_directives:
        failure_reasons.append(f"missing directive(s): {', '.join(missing_directives)}")
    if missing_anchors:
        failure_reasons.append(f"missing anchor(s): {', '.join(missing_anchors)}")
    if not within_budget:
        failure_reasons.append(
            f"PCP exceeds max_pcp_chars budget ({pcp_chars} > {max_pcp_chars})"
        )

    reason_expiry_report: ExpiryAuditReport | None = None
    if reason_expiry_entries is not None:
        reason_expiry_report = audit_reason_and_expiry(reason_expiry_entries, now=now)
    elif check_reason_expiry_text:
        reason_expiry_report = audit_reason_and_expiry(pcp_text, now=now)

    if reason_expiry_report is not None and not reason_expiry_report.compliant:
        failure_reasons.append(
            "reason+expiry audit failed for rule(s): "
            f"{', '.join(reason_expiry_report.non_compliant_rule_ids)}"
        )

    directive_retention_receipt: DirectiveRetentionReceipt | None = None
    if compaction_snapshots is not None:
        directive_retention_receipt = verify_pcp_directive_retention(
            compaction_snapshots,
            mandatory_directive_ids=mandatory_directive_ids,
            mandatory_hard_walls=required_hard_walls,
            directive_patterns=directive_patterns,
            receipt_path=directive_retention_receipt_path,
            strict=False,
        )
        if not directive_retention_receipt.retained:
            failure_reasons.append(
                "directive retention failed "
                f"(step={directive_retention_receipt.failing_step_index}): "
                f"{'; '.join(directive_retention_receipt.failure_reasons)}"
            )

    passed = not failure_reasons
    report = PcpFidelityAuditReport(
        schema_version=SCHEMA_VERSION,
        passed=passed,
        missing_hard_walls=missing_hard_walls,
        missing_directives=missing_directives,
        missing_anchors=missing_anchors,
        within_budget=within_budget,
        pcp_chars=pcp_chars,
        max_pcp_chars=max_pcp_chars,
        sha384=sha384,
        checked_utc=checked_utc,
        failure_reasons=failure_reasons,
        reason_expiry_report=reason_expiry_report,
        directive_retention_receipt=directive_retention_receipt,
    )

    if strict and not report.passed:
        raise PcpFidelityAuditError(
            f"PCP fidelity audit failed: {'; '.join(report.failure_reasons)}",
            report=report,
        )

    return report
