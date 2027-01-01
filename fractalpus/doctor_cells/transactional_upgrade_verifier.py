"""Stage-verify-swap transactional upgrade integrity verifier for ``fractalpus doctor``.

Pure Python 3.10+ stdlib only (``python -I`` safe, zero external dependencies).
"""

from __future__ import annotations

import hashlib
import shutil
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_replace_with_retry, atomic_write_json

from ._common import _make_check, _read_json, _resolve_ops_dir

__all__ = [
    "UpgradeTransactionReceipt",
    "check_transactional_upgrade_integrity",
    "detect_orphaned_staging_artifacts",
    "stage_verify_swap",
]

_RECEIPTS_SUBDIR = "upgrade_receipts"
_STAGING_SUBDIR = "upgrade_staging"
_LATEST_RECEIPT_NAME = "latest_upgrade_receipt.json"
_ORPHAN_SUFFIXES: tuple[str, ...] = (".staging", ".upgrade.tmp", ".bak.upgrade")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _sha256_path(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


@dataclass(frozen=True)
class UpgradeTransactionReceipt:
    """Immutable receipt recorded for a stage-verify-swap upgrade transaction."""

    tx_id: str
    target_path: str
    staged_path: str
    expected_sha256: str
    actual_sha256: str
    status: str
    rollback_reason: str | None = None
    backup_path: str | None = None
    verified_at_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize this receipt to a JSON-compatible dict."""
        return asdict(self)


def _persist_receipt(receipt_dir: Path | None, receipt: UpgradeTransactionReceipt) -> None:
    if receipt_dir is None:
        return
    receipt_dir.mkdir(parents=True, exist_ok=True)
    payload = receipt.to_dict()
    atomic_write_json(receipt_dir / f"tx_{receipt.tx_id}.json", payload)
    atomic_write_json(receipt_dir / _LATEST_RECEIPT_NAME, payload)


def stage_verify_swap(
    target_path: Path | str,
    staged_path: Path | str,
    *,
    expected_sha256: str | None = None,
    verifier: Callable[[Path], bool | None] | None = None,
    receipt_dir: Path | str | None = None,
    tx_id: str | None = None,
) -> UpgradeTransactionReceipt:
    """Verify ``staged_path`` (SHA-256 + callback) and atomically swap into ``target_path``.

    On any verification or swap failure, ``target_path`` is left intact (or restored
    from backup if a swap was attempted) and a ``rolled_back`` receipt is returned
    and atomically persisted when ``receipt_dir`` is provided.
    """
    target = Path(target_path)
    staged = Path(staged_path)
    receipts = Path(receipt_dir) if receipt_dir is not None else None
    resolved_tx_id = tx_id or uuid.uuid4().hex[:12]
    expected_norm = expected_sha256.strip().lower() if isinstance(expected_sha256, str) else ""
    now_iso = _utc_now_iso()

    if not staged.is_file():
        receipt = UpgradeTransactionReceipt(
            tx_id=resolved_tx_id,
            target_path=str(target),
            staged_path=str(staged),
            expected_sha256=expected_norm,
            actual_sha256="",
            status="rolled_back",
            rollback_reason="staged_missing",
            verified_at_utc=now_iso,
        )
        _persist_receipt(receipts, receipt)
        return receipt

    actual_sha256 = _sha256_path(staged)

    if expected_norm and actual_sha256 != expected_norm:
        receipt = UpgradeTransactionReceipt(
            tx_id=resolved_tx_id,
            target_path=str(target),
            staged_path=str(staged),
            expected_sha256=expected_norm,
            actual_sha256=actual_sha256,
            status="rolled_back",
            rollback_reason="sha256_mismatch",
            verified_at_utc=now_iso,
        )
        _persist_receipt(receipts, receipt)
        return receipt

    if verifier is not None:
        try:
            verdict = verifier(staged)
        except Exception as exc:  # noqa: BLE001
            receipt = UpgradeTransactionReceipt(
                tx_id=resolved_tx_id,
                target_path=str(target),
                staged_path=str(staged),
                expected_sha256=expected_norm,
                actual_sha256=actual_sha256,
                status="rolled_back",
                rollback_reason=f"verifier_error:{type(exc).__name__}",
                verified_at_utc=now_iso,
            )
            _persist_receipt(receipts, receipt)
            return receipt
        if verdict is False:
            receipt = UpgradeTransactionReceipt(
                tx_id=resolved_tx_id,
                target_path=str(target),
                staged_path=str(staged),
                expected_sha256=expected_norm,
                actual_sha256=actual_sha256,
                status="rolled_back",
                rollback_reason="verifier_rejected",
                verified_at_utc=now_iso,
            )
            _persist_receipt(receipts, receipt)
            return receipt

    target.parent.mkdir(parents=True, exist_ok=True)
    backup_path: Path | None = None
    if target.is_file():
        backup_path = target.with_name(f"{target.name}.{resolved_tx_id}.bak.upgrade")
        shutil.copy2(target, backup_path)

    try:
        atomic_replace_with_retry(staged, target)
    except Exception as exc:  # noqa: BLE001
        if backup_path is not None and backup_path.is_file():
            try:
                atomic_replace_with_retry(backup_path, target)
            except OSError:
                pass
        receipt = UpgradeTransactionReceipt(
            tx_id=resolved_tx_id,
            target_path=str(target),
            staged_path=str(staged),
            expected_sha256=expected_norm,
            actual_sha256=actual_sha256,
            status="rolled_back",
            rollback_reason=f"swap_error:{type(exc).__name__}",
            backup_path=str(backup_path) if backup_path is not None else None,
            verified_at_utc=now_iso,
        )
        _persist_receipt(receipts, receipt)
        return receipt

    if backup_path is not None:
        try:
            backup_path.unlink(missing_ok=True)
        except OSError:
            pass

    receipt = UpgradeTransactionReceipt(
        tx_id=resolved_tx_id,
        target_path=str(target),
        staged_path=str(staged),
        expected_sha256=expected_norm,
        actual_sha256=actual_sha256,
        status="committed",
        backup_path=None,
        verified_at_utc=now_iso,
    )
    _persist_receipt(receipts, receipt)
    return receipt


def detect_orphaned_staging_artifacts(root_dir: Path) -> list[str]:
    """Detect leftover upgrade staging or backup artifacts under ``root_dir``."""
    found: set[str] = set()
    scan_dirs: list[Path] = [root_dir]
    ops_dir = root_dir / ".ops"
    if ops_dir.is_dir():
        scan_dirs.append(ops_dir)
        staging_dir = ops_dir / _STAGING_SUBDIR
        if staging_dir.is_dir():
            try:
                for entry in sorted(staging_dir.iterdir()):
                    if entry.is_file():
                        found.add(entry.relative_to(root_dir).as_posix())
            except OSError:
                pass

    for directory in scan_dirs:
        if not directory.is_dir():
            continue
        try:
            for entry in sorted(directory.iterdir()):
                if not entry.is_file():
                    continue
                if any(entry.name.endswith(suffix) for suffix in _ORPHAN_SUFFIXES):
                    found.add(entry.relative_to(root_dir).as_posix())
        except OSError:
            continue

    return sorted(found)


def check_transactional_upgrade_integrity(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    """Doctor cell check for orphaned upgrade staging artifacts and receipt state."""
    cid = "parity.transactional_upgrade_integrity"
    orphans = detect_orphaned_staging_artifacts(repo_root)

    extra_staging = ctx.get("upgrade_staging_dir")
    if isinstance(extra_staging, Path) and extra_staging.is_dir():
        for name in detect_orphaned_staging_artifacts(extra_staging):
            orphans.append(f"{extra_staging.name}/{name}")
        orphans = sorted(set(orphans))

    ops_dir = _resolve_ops_dir(repo_root, filename=f"{_RECEIPTS_SUBDIR}/{_LATEST_RECEIPT_NAME}")
    latest_receipt_path = ops_dir / _RECEIPTS_SUBDIR / _LATEST_RECEIPT_NAME
    latest_status: str | None = None
    latest_reason: str | None = None
    receipt_error: str | None = None

    if latest_receipt_path.is_file():
        data, err = _read_json(latest_receipt_path)
        if err or not isinstance(data, dict):
            receipt_error = err or "malformed_receipt"
        else:
            raw_status = data.get("status")
            raw_reason = data.get("rollback_reason")
            latest_status = raw_status if isinstance(raw_status, str) else None
            latest_reason = raw_reason if isinstance(raw_reason, str) else None

    evidence: dict[str, Any] = {
        "orphaned_artifacts": orphans,
        "orphan_count": len(orphans),
        "latest_receipt_path": str(latest_receipt_path),
        "latest_receipt_status": latest_status,
        "latest_rollback_reason": latest_reason,
        "receipt_error": receipt_error,
    }

    if orphans or receipt_error or latest_status in {"rolled_back", "failed"}:
        parts: list[str] = []
        if orphans:
            parts.append(f"{len(orphans)} orphaned upgrade staging artifact(s)")
        if receipt_error:
            parts.append(f"receipt error ({receipt_error})")
        if latest_status in {"rolled_back", "failed"}:
            detail = f" ({latest_reason})" if latest_reason else ""
            parts.append(f"latest upgrade tx={latest_status}{detail}")
        return _make_check(
            cid,
            severity="WARN",
            status="warn",
            fixable=False,
            symptom="Transactional upgrade integrity warning: " + "; ".join(parts) + ".",
            root_cause="A prior upgrade transaction left staging artifacts or rolled back.",
            evidence=evidence,
            remediation="Inspect and clean orphaned staging files, then re-run `fractalpus upgrade`.",
        )

    return _make_check(
        cid,
        severity="WARN",
        status="ok",
        symptom="Transactional upgrade integrity ok (no orphaned staging artifacts).",
        evidence=evidence,
    )
