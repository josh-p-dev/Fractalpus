"""Native Work Market Portal with hash-chained event log, TTL fencing, and HEAD-SHA merge guard.

Pure stdlib + repo helpers:
- Owned-glob normalization & overlap detection via ``fractalpus.board_cells.glob_overlap``.
- Silent Windows subprocess invocation via ``fractalpus.subprocess_utils``.
- Fail-open DecisionContractV1 / DecisionEffectV1 telemetry via ``fractalpus.octopus_ledger.emitter``.
- Native ``fractalpus-native board-ship`` dispatch portal with 100% deterministic Python parity fallback.

No concurrency caps are invented in this module.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from fractalpus.board_cells.glob_overlap import globs_may_overlap, normalize_owned_glob
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

SCHEMA_VERSION = "NativeWorkMarketStateV1"
GENESIS_PREV_HASH = "0" * 64
ORGAN_ID = "fractalpus.board_cells.native_work_market_portal"

EVENT_TASK_POSTED = "TASK_POSTED"
EVENT_BID_SUBMITTED = "BID_SUBMITTED"
EVENT_LEASE_GRANTED = "LEASE_GRANTED"
EVENT_LEASE_HEARTBEAT = "LEASE_HEARTBEAT"
EVENT_HEAD_SHA_VERIFIED = "HEAD_SHA_VERIFIED"
EVENT_MERGED = "MERGED"
EVENT_LEASE_EXPIRED_REQUEUED = "LEASE_EXPIRED_REQUEUED"

EVENT_TYPES: tuple[str, ...] = (
    EVENT_TASK_POSTED,
    EVENT_BID_SUBMITTED,
    EVENT_LEASE_GRANTED,
    EVENT_LEASE_HEARTBEAT,
    EVENT_HEAD_SHA_VERIFIED,
    EVENT_MERGED,
    EVENT_LEASE_EXPIRED_REQUEUED,
)
_EVENT_TYPE_SET: frozenset[str] = frozenset(EVENT_TYPES)

REQUIRED_EVENT_FIELDS: tuple[str, ...] = (
    "seq",
    "event_type",
    "timestamp_utc",
    "prev_hash",
    "event_hash",
    "payload",
)

_HEX_SHA_RE = re.compile(r"^[0-9a-f]{7,64}$")
_UNSUPPORTED_MARKERS: tuple[str, ...] = (
    "unknown subcommand",
    "unrecognized",
    "not implemented",
    "unsupported",
)

DEFAULT_OPS_LOG_FILENAME = "work_market_events.jsonl"


class WorkMarketError(ValueError):
    """Fail-closed domain or integrity error for the Native Work Market Portal."""

    def __init__(
        self,
        message: str,
        *,
        reason_code: str = "WORK_MARKET_ERROR",
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.reason_code = reason_code
        self.detail: dict[str, Any] = dict(detail) if detail else {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": False,
            "reason_code": self.reason_code,
            "error": str(self),
            "detail": self.detail,
        }


# ---------------------------------------------------------------------------
# Time & Validation Helpers
# ---------------------------------------------------------------------------


_LOG_LOCKS_GUARD = threading.Lock()
_LOG_LOCKS: dict[str, threading.RLock] = {}


def _get_thread_lock(log_path: Path) -> threading.RLock:
    key = os.path.normcase(str(log_path.resolve()))
    with _LOG_LOCKS_GUARD:
        lock = _LOG_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _LOG_LOCKS[key] = lock
        return lock


@contextmanager
def _log_file_lock(log_path: Path) -> Iterator[None]:
    """Serialize mutating operations across threads and processes for one event log."""
    lock_path = log_path.parent / f"{log_path.name}.lock"
    tlock = _get_thread_lock(log_path)
    with tlock:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+b") as fh:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                if fh.seek(0, os.SEEK_END) == 0:
                    fh.write(b"\0")
                    fh.flush()
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
                try:
                    yield
                finally:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _utc_now(now: datetime | str | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, datetime):
        if now.tzinfo is None:
            return now.replace(tzinfo=timezone.utc)
        return now.astimezone(timezone.utc)
    if isinstance(now, str):
        raw = now.strip()
        if not raw:
            raise WorkMarketError(
                "Timestamp string must not be empty.",
                reason_code="INVALID_TIMESTAMP",
            )
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(raw)
        except ValueError as exc:
            raise WorkMarketError(
                f"Invalid ISO-8601 timestamp {now!r}: {exc}",
                reason_code="INVALID_TIMESTAMP",
                detail={"value": now},
            ) from exc
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    raise WorkMarketError(
        f"Invalid timestamp value type: {type(now).__name__}",
        reason_code="INVALID_TIMESTAMP",
    )


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_utc(value: str) -> datetime:
    return _utc_now(value)


def _require_non_empty_str(value: Any, field_name: str, *, reason_code: str = "INVALID_INPUT") -> str:
    if not isinstance(value, str) or not value.strip():
        raise WorkMarketError(
            f"{field_name} must be a non-empty string.",
            reason_code=reason_code,
            detail={"field": field_name},
        )
    return value.strip()


def _normalize_finite_number(
    value: Any,
    field_name: str,
    *,
    reason_code: str = "INVALID_NUMERIC",
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise WorkMarketError(
            f"{field_name} must be a finite number, got {type(value).__name__}.",
            reason_code=reason_code,
            detail={"field": field_name, "value": repr(value)},
        )
    num = float(value)
    if not math.isfinite(num):
        raise WorkMarketError(
            f"{field_name} must be finite (NaN/Inf rejected), got {value!r}.",
            reason_code=reason_code,
            detail={"field": field_name, "value": repr(value)},
        )
    return num


def _normalize_ttl_seconds(ttl_seconds: float | int) -> float:
    val = _normalize_finite_number(ttl_seconds, "ttl_seconds", reason_code="INVALID_TTL")
    if val <= 0.0:
        raise WorkMarketError(
            f"ttl_seconds must be > 0, got {ttl_seconds!r}.",
            reason_code="INVALID_TTL",
        )
    return val


def normalize_head_sha(sha: Any, *, field_name: str = "head_sha") -> str:
    """Validate and normalize a git commit SHA (7..64 lowercase hex chars)."""
    if not isinstance(sha, str) or not sha.strip():
        raise WorkMarketError(
            f"{field_name} must be a non-empty hexadecimal SHA string (7..64 chars).",
            reason_code="INVALID_HEAD_SHA",
            detail={"field": field_name, "value": sha},
        )
    norm = sha.strip().lower()
    if not _HEX_SHA_RE.match(norm):
        raise WorkMarketError(
            f"{field_name} {sha!r} is not a valid hexadecimal SHA (7..64 hex chars).",
            reason_code="INVALID_HEAD_SHA",
            detail={"field": field_name, "value": sha},
        )
    return norm


def normalize_glob_list(owned_globs: list[str] | tuple[str, ...] | set[str]) -> list[str]:
    """Validate and deduplicate repo-relative owned globs using repo helper."""
    if not isinstance(owned_globs, (list, tuple, set)):
        raise WorkMarketError(
            "owned_globs must be a sequence of repo-relative glob strings.",
            reason_code="INVALID_OWNED_GLOBS",
        )
    result: list[str] = []
    seen: set[str] = set()
    for raw in owned_globs:
        try:
            norm = normalize_owned_glob(raw)
        except ValueError as exc:
            raise WorkMarketError(
                str(exc),
                reason_code="INVALID_OWNED_GLOB",
                detail={"raw_glob": raw},
            ) from exc
        key = norm.lower()
        if key not in seen:
            seen.add(key)
            result.append(norm)
    if not result:
        raise WorkMarketError(
            "owned_globs must contain at least one valid repo-relative glob.",
            reason_code="INVALID_OWNED_GLOBS",
        )
    return result


def resolve_default_log_path(ops_dir: str | Path | None = None) -> Path:
    """Resolve the default work-market JSONL event log path, honoring ``FRACTALPUS_OPS_DIR``."""
    env_ops = os.environ.get("FRACTALPUS_OPS_DIR")
    if env_ops:
        return Path(env_ops) / DEFAULT_OPS_LOG_FILENAME
    if ops_dir is not None:
        return Path(ops_dir) / DEFAULT_OPS_LOG_FILENAME
    return Path(".ops") / DEFAULT_OPS_LOG_FILENAME


# ---------------------------------------------------------------------------
# Hash-Chained Append-Only JSONL Event Log
# ---------------------------------------------------------------------------


def _canonical_json(data: Any) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def compute_event_hash(event_without_hash: dict[str, Any]) -> str:
    """Compute SHA-256 hex digest over canonical JSON of an event excluding ``event_hash``."""
    if not isinstance(event_without_hash, dict):
        raise TypeError(f"event_without_hash must be a dict, got {type(event_without_hash).__name__}.")
    clean = {k: v for k, v in event_without_hash.items() if k != "event_hash"}
    return hashlib.sha256(_canonical_json(clean).encode("utf-8")).hexdigest()


def verify_chain(events: list[Any], *, fail_closed: bool = False) -> dict[str, Any]:
    """Verify hash-chain integrity across an in-memory sequence of event dicts."""
    errors: list[dict[str, Any]] = []
    expected_seq = 1
    expected_prev = GENESIS_PREV_HASH
    head_seq = 0
    head_hash = GENESIS_PREV_HASH

    for idx, event in enumerate(events):
        line_no = idx + 1
        if not isinstance(event, dict):
            errors.append(
                {
                    "index": idx,
                    "line": line_no,
                    "reason": "NON_OBJECT_EVENT",
                    "detail": f"Expected JSON object, got {type(event).__name__}.",
                }
            )
            continue

        missing = [field for field in REQUIRED_EVENT_FIELDS if field not in event]
        if missing:
            errors.append(
                {
                    "index": idx,
                    "line": line_no,
                    "reason": "MISSING_REQUIRED_FIELDS",
                    "missing": missing,
                }
            )
            continue

        seq = event["seq"]
        event_type = event["event_type"]
        timestamp_utc = event["timestamp_utc"]
        prev_hash = event["prev_hash"]
        event_hash = event["event_hash"]
        payload = event["payload"]

        if isinstance(seq, bool) or not isinstance(seq, int):
            errors.append(
                {
                    "index": idx,
                    "line": line_no,
                    "reason": "INVALID_SEQ_TYPE",
                    "detail": f"seq must be int, got {type(seq).__name__}.",
                }
            )
        elif seq != expected_seq:
            errors.append(
                {
                    "index": idx,
                    "line": line_no,
                    "reason": "SEQUENCE_MISMATCH",
                    "expected_seq": expected_seq,
                    "actual_seq": seq,
                }
            )

        if not isinstance(event_type, str) or event_type not in _EVENT_TYPE_SET:
            errors.append(
                {
                    "index": idx,
                    "line": line_no,
                    "reason": "UNKNOWN_EVENT_TYPE",
                    "event_type": event_type,
                }
            )

        if not isinstance(timestamp_utc, str) or not timestamp_utc.strip():
            errors.append(
                {
                    "index": idx,
                    "line": line_no,
                    "reason": "INVALID_TIMESTAMP",
                    "timestamp_utc": timestamp_utc,
                }
            )

        if not isinstance(payload, dict):
            errors.append(
                {
                    "index": idx,
                    "line": line_no,
                    "reason": "INVALID_PAYLOAD_TYPE",
                    "detail": f"payload must be dict, got {type(payload).__name__}.",
                }
            )

        if prev_hash != expected_prev:
            errors.append(
                {
                    "index": idx,
                    "line": line_no,
                    "reason": "BROKEN_PREV_HASH",
                    "expected_prev_hash": expected_prev,
                    "actual_prev_hash": prev_hash,
                }
            )

        computed = compute_event_hash(event)
        if not isinstance(event_hash, str) or event_hash != computed:
            errors.append(
                {
                    "index": idx,
                    "line": line_no,
                    "reason": "EVENT_HASH_MISMATCH",
                    "expected_event_hash": computed,
                    "actual_event_hash": event_hash,
                }
            )

        if not isinstance(seq, bool) and isinstance(seq, int):
            expected_seq = seq + 1
            head_seq = seq
        else:
            expected_seq += 1
        if isinstance(event_hash, str):
            expected_prev = event_hash
            head_hash = event_hash

    result = {
        "ok": len(errors) == 0,
        "event_count": len(events),
        "head_seq": head_seq,
        "head_hash": head_hash,
        "errors": errors,
    }
    if fail_closed and not result["ok"]:
        raise WorkMarketError(
            f"Event hash-chain verification failed with {len(errors)} error(s).",
            reason_code="CHAIN_INTEGRITY_ERROR",
            detail=result,
        )
    return result


def _parse_jsonl_file(log_path: str | Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Read raw JSONL file returning ``(parsed_events, parse_errors)``."""
    path = Path(log_path)
    if not path.exists():
        return [], []
    events: list[dict[str, Any]] = []
    parse_errors: list[dict[str, Any]] = []
    text = path.read_text(encoding="utf-8")
    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            parse_errors.append(
                {
                    "line": line_no,
                    "reason": "INVALID_JSON",
                    "detail": str(exc),
                }
            )
            continue
        if not isinstance(obj, dict):
            parse_errors.append(
                {
                    "line": line_no,
                    "reason": "NON_OBJECT_LINE",
                    "detail": f"Expected JSON object, got {type(obj).__name__}.",
                }
            )
            continue
        events.append(obj)
    return events, parse_errors


def verify_log_chain(log_path: str | Path, *, fail_closed: bool = False) -> dict[str, Any]:
    """Verify JSONL syntax and hash-chain integrity of an event log file."""
    events, parse_errors = _parse_jsonl_file(log_path)
    chain_result = verify_chain(events, fail_closed=False)
    all_errors = [*parse_errors, *chain_result["errors"]]
    result = {
        "ok": len(all_errors) == 0,
        "event_count": len(events),
        "head_seq": chain_result["head_seq"],
        "head_hash": chain_result["head_hash"],
        "errors": all_errors,
        "log_path": str(log_path),
    }
    if fail_closed and not result["ok"]:
        raise WorkMarketError(
            f"Log chain verification failed for {log_path} with {len(all_errors)} error(s).",
            reason_code="CHAIN_INTEGRITY_ERROR",
            detail=result,
        )
    return result


def read_events(log_path: str | Path, *, verify: bool = True) -> list[dict[str, Any]]:
    """Read events from a JSONL log, failing closed on malformed JSONL (and optionally chain errors)."""
    events, parse_errors = _parse_jsonl_file(log_path)
    if parse_errors:
        raise WorkMarketError(
            f"Malformed JSONL in {log_path}: {len(parse_errors)} invalid line(s).",
            reason_code="MALFORMED_JSONL",
            detail={"log_path": str(log_path), "errors": parse_errors},
        )
    if verify:
        verify_chain(events, fail_closed=True)
    return events


def append_event(log_path: str | Path, event: dict[str, Any]) -> dict[str, Any]:
    """Durably append one hash-chained event dict to ``log_path`` with fsync."""
    path = Path(log_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = _canonical_json(event) + "\n"
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())
    return event


# ---------------------------------------------------------------------------
# Deterministic State Replay (Pure Function — Zero Wall-Clock Calls)
# ---------------------------------------------------------------------------


def replay_events(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Deterministically reconstruct full work-market state purely from ``events``."""
    tasks: dict[str, dict[str, Any]] = {}
    bids: dict[str, list[dict[str, Any]]] = {}
    active_leases: dict[str, dict[str, Any]] = {}
    expired_leases: list[dict[str, Any]] = []
    verified_head_shas: dict[str, dict[str, Any]] = {}
    merged_tasks: dict[str, dict[str, Any]] = {}
    fencing_counter = 0
    head_seq = 0
    head_hash = GENESIS_PREV_HASH

    for idx, event in enumerate(events):
        if not isinstance(event, dict):
            raise WorkMarketError(
                f"Event at index {idx} must be a dict, got {type(event).__name__}.",
                reason_code="INVALID_EVENT",
                detail={"index": idx},
            )
        missing = [field for field in REQUIRED_EVENT_FIELDS if field not in event]
        if missing:
            raise WorkMarketError(
                f"Event at index {idx} is missing required fields: {missing}.",
                reason_code="INVALID_EVENT",
                detail={"index": idx, "missing": missing},
            )
        payload = event["payload"]
        if not isinstance(payload, dict):
            raise WorkMarketError(
                f"Event at index {idx} payload must be a dict.",
                reason_code="INVALID_EVENT",
                detail={"index": idx},
            )
        seq = int(event["seq"])
        event_type = str(event["event_type"])
        ts = str(event["timestamp_utc"])
        ehash = str(event["event_hash"])
        head_seq = seq
        head_hash = ehash

        if event_type == EVENT_TASK_POSTED:
            task_id = str(payload["task_id"])
            tasks[task_id] = {
                "task_id": task_id,
                "title": str(payload["title"]),
                "owned_globs": list(payload["owned_globs"]),
                "description": str(payload.get("description", "")),
                "priority": payload.get("priority", 0),
                "metadata": dict(payload.get("metadata") or {}),
                "status": "OPEN",
                "posted_at": ts,
                "posted_seq": seq,
                "current_fencing_token": None,
                "active_worker_id": None,
                "merged_at": None,
                "merged_head_sha": None,
            }
            bids.setdefault(task_id, [])

        elif event_type == EVENT_BID_SUBMITTED:
            task_id = str(payload["task_id"])
            bids.setdefault(task_id, []).append(
                {
                    "task_id": task_id,
                    "worker_id": str(payload["worker_id"]),
                    "bid_score": payload["bid_score"],
                    "metadata": dict(payload.get("metadata") or {}),
                    "submitted_at": ts,
                    "seq": seq,
                }
            )

        elif event_type == EVENT_LEASE_GRANTED:
            task_id = str(payload["task_id"])
            token = int(payload["fencing_token"])
            if token > fencing_counter:
                fencing_counter = token
            lease = {
                "task_id": task_id,
                "worker_id": str(payload["worker_id"]),
                "fencing_token": token,
                "owned_globs": list(payload["owned_globs"]),
                "ttl_seconds": float(payload["ttl_seconds"]),
                "granted_at": ts,
                "last_heartbeat_at": ts,
                "expires_at": str(payload["expires_at"]),
                "granted_seq": seq,
            }
            active_leases[task_id] = lease
            verified_head_shas.pop(task_id, None)
            if task_id in tasks:
                tasks[task_id]["status"] = "LEASED"
                tasks[task_id]["current_fencing_token"] = token
                tasks[task_id]["active_worker_id"] = lease["worker_id"]

        elif event_type == EVENT_LEASE_HEARTBEAT:
            task_id = str(payload["task_id"])
            token = int(payload["fencing_token"])
            lease = active_leases.get(task_id)
            if lease is not None and int(lease["fencing_token"]) == token:
                lease["last_heartbeat_at"] = ts
                lease["ttl_seconds"] = float(payload["ttl_seconds"])
                lease["expires_at"] = str(payload["expires_at"])

        elif event_type == EVENT_HEAD_SHA_VERIFIED:
            task_id = str(payload["task_id"])
            verified_head_shas[task_id] = {
                "task_id": task_id,
                "approved_head_sha": str(payload["approved_head_sha"]),
                "current_head_sha": str(payload["current_head_sha"]),
                "fencing_token": int(payload["fencing_token"]),
                "verifier_id": str(payload.get("verifier_id", "verifier")),
                "verified_at": ts,
                "seq": seq,
            }

        elif event_type == EVENT_MERGED:
            task_id = str(payload["task_id"])
            merged_sha = str(payload["current_head_sha"])
            token = int(payload["fencing_token"])
            merged_record = {
                "task_id": task_id,
                "fencing_token": token,
                "worker_id": str(payload.get("worker_id", "")),
                "current_head_sha": merged_sha,
                "approved_head_sha": str(payload.get("approved_head_sha", merged_sha)),
                "verifier_id": str(payload.get("verifier_id", "verifier")),
                "owned_globs": list(payload.get("owned_globs") or []),
                "merged_at": ts,
                "seq": seq,
            }
            merged_tasks[task_id] = merged_record
            active_leases.pop(task_id, None)
            if task_id in tasks:
                tasks[task_id]["status"] = "MERGED"
                tasks[task_id]["active_worker_id"] = None
                tasks[task_id]["merged_at"] = ts
                tasks[task_id]["merged_head_sha"] = merged_sha

        elif event_type == EVENT_LEASE_EXPIRED_REQUEUED:
            task_id = str(payload["task_id"])
            prev_lease = active_leases.pop(task_id, None)
            expired_leases.append(
                {
                    "task_id": task_id,
                    "worker_id": str(
                        payload.get("worker_id", prev_lease["worker_id"] if prev_lease else "")
                    ),
                    "fencing_token": int(
                        payload.get(
                            "fencing_token",
                            prev_lease["fencing_token"] if prev_lease else 0,
                        )
                    ),
                    "expired_at": str(payload.get("expired_at", ts)),
                    "requeued_at": ts,
                    "seq": seq,
                }
            )
            verified_head_shas.pop(task_id, None)
            if task_id in tasks and tasks[task_id]["status"] != "MERGED":
                tasks[task_id]["status"] = "OPEN"
                tasks[task_id]["active_worker_id"] = None
                tasks[task_id]["current_fencing_token"] = None

    return {
        "schema_version": SCHEMA_VERSION,
        "event_count": len(events),
        "head_seq": head_seq,
        "head_hash": head_hash,
        "fencing_counter": fencing_counter,
        "tasks": tasks,
        "bids": bids,
        "active_leases": active_leases,
        "expired_leases": expired_leases,
        "verified_head_shas": verified_head_shas,
        "merged_tasks": merged_tasks,
    }


def replay_log(log_path: str | Path, *, verify_chain_integrity: bool = True) -> dict[str, Any]:
    """Read and deterministically replay a JSONL event log file."""
    events = read_events(log_path, verify=verify_chain_integrity)
    return replay_events(events)


# ---------------------------------------------------------------------------
# Native `fractalpus-native board-ship` Dispatch Portal + Python Fallback
# ---------------------------------------------------------------------------


def discover_native_binary() -> str | None:
    """Locate ``fractalpus-native`` binary via ``FRACTALPUS_NATIVE_BIN`` or ``PATH``."""
    env_bin = os.environ.get("FRACTALPUS_NATIVE_BIN", "").strip()
    if env_bin:
        candidate = Path(env_bin)
        if candidate.is_file():
            return str(candidate)
        resolved = shutil.which(env_bin)
        if resolved:
            return resolved
        return None
    return shutil.which("fractalpus-native")


def _looks_unsupported_subcommand(stderr: str, stdout: str) -> bool:
    combined = f"{stderr}\n{stdout}".lower()
    return any(marker in combined for marker in _UNSUPPORTED_MARKERS)


def dispatch_native_board_ship(
    subcommand: str,
    args: list[str] | tuple[str, ...] = (),
    *,
    timeout_seconds: float = 10.0,
) -> dict[str, Any]:
    """Invoke ``fractalpus-native board-ship <subcommand> <args...>`` expecting JSON output.

    Returns a structured dict with ``backend="native"`` on valid JSON exit 0, or
    ``ok=False, fallback_required=True`` with a reason code when absent, failing,
    timing out, returning invalid JSON, or reporting an unsupported subcommand.
    """
    binary = discover_native_binary()
    if not binary:
        return {
            "ok": False,
            "backend": "python_parity_fallback",
            "fallback_required": True,
            "reason": "NATIVE_BINARY_ABSENT",
            "subcommand": subcommand,
        }

    cmd = [binary, "board-ship", subcommand, *[str(a) for a in args]]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "backend": "python_parity_fallback",
            "fallback_required": True,
            "reason": "NATIVE_TIMEOUT",
            "binary": binary,
            "subcommand": subcommand,
        }
    except OSError as exc:
        return {
            "ok": False,
            "backend": "python_parity_fallback",
            "fallback_required": True,
            "reason": "NATIVE_OS_ERROR",
            "error": str(exc),
            "binary": binary,
            "subcommand": subcommand,
        }

    if proc.returncode != 0:
        reason = (
            "NATIVE_UNSUPPORTED_SUBCOMMAND"
            if _looks_unsupported_subcommand(proc.stderr or "", proc.stdout or "")
            else "NATIVE_NONZERO_EXIT"
        )
        return {
            "ok": False,
            "backend": "python_parity_fallback",
            "fallback_required": True,
            "reason": reason,
            "returncode": proc.returncode,
            "stderr": (proc.stderr or "").strip(),
            "binary": binary,
            "subcommand": subcommand,
        }

    raw_out = (proc.stdout or "").strip()
    if not raw_out:
        return {
            "ok": False,
            "backend": "python_parity_fallback",
            "fallback_required": True,
            "reason": "NATIVE_EMPTY_OUTPUT",
            "binary": binary,
            "subcommand": subcommand,
        }

    try:
        payload = json.loads(raw_out)
    except json.JSONDecodeError as exc:
        return {
            "ok": False,
            "backend": "python_parity_fallback",
            "fallback_required": True,
            "reason": "NATIVE_INVALID_JSON",
            "error": str(exc),
            "binary": binary,
            "subcommand": subcommand,
        }

    if not isinstance(payload, dict):
        return {
            "ok": False,
            "backend": "python_parity_fallback",
            "fallback_required": True,
            "reason": "NATIVE_NON_OBJECT_JSON",
            "binary": binary,
            "subcommand": subcommand,
        }

    return {
        "ok": True,
        "backend": "native",
        "fallback_required": False,
        "binary": binary,
        "subcommand": subcommand,
        "payload": payload,
    }


def run_board_ship_portal(
    subcommand: str,
    args: list[str] | tuple[str, ...] = (),
    *,
    fallback_fn: Callable[[], dict[str, Any]] | None = None,
    timeout_seconds: float = 10.0,
) -> dict[str, Any]:
    """Dispatch to native ``board-ship`` portal and fall back cleanly to Python parity."""
    native_res = dispatch_native_board_ship(
        subcommand,
        args,
        timeout_seconds=timeout_seconds,
    )
    if native_res["ok"]:
        return {
            "ok": True,
            "backend": "native",
            "subcommand": subcommand,
            "binary": native_res["binary"],
            "payload": native_res["payload"],
        }

    fallback_payload = fallback_fn() if fallback_fn is not None else {}
    return {
        "ok": True,
        "backend": "python_parity_fallback",
        "subcommand": subcommand,
        "fallback_reason": native_res.get("reason", "NATIVE_UNAVAILABLE"),
        "payload": fallback_payload,
    }


def check_glob_overlap_portal(
    glob_a: str,
    glob_b: str,
    *,
    timeout_seconds: float = 5.0,
) -> dict[str, Any]:
    """Check glob overlap via native ``board-ship glob-overlap`` portal with Python parity fallback."""
    try:
        norm_a = normalize_owned_glob(glob_a)
        norm_b = normalize_owned_glob(glob_b)
    except ValueError as exc:
        raise WorkMarketError(
            str(exc),
            reason_code="INVALID_OWNED_GLOB",
            detail={"glob_a": glob_a, "glob_b": glob_b},
        ) from exc

    native_res = dispatch_native_board_ship(
        "glob-overlap",
        ["--", norm_a, norm_b],
        timeout_seconds=timeout_seconds,
    )
    if native_res["ok"] and isinstance(native_res["payload"].get("overlaps"), bool):
        return {
            "ok": True,
            "backend": "native",
            "glob_a": norm_a,
            "glob_b": norm_b,
            "overlaps": bool(native_res["payload"]["overlaps"]),
            "binary": native_res["binary"],
        }

    overlaps = globs_may_overlap(norm_a, norm_b)
    return {
        "ok": True,
        "backend": "python_parity_fallback",
        "fallback_reason": (
            native_res.get("reason", "NATIVE_UNAVAILABLE")
            if not native_res["ok"]
            else "NATIVE_MISSING_OVERLAPS_FIELD"
        ),
        "glob_a": norm_a,
        "glob_b": norm_b,
        "overlaps": overlaps,
    }


# ---------------------------------------------------------------------------
# DecisionContractV1 / DecisionEffectV1 Telemetry (Fail-Open)
# ---------------------------------------------------------------------------


def emit_work_market_telemetry(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
    organ_id: str = ORGAN_ID,
) -> dict[str, Any]:
    """Build DecisionContractV1/DecisionEffectV1 and emit fail-open via octopus_ledger."""
    contract: dict[str, Any] = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect: dict[str, Any] = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 0 if effective else 1,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    receipt: dict[str, Any] | None = None
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
        receipt = record_organ_activation(
            organ_id,
            phase=f"work_market:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        receipt = None
    return {
        "decision_contract": contract,
        "decision_effect": effect,
        "receipt": receipt,
    }


# ---------------------------------------------------------------------------
# WorkMarketEngine
# ---------------------------------------------------------------------------


class WorkMarketEngine:
    """Append-only hash-chained Work Market engine with TTL fencing & HEAD-SHA merge gate."""

    def __init__(self, log_path: str | Path | None = None) -> None:
        self.log_path: Path = Path(log_path) if log_path is not None else resolve_default_log_path()

    @property
    def portal_backend(self) -> str:
        """Report current portal backend provenance (``native`` or ``python_parity_fallback``)."""
        probe = dispatch_native_board_ship("status", [], timeout_seconds=5.0)
        return "native" if probe["ok"] else "python_parity_fallback"

    def _load_state(self, *, verify: bool = True) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        events = read_events(self.log_path, verify=verify)
        state = replay_events(events)
        return events, state

    def _append_new_event(
        self,
        event_type: str,
        payload: dict[str, Any],
        *,
        state: dict[str, Any],
        timestamp: datetime,
    ) -> dict[str, Any]:
        if event_type not in _EVENT_TYPE_SET:
            raise WorkMarketError(
                f"Unknown event type: {event_type!r}.",
                reason_code="UNKNOWN_EVENT_TYPE",
            )
        seq = int(state["head_seq"]) + 1
        prev_hash = str(state["head_hash"])
        event_without_hash: dict[str, Any] = {
            "seq": seq,
            "event_type": event_type,
            "timestamp_utc": _format_utc(timestamp),
            "prev_hash": prev_hash,
            "payload": payload,
        }
        event_hash = compute_event_hash(event_without_hash)
        event = {**event_without_hash, "event_hash": event_hash}
        append_event(self.log_path, event)
        return event

    def _is_lease_expired(self, lease: dict[str, Any], at_time: datetime) -> bool:
        return at_time >= _parse_utc(str(lease["expires_at"]))

    def post_task(
        self,
        task_id: str,
        title: str,
        owned_globs: list[str] | tuple[str, ...] | set[str],
        *,
        description: str = "",
        priority: int | float = 0,
        metadata: dict[str, Any] | None = None,
        now: datetime | str | None = None,
    ) -> dict[str, Any]:
        tid = _require_non_empty_str(task_id, "task_id")
        clean_title = _require_non_empty_str(title, "title")
        norm_globs = normalize_glob_list(owned_globs)
        clean_priority = _normalize_finite_number(priority, "priority")
        ts = _utc_now(now)

        with _log_file_lock(self.log_path):
            _, state = self._load_state(verify=True)
            if tid in state["tasks"]:
                raise WorkMarketError(
                    f"Task {tid!r} already exists.",
                    reason_code="DUPLICATE_TASK",
                    detail={"task_id": tid},
                )

            payload = {
                "task_id": tid,
                "title": clean_title,
                "owned_globs": norm_globs,
                "description": str(description or ""),
                "priority": clean_priority,
                "metadata": dict(metadata or {}),
            }
            return self._append_new_event(EVENT_TASK_POSTED, payload, state=state, timestamp=ts)

    def submit_bid(
        self,
        task_id: str,
        worker_id: str,
        bid_score: float | int,
        *,
        metadata: dict[str, Any] | None = None,
        now: datetime | str | None = None,
    ) -> dict[str, Any]:
        tid = _require_non_empty_str(task_id, "task_id")
        wid = _require_non_empty_str(worker_id, "worker_id")
        clean_score = _normalize_finite_number(bid_score, "bid_score", reason_code="INVALID_BID_SCORE")
        ts = _utc_now(now)
        with _log_file_lock(self.log_path):
            _, state = self._load_state(verify=True)
            task = state["tasks"].get(tid)
            if task is None:
                raise WorkMarketError(
                    f"Task {tid!r} not found.",
                    reason_code="TASK_NOT_FOUND",
                    detail={"task_id": tid},
                )
            if task["status"] == "MERGED":
                raise WorkMarketError(
                    f"Task {tid!r} is already MERGED.",
                    reason_code="TASK_ALREADY_MERGED",
                    detail={"task_id": tid},
                )
            payload = {
                "task_id": tid,
                "worker_id": wid,
                "bid_score": clean_score,
                "metadata": dict(metadata or {}),
            }
            return self._append_new_event(EVENT_BID_SUBMITTED, payload, state=state, timestamp=ts)

    def _reap_expired_leases_unlocked(
        self,
        state: dict[str, Any],
        ts: datetime,
    ) -> list[dict[str, Any]]:
        reaped: list[dict[str, Any]] = []
        for task_id in sorted(list(state["active_leases"].keys())):
            lease = state["active_leases"][task_id]
            if self._is_lease_expired(lease, ts):
                payload = {
                    "task_id": task_id,
                    "worker_id": lease["worker_id"],
                    "fencing_token": int(lease["fencing_token"]),
                    "expired_at": lease["expires_at"],
                }
                event = self._append_new_event(
                    EVENT_LEASE_EXPIRED_REQUEUED,
                    payload,
                    state=state,
                    timestamp=ts,
                )
                state["head_seq"] = event["seq"]
                state["head_hash"] = event["event_hash"]
                state["active_leases"].pop(task_id, None)
                state["verified_head_shas"].pop(task_id, None)
                if task_id in state["tasks"] and state["tasks"][task_id]["status"] != "MERGED":
                    state["tasks"][task_id]["status"] = "OPEN"
                    state["tasks"][task_id]["active_worker_id"] = None
                    state["tasks"][task_id]["current_fencing_token"] = None
                reaped.append(event)
        return reaped

    def reap_expired_leases(self, *, now: datetime | str | None = None) -> list[dict[str, Any]]:
        """Emit ``LEASE_EXPIRED_REQUEUED`` for every active lease expired at ``now``."""
        ts = _utc_now(now)
        with _log_file_lock(self.log_path):
            _, state = self._load_state(verify=True)
            return self._reap_expired_leases_unlocked(state, ts)

    def claim_task(
        self,
        task_id: str,
        worker_id: str,
        *,
        ttl_seconds: float = 300.0,
        bid_score: float | int | None = None,
        metadata: dict[str, Any] | None = None,
        now: datetime | str | None = None,
        reap_expired: bool = True,
    ) -> dict[str, Any]:
        tid = _require_non_empty_str(task_id, "task_id")
        wid = _require_non_empty_str(worker_id, "worker_id")
        ttl = _normalize_ttl_seconds(ttl_seconds)
        clean_bid_score = (
            _normalize_finite_number(bid_score, "bid_score", reason_code="INVALID_BID_SCORE")
            if bid_score is not None
            else None
        )
        ts = _utc_now(now)

        with _log_file_lock(self.log_path):
            _, state = self._load_state(verify=True)
            if reap_expired:
                self._reap_expired_leases_unlocked(state, ts)

            task = state["tasks"].get(tid)
            if task is None:
                raise WorkMarketError(
                    f"Task {tid!r} not found.",
                    reason_code="TASK_NOT_FOUND",
                    detail={"task_id": tid},
                )
            if task["status"] == "MERGED":
                raise WorkMarketError(
                    f"Task {tid!r} is already MERGED.",
                    reason_code="TASK_ALREADY_MERGED",
                    detail={"task_id": tid},
                )

            existing = state["active_leases"].get(tid)
            if existing is not None:
                is_expired = self._is_lease_expired(existing, ts)
                raise WorkMarketError(
                    f"POACH_REJECTED: Task {tid!r} already has active lease held by {existing['worker_id']!r} "
                    f"(fencing_token={existing['fencing_token']}"
                    f"{', expired_unreaped=True' if is_expired else ''}).",
                    reason_code="GLOB_COLLISION",
                    detail={
                        "poach_rejected": True,
                        "task_id": tid,
                        "holder": existing["worker_id"],
                        "fencing_token": existing["fencing_token"],
                        "expired_unreaped": is_expired,
                    },
                )

            task_globs = list(task["owned_globs"])
            portal_backends: set[str] = set()
            for other_tid in sorted(state["active_leases"].keys()):
                if other_tid == tid:
                    continue
                other_lease = state["active_leases"][other_tid]
                is_other_expired = self._is_lease_expired(other_lease, ts)
                for ga in task_globs:
                    for gb in other_lease["owned_globs"]:
                        check = check_glob_overlap_portal(ga, gb)
                        portal_backends.add(check["backend"])
                        if check["overlaps"]:
                            raise WorkMarketError(
                                f"POACH_REJECTED: Glob collision between task {tid!r} ({ga}) and "
                                f"active lease on task {other_tid!r} ({gb}, holder={other_lease['worker_id']!r}"
                                f"{', expired_unreaped=True' if is_other_expired else ''}).",
                                reason_code="GLOB_COLLISION",
                                detail={
                                    "poach_rejected": True,
                                    "task_id": tid,
                                    "glob_a": ga,
                                    "conflicting_task_id": other_tid,
                                    "glob_b": gb,
                                    "holder": other_lease["worker_id"],
                                    "backend": check["backend"],
                                    "expired_unreaped": is_other_expired,
                                },
                            )

            bid_event: dict[str, Any] | None = None
            if clean_bid_score is not None:
                bid_payload = {
                    "task_id": tid,
                    "worker_id": wid,
                    "bid_score": clean_bid_score,
                    "metadata": dict(metadata or {}),
                }
                bid_event = self._append_new_event(
                    EVENT_BID_SUBMITTED,
                    bid_payload,
                    state=state,
                    timestamp=ts,
                )
                state["head_seq"] = bid_event["seq"]
                state["head_hash"] = bid_event["event_hash"]

            new_token = int(state["fencing_counter"]) + 1
            expires_at = _format_utc(ts + timedelta(seconds=ttl))
            lease_payload = {
                "task_id": tid,
                "worker_id": wid,
                "fencing_token": new_token,
                "owned_globs": task_globs,
                "ttl_seconds": ttl,
                "expires_at": expires_at,
            }
            lease_event = self._append_new_event(
                EVENT_LEASE_GRANTED,
                lease_payload,
                state=state,
                timestamp=ts,
            )
            backend_used = (
                "native" if portal_backends == {"native"} else "python_parity_fallback"
            )
            return {
                **lease_event,
                "fencing_token": new_token,
                "expires_at": expires_at,
                "backend": backend_used,
                "bid_event": bid_event,
            }

    def heartbeat_lease(
        self,
        task_id: str,
        *,
        fencing_token: int,
        worker_id: str | None = None,
        ttl_seconds: float | None = None,
        now: datetime | str | None = None,
    ) -> dict[str, Any]:
        tid = _require_non_empty_str(task_id, "task_id")
        ts = _utc_now(now)
        if isinstance(fencing_token, bool) or not isinstance(fencing_token, int) or fencing_token <= 0:
            raise WorkMarketError(
                f"fencing_token must be a positive integer, got {fencing_token!r}.",
                reason_code="STALE_FENCING_TOKEN",
            )

        with _log_file_lock(self.log_path):
            _, state = self._load_state(verify=True)
            if tid not in state["tasks"]:
                raise WorkMarketError(
                    f"Task {tid!r} not found.",
                    reason_code="TASK_NOT_FOUND",
                    detail={"task_id": tid},
                )
            lease = state["active_leases"].get(tid)
            if lease is None:
                raise WorkMarketError(
                    f"No active lease for task {tid!r} (fencing_token={fencing_token} is stale).",
                    reason_code="STALE_FENCING_TOKEN",
                    detail={"task_id": tid, "fencing_token": fencing_token},
                )
            if int(lease["fencing_token"]) != fencing_token:
                raise WorkMarketError(
                    f"Stale fencing_token={fencing_token} for task {tid!r}; active is {lease['fencing_token']}.",
                    reason_code="STALE_FENCING_TOKEN",
                    detail={
                        "task_id": tid,
                        "provided_fencing_token": fencing_token,
                        "active_fencing_token": lease["fencing_token"],
                    },
                )
            if worker_id is not None and str(worker_id).strip() != lease["worker_id"]:
                raise WorkMarketError(
                    f"Worker {worker_id!r} does not hold active lease for task {tid!r}.",
                    reason_code="STALE_FENCING_TOKEN",
                    detail={"task_id": tid, "provided_worker_id": worker_id, "holder": lease["worker_id"]},
                )
            if self._is_lease_expired(lease, ts):
                raise WorkMarketError(
                    f"Lease on task {tid!r} expired at {lease['expires_at']}.",
                    reason_code="LEASE_EXPIRED",
                    detail={"task_id": tid, "expires_at": lease["expires_at"], "fencing_token": fencing_token},
                )

            new_ttl = _normalize_ttl_seconds(ttl_seconds if ttl_seconds is not None else lease["ttl_seconds"])
            new_expires_at = _format_utc(ts + timedelta(seconds=new_ttl))
            payload = {
                "task_id": tid,
                "worker_id": lease["worker_id"],
                "fencing_token": fencing_token,
                "ttl_seconds": new_ttl,
                "expires_at": new_expires_at,
            }
            return self._append_new_event(EVENT_LEASE_HEARTBEAT, payload, state=state, timestamp=ts)

    def _validate_active_lease_for_gate(
        self,
        state: dict[str, Any],
        task_id: str,
        fencing_token: int,
        at_time: datetime,
    ) -> dict[str, Any]:
        if task_id not in state["tasks"]:
            raise WorkMarketError(
                f"Task {task_id!r} not found.",
                reason_code="TASK_NOT_FOUND",
                detail={"task_id": task_id},
            )
        if state["tasks"][task_id]["status"] == "MERGED":
            raise WorkMarketError(
                f"Task {task_id!r} is already MERGED.",
                reason_code="TASK_ALREADY_MERGED",
                detail={"task_id": task_id},
            )
        if isinstance(fencing_token, bool) or not isinstance(fencing_token, int) or fencing_token <= 0:
            raise WorkMarketError(
                f"fencing_token must be a positive integer, got {fencing_token!r}.",
                reason_code="STALE_FENCING_TOKEN",
            )
        lease = state["active_leases"].get(task_id)
        if lease is None or int(lease["fencing_token"]) != fencing_token:
            raise WorkMarketError(
                f"Stale or missing active lease for task {task_id!r} with fencing_token={fencing_token}.",
                reason_code="STALE_FENCING_TOKEN",
                detail={
                    "task_id": task_id,
                    "provided_fencing_token": fencing_token,
                    "active_fencing_token": lease["fencing_token"] if lease else None,
                },
            )
        if self._is_lease_expired(lease, at_time):
            raise WorkMarketError(
                f"Lease on task {task_id!r} expired at {lease['expires_at']}.",
                reason_code="LEASE_EXPIRED",
                detail={"task_id": task_id, "expires_at": lease["expires_at"], "fencing_token": fencing_token},
            )
        return lease

    def verify_head_sha_gate(
        self,
        task_id: str,
        approved_head_sha: str,
        current_head_sha: str,
        *,
        fencing_token: int,
        verifier_id: str = "verifier",
        now: datetime | str | None = None,
    ) -> dict[str, Any]:
        """HEAD-SHA-gated merge-train guard (``scar-84a25f9c95ad``)."""
        tid = _require_non_empty_str(task_id, "task_id")
        vid = _require_non_empty_str(verifier_id, "verifier_id")
        approved = normalize_head_sha(approved_head_sha, field_name="approved_head_sha")
        current = normalize_head_sha(current_head_sha, field_name="current_head_sha")
        ts = _utc_now(now)

        with _log_file_lock(self.log_path):
            _, state = self._load_state(verify=True)
            lease = self._validate_active_lease_for_gate(state, tid, fencing_token, ts)

            if approved != current:
                raise WorkMarketError(
                    f"STALE_HEAD_SHA: approved_head_sha={approved} does not match current_head_sha={current} "
                    f"for task {tid!r}.",
                    reason_code="STALE_HEAD_SHA",
                    detail={
                        "task_id": tid,
                        "approved_head_sha": approved,
                        "current_head_sha": current,
                        "fencing_token": fencing_token,
                    },
                )

            payload = {
                "task_id": tid,
                "worker_id": lease["worker_id"],
                "fencing_token": fencing_token,
                "approved_head_sha": approved,
                "current_head_sha": current,
                "verifier_id": vid,
            }
            return self._append_new_event(EVENT_HEAD_SHA_VERIFIED, payload, state=state, timestamp=ts)

    def merge_task(
        self,
        task_id: str,
        current_head_sha: str,
        *,
        fencing_token: int,
        verifier_id: str | None = None,
        now: datetime | str | None = None,
    ) -> dict[str, Any]:
        """Merge a task only when an active lease holds a matching ``HEAD_SHA_VERIFIED`` event."""
        tid = _require_non_empty_str(task_id, "task_id")
        current = normalize_head_sha(current_head_sha, field_name="current_head_sha")
        ts = _utc_now(now)

        with _log_file_lock(self.log_path):
            _, state = self._load_state(verify=True)
            lease = self._validate_active_lease_for_gate(state, tid, fencing_token, ts)

            verified = state["verified_head_shas"].get(tid)
            if verified is None or int(verified["fencing_token"]) != fencing_token:
                raise WorkMarketError(
                    f"Task {tid!r} has no HEAD_SHA_VERIFIED receipt for fencing_token={fencing_token}.",
                    reason_code="HEAD_SHA_NOT_VERIFIED",
                    detail={"task_id": tid, "fencing_token": fencing_token, "current_head_sha": current},
                )
            if str(verified["current_head_sha"]) != current:
                raise WorkMarketError(
                    f"STALE_HEAD_SHA: verified SHA {verified['current_head_sha']} does not match "
                    f"current_head_sha={current} for task {tid!r}.",
                    reason_code="STALE_HEAD_SHA",
                    detail={
                        "task_id": tid,
                        "verified_head_sha": verified["current_head_sha"],
                        "current_head_sha": current,
                        "fencing_token": fencing_token,
                    },
                )

            resolved_verifier = (verifier_id or "").strip() or verified["verifier_id"]
            payload = {
                "task_id": tid,
                "worker_id": lease["worker_id"],
                "fencing_token": fencing_token,
                "approved_head_sha": verified["approved_head_sha"],
                "current_head_sha": current,
                "verifier_id": resolved_verifier,
                "owned_globs": list(lease["owned_globs"]),
            }
            return self._append_new_event(EVENT_MERGED, payload, state=state, timestamp=ts)

    def snapshot(self, *, now: datetime | str | None = None, verify: bool = True) -> dict[str, Any]:
        """Return replayed state snapshot plus chain verification summary and backend provenance."""
        chain = verify_log_chain(self.log_path, fail_closed=verify)
        state = replay_log(self.log_path, verify_chain_integrity=verify)
        out = {
            **state,
            "log_path": str(self.log_path),
            "chain_verified": chain["ok"],
            "backend": self.portal_backend,
        }
        if now is not None:
            ts = _utc_now(now)
            out["expired_active_lease_ids"] = sorted(
                tid
                for tid, lease in state["active_leases"].items()
                if self._is_lease_expired(lease, ts)
            )
        return out

    def canonical_state_json(self, *, verify: bool = True) -> str:
        """Return byte-canonical JSON serialization of the pure replayed state."""
        state = replay_log(self.log_path, verify_chain_integrity=verify)
        return _canonical_json(state)


__all__ = [
    "DEFAULT_OPS_LOG_FILENAME",
    "EVENT_BID_SUBMITTED",
    "EVENT_HEAD_SHA_VERIFIED",
    "EVENT_LEASE_EXPIRED_REQUEUED",
    "EVENT_LEASE_GRANTED",
    "EVENT_LEASE_HEARTBEAT",
    "EVENT_MERGED",
    "EVENT_TASK_POSTED",
    "EVENT_TYPES",
    "GENESIS_PREV_HASH",
    "ORGAN_ID",
    "REQUIRED_EVENT_FIELDS",
    "SCHEMA_VERSION",
    "WorkMarketEngine",
    "WorkMarketError",
    "append_event",
    "check_glob_overlap_portal",
    "compute_event_hash",
    "discover_native_binary",
    "dispatch_native_board_ship",
    "emit_work_market_telemetry",
    "normalize_glob_list",
    "normalize_head_sha",
    "read_events",
    "replay_events",
    "replay_log",
    "resolve_default_log_path",
    "run_board_ship_portal",
    "verify_chain",
    "verify_log_chain",
]
