"""Atomic SHA-256-verified rollback and backup inspection for selector migrations."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.selector_migration.registry import (
    DEFAULT_STORE_DIR,
    MigrationStateError,
    StoreIntegrityError,
    atomic_write_bytes,
    get_migration,
    sha256_bytes,
    update_migration,
    utc_now_iso,
)


@dataclass
class RollbackResult:
    """Outcome of rolling back an applied selector migration."""

    migration_id: str
    status: str
    restored_files: list[str]
    backup_dir: str
    rolled_back_utc: str
    verified_hashes: dict[str, str]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _resolve_target_path(entry: dict[str, Any], scripts_dir: Path | str | None) -> Path:
    if scripts_dir is not None and entry.get("rel_path"):
        return Path(scripts_dir) / str(entry["rel_path"])
    return Path(str(entry["path"]))


def _load_manifest(backup_dir: Path) -> dict[str, Any]:
    manifest_path = backup_dir / "manifest.json"
    if not manifest_path.is_file():
        raise StoreIntegrityError(f"Missing backup manifest: {manifest_path}")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise StoreIntegrityError(
            f"Corrupted backup manifest {manifest_path}: {exc}"
        ) from exc
    if not isinstance(manifest, dict) or not isinstance(manifest.get("files"), list):
        raise StoreIntegrityError(f"Invalid backup manifest schema: {manifest_path}")
    return manifest


def rollback_migration(
    migration_id: str,
    *,
    store_dir: Path | str = DEFAULT_STORE_DIR,
    scripts_dir: Path | str | None = None,
) -> RollbackResult:
    """Atomically restore all SmartScript files modified by an applied migration.

    Verifies SHA-256 of every backup file against ``pre_sha256`` before mutating any
    target file, then re-verifies every restored target file after writing.
    """
    store_path = Path(store_dir)
    record = get_migration(migration_id, store_dir=store_path)

    if record.status == "rolled_back":
        raise MigrationStateError(f"Migration {migration_id} is already rolled_back")
    if record.status != "applied":
        raise MigrationStateError(
            f"Cannot roll back migration {migration_id} in status '{record.status}'"
        )

    backup_dir = (
        Path(record.backup_dir)
        if record.backup_dir
        else store_path / "backups" / migration_id
    )
    manifest = _load_manifest(backup_dir)

    # Phase 1: Validate every backup file hash BEFORE mutating any target file.
    pending_restores: list[tuple[Path, bytes, str]] = []
    for entry in manifest["files"]:
        backup_file = backup_dir / str(entry["backup_file"])
        expected_pre = str(entry["pre_sha256"])
        if not backup_file.is_file():
            raise StoreIntegrityError(f"Missing backup file: {backup_file}")
        raw_bytes = backup_file.read_bytes()
        actual_hash = sha256_bytes(raw_bytes)
        if actual_hash != expected_pre:
            raise StoreIntegrityError(
                f"Backup hash mismatch for {backup_file}: "
                f"expected {expected_pre}, got {actual_hash}"
            )
        target_path = _resolve_target_path(entry, scripts_dir)
        pending_restores.append((target_path, raw_bytes, expected_pre))

    # Phase 2: Atomically restore exact raw bytes.
    restored_files: list[str] = []
    for target_path, raw_bytes, _expected_pre in pending_restores:
        atomic_write_bytes(target_path, raw_bytes)
        restored_files.append(str(target_path))

    # Phase 3: Re-read and verify every restored target file hash.
    verified_hashes: dict[str, str] = {}
    for target_path, _raw_bytes, expected_pre in pending_restores:
        restored_hash = sha256_bytes(target_path.read_bytes())
        if restored_hash != expected_pre:
            raise StoreIntegrityError(
                f"Restored file hash mismatch for {target_path}: "
                f"expected {expected_pre}, got {restored_hash}"
            )
        verified_hashes[str(target_path)] = restored_hash

    rolled_back_utc = utc_now_iso()
    updated = update_migration(
        migration_id,
        store_dir=store_path,
        status="rolled_back",
        rolled_back_utc=rolled_back_utc,
    )
    return RollbackResult(
        migration_id=migration_id,
        status=updated.status,
        restored_files=restored_files,
        backup_dir=str(backup_dir),
        rolled_back_utc=rolled_back_utc,
        verified_hashes=verified_hashes,
    )


def verify_backup_snapshot(
    migration_id: str,
    *,
    store_dir: Path | str = DEFAULT_STORE_DIR,
    scripts_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Verify backup manifest, backup SHA-256 hashes, and live target file hashes."""
    store_path = Path(store_dir)
    record = get_migration(migration_id, store_dir=store_path)
    backup_dir = (
        Path(record.backup_dir)
        if record.backup_dir
        else store_path / "backups" / migration_id
    )
    errors: list[str] = []
    files_checked = 0

    try:
        manifest = _load_manifest(backup_dir)
    except StoreIntegrityError as exc:
        return {
            "ok": False,
            "migration_id": migration_id,
            "status": record.status,
            "backup_dir": str(backup_dir),
            "files_checked": 0,
            "errors": [str(exc)],
        }

    for entry in manifest["files"]:
        files_checked += 1
        backup_file = backup_dir / str(entry["backup_file"])
        expected_pre = str(entry["pre_sha256"])
        expected_post = str(entry["post_sha256"])

        if not backup_file.is_file():
            errors.append(f"Missing backup file: {backup_file}")
        else:
            actual_backup = sha256_bytes(backup_file.read_bytes())
            if actual_backup != expected_pre:
                errors.append(
                    f"Backup hash mismatch for {backup_file}: "
                    f"expected {expected_pre}, got {actual_backup}"
                )

        target_path = _resolve_target_path(entry, scripts_dir)
        if record.status in ("applied", "rolled_back"):
            expected_live = expected_post if record.status == "applied" else expected_pre
            if not target_path.is_file():
                errors.append(f"Missing target file: {target_path}")
            else:
                actual_live = sha256_bytes(target_path.read_bytes())
                if actual_live != expected_live:
                    errors.append(
                        f"Live file hash mismatch for {target_path} "
                        f"(status={record.status}): expected {expected_live}, "
                        f"got {actual_live}"
                    )

    return {
        "ok": len(errors) == 0,
        "migration_id": migration_id,
        "status": record.status,
        "backup_dir": str(backup_dir),
        "files_checked": files_checked,
        "errors": errors,
    }
