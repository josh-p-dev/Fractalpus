"""DecisionContractV1/DecisionEffectV1 receipts, surface inference, and summary formatting."""

from __future__ import annotations

import ast
from collections.abc import Sequence
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .graph import (
    CLI_WRAPPER_ONLY,
    TRUE_LIFECYCLE_CONSUMED,
    UNREALIZED_POTENTIAL,
    _extract_string_elements,
)

if TYPE_CHECKING:
    from .auditor import LifecycleConsumptionReport, OrganConsumptionRecord

_PRODUCER_ID = "fractalpus.auditor_cells.lifecycle_consumption_auditor"
_CONSUMER_ID = "fractalpus.organ_activation_audit"
_ACTIVATION_MECHANISM = "auditor_cells.scan_lifecycle_consumption"

_DECISION_MARKERS: frozenset[str] = frozenset(
    {
        "DecisionContractV1",
        "DecisionEffectV1",
        "record_organ_activation",
        "DECISION_CONTRACT_SCHEMA",
        "DECISION_EFFECT_SCHEMA",
    }
)

_SURFACE_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (
        ("hook", "guard", "gate", "policy", "watchdog", "shield", "safety", "firewall"),
        "hooks/",
    ),
    (("mcp", "rpc", "server", "bridge"), "mcp_server/"),
    (
        ("ship", "release", "merge", "deploy", "git", "branch", "commit", "pr_"),
        "ship/",
    ),
    (
        (
            "consolidat",
            "digest",
            "memory",
            "ledger",
            "rsi",
            "audit",
            "report",
            "census",
            "retro",
            "summary",
            "reflect",
            "effective_work",
        ),
        "consolidation/",
    ),
    (
        (
            "supervis",
            "daemon",
            "monitor",
            "health",
            "recovery",
            "sentinel",
            "scheduler",
            "heartbeat",
            "retry",
            "watch",
        ),
        "supervisor/",
    ),
    (
        (
            "cli",
            "cmd",
            "command",
            "format",
            "render",
            "display",
            "onboard",
            "doctor",
            "status",
        ),
        "commands/cli_cells/",
    ),
    (
        (
            "bus",
            "swarm",
            "dispatch",
            "route",
            "lane",
            "queue",
            "worker",
            "wave",
            "handoff",
            "mission",
            "task",
            "orchestr",
            "agent",
        ),
        "bus_cells/",
    ),
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _extract_public_symbols(tree: ast.Module) -> tuple[str, ...]:
    has_dunder_all = False
    exported: list[str] = []
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            if any(isinstance(t, ast.Name) and t.id == "__all__" for t in stmt.targets):
                has_dunder_all = True
                exported = _extract_string_elements(stmt.value)
        elif isinstance(stmt, ast.AnnAssign):
            if isinstance(stmt.target, ast.Name) and stmt.target.id == "__all__":
                if stmt.value is not None:
                    has_dunder_all = True
                    exported = _extract_string_elements(stmt.value)
        elif isinstance(stmt, ast.AugAssign):
            if (
                isinstance(stmt.target, ast.Name)
                and stmt.target.id == "__all__"
                and isinstance(stmt.op, ast.Add)
            ):
                has_dunder_all = True
                exported.extend(_extract_string_elements(stmt.value))
    if has_dunder_all:
        return tuple(sorted(set(exported)))

    names: list[str] = []
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if not stmt.name.startswith("_"):
                names.append(stmt.name)
    return tuple(sorted(set(names)))


def _detect_decision_instrumentation(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in _DECISION_MARKERS:
            return True
        if isinstance(node, ast.Attribute) and node.attr in _DECISION_MARKERS:
            return True
        if isinstance(node, ast.alias) and node.name in _DECISION_MARKERS:
            return True
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value in _DECISION_MARKERS:
                return True
    return False


def _count_loc(source: str) -> int:
    count = 0
    for line in source.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            count += 1
    return count


def _count_stmts(tree: ast.Module) -> int:
    return sum(1 for node in ast.walk(tree) if isinstance(node, ast.stmt))


def _infer_target_surface(subpackage: str, organ_id: str) -> str:
    sub_lower = subpackage.lower()
    organ_lower = organ_id.lower()
    for haystack in (sub_lower, organ_lower):
        for keywords, surface in _SURFACE_RULES:
            if any(kw in haystack for kw in keywords):
                return surface
    return "consolidation/"


def _compute_graph_digest(records: Sequence[OrganConsumptionRecord]) -> str:
    payload = [
        [
            rec.organ_id,
            rec.classification,
            list(rec.imported_by),
            list(rec.invoked_by),
            list(rec.import_only_callers),
        ]
        for rec in sorted(records, key=lambda r: r.organ_id)
    ]
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def build_audit_decision_receipts(
    report: LifecycleConsumptionReport,
    *,
    dry_run: bool = False,
    emit: bool = False,
    ops_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Build DecisionContractV1 + DecisionEffectV1 receipts for an audit report."""
    contract_schema = "DecisionContractV1"
    effect_schema = "DecisionEffectV1"
    try:
        from fractalpus.effective_work import (
            DECISION_CONTRACT_SCHEMA,
            DECISION_EFFECT_SCHEMA,
        )

        contract_schema = DECISION_CONTRACT_SCHEMA
        effect_schema = DECISION_EFFECT_SCHEMA
    except Exception:
        pass

    provenance = "dry_run" if dry_run else "live_execution"
    changed = (not dry_run) and (report.total_organs > 0)
    decision_contract: dict[str, Any] = {
        "schema_version": contract_schema,
        "producer_id": _PRODUCER_ID,
        "identified_consumer": _CONSUMER_ID,
        "activation_mechanism": _ACTIVATION_MECHANISM,
        "default_on": True,
    }
    decision_effect: dict[str, Any] = {
        "schema_version": effect_schema,
        "producer_id": _PRODUCER_ID,
        "claimed_state": "EFFECTIVE" if changed else "INVOKED",
        "provenance": provenance,
        "crash_count": 0,
        "behavioral_delta": {
            "changed": changed,
            "certified_by": _CONSUMER_ID,
            "counts": dict(report.counts),
            "backlog_count": len(report.highest_leverage_unconsumed),
            "graph_digest": report.graph_digest,
        },
    }
    digest_payload = json.dumps(
        {
            "decision_contract": decision_contract,
            "decision_effect": decision_effect,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    receipt_digest = hashlib.sha256(digest_payload).hexdigest()[:16]

    emitted = False
    emitted_record: dict[str, Any] | None = None
    if emit and not dry_run:
        try:
            from fractalpus.octopus_ledger.emitter import record_organ_activation

            emitted_record = record_organ_activation(
                _PRODUCER_ID,
                phase="audit",
                invoked=True,
                effective=changed,
                ops_dir=ops_dir,
                provenance=provenance,
                decision_contract=decision_contract,
                decision_effect=decision_effect,
                detail={
                    "receipt_digest": receipt_digest,
                    "graph_digest": report.graph_digest,
                    "total_organs": report.total_organs,
                    "counts": dict(report.counts),
                },
            )
            emitted = emitted_record is not None
        except Exception:
            emitted = False
            emitted_record = None

    return {
        "decision_contract": decision_contract,
        "decision_effect": decision_effect,
        "receipt_digest": receipt_digest,
        "provenance": provenance,
        "dry_run": bool(dry_run),
        "emitted": emitted,
        "emitted_record": emitted_record,
    }


def format_consumption_summary(report: LifecycleConsumptionReport) -> str:
    """Render a concise, deterministic plain-text summary of the audit report."""
    lines: list[str] = [
        f"Lifecycle Consumption Audit (schema v{report.schema_version})",
        f"repo_root: {report.repo_root}",
        f"include_transitive: {report.include_transitive} | graph_digest: {report.graph_digest}",
        (
            f"total_organs: {report.total_organs} | "
            f"{TRUE_LIFECYCLE_CONSUMED}: {report.counts.get(TRUE_LIFECYCLE_CONSUMED, 0)} | "
            f"{CLI_WRAPPER_ONLY}: {report.counts.get(CLI_WRAPPER_ONLY, 0)} | "
            f"{UNREALIZED_POTENTIAL}: {report.counts.get(UNREALIZED_POTENTIAL, 0)}"
        ),
        (
            f"command_wrappers: {len(report.command_wrappers)} | "
            f"parse_errors: {len(report.parse_errors)}"
        ),
    ]
    backlog = report.highest_leverage_unconsumed
    if backlog:
        shown = backlog[:10]
        lines.append(
            f"Top unconsumed integration leverage ({len(shown)} of {len(backlog)}):"
        )
        for entry in shown:
            lines.append(
                f"  #{entry.rank} [{entry.classification}] {entry.organ_id} "
                f"score={entry.leverage_score:.2f} -> {entry.suggested_target_surface} "
                f"({entry.recommended_action})"
            )
    else:
        lines.append("Top unconsumed integration leverage: none")
    lines.append(
        "Rev 62 Pillar-4: Zero lifecycle callers indicate unrealized integration potential "
        "(compost_eligible=False; wire into lifecycle surfaces, no deletion or Borax composting)."
    )
    return "\n".join(lines)
