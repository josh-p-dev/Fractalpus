"""Python bridge for native Blood S0 autopilot worktree-scan and autopilot-tick.

Pure Python 3.10+ stdlib plus internal Fractalpus helpers. Enforces strict
fail-closed JSON/schema validation and honestly falls back to the Python
``DiskWorktreeWatchdog`` reference implementation when the native binary is
missing, disabled, times out, fails, or returns malformed/invalid output.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import subprocess
import sys
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from fractalpus.autopilot.disk_worktree_watchdog import (
    DEFAULT_MIN_AGE_SECONDS,
    DiskWorktreeWatchdog,
    collect_active_shift_worktree_info,
)
from fractalpus.native_cutover.blood_path import locate_fractalpus_native
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

SCHEMA_VERSION = "1.0"
NATIVE_BACKEND = "native_blood_s0"
FALLBACK_BACKEND = "python_fallback"
DEFAULT_PROTECTED_BRANCHES: tuple[str, ...] = ("main", "master")
_RETIRED_SHIFT_STATUSES: frozenset[str] = frozenset(
    {"retired", "archived", "completed", "closed", "done"}
)
_SHA256_CHUNK_SIZE = 65536


def _is_existing_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _file_sha256(path: Path | None) -> str | None:
    if path is None:
        return None
    digest = hashlib.sha256()
    try:
        with path.open("rb") as fh:
            while chunk := fh.read(_SHA256_CHUNK_SIZE):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"disallowed JSON constant: {value}")


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_finite_number(value: Any) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    return math.isfinite(float(value))


def _is_non_negative_finite_number(value: Any) -> bool:
    return _is_finite_number(value) and float(value) >= 0.0


def _normalize_protected_branches(protected_branches: Iterable[str]) -> tuple[str, ...]:
    return tuple(str(b).strip() for b in protected_branches if str(b).strip())


def _normalize_active_paths(active_worktree_paths: Iterable[str | Path]) -> tuple[str, ...]:
    return tuple(str(p).strip() for p in active_worktree_paths if str(p).strip())


def _validate_worktree_record(record: Any, index: int) -> str | None:
    if not isinstance(record, dict):
        return f"worktrees[{index}]_not_object"
    for str_key in ("path", "head", "branch"):
        if not isinstance(record.get(str_key), str):
            return f"worktrees[{index}].{str_key}_not_str"
    for bool_key in ("is_main", "is_dirty", "is_merged", "exists", "is_locked"):
        if not isinstance(record.get(bool_key), bool):
            return f"worktrees[{index}].{bool_key}_not_bool"
    age_seconds = record.get("age_seconds")
    if age_seconds is not None and not _is_non_negative_finite_number(age_seconds):
        return f"worktrees[{index}].age_seconds_invalid"
    protected_reason = record.get("protected_reason")
    if protected_reason is not None and not isinstance(protected_reason, str):
        return f"worktrees[{index}].protected_reason_invalid"
    return None


def _validate_worktree_scan_payload(data: Any) -> str | None:
    if not isinstance(data, dict):
        return "root_not_object"
    if data.get("schema_version") != SCHEMA_VERSION:
        return "schema_version_mismatch"
    if data.get("backend") != NATIVE_BACKEND:
        return "backend_mismatch"
    if data.get("ok") is not True:
        return "ok_not_true"
    for str_key in ("repo_path", "base_ref", "base_head"):
        if not isinstance(data.get(str_key), str):
            return f"{str_key}_not_str"
    total_worktrees = data.get("total_worktrees")
    if not _is_strict_int(total_worktrees) or total_worktrees < 0:
        return "total_worktrees_invalid"
    candidates = data.get("stale_merged_candidates")
    if not isinstance(candidates, list) or not all(isinstance(item, str) for item in candidates):
        return "stale_merged_candidates_invalid"
    skipped = data.get("skipped_protected")
    if not isinstance(skipped, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in skipped.items()
    ):
        return "skipped_protected_invalid"
    worktrees = data.get("worktrees")
    if not isinstance(worktrees, list):
        return "worktrees_not_list"
    for idx, rec in enumerate(worktrees):
        err = _validate_worktree_record(rec, idx)
        if err is not None:
            return err
    if not _is_non_negative_finite_number(data.get("elapsed_ms")):
        return "elapsed_ms_invalid"
    if not _is_finite_number(data.get("epoch_sec")):
        return "epoch_sec_invalid"
    return None


def _validate_autopilot_tick_payload(data: Any) -> str | None:
    if not isinstance(data, dict):
        return "root_not_object"
    if data.get("ok") is not True:
        return "ok_not_true"
    if data.get("schema_version") != SCHEMA_VERSION:
        return "schema_version_mismatch"
    if data.get("backend") != NATIVE_BACKEND:
        return "backend_mismatch"
    if not isinstance(data.get("dry_run"), bool):
        return "dry_run_not_bool"
    if not isinstance(data.get("heartbeat"), dict):
        return "heartbeat_not_object"
    hygiene = data.get("worktree_hygiene")
    hygiene_err = _validate_worktree_scan_payload(hygiene)
    if hygiene_err is not None:
        return f"worktree_hygiene.{hygiene_err}"
    if not _is_non_negative_finite_number(data.get("elapsed_ms")):
        return "elapsed_ms_invalid"
    if not _is_finite_number(data.get("epoch_sec")):
        return "epoch_sec_invalid"
    return None


def resolve_autopilot_native_bin(
    native_bin: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> Path | None:
    """Resolve the native Blood autopilot binary path (fail-closed for explicit paths)."""
    if native_bin is not None:
        candidate = Path(native_bin).expanduser()
        return candidate if _is_existing_file(candidate) else None

    for env_key in ("FRACTALPUS_AUTOPILOT_BIN", "FRACTALPUS_NATIVE_BIN"):
        raw = os.environ.get(env_key, "").strip()
        if raw:
            candidate = Path(raw).expanduser()
            if _is_existing_file(candidate):
                return candidate

    located = locate_fractalpus_native(repo_root=repo_root)
    if located is not None and _is_existing_file(located):
        return located
    return None


def _python_worktree_scan(
    repo_root: Path,
    *,
    shifts_dir: Path | None,
    base_ref: str,
    min_age_seconds: float,
    protected_branches: tuple[str, ...],
    active_worktree_paths: tuple[str, ...],
    now_sec: float | None,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    watchdog = DiskWorktreeWatchdog(
        repo_root,
        protected_branches=protected_branches,
        active_worktree_paths=active_worktree_paths,
        min_age_seconds=min_age_seconds,
        shifts_dir=shifts_dir,
    )
    records = watchdog.list_worktrees(base_ref=base_ref)
    base_head = watchdog._resolve_ref(base_ref)

    stale_candidates: list[str] = []
    skipped_protected: dict[str, str] = {}
    worktrees_payload: list[dict[str, Any]] = []
    for rec in records:
        if rec.protected_reason is not None:
            skipped_protected[rec.path] = rec.protected_reason
        else:
            stale_candidates.append(rec.path)
        worktrees_payload.append(
            {
                "path": rec.path,
                "head": rec.head,
                "branch": rec.branch,
                "is_main": rec.is_main,
                "is_dirty": rec.is_dirty,
                "is_merged": rec.is_merged,
                "exists": rec.exists,
                "is_locked": rec.is_locked,
                "age_seconds": rec.age_seconds,
                "protected_reason": rec.protected_reason,
            }
        )

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    epoch_sec = float(now_sec) if now_sec is not None else time.time()
    return {
        "ok": True,
        "schema_version": SCHEMA_VERSION,
        "backend": FALLBACK_BACKEND,
        "repo_path": str(repo_root),
        "base_ref": base_ref,
        "base_head": base_head,
        "total_worktrees": len(worktrees_payload),
        "stale_merged_candidates": stale_candidates,
        "skipped_protected": skipped_protected,
        "worktrees": worktrees_payload,
        "elapsed_ms": elapsed_ms,
        "epoch_sec": epoch_sec,
    }


def _collect_shift_card_paths(shifts_dir: Path) -> list[Path]:
    if not shifts_dir.is_dir():
        return []
    cards: list[Path] = []
    try:
        entries = list(shifts_dir.iterdir())
    except OSError:
        return []
    for entry in entries:
        if entry.name == "archive":
            continue
        if entry.name == "active" and entry.is_dir():
            try:
                for active_entry in entry.iterdir():
                    if active_entry.is_file() and active_entry.suffix == ".json":
                        cards.append(active_entry)
            except OSError:
                continue
        elif entry.is_file() and entry.suffix == ".json":
            cards.append(entry)
        elif entry.is_dir():
            for name in ("card.json", "pcp_card.json"):
                candidate = entry / name
                if candidate.is_file():
                    cards.append(candidate)
                    break
    return cards


def _python_heartbeat_summary(
    repo_root: Path,
    *,
    shifts_dir: Path,
    nudge_sec: float,
    rescue_sec: float,
    now_sec: float | None,
) -> dict[str, Any]:
    """Read-only shift scan summary for fallback mode (never mutates inbox/state)."""
    effective_now = float(now_sec) if now_sec is not None else time.time()
    scanned_cards = 0
    waiting_parents_protected = 0
    standing_by_protected = 0
    nudged_120s = 0
    alerted_240s = 0
    actions: list[dict[str, Any]] = []

    active_paths, active_branches = collect_active_shift_worktree_info(
        repo_root,
        shifts_dir=shifts_dir,
    )

    for card_path in _collect_shift_card_paths(shifts_dir):
        try:
            data = json.loads(card_path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError, TypeError):
            continue
        if not isinstance(data, dict):
            continue
        scanned_cards += 1
        if data.get("retired") is True or data.get("active") is False:
            continue
        status = str(data.get("status") or "active").strip().lower()
        if status in _RETIRED_SHIFT_STATUSES:
            continue
        if data.get("waiting_on_children") is True or status in {"waiting", "waiting_on_children"}:
            waiting_parents_protected += 1
            continue
        if status in {"standing_by", "standby", "parked"}:
            standing_by_protected += 1
            continue

        last_ts = data.get("last_heartbeat_epoch")
        if last_ts is None:
            last_ts = data.get("last_beat_sec")
        if _is_finite_number(last_ts):
            age = max(0.0, effective_now - float(last_ts))
            shift_id = str(data.get("shift_id") or data.get("id") or card_path.stem)
            if age >= float(rescue_sec):
                alerted_240s += 1
                actions.append({"shift_id": shift_id, "action": "rescue_alert", "age_sec": age})
            elif age >= float(nudge_sec):
                nudged_120s += 1
                actions.append({"shift_id": shift_id, "action": "nudge", "age_sec": age})

    return {
        "ok": True,
        "scanned_cards": scanned_cards,
        "waiting_parents_protected": waiting_parents_protected,
        "standing_by_protected": standing_by_protected,
        "nudged_120s": nudged_120s,
        "alerted_240s": alerted_240s,
        "false_reaps": 0,
        "actions": actions,
        "active_worktree_count": len(active_paths),
        "active_branch_count": len(active_branches),
    }


def _invoke_native_json(
    cmd: list[str],
    *,
    timeout_s: float,
) -> tuple[dict[str, Any] | None, str | None, float]:
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except subprocess.TimeoutExpired:
        return None, "timeout", (time.perf_counter() - t0) * 1000.0
    except OSError as exc:
        return None, f"os_error:{type(exc).__name__}", (time.perf_counter() - t0) * 1000.0

    wall_ms = (time.perf_counter() - t0) * 1000.0
    if proc.returncode != 0:
        return None, f"nonzero_exit:{proc.returncode}", wall_ms

    try:
        parsed = json.loads(proc.stdout, parse_constant=_reject_json_constant)
    except (ValueError, TypeError):
        return None, "malformed_json", wall_ms

    if not isinstance(parsed, dict):
        return None, "schema_mismatch:root_not_object", wall_ms
    return parsed, None, wall_ms


def run_native_worktree_scan(
    repo_root: str | Path,
    *,
    shifts_dir: str | Path | None = None,
    base_ref: str = "HEAD",
    min_age_seconds: float = DEFAULT_MIN_AGE_SECONDS,
    protected_branches: Iterable[str] = DEFAULT_PROTECTED_BRANCHES,
    active_worktree_paths: Iterable[str | Path] = (),
    now_sec: float | None = None,
    ancestry_cache_path: str | Path | None = None,
    native_bin: str | Path | None = None,
    timeout_s: float = 5.0,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Run native Blood ``worktree-scan`` with strict validation and Python fallback."""
    root = Path(repo_root).resolve()
    resolved_shifts = Path(shifts_dir).expanduser() if shifts_dir is not None else None
    resolved_ancestry_cache = (
        Path(ancestry_cache_path).expanduser() if ancestry_cache_path is not None else None
    )
    branches = _normalize_protected_branches(protected_branches)
    active_paths = _normalize_active_paths(active_worktree_paths)

    resolved: Path | None = None
    binary_sha256: str | None = None
    fallback_reason: str | None = None
    native_wall_ms: float | None = None

    if not prefer_native:
        fallback_reason = "prefer_native_disabled"
    else:
        resolved = resolve_autopilot_native_bin(native_bin=native_bin, repo_root=root)
        if resolved is None:
            fallback_reason = "binary_not_found"
        else:
            binary_sha256 = _file_sha256(resolved)
            cmd = [str(resolved), "worktree-scan", "--repo-path", str(root)]
            if resolved_shifts is not None:
                cmd.extend(["--shifts-dir", str(resolved_shifts)])
            cmd.extend(["--base-ref", str(base_ref), "--min-age-sec", str(min_age_seconds)])
            for branch in branches:
                cmd.extend(["--protected-branch", branch])
            for active_path in active_paths:
                cmd.extend(["--active-path", active_path])
            if now_sec is not None:
                cmd.extend(["--now", str(int(now_sec) if _is_strict_int(now_sec) else now_sec)])
            if resolved_ancestry_cache is not None:
                cmd.extend(["--ancestry-cache", str(resolved_ancestry_cache)])

            payload, err, native_wall_ms = _invoke_native_json(cmd, timeout_s=timeout_s)
            if err is not None:
                fallback_reason = err
            else:
                schema_err = _validate_worktree_scan_payload(payload)
                if schema_err is not None:
                    fallback_reason = f"schema_mismatch:{schema_err}"
                else:
                    assert payload is not None
                    result = dict(payload)
                    native_elapsed_ms = float(payload["elapsed_ms"])
                    result["used_native"] = True
                    result["backend"] = NATIVE_BACKEND
                    result["fallback_reason"] = None
                    result["binary_path"] = str(resolved)
                    result["binary_sha256"] = binary_sha256
                    result["wall_ms"] = native_wall_ms
                    result["native_elapsed_ms"] = native_elapsed_ms
                    return result

    t_fb = time.perf_counter()
    fallback_result = _python_worktree_scan(
        root,
        shifts_dir=resolved_shifts,
        base_ref=base_ref,
        min_age_seconds=min_age_seconds,
        protected_branches=branches,
        active_worktree_paths=active_paths,
        now_sec=now_sec,
    )
    fb_ms = (time.perf_counter() - t_fb) * 1000.0
    total_wall_ms = fb_ms if native_wall_ms is None else (native_wall_ms + fb_ms)
    fallback_result["used_native"] = False
    fallback_result["backend"] = FALLBACK_BACKEND
    fallback_result["fallback_reason"] = fallback_reason
    fallback_result["binary_path"] = str(resolved) if resolved is not None else None
    fallback_result["binary_sha256"] = binary_sha256
    fallback_result["wall_ms"] = total_wall_ms
    fallback_result["native_elapsed_ms"] = None
    fallback_result["elapsed_ms"] = total_wall_ms
    return fallback_result


def run_native_autopilot_tick(
    repo_root: str | Path,
    *,
    shifts_dir: str | Path | None = None,
    inbox_dir: str | Path | None = None,
    state_file: str | Path | None = None,
    base_ref: str = "HEAD",
    min_age_seconds: float = DEFAULT_MIN_AGE_SECONDS,
    nudge_sec: float = 120,
    rescue_sec: float = 240,
    protected_branches: Iterable[str] = DEFAULT_PROTECTED_BRANCHES,
    active_worktree_paths: Iterable[str | Path] = (),
    now_sec: float | None = None,
    ancestry_cache_path: str | Path | None = None,
    dry_run: bool = True,
    native_bin: str | Path | None = None,
    timeout_s: float = 5.0,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Run native Blood ``autopilot-tick`` with strict validation and Python fallback."""
    root = Path(repo_root).resolve()
    resolved_shifts = (
        Path(shifts_dir).expanduser() if shifts_dir is not None else root / ".ops" / "shifts"
    )
    resolved_inbox = (
        Path(inbox_dir).expanduser() if inbox_dir is not None else root / ".ops" / "inbox"
    )
    resolved_state = Path(state_file).expanduser() if state_file is not None else None
    resolved_ancestry_cache = (
        Path(ancestry_cache_path).expanduser() if ancestry_cache_path is not None else None
    )
    branches = _normalize_protected_branches(protected_branches)
    active_paths = _normalize_active_paths(active_worktree_paths)

    resolved: Path | None = None
    binary_sha256: str | None = None
    fallback_reason: str | None = None
    native_wall_ms: float | None = None

    if not prefer_native:
        fallback_reason = "prefer_native_disabled"
    else:
        resolved = resolve_autopilot_native_bin(native_bin=native_bin, repo_root=root)
        if resolved is None:
            fallback_reason = "binary_not_found"
        else:
            binary_sha256 = _file_sha256(resolved)
            cmd = [
                str(resolved),
                "autopilot-tick",
                "--shifts-dir",
                str(resolved_shifts),
                "--inbox-dir",
                str(resolved_inbox),
                "--repo-path",
                str(root),
            ]
            if resolved_state is not None:
                cmd.extend(["--state-file", str(resolved_state)])
            cmd.extend(
                [
                    "--base-ref",
                    str(base_ref),
                    "--min-age-sec",
                    str(min_age_seconds),
                    "--nudge-sec",
                    str(nudge_sec),
                    "--rescue-sec",
                    str(rescue_sec),
                ]
            )
            for branch in branches:
                cmd.extend(["--protected-branch", branch])
            for active_path in active_paths:
                cmd.extend(["--active-path", active_path])
            if now_sec is not None:
                cmd.extend(["--now", str(int(now_sec) if _is_strict_int(now_sec) else now_sec)])
            if resolved_ancestry_cache is not None:
                cmd.extend(["--ancestry-cache", str(resolved_ancestry_cache)])
            if dry_run:
                cmd.append("--dry-run")

            payload, err, native_wall_ms = _invoke_native_json(cmd, timeout_s=timeout_s)
            if err is not None:
                fallback_reason = err
            else:
                schema_err = _validate_autopilot_tick_payload(payload)
                if schema_err is not None:
                    fallback_reason = f"schema_mismatch:{schema_err}"
                else:
                    assert payload is not None
                    result = dict(payload)
                    native_elapsed_ms = float(payload["elapsed_ms"])
                    result["used_native"] = True
                    result["backend"] = NATIVE_BACKEND
                    result["fallback_reason"] = None
                    result["binary_path"] = str(resolved)
                    result["binary_sha256"] = binary_sha256
                    result["wall_ms"] = native_wall_ms
                    result["native_elapsed_ms"] = native_elapsed_ms
                    return result

    t_fb = time.perf_counter()
    heartbeat = _python_heartbeat_summary(
        root,
        shifts_dir=resolved_shifts,
        nudge_sec=nudge_sec,
        rescue_sec=rescue_sec,
        now_sec=now_sec,
    )
    hygiene = _python_worktree_scan(
        root,
        shifts_dir=resolved_shifts,
        base_ref=base_ref,
        min_age_seconds=min_age_seconds,
        protected_branches=branches,
        active_worktree_paths=active_paths,
        now_sec=now_sec,
    )
    fb_ms = (time.perf_counter() - t_fb) * 1000.0
    total_wall_ms = fb_ms if native_wall_ms is None else (native_wall_ms + fb_ms)
    epoch_sec = float(now_sec) if now_sec is not None else time.time()
    return {
        "ok": True,
        "schema_version": SCHEMA_VERSION,
        "backend": FALLBACK_BACKEND,
        "dry_run": bool(dry_run),
        "heartbeat": heartbeat,
        "worktree_hygiene": hygiene,
        "elapsed_ms": total_wall_ms,
        "epoch_sec": epoch_sec,
        "used_native": False,
        "fallback_reason": fallback_reason,
        "binary_path": str(resolved) if resolved is not None else None,
        "binary_sha256": binary_sha256,
        "wall_ms": total_wall_ms,
        "native_elapsed_ms": None,
    }


def _percentile(sorted_values: list[float], pct: float) -> float:
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = (pct / 100.0) * (len(sorted_values) - 1)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return sorted_values[low]
    weight = rank - low
    return sorted_values[low] * (1.0 - weight) + sorted_values[high] * weight


def _compute_timing_stats(values: list[float]) -> dict[str, float] | None:
    if not values:
        return None
    ordered = sorted(values)
    return {
        "min_ms": ordered[0],
        "p50_ms": _percentile(ordered, 50.0),
        "p95_ms": _percentile(ordered, 95.0),
        "max_ms": ordered[-1],
        "mean_ms": sum(ordered) / len(ordered),
    }


def _get_process_rss_mb() -> float | None:
    try:
        import psutil  # type: ignore[import-not-found]

        rss_bytes = psutil.Process(os.getpid()).memory_info().rss
        return float(rss_bytes) / (1024.0 * 1024.0)
    except (ImportError, OSError, AttributeError):
        rss_bytes = None

    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            class _ProcessMemoryCounters(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            counters = _ProcessMemoryCounters()
            counters.cb = ctypes.sizeof(_ProcessMemoryCounters)
            kernel32 = ctypes.windll.kernel32
            psapi = ctypes.windll.psapi
            handle = kernel32.GetCurrentProcess()
            if psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
                return float(counters.WorkingSetSize) / (1024.0 * 1024.0)
        except (ImportError, OSError, AttributeError, ValueError):
            return None
        return None

    try:
        import resource

        max_rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        divisor = (1024.0 * 1024.0) if sys.platform == "darwin" else 1024.0
        return float(max_rss) / divisor
    except (ImportError, OSError, AttributeError, ValueError):
        return None


def measure_tick_benchmark(
    repo_root: str | Path,
    *,
    ticks: int = 10,
    warmup_ticks: int = 0,
    dry_run: bool = True,
    **kwargs: Any,
) -> dict[str, Any]:
    """Benchmark live ``run_native_autopilot_tick`` latency and process RSS."""
    if not _is_strict_int(ticks) or ticks < 1:
        raise ValueError(f"ticks must be an integer >= 1, got {ticks!r}")
    if not _is_strict_int(warmup_ticks) or warmup_ticks < 0:
        raise ValueError(f"warmup_ticks must be an integer >= 0, got {warmup_ticks!r}")

    for _ in range(warmup_ticks):
        run_native_autopilot_tick(repo_root, dry_run=dry_run, **kwargs)

    samples: list[dict[str, Any]] = []
    wall_values: list[float] = []
    native_values: list[float] = []
    native_ticks = 0

    for idx in range(ticks):
        tick_result = run_native_autopilot_tick(repo_root, dry_run=dry_run, **kwargs)
        wall_ms = float(tick_result["wall_ms"])
        native_elapsed = tick_result.get("native_elapsed_ms")
        used_native = bool(tick_result.get("used_native") is True)
        fallback_reason = tick_result.get("fallback_reason")

        wall_values.append(wall_ms)
        if used_native:
            native_ticks += 1
        if native_elapsed is not None and _is_non_negative_finite_number(native_elapsed):
            native_values.append(float(native_elapsed))

        samples.append(
            {
                "tick": idx,
                "wall_ms": wall_ms,
                "native_elapsed_ms": float(native_elapsed) if native_elapsed is not None else None,
                "used_native": used_native,
                "fallback_reason": fallback_reason,
            }
        )

    wall_stats = _compute_timing_stats(wall_values)
    native_stats = _compute_timing_stats(native_values)
    return {
        "ticks": ticks,
        "warmup_ticks": warmup_ticks,
        "dry_run": bool(dry_run),
        "native_ticks": native_ticks,
        "fallback_ticks": ticks - native_ticks,
        "used_native_all": native_ticks == ticks,
        "wall_ms": wall_stats,
        "native_elapsed_ms": native_stats,
        "rss_mb": _get_process_rss_mb(),
        "samples": samples,
    }


def _clamp01(value: float) -> float:
    if value <= 0.0:
        return 0.0
    if value >= 1.0:
        return 1.0
    return value


def _to_basis_points(value: float) -> int:
    return int(_clamp01(value) * 10000.0 + 0.5)


def compute_pressure_digest_python(payload: dict[str, Any]) -> dict[str, Any]:
    """Pure-Python reference parity implementation for autopilot pressure digests."""
    float_keys = ("heartbeat_elapsed_ms", "heartbeat_budget_ms", "free_gb", "min_free_gb")
    int_keys = (
        "active_lanes",
        "stalled_lanes",
        "total_worktrees",
        "prune_candidates",
        "dirty_worktrees",
        "consecutive_failures",
        "failure_threshold",
    )
    if not isinstance(payload, dict) or not all(
        _is_non_negative_finite_number(payload.get(k)) for k in float_keys
    ) or not all(_is_strict_int(payload.get(k)) and payload[k] >= 0 for k in int_keys):
        return {
            "ok": False,
            "backend": FALLBACK_BACKEND,
            "tick": "pressure_digest",
            "pressure_band": "invalid",
            "heartbeat_pressure": 0.0,
            "disk_pressure": 0.0,
            "lane_pressure": 0.0,
            "worktree_pressure": 0.0,
            "composite_score": 0.0,
            "recommended_action": "none",
            "digest": "pd-v1:invalid",
            "error": "invalid_metric",
        }

    hb_elapsed = float(payload["heartbeat_elapsed_ms"])
    hb_budget = float(payload["heartbeat_budget_ms"])
    free_gb = float(payload["free_gb"])
    min_free_gb = float(payload["min_free_gb"])
    active_lanes = int(payload["active_lanes"])
    stalled_lanes = int(payload["stalled_lanes"])
    total_worktrees = int(payload["total_worktrees"])
    prune_candidates = int(payload["prune_candidates"])
    dirty_worktrees = int(payload["dirty_worktrees"])
    consecutive_failures = int(payload["consecutive_failures"])
    failure_threshold = int(payload["failure_threshold"])

    if hb_budget <= 0.0:
        hb_pressure = 1.0 if hb_elapsed > 0.0 else 0.0
    else:
        hb_pressure = _clamp01(hb_elapsed / hb_budget)

    if min_free_gb <= 0.0 or free_gb >= min_free_gb:
        disk_pressure = 0.0
    else:
        disk_pressure = _clamp01((min_free_gb - free_gb) / min_free_gb)

    if active_lanes == 0:
        lane_pressure = 1.0 if stalled_lanes > 0 else 0.0
    else:
        lane_pressure = _clamp01(stalled_lanes / active_lanes)

    wt_issue_count = prune_candidates + dirty_worktrees
    worktree_pressure = 0.0 if total_worktrees == 0 else _clamp01(wt_issue_count / total_worktrees)

    composite_score = _clamp01(
        0.35 * hb_pressure + 0.30 * disk_pressure + 0.20 * lane_pressure + 0.15 * worktree_pressure
    )
    failure_tripped = failure_threshold > 0 and consecutive_failures >= failure_threshold

    if composite_score >= 0.70 or failure_tripped:
        pressure_band = "critical"
    elif composite_score >= 0.35:
        pressure_band = "elevated"
    else:
        pressure_band = "nominal"

    if pressure_band == "critical":
        recommended_action = "emergency_pause" if disk_pressure >= 0.70 else "throttle_and_rescue"
    elif pressure_band == "elevated":
        recommended_action = "prune_worktrees" if worktree_pressure >= 0.35 else "throttle_and_rescue"
    else:
        recommended_action = "steady"

    digest = (
        f"pd-v1:{pressure_band}:{_to_basis_points(hb_pressure)}:"
        f"{_to_basis_points(disk_pressure)}:{_to_basis_points(lane_pressure)}:"
        f"{_to_basis_points(worktree_pressure)}:{_to_basis_points(composite_score)}"
    )
    return {
        "ok": True,
        "backend": FALLBACK_BACKEND,
        "tick": "pressure_digest",
        "pressure_band": pressure_band,
        "heartbeat_pressure": hb_pressure,
        "disk_pressure": disk_pressure,
        "lane_pressure": lane_pressure,
        "worktree_pressure": worktree_pressure,
        "composite_score": composite_score,
        "recommended_action": recommended_action,
        "digest": digest,
        "error": "",
    }


def _validate_pressure_digest_payload(data: Any) -> str | None:
    if not isinstance(data, dict):
        return "root_not_object"
    if data.get("ok") is not True:
        return "ok_not_true"
    if data.get("backend") not in {NATIVE_BACKEND, "blood_native"}:
        return "backend_mismatch"
    if data.get("tick") != "pressure_digest":
        return "tick_mismatch"
    if data.get("pressure_band") not in {"nominal", "elevated", "critical"}:
        return "pressure_band_invalid"
    if data.get("recommended_action") not in {
        "steady",
        "prune_worktrees",
        "throttle_and_rescue",
        "emergency_pause",
    }:
        return "recommended_action_invalid"
    for key in (
        "heartbeat_pressure",
        "disk_pressure",
        "lane_pressure",
        "worktree_pressure",
        "composite_score",
    ):
        val = data.get(key)
        if not _is_non_negative_finite_number(val) or float(val) > 1.0:
            return f"{key}_invalid"
    digest = data.get("digest")
    if not isinstance(digest, str) or not digest.startswith("pd-v1:"):
        return "digest_invalid"
    return None


def run_native_pressure_digest(
    payload: dict[str, Any],
    *,
    native_bin: str | Path | None = None,
    repo_root: str | Path | None = None,
    timeout_s: float = 5.0,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Run native Blood ``pressure-digest`` with fail-closed validation and Python fallback."""
    resolved: Path | None = None
    fallback_reason: str | None = None
    native_wall_ms: float | None = None

    if not prefer_native:
        fallback_reason = "prefer_native_disabled"
    else:
        resolved = resolve_autopilot_native_bin(native_bin=native_bin, repo_root=repo_root)
        if resolved is None:
            fallback_reason = "binary_not_found"
        else:
            t0 = time.perf_counter()
            try:
                proc = subprocess.run(
                    [str(resolved), "pressure-digest"],
                    input=json.dumps(payload),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout_s,
                    check=False,
                    **windows_silent_subprocess_kwargs(),
                )
                native_wall_ms = (time.perf_counter() - t0) * 1000.0
                if proc.returncode != 0:
                    fallback_reason = f"nonzero_exit:{proc.returncode}"
                else:
                    parsed = json.loads(proc.stdout, parse_constant=_reject_json_constant)
                    schema_err = _validate_pressure_digest_payload(parsed)
                    if schema_err is not None:
                        fallback_reason = f"schema_mismatch:{schema_err}"
                    else:
                        result = dict(parsed)
                        result["used_native"] = True
                        result["fallback_reason"] = None
                        result["binary_path"] = str(resolved)
                        result["wall_ms"] = native_wall_ms
                        return result
            except subprocess.TimeoutExpired:
                fallback_reason = "timeout"
            except (OSError, ValueError, TypeError) as exc:
                fallback_reason = f"native_error:{type(exc).__name__}"

    fb = compute_pressure_digest_python(payload)
    fb["used_native"] = False
    fb["fallback_reason"] = fallback_reason
    fb["binary_path"] = str(resolved) if resolved is not None else None
    fb["wall_ms"] = native_wall_ms
    return fb


__all__ = [
    "compute_pressure_digest_python",
    "measure_tick_benchmark",
    "resolve_autopilot_native_bin",
    "run_native_autopilot_tick",
    "run_native_pressure_digest",
    "run_native_worktree_scan",
]
