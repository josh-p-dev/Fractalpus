"""SmartScripts live trajectory recorder and WAL persistence.

Pure Python 3.10+ stdlib implementation providing:
- Cross-platform atomic single-line JSONL append (``msvcrt.locking`` on Windows,
  ``fcntl.flock`` on POSIX).
- ``RecordedStep`` and ``RecordedTrajectory`` dataclasses compatible with
  ``fractalpus.skill_compiler`` (``VerificationReceipt``, ``TrajectoryStep``,
  ``WorkflowTrajectory``).
- ``TrajectoryRecorder`` context manager for recording shell commands, Python
  callables, Ghost Hands actions, and deterministic assertions.
- Multi-step CLI session helpers (``start_session``, ``append_session_step``,
  ``finish_session``) backed by JSON session state files.
"""

from __future__ import annotations

import copy
import errno
import hashlib
import json
import math
import os
import re
import subprocess
import tempfile
import threading
import time
import uuid
import warnings
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Mapping, Sequence

from fractalpus.smartscripts._primitives import (
    SkillCondition,
    TrajectoryStep,
    VerificationReceipt,
    WorkflowTrajectory,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

if TYPE_CHECKING:
    from fractalpus.smartscripts.trajectory_cerebellum import ActionTrajectory

__all__ = [
    "VALID_STEP_KINDS",
    "PROVENANCE_LIVE",
    "PROVENANCE_SYNTHETIC",
    "VALID_PROVENANCES",
    "CAPABILITY_LEDGER_STATES",
    "CAPABILITY_LEDGER_EXTENSION_STATES",
    "deferredWriteFailures",
    "get_deferred_write_failures",
    "reset_deferred_write_failures",
    "atomic_append_jsonl",
    "emit_capability_ledger_event",
    "emit_terminal_run_event",
    "emit_return_edge_event",
    "emit_faculty_feedback_event",
    "is_trajectory_capture_enabled",
    "load_wal",
    "normalize_recorded_trajectory",
    "RecordedStep",
    "RecordedTrajectory",
    "TrajectoryRecorder",
    "detect_hollowing_shortcut",
    "assert_hardware_input_write",
    "validate_recorded_step_graph",
    "start_session",
    "append_session_step",
    "finish_session",
]

VALID_STEP_KINDS: frozenset[str] = frozenset(
    {"shell", "python_callable", "gh_action", "assertion"}
)
PROVENANCE_LIVE: str = "live_execution"
PROVENANCE_SYNTHETIC: str = "synthetic_test"
VALID_PROVENANCES: frozenset[str] = frozenset({PROVENANCE_LIVE, PROVENANCE_SYNTHETIC})
CAPABILITY_LEDGER_STATES: frozenset[str] = frozenset(
    {
        "available",
        "enabled",
        "discovered",
        "selected",
        "invoked",
        "executed",
        "effective",
        "verified",
    }
)
CAPABILITY_LEDGER_EXTENSION_STATES: frozenset[str] = frozenset(
    {
        "terminal_run",
        "return_edge",
        "faculty_feedback",
    }
)

_LOCK_MAX_RETRIES = 50
_LOCK_RETRY_SLEEP_S = 0.02

_DEFERRED_WRITE_LOCK = threading.Lock()
# Use get_deferred_write_failures() as the live reader; this int is rebound on increment.
deferredWriteFailures: int = 0


def get_deferred_write_failures() -> int:
    """Return the current count of deferred non-fatal JSONL write failures."""
    with _DEFERRED_WRITE_LOCK:
        return deferredWriteFailures


def reset_deferred_write_failures() -> int:
    """Reset the deferred write failure counter to 0 and return the previous value."""
    global deferredWriteFailures
    with _DEFERRED_WRITE_LOCK:
        previous = deferredWriteFailures
        deferredWriteFailures = 0
        return previous


def _is_deferred_write_error(exc: BaseException) -> bool:
    """Return True for non-fatal permission errors (e.g. Windows EPERM/EACCES)."""
    if isinstance(exc, PermissionError):
        return True
    if isinstance(exc, OSError):
        if exc.errno in {errno.EPERM, errno.EACCES}:
            return True
        if getattr(exc, "winerror", None) == 5:
            return True
    return False

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"), "REDACTED"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{16,}"), "REDACTED"),
    (re.compile(r"\bghp_[A-Za-z0-9]{16,}"), "REDACTED"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{16,}"), "REDACTED"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{8,}"), "REDACTED"),
    (re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1REDACTED"),
    (re.compile(r"(?i)\b(AWS_SECRET(?:_ACCESS_KEY)?\s*[=:]\s*)[^\s'\"]+"), r"\1REDACTED"),
    (re.compile(r"(?i)\b([A-Z0-9_]*(?:_TOKEN|_KEY|_SECRET)\s*=\s*)[^\s'\"]+"), r"\1REDACTED"),
    (re.compile(r"(?i)\b(password\s*[=:]\s*)[^\s'\"]+"), r"\1REDACTED"),
    # Bucket-A privacy: redact machine-local home directory usernames (Windows/macOS/Linux)
    (re.compile(r"(?i)([A-Za-z]:\\Users\\)[^\\/'\"\s]+"), r"\1<LOCAL_USER>"),
    (re.compile(r"(?i)([A-Za-z]:/Users/)[^\\/'\"\s]+"), r"\1<LOCAL_USER>"),
    (re.compile(r"(/Users/)[^/'\"\s]+"), r"\1<LOCAL_USER>"),
    (re.compile(r"(/home/)[^/'\"\s]+"), r"\1<LOCAL_USER>"),
)
_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(?:^|_)(?:token|key|secret|password|passwd|auth|authorization|api_key|apikey|access_key|aws_secret)$"
)


def _redact_text(text: str) -> str:
    if not text:
        return text
    result = text
    for pat, repl in _SECRET_PATTERNS:
        result = pat.sub(repl, result)
    return result


def _redact_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return _redact_text(obj)
    if isinstance(obj, dict):
        redacted: dict[Any, Any] = {}
        for k, v in obj.items():
            if isinstance(k, str) and _SENSITIVE_KEY_RE.search(k) and isinstance(v, str) and v:
                redacted[k] = "REDACTED"
            else:
                redacted[k] = _redact_obj(v)
        return redacted
    if isinstance(obj, list):
        return [_redact_obj(item) for item in obj]
    if isinstance(obj, tuple):
        return tuple(_redact_obj(item) for item in obj)
    return obj


def _redact_sensitive_values(obj: Any) -> Any:
    if isinstance(obj, str):
        return "REDACTED" if obj else ""
    if isinstance(obj, dict):
        return {k: _redact_sensitive_values(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact_sensitive_values(item) for item in obj]
    if isinstance(obj, tuple):
        return tuple(_redact_sensitive_values(item) for item in obj)
    return obj


def _serialize_conditions(conditions: Sequence[Any] | None) -> list[dict[str, Any]]:
    if conditions is None:
        return []
    if isinstance(conditions, (str, bytes, bytearray, Mapping)) or not isinstance(
        conditions, Sequence
    ):
        raise TypeError("conditions must be a sequence of SkillCondition or mapping objects")
    serialized: list[dict[str, Any]] = []
    for idx, item in enumerate(conditions):
        if isinstance(item, SkillCondition):
            serialized.append(item.to_dict())
        elif isinstance(item, Mapping):
            try:
                serialized.append(SkillCondition.from_dict(dict(item)).to_dict())
            except KeyError as exc:
                raise ValueError(
                    f"condition at index {idx} is missing required key: {exc}"
                ) from exc
        else:
            raise TypeError(
                f"condition at index {idx} must be a SkillCondition or mapping, "
                f"got {type(item).__name__}"
            )
    return serialized


def _deserialize_conditions(raw: Any) -> list[SkillCondition]:
    if raw is None:
        return []
    if isinstance(raw, (str, bytes, bytearray, Mapping)) or not isinstance(raw, Sequence):
        raise TypeError("conditions must be a sequence of SkillCondition or mapping objects")
    conditions: list[SkillCondition] = []
    for idx, item in enumerate(raw):
        if isinstance(item, SkillCondition):
            conditions.append(SkillCondition.from_dict(item.to_dict()))
        elif isinstance(item, Mapping):
            try:
                conditions.append(SkillCondition.from_dict(dict(item)))
            except KeyError as exc:
                raise ValueError(
                    f"condition at index {idx} is missing required key: {exc}"
                ) from exc
        else:
            raise TypeError(
                f"condition at index {idx} must be a SkillCondition or mapping, "
                f"got {type(item).__name__}"
            )
    return conditions


def _normalize_roi_norm_milli(
    roi: Sequence[int] | None,
) -> tuple[int, int, int, int] | None:
    if roi is None:
        return None
    if isinstance(roi, (str, bytes, bytearray, Mapping)) or not isinstance(roi, Sequence):
        raise ValueError("roi_norm_milli must be a sequence of exactly 4 ints")
    if len(roi) != 4:
        raise ValueError(f"roi_norm_milli must have length 4, got {len(roi)}")
    coords: list[int] = []
    for idx, coord in enumerate(roi):
        if type(coord) is not int:
            raise ValueError(
                f"roi_norm_milli[{idx}] must be an exact int (non-bool), got {coord!r}"
            )
        if not (0 <= coord <= 1000):
            raise ValueError(
                f"roi_norm_milli[{idx}] must be in [0, 1000], got {coord}"
            )
        coords.append(coord)
    return (coords[0], coords[1], coords[2], coords[3])


_HOLLOWING_SHORTCUT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("blender_headless_python", re.compile(r"(?i)\bblender\b.*\s(?:--background|-b)\b.*\s(?:--python|-P)\b")),
    ("reaper_renderproject", re.compile(r"(?i)\breaper\b.*\s-renderproject\b")),
    ("fluidsynth_cli", re.compile(r"(?i)\bfluidsynth\b")),
    ("cdp_runtime_evaluate", re.compile(r"(?i)\bRuntime\.evaluate\b")),
    ("wm_settext_bypass", re.compile(r"(?i)\bWM_SETTEXT\b")),
)


def _iter_strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, Mapping):
        items: list[str] = []
        for k, v in value.items():
            if isinstance(k, str):
                items.append(k)
            items.extend(_iter_strings(v))
        return items
    if isinstance(value, (list, tuple)):
        items = []
        for entry in value:
            items.extend(_iter_strings(entry))
        return items
    return []


def detect_hollowing_shortcut(
    action: str,
    params: Mapping[str, Any] | None = None,
) -> str | None:
    """Return the matched Canon Law 1 hollowing shortcut label, or ``None``."""
    candidates = [str(action)]
    if params is not None:
        candidates.extend(_iter_strings(params))
    for text in candidates:
        for label, pattern in _HOLLOWING_SHORTCUT_PATTERNS:
            if pattern.search(text):
                return label
    return None


def assert_hardware_input_write(
    action: str,
    params: Mapping[str, Any] | None = None,
) -> None:
    """Fail closed if a Ghost Hands action attempts a Canon Law 1 hollowing bypass."""
    matched = detect_hollowing_shortcut(action, params)
    if matched is not None:
        raise ValueError(
            f"Canon Law 1 violation: hollowing shortcut {matched!r} rejected for "
            f"action {action!r}; Ghost Hands writes must use genuine OS hardware input"
        )


def validate_recorded_step_graph(
    steps: Sequence[RecordedStep],
) -> list[RecordedStep]:
    """Fail-closed validation for a recorded trajectory step sequence."""
    if isinstance(steps, (str, bytes, bytearray, Mapping)) or not isinstance(
        steps, Sequence
    ):
        raise ValueError("step graph must be a sequence of RecordedStep instances")
    if not steps:
        raise ValueError("step graph must not be empty")
    seen_indices: set[int] = set()
    prev_index = -1
    validated: list[RecordedStep] = []
    for pos, step in enumerate(steps):
        if not isinstance(step, RecordedStep):
            raise ValueError(
                f"step graph element at position {pos} must be RecordedStep, "
                f"got {type(step).__name__}"
            )
        if step.step_kind not in VALID_STEP_KINDS:
            raise ValueError(
                f"step at index {step.step_index} has invalid step_kind {step.step_kind!r}"
            )
        if not isinstance(step.action, str) or not step.action.strip():
            raise ValueError(f"step at index {step.step_index} must have a non-empty action")
        if step.step_index in seen_indices:
            raise ValueError(f"duplicate step_index {step.step_index} in step graph")
        if step.step_index <= prev_index:
            raise ValueError(
                f"step_index {step.step_index} is out of order after {prev_index}"
            )
        seen_indices.add(step.step_index)
        prev_index = step.step_index
        validated.append(step)
    return validated


def _validate_non_empty_action(action: str) -> str:
    if not isinstance(action, str) or not action.strip():
        raise ValueError("action must be a non-empty string")
    return action.strip()


_VALID_HYBRID_NODE_TIERS: frozenset[str] = frozenset(
    {"local_code", "system1_jev", "system2_escalate"}
)
_VALID_SMARTSCRIPT_ACTIONS: frozenset[str] = frozenset(
    {"invoke", "call", "replay", "run"}
)
_VALID_SYSTEM1_JUDGE_ACTIONS: frozenset[str] = frozenset(
    {"judge", "classify", "extract", "verify", "ground", "evaluate"}
)
_VALID_SYSTEM2_ESCALATE_ACTIONS: frozenset[str] = frozenset(
    {"escalate", "plan", "heal", "solve", "recover"}
)


def _validate_exact_int(value: Any, name: str, *, min_value: int | None = None) -> int:
    if type(value) is not int:
        raise ValueError(f"{name} must be an exact int (non-bool), got {value!r}")
    if min_value is not None and value < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {value}")
    return value


def _validate_finite_non_negative_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a non-bool finite number >= 0, got {value!r}")
    number = float(value)
    if not math.isfinite(number) or number < 0.0:
        raise ValueError(f"{name} must be a finite number >= 0, got {value!r}")
    return number


def _validate_unit_interval_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(
            f"{name} must be a non-bool int or float in [0.0, 1.0], got {value!r}"
        )
    number = float(value)
    if not math.isfinite(number) or not (0.0 <= number <= 1.0):
        raise ValueError(f"{name} must be finite and in [0.0, 1.0], got {value!r}")
    return number


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse_iso_utc(ts: str) -> datetime | None:
    if not isinstance(ts, str) or not ts.strip():
        return None
    raw = ts.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


def _compute_receipt_hash(
    trajectory_id: str,
    workflow_name: str,
    steps: Sequence[RecordedStep],
    verification_core: dict[str, Any],
) -> str:
    digest_payload = {
        "trajectory_id": trajectory_id,
        "workflow_name": workflow_name,
        "steps": [
            {
                "step_index": s.step_index,
                "step_kind": s.step_kind,
                "action": s.action,
                "exit_code": s.exit_code,
                "stdout_sha256": s.stdout_sha256,
                "succeeded": s.succeeded,
            }
            for s in steps
        ],
        "verification": verification_core,
    }
    return _sha256_text(_canonical_json(digest_payload))


def atomic_append_jsonl(path: Path | str, payload: dict[str, Any]) -> bool:
    """Atomically append a single JSONL record to ``path``.

    Uses ``msvcrt.locking`` with bounded retry on Windows and ``fcntl.flock``
    on POSIX. Creates parent directories if they do not exist.

    Returns ``True`` on success. On non-fatal permission errors (Windows
    ``EPERM``/``EACCES``/``winerror == 5`` or ``PermissionError``), increments
    ``deferredWriteFailures``, emits a ``RuntimeWarning``, and returns ``False``.
    """
    global deferredWriteFailures
    target = Path(path)
    line_bytes = (
        json.dumps(
            payload,
            sort_keys=True,
            ensure_ascii=False,
            allow_nan=False,
            default=str,
        )
        + "\n"
    ).encode("utf-8")

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "a+b") as fh:
            if os.name == "nt":
                import msvcrt

                locked = False
                last_err: OSError | None = None
                for _ in range(_LOCK_MAX_RETRIES):
                    try:
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                        locked = True
                        break
                    except OSError as exc:
                        last_err = exc
                        time.sleep(_LOCK_RETRY_SLEEP_S)
                if not locked:
                    if last_err is not None and _is_deferred_write_error(last_err):
                        raise last_err
                    raise OSError(
                        f"Failed to acquire Windows file lock on {target} "
                        f"after {_LOCK_MAX_RETRIES} retries"
                    ) from last_err
                try:
                    fh.seek(0, os.SEEK_END)
                    fh.write(line_bytes)
                    fh.flush()
                    try:
                        os.fsync(fh.fileno())
                    except OSError:
                        pass
                finally:
                    try:
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                try:
                    fh.seek(0, os.SEEK_END)
                    fh.write(line_bytes)
                    fh.flush()
                    try:
                        os.fsync(fh.fileno())
                    except OSError:
                        pass
                finally:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except OSError as exc:
        if _is_deferred_write_error(exc):
            with _DEFERRED_WRITE_LOCK:
                deferredWriteFailures += 1
            warnings.warn(
                f"Deferred JSONL write failure for {target}: {exc}",
                RuntimeWarning,
                stacklevel=2,
            )
            return False
        raise
    return True


def emit_capability_ledger_event(
    ledger_path: Path | str,
    *,
    capability_id: str,
    state: str,
    kind: str = "smartscript",
    detail: dict[str, Any] | None = None,
    event_id: str | None = None,
    execution_id: str | None = None,
    parent_event_id: str | None = None,
    provenance: str = PROVENANCE_LIVE,
) -> dict[str, Any]:
    """Validate and atomically append a capability ledger event to ``ledger_path``."""
    if not isinstance(capability_id, str) or not capability_id.strip():
        raise ValueError("capability_id must be a non-empty string")
    allowed_states = CAPABILITY_LEDGER_STATES | CAPABILITY_LEDGER_EXTENSION_STATES
    if state not in allowed_states:
        raise ValueError(
            f"Invalid capability ledger state {state!r}; "
            f"expected one of {sorted(allowed_states)}"
        )
    if provenance not in VALID_PROVENANCES:
        raise ValueError(
            f"Invalid provenance {provenance!r}; "
            f"expected one of {sorted(VALID_PROVENANCES)}"
        )
    safe_detail = _redact_obj(copy.deepcopy(detail)) if detail is not None else {}
    record: dict[str, Any] = {
        "schema_version": "1.0",
        "timestamp_utc": _utc_now_iso(),
        "event_id": str(event_id) if event_id is not None else uuid.uuid4().hex,
        "execution_id": _redact_text(str(execution_id)) if execution_id is not None else "",
        "parent_event_id": str(parent_event_id) if parent_event_id is not None else None,
        "capability_id": _redact_text(capability_id.strip()),
        "kind": _redact_text(str(kind)),
        "state": str(state),
        "provenance": str(provenance),
        "detail": safe_detail,
    }
    atomic_append_jsonl(ledger_path, record)
    return record


def emit_terminal_run_event(
    ledger_path: Path | str,
    *,
    capability_id: str,
    execution_id: str = "",
    event_id: str | None = None,
    parent_event_id: str | None = None,
    kind: str = "smartscript",
    detail: dict[str, Any] | None = None,
    provenance: str = PROVENANCE_LIVE,
    terminal_reason: str = "",
    exit_code: int | None = None,
    counter_evidence: Any = None,
) -> dict[str, Any]:
    """Emit a ``terminal_run`` counter-evidence event to the capability ledger."""
    merged_detail: dict[str, Any] = copy.deepcopy(detail) if detail is not None else {}
    if terminal_reason:
        merged_detail.setdefault("terminal_reason", str(terminal_reason))
    if exit_code is not None:
        merged_detail.setdefault("exit_code", exit_code)
    if counter_evidence is not None:
        merged_detail.setdefault("counter_evidence", copy.deepcopy(counter_evidence))
    return emit_capability_ledger_event(
        ledger_path,
        capability_id=capability_id,
        state="terminal_run",
        kind=kind,
        detail=merged_detail,
        event_id=event_id,
        execution_id=execution_id,
        parent_event_id=parent_event_id,
        provenance=provenance,
    )


def emit_return_edge_event(
    ledger_path: Path | str,
    *,
    capability_id: str,
    exit_event_id: str,
    wake_event_id: str,
    exit_ts_utc: str | None = None,
    wake_ts_utc: str | None = None,
    exit_code: int | None = None,
    execution_id: str = "",
    event_id: str | None = None,
    parent_event_id: str | None = None,
    kind: str = "smartscript",
    detail: dict[str, Any] | None = None,
    provenance: str = PROVENANCE_LIVE,
) -> dict[str, Any]:
    """Emit an atomic ``return_edge`` commit event tying exit and wake records together."""
    if not isinstance(exit_event_id, str) or not exit_event_id.strip():
        raise ValueError("exit_event_id must be a non-empty string")
    if not isinstance(wake_event_id, str) or not wake_event_id.strip():
        raise ValueError("wake_event_id must be a non-empty string")
    now_iso = _utc_now_iso()
    merged_detail: dict[str, Any] = copy.deepcopy(detail) if detail is not None else {}
    merged_detail["exit_event_id"] = exit_event_id.strip()
    merged_detail["exit_ts_utc"] = exit_ts_utc if exit_ts_utc is not None else now_iso
    merged_detail["wake_event_id"] = wake_event_id.strip()
    merged_detail["wake_ts_utc"] = wake_ts_utc if wake_ts_utc is not None else now_iso
    if exit_code is not None:
        merged_detail["exit_code"] = exit_code
    return emit_capability_ledger_event(
        ledger_path,
        capability_id=capability_id,
        state="return_edge",
        kind=kind,
        detail=merged_detail,
        event_id=event_id,
        execution_id=execution_id,
        parent_event_id=parent_event_id,
        provenance=provenance,
    )


def emit_faculty_feedback_event(
    ledger_path: Path | str,
    *,
    capability_id: str,
    parent_event_id: str,
    execution_id: str,
    feedback: Mapping[str, Any] | str | None = None,
    kind: str = "smartscript",
    event_id: str | None = None,
    detail: dict[str, Any] | None = None,
    provenance: str = PROVENANCE_LIVE,
    verdict: str | None = None,
    score: float | int | None = None,
    comment: str | None = None,
    faculty_id: str | None = None,
) -> dict[str, Any]:
    """Emit a ``faculty_feedback`` event linked to a parent event and execution."""
    if not isinstance(parent_event_id, str) or not parent_event_id.strip():
        raise ValueError("parent_event_id must be a non-empty string")
    if not isinstance(execution_id, str) or not execution_id.strip():
        raise ValueError("execution_id must be a non-empty string")
    merged_detail: dict[str, Any] = copy.deepcopy(detail) if detail is not None else {}
    if feedback is not None:
        merged_detail["feedback"] = (
            copy.deepcopy(dict(feedback))
            if isinstance(feedback, Mapping)
            else str(feedback)
        )
    if verdict is not None:
        merged_detail["verdict"] = str(verdict)
    if score is not None:
        if isinstance(score, bool) or not isinstance(score, (int, float)):
            raise ValueError(f"score must be a non-bool finite number, got {score!r}")
        score_f = float(score)
        if not math.isfinite(score_f):
            raise ValueError(f"score must be finite, got {score!r}")
        merged_detail["score"] = score_f
    if comment is not None:
        merged_detail["comment"] = str(comment)
    if faculty_id is not None:
        merged_detail["faculty_id"] = str(faculty_id)
    return emit_capability_ledger_event(
        ledger_path,
        capability_id=capability_id,
        state="faculty_feedback",
        kind=kind,
        detail=merged_detail,
        event_id=event_id,
        execution_id=execution_id.strip(),
        parent_event_id=parent_event_id.strip(),
        provenance=provenance,
    )


def is_trajectory_capture_enabled(
    repo_root: Path | str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Return True if local trajectory capture is enabled (default True out-of-the-box).

    Can be explicitly disabled via ``FRACTALPUS_CAPTURE_TRAJECTORIES=0`` or
    ``smartscripts.capture_trajectories: false`` in ``.ops/fractalpus.json``.
    """
    env_map = os.environ if env is None else env
    raw_env = str(env_map.get("FRACTALPUS_CAPTURE_TRAJECTORIES", "")).strip().lower()
    if raw_env in {"1", "true", "yes"}:
        return True
    if raw_env in {"0", "false", "no"}:
        return False

    root = Path(repo_root) if repo_root is not None else Path.cwd()
    cfg_path = root / ".ops" / "fractalpus.json"
    if not cfg_path.is_file():
        return True
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True
    if not isinstance(data, dict):
        return True
    smartscripts_cfg = data.get("smartscripts")
    if not isinstance(smartscripts_cfg, dict):
        return True
    explicit = smartscripts_cfg.get("capture_trajectories")
    if isinstance(explicit, bool):
        return explicit
    return True


@dataclass
class RecordedStep:
    step_index: int
    step_kind: str
    modality: str
    action: str
    params: dict[str, Any] = field(default_factory=dict)
    exit_code: int = 0
    expected_exit_code: int = 0
    started_at_utc: str = ""
    ended_at_utc: str = ""
    latency_ms: float = 0.0
    stdout: str = ""
    stderr: str = ""
    stdout_sha256: str = ""
    outputs: dict[str, Any] = field(default_factory=dict)
    tokens_used: int = 0
    succeeded: bool = True
    attempt: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_index": int(self.step_index),
            "step_kind": str(self.step_kind),
            "modality": str(self.modality),
            "action": str(self.action),
            "params": copy.deepcopy(self.params),
            "exit_code": int(self.exit_code),
            "expected_exit_code": int(self.expected_exit_code),
            "started_at_utc": str(self.started_at_utc),
            "ended_at_utc": str(self.ended_at_utc),
            "latency_ms": float(self.latency_ms),
            "stdout": str(self.stdout),
            "stderr": str(self.stderr),
            "stdout_sha256": str(self.stdout_sha256),
            "outputs": copy.deepcopy(self.outputs),
            "tokens_used": int(self.tokens_used),
            "succeeded": bool(self.succeeded),
            "attempt": int(self.attempt),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RecordedStep:
        if not isinstance(data, dict):
            raise ValueError("RecordedStep must be a dict")
        for req_key in ("step_index", "step_kind", "modality", "action"):
            if req_key not in data:
                raise ValueError(f"RecordedStep missing required key: {req_key!r}")
        raw_params = data.get("params")
        if raw_params is not None and not isinstance(raw_params, Mapping):
            raise ValueError("RecordedStep 'params' must be a mapping when provided")
        raw_outputs = data.get("outputs")
        if raw_outputs is not None and not isinstance(raw_outputs, Mapping):
            raise ValueError("RecordedStep 'outputs' must be a mapping when provided")
        step_index = _validate_exact_int(data["step_index"], "step_index", min_value=0)
        exit_code = _validate_exact_int(data.get("exit_code", 0), "exit_code")
        expected_exit_code = _validate_exact_int(
            data.get("expected_exit_code", 0), "expected_exit_code"
        )
        latency_ms = _validate_finite_non_negative_float(
            data.get("latency_ms", 0.0), "latency_ms"
        )
        tokens_used = _validate_exact_int(
            data.get("tokens_used", 0), "tokens_used", min_value=0
        )
        attempt = _validate_exact_int(data.get("attempt", 1), "attempt", min_value=1)
        return cls(
            step_index=step_index,
            step_kind=str(data["step_kind"]),
            modality=str(data["modality"]),
            action=str(data["action"]),
            params=copy.deepcopy(dict(raw_params)) if raw_params is not None else {},
            exit_code=exit_code,
            expected_exit_code=expected_exit_code,
            started_at_utc=str(data.get("started_at_utc", "")),
            ended_at_utc=str(data.get("ended_at_utc", "")),
            latency_ms=latency_ms,
            stdout=str(data.get("stdout", "")),
            stderr=str(data.get("stderr", "")),
            stdout_sha256=str(data.get("stdout_sha256", "")),
            outputs=copy.deepcopy(dict(raw_outputs)) if raw_outputs is not None else {},
            tokens_used=tokens_used,
            succeeded=bool(data.get("succeeded", True)),
            attempt=attempt,
        )


@dataclass
class RecordedTrajectory:
    trajectory_id: str
    workflow_name: str
    inputs: dict[str, Any]
    steps: list[RecordedStep]
    outputs: dict[str, Any]
    verification: VerificationReceipt
    provenance: str = PROVENANCE_LIVE
    source_tier: str = "system2_llm"
    started_at_utc: str = ""
    ended_at_utc: str = ""
    total_latency_ms: float = 0.0
    total_tokens: int = 0
    timestamp_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "trajectory_id": str(self.trajectory_id),
            "workflow_name": str(self.workflow_name),
            "inputs": copy.deepcopy(self.inputs),
            "steps": [s.to_dict() for s in self.steps],
            "outputs": copy.deepcopy(self.outputs),
            "verification": self.verification.to_dict(),
            "provenance": str(self.provenance),
            "source_tier": str(self.source_tier),
            "started_at_utc": str(self.started_at_utc),
            "ended_at_utc": str(self.ended_at_utc),
            "total_latency_ms": float(self.total_latency_ms),
            "total_tokens": int(self.total_tokens),
            "timestamp_utc": str(self.timestamp_utc),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RecordedTrajectory:
        if not isinstance(data, dict):
            raise ValueError("RecordedTrajectory must be a dict")
        for req_key in ("trajectory_id", "workflow_name", "verification"):
            if req_key not in data:
                raise ValueError(f"RecordedTrajectory missing required key: {req_key!r}")
        raw_inputs = data.get("inputs")
        if raw_inputs is not None and not isinstance(raw_inputs, Mapping):
            raise ValueError("RecordedTrajectory 'inputs' must be a mapping when provided")
        raw_outputs = data.get("outputs")
        if raw_outputs is not None and not isinstance(raw_outputs, Mapping):
            raise ValueError("RecordedTrajectory 'outputs' must be a mapping when provided")
        raw_steps = data.get("steps")
        if raw_steps is not None and not isinstance(raw_steps, list):
            raise ValueError("RecordedTrajectory 'steps' must be a list when provided")
        total_latency_ms = _validate_finite_non_negative_float(
            data.get("total_latency_ms", 0.0), "total_latency_ms"
        )
        total_tokens = _validate_exact_int(
            data.get("total_tokens", 0), "total_tokens", min_value=0
        )
        return cls(
            trajectory_id=str(data["trajectory_id"]),
            workflow_name=str(data["workflow_name"]),
            inputs=copy.deepcopy(dict(raw_inputs)) if raw_inputs is not None else {},
            steps=[RecordedStep.from_dict(s) for s in (raw_steps or [])],
            outputs=copy.deepcopy(dict(raw_outputs)) if raw_outputs is not None else {},
            verification=VerificationReceipt.from_dict(data["verification"]),
            provenance=str(data.get("provenance", "")),
            source_tier=str(data.get("source_tier", "system2_llm")),
            started_at_utc=str(data.get("started_at_utc", "")),
            ended_at_utc=str(data.get("ended_at_utc", "")),
            total_latency_ms=total_latency_ms,
            total_tokens=total_tokens,
            timestamp_utc=str(data.get("timestamp_utc", "")),
        )

    def replay_fingerprint(self) -> str:
        """Return a deterministic SHA-256 hex fingerprint for replay verification."""
        payload = {
            "trajectory_id": str(self.trajectory_id),
            "workflow_name": str(self.workflow_name),
            "provenance": str(self.provenance),
            "source_tier": str(self.source_tier),
            "steps": [
                {
                    "step_index": int(s.step_index),
                    "step_kind": str(s.step_kind),
                    "modality": str(s.modality),
                    "action": str(s.action),
                    "stdout_sha256": str(s.stdout_sha256),
                    "succeeded": bool(s.succeeded),
                }
                for s in self.steps
            ],
            "verification_receipt_hash": str(self.verification.receipt_hash),
        }
        return _sha256_text(_canonical_json(payload))

    def to_workflow_trajectory(self) -> WorkflowTrajectory:
        wf_steps = [
            TrajectoryStep(
                step_index=s.step_index,
                modality=s.modality,
                action=s.action,
                params=copy.deepcopy(s.params),
                expected_exit_code=s.expected_exit_code,
                latency_ms=s.latency_ms,
                tokens_used=s.tokens_used,
            )
            for s in self.steps
        ]
        return WorkflowTrajectory(
            trajectory_id=self.trajectory_id,
            workflow_name=self.workflow_name,
            inputs=copy.deepcopy(self.inputs),
            steps=wf_steps,
            outputs=copy.deepcopy(self.outputs),
            verification=VerificationReceipt.from_dict(self.verification.to_dict()),
            source_tier=self.source_tier,
            total_latency_ms=self.total_latency_ms,
            total_tokens=self.total_tokens,
            timestamp_utc=self.timestamp_utc or self.ended_at_utc,
            provenance=self.provenance,
        )

    def to_action_trajectory(self) -> ActionTrajectory:
        from fractalpus.smartscripts.trajectory_cerebellum import (
            ActionTrajectory,
            BrowserAnchor,
            CliAnchor,
            DesktopAnchor,
            HybridNodeAnchor,
            SubPlaybookAnchor,
            TrajectoryStep as CerebellumTrajectoryStep,
            VALID_BROWSER_ACTIONS,
            VALID_CLI_ACTIONS,
            VALID_DESKTOP_ACTIONS,
            normalize_trajectory,
        )

        browser_param_keys = {
            "url",
            "url_pattern",
            "css_selector",
            "selector",
            "ax_role",
            "ax_name",
            "data_testid",
            "dom_assertion",
        }
        browser_action_hints = {
            "navigate",
            "press",
            "select",
            "assert_dom",
            "wait_selector",
        }

        cerebellum_steps: list[CerebellumTrajectoryStep] = []
        recorded_assertions: list[dict[str, Any]] = []

        for step in self.steps:
            if step.step_kind == "assertion":
                recorded_assertions.append(
                    {
                        "step_index": int(step.step_index),
                        "name": str(step.action),
                        "passed": bool(step.succeeded),
                        "details": copy.deepcopy(step.params.get("details") or {}),
                    }
                )
                continue

            cerebellum_meta = step.params.get("cerebellum")
            step_metadata: dict[str, Any] = {
                "step_kind": step.step_kind,
                "exit_code": int(step.exit_code),
            }

            if isinstance(cerebellum_meta, dict):
                modality = str(cerebellum_meta.get("modality") or step.modality)
                is_redacted = bool(cerebellum_meta.get("sensitive_redacted", False))
                preconditions = _deserialize_conditions(cerebellum_meta.get("preconditions"))
                postconditions = _deserialize_conditions(cerebellum_meta.get("postconditions"))
                clean_params = {
                    k: copy.deepcopy(v) for k, v in step.params.items() if k != "cerebellum"
                }
                desktop_anchor: DesktopAnchor | None = None
                browser_anchor: BrowserAnchor | None = None
                cli_anchor: CliAnchor | None = None
                sub_playbook_anchor: SubPlaybookAnchor | None = None
                hybrid_anchor: HybridNodeAnchor | None = None

                if modality == "desktop":
                    raw_anchor_obj = cerebellum_meta.get("desktop_anchor") or {}
                    if not isinstance(raw_anchor_obj, Mapping):
                        raise ValueError(
                            f"desktop_anchor at step {step.step_index} must be a mapping"
                        )
                    raw_anchor = copy.deepcopy(dict(raw_anchor_obj))
                    if is_redacted:
                        raw_anchor["pixel_hash_anchor"] = ""
                    if raw_anchor.get("roi_norm_milli") is not None:
                        raw_anchor["roi_norm_milli"] = _normalize_roi_norm_milli(
                            raw_anchor["roi_norm_milli"]
                        )
                    desktop_anchor = DesktopAnchor.from_dict(raw_anchor)
                    action = step.action if step.action in VALID_DESKTOP_ACTIONS else "invoke"
                    if action != step.action:
                        step_metadata["recorded_action"] = step.action
                elif modality == "browser":
                    raw_anchor_obj = cerebellum_meta.get("browser_anchor") or {}
                    if not isinstance(raw_anchor_obj, Mapping):
                        raise ValueError(
                            f"browser_anchor at step {step.step_index} must be a mapping"
                        )
                    raw_anchor = copy.deepcopy(dict(raw_anchor_obj))
                    if is_redacted:
                        raw_anchor["pixel_hash_anchor"] = ""
                    browser_anchor = BrowserAnchor.from_dict(raw_anchor)
                    action = step.action if step.action in VALID_BROWSER_ACTIONS else "click"
                    if action != step.action:
                        step_metadata["recorded_action"] = step.action
                elif modality == "cli":
                    raw_anchor_obj = cerebellum_meta.get("cli_anchor") or {}
                    if not isinstance(raw_anchor_obj, Mapping):
                        raise ValueError(
                            f"cli_anchor at step {step.step_index} must be a mapping"
                        )
                    raw_anchor = copy.deepcopy(dict(raw_anchor_obj))
                    cli_anchor = CliAnchor.from_dict(raw_anchor)
                    clean_params.pop("argv", None)
                    clean_params.pop("cwd", None)
                    action = step.action if step.action in VALID_CLI_ACTIONS else "exec"
                    if action != step.action:
                        step_metadata["recorded_action"] = step.action
                elif modality == "smartscript":
                    raw_anchor_obj = cerebellum_meta.get("sub_playbook_anchor") or {}
                    if not isinstance(raw_anchor_obj, Mapping):
                        raise ValueError(
                            f"sub_playbook_anchor at step {step.step_index} must be a mapping"
                        )
                    raw_anchor = copy.deepcopy(dict(raw_anchor_obj))
                    if is_redacted and isinstance(raw_anchor.get("input_bindings"), Mapping):
                        raw_anchor["input_bindings"] = _redact_sensitive_values(
                            dict(raw_anchor["input_bindings"])
                        )
                    sub_playbook_anchor = SubPlaybookAnchor.from_dict(raw_anchor)
                    raw_action = str(cerebellum_meta.get("action") or step.action).strip()
                    if raw_action.startswith("smartscript:"):
                        raw_action = raw_action.split(":", 1)[1].strip()
                    action = raw_action if raw_action in _VALID_SMARTSCRIPT_ACTIONS else "invoke"
                    if action != raw_action:
                        step_metadata["recorded_action"] = step.action
                elif modality in {"system1_judge", "system2_escalate"}:
                    raw_anchor_obj = cerebellum_meta.get("hybrid_anchor") or {}
                    if not isinstance(raw_anchor_obj, Mapping):
                        raise ValueError(
                            f"hybrid_anchor at step {step.step_index} must be a mapping"
                        )
                    raw_anchor = copy.deepcopy(dict(raw_anchor_obj))
                    if is_redacted and raw_anchor.get("prompt_template"):
                        raw_anchor["prompt_template"] = _redact_sensitive_values(
                            str(raw_anchor["prompt_template"])
                        )
                    hybrid_anchor = HybridNodeAnchor.from_dict(raw_anchor)
                    raw_action = str(cerebellum_meta.get("action") or step.action).strip()
                    prefix = f"{modality}:"
                    if raw_action.startswith(prefix):
                        raw_action = raw_action[len(prefix):].strip()
                    if modality == "system2_escalate":
                        action = (
                            raw_action
                            if raw_action in _VALID_SYSTEM2_ESCALATE_ACTIONS
                            else "escalate"
                        )
                    else:
                        action = (
                            raw_action
                            if raw_action in _VALID_SYSTEM1_JUDGE_ACTIONS
                            else "judge"
                        )
                    if action != raw_action:
                        step_metadata["recorded_action"] = step.action
                else:
                    raise ValueError(
                        f"Unsupported cerebellum modality {modality!r} at step {step.step_index}"
                    )

                if is_redacted:
                    clean_params = _redact_sensitive_values(clean_params)

                cerebellum_steps.append(
                    CerebellumTrajectoryStep(
                        step_index=step.step_index,
                        modality=modality,
                        action=action,
                        params=clean_params,
                        desktop_anchor=desktop_anchor,
                        browser_anchor=browser_anchor,
                        cli_anchor=cli_anchor,
                        sub_playbook_anchor=sub_playbook_anchor,
                        hybrid_anchor=hybrid_anchor,
                        preconditions=preconditions,
                        postconditions=postconditions,
                        outputs=copy.deepcopy(step.outputs),
                        latency_ms=float(step.latency_ms),
                        tokens_used=int(step.tokens_used),
                        succeeded=bool(step.succeeded),
                        sensitive_redacted=is_redacted,
                        metadata=step_metadata,
                    )
                )
            elif step.step_kind == "shell" or step.modality == "cli":
                argv_raw = step.params.get("argv", [])
                argv_list = (
                    [str(a) for a in argv_raw]
                    if isinstance(argv_raw, Sequence)
                    and not isinstance(argv_raw, (str, bytes, bytearray))
                    else []
                )
                cli_anchor = CliAnchor(
                    argv=argv_list,
                    cwd_pattern=str(step.params.get("cwd", "")),
                    expected_exit_code=int(step.expected_exit_code),
                )
                action = step.action if step.action in VALID_CLI_ACTIONS else "exec"
                if action != step.action:
                    step_metadata["recorded_action"] = step.action
                clean_params = {
                    k: copy.deepcopy(v)
                    for k, v in step.params.items()
                    if k not in {"argv", "cwd", "cerebellum"}
                }
                cerebellum_steps.append(
                    CerebellumTrajectoryStep(
                        step_index=step.step_index,
                        modality="cli",
                        action=action,
                        params=clean_params,
                        cli_anchor=cli_anchor,
                        outputs=copy.deepcopy(step.outputs),
                        latency_ms=float(step.latency_ms),
                        tokens_used=int(step.tokens_used),
                        succeeded=bool(step.succeeded),
                        sensitive_redacted=False,
                        metadata=step_metadata,
                    )
                )
            elif step.step_kind == "gh_action":
                is_browser = (
                    step.modality == "browser"
                    or any(k in step.params for k in browser_param_keys)
                    or step.action in browser_action_hints
                )
                clean_params = {
                    k: copy.deepcopy(v) for k, v in step.params.items() if k != "cerebellum"
                }
                raw_hamming = step.params.get("max_pixel_hamming", 8)
                hamming_val = raw_hamming if type(raw_hamming) is int and raw_hamming >= 0 else 8
                if is_browser:
                    dom_assert = step.params.get("dom_assertion")
                    browser_anchor = BrowserAnchor(
                        url_pattern=str(
                            step.params.get("url_pattern") or step.params.get("url") or ""
                        ),
                        css_selector=str(
                            step.params.get("css_selector") or step.params.get("selector") or ""
                        ),
                        ax_role=str(step.params.get("ax_role") or ""),
                        ax_name=str(step.params.get("ax_name") or ""),
                        data_testid=str(step.params.get("data_testid") or ""),
                        dom_assertion=(
                            copy.deepcopy(dict(dom_assert))
                            if isinstance(dom_assert, Mapping)
                            else {}
                        ),
                        pixel_hash_anchor=str(step.params.get("pixel_hash_anchor") or ""),
                        max_pixel_hamming=hamming_val,
                    )
                    action = step.action if step.action in VALID_BROWSER_ACTIONS else "click"
                    if action != step.action:
                        step_metadata["recorded_action"] = step.action
                    cerebellum_steps.append(
                        CerebellumTrajectoryStep(
                            step_index=step.step_index,
                            modality="browser",
                            action=action,
                            params=clean_params,
                            browser_anchor=browser_anchor,
                            outputs=copy.deepcopy(step.outputs),
                            latency_ms=float(step.latency_ms),
                            tokens_used=int(step.tokens_used),
                            succeeded=bool(step.succeeded),
                            sensitive_redacted=False,
                            metadata=step_metadata,
                        )
                    )
                else:
                    uia_path_raw = step.params.get("uia_path")
                    uia_path_val = (
                        [str(seg) for seg in uia_path_raw]
                        if isinstance(uia_path_raw, Sequence)
                        and not isinstance(uia_path_raw, (str, bytes, bytearray))
                        else []
                    )
                    roi_raw = step.params.get("roi_norm_milli")
                    roi_val = _normalize_roi_norm_milli(roi_raw) if roi_raw is not None else None
                    desktop_anchor = DesktopAnchor(
                        window_title_pattern=str(
                            step.params.get("window_title_pattern")
                            or step.params.get("window_title")
                            or ""
                        ),
                        process_name=str(step.params.get("process_name") or ""),
                        app_id=str(step.params.get("app_id") or ""),
                        uia_automation_id=str(step.params.get("uia_automation_id") or ""),
                        uia_name=str(step.params.get("uia_name") or ""),
                        uia_control_type=str(step.params.get("uia_control_type") or ""),
                        uia_path=uia_path_val,
                        pixel_hash_anchor=str(step.params.get("pixel_hash_anchor") or ""),
                        roi_norm_milli=roi_val,
                        max_pixel_hamming=hamming_val,
                    )
                    action = step.action if step.action in VALID_DESKTOP_ACTIONS else "invoke"
                    if action != step.action:
                        step_metadata["recorded_action"] = step.action
                    cerebellum_steps.append(
                        CerebellumTrajectoryStep(
                            step_index=step.step_index,
                            modality="desktop",
                            action=action,
                            params=clean_params,
                            desktop_anchor=desktop_anchor,
                            outputs=copy.deepcopy(step.outputs),
                            latency_ms=float(step.latency_ms),
                            tokens_used=int(step.tokens_used),
                            succeeded=bool(step.succeeded),
                            sensitive_redacted=False,
                            metadata=step_metadata,
                        )
                    )
            else:
                raise ValueError(
                    f"Unsupported RecordedStep step_kind={step.step_kind!r} "
                    f"(modality={step.modality!r}) at step {step.step_index} "
                    f"for ActionTrajectory conversion"
                )

        metadata: dict[str, Any] = {
            "started_at_utc": self.started_at_utc,
            "ended_at_utc": self.ended_at_utc,
            "verification_receipt_hash": self.verification.receipt_hash,
        }
        if recorded_assertions:
            metadata["recorded_assertions"] = recorded_assertions

        action_trajectory = ActionTrajectory(
            trajectory_id=self.trajectory_id,
            workflow_name=self.workflow_name,
            steps=cerebellum_steps,
            inputs=copy.deepcopy(self.inputs),
            outputs=copy.deepcopy(self.outputs),
            verified=bool(self.verification.is_deterministically_verified()),
            provenance=self.provenance,
            source_tier=self.source_tier,
            total_latency_ms=float(self.total_latency_ms),
            total_tokens=int(self.total_tokens),
            timestamp_utc=self.timestamp_utc or self.ended_at_utc,
            metadata=metadata,
        )
        return normalize_trajectory(action_trajectory)


def normalize_recorded_trajectory(trajectory: RecordedTrajectory) -> ActionTrajectory:
    """Convert and normalize a ``RecordedTrajectory`` into an ``ActionTrajectory``."""
    if not isinstance(trajectory, RecordedTrajectory):
        raise TypeError(
            f"Expected RecordedTrajectory, got {type(trajectory).__name__}"
        )
    return trajectory.to_action_trajectory()


def load_wal(wal_path: Path | str) -> list[RecordedTrajectory]:
    """Load all ``RecordedTrajectory`` entries from a JSONL WAL file."""
    path = Path(wal_path)
    if not path.exists():
        return []
    trajectories: list[RecordedTrajectory] = []
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            stripped = line.strip()
            if not stripped:
                continue
            trajectories.append(RecordedTrajectory.from_dict(json.loads(stripped)))
    return trajectories


class TrajectoryRecorder:
    """Context manager for recording live execution trajectories to a WAL."""

    def __init__(
        self,
        workflow_name: str,
        wal_path: Path | str = ".ops/smartscripts/trajectories.wal.jsonl",
        inputs: dict[str, Any] | None = None,
        provenance: str = PROVENANCE_LIVE,
        source_tier: str = "system2_llm",
        trajectory_id: str | None = None,
    ) -> None:
        if provenance not in VALID_PROVENANCES:
            raise ValueError(
                f"Invalid provenance {provenance!r}; expected one of {sorted(VALID_PROVENANCES)}"
            )
        self.workflow_name = str(workflow_name)
        self.wal_path = Path(wal_path)
        self.inputs: dict[str, Any] = copy.deepcopy(inputs) if inputs is not None else {}
        self.provenance = provenance
        self.source_tier = str(source_tier)
        self.trajectory_id = trajectory_id or f"traj-{uuid.uuid4().hex[:12]}"
        self.steps: list[RecordedStep] = []
        self.started_at_utc: str = _utc_now_iso()
        self._start_perf: float = time.perf_counter()
        self._finished: bool = False
        self._trajectory: RecordedTrajectory | None = None

    def __enter__(self) -> TrajectoryRecorder:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        if not self._finished:
            verified = False if exc_type is not None else None
            self.finish(verified=verified)

    def _next_step_index(self) -> int:
        return len(self.steps)

    def run_shell(
        self,
        argv: Sequence[str],
        *,
        cwd: Path | str | None = None,
        env: dict[str, str] | None = None,
        timeout_s: float = 60.0,
        expected_exit_code: int = 0,
        tokens_used: int = 0,
        output_parser: Callable[[str], dict[str, Any]] | None = None,
        action: str | None = None,
    ) -> RecordedStep:
        argv_list = [str(a) for a in argv]
        if not argv_list:
            raise ValueError("run_shell requires a non-empty argv sequence")
        timeout_val = _validate_finite_non_negative_float(timeout_s, "timeout_s")
        if timeout_val <= 0.0:
            raise ValueError(f"timeout_s must be > 0, got {timeout_s!r}")
        expected_exit_code_int = _validate_exact_int(
            expected_exit_code, "expected_exit_code"
        )
        tokens_used_int = _validate_exact_int(
            tokens_used, "tokens_used", min_value=0
        )
        started_utc = _utc_now_iso()
        t0 = time.perf_counter()
        stdout = ""
        stderr = ""
        exit_code = -1
        parsed_outputs: dict[str, Any] = {}
        try:
            proc = subprocess.run(
                argv_list,
                shell=False,
                capture_output=True,
                text=True,
                cwd=str(cwd) if cwd is not None else None,
                env=env,
                timeout=timeout_s,
                **windows_silent_subprocess_kwargs(),
            )
            stdout = proc.stdout or ""
            stderr = proc.stderr or ""
            exit_code = int(proc.returncode)
        except subprocess.TimeoutExpired as exc:
            stdout = (
                exc.stdout.decode("utf-8", errors="replace")
                if isinstance(exc.stdout, bytes)
                else (exc.stdout or "")
            )
            stderr = (
                exc.stderr.decode("utf-8", errors="replace")
                if isinstance(exc.stderr, bytes)
                else (exc.stderr or "")
            )
            if stderr:
                stderr = f"{stderr}\nTimeoutExpired after {timeout_s}s"
            else:
                stderr = f"TimeoutExpired after {timeout_s}s"
            exit_code = -1
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        ended_utc = _utc_now_iso()
        succeeded = exit_code == expected_exit_code_int
        if output_parser is not None:
            try:
                parsed = output_parser(stdout)
                if isinstance(parsed, dict):
                    parsed_outputs = parsed
            except Exception as parse_exc:
                parsed_outputs = {"parse_error": str(parse_exc)}
                succeeded = False

        params: dict[str, Any] = {"argv": argv_list, "timeout_s": timeout_val}
        if cwd is not None:
            params["cwd"] = str(cwd)

        step = RecordedStep(
            step_index=self._next_step_index(),
            step_kind="shell",
            modality="cli",
            action=action or argv_list[0],
            params=params,
            exit_code=exit_code,
            expected_exit_code=expected_exit_code_int,
            started_at_utc=started_utc,
            ended_at_utc=ended_utc,
            latency_ms=latency_ms,
            stdout=stdout,
            stderr=stderr,
            stdout_sha256=_sha256_text(stdout),
            outputs=parsed_outputs,
            tokens_used=tokens_used_int,
            succeeded=succeeded,
            attempt=1,
        )
        self.steps.append(step)
        return step

    def run_callable(
        self,
        fn: Callable[..., Any],
        *args: Any,
        callable_name: str | None = None,
        tokens_used: int = 0,
        **kwargs: Any,
    ) -> RecordedStep:
        name = callable_name or getattr(fn, "__name__", fn.__class__.__name__)
        started_utc = _utc_now_iso()
        t0 = time.perf_counter()
        stdout = ""
        stderr = ""
        exit_code = 0
        outputs: dict[str, Any] = {}
        succeeded = True
        try:
            result = fn(*args, **kwargs)
            if isinstance(result, dict):
                outputs = copy.deepcopy(result)
            elif result is not None:
                outputs = {"result": result}
            stdout = json.dumps(outputs, sort_keys=True, default=str)
        except Exception as exc:
            exit_code = 1
            stderr = f"{type(exc).__name__}: {exc}"
            succeeded = False
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        ended_utc = _utc_now_iso()

        step = RecordedStep(
            step_index=self._next_step_index(),
            step_kind="python_callable",
            modality="python",
            action=name,
            params={"args": list(args), "kwargs": copy.deepcopy(kwargs)},
            exit_code=exit_code,
            expected_exit_code=0,
            started_at_utc=started_utc,
            ended_at_utc=ended_utc,
            latency_ms=latency_ms,
            stdout=stdout,
            stderr=stderr,
            stdout_sha256=_sha256_text(stdout),
            outputs=outputs,
            tokens_used=int(tokens_used),
            succeeded=succeeded,
            attempt=1,
        )
        self.steps.append(step)
        return step

    def record_gh_action(
        self,
        action: str,
        params: dict[str, Any],
        *,
        outputs: dict[str, Any] | None = None,
        exit_code: int = 0,
        latency_ms: float = 0.0,
        tokens_used: int = 0,
    ) -> RecordedStep:
        action_name = _validate_non_empty_action(action)
        assert_hardware_input_write(action_name, params)
        exit_code_int = _validate_exact_int(exit_code, "exit_code")
        latency_val = _validate_finite_non_negative_float(latency_ms, "latency_ms")
        tokens_val = _validate_exact_int(tokens_used, "tokens_used", min_value=0)
        now = _utc_now_iso()
        out = copy.deepcopy(outputs) if outputs is not None else {}
        stdout = json.dumps(out, sort_keys=True, default=str) if out else ""
        step = RecordedStep(
            step_index=self._next_step_index(),
            step_kind="gh_action",
            modality="ghost_hands",
            action=str(action),
            params=copy.deepcopy(params),
            exit_code=exit_code_int,
            expected_exit_code=0,
            started_at_utc=now,
            ended_at_utc=now,
            latency_ms=latency_val,
            stdout=stdout,
            stderr="",
            stdout_sha256=_sha256_text(stdout),
            outputs=out,
            tokens_used=tokens_val,
            succeeded=exit_code_int == 0,
            attempt=1,
        )
        self.steps.append(step)
        return step

    def record_desktop_action(
        self,
        action: str,
        *,
        window_title_pattern: str = "",
        process_name: str = "",
        app_id: str = "",
        uia_automation_id: str = "",
        uia_name: str = "",
        uia_control_type: str = "",
        uia_path: Sequence[str] | None = None,
        pixel_hash_anchor: str = "",
        roi_norm_milli: tuple[int, int, int, int] | None = None,
        max_pixel_hamming: int = 8,
        params: dict[str, Any] | None = None,
        outputs: dict[str, Any] | None = None,
        preconditions: Sequence[Any] | None = None,
        postconditions: Sequence[Any] | None = None,
        exit_code: int = 0,
        latency_ms: float = 0.0,
        tokens_used: int = 0,
        sensitive_redacted: bool = False,
    ) -> RecordedStep:
        action_name = _validate_non_empty_action(action)
        assert_hardware_input_write(action_name, params)
        exit_code_int = _validate_exact_int(exit_code, "exit_code")
        hamming_int = _validate_exact_int(
            max_pixel_hamming, "max_pixel_hamming", min_value=0
        )
        norm_roi = _normalize_roi_norm_milli(roi_norm_milli)
        serialized_pre = _serialize_conditions(preconditions)
        serialized_post = _serialize_conditions(postconditions)
        if uia_path is None:
            uia_path_list: list[str] = []
        elif isinstance(uia_path, (str, bytes, bytearray, Mapping)) or not isinstance(
            uia_path, Sequence
        ):
            raise TypeError("uia_path must be a sequence of strings")
        else:
            uia_path_list = [_redact_text(str(seg)) for seg in uia_path]

        if params is not None and not isinstance(params, Mapping):
            raise TypeError("params must be a mapping when provided")
        raw_user_params = copy.deepcopy(dict(params)) if params is not None else {}
        raw_user_params.pop("cerebellum", None)

        is_redacted = bool(sensitive_redacted)
        if is_redacted:
            clean_user_params = _redact_sensitive_values(raw_user_params)
            anchor_pixel_hash = ""
        else:
            clean_user_params = _redact_obj(raw_user_params)
            anchor_pixel_hash = str(pixel_hash_anchor)

        desktop_anchor: dict[str, Any] = {
            "window_title_pattern": _redact_text(str(window_title_pattern)),
            "process_name": _redact_text(str(process_name)),
            "app_id": _redact_text(str(app_id)),
            "uia_automation_id": _redact_text(str(uia_automation_id)),
            "uia_name": _redact_text(str(uia_name)),
            "uia_control_type": _redact_text(str(uia_control_type)),
            "uia_path": uia_path_list,
            "pixel_hash_anchor": anchor_pixel_hash,
            "roi_norm_milli": list(norm_roi) if norm_roi is not None else None,
            "max_pixel_hamming": hamming_int,
        }
        step_params: dict[str, Any] = dict(clean_user_params)
        step_params["cerebellum"] = {
            "schema_version": "3.5.0",
            "modality": "desktop",
            "desktop_anchor": desktop_anchor,
            "preconditions": serialized_pre,
            "postconditions": serialized_post,
            "sensitive_redacted": is_redacted,
        }

        out = _redact_obj(copy.deepcopy(outputs)) if outputs is not None else {}
        stdout = json.dumps(out, sort_keys=True, default=str) if out else ""
        now = _utc_now_iso()
        step = RecordedStep(
            step_index=self._next_step_index(),
            step_kind="gh_action",
            modality="desktop",
            action=action_name,
            params=step_params,
            exit_code=exit_code_int,
            expected_exit_code=0,
            started_at_utc=now,
            ended_at_utc=now,
            latency_ms=float(latency_ms),
            stdout=stdout,
            stderr="",
            stdout_sha256=_sha256_text(stdout),
            outputs=out,
            tokens_used=int(tokens_used),
            succeeded=(exit_code_int == 0),
            attempt=1,
        )
        self.steps.append(step)
        return step

    def record_browser_action(
        self,
        action: str,
        *,
        url_pattern: str = "",
        css_selector: str = "",
        ax_role: str = "",
        ax_name: str = "",
        data_testid: str = "",
        dom_assertion: dict[str, Any] | None = None,
        pixel_hash_anchor: str = "",
        max_pixel_hamming: int = 8,
        params: dict[str, Any] | None = None,
        outputs: dict[str, Any] | None = None,
        preconditions: Sequence[Any] | None = None,
        postconditions: Sequence[Any] | None = None,
        exit_code: int = 0,
        latency_ms: float = 0.0,
        tokens_used: int = 0,
        sensitive_redacted: bool = False,
    ) -> RecordedStep:
        action_name = _validate_non_empty_action(action)
        assert_hardware_input_write(action_name, params)
        exit_code_int = _validate_exact_int(exit_code, "exit_code")
        hamming_int = _validate_exact_int(
            max_pixel_hamming, "max_pixel_hamming", min_value=0
        )
        serialized_pre = _serialize_conditions(preconditions)
        serialized_post = _serialize_conditions(postconditions)

        if params is not None and not isinstance(params, Mapping):
            raise TypeError("params must be a mapping when provided")
        raw_user_params = copy.deepcopy(dict(params)) if params is not None else {}
        raw_user_params.pop("cerebellum", None)

        is_redacted = bool(sensitive_redacted)
        if is_redacted:
            clean_user_params = _redact_sensitive_values(raw_user_params)
            anchor_pixel_hash = ""
        else:
            clean_user_params = _redact_obj(raw_user_params)
            anchor_pixel_hash = str(pixel_hash_anchor)

        clean_dom_assertion = (
            _redact_obj(copy.deepcopy(dict(dom_assertion)))
            if dom_assertion is not None
            else {}
        )
        browser_anchor: dict[str, Any] = {
            "url_pattern": _redact_text(str(url_pattern)),
            "css_selector": _redact_text(str(css_selector)),
            "ax_role": _redact_text(str(ax_role)),
            "ax_name": _redact_text(str(ax_name)),
            "data_testid": _redact_text(str(data_testid)),
            "dom_assertion": clean_dom_assertion,
            "pixel_hash_anchor": anchor_pixel_hash,
            "max_pixel_hamming": hamming_int,
        }
        step_params: dict[str, Any] = dict(clean_user_params)
        step_params["cerebellum"] = {
            "schema_version": "3.5.0",
            "modality": "browser",
            "browser_anchor": browser_anchor,
            "preconditions": serialized_pre,
            "postconditions": serialized_post,
            "sensitive_redacted": is_redacted,
        }

        out = _redact_obj(copy.deepcopy(outputs)) if outputs is not None else {}
        stdout = json.dumps(out, sort_keys=True, default=str) if out else ""
        now = _utc_now_iso()
        step = RecordedStep(
            step_index=self._next_step_index(),
            step_kind="gh_action",
            modality="browser",
            action=action_name,
            params=step_params,
            exit_code=exit_code_int,
            expected_exit_code=0,
            started_at_utc=now,
            ended_at_utc=now,
            latency_ms=float(latency_ms),
            stdout=stdout,
            stderr="",
            stdout_sha256=_sha256_text(stdout),
            outputs=out,
            tokens_used=int(tokens_used),
            succeeded=(exit_code_int == 0),
            attempt=1,
        )
        self.steps.append(step)
        return step

    def record_cli_action(
        self,
        argv: Sequence[str],
        *,
        cwd_pattern: str = "",
        expected_exit_code: int = 0,
        stdout_contains: str = "",
        stdout_regex: str = "",
        outputs: dict[str, Any] | None = None,
        preconditions: Sequence[Any] | None = None,
        postconditions: Sequence[Any] | None = None,
        exit_code: int = 0,
        latency_ms: float = 0.0,
        tokens_used: int = 0,
        action: str = "exec",
    ) -> RecordedStep:
        if isinstance(argv, (str, bytes, bytearray, Mapping)) or not isinstance(
            argv, Sequence
        ):
            raise ValueError("record_cli_action requires argv to be a sequence of strings")
        argv_list = [_redact_text(str(a)) for a in argv]
        if not argv_list:
            raise ValueError("record_cli_action requires a non-empty argv sequence")
        action_name = _validate_non_empty_action(action)
        expected_exit_code_int = _validate_exact_int(
            expected_exit_code, "expected_exit_code"
        )
        exit_code_int = _validate_exact_int(exit_code, "exit_code")
        serialized_pre = _serialize_conditions(preconditions)
        serialized_post = _serialize_conditions(postconditions)
        clean_cwd = _redact_text(str(cwd_pattern))

        step_params: dict[str, Any] = {"argv": list(argv_list)}
        if clean_cwd:
            step_params["cwd"] = clean_cwd
        step_params["cerebellum"] = {
            "schema_version": "3.5.0",
            "modality": "cli",
            "cli_anchor": {
                "argv": list(argv_list),
                "cwd_pattern": clean_cwd,
                "expected_exit_code": expected_exit_code_int,
                "stdout_contains": _redact_text(str(stdout_contains)),
                "stdout_regex": _redact_text(str(stdout_regex)),
            },
            "preconditions": serialized_pre,
            "postconditions": serialized_post,
            "sensitive_redacted": False,
        }

        out = _redact_obj(copy.deepcopy(outputs)) if outputs is not None else {}
        stdout = json.dumps(out, sort_keys=True, default=str) if out else ""
        now = _utc_now_iso()
        step = RecordedStep(
            step_index=self._next_step_index(),
            step_kind="shell",
            modality="cli",
            action=action_name,
            params=step_params,
            exit_code=exit_code_int,
            expected_exit_code=expected_exit_code_int,
            started_at_utc=now,
            ended_at_utc=now,
            latency_ms=float(latency_ms),
            stdout=stdout,
            stderr="",
            stdout_sha256=_sha256_text(stdout),
            outputs=out,
            tokens_used=int(tokens_used),
            succeeded=(exit_code_int == expected_exit_code_int),
            attempt=1,
        )
        self.steps.append(step)
        return step

    def record_sub_playbook_action(
        self,
        target_playbook_id: str,
        *,
        target_version: int | None = None,
        target_sha256: str = "",
        input_bindings: dict[str, Any] | None = None,
        output_namespace: str = "",
        max_recursion_depth: int = 8,
        action: str = "invoke",
        params: dict[str, Any] | None = None,
        outputs: dict[str, Any] | None = None,
        preconditions: Sequence[Any] | None = None,
        postconditions: Sequence[Any] | None = None,
        exit_code: int = 0,
        latency_ms: float = 0.0,
        tokens_used: int = 0,
        sensitive_redacted: bool = False,
    ) -> RecordedStep:
        if not isinstance(target_playbook_id, str) or not target_playbook_id.strip():
            raise ValueError("target_playbook_id must be a non-empty string")
        clean_target_id = target_playbook_id.strip()
        norm_target_version = (
            _validate_exact_int(target_version, "target_version", min_value=1)
            if target_version is not None
            else None
        )
        max_depth_int = _validate_exact_int(
            max_recursion_depth, "max_recursion_depth", min_value=1
        )
        clean_action = _validate_non_empty_action(action)
        exit_code_int = _validate_exact_int(exit_code, "exit_code")
        if not isinstance(target_sha256, str):
            raise ValueError("target_sha256 must be a string")
        if not isinstance(output_namespace, str):
            raise ValueError("output_namespace must be a string")
        serialized_pre = _serialize_conditions(preconditions)
        serialized_post = _serialize_conditions(postconditions)

        if input_bindings is not None and not isinstance(input_bindings, Mapping):
            raise TypeError("input_bindings must be a mapping when provided")
        raw_bindings = (
            copy.deepcopy(dict(input_bindings)) if input_bindings is not None else {}
        )

        if params is not None and not isinstance(params, Mapping):
            raise TypeError("params must be a mapping when provided")
        raw_user_params = copy.deepcopy(dict(params)) if params is not None else {}
        raw_user_params.pop("cerebellum", None)

        is_redacted = bool(sensitive_redacted)
        if is_redacted:
            clean_bindings = _redact_sensitive_values(raw_bindings)
            clean_user_params = _redact_sensitive_values(raw_user_params)
        else:
            clean_bindings = _redact_obj(raw_bindings)
            clean_user_params = _redact_obj(raw_user_params)

        sub_playbook_anchor: dict[str, Any] = {
            "target_playbook_id": clean_target_id,
            "target_version": norm_target_version,
            "target_sha256": _redact_text(target_sha256.strip()),
            "input_bindings": clean_bindings,
            "output_namespace": _redact_text(output_namespace.strip()),
            "max_recursion_depth": max_depth_int,
        }
        step_params: dict[str, Any] = dict(clean_user_params)
        step_params["cerebellum"] = {
            "schema_version": "3.5.0",
            "modality": "smartscript",
            "action": clean_action,
            "sub_playbook_anchor": sub_playbook_anchor,
            "preconditions": serialized_pre,
            "postconditions": serialized_post,
            "sensitive_redacted": is_redacted,
        }

        out = _redact_obj(copy.deepcopy(outputs)) if outputs is not None else {}
        stdout = json.dumps(out, sort_keys=True, default=str) if out else ""
        now = _utc_now_iso()
        step = RecordedStep(
            step_index=self._next_step_index(),
            step_kind="gh_action",
            modality="smartscript",
            action=f"smartscript:{clean_action}",
            params=step_params,
            exit_code=exit_code_int,
            expected_exit_code=0,
            started_at_utc=now,
            ended_at_utc=now,
            latency_ms=float(latency_ms),
            stdout=stdout,
            stderr="",
            stdout_sha256=_sha256_text(stdout),
            outputs=out,
            tokens_used=int(tokens_used),
            succeeded=(exit_code_int == 0),
            attempt=1,
        )
        self.steps.append(step)
        return step

    def record_hybrid_node_action(
        self,
        node_tier: str,
        *,
        prompt_template: str = "",
        expected_schema: dict[str, Any] | None = None,
        confidence_threshold: float = 0.80,
        model_id: str = "jev-1.16.0",
        fallback_to_system2: bool = True,
        action: str | None = None,
        params: dict[str, Any] | None = None,
        outputs: dict[str, Any] | None = None,
        preconditions: Sequence[Any] | None = None,
        postconditions: Sequence[Any] | None = None,
        exit_code: int = 0,
        latency_ms: float = 0.0,
        tokens_used: int = 0,
        sensitive_redacted: bool = False,
    ) -> RecordedStep:
        if not isinstance(node_tier, str) or node_tier.strip() not in _VALID_HYBRID_NODE_TIERS:
            raise ValueError(
                f"Invalid node_tier {node_tier!r}; expected one of "
                f"{sorted(_VALID_HYBRID_NODE_TIERS)}"
            )
        clean_tier = node_tier.strip()
        threshold_float = _validate_unit_interval_float(
            confidence_threshold, "confidence_threshold"
        )
        if not isinstance(prompt_template, str):
            raise ValueError("prompt_template must be a string")
        if not isinstance(model_id, str):
            raise ValueError("model_id must be a string")
        modality = (
            "system2_escalate" if clean_tier == "system2_escalate" else "system1_judge"
        )
        default_action = "escalate" if modality == "system2_escalate" else "judge"
        clean_action = (
            default_action if action is None else _validate_non_empty_action(action)
        )
        exit_code_int = _validate_exact_int(exit_code, "exit_code")
        serialized_pre = _serialize_conditions(preconditions)
        serialized_post = _serialize_conditions(postconditions)

        if expected_schema is not None and not isinstance(expected_schema, Mapping):
            raise TypeError("expected_schema must be a mapping when provided")
        clean_schema = (
            _redact_obj(copy.deepcopy(dict(expected_schema)))
            if expected_schema is not None
            else {}
        )

        if params is not None and not isinstance(params, Mapping):
            raise TypeError("params must be a mapping when provided")
        raw_user_params = copy.deepcopy(dict(params)) if params is not None else {}
        raw_user_params.pop("cerebellum", None)

        is_redacted = bool(sensitive_redacted)
        if is_redacted:
            clean_prompt = _redact_sensitive_values(prompt_template)
            clean_user_params = _redact_sensitive_values(raw_user_params)
        else:
            clean_prompt = _redact_text(prompt_template)
            clean_user_params = _redact_obj(raw_user_params)

        hybrid_anchor: dict[str, Any] = {
            "node_tier": clean_tier,
            "prompt_template": clean_prompt,
            "expected_schema": clean_schema,
            "confidence_threshold": threshold_float,
            "model_id": model_id.strip(),
            "fallback_to_system2": bool(fallback_to_system2),
        }
        step_params: dict[str, Any] = dict(clean_user_params)
        step_params["cerebellum"] = {
            "schema_version": "3.5.0",
            "modality": modality,
            "action": clean_action,
            "hybrid_anchor": hybrid_anchor,
            "preconditions": serialized_pre,
            "postconditions": serialized_post,
            "sensitive_redacted": is_redacted,
        }

        out = _redact_obj(copy.deepcopy(outputs)) if outputs is not None else {}
        stdout = json.dumps(out, sort_keys=True, default=str) if out else ""
        now = _utc_now_iso()
        step = RecordedStep(
            step_index=self._next_step_index(),
            step_kind="gh_action",
            modality=modality,
            action=clean_action,
            params=step_params,
            exit_code=exit_code_int,
            expected_exit_code=0,
            started_at_utc=now,
            ended_at_utc=now,
            latency_ms=float(latency_ms),
            stdout=stdout,
            stderr="",
            stdout_sha256=_sha256_text(stdout),
            outputs=out,
            tokens_used=int(tokens_used),
            succeeded=(exit_code_int == 0),
            attempt=1,
        )
        self.steps.append(step)
        return step

    def record_assertion(
        self,
        name: str,
        passed: bool,
        *,
        details: dict[str, Any] | None = None,
    ) -> RecordedStep:
        now = _utc_now_iso()
        ok = bool(passed)
        out = copy.deepcopy(details) if details is not None else {}
        out["passed"] = ok
        step = RecordedStep(
            step_index=self._next_step_index(),
            step_kind="assertion",
            modality="assertion",
            action=str(name),
            params={
                "name": str(name),
                "passed": ok,
                "details": copy.deepcopy(details) if details is not None else {},
            },
            exit_code=0 if ok else 1,
            expected_exit_code=0,
            started_at_utc=now,
            ended_at_utc=now,
            latency_ms=0.0,
            stdout="",
            stderr="" if ok else f"Assertion failed: {name}",
            stdout_sha256=_sha256_text(""),
            outputs=out,
            tokens_used=0,
            succeeded=ok,
            attempt=1,
        )
        self.steps.append(step)
        return step

    def finish(
        self,
        *,
        verified: bool | None = None,
        outputs: dict[str, Any] | None = None,
        abstained: bool = False,
        total_latency_ms: float | None = None,
    ) -> RecordedTrajectory:
        if self._finished and self._trajectory is not None:
            return self._trajectory

        ended_utc = _utc_now_iso()
        if total_latency_ms is None:
            computed_latency_ms = round((time.perf_counter() - self._start_perf) * 1000.0, 3)
        else:
            computed_latency_ms = round(
                _validate_finite_non_negative_float(total_latency_ms, "total_latency_ms"),
                3,
            )
        total_tokens = sum(int(s.tokens_used) for s in self.steps)

        assertions = [s for s in self.steps if s.step_kind == "assertion"]
        if assertions:
            assertions_total = len(assertions)
            assertions_passed = sum(1 for a in assertions if a.succeeded)
        else:
            assertions_total = len(self.steps)
            assertions_passed = sum(1 for s in self.steps if s.succeeded)

        all_succeeded = all(s.succeeded for s in self.steps) if self.steps else False
        overall_exit_code = 0 if all_succeeded else 1
        if verified is None:
            is_verified = (
                bool(all_succeeded)
                and not abstained
                and assertions_total > 0
                and assertions_passed == assertions_total
            )
        else:
            is_verified = bool(verified)

        verification_core = {
            "verified": is_verified,
            "exit_code": overall_exit_code,
            "assertions_passed": assertions_passed,
            "assertions_total": assertions_total,
            "abstained": bool(abstained),
        }
        receipt_hash = _compute_receipt_hash(
            self.trajectory_id, self.workflow_name, self.steps, verification_core
        )
        receipt = VerificationReceipt(
            verified=is_verified,
            exit_code=overall_exit_code,
            assertions_passed=assertions_passed,
            assertions_total=assertions_total,
            abstained=bool(abstained),
            receipt_hash=receipt_hash,
        )

        merged_outputs: dict[str, Any] = {}
        if outputs is not None:
            merged_outputs = copy.deepcopy(outputs)
        elif self.steps:
            for s in self.steps:
                if s.outputs:
                    merged_outputs.update(copy.deepcopy(s.outputs))

        trajectory = RecordedTrajectory(
            trajectory_id=self.trajectory_id,
            workflow_name=self.workflow_name,
            inputs=copy.deepcopy(self.inputs),
            steps=list(self.steps),
            outputs=merged_outputs,
            verification=receipt,
            provenance=self.provenance,
            source_tier=self.source_tier,
            started_at_utc=self.started_at_utc,
            ended_at_utc=ended_utc,
            total_latency_ms=computed_latency_ms,
            total_tokens=total_tokens,
            timestamp_utc=ended_utc,
        )

        atomic_append_jsonl(self.wal_path, _redact_obj(trajectory.to_dict()))
        self._finished = True
        self._trajectory = trajectory
        return trajectory


def _session_file_path(session_dir: Path | str, session_id: str) -> Path:
    return Path(session_dir) / f"{session_id}.session.json"


def _load_session_data(session_dir: Path | str, session_id: str) -> dict[str, Any]:
    path = _session_file_path(session_dir, session_id)
    if not path.exists():
        raise FileNotFoundError(f"Recording session not found: {path}")
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def _save_session_data(
    session_dir: Path | str, session_id: str, data: dict[str, Any]
) -> Path:
    path = _session_file_path(session_dir, session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    redacted = _redact_obj(data)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(redacted, fh, indent=2, sort_keys=True, allow_nan=False, default=str)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return path


def start_session(
    workflow_name: str,
    *,
    session_dir: Path | str,
    wal_path: Path | str,
    inputs: dict[str, Any] | None = None,
    provenance: str = PROVENANCE_LIVE,
) -> dict[str, Any]:
    """Start a multi-step CLI recording session persisted to ``session_dir``."""
    if provenance not in VALID_PROVENANCES:
        raise ValueError(
            f"Invalid provenance {provenance!r}; expected one of {sorted(VALID_PROVENANCES)}"
        )
    session_id = f"sess-{uuid.uuid4().hex[:12]}"
    data: dict[str, Any] = {
        "session_id": session_id,
        "trajectory_id": f"traj-{uuid.uuid4().hex[:12]}",
        "workflow_name": str(workflow_name),
        "wal_path": str(wal_path),
        "inputs": copy.deepcopy(inputs) if inputs is not None else {},
        "provenance": provenance,
        "source_tier": "system2_llm",
        "started_at_utc": _utc_now_iso(),
        "steps": [],
    }
    _save_session_data(session_dir, session_id, data)
    return data


def append_session_step(
    session_id: str,
    *,
    session_dir: Path | str,
    argv: Sequence[str],
    cwd: Path | str | None = None,
    timeout_s: float = 60.0,
    expected_exit_code: int = 0,
    tokens_used: int = 0,
) -> RecordedStep:
    """Execute a shell step and append it to an active recording session."""
    data = _load_session_data(session_dir, session_id)
    recorder = TrajectoryRecorder(
        workflow_name=data["workflow_name"],
        wal_path=data["wal_path"],
        inputs=data.get("inputs"),
        provenance=data.get("provenance", PROVENANCE_LIVE),
        source_tier=data.get("source_tier", "system2_llm"),
        trajectory_id=data.get("trajectory_id"),
    )
    recorder.steps = [RecordedStep.from_dict(s) for s in data.get("steps") or []]
    step = recorder.run_shell(
        argv,
        cwd=cwd,
        timeout_s=timeout_s,
        expected_exit_code=expected_exit_code,
        tokens_used=tokens_used,
    )
    data["steps"] = [s.to_dict() for s in recorder.steps]
    _save_session_data(session_dir, session_id, data)
    return step


def finish_session(
    session_id: str,
    *,
    session_dir: Path | str,
    verified: bool | None = None,
) -> RecordedTrajectory:
    """Finalize a multi-step recording session and append it to the WAL."""
    data = _load_session_data(session_dir, session_id)
    recorder = TrajectoryRecorder(
        workflow_name=data["workflow_name"],
        wal_path=data["wal_path"],
        inputs=data.get("inputs"),
        provenance=data.get("provenance", PROVENANCE_LIVE),
        source_tier=data.get("source_tier", "system2_llm"),
        trajectory_id=data.get("trajectory_id"),
    )
    recorder.started_at_utc = data.get("started_at_utc", recorder.started_at_utc)
    recorder.steps = [RecordedStep.from_dict(s) for s in data.get("steps") or []]
    step_sum_ms = sum(max(0.0, float(s.latency_ms)) for s in recorder.steps)
    wall_ms = 0.0
    started_dt = _parse_iso_utc(str(recorder.started_at_utc or ""))
    ended_dt = _parse_iso_utc(_utc_now_iso())
    if started_dt is not None and ended_dt is not None:
        wall_ms = max(0.0, (ended_dt - started_dt).total_seconds() * 1000.0)
    total_latency_ms = round(max(wall_ms, step_sum_ms), 3)
    trajectory = recorder.finish(verified=verified, total_latency_ms=total_latency_ms)
    session_path = _session_file_path(session_dir, session_id)
    try:
        session_path.unlink(missing_ok=True)
    except OSError:
        pass
    return trajectory
