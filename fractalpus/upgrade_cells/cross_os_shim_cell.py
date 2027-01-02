"""Cross-OS CLI shim synchronization, atomic file replacement, and BOM-less lockfile cell.

Extracted from ``fractalpus/local_self_upgrade.py`` so callers share a single
zero-circular-import implementation for:
- Durable file copies and atomic write/copy with Win32 ``WinError 32`` same-content tolerance
- BOM-less UTF-8 atomic lockfile emission (``0`` ``b"\\xef\\xbb\\xbf"`` bytes)
- Cross-OS hook Python executable quoting and idempotent ``hooks.json`` shim stamping
- PID/birth-time-aware single-flight upgrade mutex and reentrant plugin lock
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_replace_with_retry
from fractalpus.fs_atomic import atomic_write_bytes as _fs_atomic_write_bytes
from fractalpus.plugin_recovery import plugin_lock, plugin_state_dir

UTF8_BOM = b"\xef\xbb\xbf"

_BARE_LEADING_PYTHON_RE = re.compile(
    r"^(\s*)(?:python(?:\d+(?:\.\d+)*)?)(?:\.exe)?(?=\s+|$)",
    re.IGNORECASE,
)
_BARE_LEADING_NATIVE_RE = re.compile(
    r"^(\s*)(?:fractalpus-nativew?)(?:\.exe)?(?=\s+|$)",
    re.IGNORECASE,
)

_SINGLE_FLIGHT_THREAD_LOCK = threading.Lock()
_SINGLE_FLIGHT_IN_FLIGHT: dict[str, dict[str, Any]] = {}
_REENTRANT_LOCK_DEPTHS: dict[str, int] = {}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            hasher.update(chunk)
    return hasher.hexdigest().lower()


def _is_dir_lock_error(exc: BaseException) -> bool:
    """Return True for transient Windows/POSIX sharing-violation or lock errors."""
    if isinstance(exc, PermissionError):
        return True
    winerror = getattr(exc, "winerror", None)
    return winerror in (5, 32, 33, 145)


def copy_file_durable(
    src: str | os.PathLike[str],
    dst: str | os.PathLike[str],
    *,
    follow_symlinks: bool = True,
) -> str:
    """Copy a file and ``fsync`` its bytes to disk before returning.

    Designed as a drop-in ``copy_function`` for ``shutil.copytree`` so staged
    plugin files, backups, and quarantines are durable on NTFS/APFS/ext4 before
    any directory swap or rename (mitigating BSOD/power-loss zero-filled extents).
    """
    src_path = Path(src)
    dst_path = Path(dst)
    if dst_path.is_dir():
        dst_path = dst_path / src_path.name
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    with src_path.open("rb") as in_fh, dst_path.open("wb") as out_fh:
        shutil.copyfileobj(in_fh, out_fh, length=65536)
        out_fh.flush()
        os.fsync(out_fh.fileno())
    shutil.copystat(src_path, dst_path, follow_symlinks=follow_symlinks)
    return str(dst_path)


def atomic_write_bytes(dest: Path, data: bytes, *, make_executable: bool = False) -> None:
    """Atomically write ``data`` to ``dest`` with optional POSIX ``0o755`` mode."""
    if make_executable and os.name != "nt":
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=str(dest.parent),
                prefix=f".{dest.name}.",
                suffix=".tmp",
                delete=False,
            ) as tf:
                tmp_path = Path(tf.name)
                tf.write(data)
                tf.flush()
                os.fsync(tf.fileno())
            os.chmod(tmp_path, 0o755)
            atomic_replace_with_retry(tmp_path, dest)
            tmp_path = None
        finally:
            if tmp_path is not None and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
        return
    try:
        _fs_atomic_write_bytes(dest, data)
    except OSError as replace_exc:
        if not _is_dir_lock_error(replace_exc):
            raise
        # Windows WinError 32: if destination is locked with identical bytes, leave it in place.
        if dest.is_file() and _sha256_file(dest) == hashlib.sha256(data).hexdigest().lower():
            return
        raise


def atomic_copy_file(src: Path, dest: Path, *, make_executable: bool = False) -> None:
    """Atomically copy ``src`` to ``dest`` via temp file, ``fsync``, and replace."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(dest.parent),
            prefix=f".{dest.name}.",
            suffix=".tmp",
            delete=False,
        ) as tf:
            tmp_path = Path(tf.name)
            with src.open("rb") as in_fh:
                shutil.copyfileobj(in_fh, tf, length=65536)
            tf.flush()
            os.fsync(tf.fileno())
        if make_executable and os.name != "nt":
            os.chmod(tmp_path, 0o755)
        try:
            atomic_replace_with_retry(tmp_path, dest)
        except OSError as replace_exc:
            if not _is_dir_lock_error(replace_exc):
                raise
            # Windows WinError 32: if destination is locked with identical bytes, leave it in place.
            if dest.is_file() and _sha256_file(dest) == _sha256_file(src):
                return
            raise
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def write_bomless_utf8_lockfile(lock_path: Path | str, payload: dict[str, Any] | str) -> bytes:
    """Atomically write a lockfile as UTF-8 with zero BOM bytes (``b"\\xef\\xbb\\xbf"``)."""
    dest = Path(lock_path)
    text = (
        payload
        if isinstance(payload, str)
        else (json.dumps(payload, indent=2) + "\n")
    )
    encoded = text.encode("utf-8")
    encoded = encoded.removeprefix(UTF8_BOM)
    atomic_write_bytes(dest, encoded)
    return encoded


def quote_hook_python_exe(python_exe: str) -> str:
    """Return a shell-safe quoted absolute Python executable path for hooks.json."""
    exe = str(python_exe or "").strip()
    if len(exe) >= 2 and exe[0] == exe[-1] and exe[0] in ('"', "'"):
        exe = exe[1:-1].strip()
    if not exe:
        raise ValueError("python_exe must be non-empty")
    is_win_path = (
        os.name == "nt"
        or bool(re.match(r"^[A-Za-z]:[\\/]", exe))
        or ("\\" in exe and not exe.startswith("/"))
    )
    if is_win_path:
        return f'"{exe}"'
    if any(ch in exe for ch in ('"', "$", "`", "\\")):
        return shlex.quote(exe)
    return f'"{exe}"'


def _split_or_chain(command: str) -> list[str]:
    """Split a shell command on unquoted ``||`` operators."""
    segments: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    idx = 0
    length = len(command)
    while idx < length:
        ch = command[idx]
        if quote is not None:
            buf.append(ch)
            if ch == quote:
                quote = None
            idx += 1
            continue
        if ch in ('"', "'"):
            quote = ch
            buf.append(ch)
            idx += 1
            continue
        if ch == "|" and idx + 1 < length and command[idx + 1] == "|":
            segments.append("".join(buf))
            buf = []
            idx += 2
            continue
        buf.append(ch)
        idx += 1
    segments.append("".join(buf))
    return segments


def _is_python_fallback_segment(segment: str) -> bool:
    """Return True when ``segment`` invokes Python (bare or quoted absolute)."""
    if _BARE_LEADING_PYTHON_RE.match(segment):
        return True
    stripped = segment.lstrip()
    if stripped.startswith(('"', "'")):
        q = stripped[0]
        end = stripped.find(q, 1)
        if end > 1:
            exe = stripped[1:end].replace("\\", "/").rsplit("/", 1)[-1].lower()
            return bool(re.match(r"^python(?:\d+(?:\.\d+)*)?(?:\.exe)?$", exe))
    return False


def rewrite_hook_command_python(
    command: str,
    quoted_exe: str,
    *,
    native_exe: str | None = None,
) -> tuple[str, bool]:
    """Rewrite bare ``python``/``python3`` (and chained ``fractalpus-native``) tokens.

    - Standalone bare leading ``python`` / ``python3`` is rewritten to ``quoted_exe``.
    - In ``||``-chained commands (e.g.
      ``fractalpus-native hooks ... || python3 -B ./hooks/... || python -B ./hooks/...``),
      every bare Python segment is rewritten to ``quoted_exe``. A bare leading
      ``fractalpus-native`` segment is rewritten to the quoted ``native_exe`` when
      provided, or dropped when a Python fallback segment follows so no bare
      PATH-dependent executable remains under stripped OS/GUI ``PATH``.
    - Consecutive/duplicate segments after rewriting are deduplicated.
    - Idempotent: already-stamped quoted absolute commands are returned unchanged.
    """
    if "||" not in command:
        match = _BARE_LEADING_PYTHON_RE.match(command)
        if match:
            prefix = match.group(1)
            rest = command[match.end() :]
            return f"{prefix}{quoted_exe}{rest}", True
        if native_exe:
            native_match = _BARE_LEADING_NATIVE_RE.match(command)
            if native_match:
                quoted_native = quote_hook_python_exe(native_exe)
                prefix = native_match.group(1)
                rest = command[native_match.end() :]
                return f"{prefix}{quoted_native}{rest}", True
        return command, False

    raw_segments = [seg.strip() for seg in _split_or_chain(command)]
    quoted_native = quote_hook_python_exe(native_exe) if native_exe else None
    rewritten: list[str] = []
    seen: set[str] = set()
    changed = False

    for idx, seg in enumerate(raw_segments):
        if not seg:
            changed = True
            continue
        native_match = _BARE_LEADING_NATIVE_RE.match(seg)
        if native_match:
            if quoted_native is not None:
                new_seg = f"{quoted_native}{seg[native_match.end() :]}"
                changed = True
            elif any(_is_python_fallback_segment(later) for later in raw_segments[idx + 1 :]):
                # Drop bare PATH-dependent native command when an absolute Python fallback follows.
                changed = True
                continue
            else:
                new_seg = seg
        else:
            py_match = _BARE_LEADING_PYTHON_RE.match(seg)
            if py_match:
                new_seg = f"{quoted_exe}{seg[py_match.end() :]}"
                changed = True
            else:
                new_seg = seg
        if new_seg in seen:
            changed = True
            continue
        seen.add(new_seg)
        rewritten.append(new_seg)

    if not rewritten:
        return command, False
    final_cmd = " || ".join(rewritten)
    if not changed and final_cmd == command:
        return command, False
    return final_cmd, (final_cmd != command)


def stamp_installed_hooks_json_python(
    hooks_json_path: Path | str,
    python_exe: str | None = None,
) -> dict[str, Any]:
    """Stamp bare leading ``python`` / ``python3`` tokens in an **installed** ``hooks.json``.

    Idempotent: already-stamped quoted or absolute paths are left untouched so
    re-running never double-quotes or corrupts paths containing spaces.
    """
    path = Path(hooks_json_path)
    raw_exe = str(python_exe if python_exe is not None else sys.executable).strip()
    if len(raw_exe) >= 2 and raw_exe[0] == raw_exe[-1] and raw_exe[0] in ('"', "'"):
        raw_exe = raw_exe[1:-1].strip()
    if not raw_exe:
        return {
            "ok": False,
            "path": str(path),
            "python_exe": "",
            "changed": False,
            "stamped_count": 0,
            "error": "python_exe_empty",
        }
    if (
        not os.path.isabs(raw_exe)
        and not raw_exe.startswith("/")
        and not re.match(r"^[A-Za-z]:[\\/]", raw_exe)
    ):
        raw_exe = os.path.abspath(raw_exe)
    if not path.is_file():
        return {
            "ok": False,
            "path": str(path),
            "python_exe": raw_exe,
            "changed": False,
            "stamped_count": 0,
            "error": "hooks_json_missing",
        }
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError, ValueError, UnicodeDecodeError) as exc:
        return {
            "ok": False,
            "path": str(path),
            "python_exe": raw_exe,
            "changed": False,
            "stamped_count": 0,
            "error": f"{type(exc).__name__}: {exc}",
        }
    if not isinstance(data, dict):
        return {
            "ok": False,
            "path": str(path),
            "python_exe": raw_exe,
            "changed": False,
            "stamped_count": 0,
            "error": "hooks_json_not_object",
        }

    quoted_exe = quote_hook_python_exe(raw_exe)
    stamped_count = 0
    command_count = 0

    def _stamp_hook_item(item: Any) -> None:
        nonlocal stamped_count, command_count
        if not isinstance(item, dict):
            return
        cmd = item.get("command")
        if isinstance(cmd, str):
            if cmd.strip():
                command_count += 1
            new_cmd, changed = rewrite_hook_command_python(cmd, quoted_exe)
            if changed:
                item["command"] = new_cmd
                stamped_count += 1
        nested = item.get("hooks")
        if isinstance(nested, list):
            for sub in nested:
                _stamp_hook_item(sub)

    for entry in data.values():
        if not isinstance(entry, dict):
            continue
        for value in entry.values():
            if not isinstance(value, list):
                continue
            for item in value:
                _stamp_hook_item(item)

    if command_count == 0:
        return {
            "ok": False,
            "path": str(path),
            "python_exe": raw_exe,
            "changed": False,
            "stamped_count": 0,
            "error": "hooks_json_empty_or_no_commands",
        }

    if stamped_count > 0:
        encoded = (json.dumps(data, indent=2) + "\n").encode("utf-8")
        atomic_write_bytes(path, encoded)

    return {
        "ok": True,
        "path": str(path),
        "python_exe": raw_exe,
        "quoted_python_exe": quoted_exe,
        "changed": stamped_count > 0,
        "stamped_count": stamped_count,
        "command_count": command_count,
    }


def is_pid_alive(pid: int) -> bool:
    """Return True if ``pid`` appears to be a live OS process."""
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            process_query_limited = 0x1000
            handle = ctypes.windll.kernel32.OpenProcess(process_query_limited, False, int(pid))
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong(0)
                ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
                still_active = 259
                return bool(ok and exit_code.value == still_active)
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)
        except (OSError, AttributeError, ValueError):
            return False
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def process_birth_time(pid: int) -> float | None:
    """Return process creation timestamp in epoch seconds, or ``None`` if unavailable."""
    if pid <= 0:
        return None
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            process_query_limited = 0x1000
            handle = ctypes.windll.kernel32.OpenProcess(process_query_limited, False, int(pid))
            if not handle:
                return None
            try:
                creation = wintypes.FILETIME()
                exit_t = wintypes.FILETIME()
                kernel_t = wintypes.FILETIME()
                user_t = wintypes.FILETIME()
                ok = ctypes.windll.kernel32.GetProcessTimes(
                    handle,
                    ctypes.byref(creation),
                    ctypes.byref(exit_t),
                    ctypes.byref(kernel_t),
                    ctypes.byref(user_t),
                )
                if not ok:
                    return None
                raw_100ns = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
                # Convert Windows FILETIME (1601-01-01) to Unix epoch seconds.
                return (raw_100ns / 10_000_000.0) - 11_644_473_600.0
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)
        except (OSError, AttributeError, ValueError):
            return None
    try:
        stat_path = Path(f"/proc/{int(pid)}/stat")
        if stat_path.is_file():
            content = stat_path.read_text(encoding="utf-8", errors="ignore")
            rparen = content.rfind(")")
            if rparen != -1:
                fields = content[rparen + 2 :].split()
                if len(fields) > 19:
                    return float(fields[19])
    except OSError:
        pass
    return None


def read_lock_holder(lock_meta_path: Path) -> dict[str, Any] | None:
    if not lock_meta_path.is_file():
        return None
    try:
        data = json.loads(lock_meta_path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError, json.JSONDecodeError):
        return None


def is_lock_holder_stale(holder: dict[str, Any] | None) -> bool:
    if not isinstance(holder, dict):
        return True
    raw_pid = holder.get("pid")
    if not isinstance(raw_pid, int) or isinstance(raw_pid, bool) or raw_pid <= 0:
        return True
    if not is_pid_alive(raw_pid):
        return True
    recorded_birth = holder.get("birth_time")
    if isinstance(recorded_birth, (int, float)):
        current_birth = process_birth_time(raw_pid)
        if current_birth is not None and abs(current_birth - float(recorded_birth)) > 1.0:
            return True
    return False


def normalize_lock_key(lock_path: Path) -> str:
    return os.path.normcase(str(lock_path.resolve()))


def release_single_flight_upgrade_mutex(lock_path: Path, token: str) -> None:
    """Release the single-flight upgrade mutex if owned by ``token``."""
    lock_key = normalize_lock_key(lock_path)
    with _SINGLE_FLIGHT_THREAD_LOCK:
        entry = _SINGLE_FLIGHT_IN_FLIGHT.get(lock_key)
        if isinstance(entry, dict) and entry.get("token") == token:
            _SINGLE_FLIGHT_IN_FLIGHT.pop(lock_key, None)
    current = read_lock_holder(lock_path)
    if isinstance(current, dict) and current.get("token") == token:
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def acquire_single_flight_upgrade_mutex(
    lock_path: Path,
    *,
    metadata: dict[str, Any] | None = None,
    stale_after_sec: float = 1800.0,
) -> tuple[bool, dict[str, Any]]:
    """Acquire a PID-liveness- and thread-safe single-flight upgrade mutex.

    Returns ``(acquired, holder_metadata)``. When another live thread in the same
    process or another live OS process holds ``lock_path``, returns
    ``(False, holder_metadata)``. Stale lock files (dead PID, PID-reuse birth
    mismatch, unreadable/empty, or older than ``stale_after_sec``) are unlinked
    and reclaimed atomically.
    """
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_key = normalize_lock_key(lock_path)
    token = os.urandom(8).hex()
    my_pid = os.getpid()
    my_birth = process_birth_time(my_pid)
    payload: dict[str, Any] = {
        "pid": my_pid,
        "birth_time": my_birth,
        "created_ts": time.time(),
        "acquired_utc": _utc_now_iso(),
        "started_monotonic_ns": time.monotonic_ns(),
        "token": token,
    }
    if metadata:
        for k, v in metadata.items():
            if k not in payload:
                payload[k] = v
    encoded = (json.dumps(payload, indent=2) + "\n").encode("utf-8")

    # 1. In-process thread-safe coalescing (handles concurrent threads sharing the same PID).
    with _SINGLE_FLIGHT_THREAD_LOCK:
        existing = _SINGLE_FLIGHT_IN_FLIGHT.get(lock_key)
        if isinstance(existing, dict):
            return (False, dict(existing))
        _SINGLE_FLIGHT_IN_FLIGHT[lock_key] = dict(payload)

    # 2. Cross-process atomic lock acquisition via O_CREAT | O_EXCL | O_WRONLY.
    acquired = False
    holder: dict[str, Any] = {}
    try:
        for _attempt in range(3):
            try:
                fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                raw_holder = read_lock_holder(lock_path)
                is_stale = is_lock_holder_stale(raw_holder)
                if not is_stale:
                    now_ts = time.time()
                    created_ts = (
                        raw_holder.get("created_ts") if isinstance(raw_holder, dict) else None
                    )
                    if isinstance(created_ts, (int, float)) and not isinstance(created_ts, bool):
                        if now_ts - float(created_ts) > stale_after_sec:
                            is_stale = True
                    else:
                        try:
                            if now_ts - lock_path.stat().st_mtime > stale_after_sec:
                                is_stale = True
                        except OSError:
                            is_stale = True
                if is_stale:
                    try:
                        lock_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    continue
                holder = dict(raw_holder) if isinstance(raw_holder, dict) else {}
                break
            try:
                os.write(fd, encoded)
            except OSError:
                os.close(fd)
                try:
                    lock_path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            else:
                os.close(fd)
            acquired = True
            holder = dict(payload)
            break
    finally:
        if not acquired:
            with _SINGLE_FLIGHT_THREAD_LOCK:
                entry = _SINGLE_FLIGHT_IN_FLIGHT.get(lock_key)
                if isinstance(entry, dict) and entry.get("token") == token:
                    _SINGLE_FLIGHT_IN_FLIGHT.pop(lock_key, None)

    return (acquired, holder)


@contextmanager
def single_flight_upgrade_mutex(
    lock_path: Path,
    *,
    metadata: dict[str, Any] | None = None,
    stale_after_sec: float = 1800.0,
):
    """Context manager wrapping :func:`acquire_single_flight_upgrade_mutex`."""
    acquired, holder = acquire_single_flight_upgrade_mutex(
        lock_path,
        metadata=metadata,
        stale_after_sec=stale_after_sec,
    )
    token = str(holder.get("token") or "") if acquired and isinstance(holder, dict) else ""
    try:
        yield (acquired, holder)
    finally:
        if acquired and token:
            release_single_flight_upgrade_mutex(lock_path, token)


@contextmanager
def self_upgrade_single_flight_lock(
    live_plugin: Path,
    *,
    metadata: dict[str, Any] | None = None,
    stale_after_sec: float = 1800.0,
):
    """Cross-platform single-flight coalescing mutex for local self-upgrade.

    Uses atomic ``os.open(..., O_CREAT | O_EXCL | O_WRONLY)`` plus an in-process
    thread registry keyed by normalized ``lock_path``. Yields ``(acquired, holder)``.
    """
    state_dir = plugin_state_dir(live_plugin.parent)
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / f"{live_plugin.name}.self_upgrade.lock"
    with single_flight_upgrade_mutex(
        lock_path,
        metadata=metadata,
        stale_after_sec=stale_after_sec,
    ) as (acquired, holder):
        yield (acquired, holder)


@contextmanager
def reentrant_plugin_lock(live_plugin: Path, *, timeout_s: float = 30.0):
    """PID + birth-time-aware reentrant plugin lock wrapping ``plugin_lock``.

    - Allows same-PID reentrant acquisition without self-deadlock.
    - Never blind-steals a live foreign PID's lock.
    - Recovers stale locks from dead PIDs or mismatched process birth-times (PID reuse).
    """
    state_dir = plugin_state_dir(live_plugin.parent)
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_meta_path = state_dir / f"{live_plugin.name}.lock.json"
    lock_key = normalize_lock_key(lock_meta_path)
    my_pid = os.getpid()
    my_birth = process_birth_time(my_pid)

    current_depth = _REENTRANT_LOCK_DEPTHS.get(lock_key, 0)
    if current_depth > 0:
        _REENTRANT_LOCK_DEPTHS[lock_key] = current_depth + 1
        try:
            holder = read_lock_holder(lock_meta_path) or {}
            holder.update(
                {
                    "pid": my_pid,
                    "birth_time": my_birth,
                    "depth": current_depth + 1,
                    "updated_utc": _utc_now_iso(),
                }
            )
            try:
                write_bomless_utf8_lockfile(lock_meta_path, holder)
            except OSError:
                pass
            yield lock_meta_path
        finally:
            _REENTRANT_LOCK_DEPTHS[lock_key] = max(0, _REENTRANT_LOCK_DEPTHS.get(lock_key, 1) - 1)
        return

    deadline = time.monotonic() + max(0.1, float(timeout_s))
    while True:
        holder = read_lock_holder(lock_meta_path)
        if holder is not None and holder.get("pid") != my_pid:
            if is_lock_holder_stale(holder):
                try:
                    lock_meta_path.unlink(missing_ok=True)
                except OSError:
                    pass
            elif time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Plugin lock held by live PID {holder.get('pid')} after {timeout_s:.1f}s: {lock_meta_path}"
                )
            else:
                time.sleep(0.05)
                continue
        break

    with plugin_lock(live_plugin):
        _REENTRANT_LOCK_DEPTHS[lock_key] = 1
        payload = {
            "pid": my_pid,
            "birth_time": my_birth,
            "depth": 1,
            "acquired_utc": _utc_now_iso(),
        }
        try:
            write_bomless_utf8_lockfile(lock_meta_path, payload)
        except OSError:
            pass
        try:
            yield lock_meta_path
        finally:
            _REENTRANT_LOCK_DEPTHS.pop(lock_key, None)
            try:
                lock_meta_path.unlink(missing_ok=True)
            except OSError:
                pass


def _sha384_receipt(payload: dict[str, Any]) -> str:
    """Return a deterministic lowercase hex SHA-384 digest over canonical JSON."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha384(canonical.encode("utf-8")).hexdigest()


def repair_broken_python_shims(
    shim_paths: list[Path | str] | None = None,
    *,
    target_python: str | Path | None = None,
    hooks_json_paths: list[Path | str] | None = None,
    dry_run: bool = False,
    platform_name: str | None = None,
) -> dict[str, Any]:
    """Detect and idempotently regenerate broken multi-Python shims and hook paths.

    Supports Windows (``.cmd``/``.bat`` wrappers) and POSIX (``#!`` shebang scripts)
    plus ``hooks.json`` Python executable stamping. Emits a deterministic SHA-384
    ``receipt_sha384`` over the canonical repair outcome.
    """
    _ = platform_name
    raw_exe = str(target_python if target_python is not None else sys.executable).strip()
    if len(raw_exe) >= 2 and raw_exe[0] == raw_exe[-1] and raw_exe[0] in ('"', "'"):
        raw_exe = raw_exe[1:-1].strip()
    if not raw_exe:
        raise ValueError("target_python must be non-empty")

    results: list[dict[str, Any]] = []
    repaired_count = 0
    unchanged_count = 0
    errors: list[str] = []

    for raw_shim in shim_paths or []:
        shim = Path(raw_shim)
        rec: dict[str, Any] = {
            "kind": "shim",
            "path": str(shim),
            "status": "unchanged",
            "changed": False,
        }
        if not shim.is_file():
            rec["status"] = "missing"
            results.append(rec)
            continue
        try:
            content = shim.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            rec["status"] = "error"
            rec["error"] = f"{type(exc).__name__}: {exc}"
            errors.append(f"shim_read_failed:{shim}:{exc}")
            results.append(rec)
            continue

        suffix = shim.suffix.lower()
        new_content: str | None = None

        if suffix in (".cmd", ".bat"):
            expected_cmd = f'@echo off\r\n"{raw_exe}" -m fractalpus %*\r\n'
            # Check if the wrapper already points to target_python.
            norm_expected = f'"{raw_exe}"'.lower()
            norm_content = content.lower()
            if norm_expected in norm_content and "-m fractalpus" in norm_content:
                unchanged_count += 1
                results.append(rec)
                continue
            new_content = expected_cmd
        else:
            lines = content.splitlines(keepends=True)
            first_line = lines[0] if lines else ""
            expected_shebang = f"#!{raw_exe}\n"
            if first_line.startswith("#!"):
                current_shebang = first_line[2:].strip()
                if current_shebang == raw_exe:
                    unchanged_count += 1
                    results.append(rec)
                    continue
                body = "".join(lines[1:])
                new_content = expected_shebang + body
            else:
                new_content = expected_shebang + content

        if new_content is not None and new_content != content:
            rec["changed"] = True
            repaired_count += 1
            if dry_run:
                rec["status"] = "would_repair"
            else:
                try:
                    atomic_write_bytes(
                        shim,
                        new_content.encode("utf-8"),
                        make_executable=suffix not in (".cmd", ".bat"),
                    )
                    rec["status"] = "repaired"
                except OSError as exc:
                    rec["status"] = "error"
                    rec["changed"] = False
                    repaired_count -= 1
                    errors.append(f"shim_write_failed:{shim}:{exc}")
        else:
            unchanged_count += 1
        results.append(rec)

    for raw_hooks in hooks_json_paths or []:
        hooks_path = Path(raw_hooks)
        rec = {
            "kind": "hooks_json",
            "path": str(hooks_path),
            "status": "unchanged",
            "changed": False,
        }
        if not hooks_path.is_file():
            rec["status"] = "missing"
            results.append(rec)
            continue
        if dry_run:
            try:
                data = json.loads(hooks_path.read_text(encoding="utf-8-sig"))
                quoted_exe = quote_hook_python_exe(raw_exe)
                would_stamp = False

                def _check_item(item: Any, q_exe: str) -> bool:
                    if not isinstance(item, dict):
                        return False
                    cmd = item.get("command")
                    if isinstance(cmd, str):
                        _, ch = rewrite_hook_command_python(cmd, q_exe)
                        if ch:
                            return True
                    nested = item.get("hooks")
                    if isinstance(nested, list):
                        return any(_check_item(sub, q_exe) for sub in nested)
                    return False

                if isinstance(data, dict):
                    for entry in data.values():
                        if not isinstance(entry, dict):
                            continue
                        for val in entry.values():
                            if isinstance(val, list) and any(
                                _check_item(it, quoted_exe) for it in val
                            ):
                                would_stamp = True
                if would_stamp:
                    rec["status"] = "would_repair"
                    rec["changed"] = True
                    repaired_count += 1
                else:
                    unchanged_count += 1
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                rec["status"] = "error"
                errors.append(f"hooks_read_failed:{hooks_path}:{exc}")
            results.append(rec)
            continue

        stamped = stamp_installed_hooks_json_python(hooks_path, python_exe=raw_exe)
        if not stamped.get("ok"):
            rec["status"] = "error"
            errors.append(f"hooks_stamp_failed:{hooks_path}:{stamped.get('error')}")
        elif stamped.get("changed"):
            rec["status"] = "repaired"
            rec["changed"] = True
            repaired_count += 1
        else:
            unchanged_count += 1
        results.append(rec)

    ok = len(errors) == 0
    canonical_payload = {
        "action": "repair_broken_python_shims",
        "ok": ok,
        "dry_run": bool(dry_run),
        "target_python": raw_exe,
        "repaired_count": repaired_count,
        "unchanged_count": unchanged_count,
        "results": [
            {
                "kind": r["kind"],
                "path": r["path"],
                "status": r["status"],
                "changed": r["changed"],
            }
            for r in results
        ],
        "errors": errors,
    }
    return {
        "ok": ok,
        "dry_run": bool(dry_run),
        "target_python": raw_exe,
        "repaired_count": repaired_count,
        "unchanged_count": unchanged_count,
        "results": results,
        "errors": errors,
        "receipt_sha384": _sha384_receipt(canonical_payload),
    }


# Backwards-compatible private aliases
_copy_file_durable = copy_file_durable
_atomic_write_bytes = atomic_write_bytes
_atomic_copy_file = atomic_copy_file
_quote_hook_python_exe = quote_hook_python_exe
_rewrite_hook_command_python = rewrite_hook_command_python
_is_pid_alive = is_pid_alive
_process_birth_time = process_birth_time
_read_lock_holder = read_lock_holder
_is_lock_holder_stale = is_lock_holder_stale
_normalize_lock_key = normalize_lock_key
_release_single_flight_upgrade_mutex = release_single_flight_upgrade_mutex
_self_upgrade_single_flight_lock = self_upgrade_single_flight_lock
_reentrant_plugin_lock = reentrant_plugin_lock

__all__ = [
    "UTF8_BOM",
    "acquire_single_flight_upgrade_mutex",
    "atomic_copy_file",
    "atomic_write_bytes",
    "copy_file_durable",
    "is_lock_holder_stale",
    "is_pid_alive",
    "normalize_lock_key",
    "process_birth_time",
    "quote_hook_python_exe",
    "read_lock_holder",
    "reentrant_plugin_lock",
    "release_single_flight_upgrade_mutex",
    "repair_broken_python_shims",
    "rewrite_hook_command_python",
    "self_upgrade_single_flight_lock",
    "single_flight_upgrade_mutex",
    "stamp_installed_hooks_json_python",
    "write_bomless_utf8_lockfile",
]
