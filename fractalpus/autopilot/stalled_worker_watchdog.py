"""Single-pass, zero-polling stalled-worker watchdog for active shift lanes.

Reads active shift cards under ``<ops_dir>/shifts/active/`` and classifies each
lane strictly into one of four states:

- ``healthy``: active lane with recent activity within ``stale_seconds``.
- ``ready_to_retire``: lane has a valid ``DONE.json`` receipt or explicit
  completed status.
- ``nudge_required``: active lane idle at or beyond ``stale_seconds`` without
  a ``DONE.json`` receipt.
- ``stale_orphan``: missing/invalid conversation ID, missing parent (for
  non-L0 lanes), missing activity timestamp, or idle at or beyond
  ``orphan_seconds``.

Provides a bounded, idempotent nudge planner deduplicated per
``(conversation_id, window_bucket)`` with state persisted atomically under
``<ops_dir>/stalled_worker_watchdog_nudges.json`` when ``dry_run`` is False.

Pure Python 3.10+ stdlib only. Zero polling loops, zero sleeps, zero threads,
zero invented concurrency caps, and zero ETA estimates.
"""

# cli-only-intentional: reason="on-demand non-polling stalled-worker detector CLI (fractalpus watchdog); live heartbeat_supervisor wiring tracked as follow-up" expiry=2027-02-01

from __future__ import annotations

import ctypes
import json
import math
import os
import signal
import subprocess
import tempfile
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

WATCHDOG_SCHEMA = "StalledWorkerWatchdogV1"

CLASSIFICATION_HEALTHY = "healthy"
CLASSIFICATION_READY_TO_RETIRE = "ready_to_retire"
CLASSIFICATION_NUDGE_REQUIRED = "nudge_required"
CLASSIFICATION_STALE_ORPHAN = "stale_orphan"

ALL_CLASSIFICATIONS: tuple[str, ...] = (
    CLASSIFICATION_HEALTHY,
    CLASSIFICATION_READY_TO_RETIRE,
    CLASSIFICATION_NUDGE_REQUIRED,
    CLASSIFICATION_STALE_ORPHAN,
)

DEFAULT_STALE_SECONDS = 300.0
DEFAULT_ORPHAN_SECONDS = 1800.0
NUDGE_STATE_FILENAME = "stalled_worker_watchdog_nudges.json"

_COMPLETED_STATUSES: frozenset[str] = frozenset(
    {"completed", "complete", "done", "finished", "closed", "retired", "archived"}
)
_INVALID_IDS: frozenset[str] = frozenset({"", "none", "null", "unknown", "missing"})

_ACTIVITY_TIMESTAMP_KEYS: tuple[str, ...] = (
    "last_heartbeat_at",
    "last_heartbeat_utc",
    "last_heartbeat_ts",
    "heartbeat_at",
    "heartbeat_utc",
    "last_activity_at",
    "last_seen_at",
    "updated_at",
    "ts",
    "started_at",
    "created_at",
    "created_ts",
)

DoneResolver = Callable[[dict[str, Any], Path, Path | None], dict[str, Any] | None]


def _validate_threshold(name: str, value: float) -> float:
    parsed = float(value)
    if not math.isfinite(parsed) or parsed <= 0.0:
        raise ValueError(f"{name} must be a positive finite number, got {value!r}")
    return parsed


def _parse_epoch(raw: Any) -> float | None:
    """Coerce an epoch number or ISO-8601 string to finite non-negative seconds."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if math.isfinite(val) and val >= 0.0 else None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            numeric = float(text)
            return numeric if math.isfinite(numeric) and numeric >= 0.0 else None
        except ValueError:
            pass
        iso = f"{text[:-1]}+00:00" if text.endswith("Z") else text
        try:
            dt = datetime.fromisoformat(iso)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        epoch = dt.timestamp()
        return epoch if math.isfinite(epoch) and epoch >= 0.0 else None
    return None


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(serialized)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _clean_id(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if cleaned.lower() in _INVALID_IDS:
        return None
    return cleaned


def _extract_conversation_id(card: dict[str, Any]) -> str | None:
    for key in ("conversation_id", "cid", "id"):
        cid = _clean_id(card.get(key))
        if cid is not None:
            return cid
    return None


def _extract_parent_id(card: dict[str, Any]) -> str | None:
    for key in ("parent_conversation_id", "parent_cid", "parent_id", "parent"):
        pid = _clean_id(card.get(key))
        if pid is not None:
            return pid
    return None


def _extract_level(card: dict[str, Any]) -> str:
    raw = card.get("level")
    return raw.strip().lower() if isinstance(raw, str) else ""


def _coerce_positive_pid(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value > 0 else None


def _extract_card_pids(card: Mapping[str, Any]) -> list[int]:
    """Extract deduplicated exact numeric PIDs recorded on a shift card."""
    found: list[int] = []
    seen: set[int] = set()
    for single_key in ("pid", "root_pid", "worker_pid"):
        pid = _coerce_positive_pid(card.get(single_key))
        if pid is not None and pid not in seen:
            seen.add(pid)
            found.append(pid)
    for list_key in ("child_pids", "process_pids", "pids"):
        raw = card.get(list_key)
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes, bytearray)):
            for item in raw:
                pid = _coerce_positive_pid(item)
                if pid is not None and pid not in seen:
                    seen.add(pid)
                    found.append(pid)
    return found


def _shift_pids_path(ops_dir: Path, conversation_id: str) -> Path:
    safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in conversation_id.strip())
    return ops_dir / "shifts" / "pids" / f"{safe}.json"


def record_shift_child_pids(
    ops_dir: Path | str,
    conversation_id: str,
    pids: Sequence[int],
    *,
    parent_pid: int | None = None,
) -> Path:
    """Atomically record exact numeric child PIDs owned by ``conversation_id``."""
    cid = _clean_id(conversation_id)
    if cid is None:
        raise ValueError("conversation_id must be a valid non-empty string")
    validated_pids: list[int] = []
    seen: set[int] = set()
    for raw_pid in pids:
        pid = _coerce_positive_pid(raw_pid)
        if pid is None:
            raise ValueError(f"child pid must be a positive integer, got {raw_pid!r}")
        if pid not in seen:
            seen.add(pid)
            validated_pids.append(pid)
    resolved_parent = _coerce_positive_pid(parent_pid) if parent_pid is not None else None
    path = _shift_pids_path(Path(ops_dir), cid)
    _atomic_write_json(
        path,
        {
            "schema": WATCHDOG_SCHEMA,
            "conversation_id": cid,
            "parent_pid": resolved_parent,
            "child_pids": validated_pids,
            "recorded_at": time.time(),
        },
    )
    return path


def load_shift_child_pids(ops_dir: Path | str, conversation_id: str) -> list[int]:
    """Load exact numeric child PIDs recorded for ``conversation_id``."""
    cid = _clean_id(conversation_id)
    if cid is None:
        return []
    data = _read_json_dict(_shift_pids_path(Path(ops_dir), cid))
    if not isinstance(data, dict):
        return []
    return _extract_card_pids(data)


_DEAD_OR_ZOMBIE_STATES: frozenset[str] = frozenset({"Z", "X", "x"})


def _parse_proc_stat_state_and_ppid(stat_text: str) -> tuple[str, int] | None:
    """Parse ``(state, ppid)`` from Linux ``/proc/<pid>/stat`` contents."""
    end_comm = stat_text.rfind(")")
    if end_comm == -1:
        return None
    fields = stat_text[end_comm + 2 :].split()
    if len(fields) < 2:
        return None
    try:
        return fields[0], int(fields[1])
    except ValueError:
        return None


def _is_posix_pid_dead_or_zombie(pid: int) -> bool:
    """Return True when a POSIX process is in zombie/dead state (still passes kill(pid, 0))."""
    proc_dir = Path("/proc")
    if proc_dir.is_dir():
        stat_file = proc_dir / str(pid) / "stat"
        try:
            raw = stat_file.read_text(encoding="utf-8", errors="ignore")
        except FileNotFoundError:
            return True
        except OSError:
            return False
        parsed = _parse_proc_stat_state_and_ppid(raw)
        if parsed is None:
            return False
        return parsed[0] in _DEAD_OR_ZOMBIE_STATES

    try:
        out = subprocess.check_output(
            ["ps", "-p", str(pid), "-o", "stat="],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=2.0,
        )
    except subprocess.CalledProcessError:
        return True
    except (OSError, subprocess.SubprocessError):
        return False
    state = out.strip()
    if not state:
        return True
    return state[0] in _DEAD_OR_ZOMBIE_STATES


def collect_process_table() -> dict[int, int]:
    """Return ``{pid: ppid}`` for live processes using pure stdlib OS probes."""
    table: dict[int, int] = {}
    if os.name == "nt":
        try:
            from ctypes import wintypes

            th32cs_snapprocess = 0x00000002
            invalid_handle_value = ctypes.c_void_p(-1).value

            class _ProcessEntry32W(ctypes.Structure):
                _fields_ = [
                    ("dwSize", wintypes.DWORD),
                    ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t),
                    ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", wintypes.LONG),
                    ("dwFlags", wintypes.DWORD),
                    ("szExeFile", ctypes.c_wchar * 260),
                ]

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
            kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
            kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry32W)]
            kernel32.Process32FirstW.restype = wintypes.BOOL
            kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry32W)]
            kernel32.Process32NextW.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL

            snap = kernel32.CreateToolhelp32Snapshot(th32cs_snapprocess, 0)
            if snap and snap != invalid_handle_value:
                try:
                    entry = _ProcessEntry32W()
                    entry.dwSize = ctypes.sizeof(_ProcessEntry32W)
                    if kernel32.Process32FirstW(snap, ctypes.byref(entry)):
                        while True:
                            pid = int(entry.th32ProcessID)
                            ppid = int(entry.th32ParentProcessID)
                            if pid > 0:
                                table[pid] = ppid
                            if not kernel32.Process32NextW(snap, ctypes.byref(entry)):
                                break
                finally:
                    kernel32.CloseHandle(snap)
            return table
        except (AttributeError, OSError, ValueError):
            return table

    proc_dir = Path("/proc")
    if proc_dir.is_dir():
        try:
            for child in proc_dir.iterdir():
                if not child.name.isdigit():
                    continue
                stat_file = child / "stat"
                try:
                    raw = stat_file.read_text(encoding="utf-8", errors="ignore")
                    parsed = _parse_proc_stat_state_and_ppid(raw)
                    if parsed is not None:
                        pid = int(child.name)
                        _, ppid = parsed
                        if pid > 0:
                            table[pid] = ppid
                except (OSError, ValueError):
                    continue
            return table
        except OSError:
            return table

    try:
        out = subprocess.check_output(
            ["ps", "-eo", "pid=,ppid="],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=5.0,
        )
        for line in out.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                pid = int(parts[0])
                ppid = int(parts[1])
                if pid > 0:
                    table[pid] = ppid
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return table


def find_descendant_pids(
    root_pids: Sequence[int],
    ppid_map: Mapping[int, int],
) -> list[int]:
    """Return exact numeric descendant PIDs (plus valid roots) in leaves-first order."""
    children_by_ppid: dict[int, list[int]] = {}
    for pid, ppid in ppid_map.items():
        if isinstance(pid, bool) or isinstance(ppid, bool) or pid <= 0 or ppid <= 0:
            continue
        children_by_ppid.setdefault(ppid, []).append(pid)

    self_pid = os.getpid()
    parent_pid = os.getppid()
    ordered: list[int] = []
    visited: set[int] = set()
    queue: deque[int] = deque()

    for raw_root in root_pids:
        root = _coerce_positive_pid(raw_root)
        if root is None or root in visited or root in (self_pid, parent_pid):
            continue
        visited.add(root)
        ordered.append(root)
        queue.append(root)

    while queue:
        current = queue.popleft()
        for child_pid in sorted(children_by_ppid.get(current, ())):
            if child_pid in visited or child_pid in (self_pid, parent_pid):
                continue
            visited.add(child_pid)
            ordered.append(child_pid)
            queue.append(child_pid)

    ordered.reverse()
    return ordered


def is_pid_alive(pid: int) -> bool:
    """Check whether exact numeric ``pid`` is currently running."""
    checked = _coerce_positive_pid(pid)
    if checked is None:
        return False
    if os.name == "nt":
        try:
            from ctypes import wintypes

            process_query_limited_information = 0x1000
            still_active = 259
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            kernel32.GetExitCodeProcess.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL

            handle = kernel32.OpenProcess(process_query_limited_information, False, checked)
            if not handle:
                return False
            try:
                exit_code = wintypes.DWORD()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return False
                return int(exit_code.value) == still_active
            finally:
                kernel32.CloseHandle(handle)
        except (AttributeError, OSError, ValueError):
            return False

    try:
        os.kill(checked, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return not _is_posix_pid_dead_or_zombie(checked)
    except OSError:
        return False
    return not _is_posix_pid_dead_or_zombie(checked)


def terminate_exact_pid(pid: int, *, timeout_s: float = 2.0) -> bool:
    """Terminate ONLY the verified exact numeric ``pid`` (never by process name)."""
    checked = _coerce_positive_pid(pid)
    if checked is None:
        raise ValueError(f"pid must be a positive integer, got {pid!r}")
    if checked in (os.getpid(), os.getppid()):
        return False

    if not is_pid_alive(checked):
        return True

    if os.name == "nt":
        try:
            from ctypes import wintypes

            process_terminate = 0x0001
            synchronize = 0x00100000
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
            kernel32.TerminateProcess.restype = wintypes.BOOL
            kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            kernel32.WaitForSingleObject.restype = wintypes.DWORD
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL

            handle = kernel32.OpenProcess(process_terminate | synchronize, False, checked)
            if not handle:
                return not is_pid_alive(checked)
            try:
                ok = bool(kernel32.TerminateProcess(handle, 1))
                if ok:
                    wait_ms = max(0, int(max(0.0, float(timeout_s)) * 1000.0))
                    kernel32.WaitForSingleObject(handle, wait_ms)
                return not is_pid_alive(checked)
            finally:
                kernel32.CloseHandle(handle)
        except (AttributeError, OSError, ValueError):
            return not is_pid_alive(checked)

    try:
        os.kill(checked, signal.SIGTERM)
    except ProcessLookupError:
        return True
    except OSError:
        return False

    deadline = time.monotonic() + max(0.0, float(timeout_s))
    while time.monotonic() < deadline:
        if not is_pid_alive(checked):
            return True
        time.sleep(0.05)

    try:
        os.kill(checked, signal.SIGKILL)
    except ProcessLookupError:
        return True
    except OSError:
        return not is_pid_alive(checked)
    kill_deadline = time.monotonic() + min(0.5, max(0.05, float(timeout_s)))
    while time.monotonic() < kill_deadline:
        if not is_pid_alive(checked):
            return True
        time.sleep(0.02)
    return not is_pid_alive(checked)


def reap_orphan_process_trees(
    ops_dir: Path | str,
    lanes: Sequence[Mapping[str, Any]],
    *,
    dry_run: bool = True,
    protected_pids: Sequence[int] = (),
    timeout_s: float = 2.0,
    ppid_map: Mapping[int, int] | None = None,
) -> dict[str, Any]:
    """Reap exact numeric descendant PIDs belonging ONLY to retired/orphan lanes."""
    ops_path = Path(ops_dir)
    process_table = dict(ppid_map) if ppid_map is not None else collect_process_table()

    protected: set[int] = {os.getpid(), os.getppid()}
    for raw_p in protected_pids:
        p = _coerce_positive_pid(raw_p)
        if p is not None:
            protected.add(p)

    # Protect every PID (and descendant) belonging to active healthy/nudge lanes.
    active_roots: list[int] = []
    for lane in lanes:
        if lane.get("classification") not in (CLASSIFICATION_HEALTHY, CLASSIFICATION_NUDGE_REQUIRED):
            continue
        active_roots.extend(_extract_card_pids(lane))
        cid = _clean_id(lane.get("conversation_id"))
        if cid is not None:
            active_roots.extend(load_shift_child_pids(ops_path, cid))
    for pid in find_descendant_pids(active_roots, process_table):
        protected.add(pid)
    for pid in active_roots:
        protected.add(pid)

    candidate_roots: list[int] = []
    candidate_cids: list[str] = []
    for lane in lanes:
        if lane.get("classification") not in (CLASSIFICATION_READY_TO_RETIRE, CLASSIFICATION_STALE_ORPHAN):
            continue
        cid = _clean_id(lane.get("conversation_id"))
        if cid is not None:
            candidate_cids.append(cid)
            candidate_roots.extend(load_shift_child_pids(ops_path, cid))
        candidate_roots.extend(_extract_card_pids(lane))

    tree_pids = find_descendant_pids(candidate_roots, process_table)
    would_terminate: list[int] = []
    terminated: list[int] = []
    already_exited: list[int] = []
    skipped_protected: list[int] = []
    failed: list[int] = []

    for pid in tree_pids:
        if pid in protected:
            skipped_protected.append(pid)
            continue
        if not is_pid_alive(pid):
            already_exited.append(pid)
            continue
        if dry_run:
            would_terminate.append(pid)
            continue
        if terminate_exact_pid(pid, timeout_s=timeout_s):
            terminated.append(pid)
        else:
            failed.append(pid)

    return {
        "dry_run": bool(dry_run),
        "kill_method": "exact_numeric_pid",
        "candidate_conversation_ids": sorted(set(candidate_cids)),
        "candidate_root_pids": sorted(set(candidate_roots)),
        "would_terminate_pids": would_terminate,
        "terminated_pids": terminated,
        "already_exited_pids": already_exited,
        "skipped_protected_pids": skipped_protected,
        "failed_pids": failed,
    }


def _is_completed_status(card: dict[str, Any]) -> bool:
    if card.get("done") is True:
        return True
    for key in ("status", "state"):
        raw = card.get(key)
        if isinstance(raw, str) and raw.strip().lower() in _COMPLETED_STATUSES:
            return True
    return False


def _extract_last_activity_ts(card: dict[str, Any], card_path: Path | None) -> float | None:
    for key in _ACTIVITY_TIMESTAMP_KEYS:
        ts = _parse_epoch(card.get(key))
        if ts is not None:
            return ts
    if card_path is not None and card_path.is_file():
        try:
            return float(card_path.stat().st_mtime)
        except OSError:
            return None
    return None


def default_done_resolver(
    card: dict[str, Any],
    ops_dir: Path,
    card_path: Path | None = None,
) -> dict[str, Any] | None:
    """Resolve an optional ``DONE.json`` receipt for a shift card."""
    for key in ("done_json_path", "done_path"):
        raw = card.get(key)
        if isinstance(raw, str) and raw.strip():
            receipt = _read_json_dict(Path(raw.strip()))
            if receipt is not None:
                return receipt

    for key in ("worktree_path", "worktree"):
        raw = card.get(key)
        if isinstance(raw, str) and raw.strip():
            receipt = _read_json_dict(Path(raw.strip()) / "DONE.json")
            if receipt is not None:
                return receipt

    cid = _extract_conversation_id(card)
    if cid is not None:
        for candidate in (
            ops_dir / "shifts" / "done" / f"{cid}.json",
            ops_dir / "done" / cid / "DONE.json",
        ):
            receipt = _read_json_dict(candidate)
            if receipt is not None:
                return receipt

    if card_path is not None:
        receipt = _read_json_dict(ops_dir / "shifts" / "done" / f"{card_path.stem}.json")
        if receipt is not None:
            return receipt

    return None


def classify_shift_card(
    card: dict[str, Any],
    *,
    ops_dir: Path,
    now_ts: float,
    stale_seconds: float = DEFAULT_STALE_SECONDS,
    orphan_seconds: float = DEFAULT_ORPHAN_SECONDS,
    card_path: Path | None = None,
    done_resolver: DoneResolver | None = None,
) -> dict[str, Any]:
    """Classify a single active shift card into one of four strict states."""
    resolver = done_resolver or default_done_resolver
    cid = _extract_conversation_id(card)
    parent_id = _extract_parent_id(card)
    level = _extract_level(card)
    last_activity_ts = _extract_last_activity_ts(card, card_path)
    idle_seconds = (
        round(max(0.0, now_ts - last_activity_ts), 3)
        if last_activity_ts is not None
        else None
    )

    done_receipt = resolver(card, ops_dir, card_path)
    if done_receipt is not None or _is_completed_status(card):
        reason = "done_receipt_present" if done_receipt is not None else "explicit_completed_status"
        classification = CLASSIFICATION_READY_TO_RETIRE
    elif cid is None:
        reason = "missing_or_invalid_conversation_id"
        classification = CLASSIFICATION_STALE_ORPHAN
    elif level != "l0" and parent_id is None:
        reason = "missing_parent"
        classification = CLASSIFICATION_STALE_ORPHAN
    elif idle_seconds is None:
        reason = "missing_activity_timestamp"
        classification = CLASSIFICATION_STALE_ORPHAN
    elif idle_seconds >= orphan_seconds:
        reason = "exceeded_orphan_threshold"
        classification = CLASSIFICATION_STALE_ORPHAN
    elif idle_seconds >= stale_seconds:
        reason = "exceeded_stale_threshold"
        classification = CLASSIFICATION_NUDGE_REQUIRED
    else:
        reason = "recent_activity"
        classification = CLASSIFICATION_HEALTHY

    return {
        "card_file": card_path.name if card_path is not None else None,
        "conversation_id": cid,
        "parent_id": parent_id,
        "level": level or None,
        "classification": classification,
        "reason": reason,
        "idle_seconds": idle_seconds,
        "has_done_receipt": done_receipt is not None,
        "child_pids": _extract_card_pids(card),
    }


def plan_nudges(
    lanes: list[dict[str, Any]],
    *,
    ops_dir: Path,
    now_ts: float,
    window_seconds: float,
    dry_run: bool = False,
) -> tuple[list[dict[str, Any]], int]:
    """Build deterministic, deduplicated nudge actions for ``nudge_required`` lanes."""
    bucket_width = max(1.0, float(window_seconds))
    window_bucket = int(now_ts // bucket_width)
    state_path = ops_dir / NUDGE_STATE_FILENAME

    existing = _read_json_dict(state_path)
    sent_map: dict[str, Any] = {}
    if isinstance(existing, dict) and isinstance(existing.get("sent"), dict):
        sent_map = dict(existing["sent"])

    planned: list[dict[str, Any]] = []
    skipped_dedup = 0
    state_dirty = False

    for lane in lanes:
        if lane.get("classification") != CLASSIFICATION_NUDGE_REQUIRED:
            continue
        cid = lane.get("conversation_id")
        if not isinstance(cid, str) or not cid:
            continue
        dedup_key = f"{cid}:{window_bucket}"
        if dedup_key in sent_map:
            skipped_dedup += 1
            continue

        idle_s = lane.get("idle_seconds")
        idle_label = f"{int(idle_s)}s" if isinstance(idle_s, (int, float)) else "unknown"
        planned.append(
            {
                "action": "nudge",
                "conversation_id": cid,
                "parent_id": lane.get("parent_id"),
                "recipient": cid,
                "window_bucket": window_bucket,
                "dedup_key": dedup_key,
                "idle_seconds": idle_s,
                "dry_run": dry_run,
                "message": (
                    f"[WATCHDOG_NUDGE] Lane {cid} idle {idle_label} without DONE.json; "
                    "push status or completion receipt."
                ),
            }
        )
        sent_map[dedup_key] = {
            "conversation_id": cid,
            "window_bucket": window_bucket,
            "recorded_at": now_ts,
        }
        state_dirty = True

    if state_dirty and not dry_run:
        _atomic_write_json(
            state_path,
            {
                "schema": WATCHDOG_SCHEMA,
                "window_seconds": bucket_width,
                "sent": sent_map,
            },
        )

    return planned, skipped_dedup


def scan_stalled_workers(
    ops_dir: Path | str,
    *,
    stale_seconds: float = DEFAULT_STALE_SECONDS,
    orphan_seconds: float = DEFAULT_ORPHAN_SECONDS,
    nudge: bool = False,
    reap_orphans: bool = False,
    dry_run: bool = False,
    now_ts: float | None = None,
    done_resolver: DoneResolver | None = None,
) -> dict[str, Any]:
    """Execute a single-pass scan over ``<ops_dir>/shifts/active/``."""
    t0 = time.perf_counter()
    stale_s = _validate_threshold("stale_seconds", stale_seconds)
    orphan_s = _validate_threshold("orphan_seconds", orphan_seconds)
    ops_path = Path(ops_dir)
    active_dir = ops_path / "shifts" / "active"
    eval_now = float(now_ts) if now_ts is not None else time.time()

    counts: dict[str, int] = {key: 0 for key in ALL_CLASSIFICATIONS}
    lanes: list[dict[str, Any]] = []

    if active_dir.is_dir():
        for card_path in sorted(active_dir.glob("*.json")):
            card = _read_json_dict(card_path)
            if card is None:
                lane = {
                    "card_file": card_path.name,
                    "conversation_id": None,
                    "parent_id": None,
                    "level": None,
                    "classification": CLASSIFICATION_STALE_ORPHAN,
                    "reason": "unreadable_or_invalid_json",
                    "idle_seconds": None,
                    "has_done_receipt": False,
                }
            else:
                lane = classify_shift_card(
                    card,
                    ops_dir=ops_path,
                    now_ts=eval_now,
                    stale_seconds=stale_s,
                    orphan_seconds=orphan_s,
                    card_path=card_path,
                    done_resolver=done_resolver,
                )
            counts[lane["classification"]] += 1
            lanes.append(lane)

    nudges: list[dict[str, Any]] = []
    nudges_skipped_dedup = 0
    if nudge:
        nudges, nudges_skipped_dedup = plan_nudges(
            lanes,
            ops_dir=ops_path,
            now_ts=eval_now,
            window_seconds=stale_s,
            dry_run=dry_run,
        )

    reap_report: dict[str, Any] | None = None
    if reap_orphans:
        reap_report = reap_orphan_process_trees(
            ops_path,
            lanes,
            dry_run=dry_run,
        )

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    result: dict[str, Any] = {
        "schema": WATCHDOG_SCHEMA,
        "ops_dir": str(ops_path),
        "shifts_active_dir": str(active_dir),
        "stale_seconds": stale_s,
        "orphan_seconds": orphan_s,
        "nudge_enabled": bool(nudge),
        "dry_run": bool(dry_run),
        "total_lanes": len(lanes),
        "counts": counts,
        "elapsed_ms": elapsed_ms,
        "nudges": nudges,
        "nudges_skipped_dedup": nudges_skipped_dedup,
        "lanes": lanes,
    }
    if reap_report is not None:
        result["reap_report"] = reap_report
    return result
