"""SHA-384 slot-store integrity verification, quarantine, and multi-slot GC.

Pure Python 3.10+ standard library only.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

INTEGRITY_SCHEMA = "fractalpus.slot_integrity.v1"
INTEGRITY_ALGORITHM = "sha384"
MANIFEST_FILENAME = ".slot_integrity.sha384.json"
QUARANTINE_DIR_NAME = ".quarantine"
CURRENT_POINTER_FILENAME = "current.ptr"
PREVIOUS_POINTER_FILENAME = "previous.ptr"
CUTOVER_JOURNAL_FILENAME = ".cutover_journal.json"
REASON_OK = "OK"
REASON_SLOT_CORRUPTED = "SLOT_CORRUPTED"

_CHUNK_SIZE = 65536
_SHA384_HEX_LEN = 96
_HEX_CHARS = frozenset("0123456789abcdefABCDEF")
_POINTER_NAMES = frozenset({"current", CURRENT_POINTER_FILENAME, PREVIOUS_POINTER_FILENAME})


def _utc_now_iso() -> str:
    """Return the current UTC timestamp as an ISO-8601 string."""
    return datetime.now(timezone.utc).isoformat()


def _utc_compact() -> str:
    """Return a compact UTC timestamp suitable for quarantine directory names."""
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def _is_link_or_junction(path: Path) -> bool:
    """Return True if ``path`` is a symlink or a Windows NTFS junction."""
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    if callable(is_junction):
        try:
            return bool(is_junction())
        except OSError:
            return False
    return False


def _atomic_write_json(path: Path, payload: Any) -> None:
    """Atomically write JSON to ``path`` via temp file + fsync + ``os.replace``."""
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _validate_version(version: str) -> str:
    """Validate a release version string for safe slot directory naming.

    Rejects non-strings, empty strings, whitespace, null bytes, leading dots,
    and path traversal sequences (``..``, ``/``, ``\\``).
    """
    if not isinstance(version, str):
        raise TypeError(f"Invalid version: expected str, got {type(version).__name__}")
    if not version:
        raise ValueError("Invalid version: must not be empty")
    if any(ch.isspace() for ch in version):
        raise ValueError(f"Invalid version {version!r}: must not contain whitespace")
    if "\x00" in version:
        raise ValueError(f"Invalid version {version!r}: must not contain null bytes")
    if version.startswith("."):
        raise ValueError(f"Invalid version {version!r}: must not start with '.'")
    if ".." in version or "/" in version or "\\" in version:
        raise ValueError(
            f"Invalid version {version!r}: must not contain path traversal characters"
        )
    return version


def _is_hex_sha384(value: Any) -> bool:
    """Return True iff ``value`` is a 96-character hexadecimal SHA-384 digest."""
    return (
        isinstance(value, str)
        and len(value) == _SHA384_HEX_LEN
        and all(ch in _HEX_CHARS for ch in value)
    )


def _compute_aggregate_digest(files_map: dict[str, dict[str, Any]]) -> str:
    """Compute canonical aggregate SHA-384 digest over sorted file entries."""
    hasher = hashlib.sha384()
    for rel_posix in sorted(files_map):
        entry = files_map[rel_posix]
        line = f"{rel_posix}:{entry['sha384']}:{entry['size']}\n"
        hasher.update(line.encode("utf-8"))
    return hasher.hexdigest()


def _dir_size_bytes(path: Path) -> int:
    """Return total byte size of regular files inside ``path`` (no symlink follow)."""
    total = 0
    for root, dirnames, filenames in os.walk(path, followlinks=False):
        root_path = Path(root)
        dirnames[:] = [
            name for name in sorted(dirnames) if not _is_link_or_junction(root_path / name)
        ]
        for name in filenames:
            candidate = root_path / name
            if _is_link_or_junction(candidate):
                continue
            try:
                total += candidate.stat().st_size
            except OSError:
                continue
    return total


def _discover_slot_dirs(base_dir: Path) -> list[Path]:
    """Return sorted non-hidden, non-pointer, non-symlink slot directories."""
    if not base_dir.is_dir():
        return []
    slots: list[Path] = []
    for entry in base_dir.iterdir():
        name = entry.name
        if name in _POINTER_NAMES or name == QUARANTINE_DIR_NAME:
            continue
        if name.startswith("."):
            continue
        if entry.is_dir() and not _is_link_or_junction(entry):
            slots.append(entry)
    return sorted(slots, key=lambda p: p.name)


def compute_file_sha384(path: Path) -> str:
    """Stream ``path`` in 64 KiB chunks and return its lowercase SHA-384 hex digest."""
    hasher = hashlib.sha384()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(_CHUNK_SIZE)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def compute_slot_manifest(slot_path: Path, *, version: str | None = None) -> dict[str, Any]:
    """Compute a deterministic SHA-384 integrity manifest for ``slot_path``.

    Fails closed if ``slot_path`` is missing, not a directory, a symlink/junction,
    or contains a symlink/junction that escapes ``slot_path``.
    """
    slot = Path(slot_path)
    if _is_link_or_junction(slot):
        raise ValueError(f"Slot path must not be a symlink or junction: {slot}")
    if not slot.is_dir():
        raise ValueError(f"Slot path does not exist or is not a directory: {slot}")

    resolved_version = _validate_version(version if version is not None else slot.name)
    slot_resolved = slot.resolve(strict=True)

    entries: dict[str, dict[str, Any]] = {}
    total_bytes = 0

    for root, dirnames, filenames in os.walk(slot, followlinks=False):
        root_path = Path(root)
        dirnames.sort()
        filenames.sort()

        for dname in dirnames:
            dir_entry = root_path / dname
            if _is_link_or_junction(dir_entry):
                try:
                    target = dir_entry.resolve(strict=True)
                    target.relative_to(slot_resolved)
                except (OSError, ValueError) as exc:
                    raise ValueError(
                        f"Symlink/junction directory escapes slot root: {dir_entry}"
                    ) from exc

        for fname in filenames:
            file_path = root_path / fname
            rel_posix = file_path.relative_to(slot).as_posix()
            if rel_posix == MANIFEST_FILENAME:
                continue

            if _is_link_or_junction(file_path):
                try:
                    target = file_path.resolve(strict=True)
                    target.relative_to(slot_resolved)
                except (OSError, ValueError) as exc:
                    raise ValueError(
                        f"Symlink/junction payload escapes slot root: {rel_posix}"
                    ) from exc

            size = file_path.stat().st_size
            digest = compute_file_sha384(file_path)
            entries[rel_posix] = {"sha384": digest, "size": size}
            total_bytes += size

    sorted_files = {k: entries[k] for k in sorted(entries)}
    slot_digest = _compute_aggregate_digest(sorted_files)

    return {
        "schema": INTEGRITY_SCHEMA,
        "algorithm": INTEGRITY_ALGORITHM,
        "version": resolved_version,
        "created_at": _utc_now_iso(),
        "file_count": len(sorted_files),
        "total_bytes": total_bytes,
        "files": sorted_files,
        "slot_digest": slot_digest,
    }


def write_slot_manifest(slot_path: Path, *, version: str | None = None) -> dict[str, Any]:
    """Compute and atomically persist ``.slot_integrity.sha384.json`` in ``slot_path``."""
    slot = Path(slot_path)
    manifest = compute_slot_manifest(slot, version=version)
    _atomic_write_json(slot / MANIFEST_FILENAME, manifest)
    return manifest


def read_slot_manifest(slot_path: Path) -> dict[str, Any] | None:
    """Read and validate the slot integrity manifest, returning None if invalid/missing."""
    manifest_path = Path(slot_path) / MANIFEST_FILENAME
    if _is_link_or_junction(manifest_path) or not manifest_path.is_file():
        return None
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None

    if not isinstance(raw, dict):
        return None
    if raw.get("schema") != INTEGRITY_SCHEMA:
        return None
    if raw.get("algorithm") != INTEGRITY_ALGORITHM:
        return None
    if not _is_hex_sha384(raw.get("slot_digest")):
        return None

    files = raw.get("files")
    if not isinstance(files, dict):
        return None
    for rel_posix, entry in files.items():
        if not isinstance(rel_posix, str) or not rel_posix:
            return None
        if not isinstance(entry, dict):
            return None
        if not _is_hex_sha384(entry.get("sha384")):
            return None
        size = entry.get("size")
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            return None

    return raw


@dataclass
class SlotVerificationResult:
    """Result of verifying a single release slot against its SHA-384 manifest."""

    version: str
    slot_path: str
    ok: bool
    reason_code: str
    expected_digest: str | None = None
    actual_digest: str | None = None
    mismatched_files: list[str] = field(default_factory=list)
    missing_files: list[str] = field(default_factory=list)
    unexpected_files: list[str] = field(default_factory=list)
    quarantined_to: str | None = None
    detail: str = ""
    verified_at: str = field(default_factory=_utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class MultiSlotVerificationReport:
    """Aggregate report across all release slots under ``base_dir``."""

    ok: bool
    base_dir: str
    active_version: str | None
    rollback_version: str | None
    results: list[SlotVerificationResult] = field(default_factory=list)
    quarantined: list[str] = field(default_factory=list)
    reason_codes: list[str] = field(default_factory=list)
    verified_at: str = field(default_factory=_utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "base_dir": self.base_dir,
            "active_version": self.active_version,
            "rollback_version": self.rollback_version,
            "results": [item.to_dict() for item in self.results],
            "quarantined": list(self.quarantined),
            "reason_codes": list(self.reason_codes),
            "verified_at": self.verified_at,
        }


@dataclass
class GarbageCollectResult:
    """Result of garbage-collecting superseded release slots."""

    ok: bool
    kept: list[str] = field(default_factory=list)
    pruned: list[str] = field(default_factory=list)
    skipped_protected: list[str] = field(default_factory=list)
    bytes_reclaimed: int = 0
    active_version: str | None = None
    rollback_version: str | None = None
    executed_at: str = field(default_factory=_utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def verify_slot(
    slot_path: Path,
    *,
    version: str | None = None,
    require_manifest: bool = True,
) -> SlotVerificationResult:
    """Verify a single release slot against its SHA-384 integrity manifest."""
    slot = Path(slot_path)
    resolved_version = version if version is not None else slot.name
    slot_str = str(slot)

    if _is_link_or_junction(slot):
        return SlotVerificationResult(
            version=resolved_version,
            slot_path=slot_str,
            ok=False,
            reason_code=REASON_SLOT_CORRUPTED,
            detail="slot path is a symlink or junction",
        )
    if not slot.is_dir():
        return SlotVerificationResult(
            version=resolved_version,
            slot_path=slot_str,
            ok=False,
            reason_code=REASON_SLOT_CORRUPTED,
            detail="slot directory is missing or not a directory",
        )

    manifest_path = slot / MANIFEST_FILENAME
    manifest_exists = manifest_path.exists() or _is_link_or_junction(manifest_path)
    expected_manifest: dict[str, Any] | None = None

    if not manifest_exists:
        if require_manifest:
            return SlotVerificationResult(
                version=resolved_version,
                slot_path=slot_str,
                ok=False,
                reason_code=REASON_SLOT_CORRUPTED,
                detail=f"missing integrity manifest ({MANIFEST_FILENAME})",
            )
    else:
        expected_manifest = read_slot_manifest(slot)
        if expected_manifest is None:
            return SlotVerificationResult(
                version=resolved_version,
                slot_path=slot_str,
                ok=False,
                reason_code=REASON_SLOT_CORRUPTED,
                detail="corrupt or invalid integrity manifest",
            )

    try:
        actual_manifest = compute_slot_manifest(slot, version=resolved_version)
    except (OSError, ValueError) as exc:
        return SlotVerificationResult(
            version=resolved_version,
            slot_path=slot_str,
            ok=False,
            reason_code=REASON_SLOT_CORRUPTED,
            expected_digest=(
                expected_manifest["slot_digest"] if expected_manifest is not None else None
            ),
            detail=f"failed to scan slot payload: {exc}",
        )

    actual_digest = actual_manifest["slot_digest"]
    if actual_manifest["file_count"] == 0:
        return SlotVerificationResult(
            version=resolved_version,
            slot_path=slot_str,
            ok=False,
            reason_code=REASON_SLOT_CORRUPTED,
            expected_digest=(
                expected_manifest["slot_digest"] if expected_manifest is not None else None
            ),
            actual_digest=actual_digest,
            detail="slot contains no payload files",
        )

    if expected_manifest is None:
        return SlotVerificationResult(
            version=resolved_version,
            slot_path=slot_str,
            ok=True,
            reason_code=REASON_OK,
            actual_digest=actual_digest,
            detail="verified payload without manifest (require_manifest=False)",
        )

    expected_digest = expected_manifest["slot_digest"].lower()
    expected_files: dict[str, dict[str, Any]] = expected_manifest["files"]
    actual_files: dict[str, dict[str, Any]] = actual_manifest["files"]

    expected_keys = set(expected_files)
    actual_keys = set(actual_files)
    missing_files = sorted(expected_keys - actual_keys)
    unexpected_files = sorted(actual_keys - expected_keys)
    mismatched_files = sorted(
        key
        for key in (expected_keys & actual_keys)
        if actual_files[key]["sha384"].lower() != expected_files[key]["sha384"].lower()
        or actual_files[key]["size"] != expected_files[key]["size"]
    )

    if missing_files or unexpected_files or mismatched_files or actual_digest != expected_digest:
        parts: list[str] = []
        if missing_files:
            parts.append(f"missing={len(missing_files)}")
        if unexpected_files:
            parts.append(f"unexpected={len(unexpected_files)}")
        if mismatched_files:
            parts.append(f"mismatched={len(mismatched_files)}")
        if actual_digest != expected_digest:
            parts.append("slot_digest_mismatch")
        return SlotVerificationResult(
            version=resolved_version,
            slot_path=slot_str,
            ok=False,
            reason_code=REASON_SLOT_CORRUPTED,
            expected_digest=expected_digest,
            actual_digest=actual_digest,
            mismatched_files=mismatched_files,
            missing_files=missing_files,
            unexpected_files=unexpected_files,
            detail="; ".join(parts),
        )

    return SlotVerificationResult(
        version=resolved_version,
        slot_path=slot_str,
        ok=True,
        reason_code=REASON_OK,
        expected_digest=expected_digest,
        actual_digest=actual_digest,
        detail="sha384 manifest verified",
    )


def quarantine_slot(
    base_dir: Path,
    version: str,
    *,
    reason: str = REASON_SLOT_CORRUPTED,
    active_version: str | None = None,
    rollback_version: str | None = None,
    detail: str = "",
) -> Path | None:
    """Atomically move a corrupted non-protected slot into ``.quarantine/``.

    HARD SAFETY: Never moves or deletes ``active_version`` or ``rollback_version``.
    """
    validated = _validate_version(version)
    if validated in {active_version, rollback_version}:
        return None

    base = Path(base_dir)
    slot = base / validated
    if not slot.exists() and not _is_link_or_junction(slot):
        return None

    quarantine_root = base / QUARANTINE_DIR_NAME
    quarantine_root.mkdir(parents=True, exist_ok=True)
    dest = quarantine_root / f"{validated}-{_utc_compact()}-{os.getpid()}"

    try:
        os.replace(slot, dest)
    except OSError:
        shutil.move(str(slot), str(dest))

    receipt = {
        "schema": INTEGRITY_SCHEMA,
        "version": validated,
        "reason": reason,
        "detail": detail,
        "source_path": str(slot),
        "quarantined_to": str(dest),
        "active_version": active_version,
        "rollback_version": rollback_version,
        "quarantined_at": _utc_now_iso(),
    }
    _atomic_write_json(quarantine_root / f"{dest.name}.receipt.json", receipt)
    return dest


def verify_all_slots(
    base_dir: Path,
    *,
    active_version: str | None = None,
    rollback_version: str | None = None,
    quarantine_corrupted: bool = False,
    require_manifest: bool = True,
) -> MultiSlotVerificationReport:
    """Verify every discovered release slot under ``base_dir``."""
    base = Path(base_dir)
    slots = _discover_slot_dirs(base)
    results: list[SlotVerificationResult] = []
    quarantined: list[str] = []

    protected = {v for v in (active_version, rollback_version) if v is not None}

    for slot in slots:
        res = verify_slot(slot, version=slot.name, require_manifest=require_manifest)
        if quarantine_corrupted and not res.ok and res.version not in protected:
            dest = quarantine_slot(
                base,
                res.version,
                reason=res.reason_code,
                active_version=active_version,
                rollback_version=rollback_version,
                detail=res.detail,
            )
            if dest is not None:
                res.quarantined_to = str(dest)
                quarantined.append(res.version)
        results.append(res)

    reason_codes = sorted({r.reason_code for r in results})
    all_ok = all(r.ok for r in results)

    return MultiSlotVerificationReport(
        ok=all_ok,
        base_dir=str(base),
        active_version=active_version,
        rollback_version=rollback_version,
        results=results,
        quarantined=quarantined,
        reason_codes=reason_codes,
    )


def gc_superseded_slots(
    base_dir: Path,
    *,
    active_version: str | None = None,
    rollback_version: str | None = None,
    keep_rollback: int = 1,
    dry_run: bool = False,
) -> GarbageCollectResult:
    """Prune superseded release slots while always protecting active and N-1 rollback."""
    if isinstance(keep_rollback, bool) or keep_rollback < 0:
        raise ValueError(f"keep_rollback must be a non-negative integer, got {keep_rollback!r}")

    base = Path(base_dir)
    slots = _discover_slot_dirs(base)
    protected = {v for v in (active_version, rollback_version) if v is not None}

    kept: list[str] = []
    skipped_protected: list[str] = []
    candidates: list[Path] = []

    for slot in slots:
        if slot.name in protected:
            kept.append(slot.name)
            skipped_protected.append(slot.name)
        else:
            candidates.append(slot)

    # rollback_version already satisfies one rollback slot when present.
    extra_rollback_keep = (
        max(0, keep_rollback - 1) if rollback_version is not None else keep_rollback
    )
    if extra_rollback_keep > 0 and candidates:
        candidates_by_recency = sorted(
            candidates,
            key=lambda p: (p.stat().st_mtime_ns, p.name),
            reverse=True,
        )
        for extra in candidates_by_recency[:extra_rollback_keep]:
            kept.append(extra.name)
        to_prune = candidates_by_recency[extra_rollback_keep:]
    else:
        to_prune = candidates

    pruned: list[str] = []
    bytes_reclaimed = 0
    for slot in sorted(to_prune, key=lambda p: p.name):
        size_bytes = _dir_size_bytes(slot)
        if not dry_run:
            shutil.rmtree(slot)
        pruned.append(slot.name)
        bytes_reclaimed += size_bytes

    return GarbageCollectResult(
        ok=True,
        kept=sorted(kept),
        pruned=pruned,
        skipped_protected=sorted(skipped_protected),
        bytes_reclaimed=bytes_reclaimed,
        active_version=active_version,
        rollback_version=rollback_version,
    )


def run_slot_cutover_crucible(work_dir: Path | None = None) -> Any:
    """Run the zero-downtime A/B slot cutover and healing crucible."""
    from fractalpus.upgrade_cells.zero_downtime_slot_cutover_crucible import (
        run_zero_downtime_slot_cutover_crucible,
    )

    return run_zero_downtime_slot_cutover_crucible(work_dir)
