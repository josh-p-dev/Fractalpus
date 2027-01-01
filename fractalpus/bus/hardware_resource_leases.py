"""Cross-process hardware and build resource leases with TTL and dead-PID auto-reap.

Pure Python 3.10+ stdlib plus ``fractalpus.fs_atomic``.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_file_lock, atomic_write_json

__all__ = [
    "HardwareResourceLeaseManager",
    "LeaseReceipt",
    "acquire_lease",
    "inspect_lease",
    "is_pid_alive",
    "reap_stale_leases",
    "release_lease",
    "renew_lease",
]

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259
_ERROR_ACCESS_DENIED = 5
_SLUG_RE = re.compile(r"[^a-zA-Z0-9._-]+")


def _utc_iso(epoch_s: float) -> str:
    return datetime.fromtimestamp(epoch_s, tz=timezone.utc).isoformat()


def _default_lease_dir() -> Path:
    return Path(os.environ.get("FRACTALPUS_OPS_DIR", ".ops")) / "leases"


def _resource_filename(resource: str) -> str:
    digest = hashlib.sha256(resource.encode("utf-8")).hexdigest()[:12]
    slug = _SLUG_RE.sub("_", resource.strip()).strip("._-") or "resource"
    return f"{slug[:48]}-{digest}.json"


def is_pid_alive(pid: int) -> bool:
    """Return True if ``pid`` refers to a currently running process."""
    try:
        pid_int = int(pid)
    except (TypeError, ValueError):
        return False
    if pid_int <= 0:
        return False

    if os.name == "nt":
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid_int)
        if not handle:
            return ctypes.get_last_error() == _ERROR_ACCESS_DENIED or kernel32.GetLastError() == _ERROR_ACCESS_DENIED
        try:
            exit_code = ctypes.c_ulong(0)
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            if not ok:
                return False
            return int(exit_code.value) == _STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)

    try:
        os.kill(pid_int, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


@dataclass(slots=True)
class LeaseReceipt:
    """Structured result of a hardware/build resource lease operation."""

    acquired: bool
    resource: str
    holder_pid: int | None
    holder_id: str | None
    lease_id: str | None
    acquired_utc: str | None
    expires_utc: str | None
    ttl_s: float | None
    wait_hint_s: float
    reaped_previous: bool = False
    reap_reason: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "acquired": self.acquired,
            "resource": self.resource,
            "holder_pid": self.holder_pid,
            "holder_id": self.holder_id,
            "lease_id": self.lease_id,
            "acquired_utc": self.acquired_utc,
            "expires_utc": self.expires_utc,
            "ttl_s": self.ttl_s,
            "wait_hint_s": self.wait_hint_s,
            "reaped_previous": self.reaped_previous,
            "reap_reason": self.reap_reason,
            "metadata": dict(self.metadata),
        }


class HardwareResourceLeaseManager:
    """File-backed exclusive lease manager with TTL and dead-PID auto-reap."""

    def __init__(
        self,
        lease_dir: Path | str | None = None,
        *,
        default_ttl_s: float = 60.0,
    ) -> None:
        self.lease_dir = Path(lease_dir) if lease_dir is not None else _default_lease_dir()
        self.default_ttl_s = max(0.001, float(default_ttl_s))

    def _lease_path(self, resource: str) -> Path:
        return self.lease_dir / _resource_filename(resource)

    def _lock_path(self, resource: str) -> Path:
        return self.lease_dir / f"{_resource_filename(resource)}.lock"

    @staticmethod
    def _read_record(path: Path) -> dict[str, Any] | None:
        try:
            if not path.is_file():
                return None
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            return data if isinstance(data, dict) else None
        except (OSError, ValueError, TypeError):
            return None

    @staticmethod
    def _classify_stale(record: dict[str, Any], now_epoch: float) -> str | None:
        expires_epoch = record.get("expires_epoch")
        try:
            if expires_epoch is None or float(expires_epoch) <= now_epoch:
                return "ttl_expired"
        except (TypeError, ValueError):
            return "ttl_expired"

        holder_pid = record.get("holder_pid")
        try:
            pid_int = int(holder_pid) if holder_pid is not None else 0
        except (TypeError, ValueError):
            pid_int = 0
        if not is_pid_alive(pid_int):
            return "dead_pid"
        return None

    @staticmethod
    def _matches_holder(
        record: dict[str, Any],
        *,
        lease_id: str | None = None,
        owner_id: str | None = None,
        pid: int | None = None,
    ) -> bool:
        if lease_id is not None and record.get("lease_id") != lease_id:
            return False
        if owner_id is not None and record.get("holder_id") != owner_id:
            return False
        if pid is not None and record.get("holder_pid") != int(pid):
            return False
        if lease_id is None and owner_id is None and pid is None:
            return record.get("holder_pid") == os.getpid()
        return True

    @staticmethod
    def _receipt_from_record(
        record: dict[str, Any],
        *,
        acquired: bool,
        now_epoch: float,
        reaped_previous: bool = False,
        reap_reason: str | None = None,
    ) -> LeaseReceipt:
        expires_epoch_raw = record.get("expires_epoch")
        try:
            expires_epoch = float(expires_epoch_raw) if expires_epoch_raw is not None else now_epoch
        except (TypeError, ValueError):
            expires_epoch = now_epoch
        wait_hint_s = 0.0 if acquired else max(0.0, expires_epoch - now_epoch)
        metadata = record.get("metadata")
        return LeaseReceipt(
            acquired=acquired,
            resource=str(record.get("resource", "")),
            holder_pid=int(record["holder_pid"]) if record.get("holder_pid") is not None else None,
            holder_id=str(record["holder_id"]) if record.get("holder_id") is not None else None,
            lease_id=str(record["lease_id"]) if record.get("lease_id") is not None else None,
            acquired_utc=str(record["acquired_utc"]) if record.get("acquired_utc") is not None else None,
            expires_utc=str(record["expires_utc"]) if record.get("expires_utc") is not None else None,
            ttl_s=float(record["ttl_s"]) if record.get("ttl_s") is not None else None,
            wait_hint_s=wait_hint_s,
            reaped_previous=reaped_previous,
            reap_reason=reap_reason,
            metadata=dict(metadata) if isinstance(metadata, dict) else {},
        )

    def acquire(
        self,
        resource: str,
        *,
        owner_id: str | None = None,
        pid: int | None = None,
        ttl_s: float | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> LeaseReceipt:
        """Attempt to acquire an exclusive lease for ``resource``."""
        if not resource or not str(resource).strip():
            raise ValueError("resource must be a non-empty string")
        self.lease_dir.mkdir(parents=True, exist_ok=True)
        lease_path = self._lease_path(resource)
        lock_path = self._lock_path(resource)
        effective_ttl = max(0.001, float(ttl_s if ttl_s is not None else self.default_ttl_s))
        effective_pid = int(pid) if pid is not None else os.getpid()
        effective_owner = owner_id if owner_id is not None else f"pid-{effective_pid}"

        with atomic_file_lock(lock_path):
            now_epoch = time.time()
            existing = self._read_record(lease_path)
            reaped_previous = False
            reap_reason: str | None = None

            if existing is not None:
                reap_reason = self._classify_stale(existing, now_epoch)
                if reap_reason is None:
                    return self._receipt_from_record(
                        existing,
                        acquired=False,
                        now_epoch=now_epoch,
                    )
                reaped_previous = True

            lease_id = uuid.uuid4().hex
            expires_epoch = now_epoch + effective_ttl
            record: dict[str, Any] = {
                "resource": resource,
                "holder_pid": effective_pid,
                "holder_id": effective_owner,
                "lease_id": lease_id,
                "acquired_utc": _utc_iso(now_epoch),
                "expires_utc": _utc_iso(expires_epoch),
                "acquired_epoch": now_epoch,
                "expires_epoch": expires_epoch,
                "ttl_s": effective_ttl,
                "metadata": dict(metadata) if metadata else {},
            }
            atomic_write_json(lease_path, record)
            return self._receipt_from_record(
                record,
                acquired=True,
                now_epoch=now_epoch,
                reaped_previous=reaped_previous,
                reap_reason=reap_reason,
            )

    def renew(
        self,
        resource: str,
        *,
        lease_id: str | None = None,
        owner_id: str | None = None,
        pid: int | None = None,
        ttl_s: float | None = None,
    ) -> LeaseReceipt:
        """Renew an active lease held by the caller."""
        self.lease_dir.mkdir(parents=True, exist_ok=True)
        lease_path = self._lease_path(resource)
        lock_path = self._lock_path(resource)
        effective_ttl = max(0.001, float(ttl_s if ttl_s is not None else self.default_ttl_s))

        with atomic_file_lock(lock_path):
            now_epoch = time.time()
            existing = self._read_record(lease_path)
            if existing is None:
                return LeaseReceipt(
                    acquired=False,
                    resource=resource,
                    holder_pid=None,
                    holder_id=None,
                    lease_id=None,
                    acquired_utc=None,
                    expires_utc=None,
                    ttl_s=None,
                    wait_hint_s=0.0,
                )

            stale_reason = self._classify_stale(existing, now_epoch)
            if stale_reason is not None:
                lease_path.unlink(missing_ok=True)
                return self._receipt_from_record(
                    existing,
                    acquired=False,
                    now_epoch=now_epoch,
                    reaped_previous=True,
                    reap_reason=stale_reason,
                )

            if not self._matches_holder(existing, lease_id=lease_id, owner_id=owner_id, pid=pid):
                return self._receipt_from_record(
                    existing,
                    acquired=False,
                    now_epoch=now_epoch,
                )

            expires_epoch = now_epoch + effective_ttl
            existing["expires_epoch"] = expires_epoch
            existing["expires_utc"] = _utc_iso(expires_epoch)
            existing["ttl_s"] = effective_ttl
            atomic_write_json(lease_path, existing)
            return self._receipt_from_record(
                existing,
                acquired=True,
                now_epoch=now_epoch,
            )

    def release(
        self,
        resource: str,
        *,
        lease_id: str | None = None,
        owner_id: str | None = None,
        pid: int | None = None,
    ) -> bool:
        """Release a lease if it exists and matches the caller."""
        lease_path = self._lease_path(resource)
        lock_path = self._lock_path(resource)
        if not lease_path.exists():
            return False

        with atomic_file_lock(lock_path):
            existing = self._read_record(lease_path)
            if existing is None:
                lease_path.unlink(missing_ok=True)
                return False
            if not self._matches_holder(existing, lease_id=lease_id, owner_id=owner_id, pid=pid):
                return False
            lease_path.unlink(missing_ok=True)
            return True

    def inspect(self, resource: str) -> LeaseReceipt | None:
        """Inspect the current lease state for ``resource`` without modifying it."""
        lease_path = self._lease_path(resource)
        record = self._read_record(lease_path)
        if record is None:
            return None
        now_epoch = time.time()
        stale_reason = self._classify_stale(record, now_epoch)
        return self._receipt_from_record(
            record,
            acquired=False,
            now_epoch=now_epoch,
            reaped_previous=False,
            reap_reason=stale_reason,
        )

    def reap_stale(self) -> list[str]:
        """Remove all expired or dead-PID lease files and return their resource names."""
        if not self.lease_dir.is_dir():
            return []
        reaped: list[str] = []
        for entry in sorted(self.lease_dir.glob("*.json")):
            lock_path = self.lease_dir / f"{entry.name}.lock"
            with atomic_file_lock(lock_path):
                record = self._read_record(entry)
                if record is None:
                    entry.unlink(missing_ok=True)
                    continue
                now_epoch = time.time()
                if self._classify_stale(record, now_epoch) is not None:
                    resource_name = str(record.get("resource", entry.stem))
                    entry.unlink(missing_ok=True)
                    reaped.append(resource_name)
        return reaped


def acquire_lease(
    resource: str,
    *,
    owner_id: str | None = None,
    pid: int | None = None,
    ttl_s: float | None = None,
    metadata: dict[str, Any] | None = None,
    lease_dir: Path | str | None = None,
) -> LeaseReceipt:
    return HardwareResourceLeaseManager(lease_dir=lease_dir).acquire(
        resource,
        owner_id=owner_id,
        pid=pid,
        ttl_s=ttl_s,
        metadata=metadata,
    )


def renew_lease(
    resource: str,
    *,
    lease_id: str | None = None,
    owner_id: str | None = None,
    pid: int | None = None,
    ttl_s: float | None = None,
    lease_dir: Path | str | None = None,
) -> LeaseReceipt:
    return HardwareResourceLeaseManager(lease_dir=lease_dir).renew(
        resource,
        lease_id=lease_id,
        owner_id=owner_id,
        pid=pid,
        ttl_s=ttl_s,
    )


def release_lease(
    resource: str,
    *,
    lease_id: str | None = None,
    owner_id: str | None = None,
    pid: int | None = None,
    lease_dir: Path | str | None = None,
) -> bool:
    return HardwareResourceLeaseManager(lease_dir=lease_dir).release(
        resource,
        lease_id=lease_id,
        owner_id=owner_id,
        pid=pid,
    )


def inspect_lease(
    resource: str,
    *,
    lease_dir: Path | str | None = None,
) -> LeaseReceipt | None:
    return HardwareResourceLeaseManager(lease_dir=lease_dir).inspect(resource)


def reap_stale_leases(*, lease_dir: Path | str | None = None) -> list[str]:
    return HardwareResourceLeaseManager(lease_dir=lease_dir).reap_stale()


def cmd_lease(args: Any) -> int:
    """CLI handler for ``bus lease <acquire|renew|release|inspect|reap>``."""
    action = args.lease_action
    lease_dir = getattr(args, "lease_dir", None)
    if action == "acquire":
        meta = json.loads(args.metadata) if getattr(args, "metadata", None) else None
        receipt = acquire_lease(
            args.resource,
            owner_id=getattr(args, "owner_id", None),
            pid=getattr(args, "pid", None),
            ttl_s=getattr(args, "ttl_s", None),
            metadata=meta,
            lease_dir=lease_dir,
        )
        print(json.dumps(receipt.to_dict()))
        return 0 if receipt.acquired else 1
    if action == "renew":
        receipt = renew_lease(
            args.resource,
            lease_id=getattr(args, "lease_id", None),
            owner_id=getattr(args, "owner_id", None),
            pid=getattr(args, "pid", None),
            ttl_s=getattr(args, "ttl_s", None),
            lease_dir=lease_dir,
        )
        print(json.dumps(receipt.to_dict()))
        return 0 if receipt.acquired else 1
    if action == "release":
        released = release_lease(
            args.resource,
            lease_id=getattr(args, "lease_id", None),
            owner_id=getattr(args, "owner_id", None),
            pid=getattr(args, "pid", None),
            lease_dir=lease_dir,
        )
        print(json.dumps({"released": released, "resource": args.resource}))
        return 0 if released else 1
    if action == "inspect":
        receipt = inspect_lease(args.resource, lease_dir=lease_dir)
        print(json.dumps(receipt.to_dict() if receipt is not None else None))
        return 0
    if action == "reap":
        reaped = reap_stale_leases(lease_dir=lease_dir)
        print(json.dumps({"reaped": reaped}))
        return 0
    raise ValueError(f"Unknown lease action: {action!r}")


def register_lease(subparsers: Any) -> None:
    """Register the ``hw-lease`` bus subcommand."""
    parser = subparsers.add_parser(
        "hw-lease",
        allow_abbrev=False,
        help="Manage cross-process hardware and build resource leases",
    )
    lease_sub = parser.add_subparsers(dest="lease_action", required=True)

    p_acq = lease_sub.add_parser("acquire", help="Acquire an exclusive resource lease")
    p_acq.add_argument("resource")
    p_acq.add_argument("--owner-id", dest="owner_id", default=None)
    p_acq.add_argument("--pid", type=int, default=None)
    p_acq.add_argument("--ttl-s", dest="ttl_s", type=float, default=None)
    p_acq.add_argument("--metadata", default=None, help="Inline JSON metadata object")
    p_acq.add_argument("--lease-dir", dest="lease_dir", default=None)
    p_acq.set_defaults(func=cmd_lease)

    p_ren = lease_sub.add_parser("renew", help="Renew an active resource lease")
    p_ren.add_argument("resource")
    p_ren.add_argument("--lease-id", dest="lease_id", default=None)
    p_ren.add_argument("--owner-id", dest="owner_id", default=None)
    p_ren.add_argument("--pid", type=int, default=None)
    p_ren.add_argument("--ttl-s", dest="ttl_s", type=float, default=None)
    p_ren.add_argument("--lease-dir", dest="lease_dir", default=None)
    p_ren.set_defaults(func=cmd_lease)

    p_rel = lease_sub.add_parser("release", help="Release a held resource lease")
    p_rel.add_argument("resource")
    p_rel.add_argument("--lease-id", dest="lease_id", default=None)
    p_rel.add_argument("--owner-id", dest="owner_id", default=None)
    p_rel.add_argument("--pid", type=int, default=None)
    p_rel.add_argument("--lease-dir", dest="lease_dir", default=None)
    p_rel.set_defaults(func=cmd_lease)

    p_ins = lease_sub.add_parser("inspect", help="Inspect current lease state")
    p_ins.add_argument("resource")
    p_ins.add_argument("--lease-dir", dest="lease_dir", default=None)
    p_ins.set_defaults(func=cmd_lease)

    p_reap = lease_sub.add_parser("reap", help="Reap expired or dead-PID leases")
    p_reap.add_argument("--lease-dir", dest="lease_dir", default=None)
    p_reap.set_defaults(func=cmd_lease)


from fractalpus.bus import BusCommandSpec

BUS_COMMAND_SPEC = BusCommandSpec(
    names=("hw-lease",),
    register=register_lease,
    help="Manage cross-process hardware and build resource leases",
)
