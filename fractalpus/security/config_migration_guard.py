"""Atomic, SHA-384 verified configuration migration guard (pure Python 3.10+ stdlib)."""
from __future__ import annotations

import copy
import hashlib
import hmac
import json
import os
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

__all__ = [
    "MigrationError",
    "MigrationReceipt",
    "SnapshotIntegrityError",
    "atomic_write_json_no_bom",
    "compute_sha384_bytes",
    "compute_sha384_file",
    "create_pre_migration_snapshot",
    "migrate_config_atomic",
    "restore_snapshot_verified",
]


class MigrationError(RuntimeError):
    """Raised when a configuration migration fails."""


class SnapshotIntegrityError(MigrationError):
    """Raised when a pre-migration snapshot is missing or fails SHA-384 verification."""


@dataclass(frozen=True)
class MigrationReceipt:
    """Immutable receipt describing a completed atomic configuration migration."""

    config_path: Path
    snapshot_path: Path
    before_sha384: str
    after_sha384: str
    from_version: int
    to_version: int
    applied_steps: tuple[tuple[int, int], ...]
    migrated_at: str


def compute_sha384_bytes(data: bytes) -> str:
    """Return the lowercase hexadecimal SHA-384 digest of ``data``."""
    return hashlib.sha384(data).hexdigest()


def compute_sha384_file(path: Path) -> str:
    """Return the lowercase hexadecimal SHA-384 digest of the file at ``path``."""
    digest = hashlib.sha384()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _atomic_write_bytes(path: Path, data: bytes) -> str:
    """Write exact ``data`` to ``path`` via same-dir temp file + fsync + os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return compute_sha384_bytes(data)


def atomic_write_json_no_bom(path: Path, payload: dict[str, Any]) -> str:
    """Atomically write ``payload`` as UTF-8 JSON without BOM and return its SHA-384 hex digest."""
    if not isinstance(payload, dict):
        raise MigrationError(
            f"Config payload must be a dict, got {type(payload).__name__}."
        )
    serialized = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    encoded = serialized.encode("utf-8")
    return _atomic_write_bytes(path, encoded)


def create_pre_migration_snapshot(
    config_path: Path,
    snapshot_path: Path | None = None,
) -> tuple[Path, str]:
    """Atomically copy exact bytes of ``config_path`` to a snapshot file and return ``(path, sha384)``."""
    src = Path(config_path)
    if not src.is_file():
        raise MigrationError(f"Config file not found for snapshot: {src}")
    snap = (
        Path(snapshot_path)
        if snapshot_path is not None
        else src.with_name(f"{src.name}.pre_migration.bak")
    )
    raw = src.read_bytes()
    digest = _atomic_write_bytes(snap, raw)
    return snap, digest


def restore_snapshot_verified(
    config_path: Path,
    snapshot_path: Path,
    expected_sha384: str,
) -> None:
    """Verify ``snapshot_path`` against ``expected_sha384`` before atomically restoring ``config_path``."""
    snap = Path(snapshot_path)
    if not snap.is_file():
        raise SnapshotIntegrityError(f"Snapshot file is missing: {snap}")
    raw = snap.read_bytes()
    actual = compute_sha384_bytes(raw)
    if not hmac.compare_digest(actual.lower(), expected_sha384.strip().lower()):
        raise SnapshotIntegrityError(
            f"Snapshot SHA-384 mismatch for {snap}: expected {expected_sha384}, got {actual}."
        )
    _atomic_write_bytes(Path(config_path), raw)


def migrate_config_atomic(
    config_path: Path,
    *,
    steps: Sequence[tuple[int, int, Callable[[dict[str, Any]], dict[str, Any]]]],
    validator: Callable[[dict[str, Any]], None] | None = None,
    version_key: str = "schema_version",
    snapshot_path: Path | None = None,
) -> MigrationReceipt:
    """Run ordered schema migrations atomically with SHA-384 verified rollback on failure."""
    target = Path(config_path)
    snap_path, before_sha = create_pre_migration_snapshot(target, snapshot_path=snapshot_path)

    try:
        raw_text = target.read_bytes().decode("utf-8-sig")
        data = json.loads(raw_text)
        if not isinstance(data, dict):
            raise MigrationError(
                f"Config file '{target}' must contain a JSON object, got {type(data).__name__}."
            )

        current = copy.deepcopy(data)
        raw_version = current.get(version_key, 0)
        if isinstance(raw_version, bool) or not isinstance(raw_version, int):
            try:
                from_version = int(raw_version)
            except (TypeError, ValueError) as exc:
                raise MigrationError(
                    f"Config version key '{version_key}' must be an integer, got {raw_version!r}."
                ) from exc
        else:
            from_version = raw_version

        current_version = from_version
        ordered_steps = sorted(steps, key=lambda item: (item[0], item[1]))
        applied: list[tuple[int, int]] = []

        for src_ver, dst_ver, transform in ordered_steps:
            if src_ver == current_version:
                updated = transform(copy.deepcopy(current))
                if not isinstance(updated, dict):
                    raise MigrationError(
                        f"Migration step ({src_ver} -> {dst_ver}) must return a dict, "
                        f"got {type(updated).__name__}."
                    )
                updated[version_key] = dst_ver
                current = updated
                current_version = dst_ver
                applied.append((src_ver, dst_ver))

        if validator is not None:
            validator(copy.deepcopy(current))

        after_sha = atomic_write_json_no_bom(target, current)
    except BaseException as exc:
        restore_snapshot_verified(target, snap_path, before_sha)
        if isinstance(exc, MigrationError):
            raise
        raise MigrationError(f"Config migration failed for '{target}': {exc}") from exc

    return MigrationReceipt(
        config_path=target,
        snapshot_path=snap_path,
        before_sha384=before_sha,
        after_sha384=after_sha,
        from_version=from_version,
        to_version=current_version,
        applied_steps=tuple(applied),
        migrated_at=datetime.now(timezone.utc).isoformat(),
    )
