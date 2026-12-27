"""Hash-chained append-only JSONL ledger, locking, and validation for the Work Market Portal.

Pure stdlib + ``fractalpus.board_cells.glob_overlap`` (isolated-wheel safe).
No concurrency caps are invented in this module.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from fractalpus.board_cells.glob_overlap import normalize_owned_glob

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
# Locking, Time & Validation Helpers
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
        return (
            now.replace(tzinfo=timezone.utc)
            if now.tzinfo is None
            else now.astimezone(timezone.utc)
        )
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
        return (
            parsed.replace(tzinfo=timezone.utc)
            if parsed.tzinfo is None
            else parsed.astimezone(timezone.utc)
        )
    raise WorkMarketError(
        f"Invalid timestamp value type: {type(now).__name__}",
        reason_code="INVALID_TIMESTAMP",
    )


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_utc(value: str) -> datetime:
    return _utc_now(value)


def _require_non_empty_str(
    value: Any, field_name: str, *, reason_code: str = "INVALID_INPUT"
) -> str:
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
    val = _normalize_finite_number(
        ttl_seconds, "ttl_seconds", reason_code="INVALID_TTL"
    )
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


def normalize_glob_list(
    owned_globs: list[str] | tuple[str, ...] | set[str],
) -> list[str]:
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
    return json.dumps(
        data, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def compute_event_hash(event_without_hash: dict[str, Any]) -> str:
    """Compute SHA-256 hex digest over canonical JSON of an event excluding ``event_hash``."""
    if not isinstance(event_without_hash, dict):
        raise TypeError(
            f"event_without_hash must be a dict, got {type(event_without_hash).__name__}."
        )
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


def _parse_jsonl_file(
    log_path: str | Path,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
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
                {"line": line_no, "reason": "INVALID_JSON", "detail": str(exc)}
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


def verify_log_chain(
    log_path: str | Path, *, fail_closed: bool = False
) -> dict[str, Any]:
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
