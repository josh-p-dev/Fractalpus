"""OS file-locking, atomic UTF-8 writes, hashing, and wheel dep inspection cells."""

from __future__ import annotations

import hashlib
import json
import os
import random
import tempfile
import threading
import time
import zipfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

RETRYABLE_WINDOWS_REPLACE_ERRORS = frozenset({5, 32})


def _default_utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def is_retryable_windows_replace_error(exc: OSError) -> bool:
    """Return True if an ``OSError`` from ``os.replace`` is retryable on Windows."""
    winerror = getattr(exc, "winerror", None)
    if winerror is not None:
        return winerror in RETRYABLE_WINDOWS_REPLACE_ERRORS
    return isinstance(exc, PermissionError)


def pid_is_alive(pid: int) -> bool:
    """Check whether ``pid`` corresponds to a currently running process."""
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid)
        )
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if ctypes.windll.kernel32.GetExitCodeProcess(
                handle, ctypes.byref(exit_code)
            ):
                return exit_code.value == 259  # STILL_ACTIVE
            return True
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def format_release_train_lock_holder(
    meta_path: Path,
    *,
    pid_is_alive_fn: Callable[[int], bool] | None = None,
) -> str:
    """Return holder diagnostics including dead-PID stale lock detection."""
    is_alive = pid_is_alive_fn or pid_is_alive
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            pid = data.get("pid", "unknown")
            thread_id = data.get("thread_id", "unknown")
            holder_caller = data.get("holder_caller", "unknown")
            acquired = data.get("acquired_utc", "unknown")
            stale_note = ""
            if isinstance(pid, int) and not is_alive(pid):
                stale_note = " [stale: dead_pid]"
            return (
                f"pid={pid}{stale_note}, thread_id={thread_id}, "
                f"holder_caller={holder_caller}, acquired_utc={acquired}"
            )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        pass
    return "unknown"


@contextmanager
def release_train_lock_impl(
    ops_dir: Path,
    *,
    timeout_s: float = 15.0,
    poll_interval_s: float = 0.1,
    holder_caller: str | None = None,
    utc_now_iso_fn: Callable[[], str] | None = None,
    format_holder_fn: Callable[[Path], str] | None = None,
    is_retryable_fn: Callable[[OSError], bool] | None = None,
) -> Iterator[Path]:
    """OS byte-0 lock on ``release_train.lock`` with structured holder metadata."""
    now_iso = utc_now_iso_fn or _default_utc_now_iso
    fmt_holder = format_holder_fn or format_release_train_lock_holder
    is_retryable = is_retryable_fn or is_retryable_windows_replace_error

    ops_dir.mkdir(parents=True, exist_ok=True)
    lock_path = ops_dir / "release_train.lock"
    meta_path = ops_dir / "release_train.lock.meta"
    deadline = time.monotonic() + max(0.0, float(timeout_s))
    sleep_step = max(0.005, float(poll_interval_s))
    resolved_caller = (
        str(holder_caller).strip()
        if holder_caller
        else f"release_train:{threading.current_thread().name}"
    )
    acquired = False

    with lock_path.open("a+b") as lock:
        fd = lock.fileno()
        try:
            os.set_inheritable(fd, False)
        except OSError:
            pass
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    lock.seek(0)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError as exc:
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    holder = fmt_holder(meta_path)
                    raise OSError(
                        f"release_train.lock unavailable in {ops_dir} "
                        f"(held by {holder}), retry later"
                    ) from exc
                time.sleep(min(sleep_step, remaining))

        try:
            payload = json.dumps(
                {
                    "pid": os.getpid(),
                    "thread_id": threading.get_ident(),
                    "holder_caller": resolved_caller,
                    "acquired_utc": now_iso(),
                }
            )
            tmp_meta = (
                ops_dir
                / f"release_train.lock.meta.{os.getpid()}.{threading.get_ident()}.tmp"
            )
            try:
                tmp_meta.write_text(payload, encoding="utf-8")
                for attempt in range(8):
                    try:
                        os.replace(tmp_meta, meta_path)
                        break
                    except OSError as exc:
                        if not is_retryable(exc) or attempt >= 7:
                            raise
                        time.sleep(
                            min(0.2, 0.01 * (2**attempt) * (0.5 + random.random()))
                        )
            except OSError:
                try:
                    tmp_meta.unlink(missing_ok=True)
                except OSError:
                    pass
            yield lock_path
        finally:
            if acquired:
                try:
                    meta_path.unlink(missing_ok=True)
                except OSError:
                    pass
                try:
                    if os.name == "nt":
                        import msvcrt

                        lock.seek(0)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(lock, fcntl.LOCK_UN)
                except OSError:
                    pass
    if acquired:
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def atomic_write_text(path: Path, content: str) -> None:
    """Atomically write UTF-8 text using a sibling temp file + ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def sha256_file(path: Path) -> str:
    """Return the hex SHA-256 digest of ``path``."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_wheel_zero_runtime_deps(wheel_path: Path) -> None:
    """Inspect wheel ``.dist-info/METADATA`` and fail closed on non-extra ``Requires-Dist``."""
    with zipfile.ZipFile(wheel_path, "r") as zf:
        metadata_names = [
            name for name in zf.namelist() if name.endswith(".dist-info/METADATA")
        ]
        if not metadata_names:
            raise RuntimeError(f"Missing .dist-info/METADATA in {wheel_path.name}")
        metadata_text = zf.read(metadata_names[0]).decode("utf-8", errors="replace")
    runtime_deps: list[str] = []
    for line in metadata_text.splitlines():
        if line.lower().startswith("requires-dist:") and "extra ==" not in line:
            runtime_deps.append(line.split(":", 1)[1].strip())
    if runtime_deps:
        raise RuntimeError(
            f"Wheel {wheel_path.name} has non-extra runtime dependencies: {runtime_deps}"
        )
