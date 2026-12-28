"""Lifecycle consumption auditor facade for Fractalpus organs.

Rev 62 Pillar-4 Hard Law:
- Zero lifecycle invocation is never evidence of negative utility.
- Every record and integration backlog entry sets ``compost_eligible=False``.
- ``UNREALIZED_POTENTIAL`` entries always carry ``recommended_action="wire_into_lifecycle"``.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from fractalpus.auditor_cells.lifecycle_consumption import (
    auditor as _lc_auditor,
    graph as _lc_graph,
    receipts as _lc_receipts,
)

TRUE_LIFECYCLE_CONSUMED = _lc_auditor.TRUE_LIFECYCLE_CONSUMED
CLI_WRAPPER_ONLY = _lc_auditor.CLI_WRAPPER_ONLY
UNREALIZED_POTENTIAL = _lc_auditor.UNREALIZED_POTENTIAL
LIFECYCLE_CALLER_PREFIXES = _lc_graph.LIFECYCLE_CALLER_PREFIXES
OrganConsumptionRecord = _lc_auditor.OrganConsumptionRecord
IntegrationBacklogEntry = _lc_auditor.IntegrationBacklogEntry
LifecycleConsumptionReport = _lc_auditor.LifecycleConsumptionReport


def scan_lifecycle_consumption(
    repo_root: str | Path,
    *,
    include_transitive: bool = True,
) -> LifecycleConsumptionReport:
    """Scan ``repo_root`` and classify lifecycle consumption of every Fractalpus organ."""
    return _lc_auditor.scan_lifecycle_consumption(
        repo_root,
        include_transitive=include_transitive,
    )


def find_cli_wrapper_only_organs(
    repo_root: str | Path,
    *,
    include_transitive: bool = True,
) -> list[OrganConsumptionRecord]:
    """Return all organs classified as ``CLI_WRAPPER_ONLY``."""
    return _lc_auditor.find_cli_wrapper_only_organs(
        repo_root,
        include_transitive=include_transitive,
    )


def build_highest_leverage_backlog(
    records: Sequence[OrganConsumptionRecord],
    *,
    limit: int | None = None,
) -> list[IntegrationBacklogEntry]:
    """Rank all unconsumed organs by deterministic integration leverage."""
    return _lc_auditor.build_highest_leverage_backlog(records, limit=limit)


def build_audit_decision_receipts(
    report: LifecycleConsumptionReport,
    *,
    dry_run: bool = False,
    emit: bool = False,
    ops_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Build DecisionContractV1 + DecisionEffectV1 receipts for an audit report."""
    return _lc_receipts.build_audit_decision_receipts(
        report,
        dry_run=dry_run,
        emit=emit,
        ops_dir=ops_dir,
    )


def format_consumption_summary(report: LifecycleConsumptionReport) -> str:
    """Render a concise, deterministic plain-text summary of the audit report."""
    return _lc_receipts.format_consumption_summary(report)


__all__ = [
    "TRUE_LIFECYCLE_CONSUMED",
    "CLI_WRAPPER_ONLY",
    "UNREALIZED_POTENTIAL",
    "LIFECYCLE_CALLER_PREFIXES",
    "OrganConsumptionRecord",
    "IntegrationBacklogEntry",
    "LifecycleConsumptionReport",
    "scan_lifecycle_consumption",
    "find_cli_wrapper_only_organs",
    "build_highest_leverage_backlog",
    "build_audit_decision_receipts",
    "format_consumption_summary",
]
