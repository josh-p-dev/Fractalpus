"""Live orphan desktop/audio/Chrome/lock seat lease reaper backed by ``lease_reap_s0``.

Pure-stdlib module that partitions seat leases via ``native_lease_reap_bridge.reap_leases``,
executes pluggable per-resource-kind reapers (or safe root-guarded lock unlinking),
records per-kind leak metrics, and fails closed per lease without aborting the sweep.
"""

from __future__ import annotations

import ctypes
import os
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.desktop_pool.native_lease_reap_bridge import reap_leases
from fractalpus.desktop_pool.seat_leak_detector import (
    SeatLeakReport,
    build_seat_health_report_from_leases,
)
from fractalpus.desktop_pool.session_checkpoint_ledger import SessionCheckpointLedger

MULTI_SEAT_LEASE_REAP_SCHEMA = "MultiSeatLeaseReapReportV1"

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259


@dataclass(frozen=True)
class SeatLeaseRecord:
    """Normalized record describing a desktop, audio, Chrome, or lock seat lease."""

    lease_id: str
    holder_cid: str
    pid: int
    expires_at_ms: int
    status: str
    resource_kind: str
    seat_id: str = ""
    lock_path: str = ""
    pid_alive: bool | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_bridge_dict(self, *, resolved_pid_alive: bool) -> dict[str, Any]:
        """Serialize into the payload expected by ``native_lease_reap_bridge.reap_leases``."""
        return {
            "lease_id": str(self.lease_id),
            "holder_cid": str(self.holder_cid),
            "pid": int(self.pid),
            "expires_at_ms": int(self.expires_at_ms),
            "status": str(self.status),
            "pid_alive": bool(resolved_pid_alive),
        }


@dataclass(frozen=True)
class ReapActionResult:
    """Outcome of reaping (or simulating a reap of) a single non-active lease."""

    lease_id: str
    resource_kind: str
    reason: str
    action: str
    ok: bool
    dry_run: bool
    error: str = ""
    seat_id: str = ""
    lock_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dict representation."""
        return asdict(self)


@dataclass(frozen=True)
class MultiSeatReapReport:
    """Aggregated report for a single multi-seat lease sweep."""

    schema: str
    ok: bool
    backend: str
    dry_run: bool
    now_ms: int
    leaked_before: int
    reaped: int
    failed: int
    remaining_active: int
    by_resource_kind: dict[str, dict[str, int]]
    actions: list[ReapActionResult]
    active_lease_ids: list[str]
    zero_leaks_verified: bool

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dict representation."""
        return {
            "schema": self.schema,
            "ok": self.ok,
            "backend": self.backend,
            "dry_run": self.dry_run,
            "now_ms": self.now_ms,
            "leaked_before": self.leaked_before,
            "reaped": self.reaped,
            "failed": self.failed,
            "remaining_active": self.remaining_active,
            "by_resource_kind": {k: dict(v) for k, v in self.by_resource_kind.items()},
            "actions": [item.to_dict() for item in self.actions],
            "active_lease_ids": list(self.active_lease_ids),
            "zero_leaks_verified": self.zero_leaks_verified,
        }


ReaperCallback = Callable[[SeatLeaseRecord, str], Any]


def is_pid_alive(pid: int) -> bool:
    """Return True if ``pid`` is currently alive on Windows or POSIX.

    Never calls raw ``os.kill(pid, 0)`` on Windows because Python's win32
    implementation can terminate processes instead of probing them.
    """
    if isinstance(pid, bool) or pid <= 0:
        return False

    if sys.platform == "win32":
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == _STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)

    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _coerce_lease(raw: SeatLeaseRecord | Mapping[str, Any]) -> SeatLeaseRecord:
    if isinstance(raw, SeatLeaseRecord):
        return raw
    if not isinstance(raw, Mapping):
        raise TypeError(f"Expected SeatLeaseRecord or mapping, got {type(raw).__name__}")
    raw_alive = raw.get("pid_alive")
    pid_alive: bool | None = None if raw_alive is None else bool(raw_alive)
    raw_meta = raw.get("metadata")
    metadata = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
    return SeatLeaseRecord(
        lease_id=str(raw.get("lease_id", "")),
        holder_cid=str(raw.get("holder_cid", "")),
        pid=int(raw.get("pid", 0)),
        expires_at_ms=int(raw.get("expires_at_ms", 0)),
        status=str(raw.get("status", "")),
        resource_kind=str(raw.get("resource_kind", "lock")),
        seat_id=str(raw.get("seat_id", "")),
        lock_path=str(raw.get("lock_path", "")),
        pid_alive=pid_alive,
        metadata=metadata,
    )


def _unlink_lock_safely(lock_path_str: str, lock_root: Path | None) -> tuple[bool, str, str]:
    """Unlink a stale lock file only when it resides strictly inside ``lock_root``."""
    if not lock_path_str:
        return True, "no_lock_file", ""
    if lock_root is None:
        return False, "unlink_lock_blocked", "lock_root is required to unlink lock files safely"

    root_resolved = lock_root.resolve()
    target_resolved = Path(lock_path_str).resolve()
    try:
        is_inside = target_resolved.is_relative_to(root_resolved)
    except AttributeError:
        # Defensive fallback (Python 3.11+ has is_relative_to)
        is_inside = str(target_resolved).startswith(str(root_resolved) + os.sep)

    if not is_inside or target_resolved == root_resolved:
        return (
            False,
            "unlink_lock_blocked",
            f"lock_path escapes lock_root: {lock_path_str}",
        )

    if not target_resolved.exists():
        return True, "lock_already_absent", ""

    if target_resolved.is_dir():
        return False, "unlink_lock_blocked", f"lock_path is a directory: {lock_path_str}"

    target_resolved.unlink()
    return True, "unlink_lock", ""


def _build_reaper_map(
    *,
    desktop_reaper: ReaperCallback | None = None,
    audio_reaper: ReaperCallback | None = None,
    chrome_reaper: ReaperCallback | None = None,
    lock_reaper: ReaperCallback | None = None,
    reapers: Mapping[str, ReaperCallback] | None = None,
) -> dict[str, ReaperCallback]:
    merged: dict[str, ReaperCallback] = {}
    if reapers:
        merged.update(reapers)
    if desktop_reaper is not None:
        merged["desktop"] = desktop_reaper
    if audio_reaper is not None:
        merged["audio"] = audio_reaper
    if chrome_reaper is not None:
        merged["chrome"] = chrome_reaper
    if lock_reaper is not None:
        merged["lock"] = lock_reaper
    return merged


def _ensure_kind_bucket(by_kind: dict[str, dict[str, int]], kind: str) -> dict[str, int]:
    if kind not in by_kind:
        by_kind[kind] = {
            "leaked_before": 0,
            "reaped": 0,
            "failed": 0,
            "remaining_active": 0,
        }
    return by_kind[kind]


def reap_multi_seat_leases(
    leases: Sequence[SeatLeaseRecord | Mapping[str, Any]],
    *,
    now_ms: int | None = None,
    dry_run: bool = False,
    lock_root: str | Path | None = None,
    desktop_reaper: ReaperCallback | None = None,
    audio_reaper: ReaperCallback | None = None,
    chrome_reaper: ReaperCallback | None = None,
    lock_reaper: ReaperCallback | None = None,
    reapers: Mapping[str, ReaperCallback] | None = None,
    pid_liveness_fn: Callable[[int], bool] | None = None,
    binary_path: str | Path | None = None,
    force_python: bool = False,
    checkpoint_ledger: SessionCheckpointLedger | None = None,
) -> MultiSeatReapReport:
    """Sweep desktop, audio, Chrome, and lock leases via ``lease_reap_s0``."""
    effective_now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    liveness = pid_liveness_fn if pid_liveness_fn is not None else is_pid_alive
    root_path = Path(lock_root) if lock_root is not None else None
    reaper_map = _build_reaper_map(
        desktop_reaper=desktop_reaper,
        audio_reaper=audio_reaper,
        chrome_reaper=chrome_reaper,
        lock_reaper=lock_reaper,
        reapers=reapers,
    )
    active_ledger = (
        checkpoint_ledger if checkpoint_ledger is not None else SessionCheckpointLedger()
    )

    records = [_coerce_lease(item) for item in leases]
    records_by_id: dict[str, list[SeatLeaseRecord]] = {}
    bridge_payload: list[dict[str, Any]] = []
    for rec in records:
        resolved_alive = rec.pid_alive if rec.pid_alive is not None else liveness(rec.pid)
        bridge_payload.append(rec.to_bridge_dict(resolved_pid_alive=resolved_alive))
        records_by_id.setdefault(rec.lease_id, []).append(rec)

    partition = reap_leases(
        effective_now_ms,
        bridge_payload,
        binary_path=binary_path,
        force_python=force_python,
    )
    backend = str(partition.get("backend", "python_fallback"))
    reap_items = partition.get("reap", [])
    keep_items = partition.get("keep", [])

    def _pop_record(entry: Mapping[str, Any]) -> SeatLeaseRecord:
        lid = str(entry.get("lease_id", ""))
        bucket = records_by_id.get(lid)
        if bucket:
            return bucket.pop(0)
        return SeatLeaseRecord(
            lease_id=lid,
            holder_cid=str(entry.get("holder_cid", "")),
            pid=int(entry.get("pid", 0)),
            expires_at_ms=int(entry.get("expires_at_ms", 0)),
            status=str(entry.get("status", "")),
            resource_kind="lock",
            pid_alive=bool(entry.get("pid_alive", False)),
        )

    by_kind: dict[str, dict[str, int]] = {}
    active_lease_ids: list[str] = []
    for kept in keep_items:
        rec = _pop_record(kept)
        active_lease_ids.append(rec.lease_id)
        _ensure_kind_bucket(by_kind, rec.resource_kind)["remaining_active"] += 1

    actions: list[ReapActionResult] = []
    reaped_count = 0
    failed_count = 0

    for item in reap_items:
        rec = _pop_record(item)
        reason = str(item.get("reason", "unknown"))
        bucket = _ensure_kind_bucket(by_kind, rec.resource_kind)
        bucket["leaked_before"] += 1

        if dry_run:
            action_name = "would_unlink_lock" if rec.lock_path else f"would_reap_{rec.resource_kind}"
            actions.append(
                ReapActionResult(
                    lease_id=rec.lease_id,
                    resource_kind=rec.resource_kind,
                    reason=reason,
                    action=action_name,
                    ok=True,
                    dry_run=True,
                    seat_id=rec.seat_id,
                    lock_path=rec.lock_path,
                )
            )
            reaped_count += 1
            bucket["reaped"] += 1
            continue

        callback = reaper_map.get(rec.resource_kind)
        if callback is not None:
            try:
                callback(rec, reason)
                actions.append(
                    ReapActionResult(
                        lease_id=rec.lease_id,
                        resource_kind=rec.resource_kind,
                        reason=reason,
                        action=f"reap_{rec.resource_kind}",
                        ok=True,
                        dry_run=False,
                        seat_id=rec.seat_id,
                        lock_path=rec.lock_path,
                    )
                )
                reaped_count += 1
                bucket["reaped"] += 1
                if not dry_run:
                    active_ledger.record(
                        seat_id=rec.seat_id or rec.lease_id,
                        lease_id=rec.lease_id,
                        holder_cid=rec.holder_cid,
                        resource_kind=rec.resource_kind,
                        epoch=int(rec.metadata.get("epoch", 0)),
                        recorded_at_ms=effective_now_ms,
                        status="reaped",
                        reason=reason,
                        state={
                            "action": f"reap_{rec.resource_kind}",
                            "ok": True,
                            "lock_path": rec.lock_path,
                            "pid": rec.pid,
                            "expires_at_ms": rec.expires_at_ms,
                        },
                    )
            except Exception as exc:  # noqa: BLE001 - fail-closed per lease without aborting sweep
                err_text = f"{type(exc).__name__}: {exc}"
                actions.append(
                    ReapActionResult(
                        lease_id=rec.lease_id,
                        resource_kind=rec.resource_kind,
                        reason=reason,
                        action=f"reap_{rec.resource_kind}",
                        ok=False,
                        dry_run=False,
                        error=err_text,
                        seat_id=rec.seat_id,
                        lock_path=rec.lock_path,
                    )
                )
                failed_count += 1
                bucket["failed"] += 1
                if not dry_run:
                    active_ledger.record(
                        seat_id=rec.seat_id or rec.lease_id,
                        lease_id=rec.lease_id,
                        holder_cid=rec.holder_cid,
                        resource_kind=rec.resource_kind,
                        epoch=int(rec.metadata.get("epoch", 0)),
                        recorded_at_ms=effective_now_ms,
                        status="failed",
                        reason=reason,
                        state={
                            "action": f"reap_{rec.resource_kind}",
                            "ok": False,
                            "error": err_text,
                            "lock_path": rec.lock_path,
                            "pid": rec.pid,
                            "expires_at_ms": rec.expires_at_ms,
                        },
                    )
            continue

        ok, action_name, err = _unlink_lock_safely(rec.lock_path, root_path)
        actions.append(
            ReapActionResult(
                lease_id=rec.lease_id,
                resource_kind=rec.resource_kind,
                reason=reason,
                action=action_name,
                ok=ok,
                dry_run=False,
                error=err,
                seat_id=rec.seat_id,
                lock_path=rec.lock_path,
            )
        )
        if ok:
            reaped_count += 1
            bucket["reaped"] += 1
        else:
            failed_count += 1
            bucket["failed"] += 1
        if not dry_run:
            active_ledger.record(
                seat_id=rec.seat_id or rec.lease_id,
                lease_id=rec.lease_id,
                holder_cid=rec.holder_cid,
                resource_kind=rec.resource_kind,
                epoch=int(rec.metadata.get("epoch", 0)),
                recorded_at_ms=effective_now_ms,
                status="reaped" if ok else "failed",
                reason=reason,
                state={
                    "action": action_name,
                    "ok": ok,
                    "error": err,
                    "lock_path": rec.lock_path,
                    "pid": rec.pid,
                    "expires_at_ms": rec.expires_at_ms,
                },
            )

    leaked_before = len(reap_items)
    ledger_integrity = active_ledger.verify()
    zero_leaks_verified = failed_count == 0 and ledger_integrity.ok

    return MultiSeatReapReport(
        schema=MULTI_SEAT_LEASE_REAP_SCHEMA,
        ok=zero_leaks_verified,
        backend=backend,
        dry_run=dry_run,
        now_ms=effective_now_ms,
        leaked_before=leaked_before,
        reaped=reaped_count,
        failed=failed_count,
        remaining_active=len(active_lease_ids),
        by_resource_kind=by_kind,
        actions=actions,
        active_lease_ids=active_lease_ids,
        zero_leaks_verified=zero_leaks_verified,
    )


def audit_seat_lease_health(
    leases: Sequence[SeatLeaseRecord | Mapping[str, Any]],
    *,
    pid_liveness_fn: Callable[[int], bool] | None = None,
) -> SeatLeakReport:
    """Audit desktop/audio/Chrome/lock lease records for orphaned seats and resource leaks."""
    liveness = pid_liveness_fn if pid_liveness_fn is not None else is_pid_alive
    return build_seat_health_report_from_leases(leases, pid_liveness_fn=liveness)
