"""Atomic file-backed resource leases (pure stdlib, Windows + POSIX)."""

from __future__ import annotations

import ctypes
import json
import os
import re
import socket
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_SAFE_RESOURCE_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_LEASE_SUFFIX = ".lease.json"
_STILL_ACTIVE = 259
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_ERROR_ACCESS_DENIED = 5
_CORRUPT_GRACE_SECONDS = 1.0
_MAX_ACQUIRE_ATTEMPTS = 5


class InvalidResourceNameError(ValueError):
    """Raised when a lease resource name fails validation."""


class LeaseContentionError(RuntimeError):
    """Raised when a lease cannot be acquired because another active owner holds it."""

    def __init__(self, message: str, *, resource: str = "", existing: ResourceLease | None = None) -> None:
        super().__init__(message)
        self.resource = resource
        self.existing = existing


class LeaseOwnershipError(PermissionError):
    """Raised when attempting to release a lease owned by another PID or CID."""


def validate_resource_name(name: str) -> str:
    """Validate and return a safe lease resource identifier.

    Allows ``^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`` and explicitly rejects empty or
    whitespace names, path traversal (``..``), path separators (``/``, ``\\``),
    and null bytes.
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
    return name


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
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ResourceLease:
        if not isinstance(data, dict):
            raise TypeError("Lease payload must be a JSON object.")
        raw_meta = data.get("metadata")
        metadata = dict(raw_meta) if isinstance(raw_meta, dict) else {}
        return cls(
            resource=str(data["resource"]),
            owner_pid=int(data["owner_pid"]),
            owner_cid=str(data.get("owner_cid", "")),
            acquired_at=str(data.get("acquired_at", "")),
            expires_at=str(data.get("expires_at", "")),
            ttl_seconds=float(data.get("ttl_seconds", 300.0)),
            hostname=str(data.get("hostname", "")),
            metadata=metadata,
        )

    def is_expired(self, now: float | datetime | str | None = None) -> bool:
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
    """Manages atomic file-backed exclusive resource leases in a directory."""

    def __init__(self, lease_dir: Path | str | None = None) -> None:
        self.lease_dir = Path(lease_dir) if lease_dir is not None else default_lease_dir()

    def _lease_path(self, resource: str) -> Path:
        safe = validate_resource_name(resource)
        return self.lease_dir / f"{safe}{_LEASE_SUFFIX}"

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
        local_host = socket.gethostname()
        if (not lease.hostname or lease.hostname == local_host) and not is_pid_alive(lease.owner_pid):
            return "dead_owner"
        return None

    def acquire(
        self,
        resource: str,
        *,
        ttl_seconds: float = 300.0,
        owner_pid: int | None = None,
        owner_cid: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> ResourceLease:
        """Atomically acquire an exclusive lease for ``resource``.

        Reclaims an existing lease if it is expired or its owning PID on the
        same host is confirmed dead. Raises :class:`LeaseContentionError` if
        another active owner holds the lease.
        """
        safe_resource = validate_resource_name(resource)
        ttl = float(ttl_seconds)
        if ttl <= 0:
            raise ValueError(f"ttl_seconds must be positive, got {ttl_seconds!r}")
        pid = os.getpid() if owner_pid is None else int(owner_pid)
        path = self._lease_path(safe_resource)
        self.lease_dir.mkdir(parents=True, exist_ok=True)

        last_existing: ResourceLease | None = None
        for _ in range(_MAX_ACQUIRE_ATTEMPTS):
            now_dt = _utc_now()
            acquired_ts = now_dt.timestamp()
            expires_dt = datetime.fromtimestamp(acquired_ts + ttl, tz=timezone.utc)
            lease = ResourceLease(
                resource=safe_resource,
                owner_pid=pid,
                owner_cid=str(owner_cid),
                acquired_at=_format_iso(now_dt),
                expires_at=_format_iso(expires_dt),
                ttl_seconds=ttl,
                hostname=socket.gethostname(),
                metadata=dict(metadata) if metadata else {},
            )
            payload = (json.dumps(lease.to_dict(), indent=2, sort_keys=True) + "\n").encode("utf-8")

            try:
                fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                try:
                    existing = self._read_lease(path)
                except (TypeError, ValueError, KeyError, json.JSONDecodeError, OSError):
                    try:
                        age = time.time() - path.stat().st_mtime
                    except FileNotFoundError:
                        continue
                    if age >= _CORRUPT_GRACE_SECONDS:
                        try:
                            path.unlink()
                        except FileNotFoundError:
                            pass
                        continue
                    raise LeaseContentionError(
                        f"Resource {safe_resource!r} is currently being initialized.",
                        resource=safe_resource,
                    )

                if existing is None:
                    continue
                last_existing = existing
                reason = self._reclaim_reason(existing)
                if reason is not None:
                    try:
                        path.unlink()
                    except FileNotFoundError:
                        pass
                    continue
                raise LeaseContentionError(
                    f"Resource {safe_resource!r} is leased by pid={existing.owner_pid}"
                    + (f" cid={existing.owner_cid!r}" if existing.owner_cid else "")
                    + f" until {existing.expires_at}.",
                    resource=safe_resource,
                    existing=existing,
                )

            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(payload)
                    fh.flush()
                    os.fsync(fh.fileno())
            except BaseException:
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
                raise
            return lease

        raise LeaseContentionError(
            f"Resource {safe_resource!r} remained contended after {_MAX_ACQUIRE_ATTEMPTS} attempts.",
            resource=safe_resource,
            existing=last_existing,
        )

    def release(
        self,
        resource: str,
        *,
        owner_pid: int | None = None,
        owner_cid: str | None = None,
        force: bool = False,
    ) -> bool:
        """Release a held lease. Returns False if missing, raises on ownership mismatch."""
        safe_resource = validate_resource_name(resource)
        path = self._lease_path(safe_resource)
        if not path.exists():
            return False

        if not force:
            try:
                existing = self._read_lease(path)
            except FileNotFoundError:
                return False
            except (TypeError, ValueError, KeyError, json.JSONDecodeError) as exc:
                raise LeaseOwnershipError(
                    f"Cannot verify ownership of corrupt lease {safe_resource!r}; use force=True."
                ) from exc

            if existing is None:
                return False
            expected_pid = os.getpid() if owner_pid is None else int(owner_pid)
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
        return True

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
            paths = [self._lease_path(resource)]
        elif self.lease_dir.is_dir():
            paths = sorted(self.lease_dir.glob(f"*{_LEASE_SUFFIX}"))
        else:
            return receipts

        now_ts = time.time()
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
            receipts.append(
                {
                    "resource": lease.resource,
                    "reason": reason,
                    "owner_pid": lease.owner_pid,
                    "owner_cid": lease.owner_cid,
                }
            )
        return receipts

    @contextmanager
    def lease(self, resource: str, **kwargs: Any) -> Iterator[ResourceLease]:
        """Context manager that acquires ``resource`` on enter and releases on exit."""
        acquired = self.acquire(resource, **kwargs)
        try:
            yield acquired
        finally:
            try:
                self.release(resource, owner_pid=acquired.owner_pid, owner_cid=acquired.owner_cid)
            except LeaseOwnershipError:
                pass


def acquire_lease(
    resource: str,
    *,
    lease_dir: Path | str | None = None,
    ttl_seconds: float = 300.0,
    owner_pid: int | None = None,
    owner_cid: str = "",
    metadata: dict[str, Any] | None = None,
) -> ResourceLease:
    """Convenience wrapper around :meth:`ResourceLeaseManager.acquire`."""
    return ResourceLeaseManager(lease_dir).acquire(
        resource,
        ttl_seconds=ttl_seconds,
        owner_pid=owner_pid,
        owner_cid=owner_cid,
        metadata=metadata,
    )


def release_lease(
    resource: str,
    *,
    lease_dir: Path | str | None = None,
    owner_pid: int | None = None,
    owner_cid: str | None = None,
    force: bool = False,
) -> bool:
    """Convenience wrapper around :meth:`ResourceLeaseManager.release`."""
    return ResourceLeaseManager(lease_dir).release(
        resource,
        owner_pid=owner_pid,
        owner_cid=owner_cid,
        force=force,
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


__all__ = [
    "InvalidResourceNameError",
    "LeaseContentionError",
    "LeaseOwnershipError",
    "ResourceLease",
    "ResourceLeaseManager",
    "acquire_lease",
    "default_lease_dir",
    "is_pid_alive",
    "list_leases",
    "reclaim_leases",
    "release_lease",
    "validate_resource_name",
]
