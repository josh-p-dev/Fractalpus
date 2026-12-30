"""Atomic file-backed resource leases & fencing-token broker (pure stdlib, Windows + POSIX)."""

from __future__ import annotations

import ctypes
import json
import os
import random
import re
import socket
import tempfile
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

if os.name == "nt":
    import msvcrt
else:
    import fcntl

_SAFE_RESOURCE_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_LEASE_SUFFIX = ".lease.json"
_BROKER_LOCK_NAME = ".broker.lock"
_FENCING_STATE_NAME = ".fencing_tokens.json"
_AUDIT_LOG_NAME = ".lease_audit.jsonl"
_STILL_ACTIVE = 259
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_ERROR_ACCESS_DENIED = 5
_ERROR_SHARING_VIOLATION = 32
_ERROR_LOCK_VIOLATION = 33
_LOCKFILE_FAIL_IMMEDIATELY = 0x00000001
_LOCKFILE_EXCLUSIVE_LOCK = 0x00000002
_CORRUPT_GRACE_SECONDS = 1.0
_LOCK_STALE_SECONDS = 30.0
_DEFAULT_LOCK_TIMEOUT = 10.0
_LOCK_RETRY_BASE = 0.005
_LOCK_RETRY_MAX = 0.05


class LeaseError(RuntimeError):
    """Base error for resource lease broker failures."""


class FencingTokenStoreError(LeaseError):
    """Raised when the fencing token watermark store is unreadable or corrupt."""


class InvalidResourceNameError(ValueError):
    """Raised when a lease resource name fails validation."""


class LeaseContentionError(LeaseError):
    """Raised when a lease cannot be acquired because another active owner holds it."""

    def __init__(self, message: str, *, resource: str = "", existing: ResourceLease | None = None) -> None:
        super().__init__(message)
        self.resource = resource
        self.existing = existing


class LeaseOwnershipError(PermissionError):
    """Raised when attempting to release or renew a lease owned by another PID or CID."""


class LeaseFencingError(LeaseOwnershipError):
    """Raised when a fencing token is missing, invalid, stale, or mismatched."""


def validate_resource_name(name: str) -> str:
    """Validate and return a canonical lowercase lease resource identifier.

    Allows ``^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`` and explicitly rejects empty or
    whitespace names, path traversal (``..``), path separators (``/``, ``\\``),
    and null bytes. Always returns the canonical lowercase slug so case-variant
    names (e.g. ``GPU`` and ``gpu``) share one lease file and fencing sequence.
    """
    if not isinstance(name, str) or not name:
        raise InvalidResourceNameError("Resource name must be a non-empty string.")
    if "\x00" in name:
        raise InvalidResourceNameError(f"Resource name contains null byte: {name!r}")
    if "/" in name or "\\" in name:
        raise InvalidResourceNameError(f"Resource name must not contain path separators: {name!r}")
    if ".." in name:
        raise InvalidResourceNameError(f"Resource name must not contain '..': {name!r}")
    if name != name.strip() or not _SAFE_RESOURCE_RE.fullmatch(name):
        raise InvalidResourceNameError(
            f"Invalid resource name {name!r}; expected ^[A-Za-z0-9][A-Za-z0-9._-]{{0,127}}$."
        )
    return name.lower()


canonicalize_resource_name = validate_resource_name


def _validate_fencing_token(token: Any) -> int:
    if isinstance(token, bool) or not isinstance(token, int) or token <= 0:
        raise LeaseFencingError(f"Invalid fencing token {token!r}; expected a positive integer.")
    return token


def _is_pid_alive_windows(pid: int) -> bool:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
    kernel32.GetExitCodeProcess.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int

    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        err = ctypes.get_last_error()
        return err == _ERROR_ACCESS_DENIED
    try:
        exit_code = ctypes.c_uint32(0)
        ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
        if not ok:
            err = ctypes.get_last_error()
            return err == _ERROR_ACCESS_DENIED
        return int(exit_code.value) == _STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _is_pid_alive_posix(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def is_pid_alive(pid: int) -> bool:
    """Return True if ``pid`` refers to a currently running process.

    Uses ``OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION)`` + ``GetExitCodeProcess``
    on Windows (never kills the process) and ``os.kill(pid, 0)`` on POSIX.
    """
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        return _is_pid_alive_windows(pid)
    return _is_pid_alive_posix(pid)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _format_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def _parse_timestamp(value: float | datetime | str) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    if isinstance(value, str):
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    raise TypeError(f"Unsupported timestamp value: {type(value).__name__}")


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    """Atomically write ``data`` to ``path`` using temp file + fsync + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = fh.name
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, str(path))
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except FileNotFoundError:
                pass


if os.name == "nt":

    class _OVERLAPPED(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_void_p),
            ("InternalHigh", ctypes.c_void_p),
            ("Offset", ctypes.c_uint32),
            ("OffsetHigh", ctypes.c_uint32),
            ("hEvent", ctypes.c_void_p),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.LockFileEx.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.POINTER(_OVERLAPPED),
    ]
    _kernel32.LockFileEx.restype = ctypes.c_int
    _kernel32.UnlockFileEx.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.POINTER(_OVERLAPPED),
    ]
    _kernel32.UnlockFileEx.restype = ctypes.c_int


def _try_lock_fd(fd: int) -> bool:
    """Attempt a non-blocking OS-held exclusive lock on ``fd``."""
    if os.name == "nt":
        handle = msvcrt.get_osfhandle(fd)
        overlapped = _OVERLAPPED()
        ok = _kernel32.LockFileEx(
            handle,
            _LOCKFILE_EXCLUSIVE_LOCK | _LOCKFILE_FAIL_IMMEDIATELY,
            0,
            1,
            0,
            ctypes.byref(overlapped),
        )
        if ok:
            return True
        err = ctypes.get_last_error()
        if err in (_ERROR_LOCK_VIOLATION, _ERROR_SHARING_VIOLATION, _ERROR_ACCESS_DENIED):
            return False
        raise ctypes.WinError(err)

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def _unlock_fd(fd: int) -> None:
    """Release an OS-held exclusive lock on ``fd``."""
    if os.name == "nt":
        handle = msvcrt.get_osfhandle(fd)
        overlapped = _OVERLAPPED()
        _kernel32.UnlockFileEx(handle, 0, 1, 0, ctypes.byref(overlapped))
        return
    fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def _broker_lock(lock_path: Path, timeout_seconds: float = _DEFAULT_LOCK_TIMEOUT) -> Iterator[None]:
    """Acquire an OS-held exclusive lock on a persistent broker lock file.

    Uses Win32 ``LockFileEx`` on Windows and ``fcntl.flock`` on POSIX. The lock
    file is persistent (never unlinked while contended) and automatically
    released by the OS kernel on exit or process crash, eliminating stale-lock
    unlink races and guaranteeing bounded contention timeouts on every retry path.
    """
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(0.0, float(timeout_seconds))
    fd: int | None = None

    while True:
        try:
            candidate_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        except OSError as exc:
            now = time.monotonic()
            if now >= deadline:
                raise LeaseContentionError(
                    f"Timed out waiting for lease broker lock after {timeout_seconds}s: {exc}"
                ) from exc
            remaining = deadline - now
            backoff = min(_LOCK_RETRY_MAX, _LOCK_RETRY_BASE + random.uniform(0.0, 0.015))
            time.sleep(min(backoff, remaining))
            continue

        try:
            locked = _try_lock_fd(candidate_fd)
        except OSError as exc:
            try:
                os.close(candidate_fd)
            except OSError:
                pass
            now = time.monotonic()
            if now >= deadline:
                raise LeaseContentionError(
                    f"Timed out waiting for lease broker lock after {timeout_seconds}s: {exc}"
                ) from exc
            remaining = deadline - now
            backoff = min(_LOCK_RETRY_MAX, _LOCK_RETRY_BASE + random.uniform(0.0, 0.015))
            time.sleep(min(backoff, remaining))
            continue
        except BaseException:
            try:
                os.close(candidate_fd)
            except OSError:
                pass
            raise

        if locked:
            fd = candidate_fd
            break

        try:
            os.close(candidate_fd)
        except OSError:
            pass

        now = time.monotonic()
        if now >= deadline:
            raise LeaseContentionError(
                f"Timed out waiting for lease broker lock after {timeout_seconds}s."
            )
        remaining = deadline - now
        backoff = min(_LOCK_RETRY_MAX, _LOCK_RETRY_BASE + random.uniform(0.0, 0.015))
        time.sleep(min(backoff, remaining))

    try:
        yield
    finally:
        if fd is not None:
            try:
                _unlock_fd(fd)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass


@dataclass
class ResourceLease:
    """Serializable representation of an atomic file-backed resource lease."""

    resource: str
    owner_pid: int
    owner_cid: str = ""
    acquired_at: str = ""
    expires_at: str = ""
    ttl_seconds: float = 300.0
    hostname: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    fencing_token: int = 0
    renewed_at: str = ""
    renew_count: int = 0
    owner_repo: str = ""
    expires_epoch_ns: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "resource": self.resource,
            "owner_pid": self.owner_pid,
            "owner_cid": self.owner_cid,
            "acquired_at": self.acquired_at,
            "expires_at": self.expires_at,
            "ttl_seconds": self.ttl_seconds,
            "hostname": self.hostname,
            "metadata": dict(self.metadata),
            "fencing_token": self.fencing_token,
            "renewed_at": self.renewed_at,
            "renew_count": self.renew_count,
            "owner_repo": self.owner_repo,
            "expires_epoch_ns": self.expires_epoch_ns,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ResourceLease:
        if not isinstance(data, dict):
            raise TypeError("Lease payload must be a JSON object.")
        raw_meta = data.get("metadata")
        metadata = dict(raw_meta) if isinstance(raw_meta, dict) else {}
        return cls(
            resource=validate_resource_name(str(data["resource"])),
            owner_pid=int(data["owner_pid"]),
            owner_cid=str(data.get("owner_cid", "")),
            acquired_at=str(data.get("acquired_at", "")),
            expires_at=str(data.get("expires_at", "")),
            ttl_seconds=float(data.get("ttl_seconds", 300.0)),
            hostname=str(data.get("hostname", "")),
            metadata=metadata,
            fencing_token=int(data.get("fencing_token", 0) or 0),
            renewed_at=str(data.get("renewed_at", "")),
            renew_count=int(data.get("renew_count", 0) or 0),
            owner_repo=str(data.get("owner_repo", "")),
            expires_epoch_ns=int(data.get("expires_epoch_ns", 0) or 0),
        )

    def is_expired(self, now: float | datetime | str | None = None) -> bool:
        if now is None and self.expires_epoch_ns > 0:
            return time.time_ns() >= self.expires_epoch_ns
        if not self.expires_at:
            return False
        now_ts = time.time() if now is None else _parse_timestamp(now)
        try:
            exp_ts = _parse_timestamp(self.expires_at)
        except (TypeError, ValueError):
            return True
        return now_ts >= exp_ts


def default_lease_dir() -> Path:
    """Return the default directory for storing resource lease files."""
    return Path.cwd() / ".ops" / "leases"


class ResourceLeaseManager:
    """Manages atomic, fencing-token-protected file-backed resource leases."""

    def __init__(self, lease_dir: Path | str | None = None) -> None:
        self.lease_dir = Path(lease_dir) if lease_dir is not None else default_lease_dir()

    def _lease_path(self, resource: str) -> Path:
        safe = validate_resource_name(resource)
        return self.lease_dir / f"{safe}{_LEASE_SUFFIX}"

    def _lock_path(self) -> Path:
        return self.lease_dir / _BROKER_LOCK_NAME

    def _fencing_state_path(self) -> Path:
        return self.lease_dir / _FENCING_STATE_NAME

    def _audit_log_path(self) -> Path:
        return self.lease_dir / _AUDIT_LOG_NAME

    def _load_fencing_tokens(self) -> dict[str, int]:
        path = self._fencing_state_path()
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        except OSError as exc:
            raise FencingTokenStoreError(
                f"Failed to read fencing token store {path}: {exc}"
            ) from exc
        try:
            data = json.loads(raw)
        except (ValueError, json.JSONDecodeError) as exc:
            raise FencingTokenStoreError(
                f"Corrupt fencing token store {path}: {exc}"
            ) from exc
        if not isinstance(data, dict):
            raise FencingTokenStoreError(
                f"Invalid fencing token store {path}: expected JSON object, got {type(data).__name__}."
            )
        out: dict[str, int] = {}
        for key, value in data.items():
            if not isinstance(key, str) or not key:
                raise FencingTokenStoreError(
                    f"Invalid resource key {key!r} in fencing token store {path}."
                )
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise FencingTokenStoreError(
                    f"Invalid fencing token value {value!r} for {key!r} in {path}; expected non-negative int."
                )
            canon = validate_resource_name(key)
            out[canon] = max(out.get(canon, 0), value)
        return out

    def _save_fencing_tokens(self, tokens: dict[str, int]) -> None:
        payload = (json.dumps(tokens, indent=2, sort_keys=True) + "\n").encode("utf-8")
        _atomic_write_bytes(self._fencing_state_path(), payload)

    def _allocate_fencing_token(self, resource: str, *, existing_token: int = 0) -> int:
        canon = validate_resource_name(resource)
        tokens = self._load_fencing_tokens()
        current = max(int(tokens.get(canon, 0) or 0), int(existing_token or 0))
        next_token = current + 1
        tokens[canon] = next_token
        self._save_fencing_tokens(tokens)
        return next_token

    def _append_audit(
        self,
        event: str,
        *,
        resource: str,
        owner_pid: int,
        owner_cid: str = "",
        owner_repo: str = "",
        fencing_token: int = 0,
        reason: str = "",
        detail: str = "",
    ) -> None:
        self.lease_dir.mkdir(parents=True, exist_ok=True)
        entry: dict[str, Any] = {
            "event": event,
            "timestamp": _format_iso(_utc_now()),
            "resource": resource,
            "owner_pid": int(owner_pid),
            "owner_cid": str(owner_cid),
            "owner_repo": str(owner_repo),
            "fencing_token": int(fencing_token),
        }
        if reason:
            entry["reason"] = reason
        if detail:
            entry["detail"] = detail
        line = (json.dumps(entry, sort_keys=True) + "\n").encode("utf-8")
        audit_path = self._audit_log_path()
        with open(audit_path, "ab") as fh:
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())

    def _read_lease(self, path: Path) -> ResourceLease | None:
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        if not raw.strip():
            raise ValueError("Empty lease file")
        data = json.loads(raw)
        return ResourceLease.from_dict(data)

    def _reclaim_reason(self, lease: ResourceLease, *, now: float | None = None) -> str | None:
        if lease.is_expired(now=now):
            return "expired"
        if lease.owner_pid <= 0:
            return None
        local_host = socket.gethostname()
        if (not lease.hostname or lease.hostname == local_host) and not is_pid_alive(lease.owner_pid):
            return "dead_owner"
        return None

    def _acquire_unlocked(
        self,
        safe_resource: str,
        *,
        ttl: float,
        pid: int,
        owner_cid: str,
        owner_repo: str,
        metadata: dict[str, Any] | None,
    ) -> ResourceLease:
        path = self._lease_path(safe_resource)
        existing_token = 0

        existing: ResourceLease | None = None
        if path.exists():
            try:
                existing = self._read_lease(path)
            except (TypeError, ValueError, KeyError, json.JSONDecodeError):
                try:
                    age = time.time() - path.stat().st_mtime
                except FileNotFoundError:
                    existing = None
                else:
                    if age >= _CORRUPT_GRACE_SECONDS:
                        try:
                            path.unlink()
                        except FileNotFoundError:
                            pass
                        existing = None
                    else:
                        raise LeaseContentionError(
                            f"Resource {safe_resource!r} is currently being initialized.",
                            resource=safe_resource,
                        )

            if existing is not None:
                existing_token = existing.fencing_token
                reason = self._reclaim_reason(existing)
                if reason is not None:
                    try:
                        path.unlink()
                    except FileNotFoundError:
                        pass
                    self._append_audit(
                        "reclaim",
                        resource=safe_resource,
                        owner_pid=existing.owner_pid,
                        owner_cid=existing.owner_cid,
                        owner_repo=existing.owner_repo,
                        fencing_token=existing.fencing_token,
                        reason=reason,
                    )
                else:
                    raise LeaseContentionError(
                        f"Resource {safe_resource!r} is leased by pid={existing.owner_pid}"
                        + (f" cid={existing.owner_cid!r}" if existing.owner_cid else "")
                        + f" until {existing.expires_at}.",
                        resource=safe_resource,
                        existing=existing,
                    )

        now_ns = time.time_ns()
        expires_epoch_ns = now_ns + int(ttl * 1_000_000_000)
        now_dt = datetime.fromtimestamp(now_ns / 1_000_000_000, tz=timezone.utc)
        expires_dt = datetime.fromtimestamp(expires_epoch_ns / 1_000_000_000, tz=timezone.utc)
        token = self._allocate_fencing_token(safe_resource, existing_token=existing_token)

        lease = ResourceLease(
            resource=safe_resource,
            owner_pid=pid,
            owner_cid=str(owner_cid),
            acquired_at=_format_iso(now_dt),
            expires_at=_format_iso(expires_dt),
            ttl_seconds=ttl,
            hostname=socket.gethostname(),
            metadata=dict(metadata) if metadata else {},
            fencing_token=token,
            owner_repo=str(owner_repo),
            expires_epoch_ns=expires_epoch_ns,
        )
        payload = (json.dumps(lease.to_dict(), indent=2, sort_keys=True) + "\n").encode("utf-8")
        _atomic_write_bytes(path, payload)
        try:
            self._append_audit(
                "acquire",
                resource=safe_resource,
                owner_pid=lease.owner_pid,
                owner_cid=lease.owner_cid,
                owner_repo=lease.owner_repo,
                fencing_token=lease.fencing_token,
            )
        except BaseException:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            raise
        return lease

    def _release_unlocked(
        self,
        safe_resource: str,
        *,
        owner_pid: int | None = None,
        owner_cid: str | None = None,
        fencing_token: int | None = None,
        force: bool = False,
    ) -> bool:
        path = self._lease_path(safe_resource)
        if not path.exists():
            return False

        existing: ResourceLease | None = None
        try:
            existing = self._read_lease(path)
        except FileNotFoundError:
            return False
        except (TypeError, ValueError, KeyError, json.JSONDecodeError) as exc:
            if not force:
                raise LeaseOwnershipError(
                    f"Cannot verify ownership of corrupt lease {safe_resource!r}; use force=True."
                ) from exc

        if not force:
            if existing is None:
                return False
            if fencing_token is None:
                raise LeaseFencingError(
                    f"fencing_token is required to release {safe_resource!r} unless force=True."
                )
            token = _validate_fencing_token(fencing_token)
            if existing.fencing_token != token:
                raise LeaseFencingError(
                    f"Stale fencing token {token} for {safe_resource!r}; "
                    f"active token is {existing.fencing_token}."
                )
            if owner_pid is not None:
                expected_pid = int(owner_pid)
                if existing.owner_pid != expected_pid:
                    raise LeaseOwnershipError(
                        f"Lease {safe_resource!r} is owned by pid={existing.owner_pid}, not pid={expected_pid}."
                    )
            elif owner_cid is None and existing.owner_pid > 0:
                expected_pid = os.getpid()
                if existing.owner_pid != expected_pid:
                    raise LeaseOwnershipError(
                        f"Lease {safe_resource!r} is owned by pid={existing.owner_pid}, not pid={expected_pid}."
                    )
            if owner_cid is not None and existing.owner_cid != owner_cid:
                raise LeaseOwnershipError(
                    f"Lease {safe_resource!r} is owned by cid={existing.owner_cid!r}, not cid={owner_cid!r}."
                )

        try:
            path.unlink()
        except FileNotFoundError:
            return False

        self._append_audit(
            "release",
            resource=safe_resource,
            owner_pid=existing.owner_pid if existing is not None else (os.getpid() if owner_pid is None else int(owner_pid)),
            owner_cid=existing.owner_cid if existing is not None else (owner_cid or ""),
            owner_repo=existing.owner_repo if existing is not None else "",
            fencing_token=existing.fencing_token if existing is not None else 0,
            reason="force" if force else "",
        )
        return True

    def acquire(
        self,
        resource: str,
        *,
        ttl_seconds: float = 300.0,
        owner_pid: int | None = None,
        owner_cid: str = "",
        owner_repo: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> ResourceLease:
        """Atomically acquire an exclusive lease for ``resource``.

        Reclaims an existing lease if it is expired or its owning PID on the
        same host is confirmed dead. Allocates a strictly monotonic fencing
        token and records an audit event.
        """
        safe_resource = validate_resource_name(resource)
        ttl = float(ttl_seconds)
        if ttl <= 0:
            raise ValueError(f"ttl_seconds must be positive, got {ttl_seconds!r}")
        pid = os.getpid() if owner_pid is None else int(owner_pid)

        with _broker_lock(self._lock_path()):
            return self._acquire_unlocked(
                safe_resource,
                ttl=ttl,
                pid=pid,
                owner_cid=owner_cid,
                owner_repo=owner_repo,
                metadata=metadata,
            )

    def acquire_many(
        self,
        resources: Iterable[str],
        *,
        ttl_seconds: float = 300.0,
        owner_pid: int | None = None,
        owner_cid: str = "",
        owner_repo: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> list[ResourceLease]:
        """Atomically acquire multiple leases in sorted order (all-or-nothing)."""
        ttl = float(ttl_seconds)
        if ttl <= 0:
            raise ValueError(f"ttl_seconds must be positive, got {ttl_seconds!r}")
        pid = os.getpid() if owner_pid is None else int(owner_pid)
        sorted_resources = sorted({validate_resource_name(r) for r in resources})
        if not sorted_resources:
            return []

        with _broker_lock(self._lock_path()):
            acquired: list[ResourceLease] = []
            for safe_resource in sorted_resources:
                try:
                    lease = self._acquire_unlocked(
                        safe_resource,
                        ttl=ttl,
                        pid=pid,
                        owner_cid=owner_cid,
                        owner_repo=owner_repo,
                        metadata=metadata,
                    )
                except BaseException as exc:
                    for prev in reversed(acquired):
                        try:
                            self._lease_path(prev.resource).unlink()
                        except FileNotFoundError:
                            pass
                    reason = "contention" if isinstance(exc, LeaseContentionError) else type(exc).__name__
                    for prev in reversed(acquired):
                        try:
                            self._append_audit(
                                "acquire_multi_rollback",
                                resource=prev.resource,
                                owner_pid=prev.owner_pid,
                                owner_cid=prev.owner_cid,
                                owner_repo=prev.owner_repo,
                                fencing_token=prev.fencing_token,
                                reason=reason,
                                detail=f"failed on {safe_resource}",
                            )
                        except OSError:
                            pass
                    raise
                acquired.append(lease)
            return acquired

    def renew(
        self,
        resource: str,
        *,
        fencing_token: int,
        ttl_seconds: float | None = None,
        owner_pid: int | None = None,
        owner_cid: str | None = None,
    ) -> ResourceLease:
        """Renew an active lease only if ``fencing_token`` and owner match."""
        safe_resource = validate_resource_name(resource)
        if ttl_seconds is not None:
            requested_ttl = float(ttl_seconds)
            if requested_ttl <= 0:
                raise ValueError(f"ttl_seconds must be positive, got {ttl_seconds!r}")
        else:
            requested_ttl = None

        path = self._lease_path(safe_resource)
        with _broker_lock(self._lock_path()):
            token = _validate_fencing_token(fencing_token)
            try:
                existing = self._read_lease(path)
            except (TypeError, ValueError, KeyError, json.JSONDecodeError) as exc:
                raise LeaseOwnershipError(
                    f"Cannot verify ownership of corrupt lease {safe_resource!r}."
                ) from exc

            if existing is None:
                raise LeaseOwnershipError(f"No active lease found for {safe_resource!r}.")

            reason = self._reclaim_reason(existing)
            if reason is not None:
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
                self._append_audit(
                    "reclaim",
                    resource=safe_resource,
                    owner_pid=existing.owner_pid,
                    owner_cid=existing.owner_cid,
                    owner_repo=existing.owner_repo,
                    fencing_token=existing.fencing_token,
                    reason=reason,
                )
                raise LeaseFencingError(
                    f"Lease {safe_resource!r} cannot be renewed because it is {reason}."
                )

            if existing.fencing_token != token:
                raise LeaseFencingError(
                    f"Stale fencing token {token} for {safe_resource!r}; "
                    f"active token is {existing.fencing_token}."
                )

            if owner_pid is not None and existing.owner_pid != int(owner_pid):
                raise LeaseOwnershipError(
                    f"Lease {safe_resource!r} is owned by pid={existing.owner_pid}, not pid={int(owner_pid)}."
                )
            if owner_cid is not None and existing.owner_cid != owner_cid:
                raise LeaseOwnershipError(
                    f"Lease {safe_resource!r} is owned by cid={existing.owner_cid!r}, not cid={owner_cid!r}."
                )
            if owner_pid is None and owner_cid is None and existing.owner_pid != os.getpid():
                raise LeaseOwnershipError(
                    f"Lease {safe_resource!r} is owned by pid={existing.owner_pid}, not pid={os.getpid()}."
                )

            effective_ttl = requested_ttl if requested_ttl is not None else existing.ttl_seconds
            now_ns = time.time_ns()
            expires_epoch_ns = now_ns + int(effective_ttl * 1_000_000_000)
            now_dt = datetime.fromtimestamp(now_ns / 1_000_000_000, tz=timezone.utc)
            expires_dt = datetime.fromtimestamp(expires_epoch_ns / 1_000_000_000, tz=timezone.utc)

            updated = ResourceLease(
                resource=existing.resource,
                owner_pid=existing.owner_pid,
                owner_cid=existing.owner_cid,
                acquired_at=existing.acquired_at,
                expires_at=_format_iso(expires_dt),
                ttl_seconds=effective_ttl,
                hostname=existing.hostname,
                metadata=dict(existing.metadata),
                fencing_token=existing.fencing_token,
                renewed_at=_format_iso(now_dt),
                renew_count=existing.renew_count + 1,
                owner_repo=existing.owner_repo,
                expires_epoch_ns=expires_epoch_ns,
            )
            payload = (json.dumps(updated.to_dict(), indent=2, sort_keys=True) + "\n").encode("utf-8")
            _atomic_write_bytes(path, payload)
            self._append_audit(
                "renew",
                resource=safe_resource,
                owner_pid=updated.owner_pid,
                owner_cid=updated.owner_cid,
                owner_repo=updated.owner_repo,
                fencing_token=updated.fencing_token,
                detail=f"renew_count={updated.renew_count}",
            )
            return updated

    def release(
        self,
        resource: str,
        *,
        owner_pid: int | None = None,
        owner_cid: str | None = None,
        fencing_token: int | None = None,
        force: bool = False,
    ) -> bool:
        """Release a held lease. Returns False if missing, raises on ownership/fencing mismatch."""
        safe_resource = validate_resource_name(resource)
        with _broker_lock(self._lock_path()):
            return self._release_unlocked(
                safe_resource,
                owner_pid=owner_pid,
                owner_cid=owner_cid,
                fencing_token=fencing_token,
                force=force,
            )

    def release_many(
        self,
        resources: Iterable[str],
        *,
        fencing_tokens: dict[str, int] | None = None,
        owner_pid: int | None = None,
        owner_cid: str | None = None,
        force: bool = False,
    ) -> dict[str, bool]:
        """Release unique validated resources in reverse sorted order."""
        sorted_rev = sorted({validate_resource_name(r) for r in resources}, reverse=True)
        if not sorted_rev:
            return {}

        canonical_tokens: dict[str, int] = {}
        if fencing_tokens is not None:
            for raw_key, raw_tok in fencing_tokens.items():
                key = validate_resource_name(raw_key)
                tok = _validate_fencing_token(raw_tok)
                if key in canonical_tokens and canonical_tokens[key] != tok:
                    raise LeaseFencingError(
                        f"Conflicting fencing tokens for resource {key!r}: "
                        f"{canonical_tokens[key]} vs {tok}."
                    )
                canonical_tokens[key] = tok

        if not force:
            missing = [res for res in sorted_rev if res not in canonical_tokens]
            if missing:
                raise LeaseFencingError(
                    f"fencing_tokens missing for release_many resources: {', '.join(sorted(missing))}"
                )

        results: dict[str, bool] = {}
        with _broker_lock(self._lock_path()):
            for safe_resource in sorted_rev:
                token = canonical_tokens.get(safe_resource)
                results[safe_resource] = self._release_unlocked(
                    safe_resource,
                    owner_pid=owner_pid,
                    owner_cid=owner_cid,
                    fencing_token=token,
                    force=force,
                )
        return results

    def verify(
        self,
        resource: str,
        fencing_token: int,
        *,
        owner_pid: int | None = None,
        owner_cid: str | None = None,
    ) -> dict[str, Any]:
        """Read-only verification of a lease fencing token and optional owner."""
        safe_resource = validate_resource_name(resource)
        current_token = int(self._load_fencing_tokens().get(safe_resource, 0) or 0)

        if isinstance(fencing_token, bool) or not isinstance(fencing_token, int) or fencing_token <= 0:
            return {
                "ok": False,
                "resource": safe_resource,
                "fencing_token": 0,
                "current_token": current_token,
                "status": "stale_token",
                "lease": None,
                "reason": f"Invalid fencing token {fencing_token!r}; expected positive integer.",
            }

        path = self._lease_path(safe_resource)
        try:
            existing = self._read_lease(path)
        except (TypeError, ValueError, KeyError, json.JSONDecodeError):
            existing = None

        if existing is None:
            return {
                "ok": False,
                "resource": safe_resource,
                "fencing_token": fencing_token,
                "current_token": current_token,
                "status": "not_held",
                "lease": None,
                "reason": f"No active lease found for {safe_resource!r}.",
            }

        current_token = max(current_token, existing.fencing_token)
        lease_dict = existing.to_dict()

        reason = self._reclaim_reason(existing)
        if reason == "expired":
            return {
                "ok": False,
                "resource": safe_resource,
                "fencing_token": fencing_token,
                "current_token": current_token,
                "status": "expired",
                "lease": lease_dict,
                "reason": f"Lease {safe_resource!r} expired at {existing.expires_at}.",
            }
        if reason == "dead_owner":
            return {
                "ok": False,
                "resource": safe_resource,
                "fencing_token": fencing_token,
                "current_token": current_token,
                "status": "dead_owner",
                "lease": lease_dict,
                "reason": f"Lease {safe_resource!r} owner pid={existing.owner_pid} is dead.",
            }

        if existing.fencing_token != fencing_token:
            return {
                "ok": False,
                "resource": safe_resource,
                "fencing_token": fencing_token,
                "current_token": current_token,
                "status": "stale_token",
                "lease": lease_dict,
                "reason": (
                    f"Fencing token {fencing_token} does not match active token {existing.fencing_token}."
                ),
            }

        if owner_pid is not None and existing.owner_pid != int(owner_pid):
            return {
                "ok": False,
                "resource": safe_resource,
                "fencing_token": fencing_token,
                "current_token": current_token,
                "status": "owner_mismatch",
                "lease": lease_dict,
                "reason": f"Lease is owned by pid={existing.owner_pid}, not pid={int(owner_pid)}.",
            }
        if owner_cid is not None and existing.owner_cid != owner_cid:
            return {
                "ok": False,
                "resource": safe_resource,
                "fencing_token": fencing_token,
                "current_token": current_token,
                "status": "owner_mismatch",
                "lease": lease_dict,
                "reason": f"Lease is owned by cid={existing.owner_cid!r}, not cid={owner_cid!r}.",
            }

        return {
            "ok": True,
            "resource": safe_resource,
            "fencing_token": fencing_token,
            "current_token": current_token,
            "status": "valid",
            "lease": lease_dict,
            "reason": "Lease and fencing token are valid.",
        }

    def list_leases(self) -> list[ResourceLease]:
        """List all readable lease records in ``lease_dir``."""
        if not self.lease_dir.is_dir():
            return []
        leases: list[ResourceLease] = []
        for path in sorted(self.lease_dir.glob(f"*{_LEASE_SUFFIX}")):
            try:
                lease = self._read_lease(path)
            except (FileNotFoundError, TypeError, ValueError, KeyError, json.JSONDecodeError, OSError):
                continue
            if lease is not None:
                leases.append(lease)
        return leases

    def reclaim(self, resource: str | None = None) -> list[dict[str, Any]]:
        """Reclaim expired or dead-owner leases and return receipt dicts."""
        receipts: list[dict[str, Any]] = []
        if resource is not None:
            safe_resource = validate_resource_name(resource)
            if not self.lease_dir.is_dir():
                return receipts
            paths = [self._lease_path(safe_resource)]
        elif self.lease_dir.is_dir():
            paths = sorted(self.lease_dir.glob(f"*{_LEASE_SUFFIX}"))
        else:
            return receipts

        with _broker_lock(self._lock_path()):
            now_ts = time.time()
            reclaimed_at = _format_iso(_utc_now())
            for path in paths:
                try:
                    lease = self._read_lease(path)
                except (FileNotFoundError, TypeError, ValueError, KeyError, json.JSONDecodeError, OSError):
                    continue
                if lease is None:
                    continue
                reason = self._reclaim_reason(lease, now=now_ts)
                if reason is None:
                    continue
                try:
                    path.unlink()
                except FileNotFoundError:
                    continue
                self._append_audit(
                    "reclaim",
                    resource=lease.resource,
                    owner_pid=lease.owner_pid,
                    owner_cid=lease.owner_cid,
                    owner_repo=lease.owner_repo,
                    fencing_token=lease.fencing_token,
                    reason=reason,
                )
                receipts.append(
                    {
                        "resource": lease.resource,
                        "reason": reason,
                        "owner_pid": lease.owner_pid,
                        "owner_cid": lease.owner_cid,
                        "fencing_token": lease.fencing_token,
                        "reclaimed_at": reclaimed_at,
                    }
                )
        return receipts

    def status(self, resource: str | None = None) -> dict[str, Any]:
        """Return broker status summary including active/stale leases and fencing watermarks."""
        safe_resource = validate_resource_name(resource) if resource is not None else None
        all_leases = self.list_leases()
        if safe_resource is not None:
            all_leases = [item for item in all_leases if item.resource == safe_resource]

        now_ts = time.time()
        active: list[dict[str, Any]] = []
        stale: list[dict[str, Any]] = []
        for item in all_leases:
            if self._reclaim_reason(item, now=now_ts) is not None:
                stale.append(item.to_dict())
            else:
                active.append(item.to_dict())

        tokens = self._load_fencing_tokens()
        if safe_resource is not None:
            tokens = {safe_resource: tokens[safe_resource]} if safe_resource in tokens else {}

        return {
            "ok": True,
            "lease_dir": str(self.lease_dir),
            "total_count": len(all_leases),
            "active_count": len(active),
            "stale_count": len(stale),
            "leases": active,
            "stale_leases": stale,
            "fencing_tokens": tokens,
        }

    def audit_entries(
        self,
        resource: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Read audit trail entries from ``.lease_audit.jsonl``."""
        safe_resource = validate_resource_name(resource) if resource is not None else None
        audit_path = self._audit_log_path()
        try:
            lines = audit_path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return []
        except OSError:
            return []

        entries: list[dict[str, Any]] = []
        for line in lines:
            text = line.strip()
            if not text:
                continue
            try:
                data = json.loads(text)
            except (ValueError, json.JSONDecodeError):
                continue
            if not isinstance(data, dict):
                continue
            if safe_resource is not None and str(data.get("resource", "")).lower() != safe_resource:
                continue
            entries.append(data)

        if limit is not None:
            if limit <= 0:
                return []
            return entries[-limit:]
        return entries

    @contextmanager
    def lease(self, resource: str, **kwargs: Any) -> Iterator[ResourceLease]:
        """Context manager that acquires ``resource`` on enter and releases on exit."""
        acquired = self.acquire(resource, **kwargs)
        try:
            yield acquired
        finally:
            try:
                self.release(
                    resource,
                    owner_pid=acquired.owner_pid,
                    owner_cid=acquired.owner_cid,
                    fencing_token=acquired.fencing_token,
                )
            except LeaseOwnershipError:
                pass

    @contextmanager
    def lease_many(self, resources: Iterable[str], **kwargs: Any) -> Iterator[list[ResourceLease]]:
        """Context manager that atomically acquires multiple leases and releases on exit."""
        acquired = self.acquire_many(resources, **kwargs)
        try:
            yield acquired
        finally:
            try:
                self.release_many(
                    [item.resource for item in acquired],
                    fencing_tokens={item.resource: item.fencing_token for item in acquired},
                    owner_pid=acquired[0].owner_pid if acquired else None,
                    owner_cid=acquired[0].owner_cid if acquired else None,
                )
            except LeaseOwnershipError:
                pass


def acquire_lease(
    resource: str,
    *,
    lease_dir: Path | str | None = None,
    ttl_seconds: float = 300.0,
    owner_pid: int | None = None,
    owner_cid: str = "",
    owner_repo: str = "",
    metadata: dict[str, Any] | None = None,
) -> ResourceLease:
    """Convenience wrapper around :meth:`ResourceLeaseManager.acquire`."""
    return ResourceLeaseManager(lease_dir).acquire(
        resource,
        ttl_seconds=ttl_seconds,
        owner_pid=owner_pid,
        owner_cid=owner_cid,
        owner_repo=owner_repo,
        metadata=metadata,
    )


def acquire_leases(
    resources: Iterable[str],
    *,
    lease_dir: Path | str | None = None,
    ttl_seconds: float = 300.0,
    owner_pid: int | None = None,
    owner_cid: str = "",
    owner_repo: str = "",
    metadata: dict[str, Any] | None = None,
) -> list[ResourceLease]:
    """Convenience wrapper around :meth:`ResourceLeaseManager.acquire_many`."""
    return ResourceLeaseManager(lease_dir).acquire_many(
        resources,
        ttl_seconds=ttl_seconds,
        owner_pid=owner_pid,
        owner_cid=owner_cid,
        owner_repo=owner_repo,
        metadata=metadata,
    )


def renew_lease(
    resource: str,
    *,
    fencing_token: int,
    lease_dir: Path | str | None = None,
    ttl_seconds: float | None = None,
    owner_pid: int | None = None,
    owner_cid: str | None = None,
) -> ResourceLease:
    """Convenience wrapper around :meth:`ResourceLeaseManager.renew`."""
    return ResourceLeaseManager(lease_dir).renew(
        resource,
        fencing_token=fencing_token,
        ttl_seconds=ttl_seconds,
        owner_pid=owner_pid,
        owner_cid=owner_cid,
    )


def release_lease(
    resource: str,
    *,
    lease_dir: Path | str | None = None,
    owner_pid: int | None = None,
    owner_cid: str | None = None,
    fencing_token: int | None = None,
    force: bool = False,
) -> bool:
    """Convenience wrapper around :meth:`ResourceLeaseManager.release`."""
    return ResourceLeaseManager(lease_dir).release(
        resource,
        owner_pid=owner_pid,
        owner_cid=owner_cid,
        fencing_token=fencing_token,
        force=force,
    )


def release_leases(
    resources: Iterable[str],
    *,
    lease_dir: Path | str | None = None,
    fencing_tokens: dict[str, int] | None = None,
    owner_pid: int | None = None,
    owner_cid: str | None = None,
    force: bool = False,
) -> dict[str, bool]:
    """Convenience wrapper around :meth:`ResourceLeaseManager.release_many`."""
    return ResourceLeaseManager(lease_dir).release_many(
        resources,
        fencing_tokens=fencing_tokens,
        owner_pid=owner_pid,
        owner_cid=owner_cid,
        force=force,
    )


def verify_lease(
    resource: str,
    fencing_token: int,
    *,
    lease_dir: Path | str | None = None,
    owner_pid: int | None = None,
    owner_cid: str | None = None,
) -> dict[str, Any]:
    """Convenience wrapper around :meth:`ResourceLeaseManager.verify`."""
    return ResourceLeaseManager(lease_dir).verify(
        resource,
        fencing_token,
        owner_pid=owner_pid,
        owner_cid=owner_cid,
    )


def list_leases(*, lease_dir: Path | str | None = None) -> list[ResourceLease]:
    """Convenience wrapper around :meth:`ResourceLeaseManager.list_leases`."""
    return ResourceLeaseManager(lease_dir).list_leases()


def reclaim_leases(
    resource: str | None = None,
    *,
    lease_dir: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Convenience wrapper around :meth:`ResourceLeaseManager.reclaim`."""
    return ResourceLeaseManager(lease_dir).reclaim(resource)


def lease_status(
    resource: str | None = None,
    *,
    lease_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Convenience wrapper around :meth:`ResourceLeaseManager.status`."""
    return ResourceLeaseManager(lease_dir).status(resource)


def lease_audit_entries(
    resource: str | None = None,
    *,
    lease_dir: Path | str | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Convenience wrapper around :meth:`ResourceLeaseManager.audit_entries`."""
    return ResourceLeaseManager(lease_dir).audit_entries(resource, limit=limit)


__all__ = [
    "FencingTokenStoreError",
    "InvalidResourceNameError",
    "LeaseContentionError",
    "LeaseError",
    "LeaseFencingError",
    "LeaseOwnershipError",
    "ResourceLease",
    "ResourceLeaseManager",
    "acquire_lease",
    "acquire_leases",
    "canonicalize_resource_name",
    "default_lease_dir",
    "is_pid_alive",
    "lease_audit_entries",
    "lease_status",
    "list_leases",
    "reclaim_leases",
    "release_lease",
    "release_leases",
    "renew_lease",
    "validate_resource_name",
    "verify_lease",
]
