"""Unified Multi-Repo Single-Process Autopilot Hub (Issue #4700).

Enrolls an unbounded number of repositories (zero invented caps) into ONE
resident Python OS process governed by real OS RAM/CPU headroom, crash-safe
singleton PID locking, strict per-repo fault isolation, lazy subsystem imports,
and post-tick memory hygiene.
"""

from __future__ import annotations

import concurrent.futures
import ctypes
import gc
import json
import logging
import math
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.autopilot.adaptive_scheduler import (
    DEFAULT_BACKOFF_SCHEDULE,
    IDLE_BACKOFF_SCHEDULE,
    AdaptiveScheduler,
    is_fullscreen_or_game_active,
)
from fractalpus.autopilot.cross_os_proc import (
    atomic_write_lockfile,
    build_pid_lock_payload,
    get_process_identity,
    inspect_pid_lock,
    interprocess_file_lock,
    is_pid_alive,
    reclaim_stale_lockfile,
    utc_iso,
    verify_process_ownership,
)
from fractalpus.autopilot.heartbeat_quorum_guard import (
    QuorumGuardDecision,
    SupervisorHeartbeat,
    evaluate_heartbeat_quorum,
)
from fractalpus.autopilot.multi_repo_fair_scheduler import MultiRepoFairScheduler
from fractalpus.subprocess_utils import (
    windows_pythonw_executable,
    windows_silent_subprocess_kwargs,
)

LOGGER = logging.getLogger(__name__)

HUB_MARKERS: tuple[str, ...] = ("fractalpus", "autopilot")
MAX_REPO_ERROR_HISTORY: int = 10


def resolve_hub_paths(
    *,
    state_path: Path | str | None = None,
    hub_dir: Path | str | None = None,
) -> dict[str, Path]:
    """Resolve machine-scoped hub state, PID lock, stop flag, and log paths."""
    env_state = os.environ.get("FRACTALPUS_AUTOPILOT_HUB_STATE")
    env_dir = os.environ.get("FRACTALPUS_AUTOPILOT_HUB_DIR")

    if state_path is not None:
        resolved_state = Path(state_path).expanduser().resolve()
        base_dir = resolved_state.parent
    elif hub_dir is not None:
        base_dir = Path(hub_dir).expanduser().resolve()
        resolved_state = base_dir / "autopilot_hub.json"
    elif env_state:
        resolved_state = Path(env_state).expanduser().resolve()
        base_dir = resolved_state.parent
    elif env_dir:
        base_dir = Path(env_dir).expanduser().resolve()
        resolved_state = base_dir / "autopilot_hub.json"
    elif os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        base_dir = (Path(local_app_data) / "fractalpus").resolve()
        resolved_state = base_dir / "autopilot_hub.json"
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME")
        base_dir = (Path(xdg) / "fractalpus" if xdg else Path.home() / ".config" / "fractalpus").resolve()
        resolved_state = base_dir / "autopilot_hub.json"

    stem = resolved_state.stem or "autopilot_hub"
    return {
        "dir": base_dir,
        "state": resolved_state,
        "lock": base_dir / f"{stem}.lock",
        "pid": base_dir / f"{stem}.pid",
        "stop": base_dir / f"{stem}.stop",
        "log": base_dir / f"{stem}.log",
    }


def _require_finite_float(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise TypeError(f"{name} must be a finite number")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite number") from exc
    if not math.isfinite(parsed):
        raise ValueError(f"{name} must be a finite number")
    return parsed


def _read_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        LOGGER.debug("Failed to parse JSON %s: %s", path, exc)
        return default


def _normalize_repo_key(repo_dir: Path | str) -> str:
    resolved = str(Path(repo_dir).expanduser().resolve())
    return os.path.normcase(resolved) if os.name == "nt" else resolved


_INACTIVE_SHIFT_STATUSES: frozenset[str] = frozenset(
    {
        "archived",
        "completed",
        "retired",
        "closed",
        "failed",
        "cancelled",
        "canceled",
        "stopped",
        "superseded",
        "rotated",
        "done",
        "expired",
        "terminated",
    }
)

_REPO_CARD_PATH_FIELDS: tuple[str, ...] = (
    "repo_root",
    "workspace_root",
    "worktree",
    "worktree_path",
    "repo_dir",
    "repo_path",
    "cwd",
)


def _card_has_repo_binding(card: Mapping[str, Any]) -> bool:
    for field in _REPO_CARD_PATH_FIELDS:
        raw = card.get(field)
        if isinstance(raw, (str, Path)) and str(raw).strip():
            return True
    return False


def _card_matches_repo_key(card: Mapping[str, Any], target_repo_key: str) -> bool:
    """Return True if any repo/workspace/worktree path field on ``card`` matches ``target_repo_key``."""
    if not target_repo_key or not isinstance(card, Mapping):
        return False
    for field in _REPO_CARD_PATH_FIELDS:
        raw = card.get(field)
        if not isinstance(raw, (str, Path)):
            continue
        raw_str = str(raw).strip()
        if not raw_str:
            continue
        try:
            if _normalize_repo_key(raw_str) == target_repo_key:
                return True
        except (OSError, ValueError, TypeError):
            continue
    return False


def _is_active_shift_card(card: Mapping[str, Any]) -> bool:
    if bool(card.get("archived")):
        return False
    status = str(card.get("status") or "").strip().lower()
    return status not in _INACTIVE_SHIFT_STATUSES


def _is_l0_shift_card(card: Mapping[str, Any]) -> bool:
    tier = str(card.get("tier") or "").strip().lower()
    role = str(card.get("role") or "").strip().lower()
    alias = str(card.get("alias") or "").strip().lower()
    return tier in {"l0", "0"} or role in {"l0", "@l0", "l0_orchestrator", "orchestrator"} or alias == "@l0"


def _load_shift_cards(shifts_path: Path) -> list[tuple[str, dict[str, Any], float]]:
    cards: list[tuple[str, dict[str, Any], float]] = []
    if not shifts_path.is_dir():
        return cards
    try:
        entries = sorted(shifts_path.glob("*.json"))
    except OSError:
        return cards
    for path in entries:
        raw = _read_json(path, None)
        if not isinstance(raw, dict):
            continue
        cid = str(raw.get("cid") or raw.get("conversation_id") or path.stem).strip()
        if not cid:
            continue
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = 0.0
        cards.append((cid, raw, mtime))
    return cards


def resolve_repo_scoped_parent_cid(
    repo_dir: Path | str,
    *,
    shifts_dir: Path | str | None = None,
    fallback_cid: str = "",
) -> str:
    """Resolve the active L0 parent CID scoped strictly to ``repo_dir``.

    Checks ``<repo_dir>/.ops/bus_directory.json`` ``@l0`` first, then scans
    ``shifts_dir`` (default ``<repo_dir>/.ops/shifts``) for active, non-archived
    L0 cards matching ``repo_dir`` (preferring ``pinned=True``, then newest
    timestamp). Falls back to ``fallback_cid`` only if not owned by another repo.
    """
    resolved_repo = Path(repo_dir).expanduser().resolve()
    target_repo_key = _normalize_repo_key(resolved_repo)
    resolved_shifts = (
        Path(shifts_dir).expanduser().resolve()
        if shifts_dir is not None
        else (resolved_repo / ".ops" / "shifts")
    )

    loaded_cards = _load_shift_cards(resolved_shifts)
    cards_by_cid: dict[str, dict[str, Any]] = {cid: card for cid, card, _ in loaded_cards}

    bus_dir_path = resolved_repo / ".ops" / "bus_directory.json"
    bus_directory = _read_json(bus_dir_path, None)
    if isinstance(bus_directory, Mapping):
        raw_l0 = bus_directory.get("@l0")
        if raw_l0 is None and isinstance(bus_directory.get("aliases"), Mapping):
            raw_l0 = bus_directory["aliases"].get("@l0")
        candidate_cid = ""
        if isinstance(raw_l0, str):
            candidate_cid = raw_l0.strip()
        elif isinstance(raw_l0, Mapping):
            if _card_has_repo_binding(raw_l0) and not _card_matches_repo_key(
                raw_l0, target_repo_key
            ):
                candidate_cid = ""
            else:
                candidate_cid = str(
                    raw_l0.get("cid") or raw_l0.get("conversation_id") or ""
                ).strip()

        if candidate_cid:
            card = cards_by_cid.get(candidate_cid)
            if card is None:
                return candidate_cid
            if _is_active_shift_card(card) and (
                not _card_has_repo_binding(card) or _card_matches_repo_key(card, target_repo_key)
            ):
                return candidate_cid

    best_cid = ""
    best_key: tuple[int, str, float] = (-1, "", -1.0)
    for cid, card, mtime in loaded_cards:
        if not _is_active_shift_card(card):
            continue
        if not _is_l0_shift_card(card):
            continue
        if not _card_matches_repo_key(card, target_repo_key):
            continue
        ts = str(
            card.get("updated_utc")
            or card.get("updated_at")
            or card.get("last_active_utc")
            or card.get("created_utc")
            or card.get("started_utc")
            or ""
        )
        sort_key = (1 if bool(card.get("pinned")) else 0, ts, mtime)
        if sort_key > best_key:
            best_key = sort_key
            best_cid = cid

    if best_cid:
        return best_cid

    fallback = str(fallback_cid or "").strip()
    if fallback:
        fallback_card = cards_by_cid.get(fallback)
        if (
            fallback_card is not None
            and _card_has_repo_binding(fallback_card)
            and not _card_matches_repo_key(fallback_card, target_repo_key)
        ):
            return ""
        return fallback
    return ""


def get_process_rss_mb(pid: int | None = None) -> float | None:
    """Measure live resident set size (RSS) in MiB for ``pid`` (defaults to current process)."""
    target_pid = int(pid) if pid is not None else os.getpid()
    if target_pid <= 0:
        return None

    try:
        import psutil  # type: ignore[import-untyped]

        rss_bytes = psutil.Process(target_pid).memory_info().rss
        return round(float(rss_bytes) / (1024.0 * 1024.0), 3)
    except (ImportError, OSError, ValueError, RuntimeError) as exc:
        LOGGER.debug("psutil RSS check unavailable for PID %s: %s", target_pid, exc)

    if os.name == "nt":
        try:
            class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("cb", ctypes.c_ulong),
                    ("PageFaultCount", ctypes.c_ulong),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            process_query_limited = 0x1000
            process_vm_read = 0x0010
            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            psapi = ctypes.windll.psapi  # type: ignore[attr-defined]
            handle = kernel32.OpenProcess(process_query_limited | process_vm_read, False, target_pid)
            if not handle:
                return None
            try:
                counters = _PROCESS_MEMORY_COUNTERS()
                counters.cb = ctypes.sizeof(counters)
                ok = psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb)
                if not ok:
                    return None
                return round(float(counters.WorkingSetSize) / (1024.0 * 1024.0), 3)
            finally:
                kernel32.CloseHandle(handle)
        except (OSError, ValueError, AttributeError, ctypes.ArgumentError) as exc:
            LOGGER.debug("Win32 GetProcessMemoryInfo failed for PID %s: %s", target_pid, exc)
            return None

    # POSIX fallback: /proc/<pid>/status then ps
    status_path = Path(f"/proc/{target_pid}/status")
    if status_path.is_file():
        try:
            for line in status_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("VmRSS:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        kb = float(parts[1])
                        return round(kb / 1024.0, 3)
        except OSError:
            pass

    try:
        import subprocess

        out = subprocess.check_output(
            ["ps", "-o", "rss=", "-p", str(target_pid)],
            stderr=subprocess.DEVNULL,
            timeout=2.0,
            text=True,
            **windows_silent_subprocess_kwargs(),
        ).strip()
        if out:
            return round(float(out) / 1024.0, 3)
    except (OSError, ValueError, RuntimeError) as exc:
        LOGGER.debug("ps RSS fallback failed for PID %s: %s", target_pid, exc)
    return None


def _try_blood_s0_tick(repo_dir: Path, entry: Mapping[str, Any]) -> dict[str, Any] | None:
    """Optional fail-closed dispatch into native Blood hub/tick fast-path.

    Returns ``None`` when no native binary is available or ``used_native`` is
    ``False``, allowing ``_default_tick`` to fall back cleanly to Python.
    """
    try:
        from fractalpus.autopilot.native_hub_bridge import (
            resolve_autopilot_hub_bin,
            run_hub_tick,
        )

        if resolve_autopilot_hub_bin(repo_root=repo_dir) is not None:
            res = run_hub_tick(
                repos=[
                    {
                        "repo_id": str(repo_dir),
                        "repo_path": str(repo_dir),
                        "interval_seconds": float(entry.get("interval") or 5.0),
                        "dry_run": bool(entry.get("dry_run", False)),
                    }
                ],
                disable_native=False,
                repo_root=repo_dir,
            )
            if isinstance(res, dict) and res.get("used_native") is True:
                return res
    except (ImportError, OSError, ValueError, RuntimeError, TypeError) as exc:
        if isinstance(exc, TypeError):
            LOGGER.warning("Blood native hub bridge signature mismatch for %s: %s", repo_dir, exc)
        else:
            LOGGER.debug("Blood native hub bridge unavailable for %s: %s", repo_dir, exc)

    try:
        from fractalpus.autopilot.native_tick_bridge import (
            resolve_autopilot_native_bin,
            run_native_autopilot_tick,
        )

        if resolve_autopilot_native_bin(repo_root=repo_dir) is not None:
            res = run_native_autopilot_tick(
                repo_root=repo_dir,
                shifts_dir=entry.get("shifts_dir"),
                dry_run=bool(entry.get("dry_run", False)),
                prefer_native=True,
            )
            if isinstance(res, dict) and res.get("used_native") is True:
                return res
    except (ImportError, OSError, ValueError, RuntimeError, TypeError) as exc:
        if isinstance(exc, TypeError):
            LOGGER.warning("Blood native tick bridge signature mismatch for %s: %s", repo_dir, exc)
        else:
            LOGGER.debug("Blood native tick bridge unavailable for %s: %s", repo_dir, exc)

    return None


def _empty_registry() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "updated_utc": utc_iso(),
        "repos": {},
    }


def _load_registry(state_path: Path) -> dict[str, Any]:
    raw = _read_json(state_path, None)
    if not isinstance(raw, dict):
        return _empty_registry()
    repos = raw.get("repos")
    if not isinstance(repos, dict):
        raw["repos"] = {}
    return raw


def _save_registry(state_path: Path, registry: Mapping[str, Any]) -> Path:
    payload = dict(registry)
    payload["schema_version"] = 1
    payload["updated_utc"] = utc_iso()
    state_path.parent.mkdir(parents=True, exist_ok=True)
    return atomic_write_lockfile(state_path, payload)


def enroll_repo(
    repo_dir: Path | str,
    *,
    interval: float = 5.0,
    dry_run: bool = False,
    subsystems: Sequence[str] | None = None,
    preset: str | None = None,
    shifts_dir: Path | str | None = None,
    force_merge_train: bool = False,
    state_path: Path | str | None = None,
    hub_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Atomically enroll (or update) a repository in the shared hub registry.

    Zero invented repo caps: any number of repositories may be enrolled.
    """
    raw_repo_str = str(repo_dir).strip() if repo_dir is not None else ""
    if not raw_repo_str:
        raise ValueError("repo_dir must be a non-empty path")
    interval_val = _require_finite_float(interval, "interval")
    paths = resolve_hub_paths(state_path=state_path, hub_dir=hub_dir)
    resolved_repo = Path(raw_repo_str).expanduser().resolve()
    key = _normalize_repo_key(resolved_repo)
    now = utc_iso()

    with interprocess_file_lock(paths["lock"]):
        registry = _load_registry(paths["state"])
        repos = registry.setdefault("repos", {})
        existing = repos.get(key) if isinstance(repos.get(key), dict) else {}
        entry = {
            "repo_dir": str(resolved_repo),
            "repo_key": key,
            "interval": max(0.05, interval_val),
            "dry_run": bool(dry_run),
            "subsystems": [str(s) for s in subsystems] if subsystems is not None else None,
            "preset": str(preset) if preset else None,
            "shifts_dir": str(Path(shifts_dir).expanduser().resolve()) if shifts_dir else None,
            "force_merge_train": bool(force_merge_train),
            "enrolled_utc": str(existing.get("enrolled_utc") or now),
            "updated_utc": now,
            "tick_count": int(existing.get("tick_count") or 0),
            "status": str(existing.get("status") or "enrolled"),
            "last_tick_utc": str(existing.get("last_tick_utc") or ""),
            "last_errors": list(existing.get("last_errors") or [])[-MAX_REPO_ERROR_HISTORY:],
        }
        repos[key] = entry
        _save_registry(paths["state"], registry)
        return dict(entry)


def unenroll_repo(
    repo_dir: Path | str,
    *,
    state_path: Path | str | None = None,
    hub_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Atomically remove a repository from the shared hub registry."""
    raw_repo_str = str(repo_dir).strip() if repo_dir is not None else ""
    if not raw_repo_str:
        raise ValueError("repo_dir must be a non-empty path")
    paths = resolve_hub_paths(state_path=state_path, hub_dir=hub_dir)
    key = _normalize_repo_key(raw_repo_str)
    with interprocess_file_lock(paths["lock"]):
        registry = _load_registry(paths["state"])
        repos = registry.setdefault("repos", {})
        removed = repos.pop(key, None)
        _save_registry(paths["state"], registry)
        return {
            "ok": True,
            "removed": removed is not None,
            "repo_dir": str(Path(raw_repo_str).expanduser().resolve()),
            "remaining_count": len(repos),
        }


def prune_stale_repos(
    *,
    state_path: Path | str | None = None,
    hub_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Atomically remove enrolled repositories whose ``repo_dir`` no longer exists on disk."""
    paths = resolve_hub_paths(state_path=state_path, hub_dir=hub_dir)
    with interprocess_file_lock(paths["lock"]):
        registry = _load_registry(paths["state"])
        repos = registry.setdefault("repos", {})
        pruned: list[str] = []
        for key in list(repos.keys()):
            entry = repos.get(key)
            raw_repo = entry.get("repo_dir") if isinstance(entry, dict) else None
            if not raw_repo or not Path(str(raw_repo)).is_dir():
                repos.pop(key, None)
                pruned.append(str(raw_repo) if raw_repo else str(key))
        if pruned:
            _save_registry(paths["state"], registry)
            LOGGER.info("Pruned %d stale enrolled repo(s): %s", len(pruned), pruned)
        return {
            "ok": True,
            "pruned_count": len(pruned),
            "pruned_repos": pruned,
            "remaining_count": len(repos),
        }


def list_enrolled_repos(
    *,
    state_path: Path | str | None = None,
    hub_dir: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Return all currently enrolled repository entries."""
    paths = resolve_hub_paths(state_path=state_path, hub_dir=hub_dir)
    registry = _load_registry(paths["state"])
    repos = registry.get("repos") or {}
    return [dict(v) for v in repos.values() if isinstance(v, dict)]


def resolve_multi_repo_hub_s0_bin(
    repo_root: Path | str | None = None,
) -> tuple[Path, bool] | None:
    """Locate the compiled ``multi_repo_hub_s0`` Blood binary or unified CLI.

    Returns ``(binary_path, is_unified_cli)`` or ``None`` if no binary is built.
    """
    root = Path(repo_root).expanduser().resolve() if repo_root is not None else Path(__file__).resolve().parents[2]
    suffix = ".exe" if os.name == "nt" else ""
    candidates: tuple[tuple[Path, bool], ...] = (
        (root / "fractalpus-native" / "multi_repo_hub_s0" / f"multi_repo_hub_s0{suffix}", False),
        (root / "fractalpus-native" / "cli" / f"fractalpus_cli{suffix}", True),
        (root / "fractalpus-native" / "multi_repo_hub_s0" / "target" / "release" / f"multi_repo_hub_s0{suffix}", False),
        (root / "fractalpus-native" / "target" / "release" / f"multi_repo_hub_s0{suffix}", False),
        (root / "fractalpus-native" / "target" / "release" / f"fractalpus-native{suffix}", True),
        (root / "fractalpus-native" / "multi_repo_hub_s0" / "target" / "debug" / f"multi_repo_hub_s0{suffix}", False),
        (root / "fractalpus-native" / "target" / "debug" / f"multi_repo_hub_s0{suffix}", False),
        (root / "fractalpus-native" / "target" / "debug" / f"fractalpus-native{suffix}", True),
    )
    for path, is_unified in candidates:
        if path.is_file():
            return (path, is_unified)
    return None


def _aggregate_hub_state_python(state_path: Path) -> dict[str, Any]:
    """Pure-Python fallback aggregator for multi-repo hub state (zero invented caps)."""
    registry = _load_registry(state_path)
    repos = registry.get("repos") or {}
    enrolled = 0
    active = 0
    degraded = 0
    total_ticks = 0
    total_errors = 0

    for entry in repos.values():
        if not isinstance(entry, dict):
            continue
        enrolled += 1
        status = str(entry.get("status") or "").strip().lower()
        errors = entry.get("last_errors")
        err_count = len(errors) if isinstance(errors, list) else 0
        total_errors += err_count
        try:
            total_ticks += int(entry.get("tick_count") or 0)
        except (TypeError, ValueError):
            pass

        if status in ("degraded", "error", "failed") or err_count > 0:
            degraded += 1
        else:
            active += 1

    hud_status = "degraded" if degraded > 0 else "healthy"
    return {
        "ok": True,
        "crate": "multi_repo_hub_s0",
        "zero_gil": False,
        "enrolled_repos_count": enrolled,
        "active_repos_count": active,
        "degraded_repos_count": degraded,
        "total_tick_count": total_ticks,
        "total_error_count": total_errors,
        "hud_status": hud_status,
        "used_native": False,
        "backend": "python_fallback",
    }


def aggregate_hub_state_s0(
    *,
    state_path: Path | str | None = None,
    hub_dir: Path | str | None = None,
    repo_root: Path | str | None = None,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Aggregate multi-repo hub state via native Blood ``multi_repo_hub_s0`` or Python fallback.

    Zero invented caps: aggregates over all enrolled repositories in ``state_path``.
    """
    t0 = time.perf_counter()
    paths = resolve_hub_paths(state_path=state_path, hub_dir=hub_dir)
    resolved_state = paths["state"]

    if prefer_native:
        resolved_bin = resolve_multi_repo_hub_s0_bin(repo_root=repo_root)
        if resolved_bin is not None:
            bin_path, is_unified = resolved_bin
            cmd = (
                [str(bin_path), "multi-repo-hub-s0", "aggregate", str(resolved_state)]
                if is_unified
                else [str(bin_path), "aggregate", str(resolved_state)]
            )
            try:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=5.0,
                    check=False,
                    **windows_silent_subprocess_kwargs(),
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    data = json.loads(proc.stdout)
                    if isinstance(data, dict) and data.get("ok") is True:
                        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                        return {
                            "ok": True,
                            "crate": str(data.get("crate") or "multi_repo_hub_s0"),
                            "zero_gil": bool(data.get("zero_gil", True)),
                            "enrolled_repos_count": int(data.get("enrolled_repos_count") or 0),
                            "active_repos_count": int(data.get("active_repos_count") or 0),
                            "degraded_repos_count": int(data.get("degraded_repos_count") or 0),
                            "total_tick_count": int(data.get("total_tick_count") or 0),
                            "total_error_count": int(data.get("total_error_count") or 0),
                            "hud_status": str(data.get("hud_status") or "healthy"),
                            "used_native": True,
                            "backend": "blood_s0",
                            "elapsed_ms": elapsed_ms,
                        }
            except (OSError, ValueError, TypeError, subprocess.SubprocessError) as exc:
                LOGGER.debug("multi_repo_hub_s0 native fallback triggered: %s", exc)

    result = _aggregate_hub_state_python(resolved_state)
    result["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
    return result


def inspect_hub_status(
    repo_dir: Path | str | None = None,
    *,
    state_path: Path | str | None = None,
    hub_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Inspect singleton hub PID lock, live RSS, and enrolled repositories."""
    paths = resolve_hub_paths(state_path=state_path, hub_dir=hub_dir)
    lock_check = inspect_pid_lock(paths["pid"])
    hub_pid = int(lock_check.pid) if lock_check.is_active and lock_check.pid else None
    hub_alive = bool(lock_check.is_active and hub_pid is not None)
    repos = list_enrolled_repos(state_path=paths["state"], hub_dir=paths["dir"])
    rss_mb = get_process_rss_mb(hub_pid) if hub_alive and hub_pid is not None else None

    result: dict[str, Any] = {
        "hub_mode": True,
        "hub_pid": hub_pid,
        "hub_alive": hub_alive,
        "hub_status": "running" if hub_alive else "stopped",
        "hub_rss_mb": rss_mb,
        "state_path": str(paths["state"]),
        "pid_path": str(paths["pid"]),
        "log_path": str(paths["log"]),
        "enrolled_repos_count": len(repos),
        "enrolled_repos": repos,
        "hub_telemetry": aggregate_hub_state_s0(
            state_path=paths["state"],
            hub_dir=paths["dir"],
        ),
    }
    if repo_dir is not None:
        key = _normalize_repo_key(repo_dir)
        matched = next((r for r in repos if _normalize_repo_key(r.get("repo_dir", "")) == key), None)
        result["repo_enrolled"] = matched is not None
        result["repo_entry"] = matched
    return result


def _terminate_hub_pid(pid: int, lock_data: Mapping[str, Any] | None) -> bool:
    if pid <= 0 or pid == os.getpid():
        return False
    ok, reason = verify_process_ownership(
        pid,
        lock_data,
        identity_fn=get_process_identity,
    )
    if not ok:
        LOGGER.warning("Refusing to terminate hub PID %d: %s", pid, reason)
        return False
    try:
        import psutil  # type: ignore[import-untyped]

        psutil.Process(pid).terminate()
        return True
    except (ImportError, OSError, ValueError, RuntimeError) as exc:
        LOGGER.debug("psutil terminate failed for hub PID %s: %s", pid, exc)
    if os.name == "nt":
        return False
    try:
        sig = getattr(signal, "SIGTERM", signal.SIGINT)
        os.kill(pid, sig)
        return True
    except OSError:
        return False


def stop_hub(
    timeout: float = 5.0,
    *,
    state_path: Path | str | None = None,
    hub_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Gracefully stop the singleton multi-repo hub daemon."""
    timeout_val = _require_finite_float(timeout, "timeout")
    paths = resolve_hub_paths(state_path=state_path, hub_dir=hub_dir)
    paths["dir"].mkdir(parents=True, exist_ok=True)
    lock_check = inspect_pid_lock(paths["pid"])
    target_pid: int | None = int(lock_check.pid) if lock_check.is_active and lock_check.pid is not None else None
    lock_data: Mapping[str, Any] | None = lock_check.data if target_pid is not None else None

    if target_pid is None:
        try:
            from fractalpus.autopilot.native_hub_bridge import inspect_hub_pid_lock

            native_lock = inspect_hub_pid_lock(paths["pid"])
            if native_lock.get("active") and native_lock.get("pid"):
                target_pid = int(native_lock["pid"])
                lock_data = native_lock.get("data") if isinstance(native_lock.get("data"), Mapping) else None
        except (ImportError, OSError, ValueError, RuntimeError):
            pass

    if target_pid is None:
        try:
            paths["pid"].unlink(missing_ok=True)
        except OSError:
            pass
        try:
            paths["stop"].unlink(missing_ok=True)
        except OSError:
            pass
        return {
            "ok": True,
            "was_running": False,
            "stopped_pid": None,
            "status": "stopped",
        }
    try:
        paths["stop"].write_text(utc_iso(), encoding="utf-8")
    except OSError:
        pass

    deadline = time.monotonic() + max(0.5, timeout_val)
    while time.monotonic() < deadline:
        if not is_pid_alive(target_pid):
            break
        time.sleep(0.05)

    if is_pid_alive(target_pid):
        _terminate_hub_pid(target_pid, lock_data)
        term_deadline = time.monotonic() + 2.0
        while time.monotonic() < term_deadline:
            if not is_pid_alive(target_pid):
                break
            time.sleep(0.05)

    alive_after = is_pid_alive(target_pid)
    if not alive_after:
        try:
            paths["pid"].unlink(missing_ok=True)
        except OSError:
            pass
        try:
            paths["stop"].unlink(missing_ok=True)
        except OSError:
            pass

    return {
        "ok": not alive_after,
        "was_running": True,
        "stopped_pid": target_pid,
        "status": "stopped" if not alive_after else "stop_timeout",
    }


def _append_hub_log(log_path: Path, message: str) -> None:
    """Append a single timestamped line to ``autopilot_hub.log`` and flush immediately."""
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8", buffering=1) as fh:
            fh.write(f"[{utc_iso()}] {message}\n")
            fh.flush()
    except OSError as exc:
        LOGGER.debug("Failed to append hub log %s: %s", log_path, exc)


def _resolve_positive_float_env(name: str) -> float | None:
    raw = str(os.environ.get(name, "") or "").strip()
    if not raw:
        return None
    try:
        val = float(raw)
    except ValueError:
        return None
    if not math.isfinite(val) or val <= 0:
        return None
    return val


def start_hub_daemon(
    *,
    state_path: Path | str | None = None,
    hub_dir: Path | str | None = None,
    poll_interval: float = DEFAULT_BACKOFF_SCHEDULE[0],
    wait_timeout: float = 2.0,
) -> dict[str, Any]:
    """Ensure the single detached multi-repo hub daemon process is running.

    Serializes concurrent cold-boot callers on a dedicated ``.start.lock`` so
    exactly one detached hub process is spawned without deadlocking the child's
    ``_acquire_lock()`` on ``paths["lock"]``, and auto-recovers stale dead-PID
    lockfiles.
    """
    poll_interval_val = _require_finite_float(poll_interval, "poll_interval")
    wait_timeout_val = _require_finite_float(wait_timeout, "wait_timeout")
    paths = resolve_hub_paths(state_path=state_path, hub_dir=hub_dir)
    paths["dir"].mkdir(parents=True, exist_ok=True)
    stem = paths["state"].stem or "autopilot_hub"
    start_lock_path = paths["dir"] / f"{stem}.start.lock"

    with interprocess_file_lock(start_lock_path):
        pid_check = reclaim_stale_lockfile(paths["pid"])
        if pid_check.get("active_pid") is not None:
            existing_data = (pid_check.get("inspection") or {}).get("data") or {}
            return {
                "ok": True,
                "already_running": True,
                "background": True,
                "detached": True,
                "hub_mode": True,
                "hub_pid": int(pid_check["active_pid"]),
                "pid": int(pid_check["active_pid"]),
                "status": "running",
                "started_utc": str(existing_data.get("started_utc") or ""),
                "stale_pid_cleaned": bool(pid_check.get("reclaimed")),
                "pid_path": str(paths["pid"]),
                "state_path": str(paths["state"]),
                "log_path": str(paths["log"]),
            }

        stale_cleaned = bool(pid_check.get("reclaimed"))
        try:
            paths["stop"].unlink(missing_ok=True)
        except OSError:
            pass

        cmd = [
            windows_pythonw_executable(sys.executable),
            "-B",
            "-m",
            "fractalpus.cli",
            "autopilot",
            "hub-run",
            "--hub-state",
            str(paths["state"]),
            "--interval",
            str(max(0.05, poll_interval_val)),
        ]
        pkg_root = Path(__file__).resolve().parents[2]
        from fractalpus.autopilot.heartbeat_cells.watchdog_v2 import (
            spawn_detached_autopilot,
        )

        _append_hub_log(
            paths["log"],
            f"spawning detached hub daemon (stale_pid_cleaned={stale_cleaned}, state={paths['state']})",
        )
        proc, spawn_telemetry = spawn_detached_autopilot(
            cmd, cwd=pkg_root, silent_no_window=True
        )

        deadline = time.monotonic() + max(0.05, wait_timeout_val)
        winning_pid: int | None = None
        while time.monotonic() < deadline:
            check = inspect_pid_lock(paths["pid"])
            if check.is_active and check.pid is not None:
                winning_pid = int(check.pid)
                break
            if proc.poll() is not None:
                break
            time.sleep(0.025)

        exit_code = proc.poll()
        if winning_pid is not None:
            return {
                "ok": True,
                "already_running": winning_pid != int(proc.pid),
                "background": True,
                "detached": True,
                "hub_mode": True,
                "hub_pid": winning_pid,
                "pid": winning_pid,
                "status": "running",
                "stale_pid_cleaned": stale_cleaned,
                "pid_path": str(paths["pid"]),
                "state_path": str(paths["state"]),
                "log_path": str(paths["log"]),
                **spawn_telemetry,
            }

        if exit_code is not None and exit_code != 0:
            _append_hub_log(
                paths["log"],
                f"detached hub daemon exited early with code={exit_code} pid={proc.pid}",
            )
            return {
                "ok": False,
                "already_running": False,
                "background": True,
                "detached": True,
                "hub_mode": True,
                "hub_pid": int(proc.pid),
                "pid": int(proc.pid),
                "status": "failed",
                "exit_code": int(exit_code),
                "error": f"hub_exited_with_code_{exit_code}",
                "stale_pid_cleaned": stale_cleaned,
                "pid_path": str(paths["pid"]),
                "state_path": str(paths["state"]),
                "log_path": str(paths["log"]),
                **spawn_telemetry,
            }

        return {
            "ok": True,
            "already_running": False,
            "background": True,
            "detached": True,
            "hub_mode": True,
            "hub_pid": int(proc.pid),
            "pid": int(proc.pid),
            "status": "running",
            "stale_pid_cleaned": stale_cleaned,
            "pid_path": str(paths["pid"]),
            "state_path": str(paths["state"]),
            "log_path": str(paths["log"]),
            **spawn_telemetry,
        }


def write_hub_repo_heartbeat(
    repo_dir: Path | str,
    *,
    hub_pid: int,
    status: str,
    tick_count: int,
    last_tick_utc: str,
    duration_ms: float = 0.0,
    last_errors: Sequence[str] = (),
    active_subsystems: Sequence[str] | None = None,
    dry_run: bool = False,
) -> Path:
    """Atomically write per-repo `.ops/autopilot_daemon.json` heartbeat owned by the hub."""
    duration_val = _require_finite_float(duration_ms, "duration_ms")
    ops_dir = Path(repo_dir) / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    status_path = ops_dir / "autopilot_daemon.json"
    existing = _read_json(status_path, {})
    if not isinstance(existing, dict):
        existing = {}
    payload: dict[str, Any] = {
        **existing,
        "pid": int(hub_pid),
        "hub_pid": int(hub_pid),
        "hub_mode": True,
        "status": str(status),
        "last_tick_utc": str(last_tick_utc),
        "tick_count": int(tick_count),
        "duration_ms": round(duration_val, 3),
        "tick_latency_ms": round(duration_val, 3),
        "dry_run": bool(dry_run),
        "last_errors": list(last_errors)[-MAX_REPO_ERROR_HISTORY:],
    }
    if active_subsystems is not None:
        payload["active_subsystems"] = list(active_subsystems)
    return atomic_write_lockfile(status_path, payload)


class MultiRepoAutopilotHub:
    """Single-process round-robin autopilot hub serving N enrolled repositories."""

    def __init__(
        self,
        *,
        state_path: Path | str | None = None,
        hub_dir: Path | str | None = None,
        poll_interval: float = DEFAULT_BACKOFF_SCHEDULE[0],
        tick_fn: Callable[[Path, Mapping[str, Any]], dict[str, Any]] | None = None,
        repo_tick_timeout: float | None = None,
        use_adaptive_scheduler: bool = True,
        adaptive_scheduler: AdaptiveScheduler | None = None,
        game_state_probe: Callable[[], bool] | None = None,
        federation_hub_dir: Path | str | None = None,
        enable_rsi_flywheel: bool = True,
        enable_cross_repo_smartscript_sync: bool = True,
        headroom_broker: Any | None = None,
        quorum_heartbeats_provider: (
            Callable[[], Sequence[SupervisorHeartbeat | Mapping[str, Any]]] | None
        ) = None,
        quorum_size: int | None = None,
        min_quorum_epoch: int = 0,
        quorum_epoch: int = 1,
        quorum_fencing_token: int = 1,
        enforce_heartbeat_quorum: bool = False,
        max_rss_mb: float | None = None,
        max_age_seconds: float | None = None,
    ) -> None:
        self.paths = resolve_hub_paths(state_path=state_path, hub_dir=hub_dir)
        self.poll_interval = max(0.05, _require_finite_float(poll_interval, "poll_interval"))
        self._tick_fn = tick_fn
        self.repo_tick_timeout = (
            max(0.01, _require_finite_float(repo_tick_timeout, "repo_tick_timeout"))
            if repo_tick_timeout is not None
            else self._default_repo_tick_timeout()
        )
        self._explicit_repo_tick_timeout = repo_tick_timeout is not None or bool(
            str(os.environ.get("FRACTALPUS_HUB_REPO_TICK_TIMEOUT_S", "") or "").strip()
        )
        self.repo_tick_grace_s = self._default_repo_tick_grace_s()
        self.use_adaptive_scheduler = bool(use_adaptive_scheduler)
        resolved_probe = (
            game_state_probe if game_state_probe is not None else is_fullscreen_or_game_active
        )
        if adaptive_scheduler is not None:
            self._scheduler: AdaptiveScheduler | None = adaptive_scheduler
        elif self.use_adaptive_scheduler:
            self._scheduler = AdaptiveScheduler(
                backoff_schedule=IDLE_BACKOFF_SCHEDULE,
                game_state_probe=resolved_probe,
            )
        else:
            self._scheduler = None
        self.scheduler = self._scheduler
        self.last_priority_status: dict[str, Any] | None = None
        self.federation_hub_dir = (
            Path(federation_hub_dir).expanduser().resolve()
            if federation_hub_dir is not None
            else None
        )
        self.enable_rsi_flywheel = bool(enable_rsi_flywheel)
        self.enable_cross_repo_smartscript_sync = bool(enable_cross_repo_smartscript_sync)
        self.last_cross_repo_sync_receipt: dict[str, Any] | None = None
        self._stop_event = threading.Event()
        self._headroom_broker = headroom_broker
        self._next_due: dict[str, float] = {}
        self._repo_fault_streaks: dict[str, int] = {}
        self._last_served: dict[str, float] = {}
        self._repo_retry_after: dict[str, float] = {}
        self._fair_scheduler = MultiRepoFairScheduler()
        self._repo_in_flight: dict[str, threading.Thread] = {}
        self._repo_in_flight_state: dict[str, dict[str, Any]] = {}
        self._repo_in_flight_lock = threading.Lock()
        self._supervisors: dict[str, Any] = {}
        self._hub_pid = os.getpid()
        self._started_utc = utc_iso()
        self._started_monotonic = time.monotonic()
        self.max_rss_mb: float | None = (
            _require_finite_float(max_rss_mb, "max_rss_mb")
            if max_rss_mb is not None
            else _resolve_positive_float_env("FRACTALPUS_HUB_MAX_RSS_MB")
        )
        self.max_age_seconds: float | None = (
            _require_finite_float(max_age_seconds, "max_age_seconds")
            if max_age_seconds is not None
            else _resolve_positive_float_env("FRACTALPUS_HUB_MAX_AGE_SECONDS")
        )
        self._quorum_heartbeats_provider = quorum_heartbeats_provider
        self._quorum_size = quorum_size
        self._min_quorum_epoch = min_quorum_epoch
        self._quorum_epoch = quorum_epoch
        self._quorum_fencing_token = quorum_fencing_token
        self._enforce_heartbeat_quorum = bool(enforce_heartbeat_quorum)
        self.last_quorum_decision: QuorumGuardDecision | None = None

    def check_heartbeat_quorum(
        self,
        heartbeats: Sequence[SupervisorHeartbeat | Mapping[str, Any]] | None = None,
        *,
        now_utc: Any = None,
    ) -> QuorumGuardDecision:
        """Evaluate heartbeat quorum and split-brain safety for this hub instance."""
        hub_id = f"hub-{self._hub_pid}"
        resolved_heartbeats: Sequence[SupervisorHeartbeat | Mapping[str, Any]]
        use_local_heartbeat = False
        if heartbeats is not None:
            resolved_heartbeats = heartbeats
        elif self._quorum_heartbeats_provider is not None:
            try:
                resolved_heartbeats = self._quorum_heartbeats_provider()
            except Exception as exc:  # noqa: BLE001 — fail closed on provider failure
                LOGGER.warning("Heartbeat quorum provider failed for %s: %s", hub_id, exc)
                decision = evaluate_heartbeat_quorum(
                    [],
                    now_utc=now_utc,
                    min_epoch=self._min_quorum_epoch,
                    quorum_size=self._quorum_size,
                )
                self.last_quorum_decision = decision
                return decision
        else:
            use_local_heartbeat = True
            resolved_heartbeats = (
                SupervisorHeartbeat(
                    supervisor_id=hub_id,
                    epoch=self._quorum_epoch,
                    fencing_token=self._quorum_fencing_token,
                    observed_utc=utc_iso(),
                    is_primary=True,
                    role="primary",
                ),
            )

        decision = evaluate_heartbeat_quorum(
            resolved_heartbeats,
            now_utc=now_utc,
            min_epoch=self._min_quorum_epoch,
            quorum_size=self._quorum_size,
            candidate_primary_id=hub_id if use_local_heartbeat else None,
        )
        self.last_quorum_decision = decision
        return decision

    def _acquire_lock(self) -> bool:
        self.paths["dir"].mkdir(parents=True, exist_ok=True)
        with interprocess_file_lock(self.paths["lock"]):
            check = reclaim_stale_lockfile(self.paths["pid"])
            active = check.get("active_pid")
            if active is not None and int(active) != os.getpid():
                return False
            payload = build_pid_lock_payload(
                pid=os.getpid(),
                started_utc=self._started_utc,
                extra={"hub_mode": True, "state_path": str(self.paths["state"])},
            )
            atomic_write_lockfile(self.paths["pid"], payload)
            return True

    def _release_lock(self) -> None:
        try:
            check = inspect_pid_lock(self.paths["pid"])
            if check.pid == os.getpid():
                self.paths["pid"].unlink(missing_ok=True)
        except OSError:
            pass
        try:
            self.paths["stop"].unlink(missing_ok=True)
        except OSError:
            pass

    def _default_tick(self, repo_dir: Path, entry: Mapping[str, Any]) -> dict[str, Any]:
        # Optional Blood S0 native fast-path; always continue to Python supervisor
        # so Python-only subsystems (e.g. downstream_auto_upgrade) are never starved.
        fast = _try_blood_s0_tick(repo_dir, entry)

        key = _normalize_repo_key(repo_dir)
        sup = self._supervisors.get(key)
        if sup is None:
            # Lazy import to keep baseline resident RSS lean
            from fractalpus.autopilot.daemon_supervisor import (
                AutopilotDaemonSupervisor,
                resolve_preset_subsystems,
            )

            subsystems = entry.get("subsystems")
            preset = entry.get("preset")
            if subsystems is None and preset:
                subsystems = resolve_preset_subsystems(str(preset), None)
            subsystem_timeouts: dict[str, float] = {
                "disk_worktree_watchdog": 10.0,
                "downstream_auto_upgrade": 30.0,
            }
            raw_timeouts = entry.get("subsystem_timeouts")
            if isinstance(raw_timeouts, Mapping):
                for name, val in raw_timeouts.items():
                    if (
                        isinstance(name, str)
                        and not isinstance(val, bool)
                        and isinstance(val, (int, float))
                        and val > 0
                    ):
                        subsystem_timeouts[name] = float(val)
            sup = AutopilotDaemonSupervisor(
                repo_dir=repo_dir,
                interval_seconds=float(entry.get("interval") or 5.0),
                shifts_dir=entry.get("shifts_dir"),
                subsystems=subsystems,
                subsystem_timeouts=subsystem_timeouts,
                force_merge_train=bool(entry.get("force_merge_train", False)),
            )
            self._supervisors[key] = sup

        res = sup.tick(dry_run=bool(entry.get("dry_run", False)))
        sup_res: dict[str, Any] = res if isinstance(res, dict) else {"status": "running"}
        if fast is None:
            return sup_res

        merged_errors: list[str] = []
        for source in (fast, sup_res):
            errs = source.get("last_errors")
            if isinstance(errs, list):
                for err in errs:
                    err_s = str(err)
                    if err_s not in merged_errors:
                        merged_errors.append(err_s)

        fast_status = str(fast.get("status") or "running")
        sup_status = str(sup_res.get("status") or "running")
        degraded_states = {"degraded", "error", "failed"}
        merged_status = (
            "degraded"
            if merged_errors or fast_status in degraded_states or sup_status in degraded_states
            else "running"
        )
        return {
            **sup_res,
            "used_native": True,
            "native_tick": fast,
            "status": merged_status,
            "last_errors": merged_errors,
        }

    def _update_repo_telemetry(
        self,
        key: str,
        *,
        status: str,
        tick_count: int,
        last_tick_utc: str,
        errors: list[str],
    ) -> None:
        with interprocess_file_lock(self.paths["lock"]):
            registry = _load_registry(self.paths["state"])
            repos = registry.setdefault("repos", {})
            if key in repos and isinstance(repos[key], dict):
                repos[key]["status"] = status
                repos[key]["tick_count"] = tick_count
                repos[key]["last_tick_utc"] = last_tick_utc
                repos[key]["last_errors"] = errors[-MAX_REPO_ERROR_HISTORY:]
                repos[key]["updated_utc"] = utc_iso()
                _save_registry(self.paths["state"], registry)

    def _advance_repo_rsi_flywheel(
        self,
        repo_dir: Path,
        *,
        tick_count: int,
    ) -> dict[str, Any]:
        """Non-blockingly advance ``RSILoopStateV1`` for ``repo_dir`` (fail-open)."""
        t0 = time.perf_counter()
        try:
            from fractalpus.autopilot.tick_organ_wiring import (
                advance_rsi_flywheel_nonblocking,
            )

            return advance_rsi_flywheel_nonblocking(
                repo_dir,
                cycle_id=f"hub-tick-{tick_count}",
                detail={"source": "multi_repo_hub", "tick_count": int(tick_count)},
            )
        except Exception as exc:  # noqa: BLE001 — fail-open hub organ phase
            return {
                "ok": False,
                "state_path": str(repo_dir / ".ops" / "rsi" / "loop_state.json"),
                "phase": None,
                "generation": None,
                "error": f"{type(exc).__name__}: {exc}",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            }

    def _sync_enrolled_repos_smartscripts(
        self,
        repo_dirs: Sequence[Path],
        *,
        dry_run: bool = False,
        signing_key: str | None = None,
    ) -> dict[str, Any]:
        """Non-blockingly sync sanitized cross-repo SmartScripts across enrolled repos (fail-open)."""
        t0 = time.perf_counter()
        per_repo: list[dict[str, Any]] = []
        total_imported = 0
        total_skipped = 0
        total_tampered = 0
        total_violations = 0
        hub_dir_str = str(self.federation_hub_dir or "")
        try:
            from fractalpus.federation_v2.cross_repo_compounding_hub import (
                CrossRepoCompoundingHub,
            )

            hub = CrossRepoCompoundingHub(hub_dir=self.federation_hub_dir)
            hub_dir_str = str(hub.hub_dir)
            capsules_exist = hub.capsules_dir.is_dir()

            for repo_dir in repo_dirs:
                r0 = time.perf_counter()
                try:
                    enrolled = hub.is_repo_enrolled(repo_dir)
                    if not enrolled and not dry_run:
                        hub.enroll_repo(repo_dir)
                        enrolled = True
                    if dry_run or not enrolled or not capsules_exist:
                        per_repo.append(
                            {
                                "repo_dir": str(repo_dir),
                                "ok": True,
                                "enrolled": enrolled,
                                "imported_count": 0,
                                "skipped_duplicate_count": 0,
                                "rejected_tampered_count": 0,
                                "rejected_violations_count": 0,
                                "skipped_fast_path": True,
                                "latency_ms": round((time.perf_counter() - r0) * 1000.0, 3),
                            }
                        )
                        continue

                    report = hub.import_smartscript_capsules(
                        repo_dir,
                        signing_key=signing_key,
                        require_enrolled=True,
                    )
                    imp_n = len(report.imported)
                    skip_n = len(report.skipped_duplicate)
                    tamp_n = len(report.rejected_tampered)
                    viol_n = len(report.rejected_violations)
                    total_imported += imp_n
                    total_skipped += skip_n
                    total_tampered += tamp_n
                    total_violations += viol_n
                    per_repo.append(
                        {
                            "repo_dir": str(repo_dir),
                            "ok": bool(report.ok),
                            "enrolled": enrolled,
                            "imported_count": imp_n,
                            "skipped_duplicate_count": skip_n,
                            "rejected_tampered_count": tamp_n,
                            "rejected_violations_count": viol_n,
                            "skipped_fast_path": False,
                            "latency_ms": round((time.perf_counter() - r0) * 1000.0, 3),
                        }
                    )
                except Exception as exc:  # noqa: BLE001 — fail-open per repo
                    per_repo.append(
                        {
                            "repo_dir": str(repo_dir),
                            "ok": False,
                            "error": f"{type(exc).__name__}: {exc}",
                            "latency_ms": round((time.perf_counter() - r0) * 1000.0, 3),
                        }
                    )

            return {
                "ok": all(bool(item.get("ok")) for item in per_repo),
                "hub_dir": hub_dir_str,
                "synced_repos_count": len(per_repo),
                "total_imported": total_imported,
                "total_skipped_duplicate": total_skipped,
                "total_rejected_tampered": total_tampered,
                "total_rejected_violations": total_violations,
                "dry_run": bool(dry_run),
                "per_repo": per_repo,
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            }
        except Exception as exc:  # noqa: BLE001 — fail-open hub organ phase
            return {
                "ok": False,
                "hub_dir": hub_dir_str,
                "synced_repos_count": len(per_repo),
                "total_imported": total_imported,
                "total_skipped_duplicate": total_skipped,
                "total_rejected_tampered": total_tampered,
                "total_rejected_violations": total_violations,
                "dry_run": bool(dry_run),
                "per_repo": per_repo,
                "error": f"{type(exc).__name__}: {exc}",
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            }

    @staticmethod
    def _default_repo_tick_timeout() -> float:
        raw = str(os.environ.get("FRACTALPUS_HUB_REPO_TICK_TIMEOUT_S", "") or "").strip()
        if raw:
            try:
                val = float(raw)
                if math.isfinite(val):
                    return max(0.01, val)
            except ValueError:
                pass
        return 240.0

    @staticmethod
    def _default_repo_tick_grace_s() -> float:
        raw = str(os.environ.get("FRACTALPUS_HUB_REPO_TICK_GRACE_S", "") or "").strip()
        if raw:
            try:
                val = float(raw)
                if math.isfinite(val):
                    return max(0.01, val)
            except ValueError:
                pass
        return 0.25

    def _invoke_repo_tick_isolated(
        self,
        key: str,
        tick_fn: Callable[[Path, Mapping[str, Any]], dict[str, Any]],
        repo_dir: Path,
        entry: Mapping[str, Any],
        timeout_sec: float | None,
        *,
        explicit_timeout: bool = False,
    ) -> tuple[dict[str, Any] | None, BaseException | None, bool]:
        """Run ``tick_fn`` with non-blocking async isolation.

        Returns ``(result, error, timed_out)``.

        - When ``explicit_timeout`` is True (caller explicitly configured
          ``repo_tick_timeout``, ``entry["tick_timeout"]``, or env override),
          waits up to ``timeout_sec`` and reports ``TimeoutError`` on expiry.
        - In default mode, waits only up to ``self.repo_tick_grace_s`` (default
          ``1.0s``) so a slow repo tick never blocks the hub tick loop for 240s.
          If still running after the grace window, it continues in the tracked
          daemon thread and returns ``status="running_async"`` without latching
          ``degraded`` or spawning duplicate overlapping workers on later ticks.
          If an in-flight worker exceeds ``timeout_sec``, it reports
          ``TimeoutError``.
        """
        if timeout_sec is None:
            try:
                res = tick_fn(repo_dir, entry)
                return (res if isinstance(res, dict) else {"status": "running"}, None, False)
            except Exception as exc:  # noqa: BLE001 — isolated per repo
                return (None, exc, False)

        now_mono = time.monotonic()
        with self._repo_in_flight_lock:
            existing = self._repo_in_flight.get(key)
            existing_state = self._repo_in_flight_state.get(key)
            if existing is not None and not existing.is_alive():
                self._repo_in_flight.pop(key, None)
                self._repo_in_flight_state.pop(key, None)
                if existing_state is not None:
                    outcome_done = existing_state.get("outcome") or {}
                    if outcome_done.get("exc") is not None:
                        return (None, outcome_done["exc"], False)
                    if outcome_done.get("res") is not None:
                        return (outcome_done["res"], None, False)
            elif existing is not None and existing.is_alive():
                started_mono = (
                    float(existing_state.get("started_mono", now_mono))
                    if existing_state is not None
                    else now_mono
                )
                elapsed_s = max(0.0, now_mono - started_mono)
                if explicit_timeout or elapsed_s >= timeout_sec:
                    return (
                        None,
                        TimeoutError(f"previous repo tick still running (> {elapsed_s:.3f}s)"),
                        True,
                    )
                return (
                    {
                        "status": "running_async",
                        "in_flight": True,
                        "async_background": True,
                        "elapsed_ms": round(elapsed_s * 1000.0, 2),
                    },
                    None,
                    False,
                )

            outcome: dict[str, Any] = {"res": None, "exc": None}
            done_evt = threading.Event()
            state: dict[str, Any] = {
                "started_mono": now_mono,
                "outcome": outcome,
                "done": done_evt,
            }

            def _runner() -> None:
                try:
                    res = tick_fn(repo_dir, entry)
                    outcome["res"] = res if isinstance(res, dict) else {"status": "running"}
                except Exception as exc:  # noqa: BLE001 — isolated per repo
                    outcome["exc"] = exc
                finally:
                    done_evt.set()
                    if explicit_timeout:
                        with self._repo_in_flight_lock:
                            if self._repo_in_flight.get(key) is worker:
                                self._repo_in_flight.pop(key, None)
                            if self._repo_in_flight_state.get(key) is state:
                                self._repo_in_flight_state.pop(key, None)

            worker = threading.Thread(
                target=_runner,
                name=f"hub-tick-{Path(repo_dir).name}",
                daemon=True,
            )
            self._repo_in_flight[key] = worker
            self._repo_in_flight_state[key] = state
            worker.start()

        wait_budget = timeout_sec if explicit_timeout else min(timeout_sec, self.repo_tick_grace_s)
        done_evt.wait(timeout=wait_budget)
        if not done_evt.is_set() and worker.is_alive():
            if explicit_timeout:
                return (None, TimeoutError(f"repo tick exceeded {timeout_sec:.3f}s"), True)
            elapsed_ms = round(max(0.0, time.monotonic() - now_mono) * 1000.0, 2)
            return (
                {
                    "status": "running_async",
                    "in_flight": True,
                    "async_background": True,
                    "started_async": True,
                    "elapsed_ms": elapsed_ms,
                },
                None,
                False,
            )
        with self._repo_in_flight_lock:
            if self._repo_in_flight.get(key) is worker:
                self._repo_in_flight.pop(key, None)
            if self._repo_in_flight_state.get(key) is state:
                self._repo_in_flight_state.pop(key, None)
        if outcome["exc"] is not None:
            return (None, outcome["exc"], False)
        return (outcome["res"], None, False)

    def run_once(self) -> list[dict[str, Any]]:
        """Execute one due round-robin pass across all enrolled repositories with fault isolation."""
        if self._tick_fn is None:
            prune_res = prune_stale_repos(state_path=self.paths["state"], hub_dir=self.paths["dir"])
            if prune_res.get("pruned_count"):
                for raw_pruned in prune_res.get("pruned_repos", ()):
                    pruned_key = _normalize_repo_key(raw_pruned)
                    self._supervisors.pop(pruned_key, None)
                    self._next_due.pop(pruned_key, None)
        repos = list_enrolled_repos(state_path=self.paths["state"], hub_dir=self.paths["dir"])
        active_keys = {_normalize_repo_key(r["repo_dir"]) for r in repos if r.get("repo_dir")}
        # Prune cached supervisors and fault streaks for unenrolled repos to free RAM
        for stale_key in list(self._supervisors.keys()):
            if stale_key not in active_keys:
                self._supervisors.pop(stale_key, None)
                self._next_due.pop(stale_key, None)
                self._repo_fault_streaks.pop(stale_key, None)
        for stale_key in list(self._repo_fault_streaks.keys()):
            if stale_key not in active_keys:
                self._repo_fault_streaks.pop(stale_key, None)
        for stale_key in list(self._last_served.keys()):
            if stale_key not in active_keys:
                self._last_served.pop(stale_key, None)
        for stale_key in list(self._repo_retry_after.keys()):
            if stale_key not in active_keys:
                self._repo_retry_after.pop(stale_key, None)
        self._fair_scheduler.prune_unenrolled(active_keys)

        now = time.monotonic()
        repos = self._fair_scheduler.order_repos(
            [r for r in repos if r.get("repo_dir")],
            key_fn=_normalize_repo_key,
            now=now,
        )
        receipts: list[dict[str, Any]] = []
        ticked_repo_dirs: list[Path] = []
        tick_fn = self._tick_fn or self._default_tick
        state_lock = threading.Lock()

        quorum_decision = self.check_heartbeat_quorum()
        if not quorum_decision.granted and (
            self._quorum_heartbeats_provider is not None
            or self._enforce_heartbeat_quorum
        ):
            LOGGER.warning(
                "Hub heartbeat quorum blocked (reason=%s, split_brain=%s)",
                quorum_decision.reason,
                quorum_decision.split_brain_detected,
            )
            return [
                {
                    "repo_dir": None,
                    "status": "quorum_blocked",
                    "granted": False,
                    "split_brain_detected": quorum_decision.split_brain_detected,
                    "reason": quorum_decision.reason,
                    "quorum_decision": quorum_decision.to_dict(),
                }
            ]

        due_entries: list[tuple[dict[str, Any], Path, str, float]] = []
        for entry in repos:
            if self._stop_event.is_set() or self.paths["stop"].is_file():
                break
            raw_repo = entry.get("repo_dir")
            if not raw_repo:
                continue
            repo_dir = Path(str(raw_repo))
            key = _normalize_repo_key(repo_dir)
            interval = max(0.05, float(entry.get("interval") or 5.0))
            due_at = self._next_due.get(key, 0.0)
            if now < due_at:
                continue
            due_entries.append((entry, repo_dir, key, interval))

        def _process_repo_entry(
            item: tuple[dict[str, Any], Path, str, float],
        ) -> tuple[Path, dict[str, Any]] | None:
            entry, repo_dir, key, interval = item
            if self._stop_event.is_set() or self.paths["stop"].is_file():
                return None

            tick_count = int(entry.get("tick_count") or 0) + 1
            errors = list(entry.get("last_errors") or [])[-MAX_REPO_ERROR_HISTORY:]
            started = time.perf_counter()
            tick_utc = utc_iso()
            status = "running"
            timed_out = False

            raw_timeout = entry.get("tick_timeout")
            explicit_timeout = raw_timeout is not None or self._explicit_repo_tick_timeout
            effective_timeout: float | None = (
                max(0.01, float(raw_timeout))
                if raw_timeout is not None
                else self.repo_tick_timeout
            )

            res, tick_exc, timed_out = self._invoke_repo_tick_isolated(
                key,
                tick_fn,
                repo_dir,
                entry,
                effective_timeout,
                explicit_timeout=explicit_timeout,
            )
            if tick_exc is not None:
                status = "degraded"
                errors.append(f"{type(tick_exc).__name__}: {tick_exc}")
                errors = errors[-MAX_REPO_ERROR_HISTORY:]
                if timed_out:
                    LOGGER.warning("Hub fault-isolated timeout for repo %s: %s", repo_dir, tick_exc)
                else:
                    LOGGER.exception("Hub fault-isolated tick error for repo %s", repo_dir)
            else:
                tick_errors = res.get("last_errors") if isinstance(res, dict) else None
                if isinstance(tick_errors, list) and tick_errors:
                    status = "degraded"
                    for err in tick_errors:
                        errors.append(str(err))
                    errors = errors[-MAX_REPO_ERROR_HISTORY:]
                else:
                    raw_status = str(res.get("status") or "running") if isinstance(res, dict) else "running"
                    if raw_status in {"degraded", "error", "failed"}:
                        status = "degraded"
                    elif raw_status in {"healthy", "running_async"}:
                        status = raw_status
                    else:
                        status = "running"

            retry_after_s = 0.0
            rl_429 = 0
            ram_bp = False
            if isinstance(res, dict):
                try:
                    retry_after_s = max(
                        0.0,
                        float(res.get("retry_after_seconds") or res.get("retry_after_s") or 0.0),
                    )
                except (ValueError, TypeError):
                    retry_after_s = 0.0
                try:
                    rl_429 = int(
                        res.get("rate_limit_429_count")
                        or (1 if res.get("rate_limit_429") or res.get("status_code") == 429 else 0)
                    )
                except (ValueError, TypeError):
                    rl_429 = 0
                ram_bp = bool(res.get("ram_backpressure") or res.get("should_backpressure"))

            with state_lock:
                if status != "degraded":
                    self._repo_fault_streaks.pop(key, None)
                    fault_streak = 0
                    next_delay = interval
                else:
                    fault_streak = int(self._repo_fault_streaks.get(key, 0)) + 1
                    self._repo_fault_streaks[key] = fault_streak
                    next_delay = interval * (2 ** min(fault_streak, 4))
                    if timed_out and effective_timeout is not None:
                        next_delay = max(next_delay, effective_timeout)

                if retry_after_s > 0.0:
                    next_delay = max(next_delay, retry_after_s)
                    self._repo_retry_after[key] = retry_after_s
                else:
                    self._repo_retry_after.pop(key, None)

                arb: Any = None
                if self._headroom_broker is not None:
                    try:
                        arb = self._headroom_broker.arbitrate(
                            key,
                            repo_path=str(repo_dir),
                            retry_after_seconds=retry_after_s,
                            rate_limit_429_count=rl_429,
                        )
                        if arb is not None and getattr(arb, "should_backpressure", False):
                            next_delay = max(
                                next_delay,
                                interval * float(getattr(arb, "pacing_multiplier", 1.0) or 1.0),
                            )
                            ram_bp = True
                    except Exception as exc:  # noqa: BLE001 — fail-open headroom arbitration
                        LOGGER.warning("Headroom broker arbitration failed for %s: %s", repo_dir, exc)
                        arb = None

                served_at = time.monotonic()
                self._last_served[key] = served_at
                pacing_mult = (
                    float(getattr(arb, "pacing_multiplier", 1.0) or 1.0)
                    if arb is not None
                    else 1.0
                )
                fair_decision = self._fair_scheduler.record_served(
                    key,
                    now=served_at,
                    retry_after_s=retry_after_s,
                    rate_limit_429_count=rl_429,
                    ram_backpressure=ram_bp,
                    pacing_multiplier=pacing_mult,
                )

            rsi_flywheel_receipt: dict[str, Any] | None = None
            if self.enable_rsi_flywheel:
                rsi_flywheel_receipt = self._advance_repo_rsi_flywheel(
                    repo_dir,
                    tick_count=tick_count,
                )

            duration_ms = (time.perf_counter() - started) * 1000.0
            with state_lock:
                self._next_due[key] = time.monotonic() + next_delay

            try:
                write_hub_repo_heartbeat(
                    repo_dir,
                    hub_pid=self._hub_pid,
                    status=status,
                    tick_count=tick_count,
                    last_tick_utc=tick_utc,
                    duration_ms=duration_ms,
                    last_errors=errors,
                    active_subsystems=entry.get("subsystems"),
                    dry_run=bool(entry.get("dry_run", False)),
                )
            except (OSError, ValueError, TypeError) as exc:
                LOGGER.warning("Failed to write hub heartbeat for %s: %s", repo_dir, exc)

            try:
                with state_lock:
                    self._update_repo_telemetry(
                        key,
                        status=status,
                        tick_count=tick_count,
                        last_tick_utc=tick_utc,
                        errors=errors,
                    )
            except (OSError, ValueError, TypeError) as exc:
                LOGGER.warning("Failed to update hub registry for %s: %s", repo_dir, exc)

            repo_receipt: dict[str, Any] = {
                "repo_dir": str(repo_dir),
                "status": status,
                "tick_count": tick_count,
                "duration_ms": round(duration_ms, 3),
                "error_count": len(errors),
                "fault_streak": fault_streak,
                "backoff_active": fault_streak > 0,
                "next_delay_s": round(next_delay, 3),
                "timed_out": timed_out,
                "retry_after_seconds": round(retry_after_s, 3),
                "rate_limit_429_count": rl_429,
                "backpressure_active": bool(ram_bp or retry_after_s > 0.0 or rl_429 > 0),
                **fair_decision.to_receipt_fields(),
            }
            if arb is not None:
                repo_receipt["headroom_pressure_level"] = getattr(arb, "pressure_level", None)
                repo_receipt["pacing_multiplier"] = getattr(arb, "pacing_multiplier", 1.0)
            if rsi_flywheel_receipt is not None:
                repo_receipt["rsi_flywheel"] = rsi_flywheel_receipt
            return (repo_dir, repo_receipt)

        if len(due_entries) == 1:
            one_result = _process_repo_entry(due_entries[0])
            if one_result is not None:
                ticked_repo_dirs.append(one_result[0])
                receipts.append(one_result[1])
        elif len(due_entries) > 1:
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=len(due_entries),
                thread_name_prefix="hub-repo-tick",
            ) as executor:
                for out in executor.map(_process_repo_entry, due_entries):
                    if out is not None:
                        ticked_repo_dirs.append(out[0])
                        receipts.append(out[1])

        if receipts and self.enable_cross_repo_smartscript_sync:
            sync_receipt = self._sync_enrolled_repos_smartscripts(ticked_repo_dirs)
            self.last_cross_repo_sync_receipt = sync_receipt
            for item in receipts:
                item["cross_repo_smartscript_sync"] = sync_receipt

        if receipts:
            if self._scheduler is not None:
                self._scheduler.record_activity()
            # Post-tick memory hygiene
            gc.collect()
        elif self._scheduler is not None:
            self._scheduler.record_idle()
        return receipts

    def should_recycle(
        self,
        *,
        rss_mb: float | None = None,
        age_seconds: float | None = None,
    ) -> tuple[bool, str | None]:
        """Return ``(True, reason)`` if RSS or age exceeds configured recycle threshold."""
        if self.max_rss_mb is not None and self.max_rss_mb > 0:
            measured_rss = rss_mb if rss_mb is not None else get_process_rss_mb(self._hub_pid)
            if measured_rss is not None and measured_rss >= self.max_rss_mb:
                return (True, f"rss_exceeded:{measured_rss:.1f}>={self.max_rss_mb:.1f}")
        if self.max_age_seconds is not None and self.max_age_seconds > 0:
            measured_age = (
                age_seconds
                if age_seconds is not None
                else max(0.0, time.monotonic() - self._started_monotonic)
            )
            if measured_age >= self.max_age_seconds:
                return (True, f"age_exceeded:{measured_age:.1f}>={self.max_age_seconds:.1f}")
        return (False, None)

    def _checkpoint_for_recycle(self, reason: str, *, cycles: int) -> None:
        """Persist hub state cleanly on self-recycle without dropping active leases."""
        try:
            with interprocess_file_lock(self.paths["lock"]):
                registry = _load_registry(self.paths["state"])
                registry["last_recycle_utc"] = utc_iso()
                registry["last_recycle_reason"] = str(reason)
                registry["last_recycle_pid"] = self._hub_pid
                registry["last_recycle_cycles"] = int(cycles)
                _save_registry(self.paths["state"], registry)
        except (OSError, ValueError, TypeError) as exc:
            LOGGER.warning("Failed to checkpoint hub state for recycle: %s", exc)

    def run_forever(self, *, max_cycles: int | None = None) -> dict[str, Any]:
        """Acquire singleton hub PID lock and run the round-robin loop until stopped."""
        from fractalpus.autopilot.daemon_supervisor import (
            apply_windows_background_priority,
            install_daemon_silent_subprocess_guard,
        )

        install_daemon_silent_subprocess_guard()
        self.last_priority_status = apply_windows_background_priority()

        if not self._acquire_lock():
            _append_hub_log(
                self.paths["log"],
                f"hub start skipped: already running (pid={self._hub_pid})",
            )
            return {
                "ok": True,
                "already_running": True,
                "status": "already_running",
                "hub_pid": None,
            }

        _append_hub_log(
            self.paths["log"],
            f"hub started (pid={self._hub_pid}, state={self.paths['state']}, "
            f"poll_interval={self.poll_interval}, max_rss_mb={self.max_rss_mb}, "
            f"max_age_seconds={self.max_age_seconds})",
        )

        def _handle_stop(_signum: int, _frame: Any) -> None:
            self._stop_event.set()
            if self._scheduler is not None:
                self._scheduler.stop(reason="signal")

        for sig_name in ("SIGTERM", "SIGINT"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                try:
                    signal.signal(sig, _handle_stop)
                except (ValueError, OSError):
                    pass

        cycles = 0
        recycled = False
        recycle_reason: str | None = None
        try:
            while not self._stop_event.is_set():
                if self.paths["stop"].is_file():
                    if self._scheduler is not None:
                        self._scheduler.stop(reason="stop_file")
                    break
                self.run_once()
                cycles += 1
                should_rec, rec_reason = self.should_recycle()
                if should_rec and rec_reason:
                    recycled = True
                    recycle_reason = rec_reason
                    self._checkpoint_for_recycle(rec_reason, cycles=cycles)
                    _append_hub_log(
                        self.paths["log"],
                        f"hub recycling cleanly (pid={self._hub_pid}, cycles={cycles}, reason={rec_reason})",
                    )
                    if self._scheduler is not None:
                        self._scheduler.stop(reason=rec_reason)
                    break
                if max_cycles is not None and cycles >= max_cycles:
                    break
                if self.use_adaptive_scheduler and self._scheduler is not None:
                    wake = self._scheduler.wait()
                    if wake.stopped:
                        break
                else:
                    self._stop_event.wait(timeout=self.poll_interval)
        finally:
            self._release_lock()
            _append_hub_log(
                self.paths["log"],
                f"hub stopped (pid={self._hub_pid}, cycles={cycles}, recycled={recycled})",
            )

        result: dict[str, Any] = {
            "ok": True,
            "status": "recycled" if recycled else "stopped",
            "recycled": recycled,
            "recycle_reason": recycle_reason,
            "hub_pid": self._hub_pid,
            "cycles": cycles,
            "use_adaptive_scheduler": self.use_adaptive_scheduler,
            "priority_status": self.last_priority_status,
        }
        if self._scheduler is not None:
            snap = self._scheduler.snapshot()
            result["current_interval"] = snap.get("current_interval")
            result["idle_streak"] = snap.get("idle_streak")
            result["throttled"] = snap.get("throttled")
            result["scheduler"] = snap
        return result

    def run_fleet_playbooks_pass(
        self,
        *,
        playbooks: Sequence[str] | None = None,
        dry_run: bool = False,
        federation_hub_dir: Path | str | None = None,
        airgap: bool = False,
        governor: Any | None = None,
        sleep_fn: Any | None = None,
    ) -> dict[str, Any]:
        """Run fleet playbooks across this hub's enrolled repositories."""
        return run_hub_fleet_playbooks(
            state_path=self.paths["state"],
            hub_dir=self.paths["dir"],
            playbooks=playbooks,
            dry_run=dry_run,
            federation_hub_dir=federation_hub_dir,
            airgap=airgap,
            governor=governor,
            sleep_fn=sleep_fn,
        )


def run_hub_fleet_playbooks(
    *,
    repos: Sequence[Path | str | Mapping[str, Any]] | None = None,
    state_path: Path | str | None = None,
    hub_dir: Path | str | None = None,
    playbooks: Sequence[str] | None = None,
    dry_run: bool = False,
    federation_hub_dir: Path | str | None = None,
    airgap: bool = False,
    governor: Any | None = None,
    sleep_fn: Any | None = None,
) -> dict[str, Any]:
    """Run multi-repo fleet playbooks for enrolled hub repos with Federation v2 hub status."""
    from fractalpus.autopilot.multi_repo_playbooks import run_fleet_playbooks
    from fractalpus.federation_v2.hub import hub_status, run_federated_fleet_playbooks

    target_repos: Sequence[Path | str | Mapping[str, Any]] = (
        list_enrolled_repos(state_path=state_path, hub_dir=hub_dir) if repos is None else repos
    )
    report = run_federated_fleet_playbooks(
        target_repos,
        playbooks=playbooks,
        dry_run=dry_run,
        hub_dir=federation_hub_dir,
        airgap=airgap,
        governor=governor,
        sleep_fn=sleep_fn,
    )
    if not isinstance(report, Mapping):
        report = run_fleet_playbooks(
            target_repos,
            playbooks=playbooks,
            dry_run=dry_run,
            governor=governor,
            sleep_fn=sleep_fn,
        )
    result = dict(report) if isinstance(report, Mapping) else {"report": report}
    if "federation_hub" not in result:
        result["federation_hub"] = hub_status(hub_dir=federation_hub_dir, airgap=airgap).to_dict()
    return result
