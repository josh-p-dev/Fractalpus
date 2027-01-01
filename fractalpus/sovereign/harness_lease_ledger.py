"""Crash-safe ephemeral harness lease ledger (pure Python 3.10+ stdlib).

Tracks ephemeral subscription-harness leases across S0 / S1 (Jev) / S2 (DeepSeek)
/ S2.5 (Harness) dispatches with atomic temp-file + ``os.replace`` persistence,
cross-platform PID liveness checks, stale lease reclamation, and honest
provenance receipts.

Concurrency is governed strictly by real OS RAM/CPU and upstream HTTP
429 / ``Retry-After`` backpressure signals — zero invented concurrency caps.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_LEDGER_REL_PATH = Path(".ops") / "sovereign" / "harness_lease_ledger.json"
VALID_TIERS: frozenset[str] = frozenset({"S0", "S1", "S2", "S2.5"})
VALID_STATUSES: frozenset[str] = frozenset({"active", "released", "reclaimed", "deferred"})


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validate_tier(tier: str) -> str:
    normalized = tier.strip().upper()
    if normalized not in VALID_TIERS:
        valid = ", ".join(sorted(VALID_TIERS))
        raise ValueError(f"Invalid tier {tier!r}; expected one of: {valid}")
    return normalized


def is_pid_alive(pid: int) -> bool:
    """Return True if ``pid`` refers to a currently running OS process."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if sys.platform == "win32":
        import ctypes

        process_query_limited_information = 0x1000
        still_active = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            if not ok:
                return False
            return exit_code.value == still_active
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


def _probe_cpu_load_avg() -> float | None:
    try:
        load1, _load5, _load15 = os.getloadavg()
        return float(load1)
    except (AttributeError, OSError):
        return None


def _probe_available_memory_mb() -> float | None:
    if sys.platform == "win32":
        try:
            import ctypes

            class _MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = _MemoryStatusEx()
            stat.dwLength = ctypes.sizeof(_MemoryStatusEx)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                return float(stat.ullAvailPhys) / (1024.0 * 1024.0)
        except Exception:  # noqa: BLE001
            return None
        return None
    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        try:
            for line in meminfo.read_text(encoding="utf-8").splitlines():
                if line.startswith("MemAvailable:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return float(parts[1]) / 1024.0
        except OSError:
            return None
    return None


@dataclass(frozen=True, slots=True)
class BackpressureSnapshot:
    """Real OS and upstream API backpressure snapshot (zero invented caps)."""

    memory_available_mb: float | None = None
    cpu_load_avg: float | None = None
    http_status: int | None = None
    retry_after_seconds: float | None = None
    deferred: bool = False
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "memory_available_mb": self.memory_available_mb,
            "cpu_load_avg": self.cpu_load_avg,
            "http_status": self.http_status,
            "retry_after_seconds": self.retry_after_seconds,
            "deferred": self.deferred,
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> BackpressureSnapshot:
        if not data:
            return cls()
        raw_mem = data.get("memory_available_mb")
        raw_cpu = data.get("cpu_load_avg")
        raw_status = data.get("http_status")
        raw_retry = data.get("retry_after_seconds")
        return cls(
            memory_available_mb=float(raw_mem) if raw_mem is not None else None,
            cpu_load_avg=float(raw_cpu) if raw_cpu is not None else None,
            http_status=int(raw_status) if raw_status is not None else None,
            retry_after_seconds=float(raw_retry) if raw_retry is not None else None,
            deferred=bool(data.get("deferred", False)),
            reason=str(data.get("reason", "")),
        )


def evaluate_backpressure(
    *,
    http_status: int | None = None,
    retry_after_seconds: float | None = None,
    memory_available_mb: float | None = None,
    cpu_load_avg: float | None = None,
    min_free_memory_mb: float | None = None,
    probe_os: bool = False,
) -> BackpressureSnapshot:
    """Evaluate real backpressure signals without inventing concurrency caps."""
    mem_mb = memory_available_mb
    cpu_avg = cpu_load_avg
    if probe_os:
        if mem_mb is None:
            mem_mb = _probe_available_memory_mb()
        if cpu_avg is None:
            cpu_avg = _probe_cpu_load_avg()

    if http_status == 429 or (retry_after_seconds is not None and retry_after_seconds > 0):
        return BackpressureSnapshot(
            memory_available_mb=mem_mb,
            cpu_load_avg=cpu_avg,
            http_status=http_status,
            retry_after_seconds=retry_after_seconds,
            deferred=True,
            reason="http_429_retry_after",
        )

    if (
        min_free_memory_mb is not None
        and mem_mb is not None
        and mem_mb < min_free_memory_mb
    ):
        return BackpressureSnapshot(
            memory_available_mb=mem_mb,
            cpu_load_avg=cpu_avg,
            http_status=http_status,
            retry_after_seconds=retry_after_seconds,
            deferred=True,
            reason="memory_pressure",
        )

    return BackpressureSnapshot(
        memory_available_mb=mem_mb,
        cpu_load_avg=cpu_avg,
        http_status=http_status,
        retry_after_seconds=retry_after_seconds,
        deferred=False,
        reason="ok",
    )


@dataclass(frozen=True, slots=True)
class HarnessLease:
    """Single ephemeral lease record stored in the crash-safe ledger."""

    lease_id: str
    tier: str
    harness_id: str
    pid: int
    status: str
    acquired_utc: str
    released_utc: str | None = None
    reclaimed_utc: str | None = None
    fallback_reason: str | None = None
    backpressure: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "lease_id": self.lease_id,
            "tier": self.tier,
            "harness_id": self.harness_id,
            "pid": self.pid,
            "status": self.status,
            "acquired_utc": self.acquired_utc,
            "released_utc": self.released_utc,
            "reclaimed_utc": self.reclaimed_utc,
            "fallback_reason": self.fallback_reason,
            "backpressure": dict(self.backpressure),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> HarnessLease:
        return cls(
            lease_id=str(data["lease_id"]),
            tier=_validate_tier(str(data["tier"])),
            harness_id=str(data["harness_id"]),
            pid=int(data["pid"]),
            status=str(data["status"]),
            acquired_utc=str(data["acquired_utc"]),
            released_utc=str(data["released_utc"]) if data.get("released_utc") else None,
            reclaimed_utc=str(data["reclaimed_utc"]) if data.get("reclaimed_utc") else None,
            fallback_reason=str(data["fallback_reason"]) if data.get("fallback_reason") else None,
            backpressure=dict(data.get("backpressure") or {}),
            metadata=dict(data.get("metadata") or {}),
        )


@dataclass(frozen=True, slots=True)
class LeaseProvenanceReceipt:
    """Honest provenance receipt emitted for a harness lease lifecycle."""

    schema_version: str
    tier: str
    harness_id: str
    lease_id: str
    pid: int
    status: str
    acquired_utc: str
    released_utc: str | None
    reclaimed_utc: str | None
    backpressure: dict[str, Any]
    fallback_reason: str | None
    emitted_utc: str
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "tier": self.tier,
            "harness_id": self.harness_id,
            "lease_id": self.lease_id,
            "pid": self.pid,
            "status": self.status,
            "acquired_utc": self.acquired_utc,
            "released_utc": self.released_utc,
            "reclaimed_utc": self.reclaimed_utc,
            "backpressure": dict(self.backpressure),
            "fallback_reason": self.fallback_reason,
            "emitted_utc": self.emitted_utc,
            "metadata": dict(self.metadata),
        }


class HarnessLeaseLedger:
    """Atomic JSON-backed lease ledger with PID liveness reclamation."""

    def __init__(
        self,
        ledger_path: Path | str,
        *,
        pid_alive_fn: Callable[[int], bool] | None = None,
    ) -> None:
        self.path = Path(ledger_path)
        self._pid_alive_fn = pid_alive_fn if pid_alive_fn is not None else is_pid_alive

    @classmethod
    def for_repo(
        cls,
        repo_root: Path | str,
        *,
        pid_alive_fn: Callable[[int], bool] | None = None,
    ) -> HarnessLeaseLedger:
        return cls(Path(repo_root) / DEFAULT_LEDGER_REL_PATH, pid_alive_fn=pid_alive_fn)

    def _load(self) -> dict[str, HarnessLease]:
        if not self.path.is_file():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        if not isinstance(raw, dict):
            return {}
        items = raw.get("leases")
        if not isinstance(items, Mapping):
            return {}
        leases: dict[str, HarnessLease] = {}
        for lease_id, entry in items.items():
            if isinstance(entry, Mapping):
                try:
                    lease = HarnessLease.from_dict(entry)
                except (KeyError, ValueError, TypeError):
                    continue
                leases[str(lease_id)] = lease
        return leases

    def _save_atomic(self, leases: Mapping[str, HarnessLease]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": "1.0",
            "updated_utc": _utc_now_iso(),
            "leases": {lid: lease.to_dict() for lid, lease in leases.items()},
        }
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(self.path.parent),
                prefix=".harness_lease_",
                suffix=".tmp",
                delete=False,
            ) as tmp:
                tmp_path = tmp.name
                json.dump(payload, tmp, indent=2, sort_keys=True)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp_path, self.path)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def reclaim_stale(self, *, now_utc: str | None = None) -> list[HarnessLease]:
        """Reclaim any active leases whose owning PID is no longer alive."""
        leases = self._load()
        reclaimed: list[HarnessLease] = []
        stamp = now_utc if now_utc is not None else _utc_now_iso()
        changed = False
        for lease_id, lease in list(leases.items()):
            if lease.status != "active":
                continue
            if not self._pid_alive_fn(lease.pid):
                updated = HarnessLease(
                    lease_id=lease.lease_id,
                    tier=lease.tier,
                    harness_id=lease.harness_id,
                    pid=lease.pid,
                    status="reclaimed",
                    acquired_utc=lease.acquired_utc,
                    released_utc=lease.released_utc,
                    reclaimed_utc=stamp,
                    fallback_reason=lease.fallback_reason or "stale_pid_reclaimed",
                    backpressure=dict(lease.backpressure),
                    metadata=dict(lease.metadata),
                )
                leases[lease_id] = updated
                reclaimed.append(updated)
                changed = True
        if changed:
            self._save_atomic(leases)
        return reclaimed

    def acquire(
        self,
        tier: str,
        harness_id: str,
        *,
        pid: int | None = None,
        backpressure: BackpressureSnapshot | None = None,
        fallback_reason: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        auto_reclaim: bool = True,
    ) -> HarnessLease:
        """Acquire a lease (or record a deferred lease under real backpressure)."""
        valid_tier = _validate_tier(tier)
        if not harness_id or not harness_id.strip():
            raise ValueError("harness_id must be a non-empty string")
        if auto_reclaim:
            self.reclaim_stale()
        leases = self._load()
        bp = backpressure if backpressure is not None else evaluate_backpressure()
        status = "deferred" if bp.deferred else "active"
        reason = fallback_reason
        if bp.deferred and not reason:
            reason = bp.reason or "backpressure_deferred"
        lease_id = f"lease-{uuid.uuid4().hex[:12]}"
        lease = HarnessLease(
            lease_id=lease_id,
            tier=valid_tier,
            harness_id=harness_id.strip(),
            pid=os.getpid() if pid is None else int(pid),
            status=status,
            acquired_utc=_utc_now_iso(),
            fallback_reason=reason,
            backpressure=bp.to_dict(),
            metadata=dict(metadata or {}),
        )
        leases[lease_id] = lease
        self._save_atomic(leases)
        return lease

    def release(
        self,
        lease_id: str,
        *,
        fallback_reason: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> HarnessLease:
        """Mark an existing lease as released and persist atomically."""
        leases = self._load()
        if lease_id not in leases:
            raise KeyError(f"Unknown lease_id: {lease_id!r}")
        current = leases[lease_id]
        merged_meta = dict(current.metadata)
        if metadata:
            merged_meta.update(metadata)
        updated = HarnessLease(
            lease_id=current.lease_id,
            tier=current.tier,
            harness_id=current.harness_id,
            pid=current.pid,
            status="released",
            acquired_utc=current.acquired_utc,
            released_utc=_utc_now_iso(),
            reclaimed_utc=current.reclaimed_utc,
            fallback_reason=(
                fallback_reason if fallback_reason is not None else current.fallback_reason
            ),
            backpressure=dict(current.backpressure),
            metadata=merged_meta,
        )
        leases[lease_id] = updated
        self._save_atomic(leases)
        return updated

    def get_lease(self, lease_id: str) -> HarnessLease | None:
        return self._load().get(lease_id)

    def list_leases(
        self,
        *,
        status: str | None = None,
        tier: str | None = None,
        harness_id: str | None = None,
    ) -> list[HarnessLease]:
        leases = list(self._load().values())
        if status is not None:
            leases = [entry for entry in leases if entry.status == status]
        if tier is not None:
            norm_tier = _validate_tier(tier)
            leases = [entry for entry in leases if entry.tier == norm_tier]
        if harness_id is not None:
            leases = [entry for entry in leases if entry.harness_id == harness_id]
        return leases

    def active_count(self) -> int:
        return sum(1 for entry in self._load().values() if entry.status == "active")

    def emit_receipt(self, lease_id: str) -> LeaseProvenanceReceipt:
        """Emit an honest provenance receipt for ``lease_id``."""
        lease = self.get_lease(lease_id)
        if lease is None:
            raise KeyError(f"Unknown lease_id: {lease_id!r}")
        return LeaseProvenanceReceipt(
            schema_version="1.0",
            tier=lease.tier,
            harness_id=lease.harness_id,
            lease_id=lease.lease_id,
            pid=lease.pid,
            status=lease.status,
            acquired_utc=lease.acquired_utc,
            released_utc=lease.released_utc,
            reclaimed_utc=lease.reclaimed_utc,
            backpressure=dict(lease.backpressure),
            fallback_reason=lease.fallback_reason,
            emitted_utc=_utc_now_iso(),
            metadata=dict(lease.metadata),
        )
