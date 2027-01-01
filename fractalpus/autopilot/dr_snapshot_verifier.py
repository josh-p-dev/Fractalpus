"""Multi-workspace disaster-recovery SHA-384 snapshot & point-in-time restore verifier (FR-1 #9012).

Pure Python 3.10+ standard library implementation using ``hashlib.sha384``,
``datetime.timezone.utc``, and ``fractalpus.fs_atomic`` for atomic UTF-8 JSON
persistence (no BOM).

Safety invariants (fail-closed):
- Validates all workspace IDs (non-empty, no path separators, no ``..``, no drive prefixes).
- Normalizes relative paths to POSIX (``/``) and rejects:
  - ``..`` or ``.`` traversal segments
  - absolute paths (POSIX ``/``, UNC ``\\\\``, or Windows drive prefixes)
  - null bytes
  - duplicate ``(workspace_id, relative_path)`` entries
  - symlinks whose resolved target escapes the workspace root
- Computes deterministic ``SHA-384`` digests for every file and over the canonical
  manifest payload (header + sorted entries).
- ``verify_point_in_time_restore`` pre-validates the manifest and verifies every source
  file's existence, symlink safety, byte size, and SHA-384 **before** writing into
  ``staging_root`` so any tamper, missing file, or traversal entry fails closed with
  zero partial or escaped writes.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_bytes, atomic_write_json

SCHEMA_VERSION = "dr_snapshot_manifest.v1"
_SHA384_HEX_RE = re.compile(r"^[0-9a-f]{96}$")
_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")
_READ_CHUNK_BYTES = 65536


class DRSnapshotError(ValueError):
    """Raised when snapshot manifest creation, parsing, or validation fails."""


def _utc_now(now_utc: datetime | None = None) -> datetime:
    if now_utc is None:
        return datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        return now_utc.replace(tzinfo=timezone.utc)
    return now_utc.astimezone(timezone.utc)


def _iso_utc(dt: datetime) -> str:
    return _utc_now(dt).isoformat()


def _is_within_root(candidate: Path, resolved_root: Path) -> bool:
    try:
        candidate.relative_to(resolved_root)
        return True
    except ValueError:
        return False


def _validate_workspace_id(workspace_id: str) -> str:
    if not isinstance(workspace_id, str) or not workspace_id.strip():
        raise DRSnapshotError("workspace_id must be a non-empty string")
    ws = workspace_id.strip()
    if ws != workspace_id:
        raise DRSnapshotError(f"workspace_id must not have leading/trailing whitespace: {workspace_id!r}")
    if "\x00" in ws:
        raise DRSnapshotError(f"workspace_id contains null byte: {workspace_id!r}")
    if "/" in ws or "\\" in ws:
        raise DRSnapshotError(f"workspace_id must not contain path separators: {workspace_id!r}")
    if ws in {".", ".."} or ".." in ws:
        raise DRSnapshotError(f"workspace_id must not contain traversal segments: {workspace_id!r}")
    if _DRIVE_PREFIX_RE.match(ws):
        raise DRSnapshotError(f"workspace_id must not contain a drive prefix: {workspace_id!r}")
    return ws


def _normalize_relative_path(raw_path: str) -> str:
    if not isinstance(raw_path, str) or not raw_path:
        raise DRSnapshotError("relative_path must be a non-empty string")
    if "\x00" in raw_path:
        raise DRSnapshotError(f"relative_path contains null byte: {raw_path!r}")
    if raw_path.startswith(("/", "\\")):
        raise DRSnapshotError(f"relative_path must not be absolute: {raw_path!r}")
    if _DRIVE_PREFIX_RE.match(raw_path):
        raise DRSnapshotError(f"relative_path must not have a drive prefix: {raw_path!r}")

    normalized = raw_path.replace("\\", "/")
    if normalized.startswith("/"):
        raise DRSnapshotError(f"relative_path must not be absolute: {raw_path!r}")

    parts = normalized.split("/")
    for part in parts:
        if not part:
            raise DRSnapshotError(f"relative_path contains empty segment: {raw_path!r}")
        if part in {".", ".."}:
            raise DRSnapshotError(f"relative_path contains traversal segment: {raw_path!r}")
        if _DRIVE_PREFIX_RE.match(part):
            raise DRSnapshotError(f"relative_path contains drive prefix segment: {raw_path!r}")

    return "/".join(parts)


def _validate_sha384(digest: str, *, field_name: str = "sha384") -> str:
    if not isinstance(digest, str) or not _SHA384_HEX_RE.match(digest):
        raise DRSnapshotError(f"{field_name} must be a lowercase 96-char hex SHA-384 digest")
    return digest


def _sha384_file(path: Path) -> tuple[int, str]:
    hasher = hashlib.sha384()
    total_bytes = 0
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(_READ_CHUNK_BYTES)
            if not chunk:
                break
            hasher.update(chunk)
            total_bytes += len(chunk)
    return total_bytes, hasher.hexdigest()


def _canonical_json_bytes(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def _compute_manifest_sha384(
    *,
    schema_version: str,
    snapshot_id: str,
    created_at_utc: str,
    workspaces: tuple[str, ...],
    entries: tuple[DRSnapshotFileEntry, ...],
) -> str:
    canonical_payload = {
        "schema_version": schema_version,
        "snapshot_id": snapshot_id,
        "created_at_utc": created_at_utc,
        "workspaces": list(workspaces),
        "entries": [entry.to_dict() for entry in entries],
    }
    return hashlib.sha384(_canonical_json_bytes(canonical_payload)).hexdigest()


@dataclass(frozen=True)
class DRSnapshotFileEntry:
    """Single file record in a multi-workspace DR snapshot manifest."""

    workspace_id: str
    relative_path: str
    size_bytes: int
    sha384: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "workspace_id": self.workspace_id,
            "relative_path": self.relative_path,
            "size_bytes": self.size_bytes,
            "sha384": self.sha384,
        }

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> DRSnapshotFileEntry:
        if not isinstance(data, Mapping):
            raise DRSnapshotError("entry must be a mapping")
        workspace_id = _validate_workspace_id(data.get("workspace_id", ""))
        relative_path = _normalize_relative_path(data.get("relative_path", ""))
        raw_size = data.get("size_bytes")
        if isinstance(raw_size, bool) or not isinstance(raw_size, int) or raw_size < 0:
            raise DRSnapshotError(f"size_bytes must be a non-negative integer for {workspace_id}/{relative_path}")
        sha384 = _validate_sha384(data.get("sha384", ""), field_name="entry.sha384")
        return cls(
            workspace_id=workspace_id,
            relative_path=relative_path,
            size_bytes=raw_size,
            sha384=sha384,
        )


@dataclass(frozen=True)
class DRSnapshotManifest:
    """Deterministic multi-workspace SHA-384 disaster-recovery snapshot manifest."""

    schema_version: str
    snapshot_id: str
    created_at_utc: str
    workspaces: tuple[str, ...]
    entries: tuple[DRSnapshotFileEntry, ...]
    manifest_sha384: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "snapshot_id": self.snapshot_id,
            "created_at_utc": self.created_at_utc,
            "workspaces": list(self.workspaces),
            "entries": [entry.to_dict() for entry in self.entries],
            "manifest_sha384": self.manifest_sha384,
        }

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> DRSnapshotManifest:
        if not isinstance(data, Mapping):
            raise DRSnapshotError("manifest must be a mapping")
        schema_version = data.get("schema_version")
        if schema_version != SCHEMA_VERSION:
            raise DRSnapshotError(f"Unsupported manifest schema_version: {schema_version!r}")

        snapshot_id = data.get("snapshot_id")
        if not isinstance(snapshot_id, str) or not snapshot_id.strip():
            raise DRSnapshotError("snapshot_id must be a non-empty string")
        created_at_utc = data.get("created_at_utc")
        if not isinstance(created_at_utc, str) or not created_at_utc.strip():
            raise DRSnapshotError("created_at_utc must be a non-empty ISO-8601 string")

        raw_workspaces = data.get("workspaces")
        if not isinstance(raw_workspaces, (list, tuple)) or not raw_workspaces:
            raise DRSnapshotError("workspaces must be a non-empty list of workspace IDs")
        validated_workspaces: list[str] = []
        seen_ws: set[str] = set()
        for raw_ws in raw_workspaces:
            ws = _validate_workspace_id(raw_ws)
            if ws in seen_ws:
                raise DRSnapshotError(f"Duplicate workspace_id in manifest: {ws!r}")
            seen_ws.add(ws)
            validated_workspaces.append(ws)
        workspaces = tuple(sorted(validated_workspaces))

        raw_entries = data.get("entries")
        if not isinstance(raw_entries, (list, tuple)):
            raise DRSnapshotError("entries must be a list")
        parsed_entries: list[DRSnapshotFileEntry] = []
        seen_keys: set[tuple[str, str]] = set()
        for raw_entry in raw_entries:
            entry = DRSnapshotFileEntry.from_mapping(raw_entry)
            if entry.workspace_id not in seen_ws:
                raise DRSnapshotError(
                    f"Entry references undeclared workspace_id: {entry.workspace_id!r}"
                )
            key = (entry.workspace_id, entry.relative_path)
            if key in seen_keys:
                raise DRSnapshotError(f"Duplicate entry in manifest: {entry.workspace_id}/{entry.relative_path}")
            seen_keys.add(key)
            parsed_entries.append(entry)

        sorted_entries = tuple(sorted(parsed_entries, key=lambda e: (e.workspace_id, e.relative_path)))
        manifest_sha384 = _validate_sha384(data.get("manifest_sha384", ""), field_name="manifest_sha384")
        expected_sha384 = _compute_manifest_sha384(
            schema_version=schema_version,
            snapshot_id=snapshot_id,
            created_at_utc=created_at_utc,
            workspaces=workspaces,
            entries=sorted_entries,
        )
        if manifest_sha384 != expected_sha384:
            raise DRSnapshotError(
                f"manifest_sha384 mismatch: expected {expected_sha384}, got {manifest_sha384}"
            )
        return cls(
            schema_version=schema_version,
            snapshot_id=snapshot_id,
            created_at_utc=created_at_utc,
            workspaces=workspaces,
            entries=sorted_entries,
            manifest_sha384=manifest_sha384,
        )

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DRSnapshotManifest:
        return cls.from_mapping(data)


@dataclass(frozen=True)
class DRRestoreVerificationReceipt:
    """Fail-closed verification receipt produced by ``verify_point_in_time_restore``."""

    snapshot_id: str
    staging_root: str
    verified: bool
    files_expected: int
    files_restored: int
    files_verified: int
    bytes_restored: int
    mismatched_paths: tuple[str, ...]
    missing_paths: tuple[str, ...]
    rejected_paths: tuple[str, ...]
    error: str | None
    timestamp_utc: str
    receipt_path: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "snapshot_id": self.snapshot_id,
            "staging_root": self.staging_root,
            "verified": self.verified,
            "files_expected": self.files_expected,
            "files_restored": self.files_restored,
            "files_verified": self.files_verified,
            "bytes_restored": self.bytes_restored,
            "mismatched_paths": list(self.mismatched_paths),
            "missing_paths": list(self.missing_paths),
            "rejected_paths": list(self.rejected_paths),
            "error": self.error,
            "timestamp_utc": self.timestamp_utc,
            "receipt_path": self.receipt_path,
        }

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> DRRestoreVerificationReceipt:
        if not isinstance(data, Mapping):
            raise DRSnapshotError("receipt must be a mapping")
        return cls(
            snapshot_id=str(data["snapshot_id"]),
            staging_root=str(data["staging_root"]),
            verified=bool(data["verified"]),
            files_expected=int(data["files_expected"]),
            files_restored=int(data["files_restored"]),
            files_verified=int(data["files_verified"]),
            bytes_restored=int(data["bytes_restored"]),
            mismatched_paths=tuple(str(p) for p in data.get("mismatched_paths", ())),
            missing_paths=tuple(str(p) for p in data.get("missing_paths", ())),
            rejected_paths=tuple(str(p) for p in data.get("rejected_paths", ())),
            error=None if data.get("error") is None else str(data["error"]),
            timestamp_utc=str(data["timestamp_utc"]),
            receipt_path=None if data.get("receipt_path") is None else str(data["receipt_path"]),
        )


def _persist_receipt_if_requested(
    receipt: DRRestoreVerificationReceipt,
    receipt_path: str | Path | None,
) -> DRRestoreVerificationReceipt:
    if receipt_path is not None:
        atomic_write_json(receipt_path, receipt.to_dict())
    return receipt


def _extract_raw_rejected_paths(raw: Mapping[str, Any]) -> tuple[str, ...]:
    rejected: list[str] = []
    raw_entries = raw.get("entries")
    if isinstance(raw_entries, (list, tuple)):
        for item in raw_entries:
            if not isinstance(item, Mapping):
                continue
            ws = item.get("workspace_id", "")
            rel = item.get("relative_path", "")
            try:
                _validate_workspace_id(ws)
                _normalize_relative_path(rel)
            except DRSnapshotError:
                rejected.append(f"{ws}/{rel}")
    return tuple(sorted(set(rejected)))


def create_dr_snapshot_manifest(
    workspaces: Mapping[str, str | Path],
    *,
    snapshot_id: str | None = None,
    created_at_utc: datetime | None = None,
    manifest_path: str | Path | None = None,
) -> DRSnapshotManifest:
    """Create a deterministic SHA-384 snapshot manifest across one or more workspaces."""
    if not workspaces:
        raise DRSnapshotError("workspaces mapping must not be empty")

    now_iso = _iso_utc(_utc_now(created_at_utc))
    validated_ws: dict[str, Path] = {}
    for raw_ws_id, raw_root in sorted(workspaces.items()):
        ws_id = _validate_workspace_id(raw_ws_id)
        root_path = Path(raw_root)
        if not root_path.exists() or not root_path.is_dir():
            raise DRSnapshotError(f"Workspace root does not exist or is not a directory: {ws_id} -> {root_path}")
        validated_ws[ws_id] = root_path.resolve(strict=True)

    entries: list[DRSnapshotFileEntry] = []
    for ws_id, resolved_root in sorted(validated_ws.items()):
        for dirpath, dirnames, filenames in os.walk(resolved_root, followlinks=False):
            dirnames.sort()
            filenames.sort()
            current_dir = Path(dirpath)
            for name in filenames:
                file_path = current_dir / name
                if file_path.is_symlink():
                    target = file_path.resolve(strict=False)
                    if not _is_within_root(target, resolved_root):
                        raise DRSnapshotError(
                            f"Refusing to snapshot symlink escaping workspace {ws_id}: {file_path}"
                        )
                    if not target.is_file():
                        continue
                    size_bytes, digest = _sha384_file(target)
                else:
                    resolved_file = file_path.resolve(strict=True)
                    if not _is_within_root(resolved_file, resolved_root):
                        raise DRSnapshotError(
                            f"Refusing to snapshot file escaping workspace {ws_id}: {file_path}"
                        )
                    if not resolved_file.is_file():
                        continue
                    size_bytes, digest = _sha384_file(resolved_file)

                rel_posix = _normalize_relative_path(file_path.relative_to(resolved_root).as_posix())
                entries.append(
                    DRSnapshotFileEntry(
                        workspace_id=ws_id,
                        relative_path=rel_posix,
                        size_bytes=size_bytes,
                        sha384=digest,
                    )
                )

    sorted_entries = tuple(sorted(entries, key=lambda e: (e.workspace_id, e.relative_path)))
    ws_ids = tuple(sorted(validated_ws.keys()))

    if snapshot_id is None:
        id_seed = hashlib.sha384(
            _canonical_json_bytes(
                {
                    "created_at_utc": now_iso,
                    "workspaces": list(ws_ids),
                    "entries": [e.to_dict() for e in sorted_entries],
                }
            )
        ).hexdigest()[:16]
        resolved_snapshot_id = f"dr-{id_seed}"
    else:
        if not isinstance(snapshot_id, str) or not snapshot_id.strip():
            raise DRSnapshotError("snapshot_id must be a non-empty string")
        resolved_snapshot_id = snapshot_id.strip()

    manifest_sha384 = _compute_manifest_sha384(
        schema_version=SCHEMA_VERSION,
        snapshot_id=resolved_snapshot_id,
        created_at_utc=now_iso,
        workspaces=ws_ids,
        entries=sorted_entries,
    )
    manifest = DRSnapshotManifest(
        schema_version=SCHEMA_VERSION,
        snapshot_id=resolved_snapshot_id,
        created_at_utc=now_iso,
        workspaces=ws_ids,
        entries=sorted_entries,
        manifest_sha384=manifest_sha384,
    )
    if manifest_path is not None:
        atomic_write_json(manifest_path, manifest.to_dict())
    return manifest


def verify_point_in_time_restore(
    manifest: DRSnapshotManifest | Mapping[str, Any] | str | Path,
    source_workspaces: Mapping[str, str | Path],
    staging_root: str | Path,
    *,
    receipt_path: str | Path | None = None,
    now_utc: datetime | None = None,
) -> DRRestoreVerificationReceipt:
    """Verify and restore a snapshot manifest into ``staging_root`` fail-closed."""
    ts_iso = _iso_utc(_utc_now(now_utc))
    staging_path = Path(staging_root)
    receipt_path_str = str(Path(receipt_path)) if receipt_path is not None else None

    # Step 1: Parse and strictly validate manifest before touching staging_root.
    raw_manifest_id = "unknown"
    raw_entry_count = 0
    try:
        if isinstance(manifest, DRSnapshotManifest):
            parsed = DRSnapshotManifest.from_mapping(manifest.to_dict())
        elif isinstance(manifest, Mapping):
            raw_manifest_id = str(manifest.get("snapshot_id", "unknown"))
            raw_entries = manifest.get("entries")
            raw_entry_count = len(raw_entries) if isinstance(raw_entries, (list, tuple)) else 0
            parsed = DRSnapshotManifest.from_mapping(manifest)
        else:
            raw_data = json.loads(Path(manifest).read_text(encoding="utf-8"))
            if isinstance(raw_data, Mapping):
                raw_manifest_id = str(raw_data.get("snapshot_id", "unknown"))
                raw_entries = raw_data.get("entries")
                raw_entry_count = len(raw_entries) if isinstance(raw_entries, (list, tuple)) else 0
            parsed = DRSnapshotManifest.from_mapping(raw_data)
    except (DRSnapshotError, OSError, json.JSONDecodeError) as exc:
        rejected = _extract_raw_rejected_paths(manifest) if isinstance(manifest, Mapping) else ()
        receipt = DRRestoreVerificationReceipt(
            snapshot_id=raw_manifest_id,
            staging_root=str(staging_path),
            verified=False,
            files_expected=raw_entry_count,
            files_restored=0,
            files_verified=0,
            bytes_restored=0,
            mismatched_paths=(),
            missing_paths=(),
            rejected_paths=rejected,
            error=str(exc),
            timestamp_utc=ts_iso,
            receipt_path=receipt_path_str,
        )
        return _persist_receipt_if_requested(receipt, receipt_path)

    # Step 2: Resolve & validate source workspace roots and every entry before writing anything.
    missing_paths: list[str] = []
    mismatched_paths: list[str] = []
    rejected_paths: list[str] = []
    verified_sources: list[tuple[DRSnapshotFileEntry, Path]] = []

    resolved_sources: dict[str, Path] = {}
    for ws_id in parsed.workspaces:
        raw_root = source_workspaces.get(ws_id)
        if raw_root is None:
            rejected_paths.append(ws_id)
            continue
        root_path = Path(raw_root)
        if not root_path.exists() or not root_path.is_dir():
            rejected_paths.append(ws_id)
            continue
        resolved_sources[ws_id] = root_path.resolve(strict=True)

    for entry in parsed.entries:
        entry_key = f"{entry.workspace_id}/{entry.relative_path}"
        ws_root = resolved_sources.get(entry.workspace_id)
        if ws_root is None:
            missing_paths.append(entry_key)
            continue
        src_path = ws_root.joinpath(*entry.relative_path.split("/"))
        if src_path.is_symlink():
            target = src_path.resolve(strict=False)
            if not _is_within_root(target, ws_root):
                rejected_paths.append(entry_key)
                continue
            src_resolved = target
        else:
            if not src_path.exists():
                missing_paths.append(entry_key)
                continue
            src_resolved = src_path.resolve(strict=True)
            if not _is_within_root(src_resolved, ws_root):
                rejected_paths.append(entry_key)
                continue

        if not src_resolved.exists() or not src_resolved.is_file():
            missing_paths.append(entry_key)
            continue

        actual_size, actual_sha384 = _sha384_file(src_resolved)
        if actual_size != entry.size_bytes or actual_sha384 != entry.sha384:
            mismatched_paths.append(entry_key)
            continue
        verified_sources.append((entry, src_resolved))

    if missing_paths or mismatched_paths or rejected_paths:
        parts: list[str] = []
        if rejected_paths:
            parts.append(f"rejected={len(rejected_paths)}")
        if missing_paths:
            parts.append(f"missing={len(missing_paths)}")
        if mismatched_paths:
            parts.append(f"mismatched={len(mismatched_paths)}")
        receipt = DRRestoreVerificationReceipt(
            snapshot_id=parsed.snapshot_id,
            staging_root=str(staging_path),
            verified=False,
            files_expected=len(parsed.entries),
            files_restored=0,
            files_verified=0,
            bytes_restored=0,
            mismatched_paths=tuple(sorted(set(mismatched_paths))),
            missing_paths=tuple(sorted(set(missing_paths))),
            rejected_paths=tuple(sorted(set(rejected_paths))),
            error=f"DR restore verification failed ({', '.join(parts)})",
            timestamp_utc=ts_iso,
            receipt_path=receipt_path_str,
        )
        return _persist_receipt_if_requested(receipt, receipt_path)

    # Step 3: Restore every verified file atomically into staging_root and re-verify from disk.
    staging_path.mkdir(parents=True, exist_ok=True)
    resolved_staging = staging_path.resolve(strict=True)
    files_restored = 0
    files_verified = 0
    bytes_restored = 0

    for entry, src_resolved in verified_sources:
        entry_key = f"{entry.workspace_id}/{entry.relative_path}"
        dst_path = resolved_staging.joinpath(entry.workspace_id, *entry.relative_path.split("/"))
        dst_parent = dst_path.parent.resolve(strict=False)
        if not _is_within_root(dst_parent, resolved_staging):
            rejected_paths.append(entry_key)
            continue
        dst_parent.mkdir(parents=True, exist_ok=True)
        payload = src_resolved.read_bytes()
        atomic_write_bytes(dst_path, payload)
        files_restored += 1

        restored_size, restored_sha384 = _sha384_file(dst_path)
        if restored_size != entry.size_bytes or restored_sha384 != entry.sha384:
            mismatched_paths.append(entry_key)
        else:
            files_verified += 1
            bytes_restored += restored_size

    verified = (
        not rejected_paths
        and not mismatched_paths
        and files_restored == len(parsed.entries)
        and files_verified == len(parsed.entries)
    )
    receipt = DRRestoreVerificationReceipt(
        snapshot_id=parsed.snapshot_id,
        staging_root=str(staging_path),
        verified=verified,
        files_expected=len(parsed.entries),
        files_restored=files_restored,
        files_verified=files_verified,
        bytes_restored=bytes_restored,
        mismatched_paths=tuple(sorted(set(mismatched_paths))),
        missing_paths=(),
        rejected_paths=tuple(sorted(set(rejected_paths))),
        error=None if verified else "Post-restore SHA-384 parity check failed",
        timestamp_utc=ts_iso,
        receipt_path=receipt_path_str,
    )
    return _persist_receipt_if_requested(receipt, receipt_path)


__all__ = [
    "SCHEMA_VERSION",
    "DRRestoreVerificationReceipt",
    "DRSnapshotError",
    "DRSnapshotFileEntry",
    "DRSnapshotManifest",
    "create_dr_snapshot_manifest",
    "verify_point_in_time_restore",
]
