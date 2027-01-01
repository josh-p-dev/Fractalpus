"""Cross-OS daemon PID and expired transaction-lock self-healing watchdog.

Sweeps ``.lock`` and ``.lock.lock`` artifacts safely without ever disturbing
live, non-expired lock holders. Reuses cross-OS PID inspection and atomic
stale-lock reclamation from :mod:`fractalpus.autopilot.cross_os_proc` and
atomic JSON persistence from :mod:`fractalpus.fs_atomic`.
"""

from __future__ import annotations

import math
import os
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.autopilot.cross_os_proc import (
    ProcessIdentity,
    inspect_pid_lock,
    is_pid_alive,
    reclaim_stale_lockfile,
    utc_iso,
)
from fractalpus.fs_atomic import atomic_write_json

DEFAULT_LOCK_TTL_SEC: float = 3600.0
LOCK_SUFFIXES: tuple[str, ...] = (".lock.lock", ".lock")

_EXPIRY_KEYS: tuple[str, ...] = (
    "expires_at_ts",
    "expires_at",
    "expires_utc",
    "lease_expires_at",
    "lease_expires_utc",
)
_START_KEYS: tuple[str, ...] = (
    "acquired_at_ts",
    "acquired_at_utc",
    "acquired_at",
    "started_at_ts",
    "started_utc",
    "created_at_utc",
    "timestamp_utc",
    "timestamp",
)
_REUSED_PID_STATUSES: frozenset[str] = frozenset(
    {
        "pid_reused_create_time_mismatch",
        "pid_reused_cmdline_mismatch",
        "pid_reused_repo_mismatch",
    }
)
_MALFORMED_STATUSES: frozenset[str] = frozenset({"empty_pid_lock", "corrupt_pid_lock"})


def _validate_ttl(ttl_sec: float) -> float:
    if isinstance(ttl_sec, bool):
        raise ValueError("ttl_sec must be a finite non-negative number, not bool")  # noqa: TRY004
    try:
        value = float(ttl_sec)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"ttl_sec must be a finite non-negative number, got {ttl_sec!r}") from exc
    if not math.isfinite(value) or value < 0.0:
        raise ValueError(f"ttl_sec must be finite and >= 0.0, got {value!r}")
    return value


def _is_lock_artifact(path: Path) -> bool:
    name = path.name.lower()
    return path.is_file() and any(name.endswith(suffix) for suffix in LOCK_SUFFIXES)


def _parse_timestamp(raw: Any) -> float | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, (int, float)):
        num = float(raw)
        return num if math.isfinite(num) else None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
        try:
            dt = datetime.fromisoformat(normalized)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    return None


def _extract_lock_expiry_ts(
    data: Mapping[str, Any] | None,
    *,
    mtime_ts: float | None,
    ttl_sec: float,
) -> tuple[float | None, str]:
    if isinstance(data, Mapping):
        for key in _EXPIRY_KEYS:
            parsed = _parse_timestamp(data.get(key))
            if parsed is not None:
                return (parsed, f"explicit:{key}")
        for key in _START_KEYS:
            parsed = _parse_timestamp(data.get(key))
            if parsed is not None:
                return (parsed + ttl_sec, f"payload_ttl:{key}")
    if mtime_ts is not None and math.isfinite(mtime_ts):
        return (mtime_ts + ttl_sec, "mtime_ttl")
    return (None, "unknown")


def _safe_unlink(path: Path) -> tuple[bool, str | None]:
    try:
        path.unlink(missing_ok=True)
        return (True, None)
    except OSError as exc:
        return (False, f"{type(exc).__name__}: {exc}")


def _collect_lock_candidates(root: Path, *, recursive: bool) -> list[Path]:
    entries = root.rglob("*") if recursive else root.iterdir()
    return sorted(
        (entry for entry in entries if _is_lock_artifact(entry)),
        key=lambda item: os.fspath(item),
    )


def _persist_receipt(receipt_path: Path | str | None, receipt: dict[str, Any]) -> None:
    if receipt_path is None:
        return
    target = Path(receipt_path)
    try:
        atomic_write_json(target, receipt)
    except OSError as exc:
        receipt["errors"].append(
            {
                "path": str(target),
                "error": f"receipt_write_failed:{type(exc).__name__}: {exc}",
            }
        )
        receipt["ok"] = False


def heal_expired_daemon_locks(
    lock_dir: Path | str,
    *,
    ttl_sec: float = DEFAULT_LOCK_TTL_SEC,
    now_ts: float | None = None,
    pid_alive_fn: Callable[[int], bool] = is_pid_alive,
    identity_fn: Callable[[int], ProcessIdentity | None] | None = None,
    expected_markers: Sequence[str] | None = None,
    expected_repo_dir: Path | str | None = None,
    receipt_path: Path | str | None = None,
    recursive: bool = False,
) -> dict[str, Any]:
    """Sweep ``lock_dir`` and atomically reap dead-PID or TTL-expired lockfiles.

    Safety invariants:
    - Never terminates any process.
    - Never removes a lock held by a live, non-expired process.
    - Reaps malformed/empty locks only when past ``ttl_sec`` expiry.
    - Emits an atomic JSON healing receipt when ``receipt_path`` is provided.
    """
    clean_ttl = _validate_ttl(ttl_sec)
    eff_now = float(now_ts) if now_ts is not None else time.time()
    if not math.isfinite(eff_now):
        raise ValueError(f"now_ts must be a finite timestamp, got {eff_now!r}")

    root = Path(lock_dir)
    reaped_paths: list[str] = []
    preserved_paths: list[str] = []
    skipped_paths: list[str] = []
    errors: list[dict[str, str]] = []
    details: list[dict[str, Any]] = []

    if not root.exists() or not root.is_dir():
        receipt: dict[str, Any] = {
            "ok": True,
            "lock_dir": str(root),
            "timestamp_utc": utc_iso(eff_now),
            "now_ts": eff_now,
            "ttl_sec": clean_ttl,
            "recursive": bool(recursive),
            "scanned_count": 0,
            "healed_count": 0,
            "preserved_live": 0,
            "reaped_paths": reaped_paths,
            "preserved_paths": preserved_paths,
            "skipped_paths": skipped_paths,
            "errors": errors,
            "details": details,
            "receipt_path": str(Path(receipt_path)) if receipt_path is not None else None,
        }
        _persist_receipt(receipt_path, receipt)
        return receipt

    try:
        candidates = _collect_lock_candidates(root, recursive=recursive)
    except OSError as exc:
        errors.append({"path": str(root), "error": f"{type(exc).__name__}: {exc}"})
        candidates = []

    for lock_path in candidates:
        path_str = str(lock_path)
        try:
            mtime_ts: float | None = lock_path.stat().st_mtime
        except OSError as exc:
            errors.append({"path": path_str, "error": f"stat_failed:{type(exc).__name__}: {exc}"})
            continue

        inspection = inspect_pid_lock(
            lock_path,
            expected_markers=expected_markers,
            expected_repo_dir=expected_repo_dir,
            pid_alive_fn=pid_alive_fn,
            identity_fn=identity_fn,
        )
        expiry_ts, expiry_source = _extract_lock_expiry_ts(
            inspection.data,
            mtime_ts=mtime_ts,
            ttl_sec=clean_ttl,
        )
        is_expired = expiry_ts is not None and eff_now >= expiry_ts

        if inspection.status == "missing":
            skipped_paths.append(path_str)
            details.append(
                {
                    "path": path_str,
                    "action": "skipped",
                    "reason": "missing",
                    "status": inspection.status,
                    "pid": None,
                    "expired": is_expired,
                    "expiry_source": expiry_source,
                }
            )
            continue

        if inspection.status == "dead_pid" or inspection.status in _REUSED_PID_STATUSES:
            reclaim_result = reclaim_stale_lockfile(
                lock_path,
                expected_markers=expected_markers,
                expected_repo_dir=expected_repo_dir,
                pid_alive_fn=pid_alive_fn,
                identity_fn=identity_fn,
            )
            reaped = bool(reclaim_result.get("reclaimed"))
            err_msg: str | None = None
            if not reaped and lock_path.exists():
                reaped, err_msg = _safe_unlink(lock_path)
            if reaped:
                reaped_paths.append(path_str)
                details.append(
                    {
                        "path": path_str,
                        "action": "reaped",
                        "reason": inspection.reason,
                        "status": inspection.status,
                        "pid": inspection.pid,
                        "expired": is_expired,
                        "expiry_source": expiry_source,
                    }
                )
            elif err_msg is not None:
                errors.append({"path": path_str, "error": f"unlink_failed:{err_msg}"})
            else:
                skipped_paths.append(path_str)
            continue

        if inspection.status == "active":
            if is_expired:
                reaped, err_msg = _safe_unlink(lock_path)
                if reaped:
                    reaped_paths.append(path_str)
                    details.append(
                        {
                            "path": path_str,
                            "action": "reaped",
                            "reason": "lease_expired",
                            "status": inspection.status,
                            "pid": inspection.pid,
                            "expired": True,
                            "expiry_source": expiry_source,
                        }
                    )
                else:
                    errors.append(
                        {"path": path_str, "error": f"unlink_failed:{err_msg or 'unknown'}"}
                    )
            else:
                preserved_paths.append(path_str)
                details.append(
                    {
                        "path": path_str,
                        "action": "preserved",
                        "reason": "live_non_expired",
                        "status": inspection.status,
                        "pid": inspection.pid,
                        "expired": False,
                        "expiry_source": expiry_source,
                    }
                )
            continue

        if inspection.status in _MALFORMED_STATUSES and is_expired:
            reaped, err_msg = _safe_unlink(lock_path)
            if reaped:
                reaped_paths.append(path_str)
                details.append(
                    {
                        "path": path_str,
                        "action": "reaped",
                        "reason": f"expired_{inspection.status}",
                        "status": inspection.status,
                        "pid": None,
                        "expired": True,
                        "expiry_source": expiry_source,
                    }
                )
            else:
                errors.append(
                    {"path": path_str, "error": f"unlink_failed:{err_msg or 'unknown'}"}
                )
            continue

        skipped_paths.append(path_str)
        details.append(
            {
                "path": path_str,
                "action": "skipped",
                "reason": f"non_expired_{inspection.status}",
                "status": inspection.status,
                "pid": inspection.pid,
                "expired": is_expired,
                "expiry_source": expiry_source,
            }
        )

    receipt = {
        "ok": len(errors) == 0,
        "lock_dir": str(root),
        "timestamp_utc": utc_iso(eff_now),
        "now_ts": eff_now,
        "ttl_sec": clean_ttl,
        "recursive": bool(recursive),
        "scanned_count": len(candidates),
        "healed_count": len(reaped_paths),
        "preserved_live": len(preserved_paths),
        "reaped_paths": reaped_paths,
        "preserved_paths": preserved_paths,
        "skipped_paths": skipped_paths,
        "errors": errors,
        "details": details,
        "receipt_path": str(Path(receipt_path)) if receipt_path is not None else None,
    }
    _persist_receipt(receipt_path, receipt)
    return receipt


__all__ = [
    "DEFAULT_LOCK_TTL_SEC",
    "LOCK_SUFFIXES",
    "heal_expired_daemon_locks",
]
