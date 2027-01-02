"""Pure stdlib I/O, locking, and error helpers for the Fractalpus org bus."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
import ctypes
import errno
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import Any

__all__ = [
    "TERMINAL_SHIFT_STATUSES",
    "BusUserError",
    "canonical_path_key",
    "is_not_found_error",
    "file_lock",
    "atomic_write_json",
    "read_json_file",
    "append_jsonl_locked",
    "has_active_background_task",
]

TERMINAL_SHIFT_STATUSES: frozenset[str] = frozenset(
    {"retired", "completed", "done", "archived"}
)

_NOT_FOUND_MARKERS: tuple[str, ...] = (
    "not found",
    "not_found",
    "404",
    "no such conversation",
    "unknown conversation",
    "does not exist",
)

_GENERIC_ROUTE_NOT_FOUND_MARKERS: tuple[str, ...] = (
    "route not found",
    "endpoint not found",
    "method not found",
)

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259

_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.Lock] = {}


def _get_thread_lock(key: str) -> threading.Lock:
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[key] = lock
        return lock


def _unlink_with_retry(lock_path: Path, attempts: int = 5) -> None:
    for i in range(attempts):
        try:
            lock_path.unlink()
            return
        except FileNotFoundError:
            return
        except PermissionError:
            if i + 1 < attempts:
                time.sleep(0.005 * (i + 1))
        except OSError:
            return


class BusUserError(ValueError):
    """Structured user-facing error raised by org bus operations."""

    def __init__(self, message: str, *, exit_code: int = 2, hint: str = "") -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.hint = hint

    def to_dict(self) -> dict[str, Any]:
        return {
            "error": str(self),
            "exit_code": self.exit_code,
            "hint": self.hint,
        }


def canonical_path_key(path: str | Path) -> str:
    """Return a normalized, forward-slash path key safe for dedup/locking."""
    return os.path.normcase(os.path.normpath(os.path.abspath(os.fspath(path)))).replace(
        "\\", "/"
    )


def is_not_found_error(exc_or_msg: BaseException | str) -> bool:
    """Return True if an exception or message indicates a missing RPC resource."""
    text = str(exc_or_msg).lower()
    if "conversation" not in text and any(
        tok in text for tok in _GENERIC_ROUTE_NOT_FOUND_MARKERS
    ):
        return False
    return any(marker in text for marker in _NOT_FOUND_MARKERS)


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == _STILL_ACTIVE
            return True
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _is_lock_stale(lock_path: Path, stale_s: float) -> bool:
    try:
        stat = lock_path.stat()
    except OSError:
        return False
    if stale_s >= 0 and (time.time() - stat.st_mtime) > stale_s:
        return True
    try:
        payload = json.loads(lock_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError):
        return False
    if isinstance(payload, dict):
        pid = payload.get("pid")
        if isinstance(pid, int) and not isinstance(pid, bool) and not _is_pid_alive(pid):
            return True
        ts = payload.get("ts")
        if (
            isinstance(ts, (int, float))
            and not isinstance(ts, bool)
            and stale_s >= 0
            and (time.time() - float(ts)) > stale_s
        ):
            return True
    return False


@contextmanager
def file_lock(
    path: str | Path, timeout_s: float = 10.0, stale_s: float = 60.0
) -> Iterator[None]:
    """Cross-platform advisory file lock using ``O_CREAT | O_EXCL``."""
    target = Path(path)
    lock_path = Path(f"{target}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(0.0, timeout_s)
    thread_lock = _get_thread_lock(canonical_path_key(lock_path))
    remaining = max(0.0, deadline - time.monotonic())
    if not thread_lock.acquire(timeout=remaining):
        raise TimeoutError(f"Timed out waiting for file lock: {lock_path}") from None
    acquired = False
    payload = json.dumps({"pid": os.getpid(), "ts": time.time()}).encode("utf-8")

    try:
        while True:
            try:
                fd = os.open(
                    os.fspath(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY
                )
            except FileExistsError:
                if _is_lock_stale(lock_path, stale_s):
                    _unlink_with_retry(lock_path)
                    continue
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"Timed out waiting for file lock: {lock_path}"
                    ) from None
                time.sleep(0.02)
                continue
            except OSError as exc:
                if exc.errno == errno.EEXIST:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"Timed out waiting for file lock: {lock_path}"
                        ) from None
                    time.sleep(0.02)
                    continue
                raise
            else:
                acquired = True
                try:
                    os.write(fd, payload)
                finally:
                    os.close(fd)
                break
        yield
    finally:
        if acquired:
            _unlink_with_retry(lock_path)
        thread_lock.release()


def read_json_file(path: str | Path, *, require_dict: bool = False) -> Any:
    """Read and parse a JSON file using BOM-safe ``utf-8-sig``.

    Raises ``OSError``, ``UnicodeDecodeError``, ``json.JSONDecodeError``, or
    ``ValueError`` (when ``require_dict=True`` and the root value is not a
    ``dict``) so mutation callers never silently wipe files on read errors.
    """
    target = Path(path)
    data = json.loads(target.read_text(encoding="utf-8-sig"))
    if require_dict and not isinstance(data, dict):
        raise ValueError(
            f"Expected JSON object in {target}, got {type(data).__name__}"
        )
    return data


def atomic_write_json(path: str | Path, data: Any, *, indent: int = 2) -> Path:
    """Atomically write JSON to ``path`` while holding its advisory file lock."""
    target = Path(path)
    with file_lock(target):
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(target.parent),
                prefix=f".{target.name}.",
                suffix=".tmp",
                delete=False,
            ) as tmp:
                tmp_path = tmp.name
                json.dump(data, tmp, indent=indent)
                tmp.flush()
                os.fsync(tmp.fileno())
            for attempt in range(1, 7):
                try:
                    os.replace(tmp_path, target)
                    tmp_path = None
                    break
                except PermissionError:
                    if attempt >= 6:
                        raise
                    time.sleep(0.01 * attempt)
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
    return target


def append_jsonl_locked(path: str | Path, record: Mapping[str, Any]) -> Path:
    """Append a single compact JSON line to ``path`` under its advisory file lock."""
    target = Path(path)
    line = json.dumps(dict(record), separators=(",", ":")) + "\n"
    with file_lock(target):
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())
    return target


def has_active_background_task(
    cid: str,
    *,
    brain_root: Path | None = None,
    active_window_s: float = 120.0,
    now_s: float | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Inspect a conversation's task directory for recently modified files."""
    root = (
        brain_root
        if brain_root is not None
        else Path.home() / ".gemini" / "antigravity" / "brain"
    )
    tasks_dir = Path(root) / cid / ".system_generated" / "tasks"
    ref_now = time.time() if now_s is None else now_s

    try:
        entries = list(tasks_dir.iterdir())
    except OSError:
        return False, {}

    active_files: list[str] = []
    latest_age_s: float | None = None

    for entry in entries:
        try:
            if not entry.is_file():
                continue
            age_s = ref_now - entry.stat().st_mtime
        except OSError:
            continue
        if latest_age_s is None or age_s < latest_age_s:
            latest_age_s = age_s
        if age_s <= active_window_s:
            active_files.append(entry.name)

    info: dict[str, Any] = {
        "active_task_files": sorted(active_files),
        "latest_mtime_age_s": latest_age_s,
    }
    return bool(active_files), info
