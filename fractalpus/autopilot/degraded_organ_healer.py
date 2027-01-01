# cli-only-intentional: reason=Wired into live_reality_census.py for FB-3 (#8905); daemon_supervisor seam wiring tracked separately for disjoint globs expiry=2027-07-01
"""Autonomous degraded-organ self-triage and safe recovery playbook runner.

Maps degraded-organ findings to strict allowlisted local self-ops recovery
playbooks, executes a mandatory post-action verification probe, and fails
closed (``healed=False, escalated=True``) whenever a fault is unknown,
non-allowlisted, external/production-impacting, out-of-bounds, or still
failing after attempted remediation.
"""

from __future__ import annotations

import importlib
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.autopilot.cross_os_proc import reclaim_stale_lockfile

ALLOWLISTED_FAULT_KINDS: frozenset[str] = frozenset(
    {
        "stale_lockfile",
        "expired_cache",
        "module_import_error",
    }
)
DENIED_FAULT_KINDS: frozenset[str] = frozenset(
    {
        "unknown",
        "external_spend",
        "external_service",
        "production_db",
    }
)
PLAYBOOK_NAME_BY_FAULT_KIND: dict[str, str] = {
    "stale_lockfile": "reclaim_stale_lockfile",
    "expired_cache": "clear_expired_cache",
    "module_import_error": "reimport_module_probe",
}
DEFAULT_ALLOWED_MODULE_PREFIXES: tuple[str, ...] = ("fractalpus",)
_DEGRADED_STATUSES: frozenset[str] = frozenset({"fail", "warn", "degraded"})

PlaybookFn = Callable[["DegradedOrganFinding", Path], tuple[bool, str]]
ProbeFn = Callable[["DegradedOrganFinding", Path], bool]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class DegradedOrganFinding:
    """Structured finding describing a degraded or failing organ check."""

    organ_id: str
    check_id: str
    status: str
    severity: str
    fault_kind: str
    detail: str
    target_path: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "organ_id": self.organ_id,
            "check_id": self.check_id,
            "status": self.status,
            "severity": self.severity,
            "fault_kind": self.fault_kind,
            "detail": self.detail,
            "target_path": self.target_path,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class RecoveryPlaybookReceipt:
    """Immutable receipt emitted for each triaged degraded-organ finding."""

    organ_id: str
    playbook_name: str
    allowlisted: bool
    action_executed: bool
    probe_passed: bool
    healed: bool
    escalated: bool
    reason: str
    timestamp_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "organ_id": self.organ_id,
            "playbook_name": self.playbook_name,
            "allowlisted": self.allowlisted,
            "action_executed": self.action_executed,
            "probe_passed": self.probe_passed,
            "healed": self.healed,
            "escalated": self.escalated,
            "reason": self.reason,
            "timestamp_utc": self.timestamp_utc,
        }


def _resolve_safe_local_target(
    target_path: str,
    repo_root: Path,
) -> tuple[Path | None, str]:
    """Resolve ``target_path`` inside ``repo_root`` while blocking symlink/path escapes."""
    raw_text = target_path.strip()
    if not raw_text:
        return (None, "missing_target_path")
    if "\x00" in raw_text:
        return (None, "invalid_target_path_null_byte")

    root_resolved = repo_root.resolve()
    raw_path = Path(raw_text)
    candidate = raw_path if raw_path.is_absolute() else (root_resolved / raw_path)

    try:
        if candidate.is_symlink():
            return (None, "symlink_target_denied")
    except OSError as exc:
        return (None, f"stat_error:{type(exc).__name__}:{exc}")

    try:
        parent_resolved = candidate.parent.resolve()
        resolved = candidate.resolve()
    except OSError as exc:
        return (None, f"resolve_error:{type(exc).__name__}:{exc}")

    if not parent_resolved.is_relative_to(root_resolved):
        return (None, "path_escape_outside_repo_root")
    if not resolved.is_relative_to(root_resolved):
        return (None, "path_escape_outside_repo_root")
    if resolved == root_resolved:
        return (None, "target_cannot_be_repo_root")

    return (resolved, "ok")


def _extract_module_name(finding: DegradedOrganFinding) -> str:
    raw = finding.metadata.get("module_name")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return finding.target_path.strip()


def _is_allowed_module_name(
    module_name: str,
    allowed_prefixes: Sequence[str],
) -> bool:
    if not module_name:
        return False
    parts = module_name.split(".")
    if not all(part.isidentifier() for part in parts):
        return False
    return any(
        module_name == prefix or module_name.startswith(f"{prefix}.")
        for prefix in allowed_prefixes
        if prefix
    )


def _playbook_reclaim_stale_lockfile(
    finding: DegradedOrganFinding,
    repo_root: Path,
) -> tuple[bool, str]:
    target, status = _resolve_safe_local_target(finding.target_path, repo_root)
    if target is None:
        return (False, status)
    if target.is_dir():
        return (False, "target_is_directory")
    if not target.exists():
        return (True, "lockfile_already_absent")

    result = reclaim_stale_lockfile(target)
    if result.get("reclaimed"):
        return (True, f"reclaimed:{result.get('reason', 'stale')}")
    reason = str(result.get("reason", "not_reclaimed"))
    return (False, f"lockfile_not_reclaimed:{reason}")


def _probe_path_absent(
    finding: DegradedOrganFinding,
    repo_root: Path,
) -> bool:
    target, _ = _resolve_safe_local_target(finding.target_path, repo_root)
    if target is None:
        return False
    return not target.exists()


def _playbook_clear_expired_cache(
    finding: DegradedOrganFinding,
    repo_root: Path,
) -> tuple[bool, str]:
    target, status = _resolve_safe_local_target(finding.target_path, repo_root)
    if target is None:
        return (False, status)
    if target.is_dir():
        return (False, "target_is_directory")
    if not target.exists():
        return (True, "cache_already_absent")
    try:
        target.unlink(missing_ok=True)
    except OSError as exc:
        return (False, f"cache_unlink_failed:{type(exc).__name__}:{exc}")
    return (True, f"cache_cleared:{target.name}")


def _make_module_import_playbook(
    allowed_prefixes: Sequence[str],
) -> PlaybookFn:
    def _playbook(finding: DegradedOrganFinding, _repo_root: Path) -> tuple[bool, str]:
        module_name = _extract_module_name(finding)
        if not _is_allowed_module_name(module_name, allowed_prefixes):
            return (False, f"module_not_allowlisted:{module_name or 'empty'}")
        importlib.invalidate_caches()
        try:
            importlib.import_module(module_name)
        except Exception as exc:  # noqa: BLE001 - fail closed on arbitrary import errors
            return (False, f"module_import_failed:{type(exc).__name__}:{exc}")
        return (True, f"module_reimported:{module_name}")

    return _playbook


def _make_module_import_probe(
    allowed_prefixes: Sequence[str],
) -> ProbeFn:
    def _probe(finding: DegradedOrganFinding, _repo_root: Path) -> bool:
        module_name = _extract_module_name(finding)
        if not _is_allowed_module_name(module_name, allowed_prefixes):
            return False
        if module_name not in sys.modules:
            return False
        try:
            mod = importlib.import_module(module_name)
        except Exception:  # noqa: BLE001 - probe must fail closed
            return False
        return mod is not None

    return _probe


def _lookup_override(
    overrides: Mapping[str, Any] | None,
    finding: DegradedOrganFinding,
) -> Any | None:
    if not overrides:
        return None
    if finding.organ_id in overrides:
        return overrides[finding.organ_id]
    if finding.fault_kind in overrides:
        return overrides[finding.fault_kind]
    return None


def _is_allowlisted_fault_kind(fault_kind: str) -> bool:
    normalized = fault_kind.strip().lower()
    if normalized in DENIED_FAULT_KINDS:
        return False
    return normalized in ALLOWLISTED_FAULT_KINDS


def run_degraded_organ_recovery(
    findings: Sequence[DegradedOrganFinding],
    *,
    repo_root: str | Path = ".",
    playbooks: Mapping[str, PlaybookFn] | None = None,
    probes: Mapping[str, ProbeFn] | None = None,
    auto_execute: bool = True,
    allowed_module_prefixes: Sequence[str] = DEFAULT_ALLOWED_MODULE_PREFIXES,
) -> list[RecoveryPlaybookReceipt]:
    """Triage degraded-organ findings and execute only allowlisted safe playbooks.

    Fail-closed invariants:
    - Unknown, non-allowlisted, ``external_spend``, ``external_service``, and
      ``production_db`` findings are never executed and always escalated.
    - Every executed playbook must pass a post-action verification probe before
      ``healed=True`` is returned.
    - Any playbook or probe exception fails closed with ``escalated=True``.
    """
    root = Path(repo_root).resolve()
    default_playbooks: dict[str, PlaybookFn] = {
        "stale_lockfile": _playbook_reclaim_stale_lockfile,
        "expired_cache": _playbook_clear_expired_cache,
        "module_import_error": _make_module_import_playbook(allowed_module_prefixes),
    }
    default_probes: dict[str, ProbeFn] = {
        "stale_lockfile": _probe_path_absent,
        "expired_cache": _probe_path_absent,
        "module_import_error": _make_module_import_probe(allowed_module_prefixes),
    }

    receipts: list[RecoveryPlaybookReceipt] = []
    for finding in findings:
        ts = _utc_now_iso()
        fault_kind = finding.fault_kind.strip().lower()
        playbook_name = PLAYBOOK_NAME_BY_FAULT_KIND.get(fault_kind, f"denied:{fault_kind or 'empty'}")

        if not _is_allowlisted_fault_kind(fault_kind):
            receipts.append(
                RecoveryPlaybookReceipt(
                    organ_id=finding.organ_id,
                    playbook_name=playbook_name,
                    allowlisted=False,
                    action_executed=False,
                    probe_passed=False,
                    healed=False,
                    escalated=True,
                    reason=f"denied_non_allowlisted_fault:{fault_kind or 'empty'}",
                    timestamp_utc=ts,
                )
            )
            continue

        if not auto_execute:
            receipts.append(
                RecoveryPlaybookReceipt(
                    organ_id=finding.organ_id,
                    playbook_name=playbook_name,
                    allowlisted=True,
                    action_executed=False,
                    probe_passed=False,
                    healed=False,
                    escalated=True,
                    reason="auto_execute_disabled_triage_only",
                    timestamp_utc=ts,
                )
            )
            continue

        playbook_fn: PlaybookFn = _lookup_override(playbooks, finding) or default_playbooks[fault_kind]
        probe_fn: ProbeFn = _lookup_override(probes, finding) or default_probes[fault_kind]

        action_ok = False
        action_reason = "unknown"
        try:
            action_ok, action_reason = playbook_fn(finding, root)
        except Exception as exc:  # noqa: BLE001 - fail closed on playbook errors
            action_ok = False
            action_reason = f"playbook_error:{type(exc).__name__}:{exc}"

        if not action_ok:
            receipts.append(
                RecoveryPlaybookReceipt(
                    organ_id=finding.organ_id,
                    playbook_name=playbook_name,
                    allowlisted=True,
                    action_executed=True,
                    probe_passed=False,
                    healed=False,
                    escalated=True,
                    reason=action_reason,
                    timestamp_utc=ts,
                )
            )
            continue

        probe_passed = False
        probe_reason = action_reason
        try:
            probe_passed = bool(probe_fn(finding, root))
        except Exception as exc:  # noqa: BLE001 - fail closed on probe errors
            probe_passed = False
            probe_reason = f"probe_error:{type(exc).__name__}:{exc}"
        else:
            if not probe_passed:
                probe_reason = f"post_recovery_probe_failed:{action_reason}"

        healed = probe_passed
        receipts.append(
            RecoveryPlaybookReceipt(
                organ_id=finding.organ_id,
                playbook_name=playbook_name,
                allowlisted=True,
                action_executed=True,
                probe_passed=probe_passed,
                healed=healed,
                escalated=not healed,
                reason=probe_reason,
                timestamp_utc=ts,
            )
        )

    return receipts


def extract_degraded_findings_from_census(
    checks: Sequence[Mapping[str, Any]],
) -> list[DegradedOrganFinding]:
    """Convert failing/degraded census check dicts into ``DegradedOrganFinding`` objects."""
    findings: list[DegradedOrganFinding] = []
    for check in checks:
        status = str(check.get("status", "")).strip().lower()
        if status not in _DEGRADED_STATUSES:
            continue
        check_id = str(check.get("id", "unknown_check")).strip() or "unknown_check"
        detail = str(check.get("detail", "")).strip()
        evidence = check.get("evidence")
        meta = dict(evidence) if isinstance(evidence, Mapping) else {}
        target_path = str(meta.get("path", ""))
        severity = "high" if status == "fail" else "medium"
        fault_kind = "module_import_error" if check_id == "zero_unresolved_module_not_found" else "unknown"
        findings.append(
            DegradedOrganFinding(
                organ_id=check_id,
                check_id=check_id,
                status=status,
                severity=severity,
                fault_kind=fault_kind,
                detail=detail,
                target_path=target_path,
                metadata=meta,
            )
        )
    return findings


def summarize_recovery_receipts(
    receipts: Sequence[RecoveryPlaybookReceipt],
) -> dict[str, Any]:
    """Summarize a list of ``RecoveryPlaybookReceipt`` items for telemetry/reporting."""
    return {
        "total": len(receipts),
        "allowlisted": sum(1 for r in receipts if r.allowlisted),
        "actions_executed": sum(1 for r in receipts if r.action_executed),
        "probes_passed": sum(1 for r in receipts if r.probe_passed),
        "healed": sum(1 for r in receipts if r.healed),
        "escalated": sum(1 for r in receipts if r.escalated),
        "receipts": [r.to_dict() for r in receipts],
    }


__all__ = [
    "ALLOWLISTED_FAULT_KINDS",
    "DEFAULT_ALLOWED_MODULE_PREFIXES",
    "DENIED_FAULT_KINDS",
    "PLAYBOOK_NAME_BY_FAULT_KIND",
    "DegradedOrganFinding",
    "RecoveryPlaybookReceipt",
    "extract_degraded_findings_from_census",
    "run_degraded_organ_recovery",
    "summarize_recovery_receipts",
]
