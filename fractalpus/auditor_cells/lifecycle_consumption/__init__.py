"""Subpackage implementing Fractalpus's lifecycle consumption auditor."""

from __future__ import annotations

from .auditor import (
    CLI_WRAPPER_ONLY,
    TRUE_LIFECYCLE_CONSUMED,
    UNREALIZED_POTENTIAL,
    IntegrationBacklogEntry,
    LifecycleConsumptionReport,
    OrganConsumptionRecord,
    build_highest_leverage_backlog,
    find_cli_wrapper_only_organs,
    scan_lifecycle_consumption,
)
from .graph import LIFECYCLE_CALLER_PREFIXES
from .receipts import build_audit_decision_receipts, format_consumption_summary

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
