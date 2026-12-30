"""Append-only, hash-chained receipt ledger for Jev calls.

Pure Python 3.10+ standard library module with zero external dependencies.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import random
import re
import struct
import sys
import threading
import time
from typing import Any, Iterator
from urllib.parse import quote, urlsplit, urlunsplit

DEFAULT_RECEIPT_LEDGER_PATH = Path(".ops/jev_receipts.jsonl")
SCHEMA_VERSION = "3.0.0"
GENESIS_PREV_SHA256 = "0" * 64
DEFAULT_MAX_LEDGER_BYTES = 50 * 1024 * 1024
DEFAULT_LOCK_TIMEOUT_S = 10.0
_INITIAL_BACKOFF_S = 0.002
_MAX_BACKOFF_S = 0.05
_TAIL_READ_CHUNK_BYTES = 65536

_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.RLock] = {}

CANONICAL_FIELDS: tuple[str, ...] = (
    "schema_version",
    "call_id",
    "ts_utc",
    "caller_scope",
    "conversation_id",
    "parent_event_id",
    "modality",
    "input_sha256",
    "image_digests",
    "model",
    "requested_model",
    "answered_model",
    "provider",
    "status",
    "latency_ms",
    "input_tokens",
    "output_tokens",
    "cost_usd_est",
    "decision",
    "score",
    "confidence",
    "cache_hit",
    "attempts",
    "endpoint_url",
    "state_digest",
    "judgment_key",
    "verification_state",
    "response_sha256",
    "fallback_reason",
    "http_error_summary",
    "prev_receipt_sha256",
    "receipt_sha256",
    "error_code",
)

FORBIDDEN_RAW_KEYS: frozenset[str] = frozenset(
    {
        "state",
        "prompt",
        "diff_text",
        "data_base64",
        "authorization",
        "api_key",
        "raw_response",
        "headers",
    }
)

_FIELD_DEFAULTS: dict[str, Any] = {
    "schema_version": SCHEMA_VERSION,
    "call_id": "",
    "ts_utc": "",
    "caller_scope": "",
    "conversation_id": None,
    "parent_event_id": None,
    "modality": "text",
    "input_sha256": None,
    "image_digests": [],
    "model": None,
    "requested_model": None,
    "answered_model": None,
    "provider": "typesafe",
    "status": None,
    "latency_ms": None,
    "input_tokens": None,
    "output_tokens": None,
    "cost_usd_est": None,
    "decision": None,
    "score": None,
    "confidence": None,
    "cache_hit": False,
    "attempts": 0,
    "endpoint_url": None,
    "state_digest": None,
    "judgment_key": None,
    "verification_state": None,
    "response_sha256": None,
    "fallback_reason": None,
    "http_error_summary": None,
    "prev_receipt_sha256": GENESIS_PREV_SHA256,
    "receipt_sha256": "",
    "error_code": None,
}

_UUIDV7_LOCK = threading.Lock()
_UUIDV7_LAST_MS = -1
_UUIDV7_SEQ = 0

_AUTH_HEADER_RE = re.compile(
    r"(?i)(authorization\s*[:=]\s*)(bearer|basic|token|digest)?(\s*[^\s,;\"']+)"
)
_BEARER_RE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+")
_SK_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b")
_KV_SECRET_RE = re.compile(
    r"(?i)\b(api[_-]?key|token|key|secret|password)\s*([=:])\s*([\"']?)([^\s&;,\"']+)\3"
)
_URL_RE = re.compile(r"https?://[^\s<>\"']+")
_WIN_USER_PATH_RE = re.compile(r"(?i)([A-Za-z]:\\Users\\)([^\\/\s\"']+)")
_POSIX_USER_PATH_RE = re.compile(r"/(Users|home)/([^/\s\"']+)")


def canonical_json(obj: Any) -> str:
    """Serialize *obj* to canonical deterministic JSON."""
    return json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def canonical_sha256(obj: Any) -> str:
    """Return the lowercase hex SHA-256 digest of ``canonical_json(obj)``."""
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()


def _utc_now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def generate_uuidv7() -> str:
    """Generate a monotonic time-ordered RFC 9562 UUIDv7 string."""
    global _UUIDV7_LAST_MS, _UUIDV7_SEQ
    with _UUIDV7_LOCK:
        now_ms = int(time.time_ns() // 1_000_000)
        if now_ms > _UUIDV7_LAST_MS:
            _UUIDV7_LAST_MS = now_ms
            _UUIDV7_SEQ = 0
        else:
            _UUIDV7_SEQ += 1
            if _UUIDV7_SEQ >= 0x1000:
                _UUIDV7_LAST_MS += 1
                _UUIDV7_SEQ = 0
        ts_ms = _UUIDV7_LAST_MS
        seq = _UUIDV7_SEQ

    # 48-bit timestamp, 4-bit version (7), 12-bit monotonic seq (rand_a)
    rand_b = int.from_bytes(os.urandom(8), "big")
    # 2-bit RFC 4122 variant (10), 62-bit random
    rand_b = (0b10 << 62) | (rand_b & ((1 << 62) - 1))

    value = ((ts_ms & ((1 << 48) - 1)) << 80) | (0x7 << 76) | (seq << 64) | rand_b
    hx = f"{value:032x}"
    return f"{hx[0:8]}-{hx[8:12]}-{hx[12:16]}-{hx[16:20]}-{hx[20:32]}"


def _parse_png_dimensions(raw_bytes: bytes) -> tuple[int, int] | None:
    if len(raw_bytes) >= 24 and raw_bytes[:8] == b"\x89PNG\r\n\x1a\n":
        if raw_bytes[12:16] == b"IHDR":
            w, h = struct.unpack(">II", raw_bytes[16:24])
            return int(w), int(h)
    return None


def _parse_jpeg_dimensions(raw_bytes: bytes) -> tuple[int, int] | None:
    if len(raw_bytes) < 4 or raw_bytes[:2] != b"\xff\xd8":
        return None
    i = 2
    n = len(raw_bytes)
    while i < n:
        if raw_bytes[i] != 0xFF:
            i += 1
            continue
        while i < n and raw_bytes[i] == 0xFF:
            i += 1
        if i >= n:
            break
        marker = raw_bytes[i]
        i += 1
        if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
            continue
        if i + 2 > n:
            break
        seg_len = struct.unpack(">H", raw_bytes[i : i + 2])[0]
        if seg_len < 2 or i + seg_len > n:
            break
        # SOF0 (0xC0), SOF1 (0xC1), SOF2 (0xC2)
        if marker in (0xC0, 0xC1, 0xC2) and seg_len >= 7:
            h, w = struct.unpack(">HH", raw_bytes[i + 3 : i + 7])
            return int(w), int(h)
        i += seg_len
    return None


def _parse_bmp_dimensions(raw_bytes: bytes) -> tuple[int, int] | None:
    if len(raw_bytes) >= 26 and raw_bytes[:2] == b"BM":
        dib_size = struct.unpack("<I", raw_bytes[14:18])[0]
        if dib_size == 12 and len(raw_bytes) >= 22:
            w, h = struct.unpack("<HH", raw_bytes[18:22])
            return int(w), int(h)
        if dib_size >= 40 and len(raw_bytes) >= 26:
            w, h = struct.unpack("<ii", raw_bytes[18:26])
            return abs(int(w)), abs(int(h))
    return None


def compute_image_digest(
    raw_bytes: bytes,
    path_or_label: str,
    *,
    padded_from_px: Any = None,
    tile_bbox_px: Any = None,
) -> dict[str, Any]:
    """Compute SHA-256 and image dimensions from raw decoded image bytes."""
    dims = (
        _parse_png_dimensions(raw_bytes)
        or _parse_jpeg_dimensions(raw_bytes)
        or _parse_bmp_dimensions(raw_bytes)
    )
    width_px, height_px = dims if dims is not None else (None, None)
    return {
        "path_or_label": str(path_or_label),
        "sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "width_px": width_px,
        "height_px": height_px,
        "bytes": len(raw_bytes),
        "padded_from_px": padded_from_px,
        "tile_bbox_px": tile_bbox_px,
    }


def _scrub_url(match: re.Match[str]) -> str:
    url = match.group(0)
    try:
        parts = urlsplit(url)
    except ValueError:
        return "[REDACTED_URL]"
    host = parts.hostname or ""
    if not host:
        return "[REDACTED_URL]"
    netloc = f"{host}:{parts.port}" if parts.port is not None else host
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def redact_error_summary(
    text: str | None,
    max_len: int = 240,
    *,
    extra_secrets: Sequence[str] = (),
) -> str | None:
    """Scrub secrets, URLs, credentials, and user paths from an error summary."""
    if text is None:
        return None
    s = str(text)

    for secret in extra_secrets:
        if not secret:
            continue
        s = s.replace(secret, "[REDACTED]")
        encoded = quote(secret, safe="")
        if encoded != secret:
            s = s.replace(encoded, "[REDACTED]")

    s = _URL_RE.sub(_scrub_url, s)
    s = _AUTH_HEADER_RE.sub(r"\1[REDACTED]", s)
    s = _BEARER_RE.sub("Bearer [REDACTED]", s)
    s = _SK_KEY_RE.sub("[REDACTED]", s)
    s = _KV_SECRET_RE.sub(r"\1\2\3[REDACTED]\3", s)
    s = _WIN_USER_PATH_RE.sub(r"\1<user>", s)
    s = _POSIX_USER_PATH_RE.sub(r"/\1/<user>", s)

    s = re.sub(r"\s+", " ", s).strip()
    if max_len >= 0 and len(s) > max_len:
        s = s[:max_len]
    return s


def _get_thread_lock(lock_path: Path) -> threading.RLock:
    key = os.path.normcase(os.path.abspath(str(lock_path)))
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _THREAD_LOCKS[key] = lock
        return lock


def _sleep_backoff(attempt: int, deadline: float) -> None:
    base = min(_MAX_BACKOFF_S, _INITIAL_BACKOFF_S * (1.5 ** min(attempt, 12)))
    jitter = random.uniform(0.0, base * 0.5)
    remaining = max(0.0, deadline - time.monotonic())
    delay = min(remaining, base + jitter)
    if delay > 0.0:
        time.sleep(delay)


@contextmanager
def _file_lock(lock_path: Path, timeout_s: float = DEFAULT_LOCK_TIMEOUT_S) -> Iterator[None]:
    try:
        from fractalpus.jev_receipt_lock import jev_receipt_file_lock
    except ImportError:
        jev_receipt_file_lock = None

    if jev_receipt_file_lock is not None:
        with jev_receipt_file_lock(lock_path, timeout_s=timeout_s):
            yield
        return

    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(0.0, float(timeout_s))
    thread_lock = _get_thread_lock(lock_path)
    if not thread_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
        raise TimeoutError(f"Timed out acquiring in-process receipt lock: {lock_path}")

    fd: int | None = None
    try:
        open_attempt = 0
        while True:
            try:
                fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
                break
            except PermissionError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out opening receipt lock file: {lock_path}")
                _sleep_backoff(open_attempt, deadline)
                open_attempt += 1

        if os.name == "nt":
            import msvcrt

            attempt = 0
            while True:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"Timed out acquiring receipt ledger lock: {lock_path}"
                        )
                    _sleep_backoff(attempt, deadline)
                    attempt += 1
            try:
                yield
            finally:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        else:
            import fcntl

            attempt = 0
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except (BlockingIOError, OSError):
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"Timed out acquiring receipt ledger lock: {lock_path}"
                        )
                    _sleep_backoff(attempt, deadline)
                    attempt += 1
            try:
                yield
            finally:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        thread_lock.release()


def _read_tail_sha256(path: Path) -> str:
    try:
        if not path.exists():
            return GENESIS_PREV_SHA256
        size = path.stat().st_size
        if size <= 0:
            return GENESIS_PREV_SHA256
    except OSError:
        return GENESIS_PREV_SHA256

    try:
        with path.open("rb") as fh:
            pos = size
            carry = b""
            while pos > 0:
                read_len = min(_TAIL_READ_CHUNK_BYTES, pos)
                pos -= read_len
                fh.seek(pos)
                chunk = fh.read(read_len)
                buf = chunk + carry
                lines = buf.splitlines()
                if pos > 0 and lines:
                    carry = lines[0]
                    scan_lines = lines[1:]
                else:
                    carry = b""
                    scan_lines = lines
                for raw_line in reversed(scan_lines):
                    stripped = raw_line.strip()
                    if not stripped:
                        continue
                    try:
                        last = json.loads(stripped.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        return GENESIS_PREV_SHA256
                    if not isinstance(last, Mapping):
                        return GENESIS_PREV_SHA256
                    sha = last.get("receipt_sha256")
                    return sha if isinstance(sha, str) and sha else GENESIS_PREV_SHA256
            if carry.strip():
                try:
                    last = json.loads(carry.strip().decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    return GENESIS_PREV_SHA256
                if isinstance(last, Mapping):
                    sha = last.get("receipt_sha256")
                    if isinstance(sha, str) and sha:
                        return sha
    except OSError:
        return GENESIS_PREV_SHA256
    return GENESIS_PREV_SHA256


def _write_line_atomic(path: Path, record: dict[str, Any]) -> None:
    line_bytes = (canonical_json(record) + "\n").encode("utf-8")
    fd = os.open(str(path), os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
    try:
        os.write(fd, line_bytes)
        os.fsync(fd)
    finally:
        os.close(fd)


def _rotated_segment_path(ledger_path: Path) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    stem = ledger_path.stem
    suffix = ledger_path.suffix or ".jsonl"
    candidate = ledger_path.with_name(f"{stem}.{stamp}{suffix}")
    counter = 1
    while candidate.exists():
        candidate = ledger_path.with_name(f"{stem}.{stamp}_{counter}{suffix}")
        counter += 1
    return candidate


def _compute_receipt_hash(record: Mapping[str, Any]) -> str:
    payload = {k: v for k, v in record.items() if k != "receipt_sha256"}
    return canonical_sha256(payload)


def append_receipt(
    receipt: Mapping[str, Any],
    path: Path | str = DEFAULT_RECEIPT_LEDGER_PATH,
    max_bytes: int = DEFAULT_MAX_LEDGER_BYTES,
    *,
    lock_timeout_s: float = DEFAULT_LOCK_TIMEOUT_S,
) -> dict[str, Any]:
    """Append a canonical, hash-chained receipt record to the JSONL ledger."""
    ledger_path = Path(path)
    lock_path = ledger_path.with_name(f"{ledger_path.name}.lock")

    # Strip forbidden raw keys before anything else.
    cleaned = {
        k: v
        for k, v in receipt.items()
        if str(k).lower() not in FORBIDDEN_RAW_KEYS
    }

    record: dict[str, Any] = {}
    for field in CANONICAL_FIELDS:
        if field in cleaned:
            val = cleaned[field]
        elif field == "image_digests":
            val = []
        else:
            val = _FIELD_DEFAULTS[field]
        record[field] = val

    # Preserve any non-forbidden extra keys that callers may pass.
    for k, v in cleaned.items():
        if k not in record:
            record[k] = v

    record["schema_version"] = SCHEMA_VERSION
    if not record.get("call_id"):
        record["call_id"] = generate_uuidv7()
    if not record.get("ts_utc"):
        record["ts_utc"] = _utc_now_iso()
    if record.get("image_digests") is None:
        record["image_digests"] = []
    if record.get("provider") is None:
        record["provider"] = "typesafe"
    if record.get("cache_hit") is None:
        record["cache_hit"] = False
    if record.get("attempts") is None:
        record["attempts"] = 0
    if record.get("model") is None:
        record["model"] = record.get("answered_model") or record.get("requested_model")

    with _file_lock(lock_path, lock_timeout_s):
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        if ledger_path.exists() and ledger_path.stat().st_size >= max_bytes:
            rotated = _rotated_segment_path(ledger_path)
            os.replace(ledger_path, rotated)
            prior_tail_sha = _read_tail_sha256(rotated)
            anchor: dict[str, Any] = {
                "record_type": "rotation_anchor",
                "rotated_from": rotated.name,
                "schema_version": SCHEMA_VERSION,
                "call_id": generate_uuidv7(),
                "ts_utc": _utc_now_iso(),
                "prev_receipt_sha256": prior_tail_sha,
            }
            anchor["receipt_sha256"] = _compute_receipt_hash(anchor)
            _write_line_atomic(ledger_path, anchor)
            prev_sha = anchor["receipt_sha256"]
        else:
            prev_sha = _read_tail_sha256(ledger_path)

        record["prev_receipt_sha256"] = prev_sha
        record["receipt_sha256"] = _compute_receipt_hash(record)
        _write_line_atomic(ledger_path, record)

    return record


def verify_receipt_chain(path: Path | str) -> dict[str, Any]:
    """Verify hash-chain integrity, BOM absence, schema version, and rotation anchors."""
    ledger_path = Path(path)
    errors: list[dict[str, Any]] = []
    if not ledger_path.exists():
        return {
            "ok": False,
            "count": 0,
            "errors": [{"line": 0, "error": "missing_file", "path": str(ledger_path)}],
            "head_sha256": None,
            "path": str(ledger_path),
        }

    raw = ledger_path.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        errors.append({"line": 0, "error": "utf8_bom_detected"})
        raw = raw[3:]

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        errors.append({"line": 0, "error": "invalid_utf8", "detail": str(exc)})
        return {
            "ok": False,
            "count": 0,
            "errors": errors,
            "head_sha256": None,
            "path": str(ledger_path),
        }

    lines = text.splitlines()
    count = 0
    expected_prev = GENESIS_PREV_SHA256
    head_sha: str | None = None

    for idx, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError as exc:
            errors.append({"line": idx, "error": "invalid_json", "detail": str(exc)})
            continue

        if not isinstance(rec, dict):
            errors.append({"line": idx, "error": "record_not_object"})
            continue

        count += 1
        if rec.get("schema_version") != SCHEMA_VERSION:
            errors.append(
                {
                    "line": idx,
                    "error": "invalid_schema_version",
                    "got": rec.get("schema_version"),
                    "expected": SCHEMA_VERSION,
                }
            )

        if count == 1 and rec.get("record_type") == "rotation_anchor":
            rotated_from = rec.get("rotated_from")
            if not isinstance(rotated_from, str) or not rotated_from:
                errors.append(
                    {"line": idx, "error": "rotation_anchor_missing_rotated_from"}
                )
            else:
                prior_path = ledger_path.parent / rotated_from
                if not prior_path.exists():
                    errors.append(
                        {
                            "line": idx,
                            "error": "rotation_anchor_missing_prior_segment",
                            "rotated_from": rotated_from,
                        }
                    )
                else:
                    prior_res = verify_receipt_chain(prior_path)
                    if not prior_res["ok"]:
                        errors.append(
                            {
                                "line": idx,
                                "error": "rotation_anchor_prior_segment_invalid",
                                "rotated_from": rotated_from,
                                "prior_errors": prior_res["errors"],
                            }
                        )
                    if prior_res["head_sha256"] != rec.get("prev_receipt_sha256"):
                        errors.append(
                            {
                                "line": idx,
                                "error": "rotation_anchor_head_mismatch",
                                "rotated_from": rotated_from,
                                "expected": prior_res["head_sha256"],
                                "got": rec.get("prev_receipt_sha256"),
                            }
                        )
                    else:
                        expected_prev = rec.get("prev_receipt_sha256", expected_prev)
        elif rec.get("prev_receipt_sha256") != expected_prev:
            errors.append(
                {
                    "line": idx,
                    "error": "prev_receipt_sha256_mismatch",
                    "expected": expected_prev,
                    "got": rec.get("prev_receipt_sha256"),
                }
            )

        recomputed = _compute_receipt_hash(rec)
        recorded = rec.get("receipt_sha256")
        if recorded != recomputed:
            errors.append(
                {
                    "line": idx,
                    "error": "receipt_sha256_mismatch",
                    "expected": recomputed,
                    "got": recorded,
                }
            )

        expected_prev = recorded if isinstance(recorded, str) else ""
        head_sha = recorded if isinstance(recorded, str) else None

    return {
        "ok": len(errors) == 0,
        "count": count,
        "errors": errors,
        "head_sha256": head_sha,
        "path": str(ledger_path),
    }


def _iter_receipts(path: Path | str) -> Iterator[dict[str, Any]]:
    ledger_path = Path(path)
    if not ledger_path.exists():
        return
    raw = ledger_path.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    for line in raw.decode("utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        if isinstance(rec, dict):
            yield rec


def find_receipt_by_call_id(path: Path | str, call_id: str) -> dict[str, Any] | None:
    """Return the first receipt matching *call_id*, or ``None``."""
    for rec in _iter_receipts(path):
        if rec.get("call_id") == call_id:
            return rec
    return None


def find_receipts_by_parent(
    path: Path | str, parent_event_id: str
) -> list[dict[str, Any]]:
    """Return all receipts matching *parent_event_id*."""
    return [
        rec
        for rec in _iter_receipts(path)
        if rec.get("parent_event_id") == parent_event_id
    ]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Jev receipt ledger CLI")
    subparsers = parser.add_subparsers(dest="command", required=True)
    verify_parser = subparsers.add_parser("verify", help="Verify a receipt ledger")
    verify_parser.add_argument(
        "--file",
        default=str(DEFAULT_RECEIPT_LEDGER_PATH),
        help="Path to the receipt JSONL ledger",
    )
    args = parser.parse_args(argv)

    if args.command == "verify":
        result = verify_receipt_chain(args.file)
        print(canonical_json(result))
        return 0 if result["ok"] else 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
