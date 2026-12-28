"""Level 0 shared constants, helpers, and fractalpus imports for supervisor cells."""
from __future__ import annotations

import argparse
import contextlib
import fnmatch
import hashlib
import json
import math
import os
import pathlib
import random
import re
import subprocess
import tempfile
import threading
import time
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from fractalpus.bus_parallel import (
    parallel_map_rpc as parallel_map_rpc,
    parallel_retire_tree as parallel_retire_tree,
)
from fractalpus.bus_contract import (
    OrgPhysicsContract as OrgPhysicsContract,
    OrgRuntimeBounds as OrgRuntimeBounds,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from fractalpus.evolve_calibration import (
    CalibrationRecord as CalibrationRecord,
    CalibrationStore as CalibrationStore,
    OutcomeLabel as OutcomeLabel,
)
from fractalpus.pivot_controller import (
    PivotController as PivotController,
    PivotDecision as PivotDecision,
    PivotEvent as PivotEvent,
    PivotEventKind as PivotEventKind,
    PivotPlan as PivotPlan,
    PivotSeverity as PivotSeverity,
    PivotState as PivotState,
)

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


INACTIVE_ENTRY_STATUSES: frozenset[str] = frozenset({"completed", "retired", "closed", "failed"})


WAITING_PARENT_STATUSES: frozenset[str] = frozenset({
    "waiting_for_children",
    "waiting_on_active_child",
    "standing_by",
    "standby",
})


STANDBY_PARENT_ROLES: frozenset[str] = frozenset({
    "chief_of_staff",
    "cos",
})


def _import_config_loader() -> Any:
    """Import `fractalpus.config_loader`, falling back to top-level `config_loader`."""
    try:
        from fractalpus import config_loader  # type: ignore

        return config_loader
    except ImportError:
        import config_loader  # type: ignore

        return config_loader


def _resolve_path_against(raw_path: str, base_dir: pathlib.Path | None) -> pathlib.Path:
    """Resolve `raw_path`, anchoring relative paths to `base_dir` when provided."""
    p = pathlib.Path(raw_path)
    if not p.is_absolute() and base_dir is not None:
        p = base_dir / p
    return p.resolve()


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


_NONBLOCKING_EMIT_SEMAPHORE = threading.BoundedSemaphore(8)


def _emit_supervisor_decision_effect(
    *,
    module_name: str,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    effective: bool,
    before: object,
    after: object,
    receipt_id: str = "",
    ops_dir: Path | str | None = None,
    provenance: str = "live_execution",
    crash_count: int = 0,
    nonblocking: bool = False,
) -> None:
    """Fail-open emission of a DecisionContractV1/DecisionEffectV1 organ activation record."""
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = f"fractalpus.supervisor.{module_name}"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    decision_contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    decision_effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": provenance,
        "crash_count": max(0, int(crash_count)),
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }

    def _emit_once() -> None:
        try:
            record_organ_activation(
                organ_id,
                phase=f"supervisor:{action}",
                invoked=True,
                effective=bool(effective),
                provenance=provenance,
                decision_contract=decision_contract,
                decision_effect=decision_effect,
                detail={"action": action},
                ops_dir=eff_ops,
            )
        except Exception:
            return None

    if nonblocking:
        if not _NONBLOCKING_EMIT_SEMAPHORE.acquire(blocking=False):
            return None

        def _emit_nb() -> None:
            try:
                _emit_once()
            finally:
                _NONBLOCKING_EMIT_SEMAPHORE.release()

        thread = threading.Thread(
            target=_emit_nb,
            name=f"supervisor-telemetry-{module_name}-{action}",
            daemon=True,
        )
        thread.start()
        return None

    _emit_once()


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

    _emit_supervisor_decision_effect(
        module_name="common",
        action="classify_terminal_status",
        consumer_id="supervisor.terminal_status_consumer",
        activation_mechanism="fractalpus.supervisor.common:classify_terminal_status",
        effective=bool(is_terminal),
        before=raw or "empty",
        after=f"{terminal_status}:{outcome_kind}",
        receipt_id=f"status:{terminal_status or 'unknown'}",
    )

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
        _emit_supervisor_decision_effect(
            module_name="common",
            action="notify_and_maybe_retire_on_done",
            consumer_id="supervisor.done_notification_consumer",
            activation_mechanism="fractalpus.supervisor.common:notify_and_maybe_retire_on_done",
            effective=False,
            before=f"done:{cid}:{status or 'empty'}",
            after=f"notified={receipt['notified_parent']},retired={receipt['retired']},errors={len(receipt['errors'])}",
            receipt_id=f"done:{cid}",
        )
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
            _emit_supervisor_decision_effect(
                module_name="common",
                action="notify_and_maybe_retire_on_done",
                consumer_id="supervisor.done_notification_consumer",
                activation_mechanism="fractalpus.supervisor.common:notify_and_maybe_retire_on_done",
                effective=bool(receipt.get("notified_parent") or receipt.get("retired")),
                before=f"done:{cid}:{status or 'empty'}",
                after=f"notified={receipt['notified_parent']},retired={receipt['retired']},errors={len(receipt['errors'])}",
                receipt_id=f"done:{cid}",
                crash_count=1 if receipt["errors"] else 0,
            )
            return receipt
    receipt["active_children"] = live_children

    if not live_children and retire_fn is not None:
        try:
            retire_fn(cid, archive=True)
            receipt["retired"] = True
        except Exception as exc:
            receipt["errors"].append(f"retire_failed:{type(exc).__name__}:{exc}")
    _emit_supervisor_decision_effect(
        module_name="common",
        action="notify_and_maybe_retire_on_done",
        consumer_id="supervisor.done_notification_consumer",
        activation_mechanism="fractalpus.supervisor.common:notify_and_maybe_retire_on_done",
        effective=bool(receipt.get("notified_parent") or receipt.get("retired")),
        before=f"done:{cid}:{status or 'empty'}",
        after=f"notified={receipt['notified_parent']},retired={receipt['retired']},errors={len(receipt['errors'])}",
        receipt_id=f"done:{cid}",
        crash_count=1 if receipt["errors"] else 0,
    )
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


_RETRYABLE_WINDOWS_REPLACE_ERRORS = frozenset({5, 32})


def _is_retryable_windows_replace_error(exc: OSError) -> bool:
    winerror = getattr(exc, "winerror", None)
    if winerror is not None:
        return winerror in _RETRYABLE_WINDOWS_REPLACE_ERRORS
    return isinstance(exc, PermissionError)


def _atomic_write_text(
    path: pathlib.Path,
    content: str,
    *,
    max_attempts: int = 12,
    base_delay_s: float = 0.015,
    max_delay_s: float = 0.25,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    attempts = max(1, int(max_attempts))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
        for attempt in range(attempts):
            try:
                os.replace(tmp, str(path))
                break
            except OSError as exc:
                if not _is_retryable_windows_replace_error(exc) or attempt + 1 >= attempts:
                    raise
                delay = min(max_delay_s, base_delay_s * (2**attempt) * (0.5 + random.random()))
                time.sleep(delay)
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
            **windows_silent_subprocess_kwargs(),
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


def is_waiting_parent_entry(entry: dict[str, Any] | None, card: dict[str, Any] | None = None) -> bool:
    """Return True if a non-retired entry/card is an intentional waiting or standing-by parent."""
    if is_retired_entry(entry, card):
        return False
    for src in (entry, card):
        if not isinstance(src, dict):
            continue
        status = str(src.get("status") or "").strip().lower()
        if status in TERMINAL_SHIFT_STATUSES:
            return False
    for src in (entry, card):
        if not isinstance(src, dict):
            continue
        status = str(src.get("status") or "").strip().lower()
        if status in WAITING_PARENT_STATUSES:
            return True
        if bool(src.get("standing_by")):
            return True
        for role_key in ("role", "pcp_role", "composable_role"):
            role_val = str(src.get(role_key) or "").strip().lower()
            if role_val in STANDBY_PARENT_ROLES:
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
