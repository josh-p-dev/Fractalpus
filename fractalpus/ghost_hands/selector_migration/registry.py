# cli-only-intentional: reason=Migrated during W1-2 Ghost Hands package consolidation; unified in Wave 2 expiry=2027-06-30
"""Persistent, tamper-evident registry for UI selector migrations.

Stores a canonical JSON snapshot (``migrations.json``) alongside an
append-only JSONL audit trail (``migrations.jsonl``). All writes use
Windows-safe atomic replacement guarded by per-path thread locks and a
cross-process advisory lock file.
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import hashlib
import json
import os
import tempfile
import threading
import time
import uuid
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any

DEFAULT_STORE_DIR = Path(".ops/selector_migrations")
REGISTRY_SCHEMA_VERSION = "1.0"
VALID_STATUSES = frozenset({"candidate", "verified", "applied", "failed", "rolled_back"})
REQUIRED_RECORD_FIELDS = (
    "migration_id",
    "app_id",
    "app_version_or_hash",
    "old_selector",
    "new_selector",
    "confidence",
    "verified_jev_receipt_id",
    "shadow_replay_passed",
    "status",
    "created_utc",
    "updated_utc",
    "schema_version",
)

_ALLOWED_UPDATE_FIELDS = frozenset(
    {
        "new_selector",
        "confidence",
        "verified_jev_receipt_id",
        "shadow_replay_passed",
        "status",
        "affected_files",
        "backup_dir",
        "applied_utc",
        "rolled_back_utc",
        "error",
        "metadata",
    }
)

_SNAPSHOT_FILENAME = "migrations.json"
_AUDIT_FILENAME = "migrations.jsonl"
_LOCK_FILENAME = ".store.lock"

_PATH_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: dict[str, threading.RLock] = {}


class SelectorMigrationError(Exception):
    """Base error for selector migration registry operations."""


class MigrationNotFoundError(SelectorMigrationError):
    """Raised when a requested migration_id does not exist in the registry."""


class MigrationStateError(SelectorMigrationError):
    """Raised when a migration record or transition is invalid."""


class StoreIntegrityError(SelectorMigrationError):
    """Raised when the underlying registry store fails integrity checks."""


def utc_now_iso() -> str:
    """Return the current UTC time as an ISO-8601 string."""
    return dt.datetime.now(dt.timezone.utc).isoformat()


def sha256_bytes(data: bytes) -> str:
    """Return the lowercase SHA-256 hex digest of ``data``."""
    return hashlib.sha256(data).hexdigest()


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Atomically write ``data`` to ``path`` with Windows-safe retry semantics."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        last_exc: OSError | None = None
        for attempt in range(5):
            try:
                os.replace(tmp_path, target)
                return
            except (PermissionError, OSError) as exc:
                last_exc = exc
                if attempt == 4:
                    raise
                time.sleep(0.02 * (attempt + 1))
        if last_exc is not None:
            raise last_exc
    except BaseException:
        with contextlib.suppress(OSError):
            if tmp_path.exists():
                tmp_path.unlink()
        raise


def atomic_write_json(path: Path, payload: Any) -> None:
    """Atomically serialize ``payload`` as formatted UTF-8 JSON with trailing newline."""
    encoded = (json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode(
        "utf-8"
    )
    atomic_write_bytes(path, encoded)


def _get_thread_lock(store_dir: Path) -> threading.RLock:
    key = str(store_dir.resolve())
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PATH_LOCKS[key] = lock
        return lock


@contextlib.contextmanager
def _cross_process_lock(lock_path: Path) -> Iterator[None]:
    """Acquire a best-effort cross-process lock file on Windows or POSIX."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as handle:
        locked = False
        try:
            if os.name == "nt":
                try:
                    import msvcrt

                    handle.seek(0)
                    if handle.tell() == 0:
                        handle.write(b"0")
                        handle.flush()
                    for attempt in range(50):
                        try:
                            handle.seek(0)
                            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                            locked = True
                            break
                        except OSError:
                            if attempt == 49:
                                raise
                            time.sleep(0.02)
                except ImportError:
                    pass
            else:
                try:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                    locked = True
                except ImportError:
                    pass
            yield
        finally:
            if locked:
                if os.name == "nt":
                    with contextlib.suppress(ImportError, OSError):
                        import msvcrt

                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    with contextlib.suppress(ImportError, OSError):
                        import fcntl

                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _validate_non_empty_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise MigrationStateError(f"{field_name} must be a non-empty string")
    return value


def _validate_confidence(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MigrationStateError("confidence must be a float between 0.0 and 1.0")
    score = float(value)
    if not (0.0 <= score <= 1.0):
        raise MigrationStateError(f"confidence must be within [0.0, 1.0], got {score!r}")
    return score


def _validate_status(value: Any) -> str:
    if not isinstance(value, str) or value not in VALID_STATUSES:
        raise MigrationStateError(
            f"status must be one of {sorted(VALID_STATUSES)}, got {value!r}"
        )
    return value


def _generate_migration_id(app_id: str, app_version_or_hash: str, old_selector: str) -> str:
    nonce = f"{time.time_ns()}:{uuid.uuid4().hex}"
    raw = f"{app_id}\0{app_version_or_hash}\0{old_selector}\0{nonce}".encode()
    return f"mig-{sha256_bytes(raw)[:16]}"


@dataclasses.dataclass
class SelectorMigrationRecord:
    """Single selector migration entry persisted in the registry."""

    migration_id: str
    app_id: str
    app_version_or_hash: str
    old_selector: str
    new_selector: str
    confidence: float
    verified_jev_receipt_id: str
    shadow_replay_passed: bool
    status: str
    created_utc: str
    updated_utc: str
    schema_version: str = REGISTRY_SCHEMA_VERSION
    affected_files: list[str] = dataclasses.field(default_factory=list)
    backup_dir: str | None = None
    applied_utc: str | None = None
    rolled_back_utc: str | None = None
    error: str | None = None
    metadata: dict[str, Any] = dataclasses.field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize this record to a plain JSON-compatible dictionary."""
        return {
            "migration_id": self.migration_id,
            "app_id": self.app_id,
            "app_version_or_hash": self.app_version_or_hash,
            "old_selector": self.old_selector,
            "new_selector": self.new_selector,
            "confidence": self.confidence,
            "verified_jev_receipt_id": self.verified_jev_receipt_id,
            "shadow_replay_passed": self.shadow_replay_passed,
            "status": self.status,
            "created_utc": self.created_utc,
            "updated_utc": self.updated_utc,
            "schema_version": self.schema_version,
            "affected_files": list(self.affected_files),
            "backup_dir": self.backup_dir,
            "applied_utc": self.applied_utc,
            "rolled_back_utc": self.rolled_back_utc,
            "error": self.error,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SelectorMigrationRecord:
        """Deserialize and validate a record dictionary."""
        if not isinstance(data, Mapping):
            raise StoreIntegrityError("migration record must be a mapping")
        missing = [field for field in REQUIRED_RECORD_FIELDS if field not in data]
        if missing:
            raise StoreIntegrityError(f"migration record missing required fields: {missing}")
        affected = data.get("affected_files", [])
        if affected is None:
            affected_list: list[str] = []
        elif isinstance(affected, list) and all(isinstance(item, str) for item in affected):
            affected_list = list(affected)
        else:
            raise StoreIntegrityError("affected_files must be a list of strings")
        meta = data.get("metadata", {})
        if meta is None:
            meta_dict: dict[str, Any] = {}
        elif isinstance(meta, Mapping):
            meta_dict = dict(meta)
        else:
            raise StoreIntegrityError("metadata must be a mapping")
        return cls(
            migration_id=str(data["migration_id"]),
            app_id=str(data["app_id"]),
            app_version_or_hash=str(data["app_version_or_hash"]),
            old_selector=str(data["old_selector"]),
            new_selector=str(data["new_selector"]),
            confidence=float(data["confidence"]),
            verified_jev_receipt_id=str(data["verified_jev_receipt_id"]),
            shadow_replay_passed=bool(data["shadow_replay_passed"]),
            status=str(data["status"]),
            created_utc=str(data["created_utc"]),
            updated_utc=str(data["updated_utc"]),
            schema_version=str(data["schema_version"]),
            affected_files=affected_list,
            backup_dir=None if data.get("backup_dir") is None else str(data["backup_dir"]),
            applied_utc=None if data.get("applied_utc") is None else str(data["applied_utc"]),
            rolled_back_utc=(
                None if data.get("rolled_back_utc") is None else str(data["rolled_back_utc"])
            ),
            error=None if data.get("error") is None else str(data["error"]),
            metadata=meta_dict,
        )


class SelectorMigrationRegistry:
    """Thread-safe and process-safe registry for UI selector migrations."""

    def __init__(self, store_dir: Path | str = DEFAULT_STORE_DIR) -> None:
        self.store_dir = Path(store_dir)
        self.snapshot_path = self.store_dir / _SNAPSHOT_FILENAME
        self.audit_path = self.store_dir / _AUDIT_FILENAME
        self.lock_path = self.store_dir / _LOCK_FILENAME

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        thread_lock = _get_thread_lock(self.store_dir)
        with thread_lock, _cross_process_lock(self.lock_path):
            yield

    def _read_snapshot_unlocked(self) -> dict[str, Any]:
        if not self.snapshot_path.exists():
            return {
                "schema_version": REGISTRY_SCHEMA_VERSION,
                "updated_utc": utc_now_iso(),
                "records": [],
            }
        try:
            raw = self.snapshot_path.read_text(encoding="utf-8")
            payload = json.loads(raw)
        except (OSError, json.JSONDecodeError) as exc:
            raise StoreIntegrityError(
                f"failed to parse snapshot {self.snapshot_path}: {exc}"
            ) from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("records"), list):
            raise StoreIntegrityError(
                f"snapshot {self.snapshot_path} must be a JSON object with a 'records' list"
            )
        return payload

    def _write_snapshot_unlocked(self, records: list[SelectorMigrationRecord]) -> None:
        payload = {
            "schema_version": REGISTRY_SCHEMA_VERSION,
            "updated_utc": utc_now_iso(),
            "records": [record.to_dict() for record in records],
        }
        atomic_write_json(self.snapshot_path, payload)

    def _append_audit_unlocked(self, event: dict[str, Any]) -> None:
        self.audit_path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(event, sort_keys=True, ensure_ascii=False) + "\n"
        with open(self.audit_path, "a", encoding="utf-8", newline="\n") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())

    def record_migration(
        self,
        app_id: str,
        app_version_or_hash: str,
        old_selector: str,
        new_selector: str,
        confidence: float,
        verified_jev_receipt_id: str,
        *,
        shadow_replay_passed: bool = False,
        status: str = "candidate",
        metadata: Mapping[str, Any] | None = None,
        migration_id: str | None = None,
    ) -> SelectorMigrationRecord:
        """Record a new selector migration entry and append an audit event."""
        app_id_val = _validate_non_empty_str(app_id, "app_id")
        version_val = _validate_non_empty_str(app_version_or_hash, "app_version_or_hash")
        old_sel_val = _validate_non_empty_str(old_selector, "old_selector")
        new_sel_val = _validate_non_empty_str(new_selector, "new_selector")
        receipt_val = _validate_non_empty_str(verified_jev_receipt_id, "verified_jev_receipt_id")
        conf_val = _validate_confidence(confidence)
        status_val = _validate_status(status)
        if metadata is not None and not isinstance(metadata, Mapping):
            raise MigrationStateError("metadata must be a mapping or None")

        now = utc_now_iso()
        mig_id = (
            _validate_non_empty_str(migration_id, "migration_id")
            if migration_id is not None
            else _generate_migration_id(app_id_val, version_val, old_sel_val)
        )

        record = SelectorMigrationRecord(
            migration_id=mig_id,
            app_id=app_id_val,
            app_version_or_hash=version_val,
            old_selector=old_sel_val,
            new_selector=new_sel_val,
            confidence=conf_val,
            verified_jev_receipt_id=receipt_val,
            shadow_replay_passed=bool(shadow_replay_passed),
            status=status_val,
            created_utc=now,
            updated_utc=now,
            schema_version=REGISTRY_SCHEMA_VERSION,
            metadata=dict(metadata) if metadata is not None else {},
        )

        with self._locked():
            snapshot = self._read_snapshot_unlocked()
            records = [SelectorMigrationRecord.from_dict(item) for item in snapshot["records"]]
            if any(existing.migration_id == mig_id for existing in records):
                raise MigrationStateError(f"migration_id already exists: {mig_id}")
            records.append(record)
            self._write_snapshot_unlocked(records)
            self._append_audit_unlocked(
                {
                    "event": "recorded",
                    "timestamp_utc": now,
                    "migration_id": mig_id,
                    "record": record.to_dict(),
                }
            )
        return record

    def get_migration(self, migration_id: str) -> SelectorMigrationRecord:
        """Fetch a single migration record by its ``migration_id``."""
        with self._locked():
            snapshot = self._read_snapshot_unlocked()
            for item in snapshot["records"]:
                if isinstance(item, Mapping) and item.get("migration_id") == migration_id:
                    return SelectorMigrationRecord.from_dict(item)
        raise MigrationNotFoundError(f"migration not found: {migration_id}")

    def lookup_migration(
        self,
        app_id: str,
        app_version_or_hash: str,
        old_selector: str,
        *,
        statuses: Iterable[str] | None = None,
    ) -> SelectorMigrationRecord | None:
        """Return the most recent matching record for an exact version key."""
        allowed = set(statuses) if statuses is not None else None
        if allowed is not None:
            for st in allowed:
                _validate_status(st)

        with self._locked():
            snapshot = self._read_snapshot_unlocked()
            matches: list[SelectorMigrationRecord] = []
            for item in snapshot["records"]:
                record = SelectorMigrationRecord.from_dict(item)
                if (
                    record.app_id == app_id
                    and record.app_version_or_hash == app_version_or_hash
                    and record.old_selector == old_selector
                    and (allowed is None or record.status in allowed)
                ):
                    matches.append(record)
        if not matches:
            return None
        matches.sort(key=lambda rec: (rec.updated_utc, rec.created_utc))
        return matches[-1]

    def list_migrations(
        self,
        *,
        app_id: str | None = None,
        status: str | None = None,
        app_version_or_hash: str | None = None,
    ) -> list[SelectorMigrationRecord]:
        """List migration records matching optional filter criteria."""
        if status is not None:
            _validate_status(status)
        with self._locked():
            snapshot = self._read_snapshot_unlocked()
            result: list[SelectorMigrationRecord] = []
            for item in snapshot["records"]:
                record = SelectorMigrationRecord.from_dict(item)
                if app_id is not None and record.app_id != app_id:
                    continue
                if status is not None and record.status != status:
                    continue
                if (
                    app_version_or_hash is not None
                    and record.app_version_or_hash != app_version_or_hash
                ):
                    continue
                result.append(record)
        return result

    def update_migration(self, migration_id: str, **updates: Any) -> SelectorMigrationRecord:
        """Update allowed fields on an existing migration record and audit the change."""
        unknown = sorted(set(updates) - _ALLOWED_UPDATE_FIELDS)
        if unknown:
            raise MigrationStateError(f"disallowed update field(s): {unknown}")
        if "status" in updates:
            updates["status"] = _validate_status(updates["status"])
        if "confidence" in updates:
            updates["confidence"] = _validate_confidence(updates["confidence"])
        if "new_selector" in updates:
            updates["new_selector"] = _validate_non_empty_str(
                updates["new_selector"], "new_selector"
            )
        if "verified_jev_receipt_id" in updates:
            updates["verified_jev_receipt_id"] = _validate_non_empty_str(
                updates["verified_jev_receipt_id"], "verified_jev_receipt_id"
            )
        if "shadow_replay_passed" in updates:
            updates["shadow_replay_passed"] = bool(updates["shadow_replay_passed"])
        if "affected_files" in updates and updates["affected_files"] is not None:
            if not isinstance(updates["affected_files"], list) or not all(
                isinstance(item, str) for item in updates["affected_files"]
            ):
                raise MigrationStateError("affected_files must be a list of strings")
            updates["affected_files"] = list(updates["affected_files"])
        if "metadata" in updates and updates["metadata"] is not None:
            if not isinstance(updates["metadata"], Mapping):
                raise MigrationStateError("metadata must be a mapping or None")
            updates["metadata"] = dict(updates["metadata"])

        now = utc_now_iso()
        with self._locked():
            snapshot = self._read_snapshot_unlocked()
            records = [SelectorMigrationRecord.from_dict(item) for item in snapshot["records"]]
            target_idx: int | None = None
            for idx, rec in enumerate(records):
                if rec.migration_id == migration_id:
                    target_idx = idx
                    break
            if target_idx is None:
                raise MigrationNotFoundError(f"migration not found: {migration_id}")

            current = records[target_idx]
            data = current.to_dict()
            data.update(updates)
            data["updated_utc"] = now
            updated = SelectorMigrationRecord.from_dict(data)
            records[target_idx] = updated
            self._write_snapshot_unlocked(records)
            self._append_audit_unlocked(
                {
                    "event": "updated",
                    "timestamp_utc": now,
                    "migration_id": migration_id,
                    "updates": dict(updates),
                    "record": updated.to_dict(),
                }
            )
        return updated

    def verify_store(self) -> dict[str, Any]:
        """Verify integrity of both ``migrations.json`` and ``migrations.jsonl``."""
        errors: list[str] = []
        record_count = 0
        jsonl_event_count = 0
        schema_version = REGISTRY_SCHEMA_VERSION

        with self._locked():
            if self.snapshot_path.exists():
                try:
                    payload = json.loads(self.snapshot_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError) as exc:
                    errors.append(f"migrations.json unreadable or invalid JSON: {exc}")
                    payload = None

                if isinstance(payload, dict):
                    snap_version = payload.get("schema_version")
                    if snap_version != REGISTRY_SCHEMA_VERSION:
                        errors.append(
                            f"schema_version mismatch: expected {REGISTRY_SCHEMA_VERSION!r}, "
                            f"got {snap_version!r}"
                        )
                    else:
                        schema_version = str(snap_version)
                    records = payload.get("records")
                    if not isinstance(records, list):
                        errors.append("migrations.json 'records' must be a list")
                    else:
                        record_count = len(records)
                        seen_ids: set[str] = set()
                        for idx, item in enumerate(records):
                            if not isinstance(item, dict):
                                errors.append(f"record[{idx}] is not a JSON object")
                                continue
                            missing = [f for f in REQUIRED_RECORD_FIELDS if f not in item]
                            if missing:
                                errors.append(f"record[{idx}] missing required fields: {missing}")
                                continue
                            mig_id = item.get("migration_id")
                            if not isinstance(mig_id, str) or not mig_id.strip():
                                errors.append(f"record[{idx}] has invalid migration_id")
                            elif mig_id in seen_ids:
                                errors.append(f"duplicate migration_id: {mig_id}")
                            else:
                                seen_ids.add(mig_id)
                            status = item.get("status")
                            if status not in VALID_STATUSES:
                                errors.append(
                                    f"record[{idx}] ({mig_id}) has invalid status: {status!r}"
                                )
                            conf = item.get("confidence")
                            if (
                                isinstance(conf, bool)
                                or not isinstance(conf, (int, float))
                                or not (0.0 <= float(conf) <= 1.0)
                            ):
                                errors.append(
                                    f"record[{idx}] ({mig_id}) has invalid confidence: {conf!r}"
                                )
                            if item.get("schema_version") != REGISTRY_SCHEMA_VERSION:
                                errors.append(
                                    f"record[{idx}] ({mig_id}) schema_version mismatch: "
                                    f"{item.get('schema_version')!r}"
                                )
                elif payload is not None:
                    errors.append("migrations.json root must be a JSON object")

            if self.audit_path.exists():
                try:
                    raw_lines = self.audit_path.read_text(encoding="utf-8").splitlines()
                except OSError as exc:
                    errors.append(f"migrations.jsonl unreadable: {exc}")
                    raw_lines = []
                for line_no, line in enumerate(raw_lines, start=1):
                    if not line.strip():
                        continue
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError as exc:
                        errors.append(f"migrations.jsonl line {line_no} invalid JSON: {exc}")
                        continue
                    if not isinstance(event, dict):
                        errors.append(f"migrations.jsonl line {line_no} is not a JSON object")
                        continue
                    jsonl_event_count += 1

        return {
            "ok": len(errors) == 0,
            "store_dir": str(self.store_dir),
            "schema_version": schema_version,
            "record_count": record_count,
            "jsonl_event_count": jsonl_event_count,
            "errors": errors,
        }


def record_migration(
    app_id: str,
    app_version_or_hash: str,
    old_selector: str,
    new_selector: str,
    confidence: float,
    verified_jev_receipt_id: str,
    *,
    shadow_replay_passed: bool = False,
    status: str = "candidate",
    metadata: Mapping[str, Any] | None = None,
    migration_id: str | None = None,
    store_dir: Path | str = DEFAULT_STORE_DIR,
) -> SelectorMigrationRecord:
    """Record a migration in the registry at ``store_dir``."""
    return SelectorMigrationRegistry(store_dir=store_dir).record_migration(
        app_id=app_id,
        app_version_or_hash=app_version_or_hash,
        old_selector=old_selector,
        new_selector=new_selector,
        confidence=confidence,
        verified_jev_receipt_id=verified_jev_receipt_id,
        shadow_replay_passed=shadow_replay_passed,
        status=status,
        metadata=metadata,
        migration_id=migration_id,
    )


def get_migration(
    migration_id: str,
    *,
    store_dir: Path | str = DEFAULT_STORE_DIR,
) -> SelectorMigrationRecord:
    """Fetch a migration record by ``migration_id`` from ``store_dir``."""
    return SelectorMigrationRegistry(store_dir=store_dir).get_migration(migration_id)


def lookup_migration(
    app_id: str,
    app_version_or_hash: str,
    old_selector: str,
    *,
    statuses: Iterable[str] | None = None,
    store_dir: Path | str = DEFAULT_STORE_DIR,
) -> SelectorMigrationRecord | None:
    """Look up the most recent matching migration in ``store_dir``."""
    return SelectorMigrationRegistry(store_dir=store_dir).lookup_migration(
        app_id=app_id,
        app_version_or_hash=app_version_or_hash,
        old_selector=old_selector,
        statuses=statuses,
    )


def list_migrations(
    *,
    app_id: str | None = None,
    status: str | None = None,
    app_version_or_hash: str | None = None,
    store_dir: Path | str = DEFAULT_STORE_DIR,
) -> list[SelectorMigrationRecord]:
    """List migration records matching optional filters from ``store_dir``."""
    return SelectorMigrationRegistry(store_dir=store_dir).list_migrations(
        app_id=app_id,
        status=status,
        app_version_or_hash=app_version_or_hash,
    )


def update_migration(
    migration_id: str,
    *,
    store_dir: Path | str = DEFAULT_STORE_DIR,
    **updates: Any,
) -> SelectorMigrationRecord:
    """Update allowed fields on a migration record in ``store_dir``."""
    return SelectorMigrationRegistry(store_dir=store_dir).update_migration(
        migration_id, **updates
    )


def verify_store(
    *,
    store_dir: Path | str = DEFAULT_STORE_DIR,
) -> dict[str, Any]:
    """Verify the integrity of the registry store at ``store_dir``."""
    return SelectorMigrationRegistry(store_dir=store_dir).verify_store()


__all__ = [
    "DEFAULT_STORE_DIR",
    "REGISTRY_SCHEMA_VERSION",
    "REQUIRED_RECORD_FIELDS",
    "VALID_STATUSES",
    "MigrationNotFoundError",
    "MigrationStateError",
    "SelectorMigrationError",
    "SelectorMigrationRecord",
    "SelectorMigrationRegistry",
    "StoreIntegrityError",
    "atomic_write_bytes",
    "atomic_write_json",
    "get_migration",
    "list_migrations",
    "lookup_migration",
    "record_migration",
    "sha256_bytes",
    "update_migration",
    "utc_now_iso",
    "verify_store",
]
