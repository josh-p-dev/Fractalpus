"""Clean-room blind excerpt redaction and ephemeral review queue utilities.

Stdlib-only module that redacts secrets, email addresses, and local user paths
before truncating excerpts, stores pending entries in an atomic JSON queue with
TTL expiry, and hard-deletes excerpt payloads on finalization or expiry.
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import math
import os
import re
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0"
DEFAULT_TTL_SECONDS = 3600
MAX_EXCERPT_CHARS = 2000

_REDACTED_SECRET = "[REDACTED_SECRET]"
_REDACTED_EMAIL = "[REDACTED_EMAIL]"
_REDACTED_PATH = "[REDACTED_PATH]"

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"sk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9_]{12,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{12,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"AIza[0-9A-Za-z_-]{20,}"),
    re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"(?i)Bearer\s+[A-Za-z0-9._\-+/=]{8,}"),
    re.compile(r"(?i)Basic\s+[A-Za-z0-9._\-+/=]{8,}"),
)

_SECRET_KV_PATTERN = re.compile(
    r"(?i)(api[_-]?key|token|secret|password)([\"']?\s*[:=]\s*)([\"']?)([^\s\"',}]{6,})([\"']?)"
)

_EMAIL_PATTERN = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")

# Ordered so Windows forward-slash paths are matched before POSIX user-home paths
_PATH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)[A-Z]:\\Users\\[^\\\s\"'<>|]+(?:\\[^\s\"'<>|]*)*"),
    re.compile(r"(?i)[A-Z]:/Users/[^/\s\"'<>|]+(?:/[^\s\"'<>|]*)*"),
    re.compile(r"/Users/[^/\s\"'<>|]+(?:/[^\s\"'<>|]*)*"),
    re.compile(r"/home/[^/\s\"'<>|]+(?:/[^\s\"'<>|]*)*"),
)


@contextlib.contextmanager
def _queue_lock(
    queue_path: Path,
    *,
    timeout_seconds: float = 5.0,
    stale_seconds: float = 30.0,
):
    """Acquire a cross-platform exclusive lock file for queue transactions."""
    queue_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = queue_path.with_name(f"{queue_path.name}.lock")
    start = time.monotonic()
    backoff = 0.005

    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                age = time.time() - lock_path.stat().st_mtime
            except OSError:
                age = 0.0
            if age > stale_seconds:
                try:
                    os.unlink(lock_path)
                except OSError:
                    pass
                continue
            if (time.monotonic() - start) >= timeout_seconds:
                raise TimeoutError(
                    f"Timed out waiting for queue lock after {timeout_seconds}s: {lock_path}"
                )
            time.sleep(backoff)
            backoff = min(backoff * 2.0, 0.05)
        else:
            try:
                payload = f"{os.getpid()} {time.time():.6f}\n".encode("ascii")
                os.write(fd, payload)
            finally:
                os.close(fd)
            break

    try:
        yield
    finally:
        try:
            os.unlink(lock_path)
        except FileNotFoundError:
            pass


def _strip_metadata_excerpt(entry: dict[str, Any]) -> bool:
    """Pop ``metadata['excerpt']`` if present and return whether it was removed."""
    metadata = entry.get("metadata")
    if isinstance(metadata, dict) and "excerpt" in metadata:
        metadata.pop("excerpt", None)
        return True
    return False


def _redact_metadata(obj: Any, *, max_chars: int = MAX_EXCERPT_CHARS) -> Any:
    """Recursively redact strings inside queue entry metadata."""
    if isinstance(obj, str):
        return redact_excerpt(obj, max_chars=max_chars)
    if isinstance(obj, dict):
        return {k: _redact_metadata(v, max_chars=max_chars) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_redact_metadata(v, max_chars=max_chars) for v in obj]
    return copy.deepcopy(obj)


def _atomic_write_json(queue_path: Path, payload: dict[str, Any]) -> None:
    """Atomically write UTF-8 JSON bytes to ``queue_path`` via temp file + replace."""
    queue_path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=queue_path.parent,
            delete=False,
        ) as tmp_file:
            tmp_path = tmp_file.name
            tmp_file.write(data)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_path, queue_path)
        tmp_path = None
    finally:
        if tmp_path is not None and os.path.exists(tmp_path):
            os.unlink(tmp_path)


def _empty_queue() -> dict[str, Any]:
    return {"schema_version": SCHEMA_VERSION, "entries": {}}


def _load_queue(queue_path: Path) -> dict[str, Any]:
    """Load queue JSON if present, otherwise return an empty v1.0 queue."""
    if not queue_path.exists():
        return _empty_queue()
    with queue_path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        return _empty_queue()
    entries = data.get("entries")
    if not isinstance(entries, dict):
        data["entries"] = {}
    data.setdefault("schema_version", SCHEMA_VERSION)
    return data


def _purge_entries(queue: dict[str, Any], ts: float) -> tuple[int, bool]:
    """Purge expired pending excerpts and strip excerpts from non-pending entries.

    Returns ``(purged_count, changed)``.
    """
    entries = queue.get("entries", {})
    purged = 0
    changed = False

    for entry in entries.values():
        if not isinstance(entry, dict):
            continue
        status = entry.get("status")
        if status == "pending":
            expires_at = entry.get("expires_at")
            if expires_at is not None and float(expires_at) <= ts:
                entry.pop("excerpt", None)
                _strip_metadata_excerpt(entry)
                entry["status"] = "expired"
                entry["excerpt_purged"] = True
                entry["purged_at"] = ts
                purged += 1
                changed = True
        else:
            if "excerpt" in entry:
                entry.pop("excerpt", None)
                entry["excerpt_purged"] = True
                changed = True
            if _strip_metadata_excerpt(entry):
                changed = True

    return purged, changed


def redact_excerpt(text: str, *, max_chars: int = MAX_EXCERPT_CHARS) -> str:
    """Redact secrets, emails, and local user paths, then truncate to ``max_chars``."""
    if max_chars < 0:
        raise ValueError(f"max_chars must be >= 0, got {max_chars}")

    redacted = text
    for pattern in _SECRET_PATTERNS:
        redacted = pattern.sub(_REDACTED_SECRET, redacted)
    redacted = _SECRET_KV_PATTERN.sub(
        lambda m: f"{m.group(1)}{m.group(2)}{_REDACTED_SECRET}",
        redacted,
    )
    redacted = _EMAIL_PATTERN.sub(_REDACTED_EMAIL, redacted)
    for pattern in _PATH_PATTERNS:
        redacted = pattern.sub(_REDACTED_PATH, redacted)

    return redacted[:max_chars]


def create_blind_excerpt(
    excerpt_text: str,
    *,
    queue_path: str | Path,
    review_id: str | None = None,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    max_chars: int = MAX_EXCERPT_CHARS,
    metadata: dict[str, Any] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Redact, hash, and store a pending blind excerpt entry in the JSON queue."""
    if (
        isinstance(ttl_seconds, bool)
        or not isinstance(ttl_seconds, (int, float))
        or not math.isfinite(float(ttl_seconds))
        or ttl_seconds <= 0
    ):
        raise ValueError(f"ttl_seconds must be > 0, got {ttl_seconds}")
    if max_chars < 0:
        raise ValueError(f"max_chars must be >= 0, got {max_chars}")

    resolved_id = f"br_{uuid.uuid4().hex[:12]}" if review_id is None else review_id
    if not isinstance(resolved_id, str) or not resolved_id.strip():
        raise ValueError("review_id must be a non-empty string")

    ts = float(time.time() if now is None else now)
    path = Path(queue_path)
    redacted = redact_excerpt(excerpt_text, max_chars=max_chars)
    excerpt_sha256 = hashlib.sha256(redacted.encode("utf-8")).hexdigest()
    redacted_metadata = _redact_metadata(metadata) if metadata is not None else {}

    entry: dict[str, Any] = {
        "review_id": resolved_id,
        "excerpt": redacted,
        "excerpt_sha256": excerpt_sha256,
        "created_at": ts,
        "expires_at": ts + ttl_seconds,
        "status": "pending",
        "excerpt_purged": False,
        "metadata": redacted_metadata,
    }

    with _queue_lock(path):
        queue = _load_queue(path)
        _purge_entries(queue, ts)
        if resolved_id in queue["entries"]:
            raise ValueError(f"Duplicate review_id: {resolved_id}")
        queue["entries"][resolved_id] = entry
        _atomic_write_json(path, queue)

    return copy.deepcopy(entry)


def finalize_review(
    review_id: str,
    verdict: str = "approved",
    *,
    queue_path: str | Path,
    notes: str = "",
    now: float | None = None,
) -> dict[str, Any]:
    """Finalize a review entry and hard-delete its stored excerpt payload."""
    ts = float(time.time() if now is None else now)
    path = Path(queue_path)

    with _queue_lock(path):
        queue = _load_queue(path)
        _, changed = _purge_entries(queue, ts)

        entries = queue["entries"]
        if review_id not in entries:
            if changed:
                _atomic_write_json(path, queue)
            raise KeyError(f"review_id not found: {review_id}")

        entry = entries[review_id]
        entry.pop("excerpt", None)
        _strip_metadata_excerpt(entry)
        entry["status"] = "finalized"
        entry["verdict"] = verdict
        entry["notes"] = redact_excerpt(notes, max_chars=500) if notes else ""
        entry["finalized_at"] = ts
        entry["excerpt_purged"] = True

        _atomic_write_json(path, queue)
        return copy.deepcopy(entry)


def purge_expired(*, queue_path: str | Path, now: float | None = None) -> int:
    """Purge expired pending excerpts and defensively strip non-pending excerpts."""
    ts = float(time.time() if now is None else now)
    path = Path(queue_path)
    if not path.exists():
        return 0

    with _queue_lock(path):
        if not path.exists():
            return 0
        queue = _load_queue(path)
        purged, changed = _purge_entries(queue, ts)
        if changed:
            _atomic_write_json(path, queue)
        return purged


__all__ = [
    "DEFAULT_TTL_SECONDS",
    "MAX_EXCERPT_CHARS",
    "SCHEMA_VERSION",
    "create_blind_excerpt",
    "finalize_review",
    "purge_expired",
    "redact_excerpt",
]
