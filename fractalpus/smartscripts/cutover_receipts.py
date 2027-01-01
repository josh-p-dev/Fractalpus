"""Rollback-safe SHA-256 sealed hot-swap cutover receipts for SmartScript v2 bundles.

Pure Python 3.10+ stdlib module ($0 local execution, zero external deps).
Provides:
- Deterministic SHA-256 digest computation over bundle directories and manifests.
- Sealed ``CutoverReceipt`` dataclass with tamper-evident ``seal_sha256``.
- Atomic hot-swap execution with snapshot backup, SHA-256 post-swap verification,
  optional post-swap health/regression callback, and atomic rollback on failure.
- Atomic JSON / append-only JSONL receipt persistence and loading.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import shutil
import tempfile
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

__all__ = [
    "CutoverReceipt",
    "compute_bundle_sha256",
    "compute_manifest_sha256",
    "compute_receipt_seal",
    "execute_atomic_cutover",
    "load_cutover_receipts",
    "persist_cutover_receipt",
    "verify_cutover_seal",
]

_IGNORED_DIR_NAMES: frozenset[str] = frozenset({"__pycache__"})
_IGNORED_SUFFIXES: tuple[str, ...] = (".pyc", ".pyo", ".tmp")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _canonical_json(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_text(text: str) -> str:
    return _sha256_bytes(text.encode("utf-8"))


def _is_ignored_file(path: Path) -> bool:
    if any(part in _IGNORED_DIR_NAMES for part in path.parts):
        return True
    return path.name.endswith(_IGNORED_SUFFIXES)


def compute_manifest_sha256(manifest: Mapping[str, Any]) -> str:
    """Return deterministic SHA-256 hex digest of a canonical JSON manifest."""
    return _sha256_text(_canonical_json(manifest))


def compute_bundle_sha256(bundle_dir: Path | str) -> str:
    """Return deterministic SHA-256 hex digest over all real files in ``bundle_dir``.

    Returns an empty string if ``bundle_dir`` does not exist or is not a directory.
    Bytecode caches (``__pycache__``, ``*.pyc``/``*.pyo``) and temporary ``*.tmp``
    files are excluded so runtime execution does not perturb the bundle seal.
    """
    root = Path(bundle_dir)
    if not root.is_dir():
        return ""
    file_digests: dict[str, str] = {}
    for entry in sorted(root.rglob("*"), key=lambda p: p.relative_to(root).as_posix()):
        if not entry.is_file():
            continue
        rel = entry.relative_to(root)
        if _is_ignored_file(rel):
            continue
        file_digests[rel.as_posix()] = _sha256_bytes(entry.read_bytes())
    return _sha256_text(_canonical_json(file_digests))


def compute_receipt_seal(payload: Mapping[str, Any]) -> str:
    """Compute tamper-evident SHA-256 seal over canonical receipt payload fields."""
    sealable = {
        k: v
        for k, v in payload.items()
        if k not in {"seal_sha256", "receipt_path"}
    }
    return _sha256_text(_canonical_json(sealable))


@dataclass
class CutoverReceipt:
    """SHA-256 sealed receipt emitted for a SmartScript v2 hot-swap cutover."""

    cutover_id: str
    smartscript_id: str
    previous_sha256: str
    new_sha256: str
    status: str
    timestamp: str
    rolled_back: bool
    reason: str
    seal_sha256: str = ""
    post_swap_checked: bool = False
    post_swap_passed: bool = True
    previous_existed: bool = False
    receipt_path: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.seal_sha256:
            self.seal_sha256 = compute_receipt_seal(self.to_dict())

    def to_dict(self) -> dict[str, Any]:
        return {
            "cutover_id": str(self.cutover_id),
            "smartscript_id": str(self.smartscript_id),
            "previous_sha256": str(self.previous_sha256),
            "new_sha256": str(self.new_sha256),
            "seal_sha256": str(self.seal_sha256),
            "status": str(self.status),
            "timestamp": str(self.timestamp),
            "rolled_back": bool(self.rolled_back),
            "reason": str(self.reason),
            "post_swap_checked": bool(self.post_swap_checked),
            "post_swap_passed": bool(self.post_swap_passed),
            "previous_existed": bool(self.previous_existed),
            "receipt_path": str(self.receipt_path),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CutoverReceipt:
        metadata = data.get("metadata")
        return cls(
            cutover_id=str(data.get("cutover_id") or ""),
            smartscript_id=str(data.get("smartscript_id") or ""),
            previous_sha256=str(data.get("previous_sha256") or ""),
            new_sha256=str(data.get("new_sha256") or ""),
            status=str(data.get("status") or ""),
            timestamp=str(data.get("timestamp") or ""),
            rolled_back=bool(data.get("rolled_back", False)),
            reason=str(data.get("reason") or ""),
            seal_sha256=str(data.get("seal_sha256") or ""),
            post_swap_checked=bool(data.get("post_swap_checked", False)),
            post_swap_passed=bool(data.get("post_swap_passed", True)),
            previous_existed=bool(data.get("previous_existed", False)),
            receipt_path=str(data.get("receipt_path") or ""),
            metadata=dict(metadata) if isinstance(metadata, Mapping) else {},
        )


def verify_cutover_seal(
    receipt: CutoverReceipt | Mapping[str, Any],
    *,
    bundle_dir: Path | str | None = None,
) -> tuple[bool, str]:
    """Verify receipt SHA-256 seal and optionally verify live ``bundle_dir`` integrity."""
    payload = receipt.to_dict() if isinstance(receipt, CutoverReceipt) else dict(receipt)
    recorded_seal = str(payload.get("seal_sha256") or "")
    if not recorded_seal:
        return False, "missing_seal_sha256"

    expected_seal = compute_receipt_seal(payload)
    if not hmac.compare_digest(recorded_seal, expected_seal):
        return False, f"seal_mismatch: expected {expected_seal}, got {recorded_seal}"

    if bundle_dir is not None:
        live_path = Path(bundle_dir)
        actual_sha = compute_bundle_sha256(live_path)
        rolled_back = bool(payload.get("rolled_back", False))
        previous_existed = bool(payload.get("previous_existed", False))
        if rolled_back:
            if previous_existed:
                expected_sha = str(payload.get("previous_sha256") or "")
                if not hmac.compare_digest(actual_sha, expected_sha):
                    return (
                        False,
                        f"rollback_bundle_sha256_mismatch: expected {expected_sha}, got {actual_sha}",
                    )
            elif live_path.exists():
                return False, "rollback_bundle_should_be_absent"
        else:
            expected_sha = str(payload.get("new_sha256") or "")
            if not expected_sha or not hmac.compare_digest(actual_sha, expected_sha):
                return (
                    False,
                    f"bundle_sha256_mismatch: expected {expected_sha}, got {actual_sha}",
                )

    return True, "ok"


def _atomic_write_json(path: Path, data: Mapping[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return path


def persist_cutover_receipt(receipt: CutoverReceipt, path: Path | str) -> Path:
    """Persist ``receipt`` safely to a JSON file (atomic replace) or JSONL log (append)."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    receipt.receipt_path = str(target)
    if target.suffix.lower() == ".jsonl":
        line = _canonical_json(receipt.to_dict()) + "\n"
        with target.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(line)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        return target
    return _atomic_write_json(target, receipt.to_dict())


def load_cutover_receipts(path: Path | str) -> list[CutoverReceipt]:
    """Load persisted ``CutoverReceipt`` entries from a ``.json`` or ``.jsonl`` file."""
    target = Path(path)
    if not target.is_file():
        return []
    if target.suffix.lower() == ".jsonl":
        out: list[CutoverReceipt] = []
        for raw in target.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line:
                continue
            parsed = json.loads(line)
            if isinstance(parsed, Mapping):
                out.append(CutoverReceipt.from_dict(parsed))
        return out
    parsed = json.loads(target.read_text(encoding="utf-8"))
    if isinstance(parsed, Mapping):
        return [CutoverReceipt.from_dict(parsed)]
    return []


def _invoke_post_swap_check(
    check: Callable[[Path], bool | tuple[bool, str]],
    target_dir: Path,
) -> tuple[bool, str]:
    try:
        result = check(target_dir)
    except Exception as exc:  # noqa: BLE001 — post-swap regressions must trigger atomic rollback
        return False, f"post_swap_check_exception: {exc}"
    if isinstance(result, tuple) and len(result) == 2:
        ok, detail = result
        return bool(ok), str(detail or ("ok" if ok else "post_swap_check_failed"))
    ok = bool(result)
    return ok, "ok" if ok else "post_swap_check_failed"


def _restore_backup(
    *,
    target_dir: Path,
    backup_dir: Path,
    previous_existed: bool,
    failed_dir: Path,
) -> None:
    if target_dir.exists():
        if failed_dir.exists():
            shutil.rmtree(failed_dir, ignore_errors=True)
        os.replace(str(target_dir), str(failed_dir))
    if previous_existed and backup_dir.exists():
        os.replace(str(backup_dir), str(target_dir))
    if failed_dir.exists():
        shutil.rmtree(failed_dir, ignore_errors=True)


def execute_atomic_cutover(
    smartscript_id: str,
    *,
    staging_dir: Path | str,
    target_dir: Path | str,
    receipt_path: Path | str | None = None,
    post_swap_check: Callable[[Path], bool | tuple[bool, str]] | None = None,
    metadata: Mapping[str, Any] | None = None,
    cutover_id: str | None = None,
) -> CutoverReceipt:
    """Atomically hot-swap ``staging_dir`` into ``target_dir`` with SHA-256 sealing and rollback.

    1. Computes ``new_sha256`` over ``staging_dir`` and ``previous_sha256`` over any
       existing ``target_dir``.
    2. Moves a same-filesystem copy of ``staging_dir`` into place after backing up the
       previous bundle to a sibling backup directory.
    3. Re-computes the live bundle SHA-256 seal to verify the swap matches ``new_sha256``.
    4. Runs optional ``post_swap_check(target_dir)``.
    5. On any verification failure, post-swap regression, or exception, atomically
       restores the previous bundle bytes and emits a sealed rollback receipt.
    """
    cid = str(cutover_id or f"cutover-{uuid.uuid4().hex[:12]}")
    staging_path = Path(staging_dir)
    target_path = Path(target_dir)
    meta = dict(metadata) if metadata else {}

    if not staging_path.is_dir():
        receipt = CutoverReceipt(
            cutover_id=cid,
            smartscript_id=smartscript_id,
            previous_sha256=compute_bundle_sha256(target_path),
            new_sha256="",
            status="failed",
            timestamp=_utc_now_iso(),
            rolled_back=False,
            reason=f"staging_dir_missing: {staging_path}",
            post_swap_checked=False,
            post_swap_passed=False,
            previous_existed=target_path.is_dir(),
            metadata=meta,
        )
        if receipt_path is not None:
            persist_cutover_receipt(receipt, receipt_path)
        return receipt

    target_path.parent.mkdir(parents=True, exist_ok=True)
    previous_existed = target_path.is_dir()
    previous_sha = compute_bundle_sha256(target_path) if previous_existed else ""
    new_sha = compute_bundle_sha256(staging_path)

    work_dir = Path(
        tempfile.mkdtemp(prefix=f".cutover-{smartscript_id}-", dir=str(target_path.parent))
    )
    incoming_dir = work_dir / "incoming"
    backup_dir = work_dir / "previous"
    failed_dir = work_dir / "failed"

    post_swap_checked = False
    post_swap_passed = True
    rolled_back = False
    status = "cutover_succeeded"
    reason = "cutover verified"
    swapped_in = False

    try:
        shutil.copytree(staging_path, incoming_dir, symlinks=False)
        if previous_existed:
            os.replace(str(target_path), str(backup_dir))
        os.replace(str(incoming_dir), str(target_path))
        swapped_in = True

        swapped_sha = compute_bundle_sha256(target_path)
        if not hmac.compare_digest(swapped_sha, new_sha):
            rolled_back = True
            status = "rolled_back"
            post_swap_passed = False
            reason = f"post_swap_seal_mismatch: expected {new_sha}, got {swapped_sha}"
            _restore_backup(
                target_dir=target_path,
                backup_dir=backup_dir,
                previous_existed=previous_existed,
                failed_dir=failed_dir,
            )
            swapped_in = False
        elif post_swap_check is not None:
            post_swap_checked = True
            ok, detail = _invoke_post_swap_check(post_swap_check, target_path)
            post_swap_passed = ok
            if not ok:
                rolled_back = True
                status = "rolled_back"
                reason = f"post_swap_check_failed: {detail}"
                _restore_backup(
                    target_dir=target_path,
                    backup_dir=backup_dir,
                    previous_existed=previous_existed,
                    failed_dir=failed_dir,
                )
                swapped_in = False
    except Exception as exc:  # noqa: BLE001 — cutover errors must atomically restore previous bundle
        if swapped_in or (previous_existed and not target_path.exists() and backup_dir.exists()):
            _restore_backup(
                target_dir=target_path,
                backup_dir=backup_dir,
                previous_existed=previous_existed,
                failed_dir=failed_dir,
            )
        rolled_back = True
        status = "rolled_back"
        post_swap_passed = False
        reason = f"cutover_exception: {exc}"
    except BaseException:
        if swapped_in or (previous_existed and not target_path.exists() and backup_dir.exists()):
            _restore_backup(
                target_dir=target_path,
                backup_dir=backup_dir,
                previous_existed=previous_existed,
                failed_dir=failed_dir,
            )
        raise
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)

    receipt = CutoverReceipt(
        cutover_id=cid,
        smartscript_id=smartscript_id,
        previous_sha256=previous_sha,
        new_sha256=new_sha,
        status=status,
        timestamp=_utc_now_iso(),
        rolled_back=rolled_back,
        reason=reason,
        post_swap_checked=post_swap_checked,
        post_swap_passed=post_swap_passed,
        previous_existed=previous_existed,
        metadata=meta,
    )
    if receipt_path is not None:
        persist_cutover_receipt(receipt, receipt_path)
    return receipt
