"""Universal capability ledger emitter (pure stdlib, atomic, fail-open).

Emits Rev 49 canonical and SmartScript-compatible JSONL activation events for
every Fractalpus organ with zero external dependencies and sub-millisecond
typical overhead.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import functools
import inspect
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable, TypeVar
import uuid

from fractalpus.effective_work import (
    EFFECTIVENESS_STATES,
    EXECUTION_MODES,
    MAX_LEDGER_BYTES,
    anchor_ops_dir,
    evaluate_decision_effect_gates,
    is_plumbing_receipt,
    normalize_effectiveness_state,
    normalize_execution_mode,
    rotate_ledger_if_needed,
    should_coalesce_plumbing_row,
    should_suppress_plumbing_event,
)

LEDGER_FILENAME = "capability_ledger.jsonl"
SCHEMA_VERSION = "1.0"
VALID_EVENT_TYPES = ("available", "enabled", "invoked", "effective")
PROVENANCE_LIVE = "live_execution"
PROVENANCE_DRY_RUN = "dry_run"
PROVENANCE_SYNTHETIC = "synthetic_test"
VALID_PROVENANCES = (PROVENANCE_LIVE, PROVENANCE_DRY_RUN, PROVENANCE_SYNTHETIC)

_VALID_EVENT_TYPE_SET = frozenset(VALID_EVENT_TYPES)
_VALID_ACCEPTABLE_EVENT_TYPE_SET = _VALID_EVENT_TYPE_SET | frozenset(EFFECTIVENESS_STATES)
_EXECUTION_MODE_SET = frozenset(EXECUTION_MODES)
_VALID_PROVENANCE_SET = frozenset(VALID_PROVENANCES)
_DECISION_GATE_DETAIL_KEYS = frozenset(
    {
        "decision_contract",
        "decision_effect",
        "claimed_state",
        "decision_state",
        "operational_state",
        "decision_effect_state",
        "self_certified",
        "certified_by_producer",
        "producer_self_certified",
        "producer_only",
        "certified_by",
        "identified_consumer",
        "consumer_id",
        "consumer",
        "consumed_by",
        "behavioral_delta",
        "behavioral_delta_receipt",
        "downstream_receipt",
        "error_type",
        "crashed",
        "crash_count",
        "crashes",
    }
)
_APPEND_FLAGS = os.O_APPEND | os.O_CREAT | os.O_WRONLY | getattr(os, "O_BINARY", 0)
_WRITE_LOCK = threading.Lock()
_IS_WINDOWS = os.name == "nt"

if _IS_WINDOWS:
    import ctypes
    from ctypes import wintypes

    _GENERIC_READ = 0x80000000
    _GENERIC_WRITE = 0x40000000
    _FILE_APPEND_DATA = 0x0004
    _FILE_SHARE_ALL = 0x0001 | 0x0002 | 0x0004  # READ | WRITE | DELETE
    _OPEN_EXISTING = 3
    _OPEN_ALWAYS = 4
    _FILE_ATTRIBUTE_NORMAL = 0x80
    _INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
    _ERROR_FILE_NOT_FOUND = 2
    _ERROR_PATH_NOT_FOUND = 3
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _CreateFileW = _kernel32.CreateFileW
    _CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    _CreateFileW.restype = wintypes.HANDLE

    _WriteFile = _kernel32.WriteFile
    _WriteFile.argtypes = [
        wintypes.HANDLE,
        wintypes.LPCVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPVOID,
    ]
    _WriteFile.restype = wintypes.BOOL

    _CloseHandle = _kernel32.CloseHandle
    _CloseHandle.argtypes = [wintypes.HANDLE]
    _CloseHandle.restype = wintypes.BOOL

    class _Overlapped(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_size_t),
            ("InternalHigh", ctypes.c_size_t),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]

    # Blood std/sys/pal/win/fs/io.blood emulates flock on one sentinel byte
    # at 0x7FFF_FFFF_0000_0000. A lock at byte zero would never contend.
    _BLOOD_LOCK_OFFSET_HIGH = 0x7FFF_FFFF
    _LOCKFILE_FAIL_IMMEDIATELY = 0x01
    _LOCKFILE_EXCLUSIVE_LOCK = 0x02
    _ERROR_LOCK_VIOLATION = 33
    _LockFileEx = _kernel32.LockFileEx
    _LockFileEx.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
        wintypes.DWORD, ctypes.POINTER(_Overlapped),
    ]
    _LockFileEx.restype = wintypes.BOOL
    _UnlockFileEx = _kernel32.UnlockFileEx
    _UnlockFileEx.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
        ctypes.POINTER(_Overlapped),
    ]
    _UnlockFileEx.restype = wintypes.BOOL

    def _open_ledger_lock(lock_path: str) -> int:
        # LockFileEx needs only read access to the existing sidecar. Request
        # write access on creation, without opening it for writes on every event.
        handle = _win32_open_handle(lock_path, _GENERIC_READ, create_access=_GENERIC_READ | _GENERIC_WRITE)
        if handle is None:
            raise ctypes.WinError(ctypes.get_last_error())
        return handle

    _close_ledger_lock = _CloseHandle

    def _try_ledger_lock(handle: int) -> bool:
        ov = _Overlapped(OffsetHigh=_BLOOD_LOCK_OFFSET_HIGH)
        flags = _LOCKFILE_EXCLUSIVE_LOCK | _LOCKFILE_FAIL_IMMEDIATELY
        if _LockFileEx(handle, flags, 0, 1, 0, ctypes.byref(ov)):
            return True
        error = ctypes.get_last_error()
        if error != _ERROR_LOCK_VIOLATION:
            raise ctypes.WinError(error)
        return False

    def _unlock_ledger(handle: int) -> None:
        ov = _Overlapped(OffsetHigh=_BLOOD_LOCK_OFFSET_HIGH)
        if not _UnlockFileEx(handle, 0, 1, 0, ctypes.byref(ov)):
            raise ctypes.WinError(ctypes.get_last_error())

else:
    import fcntl

    _LOCK_FLAGS = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    _close_ledger_lock = os.close

    def _open_ledger_lock(lock_path: str) -> int:
        try:
            return os.open(lock_path, _LOCK_FLAGS, 0o644)
        except FileNotFoundError:
            os.makedirs(os.path.dirname(lock_path), exist_ok=True)
            return os.open(lock_path, _LOCK_FLAGS, 0o644)

    def _try_ledger_lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False

    def _unlock_ledger(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


def _ledger_lock_path(path_str: str) -> str:
    """Return ``path_str`` unchanged if it already ends with ``.lock`` (case-insensitive)."""
    if path_str.lower().endswith(".lock"):
        return path_str
    return path_str + ".lock"


@contextmanager
def _ledger_lock(path_str: str) -> Iterator[None]:
    """Share Blood's stable sidecar across ledger opens, writes and closes."""
    lock_path = _ledger_lock_path(path_str)
    handle = _open_ledger_lock(lock_path)
    try:
        deadline = time.monotonic() + 5.0
        delay = 0.001
        while not _try_ledger_lock(handle):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(lock_path)
            time.sleep(min(delay, remaining))
            delay = min(delay * 2, 0.064)
        try:
            yield
        finally:
            _unlock_ledger(handle)
    finally:
        _close_ledger_lock(handle)


def _win32_open_handle(path_str: str, access: int, *, create_access: int | None = None) -> int | None:
    # Avoid creation checks on the hot path. If the file disappeared during
    # rotation, OPEN_ALWAYS also handles a concurrent creator safely.
    for disposition in (_OPEN_EXISTING, _OPEN_ALWAYS):
        handle = _CreateFileW(
            path_str,
            access if disposition == _OPEN_EXISTING or create_access is None else create_access,
            _FILE_SHARE_ALL,
            None,
            disposition,
            _FILE_ATTRIBUTE_NORMAL,
            None,
        )
        if handle != _INVALID_HANDLE_VALUE:
            return handle
        error = ctypes.get_last_error()
        if disposition == _OPEN_ALWAYS or error not in (_ERROR_FILE_NOT_FOUND, _ERROR_PATH_NOT_FOUND):
            break
        if error == _ERROR_PATH_NOT_FOUND:
            parent = os.path.dirname(path_str)
            if parent:
                os.makedirs(parent, exist_ok=True)
    return None


def _win32_open_append_handle(path_str: str) -> int | None:
    return _win32_open_handle(path_str, _FILE_APPEND_DATA)


@dataclass
class Win32AppendOps:
    """Public seam for Win32 FILE_APPEND_DATA handle operations."""

    open_append: Callable[[str], int | None] | None
    write_file: Callable[..., Any] | None
    close_handle: Callable[[int], Any] | None


win32_ops = (
    Win32AppendOps(
        open_append=_win32_open_append_handle,
        write_file=_WriteFile,
        close_handle=_CloseHandle,
    )
    if _IS_WINDOWS
    else Win32AppendOps(open_append=None, write_file=None, close_handle=None)
)


def _win32_atomic_append(path_str: str, payload: bytes) -> bool:
    """Use one FILE_APPEND_DATA write. A short write may already have committed a prefix."""
    open_append = win32_ops.open_append
    write_file = win32_ops.write_file
    close_handle = win32_ops.close_handle
    if open_append is None or write_file is None or close_handle is None:
        return False
    handle = open_append(path_str)
    if handle is None:
        return False
    try:
        written = wintypes.DWORD()
        ok = write_file(handle, payload, len(payload), ctypes.byref(written), None)
        return bool(ok) and written.value == len(payload)
    finally:
        close_handle(handle)


_SECRET_KEY_RE = re.compile(
    r"token|secret|password|api[\s_-]*key|authorization|bearer|credential|cookie|private[\s_-]*key",
    re.IGNORECASE,
)
_SECRET_VALUE_RE = re.compile(
    r"ghp_|github_pat_|(?<![a-z0-9])sk-|AIza|AKIA|bearer\s+", re.IGNORECASE
)

_REDACTED = "[REDACTED]"
_F = TypeVar("_F", bound=Callable[..., Any])


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _redact_value(value: Any) -> Any:
    """Scrub the serialized representation, including bytes and other non-JSON types."""
    if isinstance(value, dict):
        return scrub_event(value)
    if isinstance(value, (list, tuple)):
        return [_redact_value(item) for item in value]
    if value is None or isinstance(value, (int, float)):
        return value
    text = str(value)
    return _REDACTED if _SECRET_VALUE_RE.search(text) else text


def scrub_event(event: dict[str, Any]) -> dict[str, Any]:
    """Apply the same redaction to new and historical ledger fields without mutating input."""
    clean: dict[str, Any] = {}
    for key, value in event.items():
        name = str(key)
        if _SECRET_VALUE_RE.search(name):
            clean[_REDACTED] = _REDACTED
        elif name == "tokens_saved_est" and (
            isinstance(value, (int, float)) or (isinstance(value, str) and value.isdecimal())
        ):
            clean[name] = value
        elif _SECRET_KEY_RE.search(name):
            clean[name] = _REDACTED
        else:
            clean[name] = _redact_value(value)
    return clean


def normalize_provenance(provenance: Any, *, strict: bool = False) -> str:
    """Enforce canonical string provenance: live_execution | dry_run | synthetic_test."""
    if isinstance(provenance, str):
        cand = provenance.strip()
        if cand in _VALID_PROVENANCE_SET:
            return cand
        if strict:
            raise ValueError(
                f"Invalid provenance {provenance!r}; expected one of {VALID_PROVENANCES}"
            )
        return PROVENANCE_SYNTHETIC
    if strict:
        raise ValueError(
            f"Invalid provenance {provenance!r}; canonical string required from {VALID_PROVENANCES}"
        )
    if isinstance(provenance, dict):
        if provenance.get("synthetic_test") or provenance.get("fixture"):
            return PROVENANCE_SYNTHETIC
        if provenance.get("dry_run"):
            return PROVENANCE_DRY_RUN
        src = provenance.get("source")
        if isinstance(src, str) and src.strip() in _VALID_PROVENANCE_SET:
            return src.strip()
    return PROVENANCE_SYNTHETIC


def _validate_execution_mode(execution_mode: str) -> str:
    if not isinstance(execution_mode, str):
        raise ValueError(
            f"Invalid execution_mode {execution_mode!r}; expected one of {EXECUTION_MODES}"
        )
    cand = execution_mode.strip().lower()
    if cand not in _EXECUTION_MODE_SET:
        raise ValueError(
            f"Invalid execution_mode {execution_mode!r}; expected one of {EXECUTION_MODES}"
        )
    return cand


def _should_apply_decision_gate(
    *,
    event_type: str,
    provenance: str,
    execution_mode: str,
    detail: dict[str, Any],
    decision_contract: dict[str, Any] | None,
    decision_effect: dict[str, Any] | None,
) -> bool:
    if decision_contract is not None or decision_effect is not None:
        return True
    if event_type in ("effective", "outcome_verified") and (
        provenance != PROVENANCE_LIVE or execution_mode != "live"
    ):
        return True
    if any(k in _DECISION_GATE_DETAIL_KEYS for k in detail):
        return True
    return any(detail.get(flag) for flag in ("dry_run", "fixture", "synthetic_test"))


def _build_record(
    *,
    organ_id: str,
    event_type: str,
    phase: str,
    latency_ms: float,
    tokens_saved_est: int,
    cost_usd_saved: float,
    detail: dict[str, Any] | None,
    execution_id: str,
    kind: str,
    ts_utc: str,
    provenance: str = PROVENANCE_LIVE,
    execution_mode: str | None = None,
    decision_contract: dict[str, Any] | None = None,
    decision_effect: dict[str, Any] | None = None,
) -> dict[str, Any]:
    canonical_prov = normalize_provenance(provenance, strict=True)
    explicit_mode = _validate_execution_mode(execution_mode) if execution_mode is not None else None
    if detail is None:
        clean_detail: dict[str, Any] = {}
    elif not isinstance(detail, dict):
        clean_detail = {"value": detail}
    else:
        clean_detail = dict(detail)

    resolved_mode = normalize_execution_mode(
        explicit_mode,
        provenance=canonical_prov,
        detail=clean_detail,
    )

    effective_event_type = event_type
    effective_tokens = int(tokens_saved_est)
    effective_cost = float(cost_usd_saved)
    if decision_contract is not None:
        clean_detail["decision_contract"] = dict(decision_contract)
    if decision_effect is not None:
        clean_detail["decision_effect"] = dict(decision_effect)

    probe_record: dict[str, Any] = {
        "organ_id": organ_id,
        "capability_id": organ_id,
        "event_type": event_type,
        "state": event_type,
        "provenance": canonical_prov,
        "execution_mode": resolved_mode,
        "invoked": event_type in ("invoked", "executed", "effective", "outcome_verified"),
        "enabled": event_type == "enabled",
        "detail": clean_detail,
    }
    plumbing = is_plumbing_receipt(probe_record)

    if _should_apply_decision_gate(
        event_type=event_type,
        provenance=canonical_prov,
        execution_mode=resolved_mode,
        detail=clean_detail,
        decision_contract=decision_contract,
        decision_effect=decision_effect,
    ):
        gate_res = evaluate_decision_effect_gates(
            probe_record,
            contract=decision_contract,
            effect=decision_effect,
        )
        clean_detail["decision_effect_state"] = gate_res["effective_state"]
        clean_detail["operational_credit"] = gate_res["operational_credit"]
        resolved_mode = gate_res["execution_mode"]
        if gate_res["gate_failures"]:
            clean_detail["gate_failures"] = gate_res["gate_failures"]
        if plumbing:
            clean_detail["plumbing"] = True
        if event_type in ("effective", "outcome_verified") and (
            gate_res["effective_state"] != "EFFECTIVE" or resolved_mode != "live" or plumbing
        ):
            effective_event_type = "invoked" if event_type == "effective" else "executed"
            effective_tokens = 0
            effective_cost = 0.0
            clean_detail["downgraded_from"] = event_type
            clean_detail["operational_credit"] = 0.0
        elif gate_res["downgraded"]:
            clean_detail["downgraded_from"] = gate_res["claimed_state"]
    elif event_type in ("effective", "outcome_verified"):
        if resolved_mode != "live" or plumbing:
            effective_event_type = "invoked" if event_type == "effective" else "executed"
            effective_tokens = 0
            effective_cost = 0.0
            clean_detail["decision_effect_state"] = "INVOKED"
            clean_detail["operational_credit"] = 0.0
            clean_detail["downgraded_from"] = event_type
            if plumbing:
                clean_detail["plumbing"] = True
        else:
            # Bare effective emissions without 4-gate contract/effect never earn operational credit.
            clean_detail["decision_effect_state"] = "INVOKED"
            clean_detail["operational_credit"] = 0.0
            clean_detail["unverified_effective"] = True

    if effective_event_type in ("effective", "outcome_verified"):
        if not clean_detail.get("outcome_label"):
            clean_detail["outcome_label"] = "SOUND"
        if not clean_detail.get("evidence"):
            eff_dict = decision_effect if isinstance(decision_effect, dict) else {}
            delta = eff_dict.get("behavioral_delta")
            receipt_id = (
                delta.get("receipt_id")
                if isinstance(delta, dict) and delta.get("receipt_id")
                else execution_id
            )
            evidence: dict[str, Any] = {
                "receipt_id": str(receipt_id),
                "organ_id": organ_id,
            }
            if eff_dict.get("effect_id"):
                evidence["decision_effect_id"] = str(eff_dict["effect_id"])
            clean_detail["evidence"] = evidence

    organ_id = _redact_value(organ_id)
    return {
        "schema_version": SCHEMA_VERSION,
        "event_id": uuid.uuid4().hex,
        "execution_id": _redact_value(execution_id),
        "capability_id": organ_id,
        "organ_id": organ_id,
        "organ": organ_id,
        "kind": _redact_value(kind),
        "event_type": effective_event_type,
        "effectiveness_state": normalize_effectiveness_state(effective_event_type),
        "stage": effective_event_type,
        "state": effective_event_type,
        "phase": _redact_value(phase),
        "ts_utc": ts_utc,
        "timestamp_utc": ts_utc,
        "provenance": canonical_prov,
        "execution_mode": resolved_mode,
        "latency_ms": float(latency_ms),
        "tokens_saved_est": effective_tokens,
        "cost_usd_saved": effective_cost,
        "detail": scrub_event(clean_detail),
    }


def _validate_event_type(event_type: str) -> None:
    if event_type not in _VALID_ACCEPTABLE_EVENT_TYPE_SET:
        raise ValueError(
            f"Invalid event_type {event_type!r}; expected one of {VALID_EVENT_TYPES + EFFECTIVENESS_STATES}"
        )


def resolve_ledger_path(
    ops_dir: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> Path:
    """Resolve the path to capability_ledger.jsonl anchored to outermost .ops or git root."""
    if ops_dir is not None:
        return anchor_ops_dir(ops_dir) / LEDGER_FILENAME
    if repo_root is not None:
        return anchor_ops_dir(Path(repo_root) / ".ops") / LEDGER_FILENAME
    env_ops_dir = os.environ.get("FRACTALPUS_OPS_DIR")
    if env_ops_dir:
        return anchor_ops_dir(env_ops_dir) / LEDGER_FILENAME
    return anchor_ops_dir(Path.cwd() / ".ops") / LEDGER_FILENAME


def _atomic_append_records(path: Path, records: list[dict[str, Any]]) -> bool:
    """Append one or more JSONL records in a single native write.

    Rotates to capability_ledger.prev.jsonl when size reaches MAX_LEDGER_BYTES (5 MiB).
    Always writes UTF-8 with LF-only (`\\n`) line endings (zero CRLF on Windows).
    Returns True on success, False on any IO/permission/OS error (fail-open).
    """
    try:
        payload = (
            "".join(
                json.dumps(record, separators=(",", ":")) + "\n"
                for record in records
            )
        ).encode("utf-8")
        path_str = os.fspath(path)
        with _WRITE_LOCK, _ledger_lock(path_str):
            rotate_ledger_if_needed(path, max_bytes=MAX_LEDGER_BYTES)
            if os.name == "nt":
                return _win32_atomic_append(path_str, payload)
            fd = os.open(path_str, _APPEND_FLAGS, 0o644)
            try:
                return os.write(fd, payload) == len(payload)
            finally:
                os.close(fd)
    except Exception:
        return False


def emit_organ_event(
    organ_id: str,
    event_type: str,
    *,
    phase: str = "runtime",
    latency_ms: float = 0.0,
    tokens_saved_est: int = 0,
    cost_usd_saved: float = 0.0,
    detail: dict[str, Any] | None = None,
    ops_dir: str | Path | None = None,
    execution_id: str | None = None,
    kind: str = "organ",
    provenance: str = PROVENANCE_LIVE,
    execution_mode: str | None = None,
    decision_contract: dict[str, Any] | None = None,
    decision_effect: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Emit a single capability ledger event for an organ.

    Raises ValueError if event_type is invalid, provenance is not a canonical
    string in VALID_PROVENANCES, or execution_mode is not in EXECUTION_MODES.
    Fail-open on IO/permission/OS errors: returns None without raising.
    """
    _validate_event_type(event_type)
    normalize_provenance(provenance, strict=True)
    if execution_mode is not None:
        _validate_execution_mode(execution_mode)
    return record_organ_activation(
        organ_id,
        event_type=event_type,
        phase=phase,
        latency_ms=latency_ms,
        tokens_saved_est=tokens_saved_est,
        cost_usd_saved=cost_usd_saved,
        detail=detail,
        ops_dir=ops_dir,
        execution_id=execution_id,
        kind=kind,
        provenance=provenance,
        execution_mode=execution_mode,
        decision_contract=decision_contract,
        decision_effect=decision_effect,
    )


def record_organ_activation(
    organ_id: str,
    *,
    phase: str = "runtime",
    event_type: str | None = None,
    invoked: bool = True,
    effective: bool = False,
    latency_ms: float = 0.0,
    tokens_saved_est: int = 0,
    cost_usd_saved: float = 0.0,
    detail: dict[str, Any] | None = None,
    ops_dir: str | Path | None = None,
    execution_id: str | None = None,
    kind: str = "organ",
    provenance: str = PROVENANCE_LIVE,
    execution_mode: str | None = None,
    decision_contract: dict[str, Any] | None = None,
    decision_effect: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Record organ activation state(s) atomically.

    If event_type is given, validates and emits that single event.
    Otherwise, when invoked=True and effective=True, emits both an ``invoked``
    and an ``effective`` record sharing the same execution_id in a single atomic
    write and returns the ``effective`` record (unless downgraded by 4-gate check).
    """
    normalize_provenance(provenance, strict=True)
    if execution_mode is not None:
        _validate_execution_mode(execution_mode)
    paired = event_type is None and invoked and effective
    if event_type is None:
        event_type = "effective" if effective else "invoked" if invoked else "available"
    else:
        _validate_event_type(event_type)

    try:
        path = resolve_ledger_path(ops_dir=ops_dir)
        is_envelope_redact_heartbeat = (
            str(organ_id or "").strip() == "fractalpus.comms.envelope"
            and "redact" in str(phase or "").strip().lower()
            and event_type in ("invoked", "executed")
        )
        if (
            is_envelope_redact_heartbeat
            or should_suppress_plumbing_event(
                phase,
                event_type,
                detail=detail,
                decision_effect=decision_effect,
            )
        ) and should_coalesce_plumbing_row(path, organ_id, phase):
            return None
        record = _build_record(
            organ_id=organ_id,
            event_type=event_type,
            phase=phase,
            latency_ms=latency_ms,
            tokens_saved_est=tokens_saved_est,
            cost_usd_saved=cost_usd_saved,
            detail=detail,
            execution_id=execution_id if execution_id is not None else uuid.uuid4().hex,
            kind=kind,
            ts_utc=_utc_now_iso(),
            provenance=provenance,
            execution_mode=execution_mode,
            decision_contract=decision_contract,
            decision_effect=decision_effect,
        )
        records = [record]
        if paired and record["event_type"] == "effective":
            inv_detail = dict(record.get("detail") or {})
            inv_detail["decision_effect_state"] = "INVOKED"
            inv_detail["operational_credit"] = 0.0
            inv_detail.pop("downgraded_from", None)
            inv_detail.pop("unverified_effective", None)
            if not (isinstance(detail, dict) and detail.get("outcome_label")):
                inv_detail.pop("outcome_label", None)
            if not (isinstance(detail, dict) and detail.get("evidence")):
                inv_detail.pop("evidence", None)
            invoked_record = dict(
                record,
                event_id=uuid.uuid4().hex,
                event_type="invoked",
                effectiveness_state="executed",
                stage="invoked",
                state="invoked",
                execution_mode=record["execution_mode"],
                latency_ms=0.0,
                tokens_saved_est=0,
                cost_usd_saved=0.0,
                detail=inv_detail,
            )
            records.insert(0, invoked_record)
        return record if _atomic_append_records(path, records) else None
    except OSError:
        return None


def emit_decision_effect(
    organ_id: str,
    *,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    phase: str = "runtime",
    effective: bool = True,
    crashed: bool = False,
    provenance: str = PROVENANCE_LIVE,
    execution_mode: str | None = None,
    latency_ms: float = 0.0,
    tokens_saved_est: int = 0,
    cost_usd_saved: float = 0.0,
    ops_dir: str | Path | None = None,
    repo_root: str | Path | None = None,
    execution_id: str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Emit a 4-gate DecisionContractV1 + DecisionEffectV1 activation record.

    Raises ValueError if ``provenance`` is not a canonical provenance string
    or ``execution_mode`` is invalid.
    Fail-open on IO/OS errors: returns None without raising.
    """
    canonical_prov = normalize_provenance(provenance, strict=True)
    if execution_mode is not None:
        _validate_execution_mode(execution_mode)
    changed = bool(effective and not crashed)
    decision_contract: dict[str, Any] = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    decision_effect: dict[str, Any] = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if changed else "INVOKED",
        "provenance": canonical_prov,
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": changed,
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    if ops_dir is not None:
        eff_ops: Path | None = Path(ops_dir)
    elif repo_root is not None:
        eff_ops = Path(repo_root) / ".ops"
    else:
        eff_ops = None
    try:
        return record_organ_activation(
            organ_id,
            phase=phase,
            invoked=True,
            effective=changed,
            latency_ms=latency_ms,
            tokens_saved_est=tokens_saved_est,
            cost_usd_saved=cost_usd_saved,
            detail=detail,
            ops_dir=eff_ops,
            execution_id=execution_id,
            provenance=canonical_prov,
            execution_mode=execution_mode,
            decision_contract=decision_contract,
            decision_effect=decision_effect,
        )
    except OSError:
        return None


class OrganInstrumentationSpan:
    """Dual decorator and sync/async context manager for organ instrumentation."""

    def __init__(
        self,
        organ_id: str,
        *,
        phase: str = "runtime",
        ops_dir: str | Path | None = None,
        effective_predicate: Callable[[Any], bool] | None = None,
        tokens_saved_est: int = 0,
        cost_usd_saved: float = 0.0,
        detail: dict[str, Any] | None = None,
        provenance: str = PROVENANCE_LIVE,
        execution_mode: str | None = None,
        decision_contract: dict[str, Any] | None = None,
        decision_effect: dict[str, Any] | None = None,
    ) -> None:
        self.organ_id = organ_id
        self.phase = phase
        self.ops_dir = ops_dir
        self.effective_predicate = effective_predicate
        self.tokens_saved_est = tokens_saved_est
        self.cost_usd_saved = cost_usd_saved
        self.provenance = normalize_provenance(provenance, strict=True)
        self.execution_mode: str | None = (
            _validate_execution_mode(execution_mode) if execution_mode is not None else None
        )
        self.detail: dict[str, Any] = dict(detail) if detail else {}
        self.decision_contract: dict[str, Any] | None = (
            dict(decision_contract) if decision_contract is not None else None
        )
        self.decision_effect: dict[str, Any] | None = (
            dict(decision_effect) if decision_effect is not None else None
        )
        self.effective = False
        self.execution_id = uuid.uuid4().hex
        self._start_ns = 0.0

    def mark_effective(
        self,
        *,
        tokens_saved_est: int | None = None,
        cost_usd_saved: float | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        """Mark the current span as effective and optionally attach savings/detail."""
        self.effective = True
        if tokens_saved_est is not None:
            self.tokens_saved_est = tokens_saved_est
        if cost_usd_saved is not None:
            self.cost_usd_saved = cost_usd_saved
        if detail:
            self.detail.update(detail)

    def _safe_record(
        self,
        *,
        effective: bool,
        latency_ms: float,
        detail: dict[str, Any],
        execution_id: str | None = None,
    ) -> None:
        try:
            record_organ_activation(
                self.organ_id,
                phase=self.phase,
                invoked=True,
                effective=effective,
                latency_ms=latency_ms,
                tokens_saved_est=self.tokens_saved_est if effective else 0,
                cost_usd_saved=self.cost_usd_saved if effective else 0.0,
                detail=detail,
                ops_dir=self.ops_dir,
                execution_id=execution_id or self.execution_id,
                provenance=self.provenance,
                execution_mode=self.execution_mode,
                decision_contract=self.decision_contract,
                decision_effect=self.decision_effect,
            )
        except Exception:
            # Fail-open: never break runtime callers during instrumentation teardown.
            return

    def __enter__(self) -> OrganInstrumentationSpan:
        self.effective = False
        self.execution_id = uuid.uuid4().hex
        self._start_ns = time.perf_counter()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        latency_ms = (time.perf_counter() - self._start_ns) * 1000.0
        merged_detail = dict(self.detail)
        if exc_type is not None:
            merged_detail["error_type"] = getattr(exc_type, "__name__", str(exc_type))
            self._safe_record(
                effective=False,
                latency_ms=latency_ms,
                detail=merged_detail,
            )
        else:
            self._safe_record(
                effective=self.effective,
                latency_ms=latency_ms,
                detail=merged_detail,
            )
        return False

    async def __aenter__(self) -> OrganInstrumentationSpan:
        return self.__enter__()

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        return self.__exit__(exc_type, exc, tb)

    def _evaluate_predicate(self, result: Any) -> bool:
        if self.effective_predicate is None:
            return True
        try:
            return bool(self.effective_predicate(result))
        except Exception:
            return False

    def __call__(self, fn: _F) -> _F:
        if inspect.iscoroutinefunction(fn):

            @functools.wraps(fn)
            async def _async_wrapper(*args: Any, **kwargs: Any) -> Any:
                start = time.perf_counter()
                exec_id = uuid.uuid4().hex
                try:
                    result = await fn(*args, **kwargs)
                except BaseException as exc:
                    latency_ms = (time.perf_counter() - start) * 1000.0
                    merged = dict(self.detail)
                    merged["error_type"] = type(exc).__name__
                    self._safe_record(
                        effective=False,
                        latency_ms=latency_ms,
                        detail=merged,
                        execution_id=exec_id,
                    )
                    raise
                latency_ms = (time.perf_counter() - start) * 1000.0
                effective = self._evaluate_predicate(result)
                self._safe_record(
                    effective=effective,
                    latency_ms=latency_ms,
                    detail=dict(self.detail),
                    execution_id=exec_id,
                )
                return result

            return _async_wrapper  # type: ignore[return-value]

        @functools.wraps(fn)
        def _sync_wrapper(*args: Any, **kwargs: Any) -> Any:
            start = time.perf_counter()
            exec_id = uuid.uuid4().hex
            try:
                result = fn(*args, **kwargs)
            except BaseException as exc:
                latency_ms = (time.perf_counter() - start) * 1000.0
                merged = dict(self.detail)
                merged["error_type"] = type(exc).__name__
                self._safe_record(
                    effective=False,
                    latency_ms=latency_ms,
                    detail=merged,
                    execution_id=exec_id,
                )
                raise
            latency_ms = (time.perf_counter() - start) * 1000.0
            effective = self._evaluate_predicate(result)
            self._safe_record(
                effective=effective,
                latency_ms=latency_ms,
                detail=dict(self.detail),
                execution_id=exec_id,
            )
            return result

        return _sync_wrapper  # type: ignore[return-value]


def instrument_organ(
    organ_id: str,
    *,
    phase: str = "runtime",
    ops_dir: str | Path | None = None,
    effective_predicate: Callable[[Any], bool] | None = None,
    tokens_saved_est: int = 0,
    cost_usd_saved: float = 0.0,
    detail: dict[str, Any] | None = None,
    provenance: str = PROVENANCE_LIVE,
    execution_mode: str | None = None,
    decision_contract: dict[str, Any] | None = None,
    decision_effect: dict[str, Any] | None = None,
) -> OrganInstrumentationSpan:
    """Create an OrganInstrumentationSpan usable as a decorator or (async) context manager."""
    return OrganInstrumentationSpan(
        organ_id,
        phase=phase,
        ops_dir=ops_dir,
        effective_predicate=effective_predicate,
        tokens_saved_est=tokens_saved_est,
        cost_usd_saved=cost_usd_saved,
        detail=detail,
        provenance=provenance,
        execution_mode=execution_mode,
        decision_contract=decision_contract,
        decision_effect=decision_effect,
    )


def _resolve_canonical_id(event: dict[str, Any]) -> str | None:
    """Resolve canonical identifier across capability_id, organ_id, and organ.

    Prefers the first non-empty string value that is not "unknown"
    (case-insensitive stripped check). Falls back to "unknown" only if at
    least one key is present and all present values are "unknown".
    """
    saw_unknown = False
    for key in ("capability_id", "organ_id", "organ"):
        val = event.get(key)
        if not isinstance(val, str):
            continue
        stripped = val.strip()
        if not stripped:
            continue
        if stripped.lower() == "unknown":
            saw_unknown = True
            continue
        return stripped
    return "unknown" if saw_unknown else None


def _normalize_event(raw: dict[str, Any]) -> dict[str, Any]:
    event = dict(raw)
    event_type = event.get("event_type") or event.get("state")
    if event_type is not None:
        event["event_type"] = event_type
    ts_utc = event.get("ts_utc") or event.get("timestamp_utc")
    if ts_utc is not None:
        event["ts_utc"] = ts_utc
    canonical_id = _resolve_canonical_id(event)
    if canonical_id is not None:
        event["organ"] = canonical_id
        event["organ_id"] = canonical_id
        event["capability_id"] = canonical_id
    raw_detail = event.get("detail") if isinstance(event.get("detail"), dict) else None
    event["provenance"] = normalize_provenance(event.get("provenance"), strict=False)
    event["execution_mode"] = normalize_execution_mode(
        event.get("execution_mode"),
        provenance=raw.get("provenance"),
        detail=raw_detail,
    )
    event["effectiveness_state"] = normalize_effectiveness_state(
        event.get("effectiveness_state") or event_type
    )
    return event


def read_ledger_events(
    ops_dir: str | Path | None = None,
    *,
    ledger_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Read and normalize events from capability_ledger.jsonl.

    Fail-open on missing files, IO errors, blank lines, or corrupted JSON lines.
    """
    path = Path(ledger_path) if ledger_path is not None else resolve_ledger_path(ops_dir=ops_dir)
    events: list[dict[str, Any]] = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    raw = json.loads(stripped)
                except (ValueError, TypeError):
                    continue
                if isinstance(raw, dict):
                    events.append(scrub_event(_normalize_event(raw)))
    except OSError:
        return []
    return events


def _safe_float(value: Any) -> float:
    try:
        return float(value) if value is not None else 0.0
    except (ValueError, TypeError):
        return 0.0


def _safe_int(value: Any) -> int:
    try:
        return int(value) if value is not None else 0
    except (ValueError, TypeError):
        return 0


def summarize_ledger(
    ops_dir: str | Path | None = None,
    *,
    ledger_path: str | Path | None = None,
    organ_id: str | None = None,
    kind: str | None = None,
) -> dict[str, Any]:
    """Summarize capability ledger events into global and per-organ rollups."""
    path = Path(ledger_path) if ledger_path is not None else resolve_ledger_path(ops_dir=ops_dir)
    events = read_ledger_events(ledger_path=path)

    totals: dict[str, Any] = {
        "available": 0,
        "enabled": 0,
        "invoked": 0,
        "effective": 0,
        "latency_ms": 0.0,
        "tokens_saved_est": 0,
        "cost_usd_saved": 0.0,
    }
    by_effectiveness_state: dict[str, int] = {
        state: 0 for state in EFFECTIVENESS_STATES
    }
    by_organ: dict[str, dict[str, Any]] = {}
    total_events = 0

    for event in events:
        ev_organ_id = event.get("organ_id")
        ev_cap_id = event.get("capability_id")
        ev_organ = event.get("organ")
        ev_kind = event.get("kind")

        if organ_id is not None and organ_id not in (ev_organ_id, ev_cap_id, ev_organ):
            continue
        if kind is not None and ev_kind != kind:
            continue

        total_events += 1
        cap_key = _resolve_canonical_id(event) or "unknown"
        ev_type = event.get("event_type")
        eff_state = event.get("effectiveness_state") or normalize_effectiveness_state(ev_type)
        if eff_state in by_effectiveness_state:
            by_effectiveness_state[eff_state] += 1
        latency_ms = _safe_float(event.get("latency_ms"))

        detail = event.get("detail")
        raw_tokens = event.get("tokens_saved_est")
        if raw_tokens is None and isinstance(detail, dict):
            raw_tokens = detail.get("tokens_saved_est")
        tokens_saved = _safe_int(raw_tokens)
        cost_saved = _safe_float(event.get("cost_usd_saved"))
        ts_utc = event.get("ts_utc") or ""

        if ev_type in _VALID_EVENT_TYPE_SET:
            totals[ev_type] += 1
        totals["latency_ms"] += latency_ms
        totals["tokens_saved_est"] += tokens_saved
        totals["cost_usd_saved"] += cost_saved

        entry = by_organ.get(cap_key)
        if entry is None:
            entry = {
                "available": 0,
                "enabled": 0,
                "invoked": 0,
                "effective": 0,
                "latency_ms": 0.0,
                "tokens_saved_est": 0,
                "cost_usd_saved": 0.0,
                "kind": ev_kind or "organ",
                "last_ts_utc": ts_utc,
            }
            by_organ[cap_key] = entry

        if ev_type in _VALID_EVENT_TYPE_SET:
            entry[ev_type] += 1
        entry["latency_ms"] += latency_ms
        entry["tokens_saved_est"] += tokens_saved
        entry["cost_usd_saved"] += cost_saved
        if ev_kind:
            entry["kind"] = ev_kind
        if ts_utc and (not entry["last_ts_utc"] or ts_utc > entry["last_ts_utc"]):
            entry["last_ts_utc"] = ts_utc

    return {
        "schema_version": SCHEMA_VERSION,
        "ledger_path": str(path),
        "total_events": total_events,
        "totals": totals,
        "by_effectiveness_state": by_effectiveness_state,
        "by_organ": by_organ,
    }


__all__ = [
    "EFFECTIVENESS_STATES",
    "EXECUTION_MODES",
    "LEDGER_FILENAME",
    "PROVENANCE_DRY_RUN",
    "PROVENANCE_LIVE",
    "PROVENANCE_SYNTHETIC",
    "SCHEMA_VERSION",
    "VALID_EVENT_TYPES",
    "VALID_PROVENANCES",
    "OrganInstrumentationSpan",
    "emit_decision_effect",
    "emit_organ_event",
    "instrument_organ",
    "normalize_provenance",
    "read_ledger_events",
    "record_organ_activation",
    "resolve_ledger_path",
    "summarize_ledger",
]
