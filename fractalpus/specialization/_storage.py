"""Thread- and process-safe JSONL storage helpers for specialization store (L0)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import threading
from typing import Any, Mapping, Sequence

# Optional sibling storage_io with clean local stdlib fallback.
_STORAGE_LOCKS_GUARD = threading.Lock()
_STORAGE_LOCKS: dict[str, threading.Lock] = {}


def _get_path_lock(path: Path) -> threading.Lock:
    key = os.path.normcase(os.path.abspath(str(path)))
    with _STORAGE_LOCKS_GUARD:
        lock = _STORAGE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _STORAGE_LOCKS[key] = lock
        return lock


def _fallback_locked_read_jsonl(path: Path) -> list[dict[str, Any]]:
    target = Path(path)
    lock = _get_path_lock(target)
    with lock:
        if not target.exists():
            return []
        rows: list[dict[str, Any]] = []
        with target.open("r", encoding="utf-8") as fh:
            for lineno, raw_line in enumerate(fh, start=1):
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    parsed = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"Malformed JSON in {target} line {lineno}: {exc}") from exc
                if not isinstance(parsed, dict):
                    raise ValueError(
                        f"Expected JSON object in {target} line {lineno}, got {type(parsed).__name__}"
                    )
                rows.append(parsed)
        return rows


def _fallback_locked_append_jsonl(path: Path, record: Mapping[str, Any]) -> Path:
    target = Path(path)
    lock = _get_path_lock(target)
    line = json.dumps(dict(record), sort_keys=True, ensure_ascii=False) + "\n"
    with lock:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())
    return target


def _fallback_locked_rewrite_jsonl(path: Path, records: Sequence[Mapping[str, Any]]) -> Path:
    target = Path(path)
    lock = _get_path_lock(target)
    payload = "".join(
        json.dumps(dict(rec), sort_keys=True, ensure_ascii=False) + "\n" for rec in records
    )
    with lock:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, target)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
    return target


try:  # pragma: no cover - optional sibling import
    from fractalpus.storage_io import (
        file_lock as _storage_file_lock,
        locked_append_jsonl as _locked_append_jsonl,
        locked_read_jsonl as _locked_read_jsonl,
        locked_rewrite_jsonl as _locked_rewrite_jsonl,
    )
except ImportError:
    _storage_file_lock = None  # type: ignore[assignment]
    _locked_append_jsonl = _fallback_locked_append_jsonl
    _locked_read_jsonl = _fallback_locked_read_jsonl
    _locked_rewrite_jsonl = _fallback_locked_rewrite_jsonl


def _strict_locked_read_jsonl(path: Path) -> list[dict[str, Any]]:
    """Read JSONL rows under cross-process file lock, failing closed on corruption."""
    target = Path(path)
    if _storage_file_lock is None:
        return _fallback_locked_read_jsonl(target)
    if not target.exists():
        return []
    with _storage_file_lock(target):
        if not target.exists():
            return []
        rows: list[dict[str, Any]] = []
        with target.open("r", encoding="utf-8") as fh:
            for lineno, raw_line in enumerate(fh, start=1):
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    parsed = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"Malformed JSON in {target} line {lineno}: {exc}") from exc
                if not isinstance(parsed, dict):
                    raise ValueError(
                        f"Expected JSON object in {target} line {lineno}, got {type(parsed).__name__}"
                    )
                rows.append(parsed)
        return rows


def _iter_resilient_jsonl(path: Path) -> tuple[list[dict[str, Any]], int, bool]:
    """Read JSONL resiliently (missing file, UTF-8 BOM, blank lines, malformed lines)."""
    target = Path(path)
    if not target.is_file():
        return ([], 0, True)
    rows: list[dict[str, Any]] = []
    malformed = 0
    try:
        content = target.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        return ([], 1, False)
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            malformed += 1
            continue
        if not isinstance(parsed, dict):
            malformed += 1
            continue
        rows.append(parsed)
    return (rows, malformed, False)
