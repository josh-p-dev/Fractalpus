"""Unified capability ledger schema v2, cross-platform locked appends, and legacy normalizer.

Pure stdlib implementation providing:
- ``CapabilityLedgerEventV2`` canonical dataclass
- ``append_capability_event`` with strict validation + thread/process file locking
- ``normalize_legacy_row`` converting the 4 historical schemas to v2
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION_V2 = "2.0"

_IS_WINDOWS = os.name == "nt"
if _IS_WINDOWS:
    import msvcrt
else:
    import fcntl

_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.Lock] = {}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _get_thread_lock(key: str) -> threading.Lock:
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[key] = lock
        return lock


def _lock_path_for(path: Path) -> Path:
    name = path.name
    if name.lower().endswith(".lock"):
        return path
    return path.with_name(name + ".lock")


@contextmanager
def file_append_lock(path: Path, timeout_s: float = 10.0) -> Iterator[None]:
    """Acquire an in-process thread lock and cross-platform OS file lock for ``path``."""
    resolved = os.path.abspath(os.fspath(path))
    thread_lock = _get_thread_lock(resolved)
    lock_file = _lock_path_for(Path(resolved))
    lock_file.parent.mkdir(parents=True, exist_ok=True)

    with thread_lock:
        fd = os.open(
            os.fspath(lock_file),
            os.O_CREAT | os.O_RDWR | getattr(os, "O_BINARY", 0),
            0o644,
        )
        try:
            deadline = time.monotonic() + timeout_s
            delay = 0.001
            acquired = False
            while not acquired:
                try:
                    if _IS_WINDOWS:
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    else:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                except OSError:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError(f"Timed out acquiring lock for {lock_file}")
                    time.sleep(min(delay, remaining))
                    delay = min(delay * 2, 0.05)
            try:
                yield
            finally:
                if _IS_WINDOWS:
                    try:
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
                else:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                    except OSError:
                        pass
        finally:
            os.close(fd)


def locked_append_jsonl_line(path: str | Path, record: dict[str, Any]) -> None:
    """Atomically append a single UTF-8 LF-terminated JSON line under lock."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(record, separators=(",", ":"), ensure_ascii=False) + "\n").encode(
        "utf-8"
    )
    flags = os.O_APPEND | os.O_CREAT | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    with file_append_lock(target):
        fd = os.open(os.fspath(target), flags, 0o644)
        try:
            written = 0
            while written < len(payload):
                written += os.write(fd, payload[written:])
        finally:
            os.close(fd)


def _require_nonblank_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a non-blank string, got {type(value).__name__}")  # noqa: TRY004
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} must be a non-blank string")
    return cleaned


@dataclass(frozen=True)
class CapabilityLedgerEventV2:
    """Canonical v2 schema for ``capability_ledger.jsonl`` rows."""

    capability_id: str
    stage: str
    ok: bool = True
    tokens_saved_est: int = 0
    latency_ms: float = 0.0
    utc: str = field(default_factory=_utc_now_iso)
    verified: bool = False
    effective: bool | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    schema_version: str = SCHEMA_VERSION_V2

    def __post_init__(self) -> None:
        cap = _require_nonblank_str(self.capability_id, "capability_id")
        stg = _require_nonblank_str(self.stage, "stage")
        utc_val = _require_nonblank_str(self.utc, "utc")
        meta_dict = self.metadata if isinstance(self.metadata, dict) else {"raw": self.metadata}
        meta_exit_code = meta_dict.get("exit_code")
        has_exit_int = isinstance(meta_exit_code, int) and not isinstance(meta_exit_code, bool)
        is_ok = bool(self.ok)
        if has_exit_int and meta_exit_code != 0:
            is_ok = False
        stg_lower = stg.lower()
        if not is_ok:
            verified_val = False
            effective_val = False
        else:
            has_verify_evidence = (
                (has_exit_int and meta_exit_code == 0)
                or meta_dict.get("live_verified") is True
            )
            verified_val = bool(self.verified) or stg_lower == "verified" or has_verify_evidence
            if self.effective is not None:
                effective_val = bool(self.effective) or verified_val or stg_lower == "effective"
            else:
                effective_val = verified_val or stg_lower in {"effective", "verified"}
        object.__setattr__(self, "capability_id", cap)
        object.__setattr__(self, "stage", stg)
        object.__setattr__(self, "utc", utc_val)
        object.__setattr__(self, "ok", is_ok)
        object.__setattr__(self, "tokens_saved_est", int(self.tokens_saved_est))
        object.__setattr__(self, "latency_ms", float(self.latency_ms))
        object.__setattr__(self, "verified", verified_val)
        object.__setattr__(self, "effective", effective_val)
        if not isinstance(self.metadata, dict):
            object.__setattr__(self, "metadata", meta_dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "capability_id": self.capability_id,
            "stage": self.stage,
            "ok": self.ok,
            "tokens_saved_est": self.tokens_saved_est,
            "latency_ms": self.latency_ms,
            "utc": self.utc,
            "verified": self.verified,
            "effective": bool(self.effective),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CapabilityLedgerEventV2:
        if not isinstance(data, dict):
            raise ValueError(f"Expected dict for CapabilityLedgerEventV2, got {type(data).__name__}")  # noqa: TRY004
        return cls(
            capability_id=data.get("capability_id", ""),
            stage=data.get("stage", ""),
            ok=data.get("ok", True),
            tokens_saved_est=data.get("tokens_saved_est", 0),
            latency_ms=data.get("latency_ms", 0.0),
            utc=data.get("utc") or _utc_now_iso(),
            verified=data.get("verified", False),
            effective=data.get("effective"),
            metadata=data.get("metadata") if isinstance(data.get("metadata"), dict) else {},
            schema_version=str(data.get("schema_version") or SCHEMA_VERSION_V2),
        )


def append_capability_event(
    ledger_path: str | Path,
    event: CapabilityLedgerEventV2 | dict[str, Any] | None = None,
    *,
    capability_id: str | None = None,
    stage: str | None = None,
    ok: bool = True,
    tokens_saved_est: int = 0,
    latency_ms: float = 0.0,
    utc: str | None = None,
    verified: bool = False,
    effective: bool | None = None,
    exit_code: int | None = None,
    metadata: dict[str, Any] | None = None,
) -> CapabilityLedgerEventV2:
    """Validate and atomically append a ``CapabilityLedgerEventV2`` line.

    Raises ``ValueError`` if ``capability_id`` or ``stage`` is missing or blank,
    writing zero bytes to ``ledger_path``.
    """
    if isinstance(event, CapabilityLedgerEventV2):
        validated = event
    elif isinstance(event, dict):
        validated = CapabilityLedgerEventV2.from_dict(event)
    elif event is None:
        meta = dict(metadata) if metadata is not None else {}
        has_exit_int = isinstance(exit_code, int) and not isinstance(exit_code, bool)
        if exit_code is not None:
            meta["exit_code"] = exit_code
        eff_ok = bool(ok)
        eff_verified = bool(verified)
        eff_effective = effective
        eff_stage = stage
        if has_exit_int and exit_code != 0:
            eff_ok = False
            eff_verified = False
            eff_effective = False
            if (
                eff_stage is None
                or not eff_stage.strip()
                or eff_stage.strip().lower() in {"verified", "effective"}
            ):
                eff_stage = "failed"
        elif eff_ok and has_exit_int and exit_code == 0:
            eff_verified = True
            eff_effective = True
            if (
                eff_stage is None
                or not eff_stage.strip()
                or eff_stage.strip().lower() in {"executed", "invoked"}
            ):
                eff_stage = "verified"
        validated = CapabilityLedgerEventV2(
            capability_id=capability_id if capability_id is not None else "",
            stage=eff_stage if eff_stage is not None else "",
            ok=eff_ok,
            tokens_saved_est=tokens_saved_est,
            latency_ms=latency_ms,
            utc=utc if utc is not None else _utc_now_iso(),
            verified=eff_verified,
            effective=eff_effective,
            metadata=meta,
        )
    else:
        raise ValueError(f"Unsupported event type: {type(event).__name__}")

    locked_append_jsonl_line(ledger_path, validated.to_dict())
    return validated


def normalize_legacy_row(row: dict[str, Any]) -> CapabilityLedgerEventV2:
    """Normalize any of the 4 historical capability_ledger schemas into v2.

    Supported historical shapes:
    1. ``jit_wal_post`` rows omitting ``capability_id`` (uses ``organ_id``/``hook``/``event``).
    2. ``s2_deepseek_floor`` rows omitting ``stage``/``state`` (infers from ``event_type``/``status``).
    3. Rev 49 v1 rows (``event_type``, ``organ_id``, ``ts_utc``/``timestamp_utc``, ``detail``).
    4. Minimal legacy rows (``skill_id``/``name``/``capability``, ``success``, ``ts``, ``savings_tokens``).
    """
    if not isinstance(row, dict):
        raise ValueError(f"Legacy row must be a dict, got {type(row).__name__}")  # noqa: TRY004

    # Resolve capability_id across all 4 historical shapes
    raw_cap = (
        row.get("capability_id")
        or row.get("organ_id")
        or row.get("organ")
        or row.get("skill_id")
        or row.get("capability")
        or row.get("hook")
        or row.get("model")
        or row.get("name")
        or row.get("source")
    )
    if not isinstance(raw_cap, str) or not raw_cap.strip():
        event_hint = str(row.get("event") or row.get("kind") or "").strip()
        if (
            event_hint == "jit_wal_post"
            or "jit_wal_post" in event_hint
            or event_hint.startswith(("jit_smartscript", "jit_candidate"))
        ):
            capability_id = "jit_wal_post"
        elif row.get("provider") or row.get("floor_model"):
            capability_id = "s2_deepseek_floor"
        else:
            capability_id = "legacy_unknown"
    else:
        capability_id = raw_cap.strip()

    # Resolve stage across all 4 historical shapes
    raw_stage = row.get("stage") or row.get("state") or row.get("event_type") or row.get("event")
    if not isinstance(raw_stage, str) or not raw_stage.strip():
        status_hint = str(row.get("status") or "").strip().lower()
        if status_hint in ("ok", "success", "effective", "passed"):
            stage = "effective"
        elif status_hint in ("error", "failed", "fail"):
            stage = "failed"
        else:
            stage = "invoked"
    else:
        stage = raw_stage.strip()

    # Resolve ok flag
    if "ok" in row:
        ok = bool(row["ok"])
    elif "success" in row:
        ok = bool(row["success"])
    elif "status" in row:
        ok = str(row["status"]).strip().lower() not in ("error", "failed", "fail")
    elif row.get("error"):
        ok = False
    else:
        ok = stage.lower() not in ("error", "failed", "fail")

    # Resolve tokens_saved_est
    raw_tokens = row.get("tokens_saved_est")
    if raw_tokens is None:
        raw_tokens = row.get("savings_tokens", row.get("tokens_saved", 0))
    try:
        tokens_saved_est = int(raw_tokens or 0)
    except (TypeError, ValueError):
        tokens_saved_est = 0

    # Resolve latency_ms
    raw_latency = row.get("latency_ms", row.get("duration_ms", 0.0))
    try:
        latency_ms = float(raw_latency or 0.0)
    except (TypeError, ValueError):
        latency_ms = 0.0

    # Resolve UTC timestamp
    raw_utc = (
        row.get("utc")
        or row.get("ts_utc")
        or row.get("timestamp_utc")
        or row.get("timestamp")
        or row.get("ts")
    )
    utc = raw_utc.strip() if isinstance(raw_utc, str) and raw_utc.strip() else _utc_now_iso()

    # Resolve verified & effective flags honestly (never True when not ok)
    verified = bool(
        ok
        and (
            row.get("verified")
            or row.get("live_verified")
            or (isinstance(row.get("detail"), dict) and row["detail"].get("verified"))
        )
    )
    effective = bool(
        ok
        and (
            stage.lower() in ("effective", "verified")
            or bool(row.get("effective"))
            or verified
        )
    )

    # Preserve extra fields in metadata without duplicating canonical keys
    known_keys = {
        "schema_version",
        "capability_id",
        "stage",
        "ok",
        "tokens_saved_est",
        "latency_ms",
        "utc",
        "verified",
        "effective",
        "metadata",
    }
    metadata: dict[str, Any] = {}
    if isinstance(row.get("metadata"), dict):
        metadata.update(row["metadata"])
    if isinstance(row.get("detail"), dict):
        metadata.setdefault("detail", dict(row["detail"]))
    for k, v in row.items():
        if k not in known_keys and k != "detail":
            metadata[k] = v

    return CapabilityLedgerEventV2(
        capability_id=capability_id,
        stage=stage,
        ok=ok,
        tokens_saved_est=tokens_saved_est,
        latency_ms=latency_ms,
        utc=utc,
        verified=verified,
        effective=effective,
        metadata=metadata,
    )
