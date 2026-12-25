"""Durable state primitives for the Fractalpus merge train.

Pure Python 3.10+ standard library module providing:
- Atomic lease locks with PID liveness probing, TTL + grace stale takeover,
  heartbeat renewal, and safe owner-token release.
- Append-only fsynced WAL + atomic checkpointing + crash recovery.
- Full-tuple SHA-256 keyed persistent Astra/batch verdict cache.
- Fail-closed orphan ``_train_*`` worktree reconciliation.
- Frozen CLI helpers (``run_recover_cli``, ``run_lock_status_cli``).
"""

from __future__ import annotations

import argparse
import ctypes
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any, Iterator, Sequence
import uuid

LOCK_HELD_EXIT_CODE = 75
DEFAULT_LOCK_TTL_SECONDS = 180
DEFAULT_LOCK_GRACE_SECONDS = 30
DEFAULT_ASTRA_CACHE_TTL_SECONDS = 86400

_STILL_ACTIVE = 259
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_PROCESS_QUERY_INFORMATION = 0x0400
_ERROR_ACCESS_DENIED = 5
_ERROR_INVALID_PARAMETER = 87

_GIT_TIMEOUT_SECONDS = 30
_CACHE_FILENAME = "train_astra_cache.json"
_LOCKS_SUBDIR = "locks"
_TRAIN_RUNS_SUBDIR = "train_runs"
_WAL_FILENAME = "wal.jsonl"
_CHECKPOINT_FILENAME = "checkpoint.json"

FRICTION_FAMILIES_FILENAME = "friction_families.jsonl"
FRICTION_ALERTS_FILENAME = "friction_radar_alerts.jsonl"
FRICTION_RADAR_STATE_FILENAME = "friction_radar_state.json"
DEFAULT_FRICTION_ALERT_COOLDOWN_SECONDS = 300.0

_INACTIVE_HOLD_STATUSES = frozenset(
    {"released", "inactive", "cleared", "done", "completed", "idle"}
)
_TERMINAL_TRAIN_STATES = frozenset(
    {
        "",
        "IDLE",
        "DONE",
        "COMPLETED",
        "ROLLED_BACK",
        "RELEASED",
        "NONE",
        "INACTIVE",
        "FAILED",
    }
)


class TrainStateError(RuntimeError):
    """Base error for merge-train state operations."""


class TrainLockError(TrainStateError):
    """Raised on lock protocol errors (missing lock, token mismatch, corruption)."""


class TrainLockHeldError(TrainLockError):
    """Raised when attempting to acquire a lock held by an active owner."""

    exit_code: int = LOCK_HELD_EXIT_CODE

    def __init__(
        self,
        message: str,
        *,
        lock_path: str | Path | None = None,
        status: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.exit_code = LOCK_HELD_EXIT_CODE
        self.lock_path = str(lock_path) if lock_path is not None else None
        self.status = status


def _utc_now(now: float | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    return datetime.fromtimestamp(float(now), tz=timezone.utc)


def _format_utc(now: float | None = None) -> str:
    return _utc_now(now).isoformat().replace("+00:00", "Z")


def _parse_utc(value: Any) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _now_ts(now: float | None = None) -> float:
    return time.time() if now is None else float(now)


def _normalize_scope(scope: str | None) -> str:
    return (str(scope or "default").strip().lower()) or "default"


def _scope_hash(scope: str | None) -> str:
    normalized = _normalize_scope(scope)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def get_train_lock_path(ops_dir: str | Path, scope: str = "default") -> Path:
    """Return the canonical lock file path for ``scope`` inside ``ops_dir``."""
    return Path(ops_dir) / _LOCKS_SUBDIR / f"train_{_scope_hash(scope)}.lock"


def _atomic_write_bytes(target_path: Path, data: bytes) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target_path.parent),
        prefix=f".{target_path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        os.replace(str(tmp_path), str(target_path))
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _atomic_write_json(target_path: Path, payload: Any) -> None:
    encoded = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    _atomic_write_bytes(target_path, encoded)


def _read_json_file(path: Path) -> tuple[bool, Any]:
    """Return ``(ok, data)`` where ``ok`` is True only for valid JSON."""
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise
    except OSError:
        return False, None
    if not raw.strip():
        return False, None
    try:
        return True, json.loads(raw)
    except json.JSONDecodeError:
        return False, None


def is_pid_alive(pid: Any) -> bool:
    """Check whether a local PID is currently running.

    Uses Win32 ``OpenProcess`` + ``GetExitCodeProcess == STILL_ACTIVE (259)``
    on Windows (closing the handle unconditionally), and ``os.kill(pid, 0)``
    on POSIX.
    """
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False

    if sys.platform == "win32" or os.name == "nt":
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.DWORD),
        ]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            err = ctypes.get_last_error()
            if err == _ERROR_ACCESS_DENIED:
                return True
            if err == _ERROR_INVALID_PARAMETER:
                return False
            handle = kernel32.OpenProcess(_PROCESS_QUERY_INFORMATION, False, pid)
            if not handle:
                err2 = ctypes.get_last_error()
                return err2 == _ERROR_ACCESS_DENIED

        try:
            exit_code = wintypes.DWORD()
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            if not ok:
                return False
            return int(exit_code.value) == _STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def inspect_train_lock(
    ops_dir: str | Path,
    scope: str = "default",
    *,
    grace_seconds: float = DEFAULT_LOCK_GRACE_SECONDS,
    now: float | None = None,
    host: str | None = None,
) -> dict[str, Any]:
    """Return read-only lock status without modifying lock state."""
    normalized_scope = _normalize_scope(scope)
    lock_path = get_train_lock_path(ops_dir, normalized_scope)
    current_host = socket.gethostname() if host is None else host
    now_value = _now_ts(now)

    if not lock_path.exists():
        return {
            "held": False,
            "stale": False,
            "reason": "unlocked",
            "payload": None,
            "lock_path": str(lock_path),
            "pid_alive": None,
            "age_seconds": None,
            "scope": normalized_scope,
        }

    try:
        ok, payload = _read_json_file(lock_path)
    except FileNotFoundError:
        return {
            "held": False,
            "stale": False,
            "reason": "unlocked",
            "payload": None,
            "lock_path": str(lock_path),
            "pid_alive": None,
            "age_seconds": None,
            "scope": normalized_scope,
        }

    if not ok or not isinstance(payload, dict):
        try:
            mtime = lock_path.stat().st_mtime
            age_seconds = max(0.0, now_value - mtime)
        except OSError:
            age_seconds = float(grace_seconds)
        is_stale = age_seconds >= float(grace_seconds)
        return {
            "held": True,
            "stale": is_stale,
            "reason": "corrupt_expired" if is_stale else "corrupt_within_grace",
            "payload": None,
            "lock_path": str(lock_path),
            "pid_alive": None,
            "age_seconds": round(age_seconds, 3),
            "scope": normalized_scope,
        }

    payload_host = str(payload.get("host") or "")
    same_host = bool(payload_host) and payload_host.lower() == current_host.lower()
    raw_pid = payload.get("pid")
    pid_alive: bool | None = is_pid_alive(raw_pid) if same_host else None

    ts = _parse_utc(payload.get("heartbeat_utc")) or _parse_utc(
        payload.get("acquired_utc")
    )
    if ts is None:
        try:
            ts = lock_path.stat().st_mtime
        except OSError:
            ts = now_value
    age_seconds = max(0.0, now_value - ts)

    try:
        ttl_seconds = float(payload.get("ttl_seconds", DEFAULT_LOCK_TTL_SECONDS))
    except (TypeError, ValueError):
        ttl_seconds = float(DEFAULT_LOCK_TTL_SECONDS)

    if same_host and pid_alive is False:
        stale = True
        reason = "dead_pid"
    elif age_seconds > ttl_seconds + float(grace_seconds):
        stale = True
        reason = "ttl_expired" if same_host else "cross_host_expired"
    else:
        stale = False
        reason = "active" if same_host else "cross_host_active"

    return {
        "held": True,
        "stale": stale,
        "reason": reason,
        "payload": payload,
        "lock_path": str(lock_path),
        "pid_alive": pid_alive,
        "age_seconds": round(age_seconds, 3),
        "scope": normalized_scope,
    }


@dataclass
class TrainLockLease:
    """Handle for an acquired merge-train lease lock."""

    lock_path: Path
    owner_token: str
    run_id: str
    scope: str
    payload: dict[str, Any]
    pid: int
    host: str
    ttl_seconds: int
    grace_seconds: int

    def renew(
        self,
        *,
        ttl_seconds: int | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Renew this lease's heartbeat timestamp."""
        updated = renew_train_lock(
            self.lock_path,
            self.owner_token,
            ttl_seconds=ttl_seconds,
            now=now,
        )
        self.payload = updated
        if ttl_seconds is not None:
            self.ttl_seconds = int(ttl_seconds)
        return updated

    def release(self) -> bool:
        """Release this lease if still owned by ``owner_token``."""
        return release_train_lock(self.lock_path, self.owner_token)


def acquire_train_lock(
    ops_dir: str | Path,
    scope: str = "default",
    run_id: str | None = None,
    ttl_seconds: int = DEFAULT_LOCK_TTL_SECONDS,
    grace_seconds: int = DEFAULT_LOCK_GRACE_SECONDS,
    *,
    owner_token: str | None = None,
    pid: int | None = None,
    host: str | None = None,
    now: float | None = None,
    max_retries: int = 3,
) -> TrainLockLease:
    """Acquire an atomic lease lock using ``O_CREAT | O_EXCL | O_WRONLY``."""
    normalized_scope = _normalize_scope(scope)
    lock_path = get_train_lock_path(ops_dir, normalized_scope)
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    token = owner_token or uuid.uuid4().hex
    resolved_run_id = run_id or f"run-{uuid.uuid4().hex[:12]}"
    resolved_pid = os.getpid() if pid is None else int(pid)
    resolved_host = socket.gethostname() if host is None else host
    timestamp = _format_utc(now)

    payload: dict[str, Any] = {
        "pid": resolved_pid,
        "host": resolved_host,
        "owner_token": token,
        "run_id": resolved_run_id,
        "acquired_utc": timestamp,
        "heartbeat_utc": timestamp,
        "ttl_seconds": int(ttl_seconds),
        "scope": normalized_scope,
    }
    encoded = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")

    attempts = max(1, int(max_retries))
    for attempt in range(attempts):
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            status = inspect_train_lock(
                ops_dir,
                normalized_scope,
                grace_seconds=grace_seconds,
                now=now,
                host=resolved_host,
            )
            if not status["held"]:
                if attempt + 1 < attempts:
                    continue
                raise TrainLockHeldError(
                    f"Lock contention while acquiring {lock_path}",
                    lock_path=lock_path,
                    status=status,
                )
            if not status["stale"]:
                raise TrainLockHeldError(
                    f"Train lock held for scope '{normalized_scope}' "
                    f"(reason={status['reason']})",
                    lock_path=lock_path,
                    status=status,
                )
            _atomic_write_bytes(lock_path, encoded)
            ok, check = _read_json_file(lock_path)
            if ok and isinstance(check, dict) and check.get("owner_token") == token:
                return TrainLockLease(
                    lock_path=lock_path,
                    owner_token=token,
                    run_id=resolved_run_id,
                    scope=normalized_scope,
                    payload=payload,
                    pid=resolved_pid,
                    host=resolved_host,
                    ttl_seconds=int(ttl_seconds),
                    grace_seconds=int(grace_seconds),
                )
            if attempt + 1 < attempts:
                continue
            refreshed = inspect_train_lock(
                ops_dir,
                normalized_scope,
                grace_seconds=grace_seconds,
                now=now,
                host=resolved_host,
            )
            raise TrainLockHeldError(
                f"Lost stale lock takeover race for scope '{normalized_scope}'",
                lock_path=lock_path,
                status=refreshed,
            )

        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            try:
                lock_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

        return TrainLockLease(
            lock_path=lock_path,
            owner_token=token,
            run_id=resolved_run_id,
            scope=normalized_scope,
            payload=payload,
            pid=resolved_pid,
            host=resolved_host,
            ttl_seconds=int(ttl_seconds),
            grace_seconds=int(grace_seconds),
        )

    raise TrainLockHeldError(
        f"Failed to acquire train lock for scope '{normalized_scope}'",
        lock_path=lock_path,
    )


def renew_train_lock(
    lock_path: str | Path,
    owner_token: str,
    *,
    ttl_seconds: int | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Renew lock heartbeat after verifying ``owner_token`` matches."""
    path = Path(lock_path)
    try:
        ok, payload = _read_json_file(path)
    except FileNotFoundError as exc:
        raise TrainLockError(f"Lock file missing: {path}") from exc

    if not ok or not isinstance(payload, dict):
        raise TrainLockError(f"Lock file is corrupt: {path}")
    if payload.get("owner_token") != owner_token:
        raise TrainLockError(f"Lock owner_token mismatch for {path}")

    updated = dict(payload)
    updated["heartbeat_utc"] = _format_utc(now)
    if ttl_seconds is not None:
        updated["ttl_seconds"] = int(ttl_seconds)

    _atomic_write_json(path, updated)
    return updated


def release_train_lock(lock_path: str | Path, owner_token: str) -> bool:
    """Release lock file only if ``owner_token`` matches.

    Returns ``False`` as a safe no-op if the lock file is already gone.
    Raises ``TrainLockError`` if the lock exists with a different owner or is corrupt.
    """
    path = Path(lock_path)
    if not path.exists():
        return False

    try:
        ok, payload = _read_json_file(path)
    except FileNotFoundError:
        return False

    if not ok or not isinstance(payload, dict):
        raise TrainLockError(f"Cannot release corrupt lock file: {path}")
    if payload.get("owner_token") != owner_token:
        raise TrainLockError(f"Lock owner_token mismatch for {path}")

    try:
        path.unlink(missing_ok=True)
    except FileNotFoundError:
        return False
    return True


@contextmanager
def train_lock(
    ops_dir: str | Path,
    scope: str = "default",
    run_id: str | None = None,
    ttl_seconds: int = DEFAULT_LOCK_TTL_SECONDS,
    grace_seconds: int = DEFAULT_LOCK_GRACE_SECONDS,
    **kwargs: Any,
) -> Iterator[TrainLockLease]:
    """Context manager acquiring a train lock on enter and releasing on exit."""
    lease = acquire_train_lock(
        ops_dir,
        scope=scope,
        run_id=run_id,
        ttl_seconds=ttl_seconds,
        grace_seconds=grace_seconds,
        **kwargs,
    )
    try:
        yield lease
    finally:
        lease.release()


def _wal_path(run_dir: str | Path) -> Path:
    return Path(run_dir) / _WAL_FILENAME


def _checkpoint_path(run_dir: str | Path) -> Path:
    return Path(run_dir) / _CHECKPOINT_FILENAME


def _replay_wal_internal(
    run_dir: str | Path,
    since_seq: int = 0,
) -> tuple[list[dict[str, Any]], bool]:
    path = _wal_path(run_dir)
    if not path.exists():
        return [], False

    entries: list[dict[str, Any]] = []
    truncated = False
    raw_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    for line in raw_lines:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            item = json.loads(stripped)
        except json.JSONDecodeError:
            truncated = True
            continue
        if not isinstance(item, dict):
            truncated = True
            continue
        try:
            seq = int(item.get("seq", 0))
        except (TypeError, ValueError):
            seq = 0
        if seq > since_seq:
            entries.append(item)
    return entries, truncated


def append_wal_entry(
    run_dir: str | Path,
    entry: dict[str, Any],
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """Append a single JSONL record to ``wal.jsonl``, flushed and fsynced."""
    directory = Path(run_dir)
    directory.mkdir(parents=True, exist_ok=True)
    record = dict(entry)
    if "seq" not in record:
        existing, _ = _replay_wal_internal(directory, since_seq=0)
        max_seq = 0
        for item in existing:
            try:
                max_seq = max(max_seq, int(item.get("seq", 0)))
            except (TypeError, ValueError):
                continue
        record["seq"] = max_seq + 1
    record.setdefault("timestamp_utc", _format_utc(now))

    line = json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
    path = _wal_path(directory)
    with open(path, "a", encoding="utf-8", newline="\n") as handle:
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())
    return record


def write_checkpoint(
    run_dir: str | Path,
    state: dict[str, Any],
    *,
    now: float | None = None,
) -> Path:
    """Atomically write ``checkpoint.json`` inside ``run_dir``."""
    directory = Path(run_dir)
    directory.mkdir(parents=True, exist_ok=True)
    payload = dict(state)
    payload.setdefault("checkpoint_utc", _format_utc(now))
    path = _checkpoint_path(directory)
    _atomic_write_json(path, payload)
    return path


def load_latest_checkpoint(run_dir: str | Path) -> dict[str, Any] | None:
    """Load the latest valid ``checkpoint.json`` or return ``None``."""
    path = _checkpoint_path(run_dir)
    if not path.exists():
        return None
    try:
        ok, data = _read_json_file(path)
    except FileNotFoundError:
        return None
    if not ok or not isinstance(data, dict):
        return None
    return data


def replay_wal(run_dir: str | Path, since_seq: int = 0) -> list[dict[str, Any]]:
    """Replay WAL entries strictly after ``since_seq``, tolerating corrupt lines."""
    entries, _ = _replay_wal_internal(run_dir, since_seq=since_seq)
    return entries


def recover_run_state(run_dir: str | Path) -> dict[str, Any]:
    """Recover state from latest valid checkpoint plus trailing WAL entries."""
    directory = Path(run_dir)
    checkpoint = load_latest_checkpoint(directory)
    try:
        checkpoint_seq = int(checkpoint.get("seq", 0)) if checkpoint else 0
    except (TypeError, ValueError):
        checkpoint_seq = 0

    entries, wal_truncated = _replay_wal_internal(directory, since_seq=checkpoint_seq)
    state: dict[str, Any] = dict(checkpoint) if checkpoint else {}
    last_seq = checkpoint_seq

    for entry in entries:
        try:
            entry_seq = int(entry.get("seq", 0))
        except (TypeError, ValueError):
            entry_seq = last_seq
        if entry_seq > last_seq:
            last_seq = entry_seq
        if isinstance(entry.get("patch"), dict):
            state.update(entry["patch"])
        elif isinstance(entry.get("state"), dict):
            state.update(entry["state"])

    state["seq"] = last_seq

    return {
        "run_dir": str(directory),
        "checkpoint_found": checkpoint is not None,
        "checkpoint_seq": checkpoint_seq,
        "replayed_count": len(entries),
        "last_seq": last_seq,
        "wal_truncated": wal_truncated,
        "state": state,
        "entries": entries,
    }


def _normalize_astra_items(items: Sequence[tuple[str, str]]) -> list[list[str]]:
    normalized: list[list[str]] = []
    for raw in items:
        if not isinstance(raw, (tuple, list)) or len(raw) != 2:
            raise ValueError(
                "Astra cache items must be (branch, full_head_sha) 2-tuples"
            )
        branch, head_sha = raw[0], raw[1]
        if not isinstance(branch, str) or not branch.strip():
            raise ValueError("Astra cache branch name must be a non-empty string")
        if not isinstance(head_sha, str) or not head_sha.strip():
            raise ValueError("Astra cache head SHA must be a non-empty string")
        normalized.append([branch.strip(), head_sha.strip()])
    if not normalized:
        raise ValueError("Astra cache key requires at least one (branch, sha) item")
    normalized.sort(key=lambda pair: (pair[0], pair[1]))
    return normalized


def make_astra_cache_key(items: Sequence[tuple[str, str]]) -> str:
    """Compute the canonical SHA-256 key for the full sorted ``(branch, sha)`` tuple."""
    normalized = _normalize_astra_items(items)
    canonical = json.dumps(normalized, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _astra_cache_path(ops_dir: str | Path) -> Path:
    return Path(ops_dir) / _CACHE_FILENAME


def _load_astra_cache(ops_dir: str | Path) -> dict[str, Any]:
    path = _astra_cache_path(ops_dir)
    if not path.exists():
        return {"version": 1, "entries": {}}
    try:
        ok, data = _read_json_file(path)
    except FileNotFoundError:
        return {"version": 1, "entries": {}}
    if not ok or not isinstance(data, dict) or not isinstance(data.get("entries"), dict):
        return {"version": 1, "entries": {}}
    return data


def get_astra_cache_entry(
    ops_dir: str | Path,
    items: Sequence[tuple[str, str]],
    *,
    ttl_seconds: int = DEFAULT_ASTRA_CACHE_TTL_SECONDS,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Look up an Astra cache entry strictly by exact full sorted tuple key."""
    normalized = _normalize_astra_items(items)
    key = make_astra_cache_key(normalized)  # type: ignore[arg-type]
    cache = _load_astra_cache(ops_dir)
    entry = cache["entries"].get(key)
    if not isinstance(entry, dict):
        return None
    if entry.get("canonical_items") != normalized:
        return None

    created_ts = _parse_utc(entry.get("created_utc"))
    if created_ts is None:
        return None
    age = max(0.0, _now_ts(now) - created_ts)
    if age > float(ttl_seconds):
        return None
    return dict(entry)


def put_astra_cache_entry(
    ops_dir: str | Path,
    items: Sequence[tuple[str, str]],
    verdict: Any,
    *,
    ttl_seconds: int = DEFAULT_ASTRA_CACHE_TTL_SECONDS,
    metadata: dict[str, Any] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Persist an Astra verdict atomically under its exact full sorted tuple key."""
    normalized = _normalize_astra_items(items)
    key = make_astra_cache_key(normalized)  # type: ignore[arg-type]
    cache = _load_astra_cache(ops_dir)
    entry: dict[str, Any] = {
        "key": key,
        "canonical_items": normalized,
        "verdict": verdict,
        "created_utc": _format_utc(now),
        "ttl_seconds": int(ttl_seconds),
        "metadata": dict(metadata) if metadata is not None else {},
    }
    cache["version"] = 1
    cache["entries"][key] = entry
    _atomic_write_json(_astra_cache_path(ops_dir), cache)
    return dict(entry)


def _run_git(
    args: Sequence[str],
    *,
    cwd: Path,
    timeout: int = _GIT_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _parse_worktree_porcelain(output: str) -> list[dict[str, str]]:
    worktrees: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in output.splitlines():
        if not line.strip():
            if current:
                worktrees.append(current)
                current = {}
            continue
        parts = line.split(" ", 1)
        key = parts[0]
        val = parts[1].strip() if len(parts) > 1 else ""
        current[key] = val
    if current:
        worktrees.append(current)
    return worktrees


def _resolve_norm(path: str | Path) -> str:
    try:
        return os.path.normcase(str(Path(path).resolve()))
    except OSError:
        return os.path.normcase(str(Path(path)))


def reconcile_orphans(
    repo_root: str | Path,
    ops_dir: str | Path | None = None,
    dry_run: bool = False,
    *,
    timeout: int = _GIT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Reconcile orphaned ``_train_*`` worktrees without ``--force`` or ``rmtree``.

    Delegates removal to ``fractalpus.worktree_ops.remove_worktree_safe`` when
    available; otherwise falls back to strict stdlib ``git worktree remove``
    only after verifying ``git status --porcelain`` is clean.
    """
    root = Path(repo_root).resolve()
    listing = _run_git(["worktree", "list", "--porcelain"], cwd=root, timeout=timeout)
    if listing.returncode != 0:
        return {
            "repo_root": str(root),
            "ops_dir": str(ops_dir) if ops_dir is not None else None,
            "dry_run": bool(dry_run),
            "scanned": 0,
            "removed": [],
            "skipped": [],
            "would_remove": [],
            "results": [],
            "errors": [listing.stderr.strip() or "git worktree list failed"],
        }

    entries = _parse_worktree_porcelain(listing.stdout)
    main_norm = _resolve_norm(root)
    if entries and "worktree" in entries[0]:
        first_norm = _resolve_norm(entries[0]["worktree"])
    else:
        first_norm = main_norm

    results: list[dict[str, Any]] = []
    removed: list[str] = []
    skipped: list[str] = []
    would_remove: list[str] = []
    errors: list[str] = []

    remove_fn = None
    try:
        from fractalpus.worktree_ops import remove_worktree_safe  # type: ignore[import-not-found]

        remove_fn = remove_worktree_safe
    except ImportError:
        remove_fn = None

    for entry in entries:
        wt_raw = entry.get("worktree", "")
        if not wt_raw:
            continue
        wt_path = Path(wt_raw)
        wt_norm = _resolve_norm(wt_path)
        if wt_norm == main_norm or wt_norm == first_norm:
            continue
        if "_train_" not in wt_path.name:
            continue

        if not wt_path.exists():
            item = {
                "path": str(wt_path),
                "status": "skipped_missing_path",
                "method": "none",
            }
            results.append(item)
            skipped.append(str(wt_path))
            continue

        status_proc = _run_git(
            ["-C", str(wt_path), "status", "--porcelain"],
            cwd=root,
            timeout=timeout,
        )
        if status_proc.returncode != 0:
            item = {
                "path": str(wt_path),
                "status": "skipped_status_error",
                "method": "none",
                "error": status_proc.stderr.strip(),
            }
            results.append(item)
            skipped.append(str(wt_path))
            errors.append(f"{wt_path}: {status_proc.stderr.strip()}")
            continue

        if status_proc.stdout.strip():
            item = {
                "path": str(wt_path),
                "status": "skipped_dirty_orphan",
                "method": "none",
            }
            results.append(item)
            skipped.append(str(wt_path))
            continue

        if dry_run:
            item = {
                "path": str(wt_path),
                "status": "would_remove",
                "method": "worktree_ops" if remove_fn is not None else "git_worktree_remove",
            }
            results.append(item)
            would_remove.append(str(wt_path))
            continue

        if remove_fn is not None:
            try:
                helper_result = remove_fn(wt_path)
            except Exception as exc:
                item = {
                    "path": str(wt_path),
                    "status": "skipped_remove_failed",
                    "method": "worktree_ops",
                    "error": str(exc),
                }
                results.append(item)
                skipped.append(str(wt_path))
                errors.append(f"{wt_path}: {exc}")
                continue
            item = {
                "path": str(wt_path),
                "status": "removed",
                "method": "worktree_ops",
                "helper_result": helper_result,
            }
            results.append(item)
            removed.append(str(wt_path))
            continue

        rm_proc = _run_git(
            ["worktree", "remove", str(wt_path)],
            cwd=root,
            timeout=timeout,
        )
        if rm_proc.returncode == 0:
            item = {
                "path": str(wt_path),
                "status": "removed",
                "method": "git_worktree_remove",
            }
            results.append(item)
            removed.append(str(wt_path))
        else:
            err_msg = rm_proc.stderr.strip() or "git worktree remove failed"
            item = {
                "path": str(wt_path),
                "status": "skipped_remove_failed",
                "method": "git_worktree_remove",
                "error": err_msg,
            }
            results.append(item)
            skipped.append(str(wt_path))
            errors.append(f"{wt_path}: {err_msg}")

    return {
        "repo_root": str(root),
        "ops_dir": str(ops_dir) if ops_dir is not None else None,
        "dry_run": bool(dry_run),
        "scanned": len(results),
        "removed": removed,
        "skipped": skipped,
        "would_remove": would_remove,
        "results": results,
        "errors": errors,
    }


def run_recover_cli(argv: list[str] | None = None) -> int:
    """CLI entry helper for crash recovery and orphan worktree reconciliation."""
    parser = argparse.ArgumentParser(
        prog="merge-train-recover",
        description="Recover merge-train run state and reconcile orphaned worktrees.",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    parser.add_argument(
        "--ops-dir",
        default=".ops",
        help="Path to the .ops state directory.",
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Path to the git repository root.",
    )
    parser.add_argument(
        "--run-id",
        default=None,
        help="Optional train run ID to recover from WAL + checkpoint.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report orphan reconciliation actions without removing worktrees.",
    )
    args = parser.parse_args(argv)

    ops_dir = Path(args.ops_dir)
    payload: dict[str, Any] = {
        "ops_dir": str(ops_dir),
        "repo_root": str(Path(args.repo_root).resolve()),
        "dry_run": bool(args.dry_run),
    }

    if args.run_id:
        run_dir = ops_dir / _TRAIN_RUNS_SUBDIR / args.run_id
        payload["recovery"] = recover_run_state(run_dir)
    else:
        payload["recovery"] = None

    orphans = reconcile_orphans(
        args.repo_root,
        ops_dir=ops_dir,
        dry_run=bool(args.dry_run),
    )
    payload["orphans"] = orphans

    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(
            f"reconcile scanned={orphans['scanned']} "
            f"removed={len(orphans['removed'])} "
            f"would_remove={len(orphans['would_remove'])} "
            f"skipped={len(orphans['skipped'])}"
        )
        if payload["recovery"] is not None:
            rec = payload["recovery"]
            print(
                f"recover run_id={args.run_id} last_seq={rec['last_seq']} "
                f"replayed={rec['replayed_count']} truncated={rec['wal_truncated']}"
            )
    return 0


def run_lock_status_cli(argv: list[str] | None = None) -> int:
    """CLI entry helper for read-only train lock status inspection."""
    parser = argparse.ArgumentParser(
        prog="merge-train-lock-status",
        description="Inspect merge-train lease lock status (read-only).",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    parser.add_argument(
        "--ops-dir",
        default=".ops",
        help="Path to the .ops state directory.",
    )
    parser.add_argument(
        "--scope",
        default="default",
        help="Normalized lock scope name.",
    )
    args = parser.parse_args(argv)

    status = inspect_train_lock(args.ops_dir, scope=args.scope)
    if args.json:
        print(json.dumps(status, indent=2, sort_keys=True))
    else:
        print(
            f"lock scope={status['scope']} held={status['held']} "
            f"stale={status['stale']} reason={status['reason']}"
        )
    return 0


def _is_explicitly_inactive_hold(data: dict[str, Any]) -> bool:
    if data.get("active") is False or data.get("held") is False:
        return True
    status = str(data.get("status") or "").strip().lower()
    return status in _INACTIVE_HOLD_STATUSES


def detect_merge_starvation_blocker(
    ops_dir: str | Path,
    *,
    scope: str = "default",
    now: float | None = None,
) -> dict[str, Any]:
    """Classify why a merge-train or release queue appears starved."""
    ops_path = Path(ops_dir)
    lock_status = inspect_train_lock(ops_path, scope=scope, now=now)

    for hold_name in ("release_hold", "release_hold.json"):
        hold_path = ops_path / hold_name
        if not hold_path.is_file():
            continue
        try:
            ok, data = _read_json_file(hold_path)
        except FileNotFoundError:
            continue
        if ok and isinstance(data, dict) and _is_explicitly_inactive_hold(data):
            continue
        status_note = ""
        if ok and isinstance(data, dict):
            raw_status = data.get("status")
            if raw_status:
                status_note = f" (status={raw_status})"
        return {
            "blocker_type": "release_hold",
            "detail": f"Active release hold detected via {hold_name}{status_note}",
            "lock_status": lock_status,
            "release_hold": True,
        }

    train_state_path = ops_path / "release_train_state.json"
    if train_state_path.is_file():
        try:
            ok, data = _read_json_file(train_state_path)
        except FileNotFoundError:
            ok, data = False, None
        if ok and isinstance(data, dict):
            active_flags = [
                flag
                for flag in ("release_hold", "hold", "in_progress")
                if data.get(flag)
            ]
            raw_state = str(data.get("state") or data.get("status") or "").strip()
            state_upper = raw_state.upper()
            in_progress_state = bool(state_upper) and state_upper not in _TERMINAL_TRAIN_STATES
            if active_flags or in_progress_state:
                reasons: list[str] = []
                if active_flags:
                    reasons.append(",".join(f"{flag}=true" for flag in active_flags))
                if in_progress_state:
                    reasons.append(f"state={raw_state}")
                return {
                    "blocker_type": "release_hold",
                    "detail": (
                        "Active release hold/in-progress train detected via "
                        f"release_train_state.json ({', '.join(reasons)})"
                    ),
                    "lock_status": lock_status,
                    "release_hold": True,
                }

    if lock_status["held"] and not lock_status["stale"]:
        payload = lock_status.get("payload") or {}
        run_id = payload.get("run_id")
        pid = payload.get("pid")
        age_seconds = lock_status.get("age_seconds")
        return {
            "blocker_type": "train_lock_held",
            "detail": (
                f"Merge-train lock held by run_id={run_id} "
                f"pid={pid} age_seconds={age_seconds}"
            ),
            "run_id": run_id,
            "pid": pid,
            "age_seconds": age_seconds,
            "lock_status": lock_status,
            "release_hold": False,
        }

    if lock_status["held"] and lock_status["stale"]:
        reason = lock_status.get("reason")
        age_seconds = lock_status.get("age_seconds")
        return {
            "blocker_type": "train_lock_stale",
            "detail": (
                f"Stale merge-train lock (reason={reason}, age_seconds={age_seconds}); "
                "run `fractalpus train recover`"
            ),
            "reason": reason,
            "age_seconds": age_seconds,
            "recommended_command": "fractalpus train recover",
            "lock_status": lock_status,
            "release_hold": False,
        }

    return {
        "blocker_type": "idle_train",
        "detail": (
            "No active merge-train lock or release hold; "
            "standing merge-train appears idle"
        ),
        "lock_status": lock_status,
        "release_hold": False,
    }


def _friction_radar_state_path(ops_dir: str | Path) -> Path:
    return Path(ops_dir) / FRICTION_RADAR_STATE_FILENAME


def _load_friction_radar_state(ops_dir: str | Path) -> dict[str, Any]:
    path = _friction_radar_state_path(ops_dir)
    if not path.exists():
        return {"schema_version": "1.0", "emitted": {}}
    try:
        ok, data = _read_json_file(path)
    except FileNotFoundError:
        return {"schema_version": "1.0", "emitted": {}}
    if (
        not ok
        or not isinstance(data, dict)
        or not isinstance(data.get("emitted"), dict)
    ):
        return {"schema_version": "1.0", "emitted": {}}
    return data


def should_emit_friction_alert(
    ops_dir: str | Path,
    dedup_key: str,
    *,
    cooldown_seconds: float = DEFAULT_FRICTION_ALERT_COOLDOWN_SECONDS,
    now: float | None = None,
) -> bool:
    """Return True if ``dedup_key`` may emit a friction alert now."""
    cooldown = float(cooldown_seconds)
    if cooldown <= 0:
        return True

    state = _load_friction_radar_state(ops_dir)
    entry = state["emitted"].get(dedup_key)
    if not isinstance(entry, dict):
        return True

    raw_ts = entry.get("last_emitted_ts")
    last_ts: float | None = None
    if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool):
        candidate = float(raw_ts)
        if candidate == candidate and candidate not in (float("inf"), float("-inf")):
            last_ts = candidate
    if last_ts is None:
        last_ts = _parse_utc(entry.get("last_emitted_utc"))
    if last_ts is None:
        return True

    return (_now_ts(now) - last_ts) >= cooldown


def mark_friction_alert_emitted(
    ops_dir: str | Path,
    dedup_key: str,
    *,
    metadata: dict[str, Any] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Atomically record emission metadata for ``dedup_key``."""
    now_ts = _now_ts(now)
    now_utc = _format_utc(now_ts)
    state = _load_friction_radar_state(ops_dir)

    prev = state["emitted"].get(dedup_key)
    prev_count = 0
    if isinstance(prev, dict):
        raw_count = prev.get("count", 0)
        if not isinstance(raw_count, bool):
            try:
                prev_count = int(raw_count)
            except (TypeError, ValueError):
                prev_count = 0

    entry: dict[str, Any] = {
        "dedup_key": dedup_key,
        "last_emitted_ts": now_ts,
        "last_emitted_utc": now_utc,
        "count": prev_count + 1,
        "metadata": dict(metadata) if metadata is not None else {},
    }
    state["schema_version"] = state.get("schema_version") or "1.0"
    state["updated_utc"] = now_utc
    state["emitted"][dedup_key] = entry
    _atomic_write_json(_friction_radar_state_path(ops_dir), state)
    return dict(entry)


def append_friction_alert(
    ops_dir: str | Path,
    alert: dict[str, Any],
    *,
    dedup_key: str | None = None,
    cooldown_seconds: float = DEFAULT_FRICTION_ALERT_COOLDOWN_SECONDS,
    now: float | None = None,
) -> dict[str, Any]:
    """Append a friction radar alert JSONL record with optional cooldown dedup."""
    if dedup_key and not should_emit_friction_alert(
        ops_dir,
        dedup_key,
        cooldown_seconds=cooldown_seconds,
        now=now,
    ):
        return {
            "written": False,
            "suppressed_by_cooldown": True,
            "dedup_key": dedup_key,
        }

    ops_path = Path(ops_dir)
    ops_path.mkdir(parents=True, exist_ok=True)

    record = dict(alert)
    record.setdefault("schema_version", "1.0")
    record.setdefault("emitted_utc", _format_utc(now))
    if dedup_key:
        record.setdefault("dedup_key", dedup_key)

    path = ops_path / FRICTION_ALERTS_FILENAME
    line = json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
    with open(path, "a", encoding="utf-8", newline="\n") as handle:
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())

    if dedup_key:
        mark_friction_alert_emitted(
            ops_path,
            dedup_key,
            metadata={
                "friction_class": record.get("friction_class"),
                "alert_id": record.get("alert_id"),
            },
            now=now,
        )

    result: dict[str, Any] = {
        "written": True,
        "suppressed_by_cooldown": False,
        "path": str(path),
        "alert": record,
    }
    if dedup_key:
        result["dedup_key"] = dedup_key
    return result
