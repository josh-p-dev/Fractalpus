"""Zero-downtime atomic SHA-384 native binary hot-swap and rollback guard.

Pure Python 3.10+ stdlib only.
Zero hardcoded usernames, machine-local paths, or invented concurrency caps.
"""

from __future__ import annotations

import errno
import hashlib
import hmac
import os
import secrets
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.native_cutover.binary_provenance_auditor import audit_binary_provenance

ERROR_SHARING_VIOLATION = 32
_SHA384_CHUNK_SIZE = 65536


@dataclass(frozen=True)
class HotSwapResult:
    """Immutable outcome record for an atomic binary hot-swap attempt."""

    ok: bool
    error_code: str | None
    backup_path: str | None
    rolled_back: bool
    sha384: str
    detail: str
    target_path: str = ""
    candidate_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize this result to a plain JSON-compatible dictionary."""
        return {
            "ok": self.ok,
            "error_code": self.error_code,
            "backup_path": self.backup_path,
            "rolled_back": self.rolled_back,
            "sha384": self.sha384,
            "detail": self.detail,
            "target_path": self.target_path,
            "candidate_path": self.candidate_path,
        }


def compute_file_sha384(path: str | os.PathLike[str]) -> str:
    """Compute the lowercase hexadecimal SHA-384 digest of a file via streaming reads."""
    digest = hashlib.sha384()
    with Path(path).open("rb") as handle:
        while True:
            chunk = handle.read(_SHA384_CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _is_sharing_or_lock_error(exc: OSError) -> bool:
    """Return True when ``exc`` represents a file-sharing or lock violation."""
    if isinstance(exc, PermissionError):
        return True
    if getattr(exc, "winerror", None) == ERROR_SHARING_VIOLATION:
        return True
    return exc.errno in {errno.EACCES, errno.EBUSY, errno.EPERM, errno.ETXTBSY}


def _build_backup_path(target: Path) -> Path:
    """Build a collision-free UTC-timestamped ``<target>.old.<ts>`` backup path."""
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    candidate = target.with_name(f"{target.name}.old.{ts}")
    while candidate.exists():
        candidate = target.with_name(f"{target.name}.old.{ts}.{secrets.token_hex(4)}")
    return candidate


def _restore_backup(backup: Path | None, target: Path) -> tuple[bool, str]:
    """Attempt to atomically restore ``backup`` over ``target``."""
    if backup is None:
        return False, "no backup to restore"
    try:
        os.replace(backup, target)
    except OSError as exc:
        return False, f"rollback failed: {type(exc).__name__}: {exc}"
    return True, f"restored backup from {backup}"


def _cleanup_failed_fresh_target(target: Path) -> str:
    """Best-effort unlink of a newly promoted target when no backup exists."""
    try:
        target.unlink(missing_ok=True)
    except OSError as exc:
        return f"failed to remove unverified fresh target: {type(exc).__name__}: {exc}"
    return "removed unverified fresh target"


def atomic_hotswap_binary(
    target_path: str | os.PathLike[str],
    candidate_path: str | os.PathLike[str],
    expected_sha384: str,
    canary_fn: Callable[[Path], bool | None] | None = None,
    *,
    provenance_manifest: Mapping[str, Any] | str | os.PathLike[str] | None = None,
    provenance_public_key: bytes | None = None,
    expected_target_triple: str | None = None,
    allowed_builders: Iterable[str] | None = None,
    pqc_strict: bool = True,
    require_provenance_signature: bool = True,
) -> HotSwapResult:
    """Atomically verify, backup, promote, and canary-check a native binary replacement.

    Fails closed before touching ``target_path`` if ``expected_sha384`` is invalid,
    ``candidate_path`` cannot be read, or the SHA-384 digest does not match. If
    promotion or canary execution fails after backing up ``target_path``, the
    previous binary is immediately restored via ``os.replace``.
    """
    target = Path(target_path)
    candidate = Path(candidate_path)
    target_str = str(target)
    candidate_str = str(candidate)

    if not isinstance(expected_sha384, str) or not expected_sha384.strip():
        return HotSwapResult(
            ok=False,
            error_code="INVALID_EXPECTED_SHA384",
            backup_path=None,
            rolled_back=False,
            sha384="",
            detail="expected_sha384 must be a non-empty hex string",
            target_path=target_str,
            candidate_path=candidate_str,
        )

    normalized_expected = expected_sha384.strip().lower()

    try:
        actual_sha384 = compute_file_sha384(candidate)
    except OSError as exc:
        return HotSwapResult(
            ok=False,
            error_code="CANDIDATE_UNREADABLE",
            backup_path=None,
            rolled_back=False,
            sha384="",
            detail=f"failed to read candidate binary: {type(exc).__name__}: {exc}",
            target_path=target_str,
            candidate_path=candidate_str,
        )

    if not hmac.compare_digest(actual_sha384, normalized_expected):
        return HotSwapResult(
            ok=False,
            error_code="SHA384_MISMATCH",
            backup_path=None,
            rolled_back=False,
            sha384=actual_sha384,
            detail="candidate SHA-384 digest does not match expected_sha384",
            target_path=target_str,
            candidate_path=candidate_str,
        )

    if provenance_manifest is not None:
        audit_result = audit_binary_provenance(
            candidate,
            provenance_manifest,
            public_key=provenance_public_key,
            expected_target_triple=expected_target_triple,
            expected_sha384=normalized_expected,
            allowed_builders=allowed_builders,
            pqc_strict=pqc_strict,
            require_signature=require_provenance_signature,
        )
        if not audit_result.ok:
            return HotSwapResult(
                ok=False,
                error_code=(
                    f"PROVENANCE_{audit_result.error_code}"
                    if audit_result.error_code
                    else "PROVENANCE_FAILED"
                ),
                backup_path=None,
                rolled_back=False,
                sha384=audit_result.sha384 or actual_sha384,
                detail=f"provenance audit failed: {audit_result.detail}",
                target_path=target_str,
                candidate_path=candidate_str,
            )

    backup: Path | None = None
    if target.exists():
        backup_candidate = _build_backup_path(target)
        try:
            os.replace(target, backup_candidate)
        except OSError as exc:
            error_code = (
                "FILE_LOCK_ERROR" if _is_sharing_or_lock_error(exc) else "BACKUP_RENAME_FAILED"
            )
            return HotSwapResult(
                ok=False,
                error_code=error_code,
                backup_path=None,
                rolled_back=False,
                sha384=actual_sha384,
                detail=f"failed to rename existing target to backup: {type(exc).__name__}: {exc}",
                target_path=target_str,
                candidate_path=candidate_str,
            )
        backup = backup_candidate

    try:
        os.replace(candidate, target)
    except OSError as exc:
        rolled_back, rollback_detail = _restore_backup(backup, target)
        error_code = "FILE_LOCK_ERROR" if _is_sharing_or_lock_error(exc) else "PROMOTE_FAILED"
        return HotSwapResult(
            ok=False,
            error_code=error_code,
            backup_path=str(backup) if backup is not None else None,
            rolled_back=rolled_back,
            sha384=actual_sha384,
            detail=(
                f"failed to promote candidate binary: {type(exc).__name__}: {exc}; "
                f"{rollback_detail}"
            ),
            target_path=target_str,
            candidate_path=candidate_str,
        )

    if canary_fn is not None:
        try:
            canary_outcome = canary_fn(target)
        except Exception as exc:  # noqa: BLE001 - rollback on any canary exception
            if backup is None:
                rolled_back = False
                rollback_detail = _cleanup_failed_fresh_target(target)
            else:
                rolled_back, rollback_detail = _restore_backup(backup, target)
            return HotSwapResult(
                ok=False,
                error_code="CANARY_EXCEPTION",
                backup_path=str(backup) if backup is not None else None,
                rolled_back=rolled_back,
                sha384=actual_sha384,
                detail=(
                    f"canary raised {type(exc).__name__}: {exc}; {rollback_detail}"
                ),
                target_path=target_str,
                candidate_path=candidate_str,
            )
        if canary_outcome is False:
            if backup is None:
                rolled_back = False
                rollback_detail = _cleanup_failed_fresh_target(target)
            else:
                rolled_back, rollback_detail = _restore_backup(backup, target)
            return HotSwapResult(
                ok=False,
                error_code="CANARY_FAILED",
                backup_path=str(backup) if backup is not None else None,
                rolled_back=rolled_back,
                sha384=actual_sha384,
                detail=f"canary returned False; {rollback_detail}",
                target_path=target_str,
                candidate_path=candidate_str,
            )

    return HotSwapResult(
        ok=True,
        error_code=None,
        backup_path=str(backup) if backup is not None else None,
        rolled_back=False,
        sha384=actual_sha384,
        detail="hotswap succeeded",
        target_path=target_str,
        candidate_path=candidate_str,
    )
