"""Clean-room blind excerpt redaction and ephemeral review queue utilities.

Stdlib-only module that redacts secrets, email addresses, and local user paths
before truncating excerpts, stores pending entries in an atomic JSON queue with
TTL expiry, and hard-deletes excerpt payloads on finalization or expiry.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import hashlib
import json
import math
import os
import re
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

def _load_sibling_loader() -> Any:
    """Load `scripts/_sibling_loader.py` without mutating `sys.path`."""
    try:
        import _sibling_loader as _sl  # type: ignore[import-not-found]
        return _sl
    except ImportError:
        existing = sys.modules.get("_sibling_loader")
        if existing is not None:
            return existing
        import importlib.util as _importlib_util

        loader_path = Path(__file__).resolve().parent / "_sibling_loader.py"
        spec = _importlib_util.spec_from_file_location("_sibling_loader", str(loader_path))
        if spec is None or spec.loader is None:
            raise ImportError(f"Cannot load _sibling_loader from {loader_path}")
        module = _importlib_util.module_from_spec(spec)
        sys.modules["_sibling_loader"] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop("_sibling_loader", None)
            raise
        return module


try:
    from scripts.summary_emitter import emit_summary
except ImportError:
    try:
        from summary_emitter import emit_summary
    except ImportError:
        _se_mod = _load_sibling_loader().try_load_sibling_module(
            "summary_emitter",
            base_dir=Path(__file__).resolve().parent,
        )
        if _se_mod is not None:
            emit_summary = _se_mod.emit_summary
        else:
            def emit_summary(payload: Any, stream: Any = None) -> None:
                (stream or sys.stdout).write(json.dumps(payload, separators=(",", ":"), sort_keys=True) + "\n")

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


def _emit(
    payload: dict[str, Any],
    *,
    as_json: bool = False,
    summary: bool = False,
) -> None:
    if summary:
        summary_payload: dict[str, Any] = {
            "action": payload.get("action", "unknown"),
            "status": payload.get("status", "unknown"),
        }
        for key in (
            "review_id",
            "verdict",
            "excerpt_purged",
            "purged_count",
            "redacted_len",
        ):
            if key in payload and payload[key] is not None:
                summary_payload[key] = payload[key]
        if as_json:
            emit_summary(summary_payload)
            return
        parts = [
            f"[blind_excerpt] action={summary_payload['action']}",
            f"status={summary_payload['status']}",
        ]
        for key in (
            "review_id",
            "verdict",
            "excerpt_purged",
            "purged_count",
            "redacted_len",
        ):
            if key in summary_payload:
                parts.append(f"{key}={summary_payload[key]}")
        print(" ".join(parts))
        return
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
        return
    parts = [
        f"[blind_excerpt] action={payload.get('action', 'unknown')}",
        f"status={payload.get('status', 'unknown')}",
    ]
    for key, value in payload.items():
        if key in ("action", "status"):
            continue
        parts.append(f"{key}={value}")
    print(" ".join(parts))


def _add_output_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output.",
    )
    parser.add_argument(
        "--summary",
        action="store_true",
        help="Emit compact single-line summary output.",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Blind excerpt redaction and ephemeral review queue CLI."
    )
    _add_output_flags(parser)
    sub = parser.add_subparsers(dest="action", required=True)

    p_redact = sub.add_parser("redact", help="Redact secrets, emails, and user paths.")
    p_redact.add_argument("--text", required=True, help="Input text to redact.")
    p_redact.add_argument("--max-chars", type=int, default=MAX_EXCERPT_CHARS)
    _add_output_flags(p_redact)

    p_create = sub.add_parser("create", help="Create a pending blind excerpt entry.")
    p_create.add_argument("--text", required=True, help="Input excerpt text.")
    p_create.add_argument("--queue", required=True, help="Path to queue JSON file.")
    p_create.add_argument("--review-id", default=None)
    p_create.add_argument("--ttl", type=int, default=DEFAULT_TTL_SECONDS)
    p_create.add_argument("--max-chars", type=int, default=MAX_EXCERPT_CHARS)
    _add_output_flags(p_create)

    p_finalize = sub.add_parser(
        "finalize", help="Finalize a review entry and purge its excerpt."
    )
    p_finalize.add_argument("--review-id", required=True)
    p_finalize.add_argument("--queue", required=True, help="Path to queue JSON file.")
    p_finalize.add_argument("--verdict", default="approved")
    p_finalize.add_argument("--notes", default="")
    _add_output_flags(p_finalize)

    p_purge = sub.add_parser("purge", help="Purge expired blind excerpt entries.")
    p_purge.add_argument("--queue", required=True, help="Path to queue JSON file.")
    _add_output_flags(p_purge)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    as_json = bool(args.as_json)
    summary = bool(args.summary)

    if args.action == "redact":
        redacted = redact_excerpt(args.text, max_chars=args.max_chars)
        payload: dict[str, Any] = {
            "action": "redact",
            "status": "ok",
            "excerpt": redacted,
            "redacted_len": len(redacted),
        }
    elif args.action == "create":
        entry = create_blind_excerpt(
            args.text,
            queue_path=args.queue,
            review_id=args.review_id,
            ttl_seconds=args.ttl,
            max_chars=args.max_chars,
        )
        payload = {
            "action": "create",
            "redacted_len": len(entry.get("excerpt", "")),
            **entry,
        }
    elif args.action == "finalize":
        entry = finalize_review(
            args.review_id,
            verdict=args.verdict,
            queue_path=args.queue,
            notes=args.notes,
        )
        payload = {
            "action": "finalize",
            **entry,
        }
    elif args.action == "purge":
        purged = purge_expired(queue_path=args.queue)
        payload = {
            "action": "purge",
            "status": "ok",
            "purged_count": purged,
        }
    else:  # pragma: no cover - enforced by argparse
        parser.error(f"Unknown action: {args.action}")
        return 2

    _emit(payload, as_json=as_json, summary=summary)
    return 0


__all__ = [
    "DEFAULT_TTL_SECONDS",
    "MAX_EXCERPT_CHARS",
    "SCHEMA_VERSION",
    "build_parser",
    "create_blind_excerpt",
    "finalize_review",
    "main",
    "purge_expired",
    "redact_excerpt",
]


if __name__ == "__main__":
    raise SystemExit(main())
