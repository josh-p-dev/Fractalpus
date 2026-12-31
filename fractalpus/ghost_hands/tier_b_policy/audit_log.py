# cli-only-intentional: reason=Migrated during W1-2 Ghost Hands package consolidation; unified in Wave 2 expiry=2027-06-30
"""Append-only SHA-256 hash-chained JSONL audit log for Tier B policy receipts.

Pure Python 3.10+ standard library implementation.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import threading
from collections import Counter
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

if os.name == "nt":
    import msvcrt
else:
    import fcntl


_PATH_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: dict[Path, threading.Lock] = {}


def _get_path_lock(path: Path) -> threading.Lock:
    resolved = path.resolve()
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(resolved)
        if lock is None:
            lock = threading.Lock()
            _PATH_LOCKS[resolved] = lock
        return lock


class AuditLogError(RuntimeError):
    """Raised when the Tier B audit log is corrupt or cannot be parsed."""


DEFAULT_AUDIT_LOG_PATH = Path(".ops/captures/tier_b_policy_audit.jsonl")
GENESIS_PREV_HASH = "0" * 64


def canonical_json(obj: Any) -> str:
    """Return deterministic compact JSON for hashing."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _compute_entry_hash(entry_without_hash: Mapping[str, Any]) -> str:
    payload = canonical_json(entry_without_hash).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


class TierBAuditLog:
    """Thread-safe append-only SHA-256 hash-chained JSONL store for policy receipts."""

    def __init__(self, audit_path: str | Path | None = None) -> None:
        self._audit_path = Path(audit_path) if audit_path is not None else DEFAULT_AUDIT_LOG_PATH
        self._lock = _get_path_lock(self._audit_path)

    @contextlib.contextmanager
    def _acquire_lock(self) -> Iterator[None]:
        """Acquire both a shared per-path thread lock and a cross-OS process file lock."""
        with self._lock:
            self._audit_path.parent.mkdir(parents=True, exist_ok=True)
            lock_path = self._audit_path.with_suffix(self._audit_path.suffix + ".lock")
            with lock_path.open("a+b") as lock_fh:
                if os.name == "nt":
                    lock_fh.seek(0)
                    msvcrt.locking(lock_fh.fileno(), msvcrt.LK_LOCK, 1)
                else:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    if os.name == "nt":
                        lock_fh.seek(0)
                        msvcrt.locking(lock_fh.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)

    @property
    def audit_path(self) -> Path:
        """Return the filesystem path of the JSONL audit log."""
        return self._audit_path

    def _read_tail_locked(self) -> tuple[int, str]:
        if not self._audit_path.exists():
            return 0, GENESIS_PREV_HASH
        raw = self._audit_path.read_text(encoding="utf-8")
        lines = [line for line in raw.splitlines() if line.strip()]
        if not lines:
            return 0, GENESIS_PREV_HASH
        last_entry = self._parse_line(lines[-1], len(lines) - 1)
        next_index = int(last_entry["index"]) + 1
        prev_hash = str(last_entry["entry_hash"])
        return next_index, prev_hash

    @staticmethod
    def _parse_line(line: str, line_number: int) -> dict[str, Any]:
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            raise AuditLogError(f"Corrupt JSON at audit log line {line_number}: {exc}") from exc
        if not isinstance(obj, dict):
            raise AuditLogError(
                f"Expected JSON object at audit log line {line_number}, got {type(obj).__name__}"
            )
        return obj

    def append(self, receipt: Any) -> dict[str, Any]:
        """Append a receipt (object with ``to_dict()`` or mapping) to the hash-chained log."""
        if hasattr(receipt, "to_dict") and callable(receipt.to_dict):
            raw_dict = receipt.to_dict()
        elif isinstance(receipt, Mapping):
            raw_dict = dict(receipt)
        else:
            raise TypeError(
                f"receipt must be a Mapping or expose to_dict(), got {type(receipt).__name__}"
            )

        with self._acquire_lock():
            self._audit_path.parent.mkdir(parents=True, exist_ok=True)
            index, prev_hash = self._read_tail_locked()
            entry = dict(raw_dict)
            entry.pop("entry_hash", None)
            entry["index"] = index
            entry["prev_hash"] = prev_hash
            entry["entry_hash"] = _compute_entry_hash(entry)
            with self._audit_path.open("a", encoding="utf-8") as fh:
                fh.write(canonical_json(entry) + "\n")
                fh.flush()
            return entry

    def read_all(self) -> list[dict[str, Any]]:
        """Read and parse all entries from the audit log, returning ``[]`` if absent."""
        with self._acquire_lock():
            if not self._audit_path.exists():
                return []
            raw = self._audit_path.read_text(encoding="utf-8")
            entries: list[dict[str, Any]] = []
            for line_num, line in enumerate(raw.splitlines()):
                if not line.strip():
                    continue
                entries.append(self._parse_line(line, line_num))
            return entries

    def verify_chain(self) -> tuple[bool, list[str]]:
        """Verify sequential indices, ``prev_hash`` links, and SHA-256 ``entry_hash`` values."""
        with self._acquire_lock():
            if not self._audit_path.exists():
                return True, []
            raw = self._audit_path.read_text(encoding="utf-8")
            errors: list[str] = []
            expected_prev = GENESIS_PREV_HASH
            expected_index = 0
            for line_num, line in enumerate(raw.splitlines()):
                if not line.strip():
                    continue
                try:
                    entry = self._parse_line(line, line_num)
                except AuditLogError as exc:
                    errors.append(str(exc))
                    return False, errors

                actual_index = entry.get("index")
                if actual_index != expected_index:
                    errors.append(
                        f"Line {line_num}: expected index {expected_index}, got {actual_index!r}"
                    )

                actual_prev = entry.get("prev_hash")
                if actual_prev != expected_prev:
                    errors.append(
                        f"Line {line_num}: expected prev_hash {expected_prev}, got {actual_prev!r}"
                    )

                actual_hash = entry.get("entry_hash")
                entry_without_hash = {k: v for k, v in entry.items() if k != "entry_hash"}
                recomputed = _compute_entry_hash(entry_without_hash)
                if actual_hash != recomputed:
                    errors.append(
                        f"Line {line_num}: entry_hash mismatch (expected {recomputed}, got {actual_hash!r})"
                    )

                expected_prev = str(actual_hash)
                expected_index += 1

            return len(errors) == 0, errors

    def summary(self) -> dict[str, Any]:
        """Return aggregate statistics and chain integrity status for the audit log."""
        chain_ok, chain_errors = self.verify_chain()
        try:
            entries = self.read_all()
        except AuditLogError:
            entries = []

        by_decision: Counter[str] = Counter()
        by_channel: Counter[str] = Counter()
        by_action_class: Counter[str] = Counter()
        allowed_count = 0
        blocked_count = 0

        for entry in entries:
            if entry.get("allowed") is True:
                allowed_count += 1
            else:
                blocked_count += 1
            by_decision[str(entry.get("decision", "unknown"))] += 1
            by_channel[str(entry.get("channel", "unknown"))] += 1
            by_action_class[str(entry.get("action_class", "unknown"))] += 1

        head_hash = str(entries[-1].get("entry_hash", GENESIS_PREV_HASH)) if entries else GENESIS_PREV_HASH
        return {
            "audit_path": str(self._audit_path),
            "total_entries": len(entries),
            "allowed_count": allowed_count,
            "blocked_count": blocked_count,
            "by_decision": dict(by_decision),
            "by_channel": dict(by_channel),
            "by_action_class": dict(by_action_class),
            "chain_ok": chain_ok,
            "chain_errors": chain_errors,
            "head_hash": head_hash,
        }
