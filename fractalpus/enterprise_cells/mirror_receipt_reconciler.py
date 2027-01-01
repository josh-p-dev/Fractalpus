"""Multi-workspace air-gap mirror sync & offline SHA-384 receipt reconciler (FN-2 #8985).

Pure Python 3.10+ stdlib only (zero third-party runtime dependencies).
Supports:
- Strict SHA-384 digest normalization and validation (constant-time comparisons)
- Fail-closed validation of workspace IDs, sync epochs, bundle IDs, and duplicates
- Canonical target epoch and root SHA-384 derivation (or explicit override validation)
- Detection of drifted, stale/out-of-order, missing, malformed, and conflicting workspaces
- Exact per-workspace remediation actions for every non-converged condition
- Atomic UTF-8 (no BOM) receipt and reconciliation report persistence via ``fractalpus.fs_atomic``
"""

from __future__ import annotations

import hmac
import json
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json

__all__ = [
    "MirrorReconciliationReport",
    "WorkspaceMirrorReceipt",
    "load_workspace_mirror_receipt",
    "reconcile_airgap_mirror_receipts",
    "write_workspace_mirror_receipt",
]

_SHA384_HEX_RE = re.compile(r"^[0-9a-f]{96}$")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_sha384_or_none(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    raw = value.strip().lower()
    if raw.startswith("sha384:"):
        raw = raw.split(":", 1)[1].strip()
    if not _SHA384_HEX_RE.fullmatch(raw):
        return None
    return raw


def _is_valid_epoch(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _normalize_workspace_id(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned if cleaned else None


@dataclass(frozen=True)
class WorkspaceMirrorReceipt:
    """Offline SHA-384 mirror replay receipt for a single workspace."""

    workspace_id: str
    root_sha384: str
    sync_epoch: int
    bundle_id: str
    replayed_at_utc: str = ""
    source_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "schema_version": "1.0",
            "workspace_id": self.workspace_id,
            "root_sha384": self.root_sha384,
            "sync_epoch": self.sync_epoch,
            "bundle_id": self.bundle_id,
            "replayed_at_utc": self.replayed_at_utc,
            "source_path": self.source_path,
        }

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> WorkspaceMirrorReceipt:
        """Construct a :class:`WorkspaceMirrorReceipt` from a raw mapping."""
        if not isinstance(data, Mapping):
            raise TypeError("Workspace mirror receipt must be a mapping.")
        raw_epoch = data.get("sync_epoch", 0)
        epoch = raw_epoch if isinstance(raw_epoch, int) and not isinstance(raw_epoch, bool) else -1
        return cls(
            workspace_id=str(data.get("workspace_id", "")),
            root_sha384=str(data.get("root_sha384", "")),
            sync_epoch=epoch,
            bundle_id=str(data.get("bundle_id", "")),
            replayed_at_utc=str(data.get("replayed_at_utc", "")),
            source_path=str(data.get("source_path", "")),
        )

    @classmethod
    def from_replay_result(
        cls,
        workspace_id: str,
        result: Any,
        sync_epoch: int,
    ) -> WorkspaceMirrorReceipt:
        """Build a receipt directly from an ``AirgapReplayResult``-like object."""
        ws_id = _normalize_workspace_id(workspace_id)
        if ws_id is None:
            raise ValueError("workspace_id must be a non-empty string.")
        source = ""
        receipt_path = getattr(result, "receipt_path", None)
        if receipt_path is not None:
            source = str(receipt_path)
        return cls(
            workspace_id=ws_id,
            root_sha384=str(getattr(result, "root_sha384", "")),
            sync_epoch=sync_epoch,
            bundle_id=str(getattr(result, "bundle_id", "")),
            replayed_at_utc=str(getattr(result, "replayed_at_utc", "")),
            source_path=source,
        )


@dataclass(frozen=True)
class MirrorReconciliationReport:
    """Result returned by :func:`reconcile_airgap_mirror_receipts`."""

    converged: bool
    expected_root_sha384: str
    expected_epoch: int
    expected_workspaces: tuple[str, ...]
    aligned_workspaces: tuple[str, ...]
    drifted_workspaces: tuple[str, ...]
    stale_workspaces: tuple[str, ...]
    missing_workspaces: tuple[str, ...]
    malformed_workspaces: tuple[str, ...]
    conflicting_workspaces: tuple[str, ...]
    remediation_actions: tuple[str, ...]
    reconciled_at_utc: str
    receipt_path: Path | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "schema_version": "1.0",
            "converged": self.converged,
            "expected_root_sha384": self.expected_root_sha384,
            "expected_epoch": self.expected_epoch,
            "expected_workspaces": list(self.expected_workspaces),
            "aligned_workspaces": list(self.aligned_workspaces),
            "drifted_workspaces": list(self.drifted_workspaces),
            "stale_workspaces": list(self.stale_workspaces),
            "missing_workspaces": list(self.missing_workspaces),
            "malformed_workspaces": list(self.malformed_workspaces),
            "conflicting_workspaces": list(self.conflicting_workspaces),
            "remediation_actions": list(self.remediation_actions),
            "reconciled_at_utc": self.reconciled_at_utc,
            "receipt_path": str(self.receipt_path) if self.receipt_path is not None else None,
        }


def write_workspace_mirror_receipt(
    receipt_path: Path | str,
    receipt: WorkspaceMirrorReceipt,
) -> Path:
    """Atomically write a single workspace mirror receipt as UTF-8 JSON (no BOM)."""
    out_path = Path(receipt_path)
    atomic_write_json(out_path, receipt.to_dict())
    return out_path


def load_workspace_mirror_receipt(receipt_path: Path | str) -> WorkspaceMirrorReceipt:
    """Load a workspace mirror receipt from a strict UTF-8 JSON file."""
    path = Path(receipt_path)
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise TypeError(f"Receipt file {path} must contain a JSON object.")
    return WorkspaceMirrorReceipt.from_mapping(raw)


def _persist_report_if_requested(
    report: MirrorReconciliationReport,
    report_path: Path | str | None,
) -> MirrorReconciliationReport:
    if report_path is None:
        return report
    out_path = Path(report_path)
    report_with_path = MirrorReconciliationReport(
        converged=report.converged,
        expected_root_sha384=report.expected_root_sha384,
        expected_epoch=report.expected_epoch,
        expected_workspaces=report.expected_workspaces,
        aligned_workspaces=report.aligned_workspaces,
        drifted_workspaces=report.drifted_workspaces,
        stale_workspaces=report.stale_workspaces,
        missing_workspaces=report.missing_workspaces,
        malformed_workspaces=report.malformed_workspaces,
        conflicting_workspaces=report.conflicting_workspaces,
        remediation_actions=report.remediation_actions,
        reconciled_at_utc=report.reconciled_at_utc,
        receipt_path=out_path,
    )
    atomic_write_json(out_path, report_with_path.to_dict())
    return report_with_path


def reconcile_airgap_mirror_receipts(
    receipts: Iterable[WorkspaceMirrorReceipt | Mapping[str, Any]],
    *,
    expected_workspaces: Sequence[str] = (),
    expected_root_sha384: str | None = None,
    expected_epoch: int | None = None,
    report_path: Path | str | None = None,
) -> MirrorReconciliationReport:
    """Reconcile offline air-gap SHA-384 mirror receipts across multiple workspaces.

    Fail-closed: returns ``converged=True`` only when at least one valid aligned
    workspace exists, ``expected_root_sha384`` is a valid 96-hex SHA-384 digest,
    and no drifted, stale, missing, malformed, or conflicting workspaces remain.
    """
    reconciled_at = _utc_now_iso()
    expected_ws_list = tuple(
        sorted(
            {
                ws
                for raw in expected_workspaces
                if (ws := _normalize_workspace_id(raw)) is not None
            }
        )
    )

    remediation: list[str] = []
    malformed: set[str] = set()
    conflicting: set[str] = set()
    valid_by_ws: dict[str, tuple[str, int, str]] = {}
    seen_invalid_idx = 0

    for item in receipts:
        if isinstance(item, WorkspaceMirrorReceipt):
            raw_ws = item.workspace_id
            raw_digest = item.root_sha384
            raw_epoch: Any = item.sync_epoch
            raw_bundle = item.bundle_id
        elif isinstance(item, Mapping):
            raw_ws = item.get("workspace_id")
            raw_digest = item.get("root_sha384")
            raw_epoch = item.get("sync_epoch")
            raw_bundle = item.get("bundle_id")
        else:
            seen_invalid_idx += 1
            label = f"<invalid:{seen_invalid_idx}>"
            malformed.add(label)
            remediation.append(
                f"Workspace {label}: receipt entry is not a WorkspaceMirrorReceipt or mapping."
            )
            continue

        ws_id = _normalize_workspace_id(raw_ws)
        if ws_id is None:
            seen_invalid_idx += 1
            label = f"<invalid:{seen_invalid_idx}>"
            malformed.add(label)
            remediation.append(
                f"Workspace {label}: invalid or empty workspace_id; regenerate mirror receipt."
            )
            continue

        norm_digest = _normalize_sha384_or_none(raw_digest)
        valid_epoch = _is_valid_epoch(raw_epoch)
        bundle_id = raw_bundle.strip() if isinstance(raw_bundle, str) else ""

        if norm_digest is None or not valid_epoch or not bundle_id:
            malformed.add(ws_id)
            reasons: list[str] = []
            if norm_digest is None:
                reasons.append("malformed root_sha384")
            if not valid_epoch:
                reasons.append("invalid sync_epoch")
            if not bundle_id:
                reasons.append("missing bundle_id")
            remediation.append(
                f"Workspace {ws_id}: {', '.join(reasons)}; re-replay signed bundle and regenerate receipt."
            )
            continue

        fingerprint = (norm_digest, int(raw_epoch), bundle_id)
        if ws_id in valid_by_ws:
            if valid_by_ws[ws_id] != fingerprint:
                conflicting.add(ws_id)
                remediation.append(
                    f"Workspace {ws_id}: conflicting duplicate mirror receipts detected; "
                    "deduplicate and re-sync from canonical air-gap bundle."
                )
            continue
        valid_by_ws[ws_id] = fingerprint

    # Drop conflicting workspaces from valid pool so they cannot anchor canonical target.
    clean_valid: dict[str, tuple[str, int, str]] = {
        ws_id: fp for ws_id, fp in valid_by_ws.items() if ws_id not in conflicting
    }

    target_epoch = -1
    if expected_epoch is not None:
        if not _is_valid_epoch(expected_epoch):
            remediation.append(
                f"Invalid expected_epoch {expected_epoch!r}; must be a non-negative integer."
            )
        else:
            target_epoch = int(expected_epoch)
    elif clean_valid:
        target_epoch = max(fp[1] for fp in clean_valid.values())

    target_root = ""
    if expected_root_sha384 is not None:
        norm_expected = _normalize_sha384_or_none(expected_root_sha384)
        if norm_expected is None:
            remediation.append(
                f"Invalid expected_root_sha384 {expected_root_sha384!r}; "
                "expected 96 lowercase hex SHA-384 characters."
            )
        else:
            target_root = norm_expected
    elif clean_valid and target_epoch >= 0:
        roots_at_epoch = [
            fp[0] for fp in clean_valid.values() if fp[1] == target_epoch
        ]
        if roots_at_epoch:
            counts = Counter(roots_at_epoch).most_common()
            if len(counts) == 1 or counts[0][1] > counts[1][1]:
                target_root = counts[0][0]
            else:
                target_root = ""
                remediation.append(
                    f"Ambiguous root_sha384 tie at epoch {target_epoch}; "
                    "supply explicit expected_root_sha384 to resolve divergence."
                )

    aligned: set[str] = set()
    drifted: set[str] = set()
    stale: set[str] = set()

    for ws_id, (digest, epoch, _bundle_id) in sorted(clean_valid.items()):
        is_stale = target_epoch >= 0 and epoch != target_epoch
        is_drifted = bool(target_root) and not hmac.compare_digest(digest, target_root)
        if is_stale:
            stale.add(ws_id)
            remediation.append(
                f"Workspace {ws_id}: sync_epoch {epoch} != expected_epoch {target_epoch}; "
                "re-sync workspace to target epoch."
            )
        if is_drifted:
            drifted.add(ws_id)
            remediation.append(
                f"Workspace {ws_id}: root_sha384 drift detected "
                f"(got {digest[:16]}..., expected {target_root[:16]}...); "
                "re-replay canonical signed bundle."
            )
        if not is_stale and not is_drifted and bool(target_root):
            aligned.add(ws_id)

    present_ws = set(valid_by_ws.keys()) | malformed | conflicting
    missing: set[str] = {ws for ws in expected_ws_list if ws not in present_ws}
    for ws_id in sorted(missing):
        remediation.append(
            f"Workspace {ws_id}: missing mirror receipt; replay signed bundle and collect receipt."
        )

    if not clean_valid and not malformed and not conflicting and not missing:
        remediation.append(
            "No workspace mirror receipts supplied; provide at least one verified receipt."
        )

    has_valid_target_root = _normalize_sha384_or_none(target_root) is not None
    converged = (
        len(aligned) >= 1
        and has_valid_target_root
        and not drifted
        and not stale
        and not missing
        and not malformed
        and not conflicting
        and not remediation
    )

    report = MirrorReconciliationReport(
        converged=converged,
        expected_root_sha384=target_root,
        expected_epoch=target_epoch,
        expected_workspaces=expected_ws_list,
        aligned_workspaces=tuple(sorted(aligned)),
        drifted_workspaces=tuple(sorted(drifted)),
        stale_workspaces=tuple(sorted(stale)),
        missing_workspaces=tuple(sorted(missing)),
        malformed_workspaces=tuple(sorted(malformed)),
        conflicting_workspaces=tuple(sorted(conflicting)),
        remediation_actions=tuple(remediation),
        reconciled_at_utc=reconciled_at,
    )
    return _persist_report_if_requested(report, report_path)
