"""Speculative linked git worktree pre-warmer with disk-floor backpressure.

Pure standard library implementation that maintains a pool of clean detached
linked git worktrees under ``<ops_dir>/worktrees/prewarm`` and tracks them in
``<ops_dir>/speculative_prewarm_pool.json``.
"""

from __future__ import annotations

import ctypes
import json
import os
import shutil
import subprocess
import uuid
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.bus_io import file_lock
from fractalpus.storage_io import atomic_write_json
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

PREWARM_REGISTRY_FILENAME = "speculative_prewarm_pool.json"
DEFAULT_MIN_FREE_GB = 10.0
DEFAULT_ESTIMATED_SLOT_GB = 2.0
DEFAULT_MAX_AGE_SECONDS = 3600.0
_SCHEMA_VERSION = "1.0"
_BYTES_PER_GB = 1024.0**3

__all__ = [
    "DEFAULT_ESTIMATED_SLOT_GB",
    "DEFAULT_MAX_AGE_SECONDS",
    "DEFAULT_MIN_FREE_GB",
    "PREWARM_REGISTRY_FILENAME",
    "claim_prewarmed_slot",
    "evict_stale_prewarmed_slots",
    "inspect_prewarm_pool",
    "prewarm_slots",
    "probe_ram_telemetry",
]


def _resolve_ops_dir(repo_root: str | Path, ops_dir: str | Path | None = None) -> Path:
    if ops_dir is not None and str(ops_dir).strip():
        return Path(ops_dir).expanduser().resolve()
    return Path(repo_root).expanduser().resolve() / ".ops"


def _registry_path(repo_root: str | Path, ops_dir: str | Path | None = None) -> Path:
    return _resolve_ops_dir(repo_root, ops_dir) / PREWARM_REGISTRY_FILENAME


def _resolve_now_utc(now_utc: datetime | str | None = None) -> datetime:
    if now_utc is None:
        return datetime.now(timezone.utc)
    if isinstance(now_utc, datetime):
        return now_utc if now_utc.tzinfo is not None else now_utc.replace(tzinfo=timezone.utc)
    text = str(now_utc).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _read_registry(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"schema_version": _SCHEMA_VERSION, "slots": []}
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("slots"), list)
        or not all(isinstance(item, dict) for item in data["slots"])
    ):
        raise ValueError(f"Malformed prewarm pool registry: {path}")
    return data


def _run_command(
    cmd: Sequence[str],
    *,
    run_cmd: Callable[..., Any] | None = None,
) -> tuple[int, str, str]:
    cmd_list = [str(part) for part in cmd]
    if run_cmd is not None:
        res = run_cmd(cmd_list)
        if isinstance(res, tuple) and len(res) == 3:
            rc, out, err = res
            return int(rc), str(out or ""), str(err or "")
        if hasattr(res, "returncode"):
            return (
                int(res.returncode),
                str(getattr(res, "stdout", "") or ""),
                str(getattr(res, "stderr", "") or ""),
            )
        raise TypeError(f"Unsupported run_cmd return value: {type(res)!r}")

    proc = subprocess.run(
        cmd_list,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    return int(proc.returncode), str(proc.stdout or ""), str(proc.stderr or "")


def _free_gb_for_path(
    target_path: Path,
    disk_usage_fn: Callable[[Any], Any] | None = None,
) -> float:
    probe = target_path
    if disk_usage_fn is None:
        while not probe.exists() and probe.parent != probe:
            probe = probe.parent
        usage = shutil.disk_usage(probe)
    else:
        usage = disk_usage_fn(target_path)

    if hasattr(usage, "free"):
        free_bytes = float(usage.free)
    elif isinstance(usage, tuple) and len(usage) >= 3:
        free_bytes = float(usage[2])
    elif isinstance(usage, tuple) and len(usage) >= 1:
        free_bytes = float(usage[-1])
    elif isinstance(usage, (int, float)):
        free_bytes = float(usage)
    else:
        raise TypeError(f"Unsupported disk_usage return value: {type(usage)!r}")
    return max(0.0, free_bytes / _BYTES_PER_GB)


def probe_ram_telemetry() -> dict[str, Any]:
    """Probe live host RAM headroom using stdlib only, with graceful fallback."""
    if os.name == "nt":
        try:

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
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = _MemoryStatusEx()
            stat.dwLength = ctypes.sizeof(_MemoryStatusEx)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):  # type: ignore[attr-defined]
                total_gb = round(float(stat.ullTotalPhys) / _BYTES_PER_GB, 3)
                free_gb = round(float(stat.ullAvailPhys) / _BYTES_PER_GB, 3)
                return {
                    "available": True,
                    "total_gb": total_gb,
                    "free_gb": free_gb,
                    "source": "GlobalMemoryStatusEx",
                }
        except (AttributeError, OSError, ValueError):
            pass

    proc_meminfo = Path("/proc/meminfo")
    if proc_meminfo.is_file():
        try:
            values_kb: dict[str, float] = {}
            for line in proc_meminfo.read_text(encoding="utf-8", errors="replace").splitlines():
                parts = line.split(":", 1)
                if len(parts) != 2:
                    continue
                key = parts[0].strip()
                tokens = parts[1].strip().split()
                if tokens:
                    values_kb[key] = float(tokens[0])
            total_kb = values_kb.get("MemTotal")
            avail_kb = values_kb.get("MemAvailable", values_kb.get("MemFree"))
            if total_kb is not None and avail_kb is not None:
                return {
                    "available": True,
                    "total_gb": round(total_kb / (1024.0**2), 3),
                    "free_gb": round(avail_kb / (1024.0**2), 3),
                    "source": "/proc/meminfo",
                }
        except (OSError, ValueError):
            pass

    return {
        "available": False,
        "total_gb": None,
        "free_gb": None,
        "source": "unavailable",
    }


def _resolve_ram_telemetry(ram_probe_fn: Callable[[], dict[str, Any]] | None = None) -> dict[str, Any]:
    if ram_probe_fn is None:
        return probe_ram_telemetry()
    raw = ram_probe_fn()
    if not isinstance(raw, dict):
        return {"available": False, "total_gb": None, "free_gb": None, "source": "unavailable"}
    return {
        "available": bool(raw.get("available", raw.get("free_gb") is not None)),
        "total_gb": raw.get("total_gb"),
        "free_gb": raw.get("free_gb"),
        "source": str(raw.get("source") or "custom"),
    }


def prewarm_slots(
    repo_root: str | Path,
    *,
    count: int = 1,
    base_ref: str = "HEAD",
    pool_root: str | Path | None = None,
    ops_dir: str | Path | None = None,
    min_free_gb: float = DEFAULT_MIN_FREE_GB,
    estimated_slot_gb: float = DEFAULT_ESTIMATED_SLOT_GB,
    min_free_ram_gb: float = 0.0,
    estimated_slot_ram_gb: float = 0.0,
    disk_usage_fn: Callable[[Any], Any] | None = None,
    ram_probe_fn: Callable[[], dict[str, Any]] | None = None,
    run_cmd: Callable[..., Any] | None = None,
    now_utc: datetime | str | None = None,
) -> dict[str, Any]:
    """Create detached linked git worktrees when live free disk and RAM headroom permit."""
    resolved_root = Path(repo_root).expanduser().resolve()
    resolved_ops = _resolve_ops_dir(resolved_root, ops_dir)
    reg_path = resolved_ops / PREWARM_REGISTRY_FILENAME
    target_pool_root = (
        Path(pool_root).expanduser().resolve()
        if pool_root is not None and str(pool_root).strip()
        else resolved_ops / "worktrees" / "prewarm"
    )
    requested = int(count)
    free_gb = _free_gb_for_path(target_pool_root, disk_usage_fn=disk_usage_fn)
    ram = _resolve_ram_telemetry(ram_probe_fn)

    if requested <= 0 or free_gb < float(min_free_gb):
        reason = (
            f"Paused pre-warming: requested count {requested} is non-positive."
            if requested <= 0
            else (
                f"Paused pre-warming: free disk ({free_gb:.2f} GB) is below "
                f"min_free_gb ({float(min_free_gb):.2f} GB)."
            )
        )
        return {
            "ok": True,
            "created": [],
            "skipped_reason": "disk_floor_backpressure",
            "reason": reason,
            "requested": requested,
            "allowed": 0,
            "free_gb": free_gb,
            "min_free_gb": float(min_free_gb),
            "ram": ram,
            "pool_path": str(reg_path),
            "errors": [],
        }

    headroom_gb = max(0.0, free_gb - float(min_free_gb))
    est_gb = float(estimated_slot_gb)
    allowed_by_disk = int(headroom_gb // est_gb) if est_gb > 0.0 else requested
    allowed = min(requested, allowed_by_disk)
    if allowed <= 0:
        return {
            "ok": True,
            "created": [],
            "skipped_reason": "disk_floor_backpressure",
            "reason": (
                f"Paused pre-warming: disk headroom ({headroom_gb:.2f} GB above floor) "
                f"cannot fit a {est_gb:.2f} GB slot."
            ),
            "requested": requested,
            "allowed": 0,
            "free_gb": free_gb,
            "min_free_gb": float(min_free_gb),
            "ram": ram,
            "pool_path": str(reg_path),
            "errors": [],
        }

    min_ram = float(min_free_ram_gb)
    est_ram = float(estimated_slot_ram_gb)
    if ram["available"] and ram["free_gb"] is not None and (min_ram > 0.0 or est_ram > 0.0):
        free_ram_gb = float(ram["free_gb"])
        if free_ram_gb < min_ram:
            return {
                "ok": True,
                "created": [],
                "skipped_reason": "ram_floor_backpressure",
                "reason": (
                    f"Paused pre-warming: free RAM ({free_ram_gb:.2f} GB) is below "
                    f"min_free_ram_gb ({min_ram:.2f} GB)."
                ),
                "requested": requested,
                "allowed": 0,
                "free_gb": free_gb,
                "min_free_gb": float(min_free_gb),
                "ram": ram,
                "pool_path": str(reg_path),
                "errors": [],
            }
        if est_ram > 0.0:
            ram_headroom_gb = max(0.0, free_ram_gb - min_ram)
            allowed_by_ram = int(ram_headroom_gb // est_ram)
            allowed = min(allowed, allowed_by_ram)
            if allowed <= 0:
                return {
                    "ok": True,
                    "created": [],
                    "skipped_reason": "ram_floor_backpressure",
                    "reason": (
                        f"Paused pre-warming: RAM headroom ({ram_headroom_gb:.2f} GB above floor) "
                        f"cannot fit a {est_ram:.2f} GB slot."
                    ),
                    "requested": requested,
                    "allowed": 0,
                    "free_gb": free_gb,
                    "min_free_gb": float(min_free_gb),
                    "ram": ram,
                    "pool_path": str(reg_path),
                    "errors": [],
                }

    target_pool_root.mkdir(parents=True, exist_ok=True)
    now_iso = _resolve_now_utc(now_utc).isoformat()
    created: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    with file_lock(reg_path, stale_s=-1):
        registry = _read_registry(reg_path)
        slots = registry["slots"]
        for _ in range(allowed):
            slot_id = f"prewarm-{uuid.uuid4().hex[:12]}"
            slot_path = target_pool_root / slot_id
            rc, out, err = _run_command(
                [
                    "git",
                    "-C",
                    str(resolved_root),
                    "worktree",
                    "add",
                    "--detach",
                    str(slot_path),
                    str(base_ref),
                ],
                run_cmd=run_cmd,
            )
            if rc != 0:
                errors.append(
                    {
                        "action": "worktree_add",
                        "slot_id": slot_id,
                        "worktree_path": str(slot_path),
                        "returncode": rc,
                        "stderr": (err or out).strip(),
                    }
                )
                continue
            entry: dict[str, Any] = {
                "slot_id": slot_id,
                "worktree_path": str(slot_path),
                "base_ref": str(base_ref),
                "created_utc": now_iso,
                "status": "available",
            }
            slots.append(entry)
            created.append(dict(entry))

        if created:
            atomic_write_json(reg_path, registry)

    return {
        "ok": len(errors) == 0,
        "created": created,
        "skipped_reason": None,
        "reason": None,
        "requested": requested,
        "allowed": allowed,
        "free_gb": free_gb,
        "min_free_gb": float(min_free_gb),
        "ram": ram,
        "pool_path": str(reg_path),
        "errors": errors,
    }


def claim_prewarmed_slot(
    repo_root: str | Path,
    *,
    branch: str,
    target_slot: str = "",
    base_ref: str = "HEAD",
    ops_dir: str | Path | None = None,
    run_cmd: Callable[..., Any] | None = None,
    now_utc: datetime | str | None = None,
) -> dict[str, Any] | None:
    """Claim a clean available pre-warmed worktree and check out ``branch``."""
    resolved_root = Path(repo_root).expanduser().resolve()
    reg_path = _registry_path(resolved_root, ops_dir)
    if not reg_path.is_file():
        return None

    now_iso = _resolve_now_utc(now_utc).isoformat()
    with file_lock(reg_path, stale_s=-1):
        registry = _read_registry(reg_path)
        for entry in registry["slots"]:
            if entry.get("status") != "available":
                continue
            slot_path_raw = str(entry.get("worktree_path") or "").strip()
            if not slot_path_raw:
                continue
            slot_path = Path(slot_path_raw)
            if not slot_path.is_dir():
                continue

            rc, out, _err = _run_command(
                ["git", "-C", str(slot_path), "status", "--porcelain", "--untracked-files=all"],
                run_cmd=run_cmd,
            )
            if rc != 0 or out.strip():
                continue

            rc, _out, _err = _run_command(
                ["git", "-C", str(slot_path), "checkout", "-B", str(branch), str(base_ref)],
                run_cmd=run_cmd,
            )
            if rc != 0:
                continue

            entry["status"] = "claimed"
            entry["claimed_branch"] = str(branch)
            entry["claimed_utc"] = now_iso
            if target_slot:
                entry["target_slot"] = str(target_slot)
            atomic_write_json(reg_path, registry)
            return {
                "slot_id": str(entry.get("slot_id") or ""),
                "worktree_path": str(slot_path),
                "branch": str(branch),
                "base_ref": str(base_ref),
                "prewarmed": True,
                "target_slot": str(target_slot),
                "claimed_utc": now_iso,
            }

    return None


def evict_stale_prewarmed_slots(
    repo_root: str | Path,
    *,
    max_age_seconds: float = DEFAULT_MAX_AGE_SECONDS,
    ops_dir: str | Path | None = None,
    dry_run: bool = False,
    now_utc: datetime | str | None = None,
    run_cmd: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Evict stale clean available pre-warmed worktrees via ``git worktree remove``."""
    resolved_root = Path(repo_root).expanduser().resolve()
    reg_path = _registry_path(resolved_root, ops_dir)
    evicted: list[str] = []
    skipped: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    if not reg_path.is_file():
        return {
            "ok": True,
            "dry_run": bool(dry_run),
            "evicted": evicted,
            "skipped": skipped,
            "errors": errors,
            "pool_path": str(reg_path),
        }

    now_dt = _resolve_now_utc(now_utc)
    changed = False

    with file_lock(reg_path, stale_s=-1):
        registry = _read_registry(reg_path)
        for entry in list(registry["slots"]):
            if entry.get("status") != "available":
                continue
            created_dt = _parse_iso_utc(entry.get("created_utc"))
            if created_dt is None:
                continue
            age_seconds = (now_dt - created_dt).total_seconds()
            if age_seconds < float(max_age_seconds):
                continue

            slot_id = str(entry.get("slot_id") or "")
            slot_path_raw = str(entry.get("worktree_path") or "").strip()
            slot_path = Path(slot_path_raw) if slot_path_raw else None

            if slot_path is None or not slot_path.is_dir():
                evicted.append(slot_path_raw)
                if not dry_run:
                    registry["slots"].remove(entry)
                    changed = True
                continue

            rc, out, _err = _run_command(
                ["git", "-C", str(slot_path), "status", "--porcelain", "--untracked-files=all"],
                run_cmd=run_cmd,
            )
            if rc != 0 or out.strip():
                skipped.append(
                    {
                        "slot_id": slot_id,
                        "worktree_path": slot_path_raw,
                        "reason": "dirty_worktree" if rc == 0 else "status_check_failed",
                    }
                )
                continue

            if dry_run:
                evicted.append(slot_path_raw)
                continue

            rc, out, err = _run_command(
                ["git", "-C", str(resolved_root), "worktree", "remove", str(slot_path)],
                run_cmd=run_cmd,
            )
            if rc != 0:
                errors.append(
                    {
                        "action": "worktree_remove",
                        "slot_id": slot_id,
                        "worktree_path": slot_path_raw,
                        "returncode": rc,
                        "stderr": (err or out).strip(),
                    }
                )
                skipped.append(
                    {
                        "slot_id": slot_id,
                        "worktree_path": slot_path_raw,
                        "reason": "worktree_remove_failed",
                    }
                )
                continue

            evicted.append(slot_path_raw)
            registry["slots"].remove(entry)
            changed = True

        if changed:
            atomic_write_json(reg_path, registry)

    return {
        "ok": len(errors) == 0,
        "dry_run": bool(dry_run),
        "evicted": evicted,
        "skipped": skipped,
        "errors": errors,
        "pool_path": str(reg_path),
    }


def inspect_prewarm_pool(
    repo_root: str | Path,
    *,
    ops_dir: str | Path | None = None,
    disk_usage_fn: Callable[[Any], Any] | None = None,
    ram_probe_fn: Callable[[], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return a read-only summary of the speculative pre-warm worktree pool."""
    resolved_root = Path(repo_root).expanduser().resolve()
    resolved_ops = _resolve_ops_dir(resolved_root, ops_dir)
    reg_path = resolved_ops / PREWARM_REGISTRY_FILENAME
    registry = _read_registry(reg_path)
    slots = list(registry.get("slots") or [])
    available = sum(1 for item in slots if item.get("status") == "available")
    claimed = sum(1 for item in slots if item.get("status") == "claimed")
    free_disk_gb = round(
        _free_gb_for_path(resolved_ops / "worktrees" / "prewarm", disk_usage_fn=disk_usage_fn),
        3,
    )
    ram = _resolve_ram_telemetry(ram_probe_fn)
    return {
        "schema_version": _SCHEMA_VERSION,
        "pool_path": str(reg_path),
        "total": len(slots),
        "available": available,
        "claimed": claimed,
        "ready_count": available,
        "claimed_count": claimed,
        "free_disk_gb": free_disk_gb,
        "ram": ram,
        "slots": slots,
    }
