"""Pure-stdlib atomic I/O, cross-platform file locking, safe JSONL, and hashing helpers."""

from __future__ import annotations

import hashlib
import json
import os
import random
import tempfile
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_EMIT_LOCAL = threading.local()
_TELEMETRY_SUPPRESS_LOCAL = threading.local()
_IO_READY_EMITTED = False
_LEDGER_FILENAME = "capability_ledger.jsonl"


def is_rsi_telemetry_suppressed() -> bool:
    return int(getattr(_TELEMETRY_SUPPRESS_LOCAL, "depth", 0)) > 0


@contextmanager
def suppress_rsi_telemetry() -> Iterator[None]:
    prev = int(getattr(_TELEMETRY_SUPPRESS_LOCAL, "depth", 0))
    _TELEMETRY_SUPPRESS_LOCAL.depth = prev + 1
    try:
        yield
    finally:
        _TELEMETRY_SUPPRESS_LOCAL.depth = prev


def _is_ledger_path(target: Path) -> bool:
    name = target.name
    return name == _LEDGER_FILENAME or name.endswith(_LEDGER_FILENAME)


def _emit_rsi_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    surface: str,
    event: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if is_rsi_telemetry_suppressed():
        return None
    if getattr(_EMIT_LOCAL, "active", False):
        return None
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.rsi._io"
    eff_ops: Path | str | None = (
        ops_dir if ops_dir is not None else os.environ.get("FRACTALPUS_OPS_DIR")
    )
    if not eff_ops:
        return None
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
        "surface": surface,
        "event": event,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    _EMIT_LOCAL.active = True
    try:
        return record_organ_activation(
            organ_id,
            phase=f"rsi:{event}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, "surface": surface, "event": event, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None
    finally:
        _EMIT_LOCAL.active = False


def emit_io_helpers_ready(
    *,
    ops_dir: Path | str | None = None,
    surface: str = "session_start",
    event: str = "rsi_io_helpers_ready",
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Emit a fail-open DecisionEffectV1 readiness event for RSI I/O helpers."""
    global _IO_READY_EMITTED
    if getattr(_EMIT_LOCAL, "active", False):
        return None
    result = _emit_rsi_decision_effect(
        action="emit_io_helpers_ready",
        consumer_id="fractalpus.rsi.io_consumer",
        activation_mechanism="fractalpus.rsi._io:emit_io_helpers_ready",
        surface=surface,
        event=event,
        before="rsi_io_uninitialized",
        after="rsi_io_helpers_ready",
        receipt_id=f"rsi_io:{event}",
        effective=True,
        ops_dir=ops_dir,
        detail=detail,
    )
    if result is not None:
        _IO_READY_EMITTED = True
    return result


def _maybe_emit_io_ready_once(
    target: Path,
    *,
    via: str,
    ops_dir: Path | str | None = None,
) -> None:
    if _IO_READY_EMITTED or getattr(_EMIT_LOCAL, "active", False):
        return
    if _is_ledger_path(target):
        return
    if ops_dir is not None:
        emit_io_helpers_ready(
            ops_dir=ops_dir,
            detail={"via": via, "target_name": target.name},
        )
        return
    env_ops = os.environ.get("FRACTALPUS_OPS_DIR")
    if not env_ops:
        return
    try:
        if not target.resolve().is_relative_to(Path(env_ops).resolve()):
            return
    except (OSError, ValueError):
        return
    emit_io_helpers_ready(
        ops_dir=env_ops,
        detail={"via": via, "target_name": target.name},
    )

if os.name == "nt":
    import msvcrt
else:
    import fcntl


@contextmanager
def file_lock(path: Path | str, timeout_s: float = 5.0) -> Iterator[Path]:
    """Acquire an exclusive advisory lock on a sibling ``.lock`` file.

    Uses ``msvcrt.locking`` on Windows (ensuring byte 0 exists before locking)
    and ``fcntl.flock`` on POSIX. Raises ``TimeoutError`` if the lock cannot be
    acquired within ``timeout_s``.
    """
    target = Path(path)
    lock_path = target if target.name.lower().endswith(".lock") else Path(str(target) + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(0.0, float(timeout_s))

    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    locked = False
    try:
        if os.name == "nt":
            try:
                if os.fstat(fd).st_size == 0:
                    os.lseek(fd, 0, os.SEEK_SET)
                    os.write(fd, b"\0")
            except OSError:
                pass

        while True:
            try:
                if os.name == "nt":
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except (OSError, PermissionError) as exc:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        f"Timed out after {timeout_s:.2f}s waiting for file lock: {lock_path}"
                    ) from exc
                sleep_s = min(remaining, 0.01 + 0.03 * random.random())
                time.sleep(sleep_s)

        yield lock_path
    finally:
        if locked:
            try:
                if os.name == "nt":
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            os.close(fd)
        except OSError:
            pass


_RETRYABLE_WINDOWS_REPLACE_ERRORS = frozenset({5, 32})


def _is_retryable_windows_replace_error(exc: OSError) -> bool:
    winerror = getattr(exc, "winerror", None)
    if winerror is not None:
        return winerror in _RETRYABLE_WINDOWS_REPLACE_ERRORS
    return os.name == "nt" and isinstance(exc, PermissionError)


def _replace_with_windows_retry(
    src: str,
    dst: str,
    *,
    max_attempts: int = 12,
    base_delay_s: float = 0.015,
    max_delay_s: float = 0.25,
) -> None:
    """Replace ``dst`` with ``src``, retrying transient Windows WinError 5/32 collisions."""
    attempts = max(1, int(max_attempts))
    for attempt in range(attempts):
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            if not _is_retryable_windows_replace_error(exc) or attempt + 1 >= attempts:
                raise
            delay = min(max_delay_s, base_delay_s * (2**attempt) * (0.5 + random.random()))
            time.sleep(delay)


def atomic_write_text(
    path: Path | str,
    text: str,
    *,
    ops_dir: Path | str | None = None,
) -> Path:
    """Atomically write UTF-8 text to ``path`` using temp file + fsync + replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = tmp.name
            tmp.write(text)
            tmp.flush()
            os.fsync(tmp.fileno())
        _replace_with_windows_retry(tmp_path, str(target))
        tmp_path = None
        _maybe_emit_io_ready_once(target, via="atomic_write_text", ops_dir=ops_dir)
        return target
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def atomic_write_json(
    path: Path | str,
    payload: Mapping[str, Any],
    *,
    ops_dir: Path | str | None = None,
) -> Path:
    """Atomically write canonical readable UTF-8 JSON with trailing newline."""
    text = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    return atomic_write_text(path, text, ops_dir=ops_dir)


def read_jsonl_safe(
    path: Path | str,
    *,
    tail_bytes: int | None = None,
) -> list[dict[str, Any]]:
    """Read JSON dict records from a JSONL file, skipping blank/malformed lines.

    If ``tail_bytes`` is provided and smaller than the file size, seeks from the
    end and discards the first (potentially truncated) line so returned entries
    are always complete lines.
    """
    target = Path(path)
    if not target.exists():
        return []
    try:
        size = target.stat().st_size
    except OSError:
        return []
    if size == 0:
        return []

    try:
        with target.open("rb") as fh:
            if tail_bytes is not None and tail_bytes > 0 and size > tail_bytes:
                start = size - tail_bytes
                fh.seek(start)
                raw = fh.read()
                if start > 0:
                    nl_idx = raw.find(b"\n")
                    if nl_idx == -1:
                        return []
                    raw = raw[nl_idx + 1 :]
            else:
                raw = fh.read()
    except OSError:
        return []

    records: list[dict[str, Any]] = []
    for raw_line in raw.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            decoded = line.decode("utf-8")
            parsed = json.loads(decoded)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            continue
        if isinstance(parsed, dict):
            records.append(parsed)
    return records


def append_jsonl_locked(
    path: Path | str,
    record: Mapping[str, Any],
    *,
    max_line_bytes: int = 16384,
    idempotency_key: str | None = None,
    timeout_s: float = 5.0,
    ops_dir: Path | str | None = None,
) -> bool:
    """Append a single canonical JSONL record under an exclusive file lock.

    Raises ``ValueError`` if the serialized UTF-8 line exceeds ``max_line_bytes``.
    If ``idempotency_key`` is non-empty and an existing entry already carries
    that ``idempotency_key``, returns ``False`` without appending.
    """
    target = Path(path)
    payload = dict(record)
    if idempotency_key and "idempotency_key" not in payload:
        payload["idempotency_key"] = idempotency_key
    serialized = (
        json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        + "\n"
    )
    line_bytes = serialized.encode("utf-8")
    if len(line_bytes) > max_line_bytes:
        raise ValueError(
            f"JSONL line exceeds max_line_bytes ({len(line_bytes)} > {max_line_bytes})"
        )

    with file_lock(target, timeout_s=timeout_s):
        target.parent.mkdir(parents=True, exist_ok=True)
        if idempotency_key:
            for existing in read_jsonl_safe(target):
                if existing.get("idempotency_key") == idempotency_key:
                    return False
        with target.open("ab") as fh:
            fh.write(line_bytes)
            fh.flush()
            os.fsync(fh.fileno())
    _maybe_emit_io_ready_once(target, via="append_jsonl_locked", ops_dir=ops_dir)
    return True


def sha256_bytes(data: bytes) -> str:
    """Return lowercase hex SHA-256 digest of ``data``."""
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path | str) -> str:
    """Return lowercase hex SHA-256 digest of a file streamed in 64KB chunks."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def sha256_canonical_json(obj: Any) -> str:
    """Return SHA-256 hex digest of canonical compact sorted-key UTF-8 JSON."""
    payload = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    return sha256_bytes(payload)


def utc_now_iso() -> str:
    """Return current UTC timestamp formatted as ``YYYY-MM-DDTHH:MM:SSZ``."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
