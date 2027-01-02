"""Shared atomic IO, cross-process locking, and file resolution helpers."""

from __future__ import annotations

import json
import os
import tempfile
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

try:
    import msvcrt as _msvcrt
except ImportError:  # pragma: no cover - POSIX
    _msvcrt = None  # type: ignore[assignment]

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows
    _fcntl = None  # type: ignore[assignment]

from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    normalize_lf as _normalize_lf,
)


def _atomic_write_text_lf(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = _normalize_lf(text).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        for attempt in range(5):
            try:
                os.replace(tmp_name, str(path))
                break
            except PermissionError:
                if attempt >= 4:
                    raise
                time.sleep(0.02 * (attempt + 1))
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    rendered = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    _atomic_write_text_lf(path, rendered)


@contextmanager
def _cross_process_lock(lock_path: Path, timeout_s: float = 5.0) -> Iterator[None]:
    """Acquire an exclusive cross-process lock using msvcrt/fcntl with O_EXCL fallback."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(0.05, float(timeout_s))
    if _msvcrt is not None or _fcntl is not None:
        fd = -1
        acquired = False
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
            if _msvcrt is not None:
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"0")
                while True:
                    try:
                        os.lseek(fd, 0, os.SEEK_SET)
                        _msvcrt.locking(fd, _msvcrt.LK_NBLCK, 1)
                        acquired = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError(f"Timed out acquiring lock: {lock_path}")
                        time.sleep(0.01)
            else:
                while True:
                    try:
                        _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
                        acquired = True
                        break
                    except (OSError, BlockingIOError):
                        if time.monotonic() >= deadline:
                            raise TimeoutError(f"Timed out acquiring lock: {lock_path}")
                        time.sleep(0.01)
            yield
            return
        finally:
            if acquired and fd >= 0:
                try:
                    if _msvcrt is not None:
                        os.lseek(fd, 0, os.SEEK_SET)
                        _msvcrt.locking(fd, _msvcrt.LK_UNLCK, 1)
                    elif _fcntl is not None:
                        _fcntl.flock(fd, _fcntl.LOCK_UN)
                except OSError:
                    pass
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass

    # Fallback exclusive lock file when neither msvcrt nor fcntl is available.
    stale_after_s = max(10.0, float(timeout_s) * 4.0)
    fd = -1
    try:
        while True:
            try:
                fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
                break
            except FileExistsError:
                try:
                    age = time.time() - lock_path.stat().st_mtime
                    if age > stale_after_s:
                        lock_path.unlink(missing_ok=True)
                        continue
                except OSError:
                    pass
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out acquiring lock: {lock_path}")
                time.sleep(0.01)
        yield
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
            try:
                lock_path.unlink(missing_ok=True)
            except OSError:
                pass


def _resolve_existing_file(
    raw_ref: str,
    *,
    ops_dir: Path,
    repo_root: Path | None,
) -> Path | None:
    if not raw_ref or raw_ref.lower().startswith("sha256:"):
        return None
    if "\n" in raw_ref or "\r" in raw_ref or len(raw_ref) > 512:
        return None
    candidate = Path(raw_ref)
    search_paths: list[Path] = [candidate]
    if not candidate.is_absolute():
        if repo_root is not None:
            search_paths.append(repo_root / candidate)
        search_paths.append(ops_dir / candidate)
    for path in search_paths:
        try:
            if path.is_file():
                return path
        except OSError:
            continue
    return None


def _load_jsonl_records(path: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    try:
        raw_text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return records
    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            records.append(obj)
    return records
