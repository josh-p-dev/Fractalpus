"""Pure-stdlib multi-workspace telemetry retention and Bucket-A redaction enforcer.

Combines strict workspace-isolated TTL pruning with fail-closed Bucket-A
redaction and leak scanning. Reuses ``fractalpus.fs_atomic`` for atomic writes
and ``fractalpus.security.egress_redactor`` for secret/local-path scrubbing.
Receipts and exceptions never echo raw secret values, email addresses, or
machine-local host paths.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_bytes, atomic_write_json
from fractalpus.security.egress_redactor import (
    EgressRedactionHit,
    EgressRedactionResult,
    redact_egress_text,
)

_EMAIL_PLACEHOLDER = "[REDACTED_EMAIL]"
_EMAIL_PATTERN = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_DEFAULT_EXTENSIONS: tuple[str, ...] = (".log", ".json", ".jsonl", ".txt", ".md")


class RetentionLeakError(RuntimeError):
    """Raised fail-closed when active telemetry retains unredacted Bucket-A leaks.

    Exception messages intentionally report only rule/category IDs and counts,
    never raw secret, email, or machine-local path values.
    """


@dataclass(frozen=True)
class RetentionPolicy:
    """Policy governing multi-workspace telemetry retention and redaction."""

    ttl_seconds: float = 7.0 * 24.0 * 3600.0
    redact_in_place: bool = True
    fail_closed_on_leak: bool = True
    receipt_path: Path | None = None
    extensions: tuple[str, ...] = _DEFAULT_EXTENSIONS

    def __post_init__(self) -> None:
        if self.ttl_seconds < 0:
            raise ValueError("ttl_seconds must be non-negative")


@dataclass(frozen=True)
class WorkspaceRetentionReport:
    """Per-workspace retention and Bucket-A compliance summary.

    Uses ``workspace_id`` (a safe label) rather than raw machine-local paths.
    """

    workspace_id: str
    files_scanned: int = 0
    expired_files_pruned: int = 0
    reclaimed_bytes: int = 0
    files_redacted: int = 0
    redaction_hits: int = 0
    leak_violations: int = 0
    violation_rules: tuple[str, ...] = ()
    compliant: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "workspace_id": self.workspace_id,
            "files_scanned": self.files_scanned,
            "expired_files_pruned": self.expired_files_pruned,
            "reclaimed_bytes": self.reclaimed_bytes,
            "files_redacted": self.files_redacted,
            "redaction_hits": self.redaction_hits,
            "leak_violations": self.leak_violations,
            "violation_rules": list(self.violation_rules),
            "compliant": self.compliant,
        }


@dataclass(frozen=True)
class RetentionComplianceReceipt:
    """Aggregate receipt emitted by :func:`enforce_telemetry_retention_and_redaction`."""

    workspaces_scanned: int
    files_scanned: int
    expired_files_pruned: int
    reclaimed_bytes: int
    files_redacted: int
    redaction_hits: int
    leak_violations: int
    compliant: bool
    per_workspace: tuple[WorkspaceRetentionReport, ...] = field(default_factory=tuple)
    enforced_at_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "1.0",
            "workspaces_scanned": self.workspaces_scanned,
            "files_scanned": self.files_scanned,
            "expired_files_pruned": self.expired_files_pruned,
            "reclaimed_bytes": self.reclaimed_bytes,
            "files_redacted": self.files_redacted,
            "redaction_hits": self.redaction_hits,
            "leak_violations": self.leak_violations,
            "compliant": self.compliant,
            "per_workspace": [report.to_dict() for report in self.per_workspace],
            "enforced_at_utc": self.enforced_at_utc,
        }


def _default_redactor(text: str) -> EgressRedactionResult:
    result = redact_egress_text(text)
    scrubbed, email_count = _EMAIL_PATTERN.subn(_EMAIL_PLACEHOLDER, result.redacted_text)
    if email_count == 0:
        return result
    hits = list(result.hits)
    hits.append(
        EgressRedactionHit(
            category="pii_email",
            rule_id="email_address",
            count=email_count,
        )
    )
    return EgressRedactionResult(
        redacted_text=scrubbed,
        clean=False,
        hits=hits,
        fail_closed_triggered=result.fail_closed_triggered,
    )


def _normalize_workspaces(
    workspaces: Sequence[Path | str] | Mapping[str, Path | str],
) -> list[tuple[str, Path]]:
    if isinstance(workspaces, Mapping):
        return [(str(label), Path(path)) for label, path in workspaces.items()]
    normalized: list[tuple[str, Path]] = []
    for idx, raw_path in enumerate(workspaces):
        path_obj = Path(raw_path)
        label = path_obj.name or f"workspace_{idx}"
        normalized.append((label, path_obj))
    return normalized


def _is_within_root(root: Path, candidate: Path) -> bool:
    try:
        candidate.relative_to(root)
    except ValueError:
        return False
    return True


def _matches_extension(path: Path, extensions: tuple[str, ...]) -> bool:
    if not extensions:
        return True
    suffix = path.suffix.lower()
    return any(suffix == ext.lower() for ext in extensions)


def enforce_telemetry_retention_and_redaction(
    workspaces: Sequence[Path | str] | Mapping[str, Path | str],
    policy: RetentionPolicy | None = None,
    *,
    now_epoch: float | None = None,
    redactor: Callable[[str], EgressRedactionResult] | None = None,
) -> RetentionComplianceReceipt:
    """Enforce TTL retention pruning and Bucket-A redaction across workspaces.

    Iterates each workspace strictly within its resolved root (skipping symlinks
    and any path that escapes the root). Expired files older than
    ``policy.ttl_seconds`` are pruned and their sizes counted in
    ``reclaimed_bytes``. Active matching UTF-8 files are redacted atomically
    (when ``policy.redact_in_place`` is True) and re-scanned fail-closed using
    :func:`fractalpus.telemetry_cells.redacted_support_bundle.scan_bundle_text_for_leaks`.
    """
    from fractalpus.telemetry_cells.redacted_support_bundle import (
        scan_bundle_text_for_leaks,
    )

    active_policy = policy if policy is not None else RetentionPolicy()
    active_redactor = redactor if redactor is not None else _default_redactor
    reference_now = float(now_epoch) if now_epoch is not None else time.time()

    reports: list[WorkspaceRetentionReport] = []
    total_files_scanned = 0
    total_expired_pruned = 0
    total_reclaimed_bytes = 0
    total_files_redacted = 0
    total_redaction_hits = 0
    total_leak_violations = 0
    all_violation_rules: set[str] = set()

    for workspace_id, raw_root in _normalize_workspaces(workspaces):
        if not raw_root.exists() or not raw_root.is_dir():
            reports.append(WorkspaceRetentionReport(workspace_id=workspace_id, compliant=True))
            continue

        resolved_root = raw_root.resolve()
        ws_files_scanned = 0
        ws_expired_pruned = 0
        ws_reclaimed_bytes = 0
        ws_files_redacted = 0
        ws_redaction_hits = 0
        ws_leak_violations = 0
        ws_violation_rules: set[str] = set()

        for candidate in sorted(resolved_root.rglob("*")):
            if candidate.is_symlink() or not candidate.is_file():
                continue
            resolved_candidate = candidate.resolve()
            if not _is_within_root(resolved_root, resolved_candidate):
                continue

            try:
                stat_result = resolved_candidate.stat()
            except OSError:
                continue

            ws_files_scanned += 1
            age_seconds = reference_now - stat_result.st_mtime
            if age_seconds > active_policy.ttl_seconds:
                file_size = stat_result.st_size
                try:
                    resolved_candidate.unlink()
                except OSError:
                    continue
                ws_expired_pruned += 1
                ws_reclaimed_bytes += file_size
                continue

            if not _matches_extension(resolved_candidate, active_policy.extensions):
                continue

            try:
                raw_bytes = resolved_candidate.read_bytes()
                original_text = raw_bytes.decode("utf-8", errors="strict")
            except (OSError, UnicodeDecodeError):
                continue

            redaction_result = active_redactor(original_text)
            hit_count = sum(hit.count for hit in redaction_result.hits)
            text_to_scan = original_text

            if (
                (hit_count > 0 or redaction_result.redacted_text != original_text)
                and active_policy.redact_in_place
            ):
                atomic_write_bytes(
                    resolved_candidate,
                    redaction_result.redacted_text.encode("utf-8"),
                )
                ws_files_redacted += 1
                ws_redaction_hits += hit_count
                text_to_scan = redaction_result.redacted_text

            leaks = scan_bundle_text_for_leaks(text_to_scan)
            if leaks:
                ws_leak_violations += len(leaks)
                ws_violation_rules.update(leaks)
                all_violation_rules.update(leaks)

        ws_compliant = ws_leak_violations == 0
        reports.append(
            WorkspaceRetentionReport(
                workspace_id=workspace_id,
                files_scanned=ws_files_scanned,
                expired_files_pruned=ws_expired_pruned,
                reclaimed_bytes=ws_reclaimed_bytes,
                files_redacted=ws_files_redacted,
                redaction_hits=ws_redaction_hits,
                leak_violations=ws_leak_violations,
                violation_rules=tuple(sorted(ws_violation_rules)),
                compliant=ws_compliant,
            )
        )
        total_files_scanned += ws_files_scanned
        total_expired_pruned += ws_expired_pruned
        total_reclaimed_bytes += ws_reclaimed_bytes
        total_files_redacted += ws_files_redacted
        total_redaction_hits += ws_redaction_hits
        total_leak_violations += ws_leak_violations

    receipt = RetentionComplianceReceipt(
        workspaces_scanned=len(reports),
        files_scanned=total_files_scanned,
        expired_files_pruned=total_expired_pruned,
        reclaimed_bytes=total_reclaimed_bytes,
        files_redacted=total_files_redacted,
        redaction_hits=total_redaction_hits,
        leak_violations=total_leak_violations,
        compliant=(total_leak_violations == 0),
        per_workspace=tuple(reports),
        enforced_at_utc=datetime.now(timezone.utc).isoformat(),
    )

    if active_policy.receipt_path is not None:
        atomic_write_json(
            Path(active_policy.receipt_path),
            receipt.to_dict(),
            indent=2,
            sort_keys=True,
        )

    if active_policy.fail_closed_on_leak and total_leak_violations > 0:
        rules_csv = ",".join(sorted(all_violation_rules))
        raise RetentionLeakError(
            f"telemetry_retention_leak_detected violations={total_leak_violations} rules={rules_csv}"
        )

    return receipt


__all__ = [
    "RetentionComplianceReceipt",
    "RetentionLeakError",
    "RetentionPolicy",
    "WorkspaceRetentionReport",
    "enforce_telemetry_retention_and_redaction",
]
