"""Safe dry-run-first Doctor Auto-Remediation Planner & Executor.

Maps structured doctor findings into auditable, reversible remediation actions
with strict fail-closed safety rails:

- ``dry_run=True`` by default on all execution entrypoints.
- Zero shell deletion commands (no ``rm -rf``, no ``subprocess`` calls).
- Strictly confined to repo-local ``.ops/`` boundaries; rejects path traversal,
  escaping symlinks, ``.git/``, active worktrees, and non-Fractalpus paths.
- Fail-closed on unknown finding kinds or malformed targets.
- Reversible archive + JSON audit receipts under
  ``.ops/remediation_archive/<run_id>/`` with ``rollback_remediation()``.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.doctor_cells._common import (
    DEFAULT_STALE_TTL_SECONDS,
    _atomic_write_json,
    _is_pid_alive,
    _parse_iso,
)

SCHEMA_VERSION = "1.0"
UTF8_BOM = b"\xef\xbb\xbf"
ARCHIVE_DIR_NAME = "remediation_archive"

SUPPORTED_FINDING_KINDS: frozenset[str] = frozenset(
    {
        "stale_lockfile",
        "utf8_bom_json",
        "drifted_checksum_manifest",
        "orphaned_scratch_dir",
    }
)

_KIND_ALIASES: dict[str, str] = {
    "stale_lockfile": "stale_lockfile",
    "lock.upgrade_stale": "stale_lockfile",
    "utf8_bom_json": "utf8_bom_json",
    "ops.utf8_bom_json": "utf8_bom_json",
    "drifted_checksum_manifest": "drifted_checksum_manifest",
    "ops.checksum_manifest_drift": "drifted_checksum_manifest",
    "orphaned_scratch_dir": "orphaned_scratch_dir",
    "ops.orphaned_scratch": "orphaned_scratch_dir",
}

_ALLOWED_SCRATCH_PARENTS: frozenset[str] = frozenset({"scratch", "tmp"})


@dataclass(frozen=True)
class RemediationFinding:
    """Normalized doctor finding input for the remediation planner."""

    kind: str
    target: str
    finding_id: str = ""
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class RemediationAction:
    """A single planned or executed remediation step."""

    action_id: str
    kind: str
    target: str
    operation: str
    status: str  # planned | rejected | applied | skipped | failed
    allowed: bool
    reversible: bool
    reason: str = ""
    backup_path: str | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RemediationPlan:
    """Structured dry-run remediation plan."""

    schema_version: str
    run_id: str
    repo_root: str
    created_utc: str
    dry_run: bool
    actions: list[RemediationAction] = field(default_factory=list)

    @property
    def executable_count(self) -> int:
        return sum(1 for a in self.actions if a.allowed and a.status == "planned")

    @property
    def rejected_count(self) -> int:
        return sum(1 for a in self.actions if not a.allowed or a.status == "rejected")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "run_id": self.run_id,
            "repo_root": self.repo_root,
            "created_utc": self.created_utc,
            "dry_run": self.dry_run,
            "executable_count": self.executable_count,
            "rejected_count": self.rejected_count,
            "actions": [a.to_dict() for a in self.actions],
        }


@dataclass
class RemediationReceipt:
    """Audit receipt returned by ``execute_remediation_plan`` / ``remediate_findings``."""

    schema_version: str
    run_id: str
    repo_root: str
    dry_run: bool
    executed_utc: str
    archive_dir: str | None
    receipt_path: str | None
    actions: list[RemediationAction] = field(default_factory=list)

    @property
    def applied_count(self) -> int:
        return sum(1 for a in self.actions if a.status == "applied")

    @property
    def rejected_count(self) -> int:
        return sum(1 for a in self.actions if a.status == "rejected")

    @property
    def failed_count(self) -> int:
        return sum(1 for a in self.actions if a.status == "failed")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "run_id": self.run_id,
            "repo_root": self.repo_root,
            "dry_run": self.dry_run,
            "executed_utc": self.executed_utc,
            "archive_dir": self.archive_dir,
            "receipt_path": self.receipt_path,
            "applied_count": self.applied_count,
            "rejected_count": self.rejected_count,
            "failed_count": self.failed_count,
            "actions": [a.to_dict() for a in self.actions],
        }


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_run_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"remed-{stamp}-{uuid.uuid4().hex[:8]}"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_path(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _normalize_finding(raw: RemediationFinding | Mapping[str, Any]) -> RemediationFinding | None:
    if isinstance(raw, RemediationFinding):
        return raw
    if not isinstance(raw, Mapping):
        return None
    kind = str(raw.get("kind") or raw.get("id") or "").strip()
    target = raw.get("target")
    if target is None and isinstance(raw.get("evidence"), Mapping):
        evidence = raw["evidence"]
        target = evidence.get("path") or evidence.get("target") or evidence.get("lock_path")
    target_str = str(target).strip() if isinstance(target, (str, Path)) else ""
    finding_id = str(raw.get("finding_id") or raw.get("id") or "").strip()
    details_raw = raw.get("details")
    if not isinstance(details_raw, Mapping) and isinstance(raw.get("evidence"), Mapping):
        details_raw = raw["evidence"]
    details = dict(details_raw) if isinstance(details_raw, Mapping) else {}
    return RemediationFinding(
        kind=kind,
        target=target_str,
        finding_id=finding_id,
        details=details,
    )


def _has_parent_traversal(raw_target: str) -> bool:
    normalized = raw_target.replace("\\", "/")
    parts = [p for p in normalized.split("/") if p]
    return ".." in parts


def _contains_git_or_worktree_marker(path: Path) -> bool:
    parts_lower = {p.lower() for p in path.parts}
    if ".git" in parts_lower or "worktrees" in parts_lower:
        return True
    return bool(path.is_dir() and (path / ".git").exists())


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _validate_ops_target(
    repo_root: Path,
    raw_target: str,
    *,
    must_exist: bool = True,
) -> tuple[Path | None, str | None]:
    """Fail-closed path validator confining all mutations strictly to ``<repo_root>/.ops``."""
    if not raw_target or not isinstance(raw_target, str):
        return None, "missing_or_empty_target"
    if "\x00" in raw_target:
        return None, "null_byte_in_target"
    if _has_parent_traversal(raw_target):
        return None, "path_traversal_rejected"

    repo_resolved = repo_root.resolve()
    ops_root = (repo_resolved / ".ops").resolve()

    candidate = Path(raw_target)
    if not candidate.is_absolute():
        candidate = repo_resolved / candidate

    if _contains_git_or_worktree_marker(candidate):
        return None, "git_or_worktree_path_forbidden"

    # Reject symlinks on the target itself or any intermediate segment inside repo_root
    # that resolves outside ops_root.
    check_path = candidate
    while True:
        if check_path.is_symlink():
            try:
                resolved_link = check_path.resolve(strict=False)
            except OSError:
                return None, "unresolvable_symlink_rejected"
            if not _is_within(resolved_link, ops_root):
                return None, "symlink_escapes_ops_boundary"
        if check_path == check_path.parent or check_path == repo_resolved:
            break
        check_path = check_path.parent

    try:
        resolved = candidate.resolve(strict=False)
    except OSError:
        return None, "unresolvable_target_path"

    if _contains_git_or_worktree_marker(resolved):
        return None, "git_or_worktree_path_forbidden"

    if resolved == ops_root or not _is_within(resolved, ops_root):
        return None, "target_outside_ops_boundary"

    # Never allow mutating the remediation archive itself.
    archive_root = (ops_root / ARCHIVE_DIR_NAME).resolve()
    if resolved == archive_root or _is_within(resolved, archive_root):
        return None, "remediation_archive_protected"

    if must_exist and not resolved.exists():
        return None, "target_not_found"

    return resolved, None


def _is_lockfile_stale(path: Path, details: Mapping[str, Any]) -> tuple[bool, str]:
    """Return ``(is_stale, reason)`` for a lockfile inside ``.ops/``."""
    ttl_seconds = float(details.get("stale_ttl_seconds", DEFAULT_STALE_TTL_SECONDS))
    now = datetime.now(timezone.utc)

    raw_pid: int | None = None
    created_dt: datetime | None = None
    try:
        text = path.read_text(encoding="utf-8-sig").strip()
        if text.startswith("{"):
            payload = json.loads(text)
            if isinstance(payload, dict):
                if isinstance(payload.get("pid"), int):
                    raw_pid = payload["pid"]
                for ts_key in ("created_utc", "timestamp", "acquired_utc"):
                    val = payload.get(ts_key)
                    if isinstance(val, str):
                        created_dt = _parse_iso(val)
                        if created_dt is not None:
                            break
        elif text.isdigit():
            raw_pid = int(text)
    except (OSError, ValueError):
        pass

    if raw_pid is not None:
        if _is_pid_alive(raw_pid):
            return False, f"lock_holder_pid_alive:{raw_pid}"
        return True, f"dead_pid:{raw_pid}"

    if created_dt is not None:
        age = (now - created_dt).total_seconds()
        if age >= ttl_seconds:
            return True, f"expired_ttl:{int(age)}s"
        return False, f"lock_within_ttl:{int(age)}s"

    try:
        mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
        age = (now - mtime).total_seconds()
        if age >= ttl_seconds:
            return True, f"expired_mtime:{int(age)}s"
        return False, f"lock_mtime_fresh:{int(age)}s"
    except OSError:
        return False, "lock_stat_failed"


def _plan_single_finding(
    repo_root: Path,
    finding: RemediationFinding,
    index: int,
) -> RemediationAction:
    action_id = f"act-{index:03d}"
    canonical_kind = _KIND_ALIASES.get(finding.kind)
    if canonical_kind is None or canonical_kind not in SUPPORTED_FINDING_KINDS:
        return RemediationAction(
            action_id=action_id,
            kind=finding.kind or "unknown",
            target=finding.target,
            operation="none",
            status="rejected",
            allowed=False,
            reversible=False,
            reason=f"unsupported_finding_kind:{finding.kind or 'empty'}",
        )

    resolved, err = _validate_ops_target(repo_root, finding.target, must_exist=True)
    if err is not None or resolved is None:
        return RemediationAction(
            action_id=action_id,
            kind=canonical_kind,
            target=finding.target,
            operation="none",
            status="rejected",
            allowed=False,
            reversible=False,
            reason=err or "invalid_target",
        )

    ops_root = (repo_root.resolve() / ".ops").resolve()
    rel_from_repo = resolved.relative_to(repo_root.resolve()).as_posix()

    if canonical_kind == "stale_lockfile":
        if not resolved.is_file() or resolved.suffix.lower() != ".lock":
            return RemediationAction(
                action_id=action_id,
                kind=canonical_kind,
                target=rel_from_repo,
                operation="archive_stale_lockfile",
                status="rejected",
                allowed=False,
                reversible=False,
                reason="target_must_be_ops_lock_file",
            )
        stale, stale_reason = _is_lockfile_stale(resolved, finding.details)
        if not stale:
            return RemediationAction(
                action_id=action_id,
                kind=canonical_kind,
                target=rel_from_repo,
                operation="archive_stale_lockfile",
                status="rejected",
                allowed=False,
                reversible=False,
                reason=stale_reason,
            )
        return RemediationAction(
            action_id=action_id,
            kind=canonical_kind,
            target=rel_from_repo,
            operation="archive_stale_lockfile",
            status="planned",
            allowed=True,
            reversible=True,
            reason=stale_reason,
        )

    if canonical_kind == "utf8_bom_json":
        if not resolved.is_file() or resolved.suffix.lower() != ".json":
            return RemediationAction(
                action_id=action_id,
                kind=canonical_kind,
                target=rel_from_repo,
                operation="strip_utf8_bom_json",
                status="rejected",
                allowed=False,
                reversible=False,
                reason="target_must_be_ops_json_file",
            )
        raw_bytes = resolved.read_bytes()
        if not raw_bytes.startswith(UTF8_BOM):
            return RemediationAction(
                action_id=action_id,
                kind=canonical_kind,
                target=rel_from_repo,
                operation="strip_utf8_bom_json",
                status="skipped",
                allowed=False,
                reversible=True,
                reason="no_utf8_bom_present",
            )
        try:
            json.loads(raw_bytes[len(UTF8_BOM) :].decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return RemediationAction(
                action_id=action_id,
                kind=canonical_kind,
                target=rel_from_repo,
                operation="strip_utf8_bom_json",
                status="rejected",
                allowed=False,
                reversible=False,
                reason="invalid_json_after_bom_strip",
            )
        return RemediationAction(
            action_id=action_id,
            kind=canonical_kind,
            target=rel_from_repo,
            operation="strip_utf8_bom_json",
            status="planned",
            allowed=True,
            reversible=True,
            reason="utf8_bom_detected_valid_json",
        )

    if canonical_kind == "drifted_checksum_manifest":
        if not resolved.is_file() or resolved.suffix.lower() != ".json":
            return RemediationAction(
                action_id=action_id,
                kind=canonical_kind,
                target=rel_from_repo,
                operation="reconcile_checksum_manifest",
                status="rejected",
                allowed=False,
                reversible=False,
                reason="target_must_be_ops_manifest_json",
            )
        try:
            manifest = json.loads(resolved.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return RemediationAction(
                action_id=action_id,
                kind=canonical_kind,
                target=rel_from_repo,
                operation="reconcile_checksum_manifest",
                status="rejected",
                allowed=False,
                reversible=False,
                reason="malformed_manifest_json",
            )
        if not isinstance(manifest, dict):
            return RemediationAction(
                action_id=action_id,
                kind=canonical_kind,
                target=rel_from_repo,
                operation="reconcile_checksum_manifest",
                status="rejected",
                allowed=False,
                reversible=False,
                reason="manifest_root_must_be_object",
            )
        entries = manifest.get("files") if isinstance(manifest.get("files"), dict) else manifest
        if not entries:
            return RemediationAction(
                action_id=action_id,
                kind=canonical_kind,
                target=rel_from_repo,
                operation="reconcile_checksum_manifest",
                status="rejected",
                allowed=False,
                reversible=False,
                reason="manifest_has_no_entries",
            )
        for rel_entry in entries:
            if not isinstance(rel_entry, str) or _has_parent_traversal(rel_entry):
                return RemediationAction(
                    action_id=action_id,
                    kind=canonical_kind,
                    target=rel_from_repo,
                    operation="reconcile_checksum_manifest",
                    status="rejected",
                    allowed=False,
                    reversible=False,
                    reason=f"unsafe_manifest_entry:{rel_entry}",
                )
            entry_path = (repo_root.resolve() / rel_entry).resolve(strict=False)
            if not _is_within(entry_path, repo_root.resolve()) or _contains_git_or_worktree_marker(
                entry_path
            ):
                return RemediationAction(
                    action_id=action_id,
                    kind=canonical_kind,
                    target=rel_from_repo,
                    operation="reconcile_checksum_manifest",
                    status="rejected",
                    allowed=False,
                    reversible=False,
                    reason=f"manifest_entry_outside_repo:{rel_entry}",
                )
        return RemediationAction(
            action_id=action_id,
            kind=canonical_kind,
            target=rel_from_repo,
            operation="reconcile_checksum_manifest",
            status="planned",
            allowed=True,
            reversible=True,
            reason="checksum_manifest_ready_for_reconciliation",
        )

    # orphaned_scratch_dir
    if not resolved.is_dir():
        return RemediationAction(
            action_id=action_id,
            kind=canonical_kind,
            target=rel_from_repo,
            operation="archive_orphaned_scratch_dir",
            status="rejected",
            allowed=False,
            reversible=False,
            reason="target_must_be_directory",
        )
    rel_ops = resolved.relative_to(ops_root)
    if len(rel_ops.parts) < 2 or rel_ops.parts[0].lower() not in _ALLOWED_SCRATCH_PARENTS:
        return RemediationAction(
            action_id=action_id,
            kind=canonical_kind,
            target=rel_from_repo,
            operation="archive_orphaned_scratch_dir",
            status="rejected",
            allowed=False,
            reversible=False,
            reason="target_not_under_ops_scratch_or_tmp",
        )
    return RemediationAction(
        action_id=action_id,
        kind=canonical_kind,
        target=rel_from_repo,
        operation="archive_orphaned_scratch_dir",
        status="planned",
        allowed=True,
        reversible=True,
        reason="orphaned_scratch_dir_eligible_for_archive",
    )


def plan_remediations(
    repo_root: Path | str,
    findings: Sequence[RemediationFinding | Mapping[str, Any]],
    *,
    run_id: str | None = None,
) -> RemediationPlan:
    """Build a dry-run-first remediation plan without mutating the filesystem."""
    root = Path(repo_root).resolve()
    plan = RemediationPlan(
        schema_version=SCHEMA_VERSION,
        run_id=run_id or _new_run_id(),
        repo_root=str(root),
        created_utc=_utc_iso(),
        dry_run=True,
    )
    for idx, raw in enumerate(findings, start=1):
        norm = _normalize_finding(raw)
        if norm is None:
            plan.actions.append(
                RemediationAction(
                    action_id=f"act-{idx:03d}",
                    kind="malformed",
                    target="",
                    operation="none",
                    status="rejected",
                    allowed=False,
                    reversible=False,
                    reason="malformed_finding_payload",
                )
            )
            continue
        plan.actions.append(_plan_single_finding(root, norm, idx))
    return plan


def _backup_destination(archive_dir: Path, action_id: str, rel_target: str) -> Path:
    safe_rel = Path(rel_target)
    dest = archive_dir / action_id / safe_rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    return dest


def execute_remediation_plan(
    plan: RemediationPlan,
    *,
    dry_run: bool = True,
) -> RemediationReceipt:
    """Execute a ``RemediationPlan``. Defaults to ``dry_run=True`` (no mutations)."""
    root = Path(plan.repo_root).resolve()
    if dry_run:
        return RemediationReceipt(
            schema_version=SCHEMA_VERSION,
            run_id=plan.run_id,
            repo_root=str(root),
            dry_run=True,
            executed_utc=_utc_iso(),
            archive_dir=None,
            receipt_path=None,
            actions=[RemediationAction(**asdict(a)) for a in plan.actions],
        )

    archive_dir = root / ".ops" / ARCHIVE_DIR_NAME / plan.run_id
    archive_dir.mkdir(parents=True, exist_ok=True)
    executed_actions: list[RemediationAction] = []

    for planned in plan.actions:
        act = RemediationAction(**asdict(planned))
        if not act.allowed or act.status != "planned":
            executed_actions.append(act)
            continue

        resolved, err = _validate_ops_target(root, act.target, must_exist=True)
        if err is not None or resolved is None:
            act.status = "rejected"
            act.allowed = False
            act.reason = err or "revalidation_failed"
            executed_actions.append(act)
            continue

        backup_dest = _backup_destination(archive_dir, act.action_id, act.target)

        try:
            if act.operation == "archive_stale_lockfile":
                shutil.move(str(resolved), str(backup_dest))
                act.backup_path = backup_dest.relative_to(root).as_posix()
                act.status = "applied"
                act.details["archived_from"] = act.target

            elif act.operation == "strip_utf8_bom_json":
                original = resolved.read_bytes()
                if not original.startswith(UTF8_BOM):
                    act.status = "skipped"
                    act.reason = "no_utf8_bom_present"
                else:
                    stripped = original[len(UTF8_BOM) :]
                    json.loads(stripped.decode("utf-8"))
                    shutil.copy2(resolved, backup_dest)
                    tmp = resolved.with_suffix(resolved.suffix + ".remed.tmp")
                    tmp.write_bytes(stripped)
                    os.replace(tmp, resolved)
                    act.backup_path = backup_dest.relative_to(root).as_posix()
                    act.status = "applied"
                    act.details["original_sha256"] = _sha256_bytes(original)
                    act.details["new_sha256"] = _sha256_bytes(stripped)

            elif act.operation == "reconcile_checksum_manifest":
                shutil.copy2(resolved, backup_dest)
                manifest = json.loads(resolved.read_text(encoding="utf-8-sig"))
                has_files_key = isinstance(manifest.get("files"), dict)
                entries = manifest["files"] if has_files_key else manifest
                reconciled: dict[str, str] = {}
                changed_entries: list[str] = []
                for rel_entry, old_hash in entries.items():
                    entry_path = (root / rel_entry).resolve(strict=False)
                    if not entry_path.is_file():
                        raise ValueError(f"manifest_target_missing:{rel_entry}")
                    new_hash = _sha256_path(entry_path)
                    reconciled[rel_entry] = new_hash
                    if new_hash != old_hash:
                        changed_entries.append(rel_entry)
                if has_files_key:
                    manifest["files"] = reconciled
                    manifest["reconciled_utc"] = _utc_iso()
                else:
                    manifest = reconciled
                _atomic_write_json(resolved, manifest)
                act.backup_path = backup_dest.relative_to(root).as_posix()
                act.status = "applied"
                act.details["reconciled_entries"] = changed_entries

            elif act.operation == "archive_orphaned_scratch_dir":
                shutil.move(str(resolved), str(backup_dest))
                act.backup_path = backup_dest.relative_to(root).as_posix()
                act.status = "applied"
                act.details["archived_dir"] = act.target

            else:
                act.status = "rejected"
                act.allowed = False
                act.reason = f"unknown_operation:{act.operation}"
        except (OSError, ValueError, shutil.Error) as exc:
            act.status = "failed"
            act.reason = f"execution_error:{exc}"

        executed_actions.append(act)

    receipt_path = archive_dir / "receipt.json"
    receipt = RemediationReceipt(
        schema_version=SCHEMA_VERSION,
        run_id=plan.run_id,
        repo_root=str(root),
        dry_run=False,
        executed_utc=_utc_iso(),
        archive_dir=archive_dir.relative_to(root).as_posix(),
        receipt_path=receipt_path.relative_to(root).as_posix(),
        actions=executed_actions,
    )
    _atomic_write_json(receipt_path, receipt.to_dict())
    return receipt


def remediate_findings(
    repo_root: Path | str,
    findings: Sequence[RemediationFinding | Mapping[str, Any]],
    *,
    dry_run: bool = True,
    run_id: str | None = None,
) -> RemediationReceipt:
    """Plan and optionally execute remediations. Defaults to ``dry_run=True``."""
    plan = plan_remediations(repo_root, findings, run_id=run_id)
    return execute_remediation_plan(plan, dry_run=dry_run)


def rollback_remediation(
    repo_root: Path | str,
    run_id: str,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Restore archived files/directories from a previous remediation receipt."""
    root = Path(repo_root).resolve()
    ops_root = (root / ".ops").resolve()
    archive_dir = (ops_root / ARCHIVE_DIR_NAME / run_id).resolve()
    if not _is_within(archive_dir, ops_root / ARCHIVE_DIR_NAME):
        raise ValueError("invalid_run_id_boundary")
    receipt_path = archive_dir / "receipt.json"
    if not receipt_path.is_file():
        raise FileNotFoundError(f"remediation receipt not found: {receipt_path}")

    receipt_data = json.loads(receipt_path.read_text(encoding="utf-8-sig"))
    restored: list[str] = []
    skipped: list[str] = []

    for act in reversed(receipt_data.get("actions", [])):
        if act.get("status") != "applied":
            continue
        backup_rel = act.get("backup_path")
        target_rel = act.get("target")
        if not backup_rel or not target_rel:
            continue

        backup_path = (root / backup_rel).resolve()
        if not _is_within(backup_path, archive_dir) or not backup_path.exists():
            skipped.append(str(target_rel))
            continue

        target_path, err = _validate_ops_target(root, str(target_rel), must_exist=False)
        if err is not None or target_path is None:
            skipped.append(str(target_rel))
            continue

        if dry_run:
            restored.append(str(target_rel))
            continue

        target_path.parent.mkdir(parents=True, exist_ok=True)
        if backup_path.is_dir():
            if target_path.exists():
                skipped.append(str(target_rel))
                continue
            shutil.move(str(backup_path), str(target_path))
        else:
            tmp = target_path.with_suffix(target_path.suffix + ".restore.tmp")
            shutil.copy2(backup_path, tmp)
            os.replace(tmp, target_path)
        restored.append(str(target_rel))

    return {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "dry_run": dry_run,
        "restored": restored,
        "skipped": skipped,
    }


__all__ = [
    "ARCHIVE_DIR_NAME",
    "SCHEMA_VERSION",
    "SUPPORTED_FINDING_KINDS",
    "RemediationAction",
    "RemediationFinding",
    "RemediationPlan",
    "RemediationReceipt",
    "execute_remediation_plan",
    "plan_remediations",
    "remediate_findings",
    "rollback_remediation",
]
