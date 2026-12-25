"""Pure-stdlib Erlang/OTP zero-token supervisor & lifecycle module for Fractalpus org_bus.

Extracted from `scripts/org_bus.py` (Wave 7D-1, Issue #115) with ZERO circular imports:
all `org_bus` dependencies (RPC, DONE validation, glob overlap helpers, config loaders,
restart callbacks) are injectable with clean stdlib fallbacks.

Features:
  - `(tool, target_hash, error_hash)` ring buffer over child `transcript.jsonl` / sidecars.
  - Typed zero-token events: `STALL_IDLE`, `LOOP_SIGNATURE` (`>=3x`), `BLAST_QUARANTINE`
    (Airlock minimum-cut on `owned_globs`), `RESTART_TRIGGERED`, `RESTART_EXHAUSTED`.
  - Active child/descendant & subagent/swarm liveness checks to suppress false-positive
    `IDLE_NO_DONE` while descendants are still running.
  - Shift 5 dogfood fix: automatically skips entries whose shift card or manifest/registry
    record is retired (`retired: true`, `status: "retired"`, `retired_utc`, or `archived: true`)
    unless `include_retired=True` / `--include-retired` is explicitly set.
  - Budgeted `one_for_one` restart (`max_restarts` / `--max-restarts`).
  - `--manifest` and `--registry-json` parity in `watch`.
  - Extracted telemetry & lifecycle helpers (`load_pcp_telemetry`, `_aggregate_child_telemetry`,
    `_active_child_conversations`, `collect_live_shift_snapshot`, `render_shift_handoff_md`,
    `update_current_md`, `_run_lifecycle_action`, `cmd_close_wave`, `cmd_rotate_shift`).
"""
from __future__ import annotations

import argparse
import collections
import contextlib
import fnmatch
import hashlib
import importlib.util
import inspect
import json
import math
import os
import pathlib
import re
import uuid
import subprocess
import sys
import tempfile
import threading
import time
import weakref
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

_REPO_ROOT_PATH = pathlib.Path(__file__).resolve().parent.parent


def _load_sibling_loader() -> Any:
    """Load `scripts/_sibling_loader.py` without mutating `sys.path`."""
    try:
        import _sibling_loader as _sl  # type: ignore[import-not-found]
        return _sl
    except ImportError:
        existing = sys.modules.get("_sibling_loader")
        if existing is not None:
            return existing
        loader_path = pathlib.Path(__file__).resolve().parent / "_sibling_loader.py"
        spec = importlib.util.spec_from_file_location("_sibling_loader", loader_path)
        if spec is None or spec.loader is None:
            raise ImportError(f"Cannot load _sibling_loader from {loader_path}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["_sibling_loader"] = mod
        try:
            spec.loader.exec_module(mod)
        except Exception:
            sys.modules.pop("_sibling_loader", None)
            raise
        return mod


_load_sibling_module = _load_sibling_loader().load_sibling_module


def _load_fractalpus_module(mod_name: str) -> Any:
    """Load `fractalpus.<mod_name>` from the local repo without mutating `sys.path`."""
    return _load_sibling_module(
        mod_name,
        base_dir=_REPO_ROOT_PATH / "fractalpus",
        cache_name=f"fractalpus.{mod_name}",
    )


try:
    from fractalpus.bus_parallel import parallel_map_rpc, parallel_retire_tree
    from fractalpus.bus_contract import OrgPhysicsContract, OrgRuntimeBounds
    from fractalpus.evolve_calibration import (
        CalibrationRecord,
        CalibrationStore,
        OutcomeLabel,
    )
    from fractalpus.pivot_controller import (
        PivotController,
        PivotDecision,
        PivotEvent,
        PivotEventKind,
        PivotPlan,
        PivotSeverity,
        PivotState,
    )
except ImportError:
    _bus_parallel = _load_fractalpus_module("bus_parallel")
    parallel_map_rpc = _bus_parallel.parallel_map_rpc
    parallel_retire_tree = _bus_parallel.parallel_retire_tree

    _bus_contract = _load_fractalpus_module("bus_contract")
    OrgPhysicsContract = _bus_contract.OrgPhysicsContract
    OrgRuntimeBounds = _bus_contract.OrgRuntimeBounds

    _evolve_calibration = _load_fractalpus_module("evolve_calibration")
    CalibrationRecord = _evolve_calibration.CalibrationRecord
    CalibrationStore = _evolve_calibration.CalibrationStore
    OutcomeLabel = _evolve_calibration.OutcomeLabel

    _pivot_controller = _load_fractalpus_module("pivot_controller")
    PivotController = _pivot_controller.PivotController
    PivotDecision = _pivot_controller.PivotDecision
    PivotEvent = _pivot_controller.PivotEvent
    PivotEventKind = _pivot_controller.PivotEventKind
    PivotPlan = _pivot_controller.PivotPlan
    PivotSeverity = _pivot_controller.PivotSeverity
    PivotState = _pivot_controller.PivotState

try:
    from fractalpus.bus_io import (
        TERMINAL_SHIFT_STATUSES as _BUS_IO_TERMINAL_SHIFT_STATUSES,
        atomic_write_json as _bus_io_atomic_write_json,
        canonical_path_key as _bus_io_canonical_path_key,
        file_lock as _bus_io_file_lock,
        has_active_background_task as _bus_io_has_active_background_task,
        is_not_found_error as _bus_io_is_not_found_error,
    )
except ImportError:
    try:
        _bus_io = _load_fractalpus_module("bus_io")
        _BUS_IO_TERMINAL_SHIFT_STATUSES = frozenset(_bus_io.TERMINAL_SHIFT_STATUSES)
        _bus_io_atomic_write_json = _bus_io.atomic_write_json
        _bus_io_canonical_path_key = _bus_io.canonical_path_key
        _bus_io_file_lock = _bus_io.file_lock
        _bus_io_has_active_background_task = _bus_io.has_active_background_task
        _bus_io_is_not_found_error = _bus_io.is_not_found_error
    except Exception:
        _BUS_IO_TERMINAL_SHIFT_STATUSES = frozenset({"retired", "completed", "done", "archived"})
        _bus_io_atomic_write_json = None
        _bus_io_canonical_path_key = None
        _bus_io_file_lock = None
        _bus_io_has_active_background_task = None
        _bus_io_is_not_found_error = None


def _fallback_has_active_background_task(
    cid: str,
    *,
    brain_root: Path | None = None,
    active_window_s: float = 120.0,
    now_s: float | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Stdlib fallback matching `fractalpus.bus_io.has_active_background_task`."""
    safe_cid = re.sub(r"[^a-zA-Z0-9._-]+", "_", str(cid or "").strip())
    if not safe_cid:
        return False, {}
    root = (
        Path(brain_root)
        if brain_root is not None
        else Path.home() / ".gemini" / "antigravity" / "brain"
    )
    tasks_dir = root / safe_cid / ".system_generated" / "tasks"
    if not tasks_dir.is_dir():
        alt_dir = root / "brain" / safe_cid / ".system_generated" / "tasks"
        if alt_dir.is_dir():
            tasks_dir = alt_dir
        else:
            return False, {}
    ref_now = time.time() if now_s is None else float(now_s)
    best_age: float | None = None
    newest_name = ""
    active_count = 0
    try:
        entries = list(tasks_dir.iterdir())
    except OSError:
        return False, {}
    for entry in entries:
        try:
            if not entry.is_file():
                continue
            age_s = ref_now - entry.stat().st_mtime
        except OSError:
            continue
        if age_s <= active_window_s:
            active_count += 1
            if best_age is None or age_s < best_age:
                best_age = age_s
                newest_name = entry.name
    if active_count > 0 and best_age is not None:
        return True, {
            "reason": "active_background_task",
            "task_count": active_count,
            "newest_task": newest_name,
            "age_s": round(best_age, 2),
        }
    return False, {}


has_active_background_task = _bus_io_has_active_background_task or _fallback_has_active_background_task

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

INACTIVE_ENTRY_STATUSES: frozenset[str] = frozenset({"completed", "retired", "closed", "failed"})
TERMINAL_SHIFT_STATUSES: frozenset[str] = (
    INACTIVE_ENTRY_STATUSES | frozenset({"done"}) | _BUS_IO_TERMINAL_SHIFT_STATUSES
)

_TELEMETRY_INT_KEYS: tuple[str, ...] = ("compactions", "steps", "ops_steps", "strategy_steps")
_TELEMETRY_BOOL_KEYS: tuple[str, ...] = ("ci_caught", "ci_failed", "ci_passed")
_STEPS_REASON_RE = re.compile(r"\bsteps\s*=\s*(\d+)\b", re.IGNORECASE)

EVENT_STALL_IDLE = "STALL_IDLE"
EVENT_STALL_SUBTREE = "STALL_SUBTREE"
TERMINAL_DONE_STATUSES = frozenset({
    "completed",
    "partial",
    "completed_partial",
    "blocked",
    "blocked_partial",
    "failed",
    "cancelled",
})
TERMINAL_STATUS_ALIASES: dict[str, str] = {"done": "completed"}


def classify_terminal_status(
    raw_status: Any,
    done_data: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Classify a DONE.json status into canonical terminal_status, outcome_kind, and provenance."""
    raw = str(raw_status or "").strip().lower()
    status_normalized_from: str | None = None
    warning: str | None = None
    if raw in TERMINAL_STATUS_ALIASES:
        status_normalized_from = raw
        terminal_status = TERMINAL_STATUS_ALIASES[raw]
        warning = f"status '{raw}' normalized to '{terminal_status}'"
    else:
        terminal_status = raw

    is_terminal = terminal_status in TERMINAL_DONE_STATUSES
    if terminal_status == "completed":
        outcome_kind = "success"
    elif terminal_status in ("partial", "completed_partial"):
        outcome_kind = "partial"
    elif terminal_status in ("blocked", "blocked_partial"):
        outcome_kind = "blocked"
    elif terminal_status == "failed":
        outcome_kind = "failed"
    elif terminal_status == "cancelled":
        outcome_kind = "cancelled"
    else:
        outcome_kind = "unknown"

    data = done_data if isinstance(done_data, Mapping) else {}
    summary = str(data.get("blocker") or data.get("error") or data.get("summary") or "").strip()
    if len(summary) > 240:
        summary = summary[:237] + "..."

    return {
        "is_terminal": is_terminal,
        "terminal_status": terminal_status,
        "outcome_kind": outcome_kind,
        "is_success": outcome_kind == "success",
        "status_normalized_from": status_normalized_from,
        "warning": warning,
        "summary": summary,
    }


def format_idle_stall_alert(slot: str, cid: str, idle_seconds: float, stall_seconds: float) -> str:
    """Format a concise idle-stall alert for a child that went quiet with no DONE.json."""
    return (
        f"[IDLE-STALL] slot={slot} cid={cid} idle={idle_seconds:.1f}s "
        f">= threshold={stall_seconds:.1f}s (no DONE.json)"
    )


def format_supervisor_summary(payload: Mapping[str, Any], *, command: str = "") -> str:
    """Format a compact single-line summary for org_bus_supervisor payloads."""
    cmd = str(command or payload.get("action") or "").strip().lower()
    if cmd == "prune-cards" or "pruned_count" in payload:
        parts = [
            f"pruned={payload.get('pruned_count', 0)}",
            f"dry_run={bool(payload.get('dry_run', False))}",
        ]
        for key in ("scanned", "kept"):
            if key in payload and payload.get(key) is not None:
                parts.append(f"{key}={payload[key]}")
        return f"org-bus-supervisor prune-cards: {' '.join(parts)}"

    if (
        cmd == "rebind"
        or "rebound" in payload
        or "rebound_count" in payload
        or "new_parent_cid" in payload
    ):
        raw_rebound = payload.get("rebound_count")
        if raw_rebound is None:
            rebound_val = payload.get("rebound", 0)
            count = len(rebound_val) if isinstance(rebound_val, (list, tuple, set)) else rebound_val
        else:
            count = raw_rebound
        status = payload.get("status")
        if status is None:
            status = "error" if payload.get("error") else "ok"
        parts = [
            f"status={status}",
            f"rebound={count}",
            f"dry_run={bool(payload.get('dry_run', False))}",
        ]
        err = payload.get("error")
        if err:
            parts.append(f"error={str(err).replace(chr(10), ' ').strip()}")
        return f"org-bus-supervisor rebind: {' '.join(parts)}"

    label = cmd or "summary"
    preferred_keys = ("status", "ok", "count", "events", "error")
    parts: list[str] = []
    seen: set[str] = set()
    for key in preferred_keys:
        if key in payload:
            val = payload[key]
            if isinstance(val, (str, int, float, bool)) or val is None:
                parts.append(f"{key}={str(val).replace(chr(10), ' ').strip() if isinstance(val, str) else val}")
                seen.add(key)
    for key, val in payload.items():
        if key in seen:
            continue
        if isinstance(val, (str, int, float, bool)) or val is None:
            parts.append(f"{key}={str(val).replace(chr(10), ' ').strip() if isinstance(val, str) else val}")
    suffix = " ".join(parts) if parts else "ok"
    return f"org-bus-supervisor {label}: {suffix}"


def notify_and_maybe_retire_on_done(
    *,
    cid: str,
    slot: str,
    done_data: dict[str, Any],
    done_path: pathlib.Path | str,
    parent_conversation_id: str = "",
    send_fn: Callable[[str, str], Any] | None = None,
    active_children_fn: Callable[[str], list[str]] | None = None,
    retire_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """On valid terminal DONE.json, push [DONE] to parent and auto-retire if no live children remain."""
    classified = classify_terminal_status(done_data.get("status"), done_data)
    status = classified["terminal_status"]
    receipt: dict[str, Any] = {
        "cid": cid,
        "slot": slot,
        "status": status,
        "terminal_status": status,
        "outcome_kind": classified["outcome_kind"],
        "status_normalized_from": classified["status_normalized_from"],
        "notified_parent": False,
        "retired": False,
        "active_children": [],
        "errors": [],
    }
    if not classified["is_terminal"]:
        receipt["skipped"] = f"non_terminal_status:{status or 'empty'}"
        return receipt

    summary = str(done_data.get("summary") or "").strip()
    if len(summary) > 240:
        summary = summary[:237] + "..."
    parent_cid = str(
        parent_conversation_id
        or done_data.get("parent_conversation_id")
        or done_data.get("parent_cid")
        or ""
    ).strip()

    if parent_cid and send_fn is not None:
        msg = f"[DONE] slot={slot} cid={cid} status={status} receipt={done_path} summary={summary}"
        try:
            send_fn(parent_cid, msg)
            receipt["notified_parent"] = True
        except Exception as exc:
            receipt["errors"].append(f"notify_failed:{type(exc).__name__}:{exc}")

    live_children: list[str] = []
    if active_children_fn is not None:
        try:
            live_children = list(active_children_fn(cid) or [])
        except Exception as exc:
            receipt["errors"].append(f"active_children_check_failed:{type(exc).__name__}:{exc}")
            return receipt
    receipt["active_children"] = live_children

    if not live_children and retire_fn is not None:
        try:
            retire_fn(cid, archive=True)
            receipt["retired"] = True
        except Exception as exc:
            receipt["errors"].append(f"retire_failed:{type(exc).__name__}:{exc}")
    return receipt
EVENT_LOOP_SIGNATURE = "LOOP_SIGNATURE"
EVENT_BLAST_QUARANTINE = "BLAST_QUARANTINE"
EVENT_RESTART_TRIGGERED = "RESTART_TRIGGERED"
EVENT_RESTART_EXHAUSTED = "RESTART_EXHAUSTED"

VALID_SUPERVISOR_EVENTS: frozenset[str] = frozenset({
    EVENT_STALL_IDLE,
    EVENT_STALL_SUBTREE,
    EVENT_LOOP_SIGNATURE,
    EVENT_BLAST_QUARANTINE,
    EVENT_RESTART_TRIGGERED,
    EVENT_RESTART_EXHAUSTED,
    "STALLED_COORDINATOR_RECOVERY",
})

DEFAULT_RING_BUFFER_SIZE = 12
DEFAULT_LOOP_THRESHOLD = 3
DEFAULT_STALL_SECONDS = 180.0
DEFAULT_SUBTREE_STALL_SECONDS = 180.0
DEFAULT_SWARM_IDLE_GRACE = 900.0

ToolSignature = tuple[str, str, str]  # (tool, target_hash, error_hash)

__all__ = [
    # Constants
    "INACTIVE_ENTRY_STATUSES",
    "TERMINAL_SHIFT_STATUSES",
    "TERMINAL_DONE_STATUSES",
    "TERMINAL_STATUS_ALIASES",
    "classify_terminal_status",
    "restore_persisted_watches",
    "EVENT_STALL_IDLE",
    "EVENT_STALL_SUBTREE",
    "EVENT_LOOP_SIGNATURE",
    "EVENT_BLAST_QUARANTINE",
    "EVENT_RESTART_TRIGGERED",
    "EVENT_RESTART_EXHAUSTED",
    "VALID_SUPERVISOR_EVENTS",
    "DEFAULT_RING_BUFFER_SIZE",
    "DEFAULT_LOOP_THRESHOLD",
    "DEFAULT_STALL_SECONDS",
    "DEFAULT_SUBTREE_STALL_SECONDS",
    "DEFAULT_SWARM_IDLE_GRACE",
    "ToolSignature",
    # Pure helpers
    "format_supervisor_summary",
    "is_retired_entry",
    "build_supervisor_event",
    "stable_hash",
    # Control-plane wiring helpers (W18 Epic M4)
    "validate_supervisor_contract",
    "build_typed_pivot_event",
    "route_supervisor_pivot",
    "record_supervisor_outcome",
    # OTP Supervisor primitives
    "SignatureRingBuffer",
    "extract_transcript_signatures",
    "find_child_transcript_paths",
    "detect_active_background_tasks",
    "snapshot_subtree_progress",
    "evaluate_stall_idle",
    "evaluate_stall_subtree",
    "evaluate_blast_quarantine",
    "RestartBudget",
    "attempt_one_for_one_restart",
    "load_watch_entries",
    "check_child_liveness",
    "has_active_descendants",
    # Extracted telemetry & liveness helpers
    "_has_recent_brain_or_swarm_activity",
    "_safe_cid",
    "_is_finite_num",
    "_parse_optional_bool",
    "_add_telemetry_cli_args",
    "_extract_telemetry_overrides",
    "_read_json_dict_quiet",
    "_extract_valid_telemetry",
    "load_pcp_telemetry",
    "_merge_telemetry",
    "_aggregate_child_telemetry",
    "_active_child_conversations",
    # Watch entrypoint
    "add_watch_cli_args",
    "cmd_watch",
    # Extracted lifecycle helpers
    "collect_live_shift_snapshot",
    "render_shift_handoff_md",
    "update_current_md",
    "_retire_conversation_quiet",
    "unretire_conversation_quiet",
    "_is_not_found_error",
    "_should_auto_pin_level",
    "_apply_conversation_pin",
    "discover_descendant_cids",
    "retire_conversation_tree",
    "VALID_ROTATE_TRIGGERS",
    "rotate_conversation",
    "_run_lifecycle_action",
    "cmd_close_wave",
    "cmd_rotate_shift",
    # Extracted card-hygiene & rebind subsystem
    "_DEAD_CONV_STATES",
    "_resolve_shifts_dir_for_manifest",
    "_norm_dedup_path_key",
    "_collect_deduped_card_paths",
    "_format_rebind_notice",
    "_notify_child_rebind",
    "_build_manifest_entry_from_card",
    "_is_l0_record",
    "_is_live_conv_state",
    "_stamp_retired_shift_cards",
    "prune_shift_cards",
    "cmd_prune_cards",
    "rebind_children",
    "cmd_rebind",
]


# ---------------------------------------------------------------------------
# Pure stdlib utility helpers (zero org_bus imports)
# ---------------------------------------------------------------------------

def _safe_dict(val: Any) -> dict[str, Any]:
    """Return `val` if it is a dict, otherwise an empty dict."""
    return val if isinstance(val, dict) else {}


def _safe_list(val: Any) -> list[Any]:
    """Return `val` if it is a list, otherwise an empty list."""
    return val if isinstance(val, list) else []


def _is_nonempty_str(val: Any) -> bool:
    return isinstance(val, str) and bool(val.strip())

def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_cid(conversation_id: str) -> str:
    """Sanitize conversation_id for safe state/sidecar filenames (matches pcp_recovery_hook.py)."""
    cid = str(conversation_id or "default").strip() or "default"
    return "".join(ch for ch in cid if ch.isalnum() or ch in ("-", "_"))[:64] or "default"


def _is_finite_num(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def _parse_optional_bool(raw: str) -> bool:
    low = str(raw or "").strip().lower()
    if low == "true":
        return True
    if low == "false":
        return False
    raise argparse.ArgumentTypeError(f"Expected 'true' or 'false', got {raw!r}.")


def _read_json_dict_quiet(path: pathlib.Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _atomic_write_text(path: pathlib.Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
        for attempt in range(5):
            try:
                os.replace(tmp, str(path))
                break
            except PermissionError:
                if attempt >= 4:
                    raise
                time.sleep(0.02 * (attempt + 1))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


_HELD_CARD_LOCKS = threading.local()


def _card_lock_key(path: pathlib.Path | str) -> str:
    if _bus_io_canonical_path_key is not None:
        return _bus_io_canonical_path_key(path)
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def _is_card_lock_held(path: pathlib.Path | str) -> bool:
    held = getattr(_HELD_CARD_LOCKS, "keys", None)
    return bool(held and _card_lock_key(path) in held)


def _atomic_write_json(path: pathlib.Path, obj: Any, *, indent: int = 2) -> None:
    if _bus_io_atomic_write_json is not None and not _is_card_lock_held(path):
        _bus_io_atomic_write_json(path, obj, indent=indent)
        return
    _atomic_write_text(path, json.dumps(obj, indent=indent) + "\n")


_FILE_THREAD_LOCKS_GUARD = threading.Lock()
_FILE_THREAD_LOCKS: dict[str, threading.Lock] = {}


def _get_file_thread_lock(lock_path: pathlib.Path) -> threading.Lock:
    key = os.path.normcase(os.path.abspath(str(lock_path)))
    with _FILE_THREAD_LOCKS_GUARD:
        lk = _FILE_THREAD_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _FILE_THREAD_LOCKS[key] = lk
        return lk


@contextlib.contextmanager
def _card_file_lock(
    card_path: pathlib.Path,
    *,
    timeout: float = 15.0,
    poll_interval: float = 0.02,
):
    """Cross-process + intra-process exclusive advisory lock for card JSON RMW writes."""
    resolved = pathlib.Path(card_path).resolve()
    key = _card_lock_key(resolved)
    held = getattr(_HELD_CARD_LOCKS, "keys", None)
    if held is None:
        held = set()
        _HELD_CARD_LOCKS.keys = held
    if key in held:
        yield
        return

    if _bus_io_file_lock is not None:
        with _bus_io_file_lock(resolved, timeout_s=max(0.05, float(timeout)), stale_s=60.0):
            held.add(key)
            try:
                yield
            finally:
                held.discard(key)
        return

    resolved.parent.mkdir(parents=True, exist_ok=True)
    lock_path = resolved.parent / f".{resolved.name}.lock"
    tlock = _get_file_thread_lock(lock_path)
    deadline = time.monotonic() + max(0.05, float(timeout))
    with tlock:
        fh = open(lock_path, "a+b")
        locked = False
        try:
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"\0")
                fh.flush()
            while True:
                try:
                    fh.seek(0)
                    if os.name == "nt":
                        import msvcrt

                        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except (OSError, BlockingIOError):
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"Timed out acquiring card lock for {resolved} after {timeout:.1f}s"
                        )
                    time.sleep(poll_interval)
            held.add(key)
            try:
                yield
            finally:
                held.discard(key)
        finally:
            if locked:
                try:
                    fh.seek(0)
                    if os.name == "nt":
                        import msvcrt

                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                fh.close()
            except OSError:
                pass


def _update_card_locked(
    card_path: pathlib.Path,
    *,
    expected_cid: str,
    mutate_fn: Callable[[dict[str, Any]], bool],
    write_json_fn: Callable[[pathlib.Path, Any], None] | None = None,
) -> bool:
    """Lock `card_path`, reload, verify CID identity, mutate, and atomically write if changed."""
    writer = write_json_fn or _atomic_write_json
    with _card_file_lock(card_path):
        if not card_path.is_file():
            return False
        latest = _read_json_dict_quiet(card_path)
        if latest is None:
            return False
        latest_cid = str(latest.get("conversation_id") or "").strip()
        if latest_cid != expected_cid:
            return False
        if not mutate_fn(latest):
            return False
        writer(card_path, latest)
        return True


def _append_jsonl_line(path: pathlib.Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")


def _sanitize_scope_segment(scope: str, *, label: str = "scope") -> str:
    cleaned = str(scope or "").strip()
    if (
        not cleaned
        or cleaned in (".", "..")
        or ".." in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or "\x00" in cleaned
        or not re.fullmatch(r"[A-Za-z0-9._-]+", cleaned)
    ):
        raise ValueError(
            f"Invalid {label} {scope!r}: must match [A-Za-z0-9._-]+ with no path separators or '..'."
        )
    return cleaned


def _default_run_cmd_capture(cmd: list[str], *, cwd: pathlib.Path | None = None) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd is not None else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except OSError as exc:
        return 127, "", str(exc)


def _default_parse_git_worktree_porcelain(text: str) -> list[dict[str, Any]]:
    worktrees: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None

    def _flush() -> None:
        nonlocal cur
        if cur is not None and cur.get("path"):
            worktrees.append(cur)
        cur = None

    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        if not line:
            _flush()
            continue
        if line.startswith("worktree "):
            _flush()
            cur = {
                "path": line[len("worktree "):].strip(),
                "head": "",
                "branch": "",
                "detached": False,
                "bare": False,
                "prunable": False,
            }
        elif cur is None:
            continue
        elif line.startswith("HEAD "):
            cur["head"] = line[len("HEAD "):].strip()
        elif line.startswith("branch "):
            b = line[len("branch "):].strip()
            if b.startswith("refs/heads/"):
                b = b[len("refs/heads/"):]
            cur["branch"] = b
        elif line == "detached":
            cur["detached"] = True
        elif line == "bare":
            cur["bare"] = True
        elif line == "prunable" or line.startswith("prunable "):
            cur["prunable"] = True
    _flush()
    return worktrees


def _default_normalize_owned_glob(pattern: str) -> str:
    raw = str(pattern or "").strip()
    if not raw:
        raise ValueError("owned_glob pattern cannot be empty.")
    posix = raw.replace("\\", "/")
    if posix.startswith("/") or re.match(r"^[a-zA-Z]:(/|$)", posix):
        raise ValueError(f"owned_glob {pattern!r} must be relative (absolute paths are not allowed).")
    parts: list[str] = []
    for seg in posix.split("/"):
        if not seg or seg == ".":
            continue
        if seg == "..":
            raise ValueError(f"owned_glob {pattern!r} must not contain path traversal '..'.")
        parts.append(seg)
    if not parts:
        raise ValueError(f"owned_glob {pattern!r} normalized to an empty path.")
    return "/".join(parts)


def _is_glob_segment(seg: str) -> bool:
    return any(ch in seg for ch in "*?[]")


def _literal_extension(seg: str) -> str | None:
    if "." not in seg:
        return None
    ext = seg.rsplit(".", 1)[1]
    if not ext or _is_glob_segment(ext):
        return None
    return ext


def _default_globs_may_overlap(pat_a: str, pat_b: str) -> bool:
    a = _default_normalize_owned_glob(pat_a).lower()
    b = _default_normalize_owned_glob(pat_b).lower()
    if a == b:
        return True
    if fnmatch.fnmatchcase(a, b) or fnmatch.fnmatchcase(b, a):
        return True
    sa = a.split("/")
    sb = b.split("/")
    for i in range(min(len(sa), len(sb))):
        pa, pb = sa[i], sb[i]
        if pa == "**" or pb == "**":
            return True
        ga, gb = _is_glob_segment(pa), _is_glob_segment(pb)
        if not ga and not gb:
            if pa != pb:
                return False
        elif ga and not gb:
            if not fnmatch.fnmatchcase(pb, pa):
                return False
        elif gb and not ga:
            if not fnmatch.fnmatchcase(pa, pb):
                return False
        else:
            if i == len(sa) - 1 and i == len(sb) - 1:
                ea, eb = _literal_extension(pa), _literal_extension(pb)
                if ea is not None and eb is not None and ea != eb:
                    return False
    return True


def _match_segments(path_parts: list[str], pat_parts: list[str]) -> bool:
    """Case-insensitive segment-aware glob matcher supporting `**` zero-or-more segments."""
    if not pat_parts:
        return not path_parts
    head = pat_parts[0]
    if head == "**":
        # Match zero segments or consume one segment and continue.
        if _match_segments(path_parts, pat_parts[1:]):
            return True
        return bool(path_parts) and _match_segments(path_parts[1:], pat_parts)
    if not path_parts:
        return False
    if fnmatch.fnmatchcase(path_parts[0], head):
        return _match_segments(path_parts[1:], pat_parts[1:])
    return False


def _path_matches_glob(rel_path: str, pattern: str, *, normalize_glob_fn: Callable[[str], str] | None = None) -> bool:
    norm_fn = normalize_glob_fn or _default_normalize_owned_glob
    try:
        np = norm_fn(rel_path).lower()
        ng = norm_fn(pattern).lower()
    except ValueError:
        return False
    if np == ng:
        return True
    if _match_segments(np.split("/"), ng.split("/")):
        return True
    return fnmatch.fnmatchcase(np, ng)


def _normalize_bus_level(raw: str | None, default: str = "l0") -> str:
    cleaned = str(raw or "").strip().lower()
    if not cleaned:
        return default
    if re.fullmatch(r"(?:l|level[-_\s]?)?([4-9]|\d{2,})", cleaned):
        raise ValueError(f"Fractalpus caps depth at L3 (got {raw!r}).")
    if cleaned in ("l0", "level0", "level-0", "0"):
        return "l0"
    if cleaned in ("l1", "level1", "level-1", "1"):
        return "l1"
    if cleaned in ("l2", "level2", "level-2", "2"):
        return "l2"
    if cleaned in ("l3", "level3", "level-3", "3"):
        return "l3"
    if cleaned == "worker":
        return "worker"
    return cleaned


def _extract_normalized_levels(records: list[dict[str, Any]]) -> set[str]:
    """Collect non-empty normalized bus levels from `pcp_level` / `level` fields."""
    levels: set[str] = set()
    for rec in records:
        if not isinstance(rec, dict):
            continue
        for key in ("pcp_level", "level"):
            raw = str(rec.get(key) or "").strip()
            if not raw:
                continue
            try:
                norm = _normalize_bus_level(raw, default="")
            except ValueError:
                continue
            if norm:
                levels.add(norm)
    return levels


def _format_level_display(norm_lvl: str) -> str:
    if norm_lvl in ("l0", "l1", "l2", "l3"):
        return norm_lvl.upper()
    return norm_lvl


def _default_brain_roots() -> list[pathlib.Path]:
    app_data = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
    roots = [pathlib.Path(app_data)] if app_data else []
    roots.append(pathlib.Path.home() / ".gemini" / "antigravity")
    return roots


def is_retired_entry(entry: dict[str, Any] | None, card: dict[str, Any] | None = None) -> bool:
    """Return True if a manifest/registry record OR its shift card is retired/archived.

    Fixes the Shift 5 dogfood catch where `retired: true` entries were still polled by `watch`.
    """
    for src in (entry, card):
        if not isinstance(src, dict):
            continue
        if bool(src.get("retired")):
            return True
        if bool(src.get("archived")):
            return True
        if bool(src.get("retired_utc")):
            return True
        status = str(src.get("status") or "").strip().lower()
        if status == "retired":
            return True
        title = str(src.get("title") or "").strip()
        if "[SHIFT-ENDED]" in title.upper():
            return True
        if isinstance(src.get("annotations"), dict):
            ann_title = str(src["annotations"].get("title") or "").strip()
            if "[SHIFT-ENDED]" in ann_title.upper():
                return True
    return False


def stable_hash(value: str, length: int = 12) -> str:
    """Deterministic SHA-256 hex digest prefix for ring-buffer signature keys."""
    digest = hashlib.sha256(str(value or "").encode("utf-8", errors="replace")).hexdigest()
    return digest[: max(4, int(length))]


def build_supervisor_event(
    event_type: str,
    *,
    slot: str,
    conversation_id: str,
    detail: str = "",
    data: dict[str, Any] | None = None,
    timestamp_utc: str = "",
) -> dict[str, Any]:
    """Construct a typed zero-token supervisor event dict."""
    if event_type not in VALID_SUPERVISOR_EVENTS:
        raise ValueError(f"Unknown supervisor event type {event_type!r}; expected one of {sorted(VALID_SUPERVISOR_EVENTS)}.")
    return {
        "event": event_type,
        "slot": str(slot or ""),
        "conversation_id": str(conversation_id or ""),
        "timestamp_utc": timestamp_utc or _utc_now_iso(),
        "detail": str(detail or ""),
        "data": dict(data) if isinstance(data, dict) else {},
    }


def _load_shift_cards_map(shifts_dir: pathlib.Path | None) -> dict[str, dict[str, Any]]:
    cards_by_cid: dict[str, dict[str, Any]] = {}
    if shifts_dir is None or not shifts_dir.is_dir():
        return cards_by_cid
    try:
        card_paths = sorted(shifts_dir.glob("*.json"))
    except OSError:
        return cards_by_cid
    for cp in card_paths:
        card = _read_json_dict_quiet(cp)
        if card is None:
            continue
        card_cid = str(card.get("conversation_id") or cp.stem).strip()
        if card_cid:
            cards_by_cid[card_cid] = card
    return cards_by_cid


# ---------------------------------------------------------------------------
# Extracted telemetry & liveness helpers (org_bus.py lines 1735–2005)
# ---------------------------------------------------------------------------

_BG_TASK_START_RE = re.compile(
    r'background\s+task\s+with\s+task\s+id:\s*(?:\\"|["\'`])?([A-Za-z0-9._:/-]+)',
    re.IGNORECASE,
)
_BG_TASK_FINISH_RE = re.compile(
    r'Task\s+id\s*(?:\\"|["\'`])?([A-Za-z0-9._:/-]+)(?:\\"|["\'`])?\s+'
    r'(?:finished|completed|failed|cancelled|canceled|killed|terminated|exited|stopped)',
    re.IGNORECASE,
)


def _clean_task_id(raw_tid: Any) -> str:
    return str(raw_tid or "").strip().strip("\"'").rstrip(".,;").strip("\"'")


def _extract_bg_record_texts(rec: Mapping[str, Any] | None, raw_line: str) -> list[str]:
    texts: list[str] = []
    if isinstance(rec, Mapping):
        content = rec.get("content")
        if isinstance(content, str) and content:
            texts.append(content)
        elif content is not None:
            try:
                texts.append(json.dumps(content, ensure_ascii=True))
            except (TypeError, ValueError):
                texts.append(str(content))
    if not texts and raw_line:
        texts.append(raw_line)
    elif raw_line and not isinstance(rec, Mapping):
        texts.append(raw_line)
    return texts


def _extract_killed_task_ids(obj: Any) -> list[str]:
    found: list[str] = []
    if not isinstance(obj, dict):
        return found
    for container_key in ("tool_calls", "calls", "events"):
        nested = obj.get(container_key)
        if isinstance(nested, list):
            for item in nested:
                found.extend(_extract_killed_task_ids(item))
    tool = ""
    for key in ("tool", "tool_name", "toolName", "name", "function"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            tool = val.strip().lower()
            break
    if tool == "manage_task":
        sources: list[dict[str, Any]] = [obj]
        for ak in ("args", "arguments", "input"):
            av = obj.get(ak)
            if isinstance(av, dict):
                sources.append(av)
            elif isinstance(av, str) and av.strip().startswith("{"):
                try:
                    parsed = json.loads(av)
                except ValueError:
                    parsed = None
                if isinstance(parsed, dict):
                    sources.append(parsed)
        action = ""
        tid = ""
        for src in sources:
            if not action:
                av = src.get("Action") if src.get("Action") is not None else src.get("action")
                if av is not None:
                    action = str(av).strip().strip("\"'").lower()
            if not tid:
                tv = src.get("TaskId") if src.get("TaskId") is not None else src.get("task_id")
                if tv is not None:
                    tid = _clean_task_id(tv)
        if action == "kill" and tid:
            found.append(tid)
    return found


def detect_active_background_tasks(
    cid: str,
    *,
    brain_roots: list[pathlib.Path] | None = None,
    active_window_s: float = DEFAULT_SWARM_IDLE_GRACE,
    max_task_age_s: float = 3600.0,
    entry: dict[str, Any] | None = None,
    now_s: float | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Detect active background tasks via tasks dir mtimes, unresolved transcript IDs, and tail RUNNING steps."""
    if not str(cid or "").strip():
        return False, {}
    safe_cid = _safe_cid(cid)
    if not safe_cid:
        return False, {}

    roots = list(brain_roots) if brain_roots is not None else _default_brain_roots()
    ref_now = time.time() if now_s is None else float(now_s)
    effective_max_age = max(float(max_task_age_s), float(active_window_s), 60.0)

    tasks_dirs: list[pathlib.Path] = []
    seen_task_dirs: set[str] = set()
    tx_paths: list[pathlib.Path] = []
    seen_tx_paths: set[str] = set()

    def _add_tasks_dir(p: pathlib.Path) -> None:
        key = os.path.normcase(os.path.abspath(str(p)))
        if key in seen_task_dirs:
            return
        seen_task_dirs.add(key)
        if p.is_dir():
            tasks_dirs.append(p)

    def _add_tx_path(p: pathlib.Path) -> None:
        key = os.path.normcase(os.path.abspath(str(p)))
        if key in seen_tx_paths:
            return
        seen_tx_paths.add(key)
        if p.is_file():
            tx_paths.append(p)

    for root in roots:
        _add_tasks_dir(root / "brain" / safe_cid / ".system_generated" / "tasks")
        _add_tasks_dir(root / safe_cid / ".system_generated" / "tasks")
        _add_tx_path(root / "brain" / safe_cid / ".system_generated" / "logs" / "transcript.jsonl")
        _add_tx_path(root / safe_cid / ".system_generated" / "logs" / "transcript.jsonl")

    for extra_tx in find_child_transcript_paths(cid, entry=entry, brain_roots=brain_roots):
        if extra_tx.suffix.lower() == ".jsonl":
            _add_tx_path(extra_tx)

    # Collect task log files upfront so Signal B can fall back to task log mtimes.
    task_files: list[tuple[pathlib.Path, float]] = []
    task_file_mtimes_by_key: dict[str, float] = {}
    for tdir in tasks_dirs:
        try:
            dir_entries = list(tdir.iterdir())
        except OSError:
            continue
        for f in dir_entries:
            try:
                if not f.is_file():
                    continue
                mtime = float(f.stat().st_mtime)
            except OSError:
                continue
            task_files.append((f, mtime))
            prev_stem = task_file_mtimes_by_key.get(f.stem)
            if prev_stem is None or mtime > prev_stem:
                task_file_mtimes_by_key[f.stem] = mtime
            prev_name = task_file_mtimes_by_key.get(f.name)
            if prev_name is None or mtime > prev_name:
                task_file_mtimes_by_key[f.name] = mtime

    # Pass 1: parse transcript tails chronologically for active/finished task IDs and last non-hook steps.
    active_tasks: dict[str, dict[str, Any]] = {}
    finished_task_ids: set[str] = set()
    last_non_hook_entries: list[tuple[dict[str, Any], float]] = []

    def _mark_task_started(tid: str, *, created_ts: float | None, tx_mtime: float) -> None:
        active_tasks[tid] = {
            "created_ts": created_ts,
            "tx_mtime": tx_mtime,
        }
        finished_task_ids.discard(tid)

    def _mark_task_finished(tid: str) -> None:
        active_tasks.pop(tid, None)
        finished_task_ids.add(tid)
        if "/" not in tid:
            for k in list(active_tasks):
                if k.rsplit("/", 1)[-1] == tid:
                    active_tasks.pop(k, None)

    for tx_path in tx_paths:
        try:
            tx_mtime = float(tx_path.stat().st_mtime)
        except OSError:
            continue
        text = _read_tail_text(tx_path, tail_bytes=524288)
        if not text:
            continue
        last_non_hook: dict[str, Any] | None = None
        for raw_line in text.splitlines():
            stripped = raw_line.strip().lstrip("\ufeff")
            if not stripped:
                continue
            rec: dict[str, Any] | None = None
            if stripped.startswith("{"):
                try:
                    parsed = json.loads(stripped)
                    if isinstance(parsed, dict):
                        rec = parsed
                except ValueError:
                    rec = None

            texts = _extract_bg_record_texts(rec, stripped)
            rec_created_at = rec.get("created_at") if isinstance(rec, dict) else None
            rec_ts = _parse_iso_utc_ts(rec_created_at) if rec_created_at is not None else None
            rec_status = str(rec.get("status") or "").strip().upper() if isinstance(rec, dict) else ""

            for txt in texts:
                for m in _BG_TASK_START_RE.finditer(txt):
                    tid = _clean_task_id(m.group(1))
                    if tid:
                        _mark_task_started(tid, created_ts=rec_ts, tx_mtime=tx_mtime)
            if isinstance(rec, dict) and rec_status in {"RUNNING", "IN_PROGRESS"}:
                for fk in ("task_id", "background_task_id"):
                    fv = _clean_task_id(rec.get(fk))
                    if fv:
                        _mark_task_started(fv, created_ts=rec_ts, tx_mtime=tx_mtime)

            for txt in texts:
                for m in _BG_TASK_FINISH_RE.finditer(txt):
                    tid = _clean_task_id(m.group(1))
                    if tid:
                        _mark_task_finished(tid)

            if isinstance(rec, dict):
                for ktid in _extract_killed_task_ids(rec):
                    _mark_task_finished(ktid)

                type_up = str(rec.get("type") or "").strip().upper()
                if type_up != "SYSTEM_MESSAGE":
                    last_non_hook = rec

        if last_non_hook is not None:
            last_non_hook_entries.append((last_non_hook, tx_mtime))

    active_short_ids = {k.rsplit("/", 1)[-1] for k in active_tasks}
    finished_short_ids = {k.rsplit("/", 1)[-1] for k in finished_task_ids}
    bare_finished_ids = {k for k in finished_task_ids if "/" not in k}

    # Signal B: unresolved background task IDs within effective_max_age.
    unresolved_tasks: list[str] = []
    for tid, meta in active_tasks.items():
        short_tid = tid.rsplit("/", 1)[-1]
        start_ts = meta.get("created_ts")
        if start_ts is None:
            start_ts = task_file_mtimes_by_key.get(short_tid)
        if start_ts is None:
            start_ts = task_file_mtimes_by_key.get(f"{short_tid}.log")
        if start_ts is None:
            start_ts = meta.get("tx_mtime")
        if start_ts is not None and (ref_now - float(start_ts)) <= effective_max_age:
            unresolved_tasks.append(tid)

    # Signal C: last non-hook step in transcript is RUNNING / IN_PROGRESS.
    running_tail_step: dict[str, Any] | None = None
    for last_rec, tx_mtime in last_non_hook_entries:
        st_up = str(last_rec.get("status") or "").strip().upper()
        if st_up not in {"RUNNING", "IN_PROGRESS"}:
            continue
        step_tids: list[str] = []
        for fk in ("task_id", "background_task_id"):
            fv = _clean_task_id(last_rec.get(fk))
            if fv:
                step_tids.append(fv)
        for txt in _extract_bg_record_texts(last_rec, ""):
            for m in _BG_TASK_START_RE.finditer(txt):
                mtid = _clean_task_id(m.group(1))
                if mtid:
                    step_tids.append(mtid)
        if any(
            t in finished_task_ids
            or ("/" not in t and t in finished_short_ids and t not in active_short_ids)
            or (t not in active_tasks and t.rsplit("/", 1)[-1] in bare_finished_ids)
            for t in step_tids
        ):
            continue
        rec_ts = _parse_iso_utc_ts(last_rec.get("created_at"))
        step_ts = rec_ts if rec_ts is not None else tx_mtime
        if (ref_now - float(step_ts)) <= effective_max_age:
            running_tail_step = {
                "status": st_up,
                "type": str(last_rec.get("type") or ""),
                "created_at": str(last_rec.get("created_at") or ""),
            }
            break

    # Signal A: recently modified non-finished files in .system_generated/tasks/.
    recent_task_files: list[str] = []
    best_age: float | None = None
    for f, mtime in task_files:
        if (f.stem in finished_short_ids or f.name in finished_short_ids) and (
            f.stem not in active_short_ids
        ):
            continue
        age_s = ref_now - mtime
        if age_s <= active_window_s:
            recent_task_files.append(f.name)
            if best_age is None or age_s < best_age:
                best_age = age_s

    if recent_task_files or unresolved_tasks or running_tail_step is not None:
        signals: list[str] = []
        if recent_task_files:
            signals.append("tasks_dir_mtime")
        if unresolved_tasks:
            signals.append("transcript_unresolved_task")
        if running_tail_step is not None:
            signals.append("transcript_running_step")
        return True, {
            "reason": "active_background_task",
            "signals": signals,
            "active_task_files": sorted(set(recent_task_files)),
            "unresolved_task_ids": sorted(set(unresolved_tasks)),
            "running_step": running_tail_step,
            "latest_mtime_age_s": round(best_age, 2) if best_age is not None else None,
        }
    return False, {}


def _has_recent_brain_or_swarm_activity(
    cid: str,
    *,
    grace_seconds: float = DEFAULT_SWARM_IDLE_GRACE,
    brain_roots: list[pathlib.Path] | None = None,
) -> bool:
    """Detect active `/swarm` workers, subagents, or background tasks under `brain/<cid>`."""
    if not cid:
        return False
    bg_active, _ = detect_active_background_tasks(
        cid,
        brain_roots=brain_roots,
        active_window_s=grace_seconds,
    )
    if bg_active:
        return True
    safe_cid = _safe_cid(cid)
    roots = list(brain_roots) if brain_roots is not None else _default_brain_roots()
    now = time.time()
    for root in roots:
        brain_dir = root / "brain" / safe_cid / ".system_generated"
        swarm_dir = brain_dir / "swarm"
        subagents_dir = brain_dir / "subagents"
        if not swarm_dir.is_dir() and not subagents_dir.is_dir():
            continue
        newest = 0.0
        for sub in (swarm_dir, subagents_dir):
            if not sub.is_dir():
                continue
            try:
                newest = max(newest, sub.stat().st_mtime)
                for child in sub.iterdir():
                    try:
                        newest = max(newest, child.stat().st_mtime)
                    except OSError:
                        pass
            except OSError:
                pass
        if newest > 0 and (now - newest) <= grace_seconds:
            return True
    return False


def _add_telemetry_cli_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--artifact-dir", default="", help="Optional artifact directory for locating scratch/.pcp_state.json")
    parser.add_argument("--steps", type=int, default=None, help="Explicit total steps telemetry override")
    parser.add_argument("--ops-steps", type=int, default=None, help="Explicit ops steps telemetry override")
    parser.add_argument("--strategy-steps", type=int, default=None, help="Explicit strategy steps telemetry override")
    parser.add_argument("--compactions", type=int, default=None, help="Explicit compactions telemetry override")
    parser.add_argument("--ci-caught", type=_parse_optional_bool, default=None, metavar="{true,false}", help="Explicit ci_caught telemetry override")
    parser.add_argument("--ci-failed", type=_parse_optional_bool, default=None, metavar="{true,false}", help="Explicit ci_failed telemetry override")
    parser.add_argument("--ci-passed", type=_parse_optional_bool, default=None, metavar="{true,false}", help="Explicit ci_passed telemetry override")


def _extract_telemetry_overrides(args: argparse.Namespace) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in _TELEMETRY_INT_KEYS:
        val = getattr(args, key, None)
        if _is_finite_num(val):
            out[key] = int(val)
    for key in _TELEMETRY_BOOL_KEYS:
        val = getattr(args, key, None)
        if isinstance(val, bool):
            out[key] = val
    return out


def _extract_valid_telemetry(data: dict[str, Any]) -> dict[str, Any]:
    """Extract only real observed telemetry fields (strict anti-fabrication)."""
    out: dict[str, Any] = {}
    for key in ("compactions", "steps"):
        val = data.get(key)
        if _is_finite_num(val):
            out[key] = int(val)
    ops_val = data.get("ops_steps")
    strat_val = data.get("strategy_steps")
    if _is_finite_num(ops_val) and _is_finite_num(strat_val):
        ops_int = int(ops_val)
        strat_int = int(strat_val)
        if ops_int + strat_int > 0:
            out["ops_steps"] = ops_int
            out["strategy_steps"] = strat_int
    for key in _TELEMETRY_BOOL_KEYS:
        val = data.get(key)
        if isinstance(val, bool):
            out[key] = val
    return out


def load_pcp_telemetry(
    conversation_id: str,
    *,
    search_dirs: list[pathlib.Path] | None = None,
    artifact_dir: str = "",
) -> dict[str, Any]:
    """Load real observed PCP recovery telemetry for `conversation_id` (first matching JSON wins)."""
    cid = str(conversation_id or "").strip()
    if not cid:
        return {}
    safe_cid = _safe_cid(cid)
    candidates: list[pathlib.Path] = []
    if str(artifact_dir or "").strip():
        candidates.append(pathlib.Path(artifact_dir) / "scratch" / ".pcp_state.json")
    for root in _default_brain_roots():
        p = root / "brain" / safe_cid / "scratch" / ".pcp_state.json"
        if p.is_file():
            candidates.append(p)
    candidates.append(pathlib.Path(tempfile.gettempdir()) / f"fractalpus_pcp_state_{safe_cid}.json")

    for path in candidates:
        if not path.is_file():
            continue
        data = _read_json_dict_quiet(path)
        if data is None:
            continue
        file_cid = str(data.get("conversation_id") or "").strip()
        if file_cid != cid:
            continue
        return _extract_valid_telemetry(data)

    for d in (search_dirs or []):
        if d is None:
            continue
        sidecar = pathlib.Path(d) / f"manifest_telemetry_{safe_cid}.json"
        if not sidecar.is_file():
            continue
        data = _read_json_dict_quiet(sidecar)
        if data is None:
            continue
        convs = data.get("conversations")
        if not isinstance(convs, list):
            continue
        for entry in convs:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("conversation_id") or "").strip() == cid:
                return _extract_valid_telemetry(entry)
    return {}


def _merge_telemetry(
    target: dict[str, Any],
    source: dict[str, Any],
    overrides: dict[str, Any] | None = None,
) -> list[str]:
    """Fill missing keys from `source` without clobbering, then apply explicit `overrides`."""
    changed: list[str] = []
    for key, val in source.items():
        if val is None:
            continue
        if key not in target or target[key] is None:
            target[key] = val
            if key not in changed:
                changed.append(key)
    for key, val in (overrides or {}).items():
        if val is None:
            continue
        if key not in target or target[key] != val or type(target[key]) is not type(val):
            target[key] = val
            if key not in changed:
                changed.append(key)
    return changed


def _aggregate_child_telemetry(
    children: list[dict[str, Any]],
    *,
    artifact_dir: str = "",
) -> tuple[dict[str, Any], int]:
    """Aggregate child telemetry across DONE.json + PCP state without fabricating missing metrics."""
    num_buckets: dict[str, list[int]] = {k: [] for k in _TELEMETRY_INT_KEYS}
    bool_buckets: dict[str, list[bool]] = {k: [] for k in _TELEMETRY_BOOL_KEYS}
    children_reported = 0

    for child in children:
        cid = str(child.get("conversation_id") or "").strip()
        raw_dp = str(child.get("done_sentinel") or "").strip()
        done_path = pathlib.Path(raw_dp) if raw_dp else None
        child_tel: dict[str, Any] = {}
        if done_path is not None and done_path.is_file():
            done_data = _read_json_dict_quiet(done_path)
            if done_data is not None:
                done_cid = str(done_data.get("conversation_id") or "").strip()
                if not cid or done_cid == cid:
                    child_tel = _extract_valid_telemetry(done_data)
        search_dirs = [done_path.parent] if done_path is not None else []
        if cid:
            pcp_tel = load_pcp_telemetry(cid, search_dirs=search_dirs, artifact_dir=artifact_dir)
            _merge_telemetry(child_tel, pcp_tel)
        if not child_tel:
            continue
        children_reported += 1
        for key in _TELEMETRY_INT_KEYS:
            if key in child_tel and _is_finite_num(child_tel[key]):
                num_buckets[key].append(int(child_tel[key]))
        for key in _TELEMETRY_BOOL_KEYS:
            if key in child_tel and isinstance(child_tel[key], bool):
                bool_buckets[key].append(child_tel[key])

    agg: dict[str, Any] = {}
    for key in _TELEMETRY_INT_KEYS:
        if num_buckets[key]:
            agg[key] = sum(num_buckets[key])
    if bool_buckets["ci_failed"]:
        agg["ci_failed"] = any(bool_buckets["ci_failed"])
    if bool_buckets["ci_caught"]:
        agg["ci_caught"] = any(bool_buckets["ci_caught"])
    if bool_buckets["ci_passed"]:
        agg["ci_passed"] = all(bool_buckets["ci_passed"])
    return agg, children_reported


def _default_check_done_minimal(dp: pathlib.Path, *, expected_cid: str, expected_slot: str) -> tuple[bool, str]:
    """Fallback DONE sentinel check when `org_bus._check_matching_done_sentinel` is not injected."""
    if not dp.is_file():
        return False, "missing"
    data = _read_json_dict_quiet(dp)
    if data is None:
        return False, "INVALID_DONE(invalid_json_or_non_dict)"
    file_cid = str(data.get("conversation_id") or "").strip()
    if expected_cid and file_cid and file_cid != expected_cid:
        return False, "STALE_DONE"
    file_slot = str(data.get("slot") or "").strip()
    if expected_slot and file_slot and file_slot != expected_slot:
        return False, f"INVALID_DONE(slot_mismatch:got={file_slot!r},expected={expected_slot!r})"
    classified = classify_terminal_status(data.get("status"), data)
    if not classified["is_terminal"]:
        return False, f"INVALID_DONE(invalid_done_status:{classified['terminal_status']!r})"
    if expected_cid and file_cid != expected_cid:
        return (False, "STALE_DONE") if file_cid else (False, "INVALID_DONE(missing_conversation_id)")
    return True, "DONE"


def _resolve_global_runtime_shifts_dir(ws_hint: pathlib.Path | None = None) -> pathlib.Path | None:
    """Resolve global `paths.ops_runtime_dir/shifts` via `config_loader`, if available."""
    try:
        import config_loader  # type: ignore

        paths_cfg = config_loader.resolve_paths(ws_hint)
        raw_ops = str(paths_cfg.get("ops_runtime_dir") or "").strip()
        if raw_ops:
            return pathlib.Path(raw_ops).resolve() / "shifts"
    except Exception:
        pass
    return None


def _collect_candidate_shifts_dirs(
    shifts_dir: pathlib.Path | None,
    entry: dict[str, Any] | None = None,
) -> list[pathlib.Path]:
    """Collect deduplicated existing shift directories across watched, global runtime, and entry worktrees."""
    candidates: list[pathlib.Path] = []
    seen: set[str] = set()

    def _add(p: pathlib.Path | None) -> None:
        if p is None:
            return
        try:
            rp = p.resolve()
        except OSError:
            rp = p
        key = str(rp)
        if key in seen:
            return
        seen.add(key)
        if rp.is_dir():
            candidates.append(rp)

    _add(shifts_dir)

    ws_hint: pathlib.Path | None = None
    if shifts_dir is not None:
        ws_hint = shifts_dir.parent.parent if shifts_dir.parent.name == ".ops" else shifts_dir.parent
    _add(_resolve_global_runtime_shifts_dir(ws_hint))

    if isinstance(entry, dict):
        for k in ("entry_repo_root", "repo_root", "entry_cwd", "cwd", "workspace"):
            raw = str(entry.get(k) or "").strip()
            if raw:
                _add(pathlib.Path(raw) / ".ops" / "shifts")
    return candidates


def _iter_manifest_records(payload: Any) -> list[dict[str, Any]]:
    """Extract child shift/task dicts from a manifest or registry JSON payload."""
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if not isinstance(payload, dict):
        return []
    records: list[dict[str, Any]] = []
    container_keys = ("children", "entries", "l3s", "tasks", "shifts", "workers", "items", "registry")
    has_container = False
    for k in container_keys:
        if k in payload:
            has_container = True
            val = payload[k]
            if isinstance(val, list):
                records.extend(item for item in val if isinstance(item, dict))
            elif isinstance(val, dict):
                records.extend(item for item in val.values() if isinstance(item, dict))
    if not has_container and any(k in payload for k in ("conversation_id", "cid", "status", "slot")):
        records.append(payload)
    return records


def _active_children_from_manifests(
    parent_cid: str,
    entry: dict[str, Any] | None,
    checker: Callable[..., tuple[bool, str]],
) -> list[str]:
    """Return active child conversation IDs from entry child manifests and L3 registries."""
    if not isinstance(entry, dict) or not parent_cid:
        return []
    active: list[str] = []
    seen_files: set[str] = set()
    records: list[dict[str, Any]] = []

    raw_cm = entry.get("child_manifest")
    if isinstance(raw_cm, dict):
        records.extend(_iter_manifest_records(raw_cm))
    elif isinstance(raw_cm, str) and raw_cm.strip():
        cm_path = pathlib.Path(raw_cm.strip())
        seen_files.add(str(cm_path))
        if cm_path.is_file():
            try:
                records.extend(_iter_manifest_records(json.loads(cm_path.read_text(encoding="utf-8", errors="replace"))))
            except Exception:
                pass

    search_dirs: list[pathlib.Path] = []
    for k in ("output_dir", "entry_dir"):
        raw_d = str(entry.get(k) or "").strip()
        if raw_d:
            search_dirs.append(pathlib.Path(raw_d))
    raw_ds = str(entry.get("done_sentinel") or "").strip()
    if raw_ds:
        search_dirs.append(pathlib.Path(raw_ds).parent)

    for d in search_dirs:
        if not d.is_dir():
            continue
        manifest_paths: list[pathlib.Path] = [d / "l3_registry.json", d / "child_manifest.json"]
        try:
            manifest_paths.extend(sorted(d.glob("l3*.json")))
        except OSError:
            pass
        for mp in manifest_paths:
            key = str(mp)
            if key in seen_files or not mp.is_file():
                continue
            seen_files.add(key)
            try:
                records.extend(_iter_manifest_records(json.loads(mp.read_text(encoding="utf-8", errors="replace"))))
            except Exception:
                continue

    for rec in records:
        rec_pcid = str(rec.get("parent_conversation_id") or "").strip()
        if rec_pcid and rec_pcid != parent_cid:
            continue
        status = str(rec.get("status") or "").strip().lower()
        if status in TERMINAL_SHIFT_STATUSES or is_retired_entry(rec):
            continue
        child_cid = str(rec.get("conversation_id") or rec.get("cid") or rec.get("id") or "").strip()
        child_slot = str(rec.get("slot") or "").strip()
        raw_dp = str(rec.get("done_sentinel") or rec.get("done_path") or "").strip()
        if raw_dp:
            dp = pathlib.Path(raw_dp)
            if dp.is_file():
                done_ok, _ = checker(dp, expected_cid=child_cid, expected_slot=child_slot)
                if done_ok:
                    continue
        if child_cid and child_cid != parent_cid and child_cid not in active:
            active.append(child_cid)
    return active


def _active_child_conversations(
    parent_cid: str,
    shifts_dir: pathlib.Path | None,
    *,
    check_done_fn: Callable[..., tuple[bool, str]] | None = None,
    entry: dict[str, Any] | None = None,
) -> list[str]:
    """Return active child conversation IDs whose shift card or manifest names `parent_cid` as parent."""
    pcid = str(parent_cid or "").strip()
    if not pcid:
        return []
    checker = check_done_fn or _default_check_done_minimal
    active: list[str] = []
    seen_cids: set[str] = set()

    for sdir in _collect_candidate_shifts_dirs(shifts_dir, entry=entry):
        try:
            card_paths = sorted(sdir.glob("*.json"))
        except OSError:
            continue
        for card_path in card_paths:
            card = _read_json_dict_quiet(card_path)
            if card is None:
                continue
            if str(card.get("parent_conversation_id") or card.get("parent_cid") or "").strip() != pcid:
                continue
            status = str(card.get("status") or "").strip().lower()
            if status in TERMINAL_SHIFT_STATUSES or is_retired_entry(card):
                continue
            child_cid = str(card.get("conversation_id") or card_path.stem).strip()
            child_slot = str(card.get("slot") or "").strip()
            raw_dp = str(card.get("done_sentinel") or "").strip()
            if raw_dp:
                dp = pathlib.Path(raw_dp)
                if dp.is_file():
                    done_ok, _ = checker(
                        dp,
                        expected_cid=child_cid,
                        expected_slot=child_slot,
                    )
                    if done_ok:
                        continue
            if child_cid and child_cid not in seen_cids:
                seen_cids.add(child_cid)
                active.append(child_cid)

    for m_cid in _active_children_from_manifests(pcid, entry, checker):
        if m_cid not in seen_cids:
            seen_cids.add(m_cid)
            active.append(m_cid)
    return active


def has_active_descendants(
    parent_cid: str,
    shifts_dir: pathlib.Path | None,
    *,
    check_done_fn: Callable[..., tuple[bool, str]] | None = None,
    active_children_fn: Callable[[str, pathlib.Path | None], list[str]] | None = None,
    max_depth: int = 3,
    entry: dict[str, Any] | None = None,
) -> list[str]:
    """Breadth-first scan for active descendant conversation IDs (cycle-safe, max depth bounded)."""
    root_cid = str(parent_cid or "").strip()
    if not root_cid:
        return []
    if active_children_fn is None and not _collect_candidate_shifts_dirs(shifts_dir, entry=entry) and not isinstance(entry, dict):
        return []
    contract_max_depth = OrgPhysicsContract().max_depth
    effective_max_depth = min(max(0, int(max_depth)), contract_max_depth)
    get_kids = active_children_fn or (
        lambda cid, sd: _active_child_conversations(
            cid,
            sd,
            check_done_fn=check_done_fn,
            entry=entry if cid == root_cid else None,
        )
    )
    visited: set[str] = {root_cid}
    descendants: list[str] = []
    queue: collections.deque[tuple[str, int]] = collections.deque([(root_cid, 0)])
    while queue:
        cur_cid, depth = queue.popleft()
        if depth >= effective_max_depth:
            continue
        for child_cid in get_kids(cur_cid, shifts_dir):
            if child_cid in visited:
                continue
            visited.add(child_cid)
            descendants.append(child_cid)
            queue.append((child_cid, depth + 1))
    return descendants


def check_child_liveness(
    cid: str | dict[str, Any],
    shifts_dir: pathlib.Path | None = None,
    *,
    grace_seconds: float = DEFAULT_SWARM_IDLE_GRACE,
    max_task_age_s: float = 3600.0,
    has_recent_activity_fn: Callable[..., bool] | None = None,
    active_children_fn: Callable[[str, pathlib.Path | None], list[str]] | None = None,
    check_done_fn: Callable[..., tuple[bool, str]] | None = None,
    brain_roots: list[pathlib.Path] | None = None,
    entry: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Check whether `cid` has active `/swarm`/subagent activity or live descendant conversations."""
    if isinstance(cid, dict):
        if entry is None:
            entry = cid
        cid = str(cid.get("conversation_id") or cid.get("cid") or "").strip()
    background_task_busy, background_task_info = detect_active_background_tasks(
        cid,
        brain_roots=brain_roots,
        active_window_s=grace_seconds,
        max_task_age_s=max_task_age_s,
        entry=entry,
    )
    if background_task_busy:
        swarm_busy = True
    elif has_recent_activity_fn is not None:
        swarm_busy = bool(has_recent_activity_fn(cid, grace_seconds=grace_seconds))
    else:
        swarm_busy = bool(
            _has_recent_brain_or_swarm_activity(
                cid, grace_seconds=grace_seconds, brain_roots=brain_roots
            )
        )
    active_descendants: list[str] = []
    children_busy = False
    if not swarm_busy:
        active_descendants = has_active_descendants(
            cid,
            shifts_dir,
            check_done_fn=check_done_fn,
            active_children_fn=active_children_fn,
            entry=entry,
        )
        children_busy = bool(active_descendants)
    reason = (
        "active_background_task"
        if background_task_busy
        else ("swarm_active" if swarm_busy else ("children_active" if children_busy else "idle"))
    )
    out: dict[str, Any] = {
        "background_task_busy": background_task_busy,
        "swarm_busy": swarm_busy,
        "children_busy": children_busy,
        "has_active_descendants": children_busy,
        "active_descendants": active_descendants,
        "active_children": active_descendants,
        "busy": swarm_busy or children_busy,
        "reason": reason,
    }
    if background_task_busy and background_task_info:
        out["active_background_task"] = background_task_info
    return out


# ---------------------------------------------------------------------------
# Erlang/OTP Zero-Token Supervisor Primitives (Issue #115)
# ---------------------------------------------------------------------------

class SignatureRingBuffer:
    """Fixed-capacity ring buffer of `(tool, target_hash, error_hash)` signatures."""

    def __init__(self, max_size: int = DEFAULT_RING_BUFFER_SIZE) -> None:
        self.max_size = max(1, int(max_size))
        self._buf: collections.deque[ToolSignature] = collections.deque(maxlen=self.max_size)

    def push(
        self,
        tool: str,
        target: str,
        error: str,
        *,
        is_already_hashed: bool = False,
    ) -> ToolSignature:
        norm_tool = str(tool or "unknown").strip().lower() or "unknown"
        t_hash = str(target) if is_already_hashed else stable_hash(target)
        e_hash = str(error) if is_already_hashed else stable_hash(error)
        sig: ToolSignature = (norm_tool, t_hash, e_hash)
        self._buf.append(sig)
        return sig

    def push_signature(self, sig: ToolSignature) -> ToolSignature:
        return self.push(sig[0], sig[1], sig[2], is_already_hashed=True)

    def signatures(self) -> list[ToolSignature]:
        return list(self._buf)

    def __len__(self) -> int:
        return len(self._buf)

    def max_repeat_count(self) -> tuple[ToolSignature | None, int]:
        if not self._buf:
            return None, 0
        counts = collections.Counter(self._buf)
        sig, count = counts.most_common(1)[0]
        return sig, count

    def detect_loop(self, threshold: int = DEFAULT_LOOP_THRESHOLD) -> dict[str, Any] | None:
        limit = max(2, int(threshold))
        sig, count = self.max_repeat_count()
        if sig is not None and count >= limit:
            return {
                "signature": list(sig),
                "tool": sig[0],
                "target_hash": sig[1],
                "error_hash": sig[2],
                "count": count,
                "threshold": limit,
            }
        return None


def _stringify_target(raw_target: Any) -> str:
    if isinstance(raw_target, str):
        return raw_target.strip()
    if raw_target is None:
        return ""
    try:
        return json.dumps(raw_target, sort_keys=True, ensure_ascii=True)
    except (TypeError, ValueError):
        return str(raw_target).strip()


def _extract_error_string(rec: dict[str, Any]) -> str:
    """Return a normalized non-empty error string if `rec` represents a tool failure."""
    for key in ("error", "error_message", "errorMessage", "stderr", "err", "exception"):
        val = rec.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    exit_code = rec.get("exit_code")
    if exit_code is None:
        exit_code = rec.get("exitCode")
    if _is_finite_num(exit_code) and int(exit_code) != 0:
        return f"exit_code={int(exit_code)}"
    if bool(rec.get("is_error")) or bool(rec.get("isError")):
        return "is_error=true"
    status = str(rec.get("status") or "").strip().lower()
    if status in ("error", "failed", "failure", "timeout"):
        return f"status={status}"
    return ""


def _iter_signature_records(obj: Any, *, include_non_errors: bool = False) -> list[tuple[str, str, str]]:
    out: list[tuple[str, str, str]] = []
    if not isinstance(obj, dict):
        return out

    # Unwrap common nested containers such as `tool_calls` or `events`.
    for container_key in ("tool_calls", "calls", "events", "errors"):
        nested = obj.get(container_key)
        if isinstance(nested, list):
            for item in nested:
                if isinstance(item, dict):
                    out.extend(_iter_signature_records(item, include_non_errors=include_non_errors))

    tool = ""
    for key in ("tool", "tool_name", "toolName", "name", "function"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            tool = val.strip()
            break
    if not tool:
        return out

    error_str = _extract_error_string(obj)
    if not error_str and not include_non_errors:
        return out

    target_val: Any = None
    for key in ("target", "path", "file_path", "filePath", "command", "CommandLine", "url", "args", "arguments", "input"):
        if key in obj and obj[key] is not None:
            target_val = obj[key]
            break
    out.append((tool, _stringify_target(target_val), error_str))
    return out


def _read_tail_text(path: pathlib.Path, tail_bytes: int = 131072, *, start_offset: int = 0) -> str:
    try:
        size = path.stat().st_size
        offset = max(0, int(start_offset))
        if offset >= size:
            return ""
        read_from = max(size - tail_bytes, offset)
        with path.open("rb") as fh:
            fh.seek(read_from)
            raw = fh.read()
        if read_from > offset:
            # Drop partial first line when seeking mid-file past `offset`.
            nl = raw.find(b"\n")
            if nl >= 0:
                raw = raw[nl + 1 :]
        text = raw.decode("utf-8", errors="replace")
        return text.lstrip("\ufeff") if read_from == 0 else text
    except OSError:
        return ""


def _read_json_sidecar_text(path: pathlib.Path, *, max_bytes: int = 4 * 1024 * 1024) -> str:
    try:
        size = path.stat().st_size
        if size > max_bytes:
            return ""
        return path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return ""


def extract_transcript_signatures(
    paths: list[pathlib.Path],
    *,
    max_size: int = DEFAULT_RING_BUFFER_SIZE,
    tail_bytes: int = 131072,
    include_non_errors: bool = False,
    start_offsets: dict[str, int] | None = None,
    max_json_bytes: int = 4 * 1024 * 1024,
) -> SignatureRingBuffer:
    """Populate a `SignatureRingBuffer` from child `transcript.jsonl` and JSON sidecar files."""
    ring = SignatureRingBuffer(max_size=max_size)
    offsets = start_offsets or {}
    for raw_path in paths:
        p = pathlib.Path(raw_path)
        if not p.is_file():
            continue
        if p.suffix.lower() == ".json":
            text = _read_json_sidecar_text(p, max_bytes=max_json_bytes)
            if not text.strip():
                continue
            try:
                parsed = json.loads(text)
            except ValueError:
                continue
            items = parsed if isinstance(parsed, list) else [parsed]
            for item in items:
                for tool, target, error in _iter_signature_records(item, include_non_errors=include_non_errors):
                    ring.push(tool, target, error)
        else:
            start_off = int(offsets.get(os.path.normcase(str(p)), 0))
            text = _read_tail_text(p, tail_bytes=tail_bytes, start_offset=start_off)
            if not text.strip():
                continue
            for line in text.splitlines():
                stripped = line.strip()
                if not stripped or not stripped.startswith("{"):
                    continue
                try:
                    item = json.loads(stripped)
                except ValueError:
                    continue
                for tool, target, error in _iter_signature_records(item, include_non_errors=include_non_errors):
                    ring.push(tool, target, error)
    return ring


def find_child_transcript_paths(
    cid: str,
    *,
    entry: dict[str, Any] | None = None,
    brain_roots: list[pathlib.Path] | None = None,
) -> list[pathlib.Path]:
    """Locate transcript/sidecar files associated with a child conversation."""
    candidates: list[pathlib.Path] = []
    if isinstance(entry, dict):
        for key in ("transcript_path", "sidecar_path", "events_sidecar"):
            raw = str(entry.get(key) or "").strip()
            if raw:
                candidates.append(pathlib.Path(raw))
        out_dir = str(entry.get("output_dir") or "").strip()
        if out_dir:
            od = pathlib.Path(out_dir)
            candidates.append(od / "transcript.jsonl")
            candidates.append(od / "supervisor_sidecar.json")
            candidates.append(od / "supervisor_sidecar.jsonl")
    if cid:
        safe_cid = _safe_cid(cid)
        roots = list(brain_roots) if brain_roots is not None else _default_brain_roots()
        for root in roots:
            logs_dir = root / "brain" / safe_cid / ".system_generated" / "logs"
            candidates.append(logs_dir / "transcript.jsonl")
    seen: set[str] = set()
    found: list[pathlib.Path] = []
    for c in candidates:
        key = os.path.normcase(str(c))
        if key in seen:
            continue
        seen.add(key)
        if c.is_file():
            found.append(c)
    return found


def snapshot_subtree_progress(
    cid: str,
    active_descendants: list[str],
    *,
    entry: dict[str, Any] | None = None,
    shifts_dir: pathlib.Path | None = None,
    brain_roots: list[pathlib.Path] | None = None,
    done_state: str = "",
) -> dict[str, Any]:
    """Capture a lightweight deterministic watermark over `cid` and its active descendants."""
    subtree_cids: list[str] = [cid]
    seen_mcids: set[str] = {cid}
    for d in active_descendants:
        if d and d not in seen_mcids:
            seen_mcids.add(d)
            subtree_cids.append(d)

    cards_map: dict[str, dict[str, Any]] = {}
    for sd in _collect_candidate_shifts_dirs(shifts_dir, entry=entry):
        cards_map.update(_load_shift_cards_map(sd))

    roots = list(brain_roots) if brain_roots is not None else _default_brain_roots()
    member_latest_mtime: dict[str, float | None] = {}
    member_slots: dict[str, str] = {}
    member_fps: list[tuple[Any, ...]] = []

    for mcid in subtree_cids:
        card = cards_map.get(mcid) or {}
        if mcid == cid and isinstance(entry, dict):
            member_entry: dict[str, Any] | None = entry
            member_slot = str(entry.get("slot") or card.get("slot") or "").strip()
        else:
            member_entry = card if isinstance(card, dict) else None
            member_slot = str(card.get("slot") or "").strip()
        member_slots[mcid] = member_slot

        safe_mcid = _safe_cid(mcid)
        max_mtime_ns = -1

        # 1. Transcript & sidecar files.
        tx_candidates: list[pathlib.Path] = list(
            find_child_transcript_paths(mcid, entry=member_entry, brain_roots=brain_roots)
        )
        for root in roots:
            tx_candidates.append(root / "brain" / safe_mcid / ".system_generated" / "logs" / "transcript.jsonl")
            tx_candidates.append(root / safe_mcid / ".system_generated" / "logs" / "transcript.jsonl")
        seen_tx: set[str] = set()
        tx_fp: list[tuple[str, int, int]] = []
        for p in tx_candidates:
            np = os.path.normcase(os.path.abspath(str(p)))
            if np in seen_tx:
                continue
            seen_tx.add(np)
            try:
                if not p.is_file():
                    continue
                stt = p.stat()
            except OSError:
                continue
            mtime_ns = int(stt.st_mtime_ns)
            if mtime_ns > max_mtime_ns:
                max_mtime_ns = mtime_ns
            tx_fp.append((np, int(stt.st_size), mtime_ns))
        tx_fp.sort()

        # 2. Steps directory fingerprint.
        step_names: list[str] = []
        step_count = 0
        step_max_mtime_ns = -1
        seen_step_dirs: set[str] = set()
        for root in roots:
            for sdir in (
                root / "brain" / safe_mcid / ".system_generated" / "steps",
                root / safe_mcid / ".system_generated" / "steps",
            ):
                nsd = os.path.normcase(os.path.abspath(str(sdir)))
                if nsd in seen_step_dirs or not sdir.is_dir():
                    continue
                seen_step_dirs.add(nsd)
                try:
                    entries = list(sdir.iterdir())
                except OSError:
                    continue
                for se in entries:
                    step_count += 1
                    step_names.append(se.name)
                    try:
                        sm = int(se.stat().st_mtime_ns)
                    except OSError:
                        continue
                    if sm > step_max_mtime_ns:
                        step_max_mtime_ns = sm
                    if sm > max_mtime_ns:
                        max_mtime_ns = sm
        step_names.sort()
        steps_fp = (step_count, step_max_mtime_ns, stable_hash(",".join(step_names)))

        # 3. Brain/swarm/subagents/tasks/scratch directories (non-recursive 1-level scan).
        b_count = 0
        b_size = 0
        b_max_mtime_ns = -1
        seen_b_files: set[str] = set()
        seen_b_dirs: set[str] = set()
        for root in roots:
            for base in (root / "brain" / safe_mcid, root / safe_mcid):
                for bdir in (
                    base,
                    base / ".system_generated" / "swarm",
                    base / ".system_generated" / "subagents",
                    base / ".system_generated" / "tasks",
                    base / "scratch",
                ):
                    nbd = os.path.normcase(os.path.abspath(str(bdir)))
                    if nbd in seen_b_dirs or not bdir.is_dir():
                        continue
                    seen_b_dirs.add(nbd)
                    try:
                        dir_items = list(bdir.iterdir())
                    except OSError:
                        continue
                    for item in dir_items:
                        nbf = os.path.normcase(os.path.abspath(str(item)))
                        if nbf in seen_b_files:
                            continue
                        try:
                            if not item.is_file():
                                continue
                            stt = item.stat()
                        except OSError:
                            continue
                        seen_b_files.add(nbf)
                        b_count += 1
                        b_size += int(stt.st_size)
                        bm = int(stt.st_mtime_ns)
                        if bm > b_max_mtime_ns:
                            b_max_mtime_ns = bm
                        if bm > max_mtime_ns:
                            max_mtime_ns = bm
        brain_fp = (b_count, b_size, b_max_mtime_ns)

        # 4. Member output_dir (direct files only).
        raw_out_dir = ""
        if mcid == cid and isinstance(entry, dict):
            raw_out_dir = str(entry.get("output_dir") or "").strip()
            if not raw_out_dir:
                raw_ds = str(entry.get("done_sentinel") or "").strip()
                if raw_ds:
                    raw_out_dir = str(pathlib.Path(raw_ds).parent)
        if not raw_out_dir and isinstance(card, dict):
            raw_out_dir = str(card.get("output_dir") or "").strip()
            if not raw_out_dir:
                raw_ds = str(card.get("done_sentinel") or "").strip()
                if raw_ds:
                    raw_out_dir = str(pathlib.Path(raw_ds).parent)

        o_count = 0
        o_size = 0
        o_max_mtime_ns = -1
        if raw_out_dir:
            out_path = pathlib.Path(raw_out_dir)
            if out_path.is_dir():
                try:
                    out_items = list(out_path.iterdir())
                except OSError:
                    out_items = []
                for oi in out_items:
                    try:
                        if not oi.is_file():
                            continue
                        stt = oi.stat()
                    except OSError:
                        continue
                    o_count += 1
                    o_size += int(stt.st_size)
                    om = int(stt.st_mtime_ns)
                    if om > o_max_mtime_ns:
                        o_max_mtime_ns = om
                    if om > max_mtime_ns:
                        max_mtime_ns = om
        out_fp = (o_count, o_size, o_max_mtime_ns)

        member_latest_mtime[mcid] = (max_mtime_ns / 1e9) if max_mtime_ns >= 0 else None
        member_fps.append((mcid, tuple(tx_fp), steps_fp, brain_fp, out_fp))

    member_fps.sort(key=lambda item: item[0])
    watermark = (tuple(sorted(active_descendants)), str(done_state or ""), tuple(member_fps))
    return {
        "watermark": watermark,
        "subtree_cids": subtree_cids,
        "active_descendants": list(active_descendants),
        "member_latest_mtime": member_latest_mtime,
        "member_slots": member_slots,
    }


def evaluate_stall_idle(
    slot: str,
    cid: str,
    *,
    conv_state: str,
    last_progress_ts: float,
    now_ts: float,
    stall_seconds: float = DEFAULT_STALL_SECONDS,
    liveness: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Emit a typed `STALL_IDLE` event when IDLE beyond `stall_seconds` with no active descendants."""
    if conv_state != "IDLE":
        return None
    if isinstance(liveness, dict) and bool(liveness.get("busy")):
        return None
    idle_for = float(now_ts) - float(last_progress_ts)
    threshold = max(0.0, float(stall_seconds))
    if idle_for < threshold:
        return None
    return build_supervisor_event(
        EVENT_STALL_IDLE,
        slot=slot,
        conversation_id=cid,
        detail=f"IDLE for {idle_for:.1f}s >= stall_seconds={threshold:.1f}s with no active descendants",
        data={
            "idle_seconds": round(idle_for, 3),
            "stall_seconds": threshold,
            "liveness": dict(liveness) if isinstance(liveness, dict) else {"busy": False},
        },
    )


def evaluate_stall_subtree(
    slot: str,
    cid: str,
    *,
    conv_state: str,
    last_subtree_progress_ts: float,
    now_ts: float,
    stall_seconds: float = DEFAULT_SUBTREE_STALL_SECONDS,
    liveness: dict[str, Any] | None = None,
    subtree_snapshot: dict[str, Any] | None = None,
    only_done: bool = False,
    subtree_bg_task_busy: bool = False,
) -> dict[str, Any] | None:
    """Emit a typed `STALL_SUBTREE` event when a busy subtree makes zero progress beyond `stall_seconds`."""
    if conv_state != "IDLE":
        return None
    live = liveness or {}
    if subtree_bg_task_busy or bool(live.get("background_task_busy")):
        return None
    if not (bool(live.get("children_busy")) or bool(live.get("swarm_busy"))):
        return None
    idle_age_s = float(now_ts) - float(last_subtree_progress_ts)
    threshold = max(0.0, float(stall_seconds))
    if idle_age_s < threshold:
        return None

    active_desc = list(live.get("active_descendants") or [])
    snap = subtree_snapshot or {}
    member_mtimes = dict(snap.get("member_latest_mtime") or {})
    member_slots = dict(snap.get("member_slots") or {})
    if active_desc:
        known = [
            (float(member_mtimes[d]), -idx, d)
            for idx, d in enumerate(active_desc)
            if member_mtimes.get(d) is not None
        ]
        offending_cid = min(known)[2] if known else active_desc[-1]
    else:
        offending_cid = cid
    offending_slot = member_slots.get(offending_cid) or (slot if offending_cid == cid else "")
    subtree_cids = list(snap.get("subtree_cids") or ([cid] + active_desc))
    liveness_reason = str(live.get("reason") or "")

    return build_supervisor_event(
        EVENT_STALL_SUBTREE,
        slot=slot,
        conversation_id=cid,
        detail=(
            f"Subtree stalled for {idle_age_s:.1f}s >= stall_seconds={threshold:.1f}s "
            f"(offending_cid={offending_cid}, reason={liveness_reason})"
        ),
        data={
            "slot": slot,
            "conversation_id": cid,
            "offending_cid": offending_cid,
            "offending_slot": offending_slot,
            "last_activity_age_s": round(max(0.0, idle_age_s), 3),
            "stall_seconds": threshold,
            "active_descendants": active_desc,
            "subtree_cids": subtree_cids,
            "subtree_step_delta": 0,
            "only_done": bool(only_done),
            "liveness_reason": liveness_reason,
        },
    )


def evaluate_blast_quarantine(
    slot: str,
    cid: str,
    *,
    owned_globs: list[str] | None,
    touched_files: list[str] | None,
    peer_entries: list[dict[str, Any]] | None = None,
    normalize_glob_fn: Callable[[str], str] | None = None,
    globs_overlap_fn: Callable[[str, str], bool] | None = None,
) -> dict[str, Any] | None:
    """Airlock minimum-cut quarantine check on `owned_globs` and touched files.

    Detects:
      1. `out_of_scope_files`: touched files that fall outside every declared `owned_glob`.
      2. `conflicting_globs`: declared `owned_globs` that overlap an active (non-retired) peer's globs.

    Returns a typed `BLAST_QUARANTINE` event dict with the minimal cut set, or `None` if clean.
    """
    norm_fn = normalize_glob_fn or _default_normalize_owned_glob
    overlap_fn = globs_overlap_fn or _default_globs_may_overlap

    clean_owned: list[str] = []
    invalid_globs: list[str] = []
    for raw_g in (owned_globs or []):
        s = str(raw_g or "").strip()
        if not s:
            continue
        try:
            clean_owned.append(norm_fn(s))
        except ValueError:
            invalid_globs.append(s)

    out_of_scope: list[str] = []
    if clean_owned:
        for raw_f in (touched_files or []):
            sf = str(raw_f or "").strip()
            if not sf:
                continue
            try:
                norm_f = norm_fn(sf)
            except ValueError:
                out_of_scope.append(sf)
                continue
            if not any(_path_matches_glob(norm_f, g, normalize_glob_fn=norm_fn) for g in clean_owned):
                out_of_scope.append(norm_f)

    conflicting_globs: list[dict[str, str]] = []
    if clean_owned and peer_entries:
        for peer in peer_entries:
            if not isinstance(peer, dict) or is_retired_entry(peer):
                continue
            peer_slot = str(peer.get("slot") or "").strip()
            peer_cid = str(peer.get("conversation_id") or "").strip()
            if (slot and peer_slot == slot) or (cid and peer_cid == cid):
                continue
            for raw_pg in (peer.get("owned_globs") or []):
                spg = str(raw_pg or "").strip()
                if not spg:
                    continue
                try:
                    npg = norm_fn(spg)
                except ValueError:
                    continue
                for og in clean_owned:
                    try:
                        if overlap_fn(og, npg):
                            conflicting_globs.append({
                                "owned_glob": og,
                                "peer_slot": peer_slot,
                                "peer_glob": npg,
                            })
                    except ValueError:
                        continue

    if not out_of_scope and not conflicting_globs and not invalid_globs:
        return None

    cut_globs: list[str] = sorted({
        *out_of_scope,
        *(c["owned_glob"] for c in conflicting_globs),
        *(c["peer_glob"] for c in conflicting_globs),
        *invalid_globs,
    })
    reasons: list[str] = []
    if out_of_scope:
        reasons.append(f"out_of_scope_files={len(out_of_scope)}")
    if conflicting_globs:
        reasons.append(f"conflicting_globs={len(conflicting_globs)}")
    if invalid_globs:
        reasons.append(f"invalid_globs={len(invalid_globs)}")

    return build_supervisor_event(
        EVENT_BLAST_QUARANTINE,
        slot=slot,
        conversation_id=cid,
        detail=f"Airlock minimum-cut triggered ({', '.join(reasons)})",
        data={
            "quarantined": True,
            "owned_globs": clean_owned,
            "out_of_scope_files": sorted(set(out_of_scope)),
            "conflicting_globs": conflicting_globs,
            "invalid_globs": invalid_globs,
            "cut_globs": cut_globs,
        },
    )


class RestartBudget:
    """Budgeted `one_for_one` restart tracker preventing infinite restart storms."""

    def __init__(self, max_restarts: int = 0) -> None:
        self.max_restarts = max(0, int(max_restarts))
        self.counts: dict[str, int] = {}
        self.history: list[dict[str, Any]] = []

    def count_for(self, slot: str) -> int:
        return self.counts.get(str(slot), 0)

    def remaining(self, slot: str) -> int:
        return max(0, self.max_restarts - self.count_for(slot))

    def can_restart(self, slot: str) -> bool:
        return self.count_for(slot) < self.max_restarts

    def record_restart(self, slot: str, old_cid: str, new_cid: str, reason: str) -> dict[str, Any]:
        s = str(slot)
        self.counts[s] = self.counts.get(s, 0) + 1
        rec = {
            "slot": s,
            "attempt": self.counts[s],
            "max_restarts": self.max_restarts,
            "old_conversation_id": str(old_cid),
            "new_conversation_id": str(new_cid),
            "reason": str(reason),
            "timestamp_utc": _utc_now_iso(),
        }
        self.history.append(rec)
        return rec


def attempt_one_for_one_restart(
    entry: dict[str, Any],
    *,
    reason: str,
    budget: RestartBudget,
    restart_fn: Callable[[dict[str, Any], str], str] | None = None,
) -> dict[str, Any]:
    """Attempt a budgeted `one_for_one` restart for a single failing child entry.

    Mutates `entry["conversation_id"]` and appends the previous ID to
    `entry["previous_conversation_ids"]` only when `restart_fn` succeeds.
    """
    slot = str(entry.get("slot") or "")
    old_cid = str(entry.get("conversation_id") or "")
    if not budget.can_restart(slot):
        return build_supervisor_event(
            EVENT_RESTART_EXHAUSTED,
            slot=slot,
            conversation_id=old_cid,
            detail=f"Restart budget exhausted ({budget.count_for(slot)}/{budget.max_restarts}) for reason={reason}",
            data={
                "reason": reason,
                "attempts": budget.count_for(slot),
                "max_restarts": budget.max_restarts,
                "strategy": "one_for_one",
            },
        )
    if restart_fn is None:
        return build_supervisor_event(
            EVENT_RESTART_EXHAUSTED,
            slot=slot,
            conversation_id=old_cid,
            detail=f"No restart callback configured (budget {budget.count_for(slot)}/{budget.max_restarts}) for reason={reason}",
            data={
                "reason": reason,
                "attempts": budget.count_for(slot),
                "max_restarts": budget.max_restarts,
                "strategy": "one_for_one",
                "missing_callback": True,
            },
        )
    try:
        new_cid = str(restart_fn(entry, reason) or "").strip()
    except Exception as exc:
        return build_supervisor_event(
            EVENT_RESTART_EXHAUSTED,
            slot=slot,
            conversation_id=old_cid,
            detail=f"Restart callback failed for reason={reason}: {exc}",
            data={
                "reason": reason,
                "attempts": budget.count_for(slot),
                "max_restarts": budget.max_restarts,
                "strategy": "one_for_one",
                "error": str(exc),
            },
        )
    if not new_cid:
        return build_supervisor_event(
            EVENT_RESTART_EXHAUSTED,
            slot=slot,
            conversation_id=old_cid,
            detail=f"Restart callback returned empty conversation_id for reason={reason}",
            data={
                "reason": reason,
                "attempts": budget.count_for(slot),
                "max_restarts": budget.max_restarts,
                "strategy": "one_for_one",
            },
        )
    rec = budget.record_restart(slot, old_cid, new_cid, reason)
    prev = list(entry.get("previous_conversation_ids") or [])
    if old_cid:
        prev.append(old_cid)
    entry["previous_conversation_ids"] = prev
    entry["conversation_id"] = new_cid
    return build_supervisor_event(
        EVENT_RESTART_TRIGGERED,
        slot=slot,
        conversation_id=new_cid,
        detail=f"one_for_one restart {rec['attempt']}/{budget.max_restarts}: {old_cid} -> {new_cid} ({reason})",
        data={**rec, "strategy": "one_for_one"},
    )


def _normalize_registry_payload(raw_data: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Normalize `--manifest` or `--registry-json` payloads into `(entries, metadata)`."""
    if isinstance(raw_data, list):
        entries = [dict(e) for e in raw_data if isinstance(e, dict)]
        return entries, {}
    if not isinstance(raw_data, dict):
        raise ValueError("Expected JSON object or list for manifest/registry.")
    meta = dict(raw_data)
    if isinstance(raw_data.get("conversations"), list):
        entries = [dict(e) for e in raw_data["conversations"] if isinstance(e, dict)]
        return entries, meta
    if isinstance(raw_data.get("entries"), list):
        entries = [dict(e) for e in raw_data["entries"] if isinstance(e, dict)]
        return entries, meta
    if isinstance(raw_data.get("slots"), dict):
        entries = []
        for slot_name, val in raw_data["slots"].items():
            if isinstance(val, dict):
                item = dict(val)
                item.setdefault("slot", str(slot_name))
                entries.append(item)
        return entries, meta
    raise ValueError("Manifest/registry JSON must contain 'conversations', 'entries', 'slots', or be a list.")


def _coerce_path_list(val: str | list[str] | tuple[str, ...] | None) -> list[str]:
    if not val:
        return []
    if isinstance(val, str):
        s = val.strip()
        return [s] if s else []
    out: list[str] = []
    for item in val:
        s = str(item or "").strip()
        if s:
            out.append(s)
    return out


def load_watch_entries(
    *,
    manifest_path: str | list[str] = "",
    registry_json_path: str | list[str] = "",
    slots: str = "",
    shifts_dir: pathlib.Path | None = None,
    include_retired: bool = False,
    all_active: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any], list[dict[str, Any]]]:
    """Load watch entries with repeatable `--manifest` / `--registry-json` parity, `--all-active`, and retired-card filtering.

    Returns `(active_entries, source_meta, skipped_retired_entries)`.
    """
    src_paths = _coerce_path_list(manifest_path) + _coerce_path_list(registry_json_path)
    if not src_paths and not all_active:
        raise ValueError("Either --manifest, --registry-json, or --all-active is required.")

    raw_entries: list[dict[str, Any]] = []
    meta: dict[str, Any] = {}
    for sp in src_paths:
        resolved_sp = pathlib.Path(sp).resolve()
        raw_data = json.loads(resolved_sp.read_text(encoding="utf-8-sig"))
        part_entries, part_meta = _normalize_registry_payload(raw_data)
        raw_entries.extend(part_entries)
        if not meta:
            meta = part_meta

    wanted = {s.strip() for s in str(slots or "").split(",") if s.strip()} if slots else set()
    cards_by_cid = _load_shift_cards_map(shifts_dir)

    active: list[dict[str, Any]] = []
    skipped_retired: list[dict[str, Any]] = []
    seen_cids: set[str] = set()
    for entry in raw_entries:
        cid = str(entry.get("conversation_id") or "").strip()
        if not cid or cid in seen_cids:
            continue
        seen_cids.add(cid)
        slot = str(entry.get("slot") or cid).strip()
        entry["slot"] = slot
        entry["conversation_id"] = cid
        if wanted and slot not in wanted:
            continue
        card = cards_by_cid.get(cid)
        if not include_retired and is_retired_entry(entry, card):
            skipped_retired.append(entry)
            continue
        # Merge helpful defaults from shift card if missing in registry/manifest.
        if isinstance(card, dict):
            if not entry.get("done_sentinel") and card.get("done_sentinel"):
                entry["done_sentinel"] = card["done_sentinel"]
            if not entry.get("owned_globs") and card.get("owned_globs"):
                entry["owned_globs"] = card["owned_globs"]
        active.append(entry)

    if all_active:
        for cid, card in cards_by_cid.items():
            if not cid or cid in seen_cids or not isinstance(card, dict):
                continue
            if not include_retired and is_retired_entry(card, card):
                continue
            c_status = str(card.get("status") or "").strip().lower()
            if c_status in TERMINAL_SHIFT_STATUSES:
                continue
            slot = str(card.get("slot") or cid).strip()
            if wanted and slot not in wanted:
                continue
            seen_cids.add(cid)
            active.append({
                "slot": slot,
                "conversation_id": cid,
                "done_sentinel": str(card.get("done_sentinel") or ""),
                "owned_globs": list(card.get("owned_globs") or []),
                "sniper": bool(card.get("sniper", False)),
            })
    return active, meta, skipped_retired


# ---------------------------------------------------------------------------
# Live Control-Plane Wiring Helpers (W18 Epic M4 / #474)
# ---------------------------------------------------------------------------

_PIVOT_EVENT_DISPATCH: dict[str, tuple[PivotEventKind, PivotSeverity]] = {
    EVENT_BLAST_QUARANTINE: (PivotEventKind.SAFETY_VIOLATION, PivotSeverity.CRITICAL),
    EVENT_LOOP_SIGNATURE: (PivotEventKind.ASSUMPTION_FALSIFIED, PivotSeverity.HIGH),
    EVENT_STALL_IDLE: (PivotEventKind.DEPENDENCY_BLOCKED, PivotSeverity.MEDIUM),
    "IDLE_NO_DONE": (PivotEventKind.DEPENDENCY_BLOCKED, PivotSeverity.MEDIUM),
    "CONTRACT_BREACH": (PivotEventKind.CONTRACT_BREACH, PivotSeverity.HIGH),
    "EXTERNAL_DIRECTIVE": (PivotEventKind.EXTERNAL_DIRECTIVE, PivotSeverity.MEDIUM),
}


def validate_supervisor_contract(
    entries: list[dict[str, Any]],
    *,
    contract: OrgPhysicsContract | None = None,
    bounds: OrgRuntimeBounds | None = None,
    repo_root: Path | str | None = None,
    strict_layout: bool = False,
) -> dict[str, Any]:
    """Validate watch entries and runtime bounds against ``OrgPhysicsContract``."""
    eff_contract = contract if contract is not None else OrgPhysicsContract()
    eff_bounds = bounds if bounds is not None else OrgRuntimeBounds()
    eff_bounds.validate()

    if len(entries) > eff_bounds.max_inflight_tasks:
        raise ValueError(
            f"Inflight entry count {len(entries)} exceeds max_inflight_tasks={eff_bounds.max_inflight_tasks}."
        )

    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        raw_tier = str(entry.get("pcp_level") or entry.get("level") or "").strip()
        if raw_tier and raw_tier.lower() != "worker":
            norm_tier = raw_tier.upper()
            if not eff_contract.validate_tier(norm_tier):
                slot_hint = str(entry.get("slot") or entry.get("conversation_id") or idx)
                raise ValueError(
                    f"Entry {slot_hint!r} has invalid tier {raw_tier!r}; "
                    f"allowed tiers are {eff_contract.allowed_tiers}."
                )
        if "depth" in entry and entry["depth"] is not None:
            eff_contract.validate_depth(entry["depth"])

    if strict_layout:
        if repo_root is None or not str(repo_root).strip():
            raise ValueError("strict_layout=True requires repo_root to validate repository layout.")
        missing = eff_contract.validate_layout(repo_root)
        if missing:
            raise ValueError(
                f"Repository layout under {str(repo_root)!r} is missing required directories: {missing}."
            )

    return {
        "valid": True,
        "schema_version": eff_contract.schema_version,
        "max_depth": eff_contract.max_depth,
        "entry_count": len(entries),
        "bounds": eff_bounds.to_dict(),
    }


def build_typed_pivot_event(
    event_type: str,
    *,
    source_id: str,
    evidence: Mapping[str, Any] | str | None = None,
    reason: str = "",
) -> PivotEvent:
    """Construct a typed ``PivotEvent`` via exact constant dispatch (zero substring hacks)."""
    spec = _PIVOT_EVENT_DISPATCH.get(event_type)
    if spec is None:
        raise ValueError(
            f"Unknown pivot event_type {event_type!r}; expected one of {sorted(_PIVOT_EVENT_DISPATCH)}."
        )
    kind, severity = spec
    if isinstance(evidence, Mapping):
        ev_payload = json.dumps(dict(evidence), sort_keys=True, default=str)
    elif evidence is not None:
        ev_payload = str(evidence)
    else:
        ev_payload = event_type
    evidence_hash = hashlib.sha256(ev_payload.encode("utf-8", errors="replace")).hexdigest()
    return PivotEvent(
        kind=kind,
        severity=severity,
        source_id=source_id,
        evidence_hash=evidence_hash,
        reason=reason,
    )


_PIVOT_DISPATCH_LOCK_GUARD = threading.Lock()
_PIVOT_CONTROLLER_LOCKS: weakref.WeakKeyDictionary[PivotController, threading.RLock] = (
    weakref.WeakKeyDictionary()
)


def _get_pivot_controller_lock(controller: PivotController) -> threading.RLock:
    with _PIVOT_DISPATCH_LOCK_GUARD:
        lock = _PIVOT_CONTROLLER_LOCKS.get(controller)
        if lock is None:
            lock = threading.RLock()
            _PIVOT_CONTROLLER_LOCKS[controller] = lock
        return lock


def route_supervisor_pivot(
    controller: PivotController,
    event: PivotEvent,
    *,
    restart_fn: Callable[[], tuple[bool, str, tuple[str, ...]]] | None = None,
) -> PivotDecision:
    """Route a typed ``PivotEvent`` through the monotonic ``PivotController`` FSM.

    Immutability guard: once ``controller.state`` is ``COMMITTED`` or ``ESCALATED``,
    no transition methods are invoked and the existing decision is returned intact.
    Serialized per controller to prevent concurrent callers from duplicating restart side effects.
    """
    ctrl_lock = _get_pivot_controller_lock(controller)
    with ctrl_lock:
        if controller.state in (PivotState.COMMITTED, PivotState.ESCALATED):
            return controller.execute_or_pivot(baseline_synthesis=lambda: None)

        if controller.state == PivotState.RUNNING:
            controller.request_pivot(event)
            next_state = controller.begin_replan()
        elif controller.state in (PivotState.PIVOT_REQUESTED, PivotState.REPLANNING):
            next_state = controller.begin_replan()
        else:
            return controller.execute_or_pivot(baseline_synthesis=lambda: None)

        if next_state == PivotState.ESCALATED:
            return controller.execute_or_pivot(baseline_synthesis=lambda: None)

        if next_state == PivotState.REPLANNING:
            if restart_fn is not None:
                ok, plan_id, steps = restart_fn()
                if ok:
                    plan = PivotPlan(
                        plan_id=plan_id,
                        steps=tuple(steps),
                        trigger_event=event,
                        metadata={"source_id": event.source_id},
                    )
                    controller.commit_replan(plan)
                    return controller.execute_or_pivot(baseline_synthesis=lambda: None)
                controller.escalate(reason=f"restart_failed:{event.kind.value}:{plan_id}")
                return controller.execute_or_pivot(baseline_synthesis=lambda: None)
            controller.escalate(reason=f"no_restart_fn:{event.kind.value}")

        return controller.execute_or_pivot(baseline_synthesis=lambda: None)


def record_supervisor_outcome(
    store: CalibrationStore | None,
    *,
    evaluator_id: str,
    raw_output: str,
    confidence: float,
    outcome: OutcomeLabel,
    metadata: dict[str, Any] | None = None,
) -> CalibrationRecord | None:
    """Fail-open calibration outcome recorder (no-op when ``store`` is ``None``)."""
    if store is None:
        return None
    try:
        return store.record(
            evaluator_id=evaluator_id,
            raw_output=raw_output,
            confidence=confidence,
            outcome=outcome,
            metadata=metadata,
        )
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Watch CLI & main loop
# ---------------------------------------------------------------------------

class _ManifestCompatAction(argparse.Action):
    """Store a single string on first occurrence, promoting to list[str] on 2nd+."""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        current = getattr(namespace, self.dest, None)
        if not current:
            setattr(namespace, self.dest, values)
        elif isinstance(current, list):
            current.append(values)
        else:
            setattr(namespace, self.dest, [current, values])


def add_watch_cli_args(parser: argparse.ArgumentParser) -> None:
    manifest_group = parser.add_mutually_exclusive_group()
    manifest_group.add_argument("--manifest", action=_ManifestCompatAction, default="", help="Manifest JSON path with conversations list (repeatable)")
    manifest_group.add_argument("--registry-json", action=_ManifestCompatAction, default="", help="Registry JSON path (repeatable; parity with --manifest)")
    parser.add_argument("--all-active", action="store_true", help="Scan all active shift cards (including standalone launch-sniper chats)")
    parser.add_argument("--heartbeat-sec", type=float, default=30.0, help="Emit a lightweight [HEARTBEAT] line every N seconds when no child settles (default: 30; 0 disables)")
    parser.add_argument("--slots", default="")
    parser.add_argument("--wake-mode", choices=["all", "any"], default="all")
    parser.add_argument("--interval", type=float, default=15.0)
    # `--timeout`, `--timeout-sec`, and `--timeout-s` aliases are registered on `p_watch` in `scripts/org_bus.py`.
    parser.add_argument("--max-wait", type=float, default=1800.0)
    parser.add_argument(
        "--swarm-idle-grace",
        type=float,
        default=DEFAULT_SWARM_IDLE_GRACE,
        help="Grace window (s) while /swarm workers, subagents, or background tasks under brain/<cid> remain active",
    )
    parser.add_argument("--shifts-dir", default="", help="Override shifts index directory used to detect active child conversations & retired cards")
    parser.add_argument("--only-done", action="store_true", help="Suppress IDLE_NO_DONE early exits and wait until valid DONE.json or --max-wait")
    parser.add_argument("--include-retired", action="store_true", help="Include entries marked retired:true in manifest/registry or shift card")
    parser.add_argument("--max-restarts", type=int, default=0, help="Budgeted one_for_one restart cap per slot (default: 0; e.g. --max-restarts 1)")
    parser.add_argument("--stall-seconds", type=float, default=DEFAULT_STALL_SECONDS, help=f"Seconds idle without active progress before emitting STALL_IDLE or STALL_SUBTREE (default: {DEFAULT_STALL_SECONDS})")
    parser.add_argument("--loop-threshold", type=int, default=DEFAULT_LOOP_THRESHOLD, help="Identical (tool,target_hash,error_hash) repeat count for LOOP_SIGNATURE")
    parser.add_argument("--ring-buffer-size", type=int, default=DEFAULT_RING_BUFFER_SIZE, help="Capacity of per-child tool signature ring buffer")
    parser.add_argument("--events-out", default="", help="Optional JSONL path to persist typed supervisor events")
    parser.add_argument("--max-inflight-tasks", type=int, default=None, help="OrgRuntimeBounds max_inflight_tasks ceiling (default: adaptive when omitted)")
    parser.add_argument("--max-replan-passes", type=int, default=3, help="OrgRuntimeBounds max_replan_passes ceiling for PivotController (default: 3)")
    parser.add_argument("--calibration-out", default="", help="Optional JSONL path for CalibrationStore raw supervisor outcome logging")
    parser.add_argument("--strict-contract", action="store_true", help="Validate repository layout directories against OrgPhysicsContract on startup")
    parser.add_argument("--summary", action="store_true", help="Emit compact single-line summary output.")


def _default_resolve_shifts_dir(ws_hint: pathlib.Path | None) -> pathlib.Path | None:
    try:
        import config_loader  # type: ignore

        paths_cfg = config_loader.resolve_paths(ws_hint)
        sdir_cfg = str(paths_cfg.get("shifts_dir") or "").strip()
        if sdir_cfg:
            return pathlib.Path(sdir_cfg).resolve()
    except Exception:
        pass
    try:
        import pcp_engine  # type: ignore

        return pcp_engine.resolve_shifts_dir(ws_hint)
    except Exception:
        return None


def _collect_entry_touched_files(entry: dict[str, Any]) -> list[str]:
    files: list[str] = []
    for key in ("touched_files", "modified_files"):
        raw = entry.get(key)
        if isinstance(raw, list):
            files.extend(str(f) for f in raw if str(f).strip())
    raw_sc = str(entry.get("sidecar_path") or "").strip()
    if raw_sc:
        sc = _read_json_dict_quiet(pathlib.Path(raw_sc))
        if isinstance(sc, dict):
            for key in ("touched_files", "modified_files"):
                raw = sc.get(key)
                if isinstance(raw, list):
                    files.extend(str(f) for f in raw if str(f).strip())
    return files


def cmd_watch(
    args: argparse.Namespace,
    *,
    get_conv_state_fn: Callable[[str], str] | None = None,
    has_recent_activity_fn: Callable[..., bool] | None = None,
    active_children_fn: Callable[[str, pathlib.Path | None], list[str]] | None = None,
    check_done_fn: Callable[..., tuple[bool, str]] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    monotonic_fn: Callable[[], float] | None = None,
    restart_fn: Callable[[dict[str, Any], str], str] | None = None,
    normalize_glob_fn: Callable[[str], str] | None = None,
    globs_overlap_fn: Callable[[str, str], bool] | None = None,
    resolve_shifts_dir_fn: Callable[[pathlib.Path | None], pathlib.Path | None] | None = None,
    brain_roots: list[pathlib.Path] | None = None,
    scan_inbox_fn: Callable[[], dict[str, list[dict[str, Any]]]] | None = None,
    contract: OrgPhysicsContract | None = None,
    runtime_bounds: OrgRuntimeBounds | None = None,
    pivot_controllers: dict[str, PivotController] | None = None,
    calibration_store: CalibrationStore | None = None,
) -> int:
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(line_buffering=True)
        except Exception:
            pass
    manifest_list = _coerce_path_list(getattr(args, "manifest", None))
    registry_list = _coerce_path_list(getattr(args, "registry_json", None))
    all_active = bool(getattr(args, "all_active", False))
    slots_arg = str(getattr(args, "slots", "") or "").strip()
    include_retired = bool(getattr(args, "include_retired", False))

    # Peek metadata first to resolve shifts_dir before filtering retired shift cards.
    if not manifest_list and not registry_list and not all_active:
        print("[watch] Either --manifest, --registry-json, or --all-active is required.", flush=True)
        return 1
    meta: dict[str, Any] = {}
    if manifest_list or registry_list:
        src_path = pathlib.Path((manifest_list or registry_list)[0]).resolve()
        try:
            peek_raw = json.loads(src_path.read_text(encoding="utf-8-sig"))
            _, meta = _normalize_registry_payload(peek_raw)
        except Exception as exc:
            print(f"[watch] Failed to load {src_path}: {exc}", flush=True)
            return 1

    raw_shifts_dir = str(getattr(args, "shifts_dir", "") or meta.get("shifts_dir") or "").strip()
    repo_root_hint = str(meta.get("repo_root") or "").strip()
    ws_hint = pathlib.Path(repo_root_hint) if repo_root_hint else None
    if raw_shifts_dir:
        shifts_dir: pathlib.Path | None = pathlib.Path(raw_shifts_dir).resolve()
    else:
        r_fn = resolve_shifts_dir_fn or _default_resolve_shifts_dir
        shifts_dir = r_fn(ws_hint)

    entries, _, skipped_retired = load_watch_entries(
        manifest_path=manifest_list,
        registry_json_path=registry_list,
        slots=slots_arg,
        shifts_dir=shifts_dir,
        include_retired=include_retired,
        all_active=all_active,
    )
    if skipped_retired:
        skipped_slots = [e.get("slot") for e in skipped_retired]
        print(f"[watch] Skipping {len(skipped_retired)} retired entries: {skipped_slots}", flush=True)
    if not entries:
        if skipped_retired:
            print(f"[watch] All {len(skipped_retired)} matching conversations are retired; nothing active to watch.", flush=True)
            return 0
        print("[watch] No launched conversations found in manifest/registry.", flush=True)
        return 1

    only_done = bool(getattr(args, "only_done", False))
    swarm_grace = float(getattr(args, "swarm_idle_grace", DEFAULT_SWARM_IDLE_GRACE))
    raw_stall_seconds = getattr(args, "stall_seconds", None)
    stall_seconds = float(DEFAULT_STALL_SECONDS if raw_stall_seconds is None else raw_stall_seconds)
    subtree_stall_seconds = float(DEFAULT_SUBTREE_STALL_SECONDS if raw_stall_seconds is None else raw_stall_seconds)
    loop_threshold = int(getattr(args, "loop_threshold", DEFAULT_LOOP_THRESHOLD))
    ring_size = int(getattr(args, "ring_buffer_size", DEFAULT_RING_BUFFER_SIZE))
    max_restarts = int(getattr(args, "max_restarts", 0))
    events_out_raw = str(getattr(args, "events_out", "") or "").strip()
    events_out = pathlib.Path(events_out_raw) if events_out_raw else None

    effective_contract = contract if contract is not None else OrgPhysicsContract()
    strict_contract = bool(getattr(args, "strict_contract", False))
    try:
        if runtime_bounds is not None:
            effective_bounds = runtime_bounds
            effective_bounds.validate()
        else:
            raw_max_inflight = getattr(args, "max_inflight_tasks", None)
            if raw_max_inflight is None and not strict_contract:
                eff_max_inflight = min(max(16, len(entries)), 256)
            else:
                eff_max_inflight = int(16 if raw_max_inflight is None else raw_max_inflight)
            effective_bounds = OrgRuntimeBounds(
                max_inflight_tasks=eff_max_inflight,
                max_replan_passes=int(getattr(args, "max_replan_passes", 3)),
            )
        validate_supervisor_contract(
            entries,
            contract=effective_contract,
            bounds=effective_bounds,
            repo_root=ws_hint,
            strict_layout=strict_contract,
        )
    except ValueError as exc:
        print(f"[watch] Contract validation failed: {exc}", flush=True)
        return 1

    controllers: dict[str, PivotController] = (
        pivot_controllers if pivot_controllers is not None else {}
    )
    cal_out_raw = str(getattr(args, "calibration_out", "") or "").strip()
    cal_store: CalibrationStore | None = calibration_store
    if cal_store is None and cal_out_raw:
        cal_store = CalibrationStore(cal_out_raw)
    recorded_done_keys: set[tuple[str, str]] = set()
    recorded_idle_keys: set[tuple[str, str]] = set()

    def _get_pivot_controller(slot_name: str, conv_id: str) -> PivotController:
        ctrl_key = f"{slot_name}:{conv_id}" if conv_id else slot_name
        ctrl = controllers.get(ctrl_key)
        if ctrl is not None:
            return ctrl
        if slot_name in controllers:
            return controllers[slot_name]
        ctrl = PivotController(bounds=effective_bounds)
        controllers[ctrl_key] = ctrl
        return ctrl

    def _record_done_outcome(slot_name: str, conv_id: str) -> None:
        dk = (slot_name, conv_id)
        if dk in recorded_done_keys:
            return
        recorded_done_keys.add(dk)
        record_supervisor_outcome(
            cal_store,
            evaluator_id=f"org_bus_supervisor:{slot_name or conv_id}",
            raw_output="DONE",
            confidence=1.0,
            outcome=OutcomeLabel.TP,
            metadata={"slot": slot_name, "conversation_id": conv_id, "event": "DONE"},
        )

    state_fn = get_conv_state_fn or (lambda _cid: "UNKNOWN")
    done_fn = check_done_fn or _default_check_done_minimal
    _sleep = sleep_fn or time.sleep
    _monotonic = monotonic_fn or time.monotonic

    budget = RestartBudget(max_restarts=max_restarts)
    seen_running: dict[tuple[str, str], bool] = {
        (e["slot"], e["conversation_id"]): False for e in entries
    }
    idle_streaks: dict[tuple[str, str], int] = {
        (e["slot"], e["conversation_id"]): 0 for e in entries
    }
    last_progress: dict[tuple[str, str], float] = {}
    last_subtree_progress: dict[tuple[str, str], float] = {}
    prev_subtree_watermarks: dict[tuple[str, str], Any] = {}
    emitted_event_keys: set[tuple[str, str, str, str]] = set()
    stall_notified_keys: set[tuple[str, str]] = set()
    stall_recovery_notified_keys: set[tuple[str, str]] = set()
    restarted_tx_watermarks: dict[tuple[str, str], dict[str, tuple[int, int]]] = {}
    t0 = _monotonic()
    heartbeat_sec = max(0.0, float(getattr(args, "heartbeat_sec", 0.0) or 0.0))
    last_heartbeat_ts = t0
    for e in entries:
        last_progress[(e["slot"], e["conversation_id"])] = t0
    last_line = None

    watch_root = ws_hint or (
        shifts_dir.parent.parent if shifts_dir is not None and shifts_dir.parent.name == ".ops" else None
    )
    watches_path: pathlib.Path | None = (watch_root / ".ops" / "bus_watches.json") if watch_root is not None else None
    watch_id = f"watch-{uuid.uuid4().hex[:12]}"
    watch_spec: dict[str, Any] = {
        "watch_id": watch_id,
        "pid": os.getpid(),
        "parent_cid": str(meta.get("parent_conversation_id") or meta.get("parent_cid") or ""),
        "manifest_path": str(manifest_list[0]) if manifest_list else (str(registry_list[0]) if registry_list else ""),
        "mode": str(getattr(args, "wake_mode", "all") or "all"),
        "created_utc": _utc_now_iso(),
        "status": "active",
    }
    terminal_status_persisted = False

    def _persist_watch_status(new_status: str) -> None:
        nonlocal terminal_status_persisted
        if watches_path is None:
            return
        watch_spec["status"] = new_status
        watch_spec["updated_utc"] = _utc_now_iso()
        try:
            watches_path.parent.mkdir(parents=True, exist_ok=True)
            with _card_file_lock(watches_path):
                existing = _read_json_dict_quiet(watches_path) or {}
                watches_map = existing.get("watches")
                if not isinstance(watches_map, dict):
                    watches_map = {}
                _prune_dead_watches_map(watches_map, keep_watch_id=watch_id)
                watches_map[watch_id] = dict(watch_spec)
                _atomic_write_json(watches_path, {"watches": watches_map})
            if new_status in ("completed", "settled", "stalled"):
                terminal_status_persisted = True
        except Exception:
            pass

    def _deregister_watch() -> None:
        if watches_path is None or not watches_path.is_file():
            return
        try:
            with _card_file_lock(watches_path):
                existing = _read_json_dict_quiet(watches_path) or {}
                watches_map = existing.get("watches")
                if not isinstance(watches_map, dict):
                    return
                removed = watches_map.pop(watch_id, None) is not None
                pruned = _prune_dead_watches_map(watches_map)
                if removed or pruned:
                    _atomic_write_json(watches_path, {"watches": watches_map})
        except Exception:
            pass

    _persist_watch_status("active")

    def _tx_snapshot(paths: list[pathlib.Path]) -> dict[str, tuple[int, int]]:
        snap: dict[str, tuple[int, int]] = {}
        for p in paths:
            try:
                stt = p.stat()
                snap[os.path.normcase(str(p))] = (int(stt.st_size), int(stt.st_mtime_ns))
            except OSError:
                continue
        return snap

    def _emit(evt: dict[str, Any]) -> None:
        key = (evt["event"], evt["slot"], evt["conversation_id"], evt["detail"])
        if key in emitted_event_keys:
            return
        emitted_event_keys.add(key)
        print(f"[SUPERVISOR_EVENT] {json.dumps(evt, sort_keys=True)}", flush=True)
        if events_out is not None:
            _append_jsonl_line(events_out, evt)

    def _resolve_done_sentinel_path(entry: dict[str, Any]) -> pathlib.Path | None:
        raw_dp = str(entry.get("done_sentinel") or "").strip()
        if not raw_dp and entry.get("output_dir"):
            raw_dp = str(pathlib.Path(entry["output_dir"]) / "DONE.json")
        return pathlib.Path(raw_dp) if raw_dp else None

    def _safe_check_done(dp: pathlib.Path | None, cid: str, slot: str) -> tuple[bool, str]:
        if dp is None:
            return (False, "missing")
        try:
            return done_fn(dp, expected_cid=cid, expected_slot=slot)
        except Exception as exc:
            return (False, f"INVALID_DONE({type(exc).__name__}: {exc})")

    try:
        while True:
            now_t = _monotonic()
            elapsed = now_t - t0
            parts, newly_settled, finished_count, idle_no_done = [], [], 0, []
            stalled_subtrees: list[dict[str, Any]] = []
            settled_keys: set[tuple[str, str]] = set()
            dp_by_key: dict[tuple[str, str], pathlib.Path | None] = {}
            done_by_key: dict[tuple[str, str], tuple[bool, str]] = {}

            # Local-first DONE.json scan before calling state_fn on any entry.
            local_done_entries: list[tuple[str, str, str]] = []
            local_done_keys: set[tuple[str, str]] = set()
            for e in entries:
                slot, cid = e["slot"], e["conversation_id"]
                key = (slot, cid)
                dp = _resolve_done_sentinel_path(e)
                dp_by_key[key] = dp
                d_ok, d_state = _safe_check_done(dp, cid, slot)
                done_by_key[key] = (d_ok, d_state)
                if d_ok and key not in local_done_keys:
                    local_done_keys.add(key)
                    local_done_entries.append((slot, cid, "DONE"))

            def _local_status_line() -> str:
                loc_parts: list[str] = []
                for e_loc in entries:
                    s_loc, c_loc = e_loc["slot"], e_loc["conversation_id"]
                    d_ok_loc, d_state_loc = done_by_key[(s_loc, c_loc)]
                    if d_ok_loc:
                        tag_loc = "DONE"
                    elif d_state_loc == "STALE_DONE" or d_state_loc.startswith("INVALID_DONE"):
                        tag_loc = d_state_loc
                    else:
                        tag_loc = "pending"
                    loc_parts.append(f"{s_loc}:LOCAL/{tag_loc}")
                return " | ".join(loc_parts)

            if args.wake_mode == "any" and local_done_entries:
                for s_done, c_done, _ in local_done_entries:
                    _record_done_outcome(s_done, c_done)
                line = _local_status_line()
                if line != last_line:
                    print(f"[{elapsed:6.1f}s] {line}", flush=True)
                    last_line = line
                print(f"[WAKE_ANY] Settled: {local_done_entries}", flush=True)
                _persist_watch_status("completed")
                return 0
            if args.wake_mode == "all" and all(done_by_key[(e["slot"], e["conversation_id"])][0] for e in entries):
                for s_done, c_done, _ in local_done_entries:
                    _record_done_outcome(s_done, c_done)
                line = _local_status_line()
                if line != last_line:
                    print(f"[{elapsed:6.1f}s] {line}", flush=True)
                    last_line = line
                print(f"[WAKE_ALL_COMPLETE] All {len(entries)} conversations verified DONE: {local_done_entries}", flush=True)
                _persist_watch_status("completed")
                return 0

            inbox_index: dict[str, list[dict[str, Any]]] = {}
            if scan_inbox_fn is not None and any(
                not done_by_key[(e_in["slot"], e_in["conversation_id"])][0] for e_in in entries
            ):
                try:
                    scanned = scan_inbox_fn()
                    if isinstance(scanned, dict):
                        inbox_index = scanned
                except Exception:
                    inbox_index = {}

            pending_cids = list(
                dict.fromkeys(
                    e["conversation_id"]
                    for e in entries
                    if not done_by_key[(e["slot"], e["conversation_id"])][0]
                )
            )
            state_by_cid: dict[str, str] = {}
            if pending_cids and args.wake_mode != "any":
                for res in parallel_map_rpc(pending_cids, state_fn):
                    state_by_cid[res.item] = (
                        res.value if res.ok and res.value is not None else "UNKNOWN"
                    )

            for e in entries:
                slot, cid = e["slot"], e["conversation_id"]
                key = (slot, cid)
                done_ok, done_state = done_by_key[key]
                if done_ok:
                    finished_count += 1
                    if key not in settled_keys:
                        settled_keys.add(key)
                        newly_settled.append((slot, cid, "DONE"))
                    parts.append(f"{slot}:LOCAL/DONE")
                    continue

                queued = inbox_index.get(cid)
                if queued:
                    print(
                        f"[watch] durable_inbox wake queued for {slot or cid} ({cid}): {len(queued)} message(s) "
                        f"— consume via 'fractalpus bus inbox --conversation-id {cid} --ack'",
                        flush=True,
                    )

                st = state_by_cid[cid] if cid in state_by_cid else state_fn(cid)

                # Mid-RPC local re-check: refresh pending DONE.json files in both `any` and `all` modes.
                recheck_settled: list[tuple[str, str, str]] = []
                recheck_keys: set[tuple[str, str]] = set()
                for e_re in entries:
                    s_re, c_re = e_re["slot"], e_re["conversation_id"]
                    k_re = (s_re, c_re)
                    if done_by_key[k_re][0]:
                        continue
                    r_ok, r_state = _safe_check_done(dp_by_key[k_re], c_re, s_re)
                    done_by_key[k_re] = (r_ok, r_state)
                    if r_ok and k_re not in recheck_keys:
                        recheck_keys.add(k_re)
                        recheck_settled.append((s_re, c_re, "DONE"))
                if args.wake_mode == "any" and recheck_settled:
                    for s_done, c_done, _ in recheck_settled:
                        _record_done_outcome(s_done, c_done)
                    line = _local_status_line()
                    if line != last_line:
                        print(f"[{elapsed:6.1f}s] {line}", flush=True)
                        last_line = line
                    print(f"[WAKE_ANY] Settled: {recheck_settled}", flush=True)
                    _persist_watch_status("completed")
                    return 0
                if args.wake_mode == "all" and all(
                    done_by_key[(e_all["slot"], e_all["conversation_id"])][0] for e_all in entries
                ):
                    all_done_entries = [(e_all["slot"], e_all["conversation_id"], "DONE") for e_all in entries]
                    for s_done, c_done, _ in all_done_entries:
                        _record_done_outcome(s_done, c_done)
                    line = _local_status_line()
                    if line != last_line:
                        print(f"[{elapsed:6.1f}s] {line}", flush=True)
                        last_line = line
                    print(f"[WAKE_ALL_COMPLETE] All {len(entries)} conversations verified DONE: {all_done_entries}", flush=True)
                    _persist_watch_status("completed")
                    return 0
                done_ok, done_state = done_by_key[key]

                liveness = {"swarm_busy": False, "children_busy": False, "busy": False, "active_descendants": [], "reason": "idle"}
                if st == "IDLE":
                    liveness = check_child_liveness(
                        cid,
                        shifts_dir,
                        grace_seconds=swarm_grace,
                        max_task_age_s=max(float(args.max_wait), 3600.0),
                        has_recent_activity_fn=has_recent_activity_fn,
                        active_children_fn=active_children_fn,
                        check_done_fn=done_fn,
                        brain_roots=brain_roots,
                        entry=e,
                    )

                swarm_busy = bool(liveness["swarm_busy"])
                children_busy = bool(liveness["children_busy"])
                background_task_busy = bool(liveness.get("background_task_busy"))
                subtree_bg_task_busy = background_task_busy
                if st == "IDLE" and not subtree_bg_task_busy and liveness.get("active_descendants"):
                    desc_cards_map = _load_shift_cards_map(shifts_dir)
                    for dcid in liveness["active_descendants"]:
                        if detect_active_background_tasks(
                            dcid,
                            brain_roots=brain_roots,
                            active_window_s=swarm_grace,
                            max_task_age_s=max(float(args.max_wait), 3600.0),
                            entry=desc_cards_map.get(dcid),
                        )[0]:
                            subtree_bg_task_busy = True
                            break

                subtree_snap: dict[str, Any] | None = None
                if st == "IDLE" and (children_busy or swarm_busy):
                    subtree_snap = snapshot_subtree_progress(
                        cid,
                        list(liveness.get("active_descendants") or []),
                        entry=e,
                        shifts_dir=shifts_dir,
                        brain_roots=brain_roots,
                        done_state=done_state,
                    )

                if st == "RUNNING" or subtree_bg_task_busy:
                    last_progress[key] = now_t
                    last_subtree_progress[key] = now_t
                    if st == "RUNNING":
                        seen_running[key] = True
                    idle_streaks[key] = 0
                elif st == "IDLE" and (children_busy or swarm_busy):
                    idle_streaks[key] = 0
                    cur_wm = subtree_snap["watermark"] if subtree_snap is not None else None
                    if key not in prev_subtree_watermarks or prev_subtree_watermarks[key] != cur_wm:
                        prev_subtree_watermarks[key] = cur_wm
                        last_subtree_progress[key] = now_t
                        last_progress[key] = now_t
                elif st == "IDLE" and (seen_running[key] or elapsed >= 20.0):
                    idle_streaks[key] += 1

                # OTP zero-token checks: LOOP_SIGNATURE, BLAST_QUARANTINE, STALL_IDLE
                restart_reason = ""
                tx_paths: list[pathlib.Path] = []
                if not done_ok:
                    tx_paths = find_child_transcript_paths(cid, entry=e, brain_roots=brain_roots)
                    prev_wm = restarted_tx_watermarks.get(key)
                    cur_wm = _tx_snapshot(tx_paths) if tx_paths else {}
                    # After a LOOP_SIGNATURE restart: skip unchanged `.json` sidecars and read `.jsonl` only past the saved byte offset.
                    scan_paths: list[pathlib.Path] = []
                    start_offsets: dict[str, int] = {}
                    for p in tx_paths:
                        pk = os.path.normcase(str(p))
                        if prev_wm is not None and pk in prev_wm:
                            if p.suffix.lower() == ".json":
                                if cur_wm.get(pk) == prev_wm[pk]:
                                    continue
                            else:
                                start_offsets[pk] = prev_wm[pk][0]
                        scan_paths.append(p)
                    if scan_paths:
                        ring = extract_transcript_signatures(scan_paths, max_size=ring_size, start_offsets=start_offsets)
                        loop_info = ring.detect_loop(threshold=loop_threshold)
                        if loop_info is not None:
                            _emit(build_supervisor_event(
                                EVENT_LOOP_SIGNATURE,
                                slot=slot,
                                conversation_id=cid,
                                detail=f"tool={loop_info['tool']} repeated {loop_info['count']}x (>={loop_threshold})",
                                data=loop_info,
                            ))
                            record_supervisor_outcome(
                                cal_store,
                                evaluator_id=f"org_bus_supervisor:{slot or cid}",
                                raw_output=EVENT_LOOP_SIGNATURE,
                                confidence=0.95,
                                outcome=OutcomeLabel.TP,
                                metadata={"slot": slot, "conversation_id": cid, "event": EVENT_LOOP_SIGNATURE, "loop_info": loop_info},
                            )
                            restart_reason = EVENT_LOOP_SIGNATURE

                    owned_globs = e.get("owned_globs")
                    if owned_globs:
                        touched = _collect_entry_touched_files(e)
                        bq_evt = evaluate_blast_quarantine(
                            slot,
                            cid,
                            owned_globs=owned_globs,
                            touched_files=touched,
                            peer_entries=entries,
                            normalize_glob_fn=normalize_glob_fn,
                            globs_overlap_fn=globs_overlap_fn,
                        )
                        if bq_evt is not None:
                            _emit(bq_evt)
                            record_supervisor_outcome(
                                cal_store,
                                evaluator_id=f"org_bus_supervisor:{slot or cid}",
                                raw_output=EVENT_BLAST_QUARANTINE,
                                confidence=0.95,
                                outcome=OutcomeLabel.TP,
                                metadata={"slot": slot, "conversation_id": cid, "event": EVENT_BLAST_QUARANTINE},
                            )
                            if not restart_reason:
                                restart_reason = EVENT_BLAST_QUARANTINE

                    stall_evt = evaluate_stall_idle(
                        slot,
                        cid,
                        conv_state=st,
                        last_progress_ts=last_progress.get(key, t0),
                        now_ts=now_t,
                        stall_seconds=stall_seconds,
                        liveness=liveness,
                    )
                    if stall_evt is not None:
                        if key not in stall_notified_keys:
                            stall_notified_keys.add(key)
                            _emit(stall_evt)
                    else:
                        stall_notified_keys.discard(key)

                    subtree_stall_evt = evaluate_stall_subtree(
                        slot,
                        cid,
                        conv_state=st,
                        last_subtree_progress_ts=last_subtree_progress.get(key, now_t),
                        now_ts=now_t,
                        stall_seconds=subtree_stall_seconds,
                        liveness=liveness,
                        subtree_snapshot=subtree_snap,
                        only_done=only_done,
                        subtree_bg_task_busy=subtree_bg_task_busy,
                    )
                    if subtree_stall_evt is not None:
                        stalled_subtrees.append(subtree_stall_evt)

                    unread_wakes = inbox_index.get(cid) or []
                    idle_for_s = now_t - last_progress.get(key, t0)
                    if st == "IDLE" and idle_for_s >= stall_seconds and (children_busy or unread_wakes) and subtree_stall_evt is None:
                        if key not in stall_recovery_notified_keys:
                            stall_recovery_notified_keys.add(key)
                            rec_evt = build_supervisor_event(
                                "STALLED_COORDINATOR_RECOVERY",
                                slot=slot,
                                conversation_id=cid,
                                detail=(
                                    f"Coordinator IDLE for {idle_for_s:.1f}s >= stall_seconds={stall_seconds:.1f}s "
                                    f"with children_busy={children_busy} unread_wakes={len(unread_wakes)}"
                                ),
                                data={
                                    "idle_seconds": idle_for_s,
                                    "stall_seconds": stall_seconds,
                                    "children_busy": children_busy,
                                    "active_descendants": list(liveness.get("active_descendants") or []),
                                    "unread_wakes": len(unread_wakes),
                                    "action": "wake_or_recover_coordinator",
                                },
                            )
                            _emit(rec_evt)
                            print(f"[STALLED_COORDINATOR_RECOVERY] {json.dumps(rec_evt, sort_keys=True)}", flush=True)
                    else:
                        stall_recovery_notified_keys.discard(key)

                if not done_ok:
                    will_restart = restart_fn is not None and (
                        restart_reason in (EVENT_LOOP_SIGNATURE, EVENT_BLAST_QUARANTINE)
                        or ((not only_done) and idle_streaks[key] >= 3)
                    )
                    will_idle_no_done = (not only_done) and idle_streaks[key] >= 3
                    if will_restart or will_idle_no_done:
                        final_ok, final_state = _safe_check_done(dp_by_key[key], cid, slot)
                        if final_ok:
                            done_ok, done_state = final_ok, final_state
                            done_by_key[key] = (done_ok, done_state)

                restarted_this_tick = False
                if (not done_ok) and restart_fn is not None and (
                    restart_reason in (EVENT_LOOP_SIGNATURE, EVENT_BLAST_QUARANTINE)
                    or ((not only_done) and idle_streaks[key] >= 3)
                ):
                    reason = restart_reason or "IDLE_NO_DONE"
                    ctrl = _get_pivot_controller(slot, cid)
                    if ctrl.state not in (PivotState.COMMITTED, PivotState.ESCALATED):
                        pivot_evt = build_typed_pivot_event(
                            reason,
                            source_id=f"{slot}:{cid}",
                            evidence={"slot": slot, "conversation_id": cid, "reason": reason},
                            reason=reason,
                        )
                        r_evt_holder: list[dict[str, Any]] = []

                        def _run_restart_for_pivot() -> tuple[bool, str, tuple[str, ...]]:
                            evt = attempt_one_for_one_restart(e, reason=reason, budget=budget, restart_fn=restart_fn)
                            r_evt_holder.append(evt)
                            if evt["event"] == EVENT_RESTART_TRIGGERED:
                                new_id = str(evt.get("conversation_id") or e.get("conversation_id") or "")
                                return (
                                    True,
                                    f"restart-{slot}-{new_id or cid}",
                                    (f"restart:{reason}", f"track:{new_id or cid}"),
                                )
                            return (False, f"restart-failed-{slot}-{cid}", ())

                        route_supervisor_pivot(ctrl, pivot_evt, restart_fn=_run_restart_for_pivot)
                        if r_evt_holder:
                            r_evt = r_evt_holder[0]
                            _emit(r_evt)
                            if r_evt["event"] == EVENT_RESTART_TRIGGERED:
                                record_supervisor_outcome(
                                    cal_store,
                                    evaluator_id=f"org_bus_supervisor:{slot or cid}",
                                    raw_output=EVENT_RESTART_TRIGGERED,
                                    confidence=0.85,
                                    outcome=OutcomeLabel.TP,
                                    metadata={"slot": slot, "conversation_id": e["conversation_id"], "reason": reason},
                                )
                                restarted_this_tick = True
                                old_key = key
                                old_dp = dp_by_key.pop(old_key, None)
                                done_by_key.pop(old_key, None)
                                seen_running.pop(old_key, None)
                                idle_streaks.pop(old_key, None)
                                last_progress.pop(old_key, None)
                                last_subtree_progress.pop(old_key, None)
                                prev_subtree_watermarks.pop(old_key, None)
                                restarted_tx_watermarks.pop(old_key, None)
                                cid = e["conversation_id"]
                                key = (slot, cid)
                                # Allocate a fresh controller for the replacement CID so subsequent
                                # restarts within max_restarts are not blocked by the prior COMMITTED FSM.
                                controllers[f"{slot}:{cid}"] = PivotController(bounds=effective_bounds)
                                dp_by_key[key] = _resolve_done_sentinel_path(e) if old_dp is None else old_dp
                                done_by_key[key] = (False, "missing")
                                seen_running[key] = False
                                idle_streaks[key] = 0
                                last_progress[key] = now_t
                                if reason == EVENT_LOOP_SIGNATURE and tx_paths:
                                    restarted_tx_watermarks[key] = _tx_snapshot(tx_paths)
                            elif r_evt["event"] == EVENT_RESTART_EXHAUSTED:
                                record_supervisor_outcome(
                                    cal_store,
                                    evaluator_id=f"org_bus_supervisor:{slot or cid}",
                                    raw_output=EVENT_RESTART_EXHAUSTED,
                                    confidence=0.9,
                                    outcome=OutcomeLabel.FP,
                                    metadata={"slot": slot, "conversation_id": cid, "reason": reason},
                                )

                if done_ok:
                    finished_count += 1
                    tag = "DONE"
                    _record_done_outcome(slot, cid)
                    if key not in settled_keys:
                        settled_keys.add(key)
                        newly_settled.append((slot, cid, tag))
                elif restarted_this_tick:
                    tag = "restarted"
                elif (not only_done) and idle_streaks[key] >= 3:
                    finished_count += 1
                    tag = "IDLE_NO_DONE"
                    if key not in recorded_idle_keys:
                        recorded_idle_keys.add(key)
                        record_supervisor_outcome(
                            cal_store,
                            evaluator_id=f"org_bus_supervisor:{slot or cid}",
                            raw_output="IDLE_NO_DONE",
                            confidence=0.8,
                            outcome=OutcomeLabel.FN,
                            metadata={"slot": slot, "conversation_id": cid, "done_state": done_state},
                        )
                    if key not in settled_keys:
                        settled_keys.add(key)
                        newly_settled.append((slot, cid, tag))
                    idle_no_done.append((slot, cid, done_state))
                else:
                    if done_state == "STALE_DONE" or done_state.startswith("INVALID_DONE"):
                        tag = done_state
                    elif background_task_busy:
                        tag = "bg_task_active"
                    elif swarm_busy:
                        tag = "swarm_active"
                    elif children_busy:
                        tag = "children_active"
                    else:
                        tag = "working"
                parts.append(f"{slot}:{st}/{tag}")

            # Reconcile any entries that flipped to DONE mid-RPC during a later entry's RPC.
            for e_fin in entries:
                k_fin = (e_fin["slot"], e_fin["conversation_id"])
                if done_by_key[k_fin][0] and k_fin not in settled_keys:
                    settled_keys.add(k_fin)
                    newly_settled.append((e_fin["slot"], e_fin["conversation_id"], "DONE"))
            idle_no_done = [item for item in idle_no_done if not done_by_key.get((item[0], item[1]), (False, ""))[0]]
            finished_count = len(settled_keys)

            line = " | ".join(parts)
            if line != last_line:
                print(f"[{elapsed:6.1f}s] {line}", flush=True)
                last_line = line

            def _build_wake_payload(settled_items: list[tuple[str, str, str]]) -> dict[str, Any]:
                outcomes: list[dict[str, Any]] = []
                for s_slot, s_cid, s_tag in settled_items:
                    dp = dp_by_key.get((s_slot, s_cid))
                    ddata = _read_json_dict_quiet(dp) if dp is not None else None
                    if ddata is not None:
                        cls = classify_terminal_status(ddata.get("status"), ddata)
                    else:
                        cls = classify_terminal_status("completed" if s_tag == "DONE" else "failed", None)
                    outcomes.append({
                        "slot": s_slot,
                        "conversation_id": s_cid,
                        "tag": s_tag,
                        "terminal_status": cls["terminal_status"],
                        "outcome_kind": cls["outcome_kind"],
                        "status_normalized_from": cls["status_normalized_from"],
                        "summary": cls["summary"],
                    })
                all_success = bool(outcomes) and all(o["outcome_kind"] == "success" for o in outcomes)
                return {
                    "all_success": all_success,
                    "outcomes": outcomes,
                }

            if args.wake_mode == "all" and finished_count == len(entries):
                _persist_watch_status("settled")
                if idle_no_done:
                    print(f"[WAKE_ALL_INCOMPLETE] Settled with idle_no_done={idle_no_done} all={newly_settled}", flush=True)
                    return 3
                wake_payload = _build_wake_payload(newly_settled)
                if wake_payload["all_success"]:
                    print(f"[WAKE_ALL_COMPLETE] All {len(entries)} conversations verified DONE: {newly_settled}", flush=True)
                else:
                    print(f"[WAKE_ALL_SETTLED] All {len(entries)} conversations settled (non-success outcomes present): {newly_settled}", flush=True)
                print(f"[WAKE_PAYLOAD] {json.dumps(wake_payload, sort_keys=True)}", flush=True)
                return 0
            if args.wake_mode == "any" and newly_settled:
                _persist_watch_status("settled")
                wake_payload = _build_wake_payload(newly_settled)
                print(f"[WAKE_ANY] Settled: {newly_settled}", flush=True)
                print(f"[WAKE_PAYLOAD] {json.dumps(wake_payload, sort_keys=True)}", flush=True)
                return 0
            if elapsed >= args.max_wait:
                record_supervisor_outcome(
                    cal_store,
                    evaluator_id="org_bus_supervisor:watch",
                    raw_output="TIMEOUT",
                    confidence=0.9,
                    outcome=OutcomeLabel.FN,
                    metadata={
                        "max_wait": args.max_wait,
                        "finished_count": finished_count,
                        "entry_count": len(entries),
                    },
                )
                print(f"[TIMEOUT] Reached max_wait={args.max_wait}s ({finished_count}/{len(entries)} settled)", flush=True)
                return 2
            if stalled_subtrees:
                for sevt in stalled_subtrees:
                    _emit(sevt)
                    print(f"[STALL_SUBTREE] {json.dumps(sevt['data'], sort_keys=True)}", flush=True)
                    record_supervisor_outcome(
                        cal_store,
                        evaluator_id=f"org_bus_supervisor:{sevt['slot'] or sevt['conversation_id']}",
                        raw_output=EVENT_STALL_SUBTREE,
                        confidence=0.95,
                        outcome=OutcomeLabel.TP,
                        metadata=dict(sevt["data"]),
                    )
                _persist_watch_status("stalled")
                print(f"[WAKE_STALL_SUBTREE] {json.dumps([s['data'] for s in stalled_subtrees], sort_keys=True)}", flush=True)
                return 4
            if heartbeat_sec > 0.0 and (now_t - last_heartbeat_ts) >= heartbeat_sec:
                hb_elapsed = now_t - t0
                print(f"[HEARTBEAT] elapsed={hb_elapsed:.1f}s watching={len(entries)}", flush=True)
                last_heartbeat_ts = now_t
            _sleep(args.interval)
    finally:
        if not terminal_status_persisted:
            _deregister_watch()


_ACTIVE_WATCH_STATUSES = ("active", "pending", "armed", "")


def _is_pid_alive(pid: Any) -> bool:
    """Cross-platform pure-stdlib check for whether a numeric PID is alive."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        ERROR_ACCESS_DENIED = 5
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
            kernel32.OpenProcess.restype = ctypes.c_void_p
            kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
            kernel32.GetExitCodeProcess.restype = ctypes.c_int
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_int
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return ctypes.get_last_error() == ERROR_ACCESS_DENIED
            try:
                exit_code = ctypes.c_ulong(0)
                ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
                return bool(ok and exit_code.value == STILL_ACTIVE)
            finally:
                kernel32.CloseHandle(handle)
        except (OSError, OverflowError, ValueError):
            return False
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _prune_dead_watches_map(
    watches_map: dict[str, Any],
    *,
    keep_watch_id: str = "",
    legacy_ttl_s: float = 1800.0,
    now_ts: float | None = None,
) -> bool:
    """Remove dead-PID or expired legacy active entries from watches_map in place."""
    ref_now = time.time() if now_ts is None else float(now_ts)
    stale_ids: list[str] = []
    for wid, rec in watches_map.items():
        if keep_watch_id and wid == keep_watch_id:
            continue
        if not isinstance(rec, dict):
            continue
        status = str(rec.get("status") or "").strip().lower()
        if status not in _ACTIVE_WATCH_STATUSES:
            continue
        if "pid" in rec:
            if not _is_pid_alive(rec.get("pid")):
                stale_ids.append(wid)
        else:
            ts = _parse_iso_utc_ts(rec.get("updated_utc") or rec.get("created_utc"))
            if ts is not None and (ref_now - ts) > legacy_ttl_s:
                stale_ids.append(wid)
    for wid in stale_ids:
        watches_map.pop(wid, None)
    return bool(stale_ids)


def _parse_iso_utc_ts(raw: Any) -> float | None:
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s).timestamp()
    except Exception:
        return None


def restore_persisted_watches(
    watches_path: pathlib.Path | str | None = None,
    *,
    repo_root: pathlib.Path | str | None = None,
    owner_pid: int | None = None,
    lease_ttl_seconds: float = 120.0,
    send_fn: Callable[[str, str], Any] | None = None,
    inbox_dir: pathlib.Path | str | None = None,
    check_done_fn: Callable[..., tuple[bool, str]] | None = None,
    now_utc: float | None = None,
) -> dict[str, Any]:
    """Restore active watches from `.ops/bus_watches.json` after restart/interruption.

    Acquires a lock-protected ownership lease (`pid` + `heartbeat_utc`), checks child
    `DONE.json` terminal states, delivers durable wakeups to parked parent coordinators
    (via `send_fn` and/or `.ops/bus_inbox/` wake sentinel), and tracks `notified_children`
    to prevent duplicate notifications.
    """
    resolved_root = pathlib.Path(repo_root or ".").resolve()
    wpath = pathlib.Path(watches_path) if watches_path is not None else (resolved_root / ".ops" / "bus_watches.json")
    receipt: dict[str, Any] = {
        "watches_path": str(wpath),
        "restored": 0,
        "notified": 0,
        "skipped_leased": 0,
        "watches": [],
        "errors": [],
    }
    if not wpath.is_file():
        return receipt

    pid = int(owner_pid if owner_pid is not None else os.getpid())
    now_ts = float(now_utc if now_utc is not None else time.time())
    done_checker = check_done_fn or _default_check_done_minimal
    resolved_inbox = pathlib.Path(inbox_dir) if inbox_dir is not None else (wpath.parent / "bus_inbox")

    with _card_file_lock(wpath):
        raw_data = _read_json_dict_quiet(wpath) or {}
        watches_map = raw_data.get("watches")
        if not isinstance(watches_map, dict):
            return receipt

        dirty = _prune_dead_watches_map(watches_map, now_ts=now_ts)
        for watch_id, watch_rec in watches_map.items():
            if not isinstance(watch_rec, dict):
                continue
            if str(watch_rec.get("status") or "").strip().lower() != "active":
                continue

            lease = watch_rec.get("lease")
            if isinstance(lease, dict):
                lease_pid = lease.get("pid")
                hb_ts = _parse_iso_utc_ts(lease.get("heartbeat_utc"))
                if (
                    lease_pid is not None
                    and int(lease_pid) != pid
                    and hb_ts is not None
                    and (now_ts - hb_ts) < float(lease_ttl_seconds)
                ):
                    receipt["skipped_leased"] += 1
                    continue

            watch_rec["lease"] = {
                "pid": pid,
                "heartbeat_utc": _utc_now_iso(),
            }
            dirty = True
            receipt["restored"] += 1

            entries: list[dict[str, Any]] = []
            manifest_raw = str(watch_rec.get("manifest_path") or "").strip()
            if manifest_raw:
                mpath = pathlib.Path(manifest_raw)
                if mpath.is_file():
                    mdata = _read_json_dict_quiet(mpath) or {}
                    for item in mdata.get("conversations", []):
                        if isinstance(item, dict):
                            entries.append(item)
            if not entries and isinstance(watch_rec.get("entries"), list):
                entries = [e for e in watch_rec["entries"] if isinstance(e, dict)]

            notified_set = set(str(x) for x in (watch_rec.get("notified_children") or []) if x)
            parent_cid = str(watch_rec.get("parent_cid") or "").strip()
            mode = str(watch_rec.get("mode") or "all").strip().lower()
            settled_count = 0
            newly_notified: list[str] = []

            for entry in entries:
                cid = str(entry.get("conversation_id") or "").strip()
                slot = str(entry.get("slot") or "").strip()
                raw_dp = str(entry.get("done_sentinel") or "").strip()
                if not raw_dp and entry.get("output_dir"):
                    raw_dp = str(pathlib.Path(entry["output_dir"]) / "DONE.json")
                if not raw_dp:
                    continue
                dp = pathlib.Path(raw_dp)
                try:
                    done_ok, _ = done_checker(dp, expected_cid=cid, expected_slot=slot)
                except Exception as exc:
                    receipt["errors"].append(f"{watch_id}:{cid}:check_done_failed:{exc}")
                    continue

                if not done_ok:
                    continue
                settled_count += 1
                child_key = cid or slot
                if child_key in notified_set:
                    continue

                ddata = _read_json_dict_quiet(dp) or {}
                cls = classify_terminal_status(ddata.get("status"), ddata)
                wake_payload = {
                    "watch_id": watch_id,
                    "parent_cid": parent_cid,
                    "slot": slot,
                    "conversation_id": cid,
                    "terminal_status": cls["terminal_status"],
                    "outcome_kind": cls["outcome_kind"],
                    "status_normalized_from": cls["status_normalized_from"],
                    "summary": cls["summary"],
                    "done_sentinel": str(dp),
                    "recovered_utc": _utc_now_iso(),
                }
                wake_msg = (
                    f"[WATCH_RECOVERY] watch={watch_id} slot={slot} cid={cid} "
                    f"status={cls['terminal_status']} outcome={cls['outcome_kind']} "
                    f"summary={cls['summary']}"
                )

                if parent_cid and send_fn is not None:
                    try:
                        send_fn(parent_cid, wake_msg)
                    except Exception as exc:
                        receipt["errors"].append(f"{watch_id}:{cid}:send_failed:{exc}")

                if parent_cid:
                    try:
                        parent_inbox = resolved_inbox / _safe_cid(parent_cid)
                        parent_inbox.mkdir(parents=True, exist_ok=True)
                        sentinel_path = parent_inbox / f"{_safe_cid(watch_id)}_{_safe_cid(child_key)}.json"
                        _atomic_write_json(sentinel_path, wake_payload)
                    except Exception as exc:
                        receipt["errors"].append(f"{watch_id}:{cid}:inbox_write_failed:{exc}")

                notified_set.add(child_key)
                newly_notified.append(child_key)
                receipt["notified"] += 1

            if newly_notified:
                watch_rec["notified_children"] = sorted(notified_set)
                dirty = True

            if entries and ((mode == "any" and settled_count > 0) or (settled_count >= len(entries))):
                watch_rec["status"] = "settled"
                watch_rec["updated_utc"] = _utc_now_iso()
                dirty = True

            receipt["watches"].append({
                "watch_id": watch_id,
                "status": watch_rec.get("status"),
                "settled_count": settled_count,
                "total_entries": len(entries),
                "newly_notified": newly_notified,
            })

        if dirty:
            _atomic_write_json(wpath, {"watches": watches_map})

    return receipt


# ---------------------------------------------------------------------------
# Extracted lifecycle supervision helpers (org_bus.py lines 3960–4408)
# ---------------------------------------------------------------------------

def collect_live_shift_snapshot(
    *,
    repo_root: pathlib.Path,
    ops_dir: pathlib.Path | None = None,
    gh_repo: str = "",
    manifest_path: pathlib.Path | None = None,
    run_cmd: Callable[..., tuple[int, str, str]] | None = None,
    check_done_fn: Callable[..., tuple[bool, str]] | None = None,
    parse_worktree_fn: Callable[[str], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    runner = run_cmd or _default_run_cmd_capture
    done_checker = check_done_fn or _default_check_done_minimal
    wt_parser = parse_worktree_fn or _default_parse_git_worktree_porcelain

    resolved_root = pathlib.Path(repo_root).resolve()
    rc_head, out_head, _ = runner(["git", "-C", str(resolved_root), "rev-parse", "--short", "HEAD"])
    git_head = out_head.strip() if rc_head == 0 else "unknown"
    rc_stat, out_stat, _ = runner(["git", "-C", str(resolved_root), "status", "-sb"])
    git_status = out_stat.strip() if rc_stat == 0 else ""
    rc_wt, out_wt, _ = runner(["git", "-C", str(resolved_root), "worktree", "list", "--porcelain"])
    worktrees = wt_parser(out_wt) if rc_wt == 0 else []

    pr_cmd = ["gh", "pr", "list", "--state", "open", "--json", "number,title,headRefName,url"]
    if gh_repo:
        pr_cmd.extend(["--repo", gh_repo])
    rc_pr, out_pr, _ = runner(pr_cmd)
    open_prs: list[dict[str, Any]] = []
    if rc_pr == 0 and out_pr.strip():
        try:
            parsed = json.loads(out_pr)
            if isinstance(parsed, list):
                open_prs = parsed
        except ValueError:
            open_prs = []

    issue_cmd = ["gh", "issue", "list", "--state", "open", "--limit", "50", "--json", "number,title,labels"]
    if gh_repo:
        issue_cmd.extend(["--repo", gh_repo])
    rc_iss, out_iss, _ = runner(issue_cmd)
    open_issues: list[dict[str, Any]] = []
    if rc_iss == 0 and out_iss.strip():
        try:
            parsed = json.loads(out_iss)
            if isinstance(parsed, list):
                open_issues = parsed
        except ValueError:
            open_issues = []

    children: list[dict[str, Any]] = []
    if manifest_path is not None and manifest_path.is_file():
        try:
            mdata = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
        except Exception:
            mdata = {}
        for entry in mdata.get("conversations", []):
            if not isinstance(entry, dict):
                continue
            cid = str(entry.get("conversation_id") or "").strip()
            slot = str(entry.get("slot") or "").strip()
            raw_dp = str(entry.get("done_sentinel") or "").strip()
            if not raw_dp and entry.get("output_dir"):
                raw_dp = str(pathlib.Path(entry["output_dir"]) / "DONE.json")
            done_ok = False
            done_state = "missing"
            if raw_dp:
                done_ok, done_state = done_checker(
                    pathlib.Path(raw_dp),
                    expected_cid=cid,
                    expected_slot=slot,
                )
            children.append({
                "slot": slot,
                "conversation_id": cid,
                "done_sentinel": raw_dp,
                "done_ok": done_ok,
                "done_state": done_state,
            })

    return {
        "collected_utc": _utc_now_iso(),
        "repo_root": str(resolved_root),
        "ops_dir": str(ops_dir.resolve()) if ops_dir is not None else "",
        "git_head": git_head,
        "git_status": git_status,
        "worktrees": worktrees,
        "open_prs": open_prs,
        "open_issues": open_issues,
        "children": children,
    }


def render_shift_handoff_md(handoff: dict[str, Any]) -> str:
    """Render a validated SHIFT_HANDOFF dict into readable Markdown."""
    lines: list[str] = [
        f"# Shift Handoff — {handoff.get('shift_id', '')}",
        "",
        f"- **Schema Version:** `{handoff.get('schema_version', '')}`",
        f"- **Role / Level:** `{handoff.get('role_level', '')}`",
        f"- **Conversation ID:** `{handoff.get('conversation_id', '')}`",
        f"- **Parent Conversation ID:** `{handoff.get('parent_conversation_id', '')}`",
        f"- **Handoff UTC:** `{handoff.get('handoff_utc', '')}`",
        f"- **Trigger Level:** `{handoff.get('trigger_level', '')}`",
        "",
        "## Trigger Reasons",
    ]
    for r in handoff.get("trigger_reasons") or []:
        lines.append(f"- {r}")
    lines.extend([
        "",
        "## Original Intent (Verbatim)",
        str(handoff.get("original_intent_verbatim") or ""),
        "",
        "## Verified Receipts",
    ])
    receipts = handoff.get("verified_receipts") or []
    if receipts:
        for r in receipts:
            lines.append(f"- {r}")
    else:
        lines.append("- (none recorded)")
    lines.extend([
        "",
        "## Active State",
        "```json",
        json.dumps(handoff.get("active_state") or {}, indent=2),
        "```",
        "",
        "## Rejected Paths",
    ])
    rejected = handoff.get("rejected_paths") or []
    if rejected:
        for r in rejected:
            lines.append(f"- {r}")
    else:
        lines.append("- (none)")
    lines.extend(["", "## Unresolved Tensions"])
    tensions = handoff.get("unresolved_tensions") or []
    if tensions:
        for t in tensions:
            lines.append(f"- {t}")
    else:
        lines.append("- (none)")
    lines.extend(["", "## First Three Moves"])
    for idx, move in enumerate(handoff.get("first_three_moves") or [], start=1):
        lines.append(f"{idx}. {move}")
    lines.append("")
    return "\n".join(lines)


def update_current_md(
    current_path: pathlib.Path,
    *,
    summary_lines: list[str],
    max_chars: int = 4096,
) -> dict[str, Any]:
    """Atomically write `.ops/CURRENT.md`, respecting `max_chars`."""
    budget = max(64, int(max_chars))
    marker = "...(truncated to fit max_chars)\n"
    text = "\n".join(summary_lines).rstrip("\n") + "\n"
    truncated = False
    if len(text) > budget:
        truncated = True
        keep = max(0, budget - len(marker))
        clipped = text[:keep]
        nl_idx = clipped.rfind("\n")
        if nl_idx > 0:
            clipped = clipped[: nl_idx + 1]
        text = clipped + marker
        if len(text) > budget:
            text = text[:budget]
    _atomic_write_text(current_path, text)
    return {"path": str(current_path), "chars": len(text), "truncated": truncated}


def _is_not_found_error(exc: BaseException) -> bool:
    """Return True if an exception indicates a missing/404 conversation."""
    msg = str(exc or "").lower()
    if any(tok in msg for tok in ("route not found", "endpoint not found", "method not found")):
        return False
    if _bus_io_is_not_found_error is not None:
        if bool(_bus_io_is_not_found_error(exc)):
            return True
        return (
            "code = not_found" in msg
            or ("grpc" in msg and "not_found" in msg)
            or ("conversation" in msg and "not_found" in msg)
        )
    return (
        "http 404" in msg
        or "status 404" in msg
        or "code = not_found" in msg
        or ("grpc" in msg and "not_found" in msg)
        or ("conversation" in msg and ("not found" in msg or "not_found" in msg))
    )


def _should_auto_pin_level(
    level: str,
    *,
    is_sniper: bool = False,
    ephemeral: bool = False,
) -> bool:
    """Auto-pin only active L0/L1 non-sniper, non-ephemeral conversations."""
    if is_sniper or ephemeral:
        return False
    return _normalize_bus_level(level, default="") in ("l0", "l1")


def _apply_conversation_pin(
    cid: str,
    *,
    pinned: bool,
    archived: bool = False,
    title: str = "",
    tags: list[str] | None = None,
    call_cs_fn: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Apply pinned/archived annotations to a conversation via ConversationService."""
    if call_cs_fn is None:
        raise RuntimeError("call_cs_fn is required to update conversation pin state.")
    ann: dict[str, Any] = {"pinned": bool(pinned), "archived": bool(archived)}
    if title:
        ann["title"] = title
    if tags is not None:
        ann["tags"] = list(tags)
    return call_cs_fn("UpdateConversation", {"conversationId": cid, "annotations": ann})


def _retire_conversation_quiet(
    cid: str,
    *,
    archive: bool = True,
    prefix: str = "[SHIFT-ENDED]",
    call_cs_fn: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    should_abort_fn: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    if call_cs_fn is None:
        raise RuntimeError("call_cs_fn is required to retire conversations.")
    d = _safe_dict(call_cs_fn("GetConversation", {"conversationId": cid}))
    if should_abort_fn is not None and should_abort_fn():
        return {"retired": "", "skipped_protected": cid, "archived": False}
    c = _safe_dict(d.get("conversation")) if "conversation" in d else d
    annotations = _safe_dict(c.get("annotations"))
    state = _safe_dict(c.get("state"))
    metadata = _safe_dict(c.get("metadata"))
    old_title = str(annotations.get("title") or state.get("summary") or cid)
    new_title = old_title if old_title.startswith(prefix) else f"{prefix} {old_title}"
    old_tags = list(_safe_list(annotations.get("tags")) or _safe_list(metadata.get("tags")))
    if "shift-ended" not in old_tags:
        old_tags.append("shift-ended")
    effective_archived = bool(archive) or bool(annotations.get("archived"))
    call_cs_fn(
        "UpdateConversation",
        {
            "conversationId": cid,
            "annotations": {
                "title": new_title,
                "pinned": False,
                "archived": effective_archived,
                "tags": old_tags,
            },
        },
    )
    return {"retired": cid, "new_title": new_title, "archived": effective_archived}


def _strip_shift_ended_prefix(title: str, prefix: str = "[SHIFT-ENDED]") -> str:
    """Repeatedly strip leading `prefix` and `[SHIFT-ENDED]` tokens (case-insensitive)."""
    cur = str(title or "").strip()
    prefixes: list[str] = []
    clean_p = str(prefix or "").strip()
    if clean_p:
        prefixes.append(clean_p)
    if all(p.lower() != "[shift-ended]" for p in prefixes):
        prefixes.append("[SHIFT-ENDED]")
    changed = True
    while changed and cur:
        changed = False
        cur_lower = cur.lower()
        for p in prefixes:
            if cur_lower.startswith(p.lower()):
                cur = cur[len(p):].strip()
                changed = True
                break
    return cur


def unretire_conversation_quiet(
    cid: str,
    *,
    level: str = "",
    prefix: str = "[SHIFT-ENDED]",
    shifts_dir: str = "",
    repo_root: str = "",
    manifest_path: str = "",
    now_utc: str = "",
    call_cs_fn: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    resolve_shifts_dir_fn: Callable[..., pathlib.Path | None] | None = None,
    atomic_write_json_fn: Callable[[pathlib.Path, Any], None] | None = None,
) -> dict[str, Any]:
    """Restore a mistakenly retired conversation and its matching shift cards."""
    if call_cs_fn is None:
        raise RuntimeError("call_cs_fn is required to unretire conversations.")
    clean_cid = str(cid or "").strip()
    ts = now_utc or _utc_now_iso()
    write_json = atomic_write_json_fn or _atomic_write_json

    d = _safe_dict(call_cs_fn("GetConversation", {"conversationId": clean_cid}))
    c = _safe_dict(d.get("conversation")) if "conversation" in d else d
    annotations = _safe_dict(c.get("annotations"))
    state = _safe_dict(c.get("state"))
    metadata = _safe_dict(c.get("metadata"))

    raw_title = str(annotations.get("title") or "")
    new_title = _strip_shift_ended_prefix(raw_title, prefix=prefix)
    if not new_title:
        new_title = _strip_shift_ended_prefix(str(state.get("summary") or ""), prefix=prefix)
    if not new_title:
        new_title = clean_cid

    raw_tags = list(_safe_list(annotations.get("tags")) or _safe_list(metadata.get("tags")))
    new_tags = [t for t in raw_tags if str(t or "").strip().lower() != "shift-ended"]

    card_pairs = _discover_card_paths_for_cid(
        clean_cid,
        shifts_dir=shifts_dir,
        repo_root=repo_root,
        manifest_path=manifest_path,
        resolve_shifts_dir_fn=resolve_shifts_dir_fn,
    )

    effective_level = str(level or "").strip()
    if not effective_level:
        for _, card in card_pairs:
            levels = sorted(_extract_normalized_levels([card]))
            if levels:
                effective_level = levels[0]
                break

    pinned = _should_auto_pin_level(effective_level)
    call_cs_fn(
        "UpdateConversation",
        {
            "conversationId": clean_cid,
            "annotations": {
                "title": new_title,
                "pinned": pinned,
                "archived": False,
                "tags": new_tags,
            },
        },
    )

    updated_paths: list[str] = []

    def _unretire_card(latest: dict[str, Any]) -> bool:
        latest.pop("retired", None)
        latest.pop("retired_utc", None)
        latest.pop("archived", None)
        if "title" in latest and isinstance(latest.get("title"), str):
            latest["title"] = _strip_shift_ended_prefix(latest["title"], prefix=prefix)
        if isinstance(latest.get("tags"), list):
            latest["tags"] = [
                t for t in latest["tags"]
                if str(t or "").strip().lower() != "shift-ended"
            ]
        ann = latest.get("annotations")
        if isinstance(ann, dict):
            ann_copy = dict(ann)
            if "title" in ann_copy and isinstance(ann_copy.get("title"), str):
                ann_copy["title"] = _strip_shift_ended_prefix(ann_copy["title"], prefix=prefix)
            if isinstance(ann_copy.get("tags"), list):
                ann_copy["tags"] = [
                    t for t in ann_copy["tags"]
                    if str(t or "").strip().lower() != "shift-ended"
                ]
            ann_copy["archived"] = False
            latest["annotations"] = ann_copy
        latest["active"] = True
        if str(latest.get("status") or "").strip().lower() == "retired":
            latest["status"] = "active"
        latest["updated_utc"] = ts
        return True

    for cp, _card in card_pairs:
        if _update_card_locked(
            cp,
            expected_cid=clean_cid,
            mutate_fn=_unretire_card,
            write_json_fn=write_json,
        ):
            updated_paths.append(str(cp))

    return {
        "unretired": clean_cid,
        "new_title": new_title,
        "pinned": pinned,
        "archived": False,
        "tags": new_tags,
        "cards_updated": updated_paths,
    }


_DESCENDANT_FILE_PATTERNS: tuple[str, ...] = (
    "l2*.json",
    "l3*.json",
    "*registry*.json",
    "*manifest*.json",
)
_DESCENDANT_EXCLUDE_NAMES: frozenset[str] = frozenset({
    "pcp_card.json",
    "done.json",
})


def _is_descendant_registry_file(path: pathlib.Path) -> bool:
    name = path.name.lower()
    if name in _DESCENDANT_EXCLUDE_NAMES or name.startswith("manifest_telemetry_"):
        return False
    return any(fnmatch.fnmatchcase(name, pat) for pat in _DESCENDANT_FILE_PATTERNS)


def _extract_child_entries(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if isinstance(data, dict):
        convs = data.get("conversations")
        if isinstance(convs, list):
            return [item for item in convs if isinstance(item, dict)]
        out: list[dict[str, Any]] = []
        for val in data.values():
            if isinstance(val, dict) and str(val.get("conversation_id") or "").strip():
                out.append(val)
        return out
    return []


def _read_json_any_quiet(path: pathlib.Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError):
        return None


def discover_descendant_cids(
    root_cid: str,
    *,
    shifts_dir: str = "",
    repo_root: str = "",
    manifest_path: str = "",
    manifest: dict[str, Any] | None = None,
    resolve_shifts_dir_fn: Callable[..., pathlib.Path | None] | None = None,
    skipped_out: list[str] | None = None,
    exclude_cids: Iterable[str] | None = None,
) -> list[str]:
    """Cycle-safe BFS discovery of descendant conversation IDs for `root_cid`.

    Merges all reachable metadata (shift cards, `pcp_card.json`, manifests, and registries)
    per CID BEFORE BFS traversal so discovery order cannot defeat cascade protection, and
    prefers current card ownership (`parent_conversation_id` / `parent_cid`) over stale
    manifest/registry parent edges.
    """
    clean_root = str(root_cid or "").strip()
    if not clean_root:
        return []
    excluded_set = {str(x or "").strip() for x in (exclude_cids or ()) if str(x or "").strip()}

    loaded_manifest: dict[str, Any] = dict(manifest) if isinstance(manifest, dict) else {}
    if not loaded_manifest and str(manifest_path or "").strip():
        mp = pathlib.Path(str(manifest_path)).resolve()
        if mp.is_file():
            loaded = _read_json_dict_quiet(mp)
            if isinstance(loaded, dict):
                loaded_manifest = loaded

    rshifts = resolve_shifts_dir_fn or _resolve_shifts_dir_for_manifest
    all_shifts_dirs = _resolve_all_shifts_dirs_for_manifest(
        loaded_manifest,
        shifts_dir=shifts_dir,
        repo_root=repo_root,
        resolve_shifts_dir_fn=rshifts,
    )

    # Phase 1: Pre-collect and merge all reachable card and manifest/registry metadata per CID.
    card_records_by_cid: dict[str, list[dict[str, Any]]] = {}
    manifest_records_by_cid: dict[str, list[dict[str, Any]]] = {}
    implicit_manifest_parents: dict[str, list[str]] = {}
    seen_card_files: set[str] = set()
    seen_reg_files: set[str] = set()
    record_worklist: collections.deque[tuple[str, dict[str, Any]]] = collections.deque()

    def _enqueue_record_for_scan(owner_cid: str, rec: dict[str, Any]) -> None:
        if isinstance(rec, dict):
            record_worklist.append((owner_cid, rec))

    def _load_card_file(cp: pathlib.Path) -> None:
        if not cp.is_file():
            return
        key = _norm_dedup_path_key(cp)
        if key in seen_card_files:
            return
        seen_card_files.add(key)
        card = _read_json_dict_quiet(cp)
        if card is None:
            return
        c_cid = str(card.get("conversation_id") or "").strip()
        if c_cid:
            card_records_by_cid.setdefault(c_cid, []).append(card)
        _enqueue_record_for_scan(c_cid, card)

    def _load_registry_file(reg_file: pathlib.Path, owner_cid: str) -> None:
        if not reg_file.is_file():
            return
        key = _norm_dedup_path_key(reg_file)
        if key in seen_reg_files:
            return
        seen_reg_files.add(key)
        raw_data = _read_json_any_quiet(reg_file)
        if raw_data is None:
            return
        for entry in _extract_child_entries(raw_data):
            e_cid = str(entry.get("conversation_id") or "").strip()
            if not e_cid:
                continue
            manifest_records_by_cid.setdefault(e_cid, []).append(entry)
            e_parent = str(entry.get("parent_conversation_id") or entry.get("parent_cid") or "").strip()
            if not e_parent and owner_cid:
                implicit_manifest_parents.setdefault(e_cid, []).append(owner_cid)
            _enqueue_record_for_scan(e_cid, entry)

    for sdir in all_shifts_dirs:
        if sdir is not None and sdir.is_dir():
            try:
                card_paths = sorted(sdir.glob("*.json")) + sorted(sdir.glob("*/pcp_card.json"))
            except OSError:
                card_paths = []
            for cp in card_paths:
                _load_card_file(cp)

    for entry in _extract_child_entries(loaded_manifest):
        e_cid = str(entry.get("conversation_id") or "").strip()
        if not e_cid:
            continue
        manifest_records_by_cid.setdefault(e_cid, []).append(entry)
        _enqueue_record_for_scan(e_cid, entry)

    while record_worklist:
        owner_cid, rec = record_worklist.popleft()
        if _is_nonempty_str(rec.get("pcp_card_path")):
            _load_card_file(pathlib.Path(str(rec["pcp_card_path"])))
        indices = rec.get("pcp_card_indices")
        if isinstance(indices, list):
            for idx_path in indices:
                if _is_nonempty_str(idx_path):
                    _load_card_file(pathlib.Path(str(idx_path)))
        if _is_nonempty_str(rec.get("output_dir")):
            out_p = pathlib.Path(str(rec["output_dir"]))
            _load_card_file(out_p / "pcp_card.json")
            if out_p.is_dir():
                try:
                    for child_p in sorted(out_p.iterdir()):
                        if child_p.is_file() and _is_descendant_registry_file(child_p):
                            _load_registry_file(child_p, owner_cid)
                except OSError:
                    pass
        if _is_nonempty_str(rec.get("done_sentinel")):
            _load_card_file(pathlib.Path(str(rec["done_sentinel"])).parent / "pcp_card.json")
        if _is_nonempty_str(rec.get("deliverable_path")):
            _load_card_file(pathlib.Path(str(rec["deliverable_path"])).parent / "pcp_card.json")
        for reg_key in ("child_manifest", "manifest_path"):
            raw_reg = str(rec.get(reg_key) or "").strip()
            if raw_reg:
                _load_registry_file(pathlib.Path(raw_reg), owner_cid)

    def _merged_levels(cid: str) -> set[str]:
        return _extract_normalized_levels(
            card_records_by_cid.get(cid, []) + manifest_records_by_cid.get(cid, [])
        )

    # Build parent -> children map with current card ownership overriding stale manifests.
    all_cids: list[str] = list(dict.fromkeys(
        list(card_records_by_cid.keys())
        + list(manifest_records_by_cid.keys())
        + list(implicit_manifest_parents.keys())
    ))
    children_by_parent: dict[str, list[str]] = {}
    for c_cid in all_cids:
        card_parents: list[str] = []
        for card in card_records_by_cid.get(c_cid, []):
            p_cid = str(card.get("parent_conversation_id") or card.get("parent_cid") or "").strip()
            if p_cid and p_cid not in card_parents:
                card_parents.append(p_cid)
        if card_parents:
            effective_parents = card_parents
        else:
            effective_parents = []
            for entry in manifest_records_by_cid.get(c_cid, []):
                e_parent = str(entry.get("parent_conversation_id") or entry.get("parent_cid") or "").strip()
                if e_parent and e_parent not in effective_parents:
                    effective_parents.append(e_parent)
            for imp_parent in implicit_manifest_parents.get(c_cid, []):
                if imp_parent and imp_parent not in effective_parents:
                    effective_parents.append(imp_parent)
        for p_cid in effective_parents:
            bucket = children_by_parent.setdefault(p_cid, [])
            if c_cid not in bucket:
                bucket.append(c_cid)

    # Phase 2: Cycle-safe BFS traversal using merged levels and explicit exclusions.
    root_levels = _merged_levels(clean_root)
    skipped_set: set[str] = set()
    visited: set[str] = {clean_root}
    queue: collections.deque[str] = collections.deque([clean_root])
    descendants: list[str] = []

    while queue:
        cur_cid = queue.popleft()
        for child_cid in children_by_parent.get(cur_cid, []):
            if child_cid in visited:
                continue
            if child_cid in excluded_set:
                visited.add(child_cid)
                skipped_set.add(child_cid)
                continue
            child_levels = _merged_levels(child_cid)
            if "l0" in child_levels or (root_levels and bool(child_levels & root_levels)):
                visited.add(child_cid)
                skipped_set.add(child_cid)
                continue
            visited.add(child_cid)
            descendants.append(child_cid)
            queue.append(child_cid)

    if skipped_out is not None:
        skipped_out.extend(sorted(skipped_set))
    return descendants


def retire_conversation_tree(
    root_cid: str,
    *,
    archive: bool = True,
    recursive: bool = True,
    prefix: str = "[SHIFT-ENDED]",
    shifts_dir: str = "",
    repo_root: str = "",
    manifest_path: str = "",
    manifest: dict[str, Any] | None = None,
    now_utc: str = "",
    exclude_cids: Iterable[str] | None = None,
    abort_root_on_descendant_error: bool = False,
    force: bool = False,
    drain_custodian_cid: str = "",
    drain_if_busy: bool = False,
    retired_by: str = "",
    retire_reason: str = "",
    check_child_liveness_fn: Callable[..., dict[str, Any]] | None = None,
    call_cs_fn: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    resolve_shifts_dir_fn: Callable[..., pathlib.Path | None] | None = None,
    atomic_write_json_fn: Callable[[pathlib.Path, Any], None] | None = None,
) -> dict[str, Any]:
    """Retire `root_cid` (unpin + archive by default) and optionally its descendant subtree."""
    ts = now_utc or _utc_now_iso()
    excluded_set = {str(x or "").strip() for x in (exclude_cids or ()) if str(x or "").strip()}
    if str(root_cid or "").strip() in excluded_set:
        excluded_res: dict[str, Any] = {
            "retired": "",
            "new_title": "",
            "archived": False,
            "cards_updated": [],
            "retired_utc": ts,
            "skipped_shift_successors": [str(root_cid).strip()],
        }
        if str(retired_by or "").strip():
            excluded_res["retired_by"] = retired_by
        if str(retire_reason or "").strip():
            excluded_res["retire_reason"] = retire_reason
        return excluded_res

    if not force and (bool(str(drain_custodian_cid or "").strip()) or drain_if_busy):
        liveness_fn = check_child_liveness_fn or check_child_liveness
        sdir_arg: pathlib.Path | None = pathlib.Path(shifts_dir) if shifts_dir else None
        liveness = liveness_fn(root_cid, sdir_arg)
        if isinstance(liveness, dict) and liveness.get("busy"):
            cards_updated = _stamp_retired_shift_cards(
                root_cid,
                archived=False,
                shifts_dir=shifts_dir,
                repo_root=repo_root,
                manifest_path=manifest_path,
                now_utc=ts,
                retired_by=retired_by,
                retire_reason=retire_reason,
                status="draining",
                drain_custodian_cid=drain_custodian_cid,
                resolve_shifts_dir_fn=resolve_shifts_dir_fn,
                atomic_write_json_fn=atomic_write_json_fn,
            )
            return {
                "retired": "",
                "draining": root_cid,
                "status": "draining",
                "drain_custodian_cid": drain_custodian_cid,
                "liveness": liveness,
                "archived": False,
                "cards_updated": cards_updated,
                "retired_by": retired_by,
                "retire_reason": retire_reason,
                "retired_utc": ts,
            }

    skipped_sorted: list[str] = []
    descendants_retired: list[dict[str, Any]] = []
    descendants_skipped_404: list[str] = []
    descendant_errors: list[dict[str, Any]] = []

    if recursive:
        skipped_shift_successors: list[str] = []
        desc_cids = discover_descendant_cids(
            root_cid,
            shifts_dir=shifts_dir,
            repo_root=repo_root,
            manifest_path=manifest_path,
            manifest=manifest,
            resolve_shifts_dir_fn=resolve_shifts_dir_fn,
            skipped_out=skipped_shift_successors,
            exclude_cids=excluded_set,
        )
        skipped_sorted = sorted(set(skipped_shift_successors))
        target_desc_cids = [cid for cid in desc_cids if cid not in excluded_set]

        resolved_sdir: pathlib.Path | None = None
        if shifts_dir:
            sdir_path = pathlib.Path(shifts_dir)
            if sdir_path.is_dir():
                resolved_sdir = sdir_path
        elif resolve_shifts_dir_fn is not None:
            try:
                resolved_sdir = resolve_shifts_dir_fn(manifest, shifts_dir=shifts_dir, repo_root=repo_root)
            except TypeError:
                try:
                    ws = pathlib.Path(repo_root) if repo_root else None
                    resolved_sdir = resolve_shifts_dir_fn(ws_root=ws, explicit_shifts_dir=shifts_dir or None)
                except Exception:
                    resolved_sdir = None
            except Exception:
                resolved_sdir = None

        def _is_descendant_adopted_now(desc_cid: str) -> bool:
            if resolved_sdir is None or not resolved_sdir.is_dir():
                return False
            try:
                card_paths = sorted(resolved_sdir.glob("*.json"))
            except OSError:
                return False
            for card_path in card_paths:
                try:
                    if "_card_file_lock" in globals():
                        with _card_file_lock(card_path):
                            card_data = _read_json_dict_quiet(card_path)
                    else:
                        card_data = _read_json_dict_quiet(card_path)
                except Exception:
                    continue
                if not isinstance(card_data, dict):
                    continue
                card_cid = str(card_data.get("conversation_id") or card_data.get("cid") or "").strip()
                if card_cid != desc_cid:
                    continue
                if card_data.get("adopted") is True or card_data.get("surviving") is True:
                    return True
                prev_parents = {
                    str(card_data.get(k) or "").strip()
                    for k in ("adopted_by", "rebound_from", "previous_parent_cid")
                    if str(card_data.get(k) or "").strip()
                }
                if root_cid in prev_parents:
                    cur_parents = {
                        str(card_data.get(k) or "").strip()
                        for k in ("parent_conversation_id", "parent_cid", "adopted_by")
                        if str(card_data.get(k) or "").strip()
                    }
                    if any(p != root_cid for p in cur_parents):
                        return True
            return False

        def _retire_one_desc(desc_cid: str) -> tuple[str, Any]:
            try:
                if _is_descendant_adopted_now(desc_cid):
                    return ("skipped_protected", {"retired": "", "skipped_protected": desc_cid, "archived": False})
                try:
                    d_rec = _retire_conversation_quiet(
                        desc_cid,
                        archive=archive,
                        prefix=prefix,
                        call_cs_fn=call_cs_fn,
                        should_abort_fn=lambda: _is_descendant_adopted_now(desc_cid),
                    )
                except TypeError as exc:
                    if "should_abort_fn" not in str(exc):
                        raise
                    d_rec = _retire_conversation_quiet(
                        desc_cid,
                        archive=archive,
                        prefix=prefix,
                        call_cs_fn=call_cs_fn,
                    )
                if d_rec.get("skipped_protected"):
                    return ("skipped_protected", d_rec)
                return ("ok", d_rec)
            except Exception as exc:
                if _is_not_found_error(exc):
                    return ("not_found", None)
                return ("error", str(exc))

        try:
            _retire_sig = inspect.signature(parallel_retire_tree)
            _accepts_retries = "retries" in _retire_sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in _retire_sig.parameters.values()
            )
        except (TypeError, ValueError):
            _accepts_retries = False
        _retire_kwargs: dict[str, Any] = {"retries": 1} if _accepts_retries else {}
        try:
            _retire_results = parallel_retire_tree(target_desc_cids, _retire_one_desc, **_retire_kwargs)
        except TypeError as _retire_exc:
            if "retries" not in str(_retire_exc):
                raise
            _retire_results = parallel_retire_tree(target_desc_cids, _retire_one_desc)
        for res in _retire_results:
            desc_cid = res.item
            if not res.ok or res.value is None:
                descendant_errors.append({"conversation_id": desc_cid, "error": res.error or "unknown error"})
                continue
            status_tag, payload = res.value
            if status_tag == "skipped_protected":
                continue
            if status_tag == "not_found":
                descendants_skipped_404.append(desc_cid)
                _stamp_retired_shift_cards(
                    desc_cid,
                    archived=bool(archive),
                    shifts_dir=shifts_dir,
                    repo_root=repo_root,
                    manifest_path=manifest_path,
                    now_utc=ts,
                    retired_by=retired_by,
                    retire_reason=retire_reason,
                    resolve_shifts_dir_fn=resolve_shifts_dir_fn,
                    atomic_write_json_fn=atomic_write_json_fn,
                )
                continue
            if status_tag == "error":
                descendant_errors.append({"conversation_id": desc_cid, "error": str(payload)})
                continue
            d_rec = payload
            d_cards = _stamp_retired_shift_cards(
                desc_cid,
                archived=bool(d_rec["archived"]),
                shifts_dir=shifts_dir,
                repo_root=repo_root,
                manifest_path=manifest_path,
                now_utc=ts,
                retired_by=retired_by,
                retire_reason=retire_reason,
                resolve_shifts_dir_fn=resolve_shifts_dir_fn,
                atomic_write_json_fn=atomic_write_json_fn,
            )
            descendants_retired.append({**d_rec, "cards_updated": d_cards})

    if abort_root_on_descendant_error and descendant_errors:
        result: dict[str, Any] = {
            "retired": "",
            "root_aborted": True,
            "cards_updated": [],
            "retired_utc": ts,
            "descendant_errors": descendant_errors,
        }
        if skipped_sorted:
            result["skipped_shift_successors"] = skipped_sorted
        if descendants_retired:
            result["descendants_retired"] = descendants_retired
        if descendants_skipped_404:
            result["descendants_skipped_404"] = descendants_skipped_404
        return result

    # Retire root last (bottom-up) so descendants are cleaned up before their parent.
    root_rec = _retire_conversation_quiet(
        root_cid,
        archive=archive,
        prefix=prefix,
        call_cs_fn=call_cs_fn,
    )
    cards_updated = _stamp_retired_shift_cards(
        root_cid,
        archived=bool(root_rec["archived"]),
        shifts_dir=shifts_dir,
        repo_root=repo_root,
        manifest_path=manifest_path,
        now_utc=ts,
        retired_by=retired_by,
        retire_reason=retire_reason,
        resolve_shifts_dir_fn=resolve_shifts_dir_fn,
        atomic_write_json_fn=atomic_write_json_fn,
    )
    result: dict[str, Any] = {
        "retired": root_cid,
        "new_title": root_rec["new_title"],
        "archived": bool(root_rec["archived"]),
        "cards_updated": cards_updated,
        "retired_utc": ts,
    }
    if str(retired_by or "").strip():
        result["retired_by"] = retired_by
    if str(retire_reason or "").strip():
        result["retire_reason"] = retire_reason
    if skipped_sorted:
        result["skipped_shift_successors"] = skipped_sorted
    if descendants_retired:
        result["descendants_retired"] = descendants_retired
    if descendants_skipped_404:
        result["descendants_skipped_404"] = descendants_skipped_404
    if descendant_errors:
        result["descendant_errors"] = descendant_errors
    return result


VALID_ROTATE_TRIGGERS: frozenset[str] = frozenset({"yellow", "red", "phase_boundary"})
_VALID_ACK_STATUSES: frozenset[str] = frozenset({"ok", "ack", "acknowledged", "accepted", "ready"})
_REJECTED_ACK_STATUSES: frozenset[str] = frozenset({"rejected", "denied", "error", "failed", "nack"})


def _is_ack_dict_valid(
    d: dict[str, Any],
    from_cid: str,
    new_cid: str,
    handoff_data: dict[str, Any] | None = None,
) -> bool:
    if d.get("acknowledged") is False:
        return False
    status = str(d.get("status") or "").strip().lower()
    if status in _REJECTED_ACK_STATUSES:
        return False
    ack_ok = d.get("acknowledged") is True or status in _VALID_ACK_STATUSES
    if not ack_ok:
        return False
    ack_succ = str(
        d.get("successor_cid")
        or d.get("new_cid")
        or d.get("new_conversation_id")
        or d.get("conversation_id")
        or ""
    ).strip()
    ack_from = str(
        d.get("from_cid") or d.get("old_cid") or d.get("previous_cid") or ""
    ).strip()
    if ack_succ != new_cid or ack_from != from_cid:
        return False
    if isinstance(handoff_data, dict):
        for key in ("generation", "handoff_id", "shift_id", "handoff_utc"):
            expected = str(handoff_data.get(key) or "").strip()
            if expected and str(d.get(key) or "").strip() != expected:
                return False
    return True


def _is_successor_ack_valid(
    from_cid: str,
    new_cid: str,
    hdir: pathlib.Path,
    handoff_data: dict[str, Any] | None,
    ack_fn: Callable[[str, str, pathlib.Path], bool | dict[str, Any]] | None,
) -> bool:
    if ack_fn is not None:
        try:
            ack_res = ack_fn(from_cid, new_cid, hdir)
        except Exception:
            return False
        if ack_res is True:
            return True
        if isinstance(ack_res, dict):
            return _is_ack_dict_valid(ack_res, from_cid, new_cid, handoff_data)
        return False
    ack_file = hdir / "SHIFT_HANDOFF_ACK.json"
    if ack_file.is_file():
        ack_data = _read_json_dict_quiet(ack_file)
        if isinstance(ack_data, dict) and _is_ack_dict_valid(ack_data, from_cid, new_cid, handoff_data):
            return True
    if isinstance(handoff_data, dict):
        for ack_key in ("successor_ack", "handoff_ack"):
            sub = handoff_data.get(ack_key)
            if isinstance(sub, dict) and _is_ack_dict_valid(sub, from_cid, new_cid, handoff_data):
                return True
        if handoff_data.get("acknowledged") is True:
            if _is_ack_dict_valid(handoff_data, from_cid, new_cid, handoff_data):
                return True
    return False


def rotate_conversation(
    from_cid: str,
    handoff_dir: str | pathlib.Path,
    trigger: str,
    *,
    new_cid: str = "",
    exclude_cids: Iterable[str] | None = None,
    archive: bool = True,
    recursive: bool = True,
    prefix: str = "[SHIFT-ENDED]",
    shifts_dir: str = "",
    repo_root: str = "",
    manifest_path: str = "",
    manifest: dict[str, Any] | None = None,
    registry_json: str = "",
    dry_run: bool = False,
    now_utc: str = "",
    launch_fn: Callable[[], str] | None = None,
    ack_fn: Callable[[str, str, pathlib.Path], bool | dict[str, Any]] | None = None,
    call_cs_fn: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    resolve_shifts_dir_fn: Callable[..., pathlib.Path | None] | None = None,
    atomic_write_json_fn: Callable[[pathlib.Path, Any], None] | None = None,
) -> dict[str, Any]:
    """Atomically rotate from `from_cid` with handoff artifacts and bottom-up retirement."""
    ts = now_utc or _utc_now_iso()
    cleaned_from = str(from_cid or "").strip()
    if not cleaned_from:
        raise ValueError("from_cid must be a non-empty string.")
    cleaned_trigger = str(trigger or "").strip()
    if cleaned_trigger not in VALID_ROTATE_TRIGGERS:
        raise ValueError(
            f"Invalid trigger {trigger!r}: expected one of {sorted(VALID_ROTATE_TRIGGERS)}."
        )
    hdir = pathlib.Path(handoff_dir)
    if not hdir.exists() or not hdir.is_dir():
        raise ValueError(f"handoff_dir does not exist or is not a directory: {hdir}")

    handoff_json_path = hdir / "SHIFT_HANDOFF.json"
    handoff_md_path = hdir / "SHIFT_HANDOFF.md"
    handoff_json_found = handoff_json_path.is_file()
    handoff_data = _read_json_dict_quiet(handoff_json_path) if handoff_json_found else None
    handoff_json_valid = isinstance(handoff_data, dict) and len(handoff_data) > 0
    handoff_md_found = handoff_md_path.is_file()
    md_text = ""
    if handoff_md_found:
        try:
            md_text = handoff_md_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            md_text = ""
    handoff_md_valid = bool(md_text.strip())

    cleaned_new = str(new_cid or "").strip()
    if isinstance(handoff_data, dict) and not cleaned_new:
        for key in ("new_conversation_id", "new_cid", "successor_cid"):
            cand = str(handoff_data.get(key) or "").strip()
            if cand:
                cleaned_new = cand
                break
    if cleaned_new and cleaned_new == cleaned_from:
        raise ValueError("new_cid must be distinct from from_cid (self-successorship is not allowed).")

    explicit_excludes = {
        str(x or "").strip() for x in (exclude_cids or ()) if str(x or "").strip()
    }
    protected_cids: set[str] = set(explicit_excludes)
    if cleaned_new:
        protected_cids.add(cleaned_new)

    def _collect_records(obj: Any, out: list[dict[str, Any]]) -> None:
        if isinstance(obj, dict):
            cid_val = str(obj.get("conversation_id") or obj.get("cid") or "").strip()
            if cid_val:
                out.append(obj)
            for list_key in ("entries", "children", "lanes", "conversations", "cards", "records"):
                sub = obj.get(list_key)
                if isinstance(sub, list):
                    for item in sub:
                        _collect_records(item, out)
                elif isinstance(sub, dict):
                    for item in sub.values():
                        _collect_records(item, out)
        elif isinstance(obj, list):
            for item in obj:
                _collect_records(item, out)

    candidate_records: list[dict[str, Any]] = []

    if registry_json:
        reg_path = pathlib.Path(registry_json)
        if reg_path.is_file():
            reg_data = _read_json_dict_quiet(reg_path)
            if reg_data is not None:
                _collect_records(reg_data, candidate_records)

    if isinstance(manifest, dict):
        _collect_records(manifest, candidate_records)
    elif manifest_path:
        man_path = pathlib.Path(manifest_path)
        if man_path.is_file():
            man_data = _read_json_dict_quiet(man_path)
            if man_data is not None:
                _collect_records(man_data, candidate_records)

    resolved_sdir: pathlib.Path | None = None
    if shifts_dir:
        sdir_path = pathlib.Path(shifts_dir)
        if sdir_path.is_dir():
            resolved_sdir = sdir_path
    elif resolve_shifts_dir_fn is not None:
        try:
            resolved_sdir = resolve_shifts_dir_fn(manifest, shifts_dir=shifts_dir, repo_root=repo_root)
        except TypeError:
            try:
                ws = pathlib.Path(repo_root) if repo_root else None
                resolved_sdir = resolve_shifts_dir_fn(ws_root=ws, explicit_shifts_dir=shifts_dir or None)
            except Exception:
                resolved_sdir = None
        except Exception:
            resolved_sdir = None

    if resolved_sdir is not None and resolved_sdir.is_dir():
        try:
            for card_path in sorted(resolved_sdir.glob("*.json")):
                card_data = _read_json_dict_quiet(card_path)
                if isinstance(card_data, dict):
                    _collect_records(card_data, candidate_records)
        except OSError:
            pass

    for rec in candidate_records:
        rec_cid = str(rec.get("conversation_id") or rec.get("cid") or "").strip()
        if not rec_cid:
            continue
        if rec.get("adopted") is True or rec.get("surviving") is True:
            protected_cids.add(rec_cid)
            continue
        prev_parents = {
            str(rec.get(k) or "").strip()
            for k in ("adopted_by", "rebound_from", "previous_parent_cid")
            if str(rec.get(k) or "").strip()
        }
        if cleaned_from in prev_parents:
            cur_parents = {
                str(rec.get(k) or "").strip()
                for k in ("parent_conversation_id", "parent_cid", "adopted_by")
                if str(rec.get(k) or "").strip()
            }
            if any(p != cleaned_from for p in cur_parents):
                protected_cids.add(rec_cid)

    if cleaned_from not in explicit_excludes:
        protected_cids.discard(cleaned_from)

    if dry_run:
        successor_ack_valid = (
            _is_successor_ack_valid(cleaned_from, cleaned_new, hdir, handoff_data, ack_fn)
            if cleaned_new
            else False
        )
        return {
            "ok": True,
            "action": "rotate",
            "dry_run": True,
            "from_cid": cleaned_from,
            "new_cid": cleaned_new,
            "trigger": cleaned_trigger,
            "handoff_dir": str(hdir),
            "handoff_json_found": handoff_json_found,
            "handoff_json_valid": handoff_json_valid,
            "handoff_md_found": handoff_md_found,
            "handoff_md_valid": handoff_md_valid,
            "successor_ack_valid": successor_ack_valid,
            "protected_cids": sorted(protected_cids),
            "planned_archive": bool(archive),
            "planned_recursive": bool(recursive),
            "timestamp_utc": ts,
        }

    if not handoff_json_found or not handoff_json_valid:
        raise ValueError(f"Missing or invalid SHIFT_HANDOFF.json in {hdir}")
    if not handoff_md_found or not handoff_md_valid:
        raise ValueError(f"Missing or empty SHIFT_HANDOFF.md in {hdir}")

    if not cleaned_new and launch_fn is not None:
        cleaned_new = str(launch_fn() or "").strip()
        if cleaned_new:
            if cleaned_new == cleaned_from:
                raise ValueError("new_cid must be distinct from from_cid (self-successorship is not allowed).")
            protected_cids.add(cleaned_new)

    if not cleaned_new:
        raise ValueError("Missing successor conversation_id (new_cid) for rotation.")

    successor_ack_valid = _is_successor_ack_valid(
        cleaned_from, cleaned_new, hdir, handoff_data, ack_fn
    )
    if not successor_ack_valid:
        raise ValueError(
            f"Missing or mismatched successor ACK for {cleaned_new!r} (from {cleaned_from!r})."
        )

    retire_result = retire_conversation_tree(
        cleaned_from,
        archive=archive,
        recursive=recursive,
        prefix=prefix,
        shifts_dir=shifts_dir,
        repo_root=repo_root,
        manifest_path=manifest_path,
        manifest=manifest,
        now_utc=ts,
        exclude_cids=protected_cids,
        abort_root_on_descendant_error=True,
        call_cs_fn=call_cs_fn,
        resolve_shifts_dir_fn=resolve_shifts_dir_fn,
        atomic_write_json_fn=atomic_write_json_fn,
    )
    descendant_errors = list(retire_result.get("descendant_errors") or [])
    ok = len(descendant_errors) == 0
    result: dict[str, Any] = {
        "ok": ok,
        "action": "rotate",
        "dry_run": False,
        "from_cid": cleaned_from,
        "new_cid": cleaned_new,
        "trigger": cleaned_trigger,
        "handoff_dir": str(hdir),
        "handoff_json_found": handoff_json_found,
        "handoff_json_valid": handoff_json_valid,
        "handoff_md_found": handoff_md_found,
        "handoff_md_valid": handoff_md_valid,
        "successor_ack_valid": successor_ack_valid,
        "protected_cids": sorted(protected_cids),
        "retire_result": retire_result,
        "timestamp_utc": ts,
    }
    if descendant_errors:
        result["error"] = "descendant_retire_failed"
        result["descendant_errors"] = descendant_errors
    return result


def _default_validate_handoff_minimal(path: pathlib.Path, _kind: str) -> list[str]:
    data = _read_json_dict_quiet(path)
    if data is None:
        return [f"invalid_json:{path}"]
    required = ("schema_version", "shift_id", "role_level", "conversation_id", "handoff_utc", "trigger_level")
    return [f"missing_field:{k}" for k in required if not str(data.get(k) or "").strip()]


def _run_lifecycle_action(
    *,
    action: str,
    shift_id: str,
    role_level: str,
    conversation_id: str,
    parent_cid: str,
    trigger_level: str,
    trigger_reasons: list[str],
    intent: str,
    next_moves: list[str],
    manifest: str,
    repo_root_arg: str,
    ops_dir_arg: str,
    current_md_arg: str,
    handoff_out_arg: str,
    no_retire: bool,
    dry_run: bool,
    archive: bool = True,
    recursive: bool = True,
    new_conversation_id: str = "",
    shifts_dir_arg: str = "",
    artifact_dir: str = "",
    telemetry_overrides: dict[str, Any] | None = None,
    snapshot_fn: Callable[..., dict[str, Any]] | None = None,
    validate_packet_fn: Callable[[pathlib.Path, str], list[str]] | None = None,
    retire_fn: Callable[..., dict[str, Any]] | None = None,
    call_cs_fn: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    load_config_fn: Callable[[pathlib.Path], dict[str, Any]] | None = None,
    resolve_paths_fn: Callable[..., dict[str, Any]] | None = None,
    resolve_shift_budgets_fn: Callable[..., dict[str, Any]] | None = None,
    resolve_shifts_dir_fn: Callable[..., pathlib.Path | None] | None = None,
    atomic_write_json_fn: Callable[[pathlib.Path, Any], None] | None = None,
) -> int:
    safe_id = _sanitize_scope_segment(shift_id, label="shift_id")
    explicit_old_cid = str(conversation_id or "").strip()
    clean_new_cid = str(new_conversation_id or "").strip()
    if action == "rotate-shift" and explicit_old_cid and clean_new_cid and explicit_old_cid == clean_new_cid:
        raise ValueError(
            f"rotate-shift requires distinct conversation_id and new_conversation_id (got {explicit_old_cid!r})."
        )
    repo_root = pathlib.Path(repo_root_arg).resolve() if repo_root_arg else pathlib.Path.cwd().resolve()

    if load_config_fn is None or resolve_paths_fn is None or resolve_shift_budgets_fn is None:
        import config_loader  # type: ignore

        load_config_fn = load_config_fn or config_loader.load_config
        resolve_paths_fn = resolve_paths_fn or config_loader.resolve_paths
        resolve_shift_budgets_fn = resolve_shift_budgets_fn or config_loader.resolve_shift_budgets

    cfg = load_config_fn(repo_root)
    paths = resolve_paths_fn(repo_root, cfg=cfg)
    ops_dir = (
        pathlib.Path(ops_dir_arg).resolve()
        if str(ops_dir_arg or "").strip()
        else pathlib.Path(paths["ops_runtime_dir"]).resolve()
        if str(paths.get("ops_runtime_dir") or "").strip()
        else repo_root / ".ops"
    )
    if str(current_md_arg or "").strip():
        current_md_path = pathlib.Path(current_md_arg)
    else:
        raw_cur = str(paths.get("current_state_path") or ".ops/CURRENT.md").strip()
        cur_p = pathlib.Path(raw_cur)
        current_md_path = cur_p if cur_p.is_absolute() else (repo_root / cur_p)

    if str(handoff_out_arg or "").strip():
        ho_p = pathlib.Path(handoff_out_arg)
        if ho_p.suffix.lower() == ".json":
            handoff_json_path = ho_p
            handoff_md_path = ho_p.with_suffix(".md")
        else:
            handoff_json_path = ho_p / "SHIFT_HANDOFF.json"
            handoff_md_path = ho_p / "SHIFT_HANDOFF.md"
    else:
        handoff_json_path = ops_dir / "shifts" / safe_id / "SHIFT_HANDOFF.json"
        handoff_md_path = handoff_json_path.with_suffix(".md")

    gh_repo = str((cfg.get("github") or {}).get("repo") or cfg.get("github_repo") or "").strip()
    manifest_path = pathlib.Path(manifest).resolve() if str(manifest or "").strip() else None
    snap_fn = snapshot_fn or collect_live_shift_snapshot
    snapshot = snap_fn(
        repo_root=repo_root,
        ops_dir=ops_dir,
        gh_repo=gh_repo,
        manifest_path=manifest_path,
    )

    now_utc = snapshot["collected_utc"]
    effective_cid = str(conversation_id or os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or f"{safe_id}-local").strip()
    clean_reasons = [str(r).strip() for r in trigger_reasons if str(r).strip()]
    if not clean_reasons:
        clean_reasons = [f"{action}:{safe_id}"]
    clean_moves = [str(m).strip() for m in next_moves if str(m).strip()]
    default_moves = [
        f"Review git HEAD `{snapshot['git_head']}` and live status before editing.",
        "Inspect open PRs/issues and remaining unresolved tensions.",
        "Launch next wave or shift from this validated SHIFT_HANDOFF.json.",
    ]
    for dm in default_moves:
        if len(clean_moves) >= 3:
            break
        clean_moves.append(dm)

    done_children = [c for c in snapshot["children"] if c.get("done_ok") and c.get("conversation_id")]
    pending_children = [c for c in snapshot["children"] if not c.get("done_ok")]
    tensions = [
        f"child {c.get('slot') or c.get('conversation_id')} not DONE (state={c.get('done_state')})"
        for c in pending_children
    ]
    receipts = [
        f"git_head={snapshot['git_head']}",
        f"worktrees={len(snapshot['worktrees'])}",
        f"open_prs={len(snapshot['open_prs'])}",
        f"open_issues={len(snapshot['open_issues'])}",
        f"children_done={len(done_children)}/{len(snapshot['children'])}",
    ]

    handoff: dict[str, Any] = {
        "schema_version": "1.0",
        "shift_id": safe_id,
        "role_level": role_level,
        "conversation_id": effective_cid,
        "parent_conversation_id": str(parent_cid or "").strip(),
        "handoff_utc": now_utc,
        "trigger_level": trigger_level,
        "trigger_reasons": clean_reasons,
        "original_intent_verbatim": str(intent or f"{action} {safe_id}").strip(),
        "verified_receipts": receipts,
        "active_state": {
            "git_head": snapshot["git_head"],
            "git_status": snapshot["git_status"],
            "worktrees_count": len(snapshot["worktrees"]),
            "open_prs": [pr.get("number") for pr in snapshot["open_prs"] if isinstance(pr, dict)],
            "open_issues_count": len(snapshot["open_issues"]),
            "children_done": [c.get("slot") for c in done_children],
            "children_pending": [c.get("slot") for c in pending_children],
        },
        "rejected_paths": [],
        "unresolved_tensions": tensions,
        "first_three_moves": clean_moves,
    }

    tel_out: dict[str, Any] = {}
    children_tel_reported = 0
    if action == "close-wave":
        agg_tel, children_tel_reported = _aggregate_child_telemetry(
            snapshot["children"],
            artifact_dir=artifact_dir,
        )
        _merge_telemetry(tel_out, agg_tel, telemetry_overrides)
        if children_tel_reported > 0:
            handoff["active_state"]["telemetry_children_reported"] = children_tel_reported
    else:
        pcp_tel = load_pcp_telemetry(
            effective_cid,
            search_dirs=[handoff_json_path.parent],
            artifact_dir=artifact_dir,
        )
        _merge_telemetry(tel_out, pcp_tel)
        if "steps" not in tel_out and "steps" not in (telemetry_overrides or {}):
            for reason in clean_reasons:
                m = _STEPS_REASON_RE.search(reason)
                if m:
                    tel_out["steps"] = int(m.group(1))
                    break
        _merge_telemetry(tel_out, {}, telemetry_overrides)

    for k, v in tel_out.items():
        if v is not None:
            handoff[k] = v

    val_fn = validate_packet_fn or _default_validate_handoff_minimal
    if dry_run:
        with tempfile.TemporaryDirectory() as td:
            tmp_hf = pathlib.Path(td) / "SHIFT_HANDOFF.json"
            _atomic_write_json(tmp_hf, handoff)
            handoff_errors = val_fn(tmp_hf, "handoff")
    else:
        _atomic_write_json(handoff_json_path, handoff)
        _atomic_write_text(handoff_md_path, render_shift_handoff_md(handoff))
        handoff_errors = val_fn(handoff_json_path, "handoff")

    pinned_new: dict[str, Any] | None = None
    pin_error: dict[str, Any] | None = None
    severed_new_parent: dict[str, Any] | None = None
    exclude_for_retire: set[str] = {clean_new_cid} if (action == "rotate-shift" and clean_new_cid) else set()

    # Sever L0 successor's parent edge BEFORE retiring old_cid so it can never be caught in cascade.
    if action == "rotate-shift" and clean_new_cid and not dry_run:
        if _normalize_bus_level(role_level, default="") == "l0":
            desired_parent = "human"
            if explicit_old_cid:
                old_cards = _discover_card_paths_for_cid(
                    explicit_old_cid,
                    shifts_dir=shifts_dir_arg,
                    repo_root=str(repo_root),
                    manifest_path=str(manifest_path) if manifest_path else "",
                    resolve_shifts_dir_fn=resolve_shifts_dir_fn,
                )
                for _, old_card in old_cards:
                    old_parent = str(
                        old_card.get("parent_conversation_id")
                        or old_card.get("parent_cid")
                        or ""
                    ).strip()
                    if old_parent and old_parent != explicit_old_cid and old_parent != clean_new_cid:
                        desired_parent = old_parent
                        break
            new_cards = _discover_card_paths_for_cid(
                clean_new_cid,
                shifts_dir=shifts_dir_arg,
                repo_root=str(repo_root),
                manifest_path=str(manifest_path) if manifest_path else "",
                resolve_shifts_dir_fn=resolve_shifts_dir_fn,
            )
            write_json = atomic_write_json_fn or _atomic_write_json
            updated_new_paths: list[str] = []

            def _sever_new_card(latest: dict[str, Any]) -> bool:
                cur_parent = str(latest.get("parent_conversation_id") or "").strip()
                cur_parent_cid = str(latest.get("parent_cid") or "").strip()
                old_ref_parent = bool(explicit_old_cid) and cur_parent == explicit_old_cid
                old_ref_parent_cid = bool(explicit_old_cid) and cur_parent_cid == explicit_old_cid
                effective_parent = cur_parent or cur_parent_cid
                if effective_parent and effective_parent != explicit_old_cid and not old_ref_parent_cid:
                    return False
                has_parent_cid_key = "parent_cid" in latest
                changed = False
                if (not cur_parent) or old_ref_parent or old_ref_parent_cid:
                    if latest.get("parent_conversation_id") != desired_parent:
                        latest["parent_conversation_id"] = desired_parent
                        changed = True
                if has_parent_cid_key and latest.get("parent_cid") != desired_parent:
                    latest["parent_cid"] = desired_parent
                    changed = True
                if not changed:
                    return False
                latest["updated_utc"] = now_utc
                return True

            for cp, _new_card in new_cards:
                if _update_card_locked(
                    cp,
                    expected_cid=clean_new_cid,
                    mutate_fn=_sever_new_card,
                    write_json_fn=write_json,
                ):
                    updated_new_paths.append(str(cp))
            if updated_new_paths:
                severed_new_parent = {
                    "conversation_id": clean_new_cid,
                    "parent_conversation_id": desired_parent,
                    "cards_updated": updated_new_paths,
                }

    retired: list[dict[str, Any]] = []
    retired_cids: set[str] = set()
    would_retire: list[str] = []
    retire_errors: list[dict[str, Any]] = []

    def _retire_one(target_cid: str) -> dict[str, Any]:
        if retire_fn is not None:
            try:
                sig = inspect.signature(retire_fn)
                accepts_recursive = "recursive" in sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                )
                accepts_exclude = "exclude_cids" in sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                )
            except (TypeError, ValueError):
                accepts_recursive = False
                accepts_exclude = False
            kwargs: dict[str, Any] = {"archive": archive}
            if accepts_recursive:
                kwargs["recursive"] = recursive
            if accepts_exclude and exclude_for_retire:
                kwargs["exclude_cids"] = exclude_for_retire
            return retire_fn(target_cid, **kwargs)
        if recursive:
            return retire_conversation_tree(
                target_cid,
                archive=archive,
                recursive=True,
                shifts_dir=shifts_dir_arg,
                repo_root=str(repo_root),
                manifest_path=str(manifest_path) if manifest_path else "",
                now_utc=now_utc,
                exclude_cids=exclude_for_retire or None,
                call_cs_fn=call_cs_fn,
                resolve_shifts_dir_fn=resolve_shifts_dir_fn,
                atomic_write_json_fn=atomic_write_json_fn,
            )
        return _retire_conversation_quiet(target_cid, archive=archive, call_cs_fn=call_cs_fn)

    for c in done_children:
        cid = str(c["conversation_id"])
        if cid in exclude_for_retire:
            continue
        if dry_run or no_retire:
            would_retire.append(cid)
            continue
        try:
            retired.append(_retire_one(cid))
            retired_cids.add(cid)
        except Exception as exc:
            retire_errors.append({"conversation_id": cid, "error": str(exc)})

    if (
        action == "rotate-shift"
        and explicit_old_cid
        and not explicit_old_cid.endswith("-local")
        and explicit_old_cid not in retired_cids
    ):
        if dry_run or no_retire:
            if explicit_old_cid not in would_retire:
                would_retire.append(explicit_old_cid)
        else:
            try:
                retired.append(_retire_one(explicit_old_cid))
                retired_cids.add(explicit_old_cid)
            except Exception as exc:
                retire_errors.append({"conversation_id": explicit_old_cid, "error": str(exc)})

    if action == "rotate-shift" and clean_new_cid and not dry_run:
        should_pin = _should_auto_pin_level(role_level)
        if call_cs_fn is not None:
            try:
                _apply_conversation_pin(
                    clean_new_cid,
                    pinned=should_pin,
                    archived=False,
                    call_cs_fn=call_cs_fn,
                )
                pinned_new = {"conversation_id": clean_new_cid, "pinned": should_pin}
            except Exception as exc:
                pin_error = {"conversation_id": clean_new_cid, "error": str(exc)}

    current_md_info: dict[str, Any] = {"path": str(current_md_path), "updated": False}
    if not dry_run:
        max_chars = int(resolve_shift_budgets_fn(repo_root, cfg=cfg).get("max_current_chars", 4096))
        summary_lines = [
            "# Live Ops Board (`.ops/CURRENT.md`)",
            "",
            f"- **Last Action:** `{action}` (`{safe_id}`)",
            f"- **Updated UTC:** `{now_utc}`",
            f"- **Main HEAD:** `{snapshot['git_head']}`",
            f"- **Worktrees:** `{len(snapshot['worktrees'])}`",
            f"- **Open PRs:** `{len(snapshot['open_prs'])}` | **Open Issues:** `{len(snapshot['open_issues'])}`",
            f"- **Children DONE:** `{len(done_children)}/{len(snapshot['children'])}` | **Retired:** `{len(retired)}`",
            f"- **Handoff JSON:** `{handoff_json_path}`",
            f"- **Handoff MD:** `{handoff_md_path}`",
            "",
            "## First Three Moves",
            *[f"{i}. {m}" for i, m in enumerate(clean_moves[:3], start=1)],
        ]
        meta = update_current_md(current_md_path, summary_lines=summary_lines, max_chars=max_chars)
        current_md_info = {**meta, "updated": True}

    receipt = {
        "action": action,
        "shift_id": safe_id,
        "dry_run": bool(dry_run),
        "no_retire": bool(no_retire),
        "handoff_valid": len(handoff_errors) == 0,
        "handoff_errors": handoff_errors,
        "handoff_json": str(handoff_json_path),
        "handoff_md": str(handoff_md_path),
        "current_md": current_md_info,
        "retired": retired,
        "would_retire": would_retire,
        "retire_errors": retire_errors,
        "telemetry": tel_out,
        "snapshot": snapshot,
    }
    if pinned_new is not None:
        receipt["pinned_new"] = pinned_new
    if pin_error is not None:
        receipt["pin_error"] = pin_error
    if severed_new_parent is not None:
        receipt["severed_new_parent"] = severed_new_parent
    if action == "close-wave":
        receipt["worktree_gc_dry_run"] = _run_closeout_worktree_gc_dry_run(repo_root)
    print(json.dumps(receipt, indent=2), flush=True)
    return 0 if (receipt["handoff_valid"] and not retire_errors) else 1


def _run_closeout_worktree_gc_dry_run(repo_root: str | pathlib.Path | None) -> dict[str, Any]:
    """Run a non-destructive `worktree_ops.gc_worktrees(..., dry_run=True)` closeout hook."""
    if os.environ.get("FRACTALPUS_DISABLE_AUTO_WT_GC", "").strip() == "1":
        return {"skipped": True, "reason": "FRACTALPUS_DISABLE_AUTO_WT_GC=1", "dry_run": True}
    try:
        try:
            from fractalpus.worktree_ops import gc_worktrees
        except ImportError:
            gc_worktrees = _load_fractalpus_module("worktree_ops").gc_worktrees
        raw = gc_worktrees(repo_root=repo_root, dry_run=True, apply=False)
        if not isinstance(raw, Mapping):
            return {
                "ok": False,
                "dry_run": True,
                "error": f"unexpected_return_type:{type(raw).__name__}",
            }
        out: dict[str, Any] = {
            "ok": bool(raw.get("ok", True)),
            "dry_run": True,
            "would_remove_count": int(
                raw.get("candidate_count", len(raw.get("candidates", []) or []))
            ),
            "kept_count": int(
                raw.get("skipped_count", len(raw.get("skipped", []) or []))
            ),
        }
        for key in ("scanned_count", "removed_count", "kill_switch_active", "summary", "exit_code"):
            if key in raw:
                out[key] = raw[key]
        return out
    except Exception as exc:
        return {"ok": False, "dry_run": True, "error": f"{type(exc).__name__}: {exc}"}


def cmd_close_wave(args: argparse.Namespace, **deps: Any) -> int:
    return _run_lifecycle_action(
        action="close-wave",
        shift_id=args.wave,
        role_level="L0",
        conversation_id="",
        parent_cid="",
        trigger_level="phase_boundary",
        trigger_reasons=[f"close-wave:{args.wave}"],
        intent=args.intent,
        next_moves=args.next_move,
        manifest=args.manifest,
        repo_root_arg=args.repo_root,
        ops_dir_arg=args.ops_dir,
        current_md_arg=args.current_md,
        handoff_out_arg=args.handoff_out,
        no_retire=bool(args.no_retire),
        dry_run=bool(args.dry_run),
        archive=bool(getattr(args, "archive", True)),
        recursive=bool(getattr(args, "recursive", True)),
        shifts_dir_arg=str(getattr(args, "shifts_dir", "") or ""),
        artifact_dir=str(getattr(args, "artifact_dir", "") or ""),
        telemetry_overrides=_extract_telemetry_overrides(args),
        **deps,
    )


def cmd_rotate_shift(
    args: argparse.Namespace,
    *,
    normalize_bus_level_fn: Callable[[str | None], str] | None = None,
    format_level_display_fn: Callable[[str], str] | None = None,
    **deps: Any,
) -> int:
    norm_fn = normalize_bus_level_fn or _normalize_bus_level
    fmt_fn = format_level_display_fn or _format_level_display
    norm_role_level = norm_fn(args.role_level)
    return _run_lifecycle_action(
        action="rotate-shift",
        shift_id=args.shift_id,
        role_level=fmt_fn(norm_role_level),
        conversation_id=args.conversation_id,
        parent_cid=args.parent_cid,
        trigger_level=args.trigger_level,
        trigger_reasons=args.trigger_reason,
        intent=args.intent,
        next_moves=args.next_move,
        manifest=args.manifest,
        repo_root_arg=args.repo_root,
        ops_dir_arg=args.ops_dir,
        current_md_arg=args.current_md,
        handoff_out_arg=args.handoff_out,
        no_retire=bool(args.no_retire),
        dry_run=bool(args.dry_run),
        archive=bool(getattr(args, "archive", True)),
        recursive=bool(getattr(args, "recursive", True)),
        new_conversation_id=str(getattr(args, "new_conversation_id", "") or ""),
        shifts_dir_arg=str(getattr(args, "shifts_dir", "") or ""),
        artifact_dir=str(getattr(args, "artifact_dir", "") or ""),
        telemetry_overrides=_extract_telemetry_overrides(args),
        **deps,
    )


# ---------------------------------------------------------------------------
# Extracted card-hygiene & rebind subsystem (zero org_bus imports)
# ---------------------------------------------------------------------------

_DEAD_CONV_STATES = frozenset({
    "",
    "MISSING",
    "NOT_FOUND",
    "ARCHIVED",
    "DELETED",
    "ERROR",
    "CLOSED",
    "STOPPED",
    "TERMINATED",
    "UNKNOWN",
})


def _resolve_shifts_dir_for_manifest(
    manifest: dict[str, Any],
    *,
    shifts_dir: str = "",
    repo_root: str = "",
    resolve_primary_repo_root_fn: Callable[[pathlib.Path], pathlib.Path | None] | None = None,
    resolve_shifts_dir_fn: Callable[[pathlib.Path | None], pathlib.Path | None] | None = None,
) -> pathlib.Path | None:
    manifest_d = _safe_dict(manifest)
    raw_shifts_dir = str(shifts_dir or manifest_d.get("shifts_dir") or "").strip()
    repo_root_hint = str(repo_root or manifest_d.get("repo_root") or "").strip()
    ws_hint = pathlib.Path(repo_root_hint) if repo_root_hint else None
    if raw_shifts_dir:
        return pathlib.Path(raw_shifts_dir).resolve()
    primary_root = (
        resolve_primary_repo_root_fn(ws_hint if ws_hint is not None else pathlib.Path.cwd())
        if resolve_primary_repo_root_fn is not None
        else None
    )
    effective_hint = primary_root if primary_root is not None else ws_hint
    try:
        import config_loader  # type: ignore

        paths_cfg = config_loader.resolve_paths(effective_hint)
        sdir_cfg = str(paths_cfg.get("shifts_dir") or "").strip()
        if sdir_cfg:
            return pathlib.Path(sdir_cfg).resolve()
        raw_ops = str(paths_cfg.get("ops_runtime_dir") or "").strip()
        if raw_ops:
            return (pathlib.Path(raw_ops) / "shifts").resolve()
    except Exception:
        pass
    if resolve_shifts_dir_fn is not None:
        return resolve_shifts_dir_fn(effective_hint)
    try:
        import pcp_engine  # type: ignore

        return pcp_engine.resolve_shifts_dir(effective_hint)
    except Exception:
        return None


def _resolve_all_shifts_dirs_for_manifest(
    manifest: dict[str, Any],
    *,
    shifts_dir: str = "",
    repo_root: str = "",
    resolve_shifts_dir_fn: Callable[..., pathlib.Path | None] | None = None,
) -> list[pathlib.Path]:
    """Return deduplicated shift directories: configured `shifts_dir` plus `<repo_root>/.ops/shifts`."""
    rshifts = resolve_shifts_dir_fn or _resolve_shifts_dir_for_manifest
    candidates: list[pathlib.Path] = []
    primary = rshifts(manifest, shifts_dir=shifts_dir, repo_root=repo_root)
    if primary is not None:
        candidates.append(primary)
    repo_root_hint = str(repo_root or _safe_dict(manifest).get("repo_root") or "").strip()
    if repo_root_hint:
        ws_shifts = pathlib.Path(repo_root_hint) / ".ops" / "shifts"
        try:
            candidates.append(ws_shifts.resolve())
        except OSError:
            candidates.append(ws_shifts)
    deduped: list[pathlib.Path] = []
    seen_keys: set[str] = set()
    for cand in candidates:
        key = _norm_dedup_path_key(cand)
        if key not in seen_keys:
            seen_keys.add(key)
            deduped.append(cand)
    return deduped


def _norm_dedup_path_key(path: pathlib.Path) -> str:
    if _bus_io_canonical_path_key is not None:
        return _bus_io_canonical_path_key(path)
    try:
        return os.path.normcase(str(path.resolve()))
    except OSError:
        return os.path.normcase(os.path.abspath(str(path)))


def _collect_deduped_card_paths(
    entry: dict[str, Any],
    cid: str,
    shifts_dir: pathlib.Path | None,
) -> list[tuple[pathlib.Path, bool]]:
    """Return deduplicated (resolved_path, explicit) candidate shift card paths for an entry."""
    raw_candidates: list[tuple[pathlib.Path, bool]] = []
    if _is_nonempty_str(entry.get("pcp_card_path")):
        raw_candidates.append((pathlib.Path(str(entry["pcp_card_path"])), True))
    if _is_nonempty_str(entry.get("output_dir")):
        raw_candidates.append((pathlib.Path(str(entry["output_dir"])) / "pcp_card.json", False))
    indices = entry.get("pcp_card_indices")
    if isinstance(indices, list):
        for idx_path in indices:
            if _is_nonempty_str(idx_path):
                raw_candidates.append((pathlib.Path(str(idx_path)), True))
    if shifts_dir is not None and cid:
        raw_candidates.append((shifts_dir / f"{cid}.json", False))

    deduped: list[tuple[pathlib.Path, bool]] = []
    seen_idx: dict[str, int] = {}
    for cand, explicit in raw_candidates:
        try:
            resolved = cand.resolve()
        except OSError:
            resolved = cand
        key = _norm_dedup_path_key(resolved)
        if key in seen_idx:
            if explicit and not deduped[seen_idx[key]][1]:
                deduped[seen_idx[key]] = (resolved, True)
            continue
        seen_idx[key] = len(deduped)
        deduped.append((resolved, explicit))
    return deduped


def _format_rebind_notice(
    *,
    slot: str,
    old_parent_cid: str,
    new_parent_cid: str,
    manifest_path: pathlib.Path | None,
) -> str:
    old_part = f"`{old_parent_cid}`" if old_parent_cid else "(unset)"
    slot_part = f" for slot `{slot}`" if slot else ""
    manifest_part = f"manifest: `{manifest_path}`" if manifest_path is not None else "auto-discovered"
    return (
        f"[L0 REBIND — DO NOT REPLY]\n"
        f"Your parent conversation{slot_part} has rotated from {old_part} to `{new_parent_cid}` "
        f"({manifest_part}).\n"
        f"Update your reply target to `{new_parent_cid}` for all future `send_message` handoffs and closeout reports. "
        f"Do NOT reply to this notice."
    )


def _notify_child_rebind(
    cid: str,
    old_parent_cid: str,
    new_parent_cid: str,
    slot: str,
    manifest_path: pathlib.Path | None,
    *,
    send_msg_fn: Callable[[str, str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if send_msg_fn is None:
        raise RuntimeError("send_msg_fn is required to notify child conversations.")
    text = _format_rebind_notice(
        slot=slot,
        old_parent_cid=old_parent_cid,
        new_parent_cid=new_parent_cid,
        manifest_path=manifest_path,
    )
    return send_msg_fn(cid, text)


def _build_manifest_entry_from_card(card: dict[str, Any], cid: str, card_path: pathlib.Path | None = None) -> dict[str, Any]:
    """Extract a clean manifest conversation entry from a shift card."""
    keep_keys = (
        "slot",
        "title",
        "conversation_id",
        "parent_conversation_id",
        "output_dir",
        "done_sentinel",
        "deliverable_path",
        "pcp_level",
        "pcp_role",
        "level",
        "role",
        "composable_role",
        "pcp_card_path",
        "pcp_card_indices",
        "requested_model",
        "effective_model_arg",
        "model",
        "status",
        "tags",
        "gh_epic",
        "gh_issue",
        "owned_globs",
        "archived",
        "retired_utc",
    )
    entry: dict[str, Any] = {}
    for k in keep_keys:
        if k in card and card[k] is not None:
            entry[k] = card[k]
    entry["conversation_id"] = cid
    if card_path is not None and not _is_nonempty_str(entry.get("pcp_card_path")):
        entry["pcp_card_path"] = str(card_path)
    return entry


def _is_l0_record(
    entry: dict[str, Any],
    card: dict[str, Any] | None = None,
    *,
    normalize_bus_level_fn: Callable[..., str] | None = None,
) -> bool:
    norm_fn = normalize_bus_level_fn or _normalize_bus_level
    for src in (entry, card or {}):
        if not isinstance(src, dict):
            continue
        for k in ("pcp_level", "level"):
            raw = str(src.get(k) or "").strip()
            if not raw:
                continue
            try:
                if norm_fn(raw, default="") == "l0":
                    return True
            except ValueError:
                pass
    return False


def _is_live_conv_state(state: str) -> bool:
    s = str(state or "").strip().upper()
    if s in _DEAD_CONV_STATES or s.startswith("ERR") or s.startswith("RUN_STATE_ERROR"):
        return False
    return True


def _discover_card_paths_for_cid(
    cid: str,
    *,
    shifts_dir: str = "",
    repo_root: str = "",
    manifest_path: str = "",
    resolve_shifts_dir_fn: Callable[..., pathlib.Path | None] | None = None,
) -> list[tuple[pathlib.Path, dict[str, Any]]]:
    """Discover existing shift card `(path, dict)` pairs matching `cid`."""
    clean_cid = str(cid or "").strip()
    if not clean_cid:
        return []
    rshifts = resolve_shifts_dir_fn or _resolve_shifts_dir_for_manifest
    manifest: dict[str, Any] = {}
    if str(manifest_path or "").strip():
        mp = pathlib.Path(str(manifest_path)).resolve()
        if mp.is_file():
            loaded = _read_json_dict_quiet(mp)
            if isinstance(loaded, dict):
                manifest = loaded

    all_shifts_dirs = _resolve_all_shifts_dirs_for_manifest(
        manifest,
        shifts_dir=shifts_dir,
        repo_root=repo_root,
        resolve_shifts_dir_fn=rshifts,
    )

    queue: list[pathlib.Path] = []
    seen_keys: set[str] = set()

    def _enqueue(raw_path: pathlib.Path | str) -> None:
        if isinstance(raw_path, str):
            if not raw_path.strip():
                return
            p = pathlib.Path(raw_path)
        else:
            p = raw_path
        try:
            resolved = p.resolve()
        except OSError:
            resolved = p
        key = _norm_dedup_path_key(resolved)
        if key not in seen_keys:
            seen_keys.add(key)
            queue.append(resolved)

    def _enqueue_derived_from_record(rec: dict[str, Any]) -> None:
        if _is_nonempty_str(rec.get("pcp_card_path")):
            _enqueue(str(rec["pcp_card_path"]))
        indices = rec.get("pcp_card_indices")
        if isinstance(indices, list):
            for idx_path in indices:
                if _is_nonempty_str(idx_path):
                    _enqueue(str(idx_path))
        if _is_nonempty_str(rec.get("output_dir")):
            _enqueue(pathlib.Path(str(rec["output_dir"])) / "pcp_card.json")
        if _is_nonempty_str(rec.get("done_sentinel")):
            _enqueue(pathlib.Path(str(rec["done_sentinel"])).parent / "pcp_card.json")
        if _is_nonempty_str(rec.get("deliverable_path")):
            _enqueue(pathlib.Path(str(rec["deliverable_path"])).parent / "pcp_card.json")

    for sdir in all_shifts_dirs:
        if sdir is not None and sdir.is_dir():
            _enqueue(sdir / f"{clean_cid}.json")
            try:
                card_files = sorted(sdir.glob("*.json")) + sorted(sdir.glob("*/pcp_card.json"))
            except OSError:
                card_files = []
            for cp in card_files:
                card = _read_json_dict_quiet(cp)
                if card is None:
                    continue
                if str(card.get("conversation_id") or "").strip() == clean_cid:
                    _enqueue(cp)

    for entry in _safe_list(manifest.get("conversations")):
        if not isinstance(entry, dict):
            continue
        if str(entry.get("conversation_id") or "").strip() != clean_cid:
            continue
        for sdir in (all_shifts_dirs or [None]):
            for cand, _ in _collect_deduped_card_paths(entry, clean_cid, sdir):
                _enqueue(cand)
        _enqueue_derived_from_record(entry)

    found: list[tuple[pathlib.Path, dict[str, Any]]] = []
    idx = 0
    while idx < len(queue):
        cp = queue[idx]
        idx += 1
        if not cp.is_file():
            continue
        card = _read_json_dict_quiet(cp)
        if card is None:
            continue
        card_cid = str(card.get("conversation_id") or "").strip()
        if card_cid and card_cid != clean_cid:
            continue
        _enqueue_derived_from_record(card)
        found.append((cp, card))

    return found


def _stamp_retired_shift_cards(
    cid: str,
    *,
    archived: bool,
    shifts_dir: str = "",
    repo_root: str = "",
    manifest_path: str = "",
    now_utc: str = "",
    retired_by: str = "",
    retire_reason: str = "",
    status: str = "retired",
    drain_custodian_cid: str = "",
    resolve_shifts_dir_fn: Callable[..., pathlib.Path | None] | None = None,
    atomic_write_json_fn: Callable[[pathlib.Path, Any], None] | None = None,
) -> list[str]:
    """Locate and atomically stamp all shift cards associated with `cid` as retired or draining."""
    clean_cid = str(cid or "").strip()
    if not clean_cid:
        return []
    ts = now_utc or _utc_now_iso()
    write_json = atomic_write_json_fn or _atomic_write_json
    card_pairs = _discover_card_paths_for_cid(
        clean_cid,
        shifts_dir=shifts_dir,
        repo_root=repo_root,
        manifest_path=manifest_path,
        resolve_shifts_dir_fn=resolve_shifts_dir_fn,
    )
    updated_paths: list[str] = []
    for cp, card in card_pairs:
        with _card_file_lock(cp):
            latest_card = _read_json_dict_quiet(cp)
            base_card = latest_card if isinstance(latest_card, dict) else card
            updated_card = dict(base_card)
            if status == "draining":
                updated_card["status"] = "draining"
                updated_card["retired"] = False
                updated_card["active"] = True
                updated_card["draining_utc"] = ts
                if drain_custodian_cid:
                    updated_card["drain_custodian_cid"] = drain_custodian_cid
            else:
                updated_card["status"] = "retired"
                updated_card["retired"] = True
                updated_card["active"] = False
                updated_card["retired_utc"] = ts
                updated_card["archived"] = bool(archived) or bool(base_card.get("archived"))
            if retired_by:
                updated_card["retired_by"] = retired_by
            if retire_reason:
                updated_card["retire_reason"] = retire_reason
            updated_card["updated_utc"] = ts
            write_json(cp, updated_card)
        updated_paths.append(str(cp))
    return updated_paths


def prune_shift_cards(
    *,
    shifts_dir: str = "",
    repo_root: str = "",
    dry_run: bool = False,
    now_utc: str = "",
    resolve_shifts_dir_fn: Callable[..., pathlib.Path | None] | None = None,
    is_retired_card_fn: Callable[[dict[str, Any]], bool] | None = None,
    atomic_write_json_fn: Callable[[pathlib.Path, Any], None] | None = None,
) -> dict[str, Any]:
    """Backfill `retired: true` and `active: false` on already-archived or `[SHIFT-ENDED]` shift cards."""
    rshifts = resolve_shifts_dir_fn or _resolve_shifts_dir_for_manifest
    retired_fn = is_retired_card_fn or is_retired_entry
    write_json = atomic_write_json_fn or _atomic_write_json
    resolved_shifts_dir = rshifts({}, shifts_dir=shifts_dir, repo_root=repo_root)
    ts = now_utc or _utc_now_iso()
    pruned: list[str] = []
    scanned = 0
    if resolved_shifts_dir is not None and resolved_shifts_dir.is_dir():
        try:
            card_files = sorted(resolved_shifts_dir.glob("*.json"))
        except OSError:
            card_files = []
        for cp in card_files:
            card = _read_json_dict_quiet(cp)
            if card is None:
                continue
            scanned += 1
            should_retire = retired_fn(card)
            if not should_retire:
                continue
            already_stamped = (
                card.get("retired") is True
                and card.get("active") is False
                and str(card.get("status") or "").strip().lower() == "retired"
            )
            if already_stamped:
                continue
            if not dry_run:
                updated = dict(card)
                updated["retired"] = True
                updated["active"] = False
                updated["status"] = "retired"
                if not _is_nonempty_str(updated.get("retired_utc")):
                    updated["retired_utc"] = ts
                updated["updated_utc"] = ts
                write_json(cp, updated)
            pruned.append(str(cp))
    return {
        "shifts_dir": str(resolved_shifts_dir) if resolved_shifts_dir is not None else "",
        "dry_run": bool(dry_run),
        "scanned": scanned,
        "pruned_count": len(pruned),
        "pruned": pruned,
    }


def cmd_prune_cards(args: argparse.Namespace, **deps: Any) -> int:
    report = prune_shift_cards(
        shifts_dir=str(getattr(args, "shifts_dir", "") or ""),
        repo_root=str(getattr(args, "repo_root", "") or ""),
        dry_run=bool(getattr(args, "dry_run", False)),
        **deps,
    )
    if bool(getattr(args, "summary", False)):
        print(format_supervisor_summary(report, command="prune-cards"), flush=True)
    else:
        print(json.dumps(report, indent=2), flush=True)
    return 0


def rebind_children(
    *,
    manifest_path: str | pathlib.Path = "",
    new_parent_cid: str = "",
    from_parent_cid: str = "",
    out_manifest_path: str | pathlib.Path = "",
    dry_run: bool = False,
    no_notify: bool = False,
    only_live: bool = False,
    exclude_cids: list[str] | set[str] | None = None,
    shifts_dir: str = "",
    repo_root: str = "",
    slot: str = "",
    resolve_shifts_dir_fn: Callable[..., pathlib.Path | None] | None = None,
    is_retired_card_fn: Callable[[dict[str, Any]], bool] | None = None,
    check_done_fn: Callable[..., tuple[bool, str]] | None = None,
    get_conv_state_fn: Callable[[str], str] | None = None,
    send_msg_fn: Callable[[str, str], dict[str, Any]] | None = None,
    normalize_bus_level_fn: Callable[..., str] | None = None,
    resolve_project_id_fn: Callable[..., str] | None = None,
    atomic_write_json_fn: Callable[[pathlib.Path, Any], None] | None = None,
) -> tuple[dict[str, Any], int]:
    """Atomically rebind active child conversations and shift cards to a new parent CID."""
    import sys

    rshifts = resolve_shifts_dir_fn or _resolve_shifts_dir_for_manifest
    retired_fn = is_retired_card_fn or is_retired_entry
    done_fn = check_done_fn or _default_check_done_minimal
    state_fn = get_conv_state_fn or (lambda _cid: "UNKNOWN")
    write_json = atomic_write_json_fn or _atomic_write_json
    _ = sys

    clean_new_parent = str(new_parent_cid or "").strip()
    if not clean_new_parent:
        return {"action": "rebind", "error": "--parent-cid (or --to-parent) must be a non-empty string."}, 2

    clean_from_parent = str(from_parent_cid or "").strip()
    raw_manifest = str(manifest_path or "").strip()
    if not raw_manifest and not clean_from_parent:
        return {"action": "rebind", "error": "Provide --manifest and/or --from-parent."}, 2

    mp: pathlib.Path | None = None
    manifest: dict[str, Any] = {"conversations": []}
    discovered_count = 0
    if raw_manifest:
        mp = pathlib.Path(raw_manifest).resolve()
        if not mp.is_file():
            return {"action": "rebind", "error": f"Manifest not found: {mp}"}, 2
        try:
            manifest = json.loads(mp.read_text(encoding="utf-8-sig"))
        except Exception as exc:
            return {"action": "rebind", "error": f"Failed to read manifest {mp}: {exc}"}, 2
        if not isinstance(manifest, dict) or not isinstance(manifest.get("conversations"), list):
            return {"action": "rebind", "error": f"Manifest must be a JSON object with a 'conversations' list: {mp}"}, 2

    all_shifts_dirs = _resolve_all_shifts_dirs_for_manifest(
        manifest,
        shifts_dir=shifts_dir,
        repo_root=repo_root,
        resolve_shifts_dir_fn=rshifts,
    )
    old_manifest_parent = str(manifest.get("parent_conversation_id") or "").strip()
    slot_filter = str(slot or "").strip()

    if mp is not None:
        all_entries = [e for e in manifest["conversations"] if isinstance(e, dict)]
        if clean_from_parent:
            all_entries = [
                e for e in all_entries
                if (str(e.get("parent_conversation_id") or "").strip() or old_manifest_parent) == clean_from_parent
            ]
        if slot_filter:
            targets = [e for e in all_entries if str(e.get("slot") or "").strip() == slot_filter]
            if not targets:
                return {"action": "rebind", "error": f"Slot {slot_filter!r} not found in manifest {mp}"}, 2
        else:
            targets = all_entries
        discovered_count = len(targets)
    else:
        targets = []
        seen_cids: set[str] = set()
        for sdir in all_shifts_dirs:
            if sdir is not None and sdir.is_dir():
                try:
                    card_paths = sorted(sdir.glob("*.json"))
                except OSError:
                    card_paths = []
                for cp in card_paths:
                    card = _read_json_dict_quiet(cp)
                    if card is None:
                        continue
                    if str(card.get("parent_conversation_id") or "").strip() != clean_from_parent:
                        continue
                    card_cid = str(card.get("conversation_id") or cp.stem).strip()
                    if not card_cid or card_cid in seen_cids:
                        continue
                    seen_cids.add(card_cid)
                    targets.append(_build_manifest_entry_from_card(card, card_cid, cp))
        if slot_filter:
            targets = [e for e in targets if str(e.get("slot") or "").strip() == slot_filter]
            if not targets:
                return {"action": "rebind", "error": f"Slot {slot_filter!r} not found under parent {clean_from_parent!r}"}, 2
        discovered_count = len(targets)

    if clean_from_parent:
        old_parent_summary = clean_from_parent
    elif slot_filter and len(targets) == 1:
        old_parent_summary = str(targets[0].get("parent_conversation_id") or old_manifest_parent).strip()
    else:
        old_parent_summary = old_manifest_parent

    raw_out_manifest = str(out_manifest_path or "").strip()
    out_mp: pathlib.Path | None = pathlib.Path(raw_out_manifest).resolve() if raw_out_manifest else None
    out_manifest_written = False

    now_utc = _utc_now_iso()
    rebound: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    unchanged: list[dict[str, Any]] = []
    surviving_entries: list[dict[str, Any]] = []
    would_notify: list[str] = []
    notify_errors: list[dict[str, Any]] = []
    warnings: list[str] = []

    manifest_dirty = False
    had_card_write_error = False
    pending_notifications: list[tuple[dict[str, Any], str, str, str]] = []
    excluded_set = {str(x).strip() for x in (exclude_cids or []) if str(x).strip()}

    for entry in targets:
        e_slot = str(entry.get("slot") or "").strip()
        cid = str(entry.get("conversation_id") or "").strip()
        if not cid:
            skipped.append({"slot": e_slot, "conversation_id": "", "reason": "unlaunched"})
            continue

        if cid == clean_new_parent:
            skipped.append({"slot": e_slot, "conversation_id": cid, "reason": "self_loop"})
            continue

        if cid in excluded_set:
            skipped.append({"slot": e_slot, "conversation_id": cid, "reason": "excluded"})
            continue

        if _is_l0_record(entry, normalize_bus_level_fn=normalize_bus_level_fn):
            skipped.append({"slot": e_slot, "conversation_id": cid, "reason": "l0_peer"})
            continue

        e_status = str(entry.get("status") or "").strip().lower()
        if e_status in TERMINAL_SHIFT_STATUSES or retired_fn(entry):
            skipped.append({"slot": e_slot, "conversation_id": cid, "reason": "inactive_status"})
            continue

        raw_dp = str(entry.get("done_sentinel") or "").strip()
        if not raw_dp and entry.get("output_dir"):
            raw_dp = str(pathlib.Path(str(entry["output_dir"])) / "DONE.json")
        if raw_dp:
            dp = pathlib.Path(raw_dp)
            if dp.is_file():
                done_ok, _ = done_fn(dp, expected_cid=cid, expected_slot=e_slot)
                if done_ok:
                    skipped.append({"slot": e_slot, "conversation_id": cid, "reason": "done_sentinel"})
                    continue

        card_candidates: list[tuple[pathlib.Path, bool]] = []
        seen_card_paths: set[pathlib.Path] = set()
        for sdir in (all_shifts_dirs or [None]):
            for cand, explicit in _collect_deduped_card_paths(entry, cid, sdir):
                if cand not in seen_card_paths:
                    seen_card_paths.add(cand)
                    card_candidates.append((cand, explicit))
        card_records: list[tuple[pathlib.Path, dict[str, Any]]] = []
        card_skip_reason = ""
        entry_warnings: list[str] = []
        for cp, explicit in card_candidates:
            if not cp.is_file():
                if explicit:
                    entry_warnings.append(f"Missing shift card for {e_slot or cid}: {cp}")
                continue
            card = _read_json_dict_quiet(cp)
            if card is None:
                entry_warnings.append(f"Unreadable or non-object shift card for {e_slot or cid}: {cp}")
                continue
            card_cid = str(card.get("conversation_id") or "").strip()
            if card_cid and card_cid != cid:
                entry_warnings.append(
                    f"Skipping shift card with mismatched conversation_id ({card_cid!r} != {cid!r}): {cp}"
                )
                continue
            if _is_l0_record({}, card, normalize_bus_level_fn=normalize_bus_level_fn):
                card_skip_reason = "l0_peer"
                break
            card_status = str(card.get("status") or "").strip().lower()
            if card_status in TERMINAL_SHIFT_STATUSES or retired_fn(card):
                card_skip_reason = "card_retired"
                break
            card_dp = str(card.get("done_sentinel") or "").strip()
            if card_dp and card_dp != raw_dp:
                cdp = pathlib.Path(card_dp)
                if cdp.is_file():
                    c_done_ok, _ = done_fn(cdp, expected_cid=cid, expected_slot=e_slot)
                    if c_done_ok:
                        card_skip_reason = "done_sentinel"
                        break
            card_records.append((cp, card))

        if card_skip_reason:
            skipped.append({"slot": e_slot, "conversation_id": cid, "reason": card_skip_reason})
            continue
        if only_live:
            live_state = state_fn(cid)
            if not _is_live_conv_state(live_state):
                skipped.append({"slot": e_slot, "conversation_id": cid, "reason": "not_live", "state": live_state})
                continue
        warnings.extend(entry_warnings)

        # Preserve linked card metadata on surviving entries for --out-manifest.
        surv_entry = dict(entry)
        for _, c_rec in card_records:
            for k in ("pcp_card_path", "pcp_card_indices", "output_dir", "done_sentinel", "deliverable_path", "requested_model", "effective_model_arg", "pcp_level", "pcp_role"):
                if k not in surv_entry and k in c_rec and c_rec[k] is not None:
                    surv_entry[k] = c_rec[k]

        entry_old_parent = str(entry.get("parent_conversation_id") or "").strip()
        entry_effective_old = entry_old_parent or old_manifest_parent or clean_from_parent
        entry_needs_update = entry_old_parent != clean_new_parent
        cards_to_update = [
            (cp, card)
            for cp, card in card_records
            if str(card.get("parent_conversation_id") or "").strip() != clean_new_parent
        ]

        if not entry_needs_update and not cards_to_update:
            unchanged.append({"slot": e_slot, "conversation_id": cid, "reason": "already_bound"})
            surviving_entries.append(surv_entry)
            continue

        if dry_run:
            rec = {
                "slot": e_slot,
                "conversation_id": cid,
                "cards_updated": [str(cp) for cp, _ in cards_to_update],
                "notified": False,
            }
            rebound.append(rec)
            surv_entry["parent_conversation_id"] = clean_new_parent
            surviving_entries.append(surv_entry)
            if not no_notify:
                would_notify.append(cid)
            continue

        if entry_needs_update:
            if entry_old_parent:
                entry["previous_parent_conversation_id"] = entry_old_parent
            elif entry_effective_old and entry_effective_old != clean_new_parent:
                entry["previous_parent_conversation_id"] = entry_effective_old
            entry["parent_conversation_id"] = clean_new_parent
            entry["rebind_utc"] = now_utc
            if mp is not None:
                manifest_dirty = True

        updated_cards: list[str] = []
        for cp, card in cards_to_update:
            updated_card = dict(card)
            card_old_parent = str(updated_card.get("parent_conversation_id") or "").strip()
            if card_old_parent:
                updated_card["previous_parent_conversation_id"] = card_old_parent
            updated_card["parent_conversation_id"] = clean_new_parent
            updated_card["rebind_utc"] = now_utc
            updated_card["updated_utc"] = now_utc
            try:
                write_json(cp, updated_card)
                updated_cards.append(str(cp))
            except Exception as exc:
                had_card_write_error = True
                warnings.append(f"Failed to update shift card {cp} for {e_slot or cid}: {exc}")

        surv_entry["parent_conversation_id"] = clean_new_parent
        surv_entry["rebind_utc"] = now_utc
        if entry_effective_old and entry_effective_old != clean_new_parent:
            surv_entry["previous_parent_conversation_id"] = entry_effective_old
        surviving_entries.append(surv_entry)

        rec = {
            "slot": e_slot,
            "conversation_id": cid,
            "cards_updated": updated_cards,
            "notified": False,
        }
        rebound.append(rec)
        if not no_notify:
            pending_notifications.append((rec, cid, entry_effective_old, e_slot))

    if not dry_run:
        if mp is not None:
            should_update_top = (
                not slot_filter
                and old_manifest_parent != clean_new_parent
                and (not clean_from_parent or old_manifest_parent == clean_from_parent)
            )
            if should_update_top:
                if old_manifest_parent:
                    manifest["previous_parent_conversation_id"] = old_manifest_parent
                manifest["parent_conversation_id"] = clean_new_parent
                manifest["rebind_utc"] = now_utc
                manifest_dirty = True
            if manifest_dirty:
                write_json(mp, manifest)

        if out_mp is not None:
            proj_id = str(manifest.get("project_id") or "").strip()
            if not proj_id:
                for se in surviving_entries:
                    cand_pid = str(se.get("project_id") or "").strip()
                    if cand_pid:
                        proj_id = cand_pid
                        break
            if not proj_id and resolve_project_id_fn is not None:
                try:
                    cwd_hint = pathlib.Path(repo_root) if str(repo_root or "").strip() else None
                    proj_id = resolve_project_id_fn(manifest=manifest, cwd=cwd_hint)
                except Exception:
                    proj_id = ""
            out_obj = {
                "project_id": proj_id,
                "parent_conversation_id": clean_new_parent,
                "rebind_utc": now_utc,
                "conversations": surviving_entries,
            }
            write_json(out_mp, out_obj)
            out_manifest_written = True

        notify_manifest = mp if mp is not None else out_mp
        for rec, cid, eff_old, e_slot in pending_notifications:
            try:
                _notify_child_rebind(
                    cid,
                    eff_old,
                    clean_new_parent,
                    e_slot,
                    notify_manifest,
                    send_msg_fn=send_msg_fn,
                )
                rec["notified"] = True
            except Exception as exc:
                notify_errors.append({
                    "slot": e_slot,
                    "conversation_id": cid,
                    "error": str(exc),
                })

    result = {
        "action": "rebind",
        "manifest": str(mp) if mp is not None else "",
        "old_parent_cid": old_parent_summary,
        "new_parent_cid": clean_new_parent,
        "out_manifest": str(out_mp) if out_mp is not None else "",
        "out_manifest_written": out_manifest_written,
        "discovered_count": discovered_count,
        "dry_run": bool(dry_run),
        "no_notify": bool(no_notify),
        "rebound": rebound,
        "skipped": skipped,
        "unchanged": unchanged,
        "would_notify": would_notify,
        "notify_errors": notify_errors,
        "warnings": warnings,
    }
    exit_code = 1 if (notify_errors or had_card_write_error) else 0
    return result, exit_code


def cmd_rebind(args: argparse.Namespace, **deps: Any) -> int:
    import sys

    to_parent = (
        str(getattr(args, "to_parent", "") or "").strip()
        or str(getattr(args, "parent_cid", "") or "").strip()
    )
    result, rc = rebind_children(
        manifest_path=str(getattr(args, "manifest", "") or ""),
        new_parent_cid=to_parent,
        from_parent_cid=str(getattr(args, "from_parent", "") or ""),
        out_manifest_path=str(getattr(args, "out_manifest", "") or ""),
        dry_run=bool(args.dry_run),
        no_notify=bool(args.no_notify),
        only_live=bool(getattr(args, "only_live", False)),
        exclude_cids=list(getattr(args, "exclude", None) or []),
        shifts_dir=str(getattr(args, "shifts_dir", "") or ""),
        repo_root=str(getattr(args, "repo_root", "") or ""),
        slot=str(getattr(args, "slot", "") or ""),
        **deps,
    )
    stream = sys.stderr if rc == 2 else sys.stdout
    if bool(getattr(args, "summary", False)):
        print(format_supervisor_summary(result, command="rebind"), file=stream, flush=True)
    else:
        print(json.dumps(result, indent=2), file=stream, flush=True)
    return rc
